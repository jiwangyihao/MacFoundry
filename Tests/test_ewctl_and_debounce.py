"""Offline unit tests for ewctl CLI, asymmetric hide debounce, and observer auto-restart.

Never attaches to real Apple Dock, never switches Spaces, and never writes to real
~/Library/LaunchAgents or ~/.config/ExtensionWorkbench.
"""
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = REPO_ROOT / "Runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from ew_framework.admission import AdmissionStore, ValidationError, sha256_file
from ew_framework.daemon import ActiveSession, FridaPersistentBackend, HostIdentity, HostResolver, ReconcileDaemon
from ew_framework.engine import DOCK_BUNDLE_ID, DOCK_EXECUTABLE, PINNED_FRIDA_VERSION
from ew_framework.ewctl import EwctlController, format_human, run_ewctl
from ew_framework.launchagent import LaunchAgentManager, ServiceConfig
from ew_framework.policy import (
    DEFAULT_HIDE_DEBOUNCE_MS,
    DEFAULT_PROTECTED_BUNDLE_IDS,
    MAX_HIDE_DEBOUNCE_MS,
    PolicyCorruptionError,
    ZeroSlotPolicyStore,
)
from ew_framework.probes import DOCK_ZERO_SLOT, ProbeSpec
from ew_framework.app_observer_session import SessionError


class _FakeAppSessions:
    """Controller-test dependency; actual authenticated session behavior is tested separately."""
    def __init__(self):
        self.calls = []

    def ensure(self):
        self.calls.append("ensure")
        return {"ready": True, "reader": {"pid": 90002}, "owner": {"pid": 11000}}

    def wait_ready(self, manager, timeout):
        self.calls.append("wait_ready")
        return manager.status()

    def stop(self):
        self.calls.append("stop")
        return {"stopped": True}


class _FakeExports:
    def __init__(self):
        self.calls = []
        self.configs = []
        self.hidden = set()

    def sdk_configure(self, payload):
        self.configs.append(json.loads(payload))
        return {"returnCode": 0}

    def apply_decision(self, bundle, decision, reason=""):
        self.calls.append(("apply_decision", bundle, decision, reason))
        self.hidden.add(bundle) if decision == "hide" else self.hidden.discard(bundle)
        action = "hidden" if decision == "hide" else "restored"
        return {"returnCode": 0, "data": {"action": action, "bundleId": bundle}}

    def drop_dead(self, bundle):
        self.calls.append(("drop_dead", bundle))
        self.hidden.discard(bundle)
        return {"returnCode": 0, "data": {"action": "dropped", "bundleId": bundle}}

    def uninstall(self):
        self.calls.append(("uninstall",))
        return {"dlcloseAttempted": True, "dlcloseReturn": 0, "stillResidentAfterDlclose": False, "moduleUninstall": {"data": {"restoredCount": 0}}}

    def status(self):
        self.calls.append(("status",))
        return {"returnCode": 0, "data": {"stashedBundles": sorted(self.hidden)}}


class _FakeScript:
    def __init__(self):
        self.exports_sync = _FakeExports()
        self.unloaded = False

    def unload(self):
        self.unloaded = True


class _FakeSession:
    def __init__(self):
        self.is_detached = False

    def detach(self):
        self.is_detached = True


class _FakeObserverProc:
    def __init__(self, pid, lines, exit_code=0, hold_until_terminated=False):
        self.pid = pid
        self._lines = list(lines)
        self._exit_code = exit_code
        self._hold = hold_until_terminated
        self._terminated = threading.Event()
        self._rc = None
        r_fd, w_fd = os.pipe()
        self.stdout = os.fdopen(r_fd, "r", encoding="utf-8", buffering=1)
        self.stderr = io.StringIO("")
        self._w = os.fdopen(w_fd, "w", encoding="utf-8", buffering=1)
        self._writer = threading.Thread(target=self._run, daemon=True)
        self._writer.start()

    def _run(self):
        try:
            for item in self._lines:
                if self._terminated.is_set():
                    break
                if isinstance(item, (int, float)):
                    self._terminated.wait(item)
                    continue
                self._w.write(json.dumps(item) + "\n")
                self._w.flush()
            if self._hold:
                self._terminated.wait(5.0)
        except Exception:
            pass
        finally:
            self._rc = -15 if self._terminated.is_set() and self._rc is None else self._exit_code
            try:
                self._w.close()
            except Exception:
                pass

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        self._writer.join(timeout=timeout)
        if self._rc is None:
            self._rc = self._exit_code
        return self._rc

    def terminate(self):
        self._terminated.set()

    def kill(self):
        self._terminated.set()


def _make_fake_handle():
    return {
        "kind": DOCK_ZERO_SLOT,
        "session": _FakeSession(),
        "script": _FakeScript(),
        "frida": type("F", (), {"InvalidOperationError": RuntimeError})(),
        "rpc_lock": threading.Lock(),
        "hidden_set": set(),
        "desired_decisions": {},
        "pending_hides": {},
        "debounce_seq": 0,
        "hide_debounce_ms": DEFAULT_HIDE_DEBOUNCE_MS,
        "debounce_stats": {"scheduled": 0, "committed": 0, "cancelled": 0},
        "observer_stop": threading.Event(),
        "observer_proc": None,
        "observer_thread": None,
        "observer_alive": False,
        "observer_pid": None,
        "observer_restart_count": 0,
        "observer_last_exit_code": None,
        "observer_last_error": None,
        "observer_last_restart_utc": None,
        "detached_event": threading.Event(),
        "detach_reason": [],
        "messages": [],
    }


class PolicyHideDebounceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.policy = ZeroSlotPolicyStore(self.root / "zero_slot_policy.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_hide_debounce_ms_default_bounds_atomic_persistence_and_cli(self):
        st0 = self.policy.status()
        self.assertEqual(st0["hide_debounce_ms"], 250)
        self.assertFalse(st0["corrupt"])

        st1 = self.policy.update(hide_debounce_ms=400)
        self.assertEqual(st1["hide_debounce_ms"], 400)
        self.assertEqual(stat.S_IMODE(self.policy.path.stat().st_mode), 0o600)

        # Legacy JSON file without hide_debounce_ms remains valid and defaults to 250.
        legacy = json.loads(self.policy.path.read_text(encoding="utf-8"))
        legacy.pop("hide_debounce_ms", None)
        self.policy.path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(self.policy.status()["hide_debounce_ms"], DEFAULT_HIDE_DEBOUNCE_MS)

        # Bounds and type validation.
        for bad in (-1, MAX_HIDE_DEBOUNCE_MS + 1, True, 12.5, "250"):
            with self.assertRaises(ValidationError):
                self.policy.update(hide_debounce_ms=bad)

        # Corrupt on-disk hide_debounce_ms fails closed.
        legacy["hide_debounce_ms"] = 99999
        self.policy.path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertTrue(self.policy.status()["corrupt"])
        with self.assertRaises(PolicyCorruptionError):
            self.policy.load_raw()

        # CLI policy-set --reset --hide-debounce-ms works.
        env = {**os.environ, "PYTHONPATH": str(RUNTIME_DIR)}
        r = subprocess.run(
            [sys.executable, "-m", "ew_framework", "policy-set", "--policy-file", str(self.policy.path), "--reset", "--hide-debounce-ms", "350"],
            capture_output=True, text=True, env=env, timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["hide_debounce_ms"], 350)


class AsymmetricDebounceAndObserverRestartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.policy = ZeroSlotPolicyStore(self.root / "zero_slot_policy.json")
        self.policy.update(mode="all_non_pinned", protect_defaults=True, hide_debounce_ms=120)

    def tearDown(self):
        self.tmp.cleanup()

    def test_hide_delayed_and_cancelled_by_show_or_unknown_with_immediate_restore(self):
        backend = FridaPersistentBackend(REPO_ROOT, policy_store=self.policy)
        handle = _make_fake_handle()
        bundle = "com.example.TransientApp"

        # 1. Hide arrives -> scheduled, NOT yet committed.
        backend._apply_observer_record({"bundle": bundle, "decision": "hide", "reason": "no_current_windows"}, handle, self.policy)
        self.assertEqual(handle["script"].exports_sync.calls, [])
        self.assertIn(bundle, handle["pending_hides"])

        # 2. Show arrives within 120ms -> cancels pending hide with 0 hide RPCs.
        backend._apply_observer_record({"bundle": bundle, "decision": "show", "reason": "normal_on_current_desktop"}, handle, self.policy)
        self.assertNotIn(bundle, handle["pending_hides"])
        time.sleep(0.18)
        self.assertEqual(handle["script"].exports_sync.calls, [])
        self.assertEqual(handle["debounce_stats"]["cancelled"], 1)

        # 3. Hide then unknown (e.g. Cmd+H) within 120ms -> cancels pending hide with 0 hide RPCs.
        backend._apply_observer_record({"bundle": bundle, "decision": "hide", "reason": "no_current_windows"}, handle, self.policy)
        self.assertIn(bundle, handle["pending_hides"])
        backend._apply_observer_record({"bundle": bundle, "decision": "unknown", "reason": "window_census_unreadable"}, handle, self.policy)
        self.assertNotIn(bundle, handle["pending_hides"])
        time.sleep(0.18)
        self.assertEqual(handle["script"].exports_sync.calls, [])
        self.assertEqual(handle["debounce_stats"]["cancelled"], 2)

        # 4. Sustained hide -> commits after debounce elapses.
        backend._apply_observer_record({"bundle": bundle, "decision": "hide", "reason": "no_current_windows"}, handle, self.policy)
        time.sleep(0.22)
        self.assertIn(bundle, handle["hidden_set"])
        self.assertEqual(handle["script"].exports_sync.calls[-1], ("apply_decision", bundle, "hide", ""))

        # 5. Unknown (Cmd+H) while hidden -> 0ms immediate restore!
        t0 = time.monotonic()
        backend._apply_observer_record({"bundle": bundle, "decision": "unknown", "reason": "window_census_unreadable"}, handle, self.policy)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertLess(elapsed_ms, 50.0)
        self.assertNotIn(bundle, handle["hidden_set"])
        self.assertEqual(handle["script"].exports_sync.calls[-1], ("apply_decision", bundle, "show", ""))

        # 6. Zero debounce commits hide synchronously.
        self.policy.update(hide_debounce_ms=0)
        backend._apply_observer_record({"bundle": bundle, "decision": "hide", "reason": "no_current_windows"}, handle, self.policy)
        self.assertIn(bundle, handle["hidden_set"])
        backend._apply_observer_record({"bundle": bundle, "decision": "show", "reason": "normal_on_current_desktop"}, handle, self.policy)
        self.assertNotIn(bundle, handle["hidden_set"])

    def test_exited_pinned_scope_preserves_a_pending_last_window_hide(self):
        bundle = "com.example.PinnedFixture"
        for mode in ("all_running", "scoped"):
            with self.subTest(mode=mode):
                self.policy.update(mode=mode, add_include=[bundle],
                                   hide_debounce_ms=MAX_HIDE_DEBOUNCE_MS)
                backend = FridaPersistentBackend(REPO_ROOT, policy_store=self.policy)
                handle = _make_fake_handle()
                self.addCleanup(backend._cancel_all_pending_hides_locked, handle)
                backend._apply_observer_record(
                    {"bundle": bundle, "decision": "hide", "reason": "no_current_windows"},
                    handle, self.policy)
                backend._apply_observer_record(
                    {"bundle": bundle, "decision": "hide", "reason": "no_running_instance"},
                    handle, self.policy)
                pending = handle["pending_hides"][bundle]
                pending["timer"].cancel()
                backend._fire_debounced_hide(handle, bundle, pending["token"], self.policy)
                self.assertIn(bundle, handle["script"].exports_sync.hidden)
                self.assertIn(bundle, handle["hidden_set"])
                self.assertEqual(handle["desired_decisions"][bundle],
                                 ("hide", "no_running_instance"))
                self.assertNotIn(("drop_dead", bundle), handle["script"].exports_sync.calls)

    def test_exited_stashed_pin_is_rehidden_after_dock_reinserts_it(self):
        bundle = "com.example.PinnedFixture"
        self.policy.update(mode="scoped", add_include=[bundle], hide_debounce_ms=0)
        backend = FridaPersistentBackend(REPO_ROOT, policy_store=self.policy)
        handle = _make_fake_handle()
        exports = handle["script"].exports_sync
        present = {bundle}
        original_apply = exports.apply_decision

        def apply(bundle_id, decision, reason=""):
            result = original_apply(bundle_id, decision, reason)
            if decision == "hide":
                present.discard(bundle_id)
            else:
                present.add(bundle_id)
            return result

        def status():
            return {"returnCode": 0, "data": {
                "stashedBundles": sorted(exports.hidden),
                "presentAppBundles": sorted(present)}}

        exports.apply_decision = apply
        exports.status = status
        backend._apply_observer_record(
            {"bundle": bundle, "decision": "hide", "reason": "no_current_windows"},
            handle, self.policy)
        backend._apply_observer_record(
            {"bundle": bundle, "decision": "hide", "reason": "no_running_instance"},
            handle, self.policy)
        self.assertIn(bundle, exports.hidden)
        self.assertFalse(present)
        present.add(bundle)
        active = SimpleNamespace(module_kind=DOCK_ZERO_SLOT, handle=handle)
        result = backend.sync_policy(active, self.policy)
        self.assertEqual(result["applied"], [bundle])
        self.assertFalse(present)
        self.assertIn(bundle, handle["hidden_set"])
        self.policy.update(mode="all_non_pinned")
        backend.sync_policy(active, self.policy)
        self.assertNotIn(bundle, handle["desired_decisions"])

    def test_exited_stashed_bundle_is_pruned_and_relaunch_is_rehidden(self):
        self.policy.update(hide_debounce_ms=0)
        backend = FridaPersistentBackend(REPO_ROOT, policy_store=self.policy)
        handle = _make_fake_handle()
        bundle = "com.example.RelaunchApp"
        stashed = []

        def fake_apply(bid, dec, reason=""):
            handle["script"].exports_sync.calls.append(("apply_decision", bid, dec, reason))
            if dec == "hide":
                if bid not in stashed:
                    stashed.append(bid)
                return {"returnCode": 0, "data": {"action": "hidden", "bundleId": bid}}
            if bid in stashed:
                stashed.remove(bid)
            return {"returnCode": 0, "data": {"action": "restored", "bundleId": bid}}

        def fake_status():
            handle["script"].exports_sync.calls.append(("status",))
            return {"returnCode": 0, "data": {"stashedBundles": list(stashed)}}

        handle["script"].exports_sync.apply_decision = fake_apply
        handle["script"].exports_sync.status = fake_status

        # Hide initial process.
        backend._apply_observer_record({"bundle": bundle, "decision": "hide", "reason": "no_current_windows"}, handle, self.policy)
        self.assertIn(bundle, handle["hidden_set"])
        self.assertEqual(len([c for c in handle["script"].exports_sync.calls if c[:3] == ("apply_decision", bundle, "hide")]), 1)

        # Process exits cleanly via no_running_instance -> immediately removed from hidden_set.
        stashed.clear()
        backend._apply_observer_record({"bundle": bundle, "decision": "hide", "reason": "no_running_instance"}, handle, self.policy)
        self.assertNotIn(bundle, handle["hidden_set"])
        self.assertNotIn(bundle, handle["desired_decisions"])

        # Hide again, then simulate process dying while stashed before no_running_instance arrives.
        backend._apply_observer_record({"bundle": bundle, "decision": "hide", "reason": "no_current_windows"}, handle, self.policy)
        self.assertIn(bundle, handle["hidden_set"])
        stashed.clear()
        # Fast relaunch with 0 windows emits no_current_windows while bundle is still in hidden_set.
        backend._apply_observer_record({"bundle": bundle, "decision": "hide", "reason": "no_current_windows"}, handle, self.policy)
        self.assertIn(bundle, handle["hidden_set"])
        self.assertEqual(stashed, [bundle])
        self.assertEqual(len([c for c in handle["script"].exports_sync.calls if c[:3] == ("apply_decision", bundle, "hide")]), 3)

        # Process dies silently without any observer record -> sync_policy prunes stale hidden_set.
        stashed.clear()
        handle["desired_decisions"].pop(bundle, None)
        active = ActiveSession(host=HostIdentity(target_bundle_id=DOCK_BUNDLE_ID, pid=100, uid=501, start_time="1.0", cdhash="a" * 40, executable="/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock", signing_identifier=DOCK_BUNDLE_ID), module_id="dock-zero-slot-probe", module_kind=DOCK_ZERO_SLOT, code_sha256="a" * 64, dylib_sha256="b" * 64, loaded_at="2026-01-01T00:00:00Z", receipt={}, handle=handle)
        backend.sync_policy(active, self.policy)
        self.assertEqual(backend.hidden_bundles(active), [])

    def test_observer_crash_auto_restarts_and_records_metrics_in_status_json(self):
        self.policy.update(hide_debounce_ms=0)
        spawned = []

        def fake_popen(cmd, **kwargs):
            idx = len(spawned)
            if idx == 0:
                # First observer emits hide then crashes unexpectedly with exit code 1.
                p = _FakeObserverProc(90001, [{"bundle": "com.example.CrashTest", "decision": "hide", "reason": "no_current_windows"}], exit_code=1, hold_until_terminated=False)
            else:
                # Second observer comes up after auto-restart and emits show, then stays alive.
                p = _FakeObserverProc(90002, [{"bundle": "com.example.CrashTest", "decision": "show", "reason": "normal_on_current_desktop"}], exit_code=0, hold_until_terminated=True)
            spawned.append(p)
            return p

        backend = FridaPersistentBackend(
            REPO_ROOT,
            policy_store=self.policy,
            observer_popen_fn=fake_popen,
            observer_backoff_base=0.05,
            observer_backoff_max=0.2,
        )
        handle = _make_fake_handle()
        spec = ProbeSpec("dock-zero-slot-probe", DOCK_ZERO_SLOT, self.root / "probe.js", DOCK_BUNDLE_ID)
        backend._start_zero_slot_observer(self.root / "space-observer", spec, handle, self.policy)
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if handle["observer_restart_count"] >= 1 and len(spawned) >= 2 and len(handle["script"].exports_sync.calls) >= 2:
                    break
                time.sleep(0.03)
            self.assertGreaterEqual(handle["observer_restart_count"], 1)
            self.assertEqual(len(spawned), 2)
            self.assertEqual(handle["observer_last_exit_code"], 1)
            self.assertTrue(handle["observer_alive"])
            self.assertEqual(handle["observer_pid"], 90002)
            self.assertNotIn("com.example.CrashTest", handle["hidden_set"])

            # Active session stays alive across observer restart & status.json captures observerRestartCount + daemonRssKb.
            host = HostIdentity(DOCK_BUNDLE_ID, os.getpid(), os.getuid(), "1.000000", "a" * 40, DOCK_EXECUTABLE, DOCK_BUNDLE_ID)
            active = ActiveSession(host, spec.module_id, DOCK_ZERO_SLOT, "b" * 64, "c" * 64, "2026-12-14T00:00:00Z", {}, handle)
            self.assertTrue(backend.is_alive(active))

            store = AdmissionStore(self.root / "admission.json")
            status_path = self.root / "status.json"
            daemon = ReconcileDaemon(store=store, spec=spec, resolver=HostResolver(), backend=backend, policy_store=self.policy, status_path=status_path)
            daemon.active = active
            daemon.last_host = host
            daemon._write_status()
            persisted = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["observerRestartCount"], 1)
            self.assertEqual(persisted["counters"]["observerRestartCount"], 1)
            self.assertIsInstance(persisted["daemonRssKb"], int)
            self.assertGreater(persisted["daemonRssKb"], 0)
            self.assertEqual(persisted["hideDebounceMs"], 0)
            self.assertTrue(persisted["observer"]["alive"])
        finally:
            backend._stop_zero_slot_observer(handle)
            self.assertFalse(handle["observer_alive"])


class EwctlOfflineCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.la_dir = self.root / "LaunchAgents"
        self.log_dir = self.root / "Logs"
        self.state_dir = self.root / "State"
        # Create dummy repo layout for ewctl tests.
        (self.repo / "Verification" / "DockZeroSlot").mkdir(parents=True)
        (self.repo / "build" / "dock-zero-slot").mkdir(parents=True)
        (self.repo / "build" / "dock-space-observer").mkdir(parents=True)
        (self.repo / "build" / "frida-verification").mkdir(parents=True)
        (self.repo / "Verification" / "DockZeroSlot" / "DockZeroSlotProbe.js").write_text("// probe\n", encoding="utf-8")
        (self.repo / "build" / "dock-zero-slot" / "libew_dock_zero_slot_arm64e.dylib").write_bytes(b"DYLIB_ARM64E")
        observer = self.repo / "build/dock-space-observer/MacFoundry Observer.app/Contents/MacOS/space-observer"
        observer.parent.mkdir(parents=True)
        observer.write_bytes(b"OBS_BIN")
        (self.repo / "build" / "ew-preflight").write_bytes(b"PF_BIN")
        (self.repo / "build" / "frida-verification" / "DockHealthProbe").write_bytes(b"HP_BIN")
        self.fake_py = self.root / "fake-python"
        self.fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
        self.fake_py.chmod(0o755)

        self.loaded = False
        self.launchctl_calls = []
        self.cmd_calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def _make_controller(self, sip_ok=True, ar_ok=True, boot_ok=True, frida_ok=True):
        cfg = ServiceConfig(
            label="com.extensionworkbench.dock-watch.test",
            repo_root=self.repo,
            python_executable=self.fake_py,
            launch_agents_dir=self.la_dir,
            log_dir=self.log_dir,
            state_dir=self.state_dir,
        ).resolved()

        def fake_launchctl(args, timeout=10.0):
            self.launchctl_calls.append(list(args))
            cmd = args[0]
            if cmd == "print":
                if self.loaded:
                    return 0, "state = running\npid = 4242\nlast exit code = 0\n", ""
                return 113, "", "Could not find service"
            if cmd == "bootstrap":
                self.loaded = True
                cfg.state_dir.mkdir(parents=True, exist_ok=True)
                cfg.status_path.write_text(json.dumps({
                    "watchedDockPid": 719,
                    "loaded": True,
                    "hiddenBundles": ["com.example.App"],
                    "hideDebounceMs": 250,
                    "observerRestartCount": 2,
                    "daemonRssKb": 18432,
                    "counters": {"reconcileCycles": 3, "restartReadmissionCount": 1, "observerRestartCount": 2},
                }), encoding="utf-8")
                return 0, "", ""
            if cmd == "bootout":
                self.loaded = False
                return 0, "", ""
            return 1, "", "unexpected"

        def fake_run_cmd(argv, cwd=None, timeout=60.0):
            self.cmd_calls.append(list(argv))
            a0 = str(argv[0])
            if a0 == "/usr/bin/sw_vers":
                return 0, ("27.2.1\n" if "-productVersion" in argv else "26B131\n"), ""
            if a0 == "/usr/bin/csrutil":
                if "authenticated-root" in argv:
                    return 0, ("Authenticated Root status: enabled\n" if ar_ok else "Authenticated Root status: disabled\n"), ""
                if sip_ok:
                    return 0, "System Integrity Protection status: unknown (Custom Configuration).\n\tDebugging Restrictions: disabled\n", ""
                return 0, "System Integrity Protection status: enabled.\n", ""
            if a0 == "/usr/sbin/sysctl":
                return 0, ("-arm64e_preview_abi\n" if boot_ok else "\n"), ""
            if a0 == "/usr/bin/xcrun":
                return 0, "/usr/bin/clang\n", ""
            if a0 == str(self.fake_py):
                return (0, PINNED_FRIDA_VERSION + "\n", "") if frida_ok else (1, "", "No module named frida")
            if a0 == str(cfg.repo_root / "build" / "ew-preflight"):
                return 0, json.dumps({
                    "host": {"pid": 719, "bundleVersion": "2571.1.32.402", "cdhash": "a" * 40, "originalSystemDockVerified": True, "identityStableDuringObservation": True, "appleAnchorSatisfied": True},
                    "observations": {"accessibilityTrusted": True, "sip": {"exitStatus": 0, "state": "custom", "output": "Debugging Restrictions: disabled\n"}},
                }), ""
            if a0 == "make":
                return 0, "built", ""
            return 1, "", f"unmocked: {argv}"

        mgr = LaunchAgentManager(
            cfg,
            launchctl_fn=fake_launchctl,
            plutil_fn=lambda p: (0, f"{p}: OK", ""),
            pid_alive_fn=lambda pid: self.loaded,
            preflight_fn=lambda: {"host": {"pid": 719}},
            health_fn=lambda pid: {"pid": pid, "axTrusted": True, "axError": 0, "responsive": True},
            caches_fn=lambda: [],
            uid_fn=lambda: 501,
        )
        return EwctlController(
            cfg,
            manager=mgr,
            run_cmd_fn=fake_run_cmd,
            platform_name="darwin",
            machine_name="arm64",
            uid_fn=lambda: 501,
            observer_sessions=_FakeAppSessions(),
            modules_dir=self.root / "modules",
        )

    def test_enable_intent_does_not_claim_readiness_when_actual_session_is_unready(self):
        for failure in ('ensure', 'wait_ready'):
            with self.subTest(failure=failure):
                ctrl = self._make_controller()
                ctrl.install(skip_build=True)
                with patch.object(ctrl.observer_sessions, failure, side_effect=SessionError('actual reader/watch not ready')):
                    result = ctrl.enable(wait_ready=0.01)
                self.assertTrue(AdmissionStore(ctrl.cfg.store_path).status()['env_opt_in'])
                self.assertFalse(result['enabled'])
                self.assertEqual(result['exitCode'], 3)
                ctrl.disable(wait_stop=0.01)

    def test_brief_status_reads_state_and_revision_without_refreshing_module_configurations(self):
        ctrl=self._make_controller()
        ctrl.install(skip_build=True)
        root=ctrl.registry.modules_dir
        root.mkdir(parents=True,exist_ok=True)
        with patch.object(ctrl,'_enriched_modules_list',side_effect=AssertionError('brief state must not enrich module configurations')):
            first=ctrl.status(include_modules=False)
            self.assertNotIn('modules',first)
            self.assertIn('launchctl',first)
            self.assertEqual(ctrl.status(include_modules=False)['modulesRevision'],first['modulesRevision'])
            (root/'changed.module').mkdir()
            self.assertNotEqual(ctrl.status(include_modules=False)['modulesRevision'],first['modulesRevision'])

    def test_app_session_exists_before_watch_subscription_and_after_real_sha_approval(self):
        ctrl = self._make_controller()
        ctrl.install(skip_build=True)
        created = []
        original_start = ctrl.mgr.start
        def ensure():
            admission = AdmissionStore(ctrl.cfg.store_path)
            self.assertTrue(admission.status()['env_opt_in'])
            for module,path in ((ctrl.cfg.module_id,ctrl.cfg.module_path),(ctrl.cfg.dylib_module_id,ctrl.cfg.dylib_path)):
                self.assertTrue(admission.evaluate(module,ctrl.cfg.target_bundle_id,module_path=path).allowed)
            created.append(True)
            return {'ready':True}
        def start(**kwargs):
            if not created:
                raise AssertionError('watch subscribed before the App component existed')
            return original_start(**kwargs)
        with patch.object(ctrl.observer_sessions,'ensure',side_effect=ensure), patch.object(ctrl.mgr,'start',side_effect=start):
            result=ctrl.enable(wait_ready=0.01)
        self.assertTrue(result['enabled'])
        self.assertEqual(len(created),1)
        ctrl.disable(wait_stop=0.01)

    def test_doctor_exposes_native_ax_and_actual_cli_origin_without_starting_service(self):
        missing = object()
        cases = (
            ("true", True, "true", 0, False),
            ("false_with_old_manager_pid", False, "false", 0, False),
            ("missing", missing, "unknown", 0, False),
            ("null", None, "unknown", 0, False),
            ("string", "true", "unknown", 0, False),
            ("number_one", 1, "unknown", 0, False),
            ("number_zero", 0, "unknown", 0, False),
            ("array", [], "unknown", 0, False),
            ("object", {}, "unknown", 0, False),
            ("preflight_nonzero", True, "unknown", 1, False),
            ("preflight_bad_json", True, "unknown", 0, True),
        )
        for name, trusted, label, preflight_exit, bad_json in cases:
            with self.subTest(case=name):
                ctrl = self._make_controller()
                original_run = ctrl._run

                def native_observation(argv, cwd=None, timeout=60.0):
                    rc, out, err = original_run(argv, cwd=cwd, timeout=timeout)
                    if str(argv[0]) == str(ctrl.cfg.repo_root / "build" / "ew-preflight"):
                        report = json.loads(out)
                        if trusted is missing:
                            report["observations"].pop("accessibilityTrusted", None)
                        else:
                            report["observations"]["accessibilityTrusted"] = trusted
                        rc = preflight_exit
                        out = "{" if bad_json else json.dumps(report)
                        err = "native preflight refused" if rc else ""
                    return rc, out, err

                ctrl._run = native_observation
                output = io.StringIO()
                parent_pid = 98666 if name == "false_with_old_manager_pid" else 11000
                with patch("ew_framework.ewctl.os.getpid", return_value=12001), \
                     patch("ew_framework.ewctl.os.getppid", return_value=parent_pid), \
                     patch("sys.stdout", output):
                    rc = run_ewctl(["doctor", "--json"], controller_factory=lambda *args, **kwargs: ctrl)
                report = json.loads(output.getvalue())
                self.assertEqual(rc, report["exitCode"])
                dock = next(check for check in report["checks"] if check["name"] == "dock_identity")
                self.assertEqual(dock["details"]["cliPid"], 12001)
                self.assertEqual(dock["details"]["cliParentPid"], parent_pid)
                self.assertIn(f"AX={label}", dock["summary"])
                self.assertIn("cliPid=12001", dock["summary"])
                self.assertIn(f"parentPid={parent_pid}", dock["summary"])
                if preflight_exit:
                    self.assertFalse(dock["ok"])
                    self.assertEqual(dock["details"]["exitCode"], preflight_exit)
                    self.assertEqual(dock["details"]["stderr"], "native preflight refused")
                    self.assertNotIn("accessibilityTrusted", dock["details"])
                elif bad_json:
                    self.assertFalse(dock["ok"])
                    self.assertIn("parseError", dock["details"])
                else:
                    self.assertTrue(dock["ok"])  # Dock identity is distinct from AX authorization.
                    original = None if trusted is missing else trusted
                    self.assertEqual(dock["details"]["accessibilityTrusted"], original)
                    self.assertIs(type(dock["details"]["accessibilityTrusted"]), type(original))
                    self.assertEqual(dock["details"]["dockPid"], 719)
                    self.assertEqual(dock["details"]["bundleVersion"], "2571.1.32.402")
                    self.assertEqual(dock["details"]["cdhash"], "a" * 40)
                    self.assertTrue(dock["details"]["originalSystemDockVerified"])
                    self.assertTrue(dock["summary"].startswith("Apple Dock verified ("))
                self.assertEqual(self.launchctl_calls, [])
                self.assertFalse(self.loaded)

    def test_full_lifecycle_doctor_install_enable_status_policy_disable_rollback_uninstall(self):
        ctrl = self._make_controller()

        # 1. install: initializes default policy (11 protected + 250ms), installs plist, stays fail-closed (0 bootstrap).
        inst = ctrl.install(skip_build=False)
        self.assertTrue(inst["installed"], inst)
        self.assertEqual(inst["exitCode"], 0)
        self.assertFalse(inst["injected"])
        self.assertFalse(inst["gate1Enabled"])
        self.assertEqual(inst["protectedDefaultsCount"], len(DEFAULT_PROTECTED_BUNDLE_IDS))
        self.assertEqual(inst["policy"]["hide_debounce_ms"], 250)
        self.assertEqual(self.launchctl_calls, [])
        self.assertTrue(ctrl.cfg.plist_path.is_file())
        self.assertIn("Fail-closed", format_human(inst))

        # 2. doctor before enable: env ready, admission not yet enabled.
        doc_pre = ctrl.doctor()
        self.assertTrue(doc_pre["environmentReady"], doc_pre)
        self.assertFalse(doc_pre["ready"])
        self.assertEqual(doc_pre["missing"], ["admission"])

        # 3. enable: sets Gate 1, approves real SHA-256 of probe + dylib for com.apple.dock, bootstraps LaunchAgent.
        en = ctrl.enable(note="unit-enable", wait_ready=1.0)
        self.assertTrue(en["enabled"], en)
        self.assertEqual(en["exitCode"], 0)
        self.assertEqual(en["probeSha256"], sha256_file(ctrl.cfg.module_path))
        self.assertEqual(en["dylibSha256"], sha256_file(ctrl.cfg.dylib_path))
        self.assertTrue(any(c[0] == "bootstrap" for c in self.launchctl_calls))

        # 4. doctor after enable: 100% green.
        doc_post = ctrl.doctor()
        self.assertTrue(doc_post["ready"], doc_post)
        self.assertEqual(doc_post["exitCode"], 0)
        self.assertIn("[OK]", format_human(doc_post))

        # 5. status: exposes LaunchAgent, Dock PID, hidden slots, debounce ms, readmissions, observer restarts, RSS, gates.
        st = ctrl.status()
        self.assertEqual(st["exitCode"], 0)
        self.assertTrue(st["launchctl"]["loaded"])
        self.assertEqual(st["daemon"]["watchedDockPid"], 719)
        self.assertEqual(st["daemon"]["hiddenBundles"], ["com.example.App"])
        self.assertEqual(st["daemon"]["hideDebounceMs"], 250)
        self.assertEqual(st["daemon"]["restartReadmissionCount"], 1)
        self.assertEqual(st["daemon"]["observerRestartCount"], 2)
        self.assertEqual(st["daemon"]["daemonRssKb"], 18432)
        self.assertTrue(st["admission"]["env_opt_in"])
        self.assertTrue(st["admission"]["probeAllowed"])
        self.assertTrue(st["admission"]["dylibAllowed"])
        human_st = format_human(st)
        self.assertIn("observerRestarts=2", human_st)
        self.assertIn("rssKb=18432", human_st)

        # 6. policy: update exclude + hide-debounce-ms and show.
        pol_set = ctrl.policy(add_exclude=["com.example.KeepMe"], hide_debounce_ms=420)
        self.assertEqual(pol_set["hide_debounce_ms"], 420)
        self.assertIn("com.example.KeepMe", pol_set["exclude_bundles"])
        pol_rm = ctrl.policy(remove_exclude=["com.example.KeepMe"])
        self.assertNotIn("com.example.KeepMe", pol_rm["exclude_bundles"])
        pol_show = ctrl.policy()
        self.assertEqual(pol_show["action"], "show")
        self.assertEqual(pol_show["hide_debounce_ms"], 420)

        # 7. disable: disables Gate 1 + bootout, preserves installed plist.
        dis = ctrl.disable(wait_stop=1.0)
        self.assertTrue(dis["disabled"], dis)
        self.assertFalse(dis["envOptInAfter"])
        self.assertTrue(dis["plistPreserved"])
        self.assertFalse(self.loaded)

        # 8. re-enable then emergency rollback: env-disable + bootout + remove plist + verify Dock AX health.
        self.assertTrue(ctrl.enable(wait_ready=1.0)["enabled"])
        rb = ctrl.rollback(wait_stop=1.0)
        self.assertTrue(rb["rolledBack"], rb)
        self.assertEqual(rb["exitCode"], 0)
        self.assertTrue(rb["plistRemoved"])
        self.assertEqual(rb["dockPid"], 719)
        self.assertFalse(ctrl.cfg.plist_path.exists())

        # 9. install + uninstall --purge-state cleans runtime files.
        self.assertTrue(ctrl.install(skip_build=True)["installed"])
        ctrl.cfg.stdout_log.write_text("log\n", encoding="utf-8")
        un = ctrl.uninstall(purge_state=True, wait_stop=1.0)
        self.assertTrue(un["uninstalled"], un)
        self.assertTrue(un["plistRemoved"])
        self.assertFalse(ctrl.cfg.stdout_log.exists())

    def test_doctor_missing_prerequisites_gives_remediation_and_cli_json_flag(self):
        ctrl = self._make_controller(sip_ok=False, ar_ok=False, boot_ok=False, frida_ok=False)
        doc = ctrl.doctor()
        self.assertFalse(doc["ready"])
        self.assertEqual(doc["exitCode"], 1)
        for key in ("sip_debugging", "authenticated_root", "boot_args", "frida_venv"):
            self.assertIn(key, doc["missing"])
        self.assertGreaterEqual(len(doc["remediation"]), 4)

        # Verify --json works both before and after subcommand via run_ewctl.
        for argv in (["--json", "policy"], ["policy", "--json"]):
            buf = io.StringIO()
            old = sys.stdout
            sys.stdout = buf
            try:
                rc = run_ewctl(argv, controller_factory=lambda _args: ctrl)
            finally:
                sys.stdout = old
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["command"], "policy")
            self.assertEqual(parsed["hide_debounce_ms"], 250)

    def test_ewctl_shell_wrapper_syntax_and_help(self):
        wrapper = REPO_ROOT / "Scripts" / "ewctl"
        self.assertTrue(wrapper.is_file())
        self.assertTrue(os.access(wrapper, os.X_OK))
        r_syn = subprocess.run(["bash", "-n", str(wrapper)], capture_output=True, text=True, timeout=10)
        self.assertEqual(r_syn.returncode, 0, r_syn.stderr)
        r_help = subprocess.run([str(wrapper), "--help"], capture_output=True, text=True, timeout=10)
        self.assertEqual(r_help.returncode, 0, r_help.stderr)
        for cmd in ("doctor", "install", "enable", "disable", "status", "rollback", "uninstall", "policy"):
            self.assertIn(cmd, r_help.stdout)


class DockDriftCalibrationTests(unittest.TestCase):
    def test_handoff_drift_calibrated_while_target_failures_remain_strict(self):
        zsf_dir = str(REPO_ROOT / "Verification" / "ZeroSlotFixture")
        if zsf_dir not in sys.path:
            sys.path.insert(0, zsf_dir)
        from dock_calibration import calibrate_dock_width, dock_matches_calibrated

        baseline = {
            "dockPid": 29441,
            "totalTileCount": 17,
            "matchedTileCount": 0,
            "minimizedWindowTileCount": 0,
            "slotPresent": False,
            "matchedTiles": [],
            "axListFrame": {"x": 168, "y": 862, "width": 1134, "height": 84},
        }

        # 1. Target present (+68) AND Continuity AXHandoffDockItem arrives (+68) -> passes calibrated check.
        snap_plus_handoff = {
            "dockPid": 29441,
            "totalTileCount": 19,
            "matchedTileCount": 1,
            "minimizedWindowTileCount": 0,
            "slotPresent": True,
            "matchedTiles": [{"bundleId": "com.extensionworkbench.ZeroSlotFixture", "frame": {"width": 68.0, "height": 84.0}}],
            "axListFrame": {"x": 100, "y": 862, "width": 1270, "height": 84},
        }
        cal1 = calibrate_dock_width(baseline, snap_plus_handoff, 1)
        self.assertEqual(cal1["deltaOther"], 1)
        self.assertEqual(cal1["expectedWidth"], 1270.0)
        self.assertTrue(cal1["withinTolerance"])
        self.assertTrue(dock_matches_calibrated(baseline, snap_plus_handoff, 1))

        # 2. Post-quit: target gone (0), Handoff still present (deltaOther=+1, width=1202) -> passes!
        snap_quit_with_handoff = {
            "dockPid": 29441,
            "totalTileCount": 18,
            "matchedTileCount": 0,
            "minimizedWindowTileCount": 0,
            "slotPresent": False,
            "matchedTiles": [],
            "axListFrame": {"x": 134, "y": 862, "width": 1202, "height": 84},
        }
        self.assertTrue(dock_matches_calibrated(baseline, snap_quit_with_handoff, 0))

        # 3. Post-quit: Handoff disappeared relative to baseline (deltaOther=-1, width=1066) -> passes!
        snap_quit_minus_handoff = {
            "dockPid": 29441,
            "totalTileCount": 16,
            "matchedTileCount": 0,
            "minimizedWindowTileCount": 0,
            "slotPresent": False,
            "matchedTiles": [],
            "axListFrame": {"x": 202, "y": 862, "width": 1066, "height": 84},
        }
        self.assertTrue(dock_matches_calibrated(baseline, snap_quit_minus_handoff, 0))

        # 4. Strict failure: target tile width < 32 (mid-animation or fake zero-width hole) MUST fail.
        snap_thin_tile = dict(snap_plus_handoff, matchedTiles=[{"frame": {"width": 12.0, "height": 84.0}}])
        self.assertFalse(dock_matches_calibrated(baseline, snap_thin_tile, 1))

        # 5. Strict failure: uncollapsed gap (width off by +68 > +/-24px tolerance) MUST fail.
        snap_uncollapsed = dict(snap_quit_with_handoff, axListFrame={"x": 100, "y": 862, "width": 1270, "height": 84})
        self.assertFalse(dock_matches_calibrated(baseline, snap_uncollapsed, 0))

        # 6. Strict failure: target slotPresent wrong MUST fail even if width matches.
        snap_wrong_present = dict(snap_quit_with_handoff, slotPresent=True)
        self.assertFalse(dock_matches_calibrated(baseline, snap_wrong_present, 0))


if __name__ == "__main__":
    unittest.main()
