"""Unit tests for ZeroSlotPolicyStore, user LaunchAgent lifecycle, and Dock P1->P2 streaming readmission.

Never attaches to or restarts real Apple Dock and never modifies real ~/Library/LaunchAgents.
Uses isolated temporary directories and injectable launchctl/backend boundaries.
"""
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = REPO_ROOT / "Runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from ew_framework.admission import AdmissionStore, ValidationError
from ew_framework.daemon import ActiveSession, HostIdentity, HostResolver, ReconcileDaemon, SessionBackend
from ew_framework.engine import DOCK_BUNDLE_ID, DOCK_EXECUTABLE
from ew_framework.launchagent import (
    DEFAULT_SERVICE_LABEL,
    LaunchAgentManager,
    ServiceConfig,
    build_launchagent_plist,
    parse_launchctl_print,
    validate_service_label,
)
from ew_framework.policy import DEFAULT_PROTECTED_BUNDLE_IDS, PolicyCorruptionError, ZeroSlotPolicyStore
from ew_framework.probes import DOCK_ZERO_SLOT, ProbeSpec


class ZeroSlotPolicyBoundaries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.policy = ZeroSlotPolicyStore(self.root / "zero_slot_policy.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_protected_bundles_are_never_hidden_even_if_in_include_list(self):
        expected_protected = {
            "com.apple.finder", "com.apple.dock", "com.apple.Terminal",
            "com.tencent.xinWeChat", "com.microsoft.edgemac", "com.tern.Tern",
            "com.tern.app", "so.stencil.tern", "com.googlecode.iterm2",
            "com.apple.systempreferences", "com.apple.SystemSettings",
        }
        self.assertEqual(set(DEFAULT_PROTECTED_BUNDLE_IDS), expected_protected)
        for bid in DEFAULT_PROTECTED_BUNDLE_IDS:
            dec = self.policy.evaluate_bundle(bid, "hide")
            self.assertFalse(dec.allow_hide, bid)
            self.assertEqual(dec.code, "protected_default")
        # Even under scoped mode with explicit include, protected defaults stay protected.
        self.policy.update(mode="scoped", add_include=["com.tencent.xinWeChat", "so.stencil.tern", "com.example.App"])
        self.assertFalse(self.policy.evaluate_bundle("com.tencent.xinWeChat", "hide").allow_hide)
        self.assertFalse(self.policy.evaluate_bundle("so.stencil.tern", "hide").allow_hide)
        self.assertTrue(self.policy.evaluate_bundle("com.example.App", "hide").allow_hide)
        self.assertFalse(self.policy.evaluate_bundle("com.example.Other", "hide").allow_hide)
        # Non-hide observer decisions never hide.
        for obs in ("show", "unknown", "invalid", None):
            self.assertFalse(self.policy.evaluate_bundle("com.example.App", obs).allow_hide)

    def test_policy_set_persistence_permissions_cli_and_corrupt_fail_closed(self):
        st = self.policy.update(mode="all_non_pinned", add_exclude=["com.example.KeepVisible"], add_include=["com.example.App"])
        self.assertEqual(st["mode"], "all_non_pinned")
        self.assertIn("com.example.KeepVisible", st["exclude_bundles"])
        self.assertEqual(stat.S_IMODE(self.policy.path.stat().st_mode), 0o600)
        self.assertFalse(self.policy.evaluate_bundle("com.example.KeepVisible", "hide").allow_hide)
        self.assertTrue(self.policy.evaluate_bundle("com.example.NormalApp", "hide").allow_hide)
        # Wildcards rejected.
        with self.assertRaises(ValidationError):
            self.policy.update(add_exclude=["*"])
        # Corrupt JSON fails closed (0 hides allowed) and blocks silent update without --reset.
        self.policy.path.write_text("{broken json", encoding="utf-8")
        dec = self.policy.evaluate_bundle("com.example.NormalApp", "hide")
        self.assertFalse(dec.allow_hide)
        self.assertTrue(dec.store_corrupt)
        self.assertEqual(dec.code, "policy_store_corrupt")
        with self.assertRaises(PolicyCorruptionError):
            self.policy.update(mode="scoped")
        # CLI policy-show returns 4 on corrupt, policy-set --reset recovers cleanly.
        env = {**os.environ, "PYTHONPATH": str(RUNTIME_DIR)}
        parg = ["--policy-file", str(self.policy.path)]
        r_bad = subprocess.run([sys.executable, "-m", "ew_framework", "policy-show", *parg], capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r_bad.returncode, 4)
        r_rst = subprocess.run([sys.executable, "-m", "ew_framework", "policy-set", *parg, "--reset", "--mode", "scoped", "--add-include", "com.example.ScopedApp"], capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r_rst.returncode, 0, r_rst.stderr)
        parsed = json.loads(r_rst.stdout)
        self.assertEqual(parsed["mode"], "scoped")
        self.assertEqual(parsed["include_bundles"], ["com.example.ScopedApp"])
        r_rm = subprocess.run([sys.executable, "-m", "ew_framework", "policy-set", *parg, "--remove-include", "com.example.ScopedApp", "--add-exclude", "com.example.NoHide"], capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r_rm.returncode, 0, r_rm.stderr)
        parsed2 = json.loads(r_rm.stdout)
        self.assertEqual(parsed2["include_bundles"], [])
        self.assertEqual(parsed2["exclude_bundles"], ["com.example.NoHide"])


class LaunchAgentServiceBoundaries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.la_dir = self.root / "LaunchAgents"
        self.log_dir = self.root / "Logs"
        self.state_dir = self.root / "State"
        self.probe_js = self.root / "DockZeroSlotProbe.js"
        self.probe_js.write_text("// dzs probe" + chr(10), encoding="utf-8")
        self.dylib = self.root / "libew_dock_zero_slot_arm64e.dylib"
        self.dylib.write_bytes(b"FAKE_DZS_DYLIB")
        self.obs = self.root / "space-observer"
        self.obs.write_bytes(b"FAKE_OBS")
        self.cfg = ServiceConfig(
            label="com.extensionworkbench.dock-watch.test",
            repo_root=REPO_ROOT,
            python_executable=Path(sys.executable),
            launch_agents_dir=self.la_dir,
            log_dir=self.log_dir,
            state_dir=self.state_dir,
            module_path=self.probe_js,
            dylib_path=self.dylib,
            space_observer_path=self.obs,
        ).resolved()

    def tearDown(self):
        self.tmp.cleanup()

    def test_plist_structure_and_darwin_plutil_lint(self):
        with self.assertRaises(ValidationError):
            validate_service_label("bad label *")
        mgr = LaunchAgentManager(self.cfg, uid_fn=lambda: 501)
        res = mgr.install()
        self.assertTrue(res["installed"], res)
        self.assertEqual(res["plutilLintExitCode"], 0)
        self.assertEqual(res["domain"], "gui/501")
        self.assertTrue(self.cfg.plist_path.is_file())
        data = plistlib.loads(self.cfg.plist_path.read_bytes())
        self.assertEqual(data["Label"], "com.extensionworkbench.dock-watch.test")
        self.assertEqual(data["KeepAlive"], {"SuccessfulExit": False})
        self.assertIn("watch", data["ProgramArguments"])
        self.assertIn("--policy-file", data["ProgramArguments"])
        self.assertIn("PYTHONPATH", data["EnvironmentVariables"])
        self.assertIn("EW_STATE_PATH", data["EnvironmentVariables"])
        self.assertIn("EW_POLICY_PATH", data["EnvironmentVariables"])
        # Verify primary Scripts/macfoundry CLI wrapper and Scripts/ewctl compatibility symlink.
        mf_script = REPO_ROOT / "Scripts/macfoundry"
        ew_link = REPO_ROOT / "Scripts/ewctl"
        self.assertTrue(mf_script.is_file())
        self.assertTrue(ew_link.is_symlink())
        self.assertEqual(subprocess.run(["bash", "-n", str(mf_script)], capture_output=True, text=True, timeout=5).returncode, 0)
        hlp = subprocess.run(["bash", str(mf_script), "--help"], capture_output=True, text=True, timeout=5)
        self.assertEqual(hlp.returncode, 0)
        self.assertIn("rollback", hlp.stdout)

    def test_service_start_refuses_without_dual_gate_approval_and_zero_bootstrap(self):
        lc_calls = []
        def fake_lc(args):
            lc_calls.append(list(args))
            return 1, "", "not loaded"
        mgr = LaunchAgentManager(self.cfg, launchctl_fn=fake_lc, plutil_fn=lambda p: (0, "OK", ""), uid_fn=lambda: 501)
        mgr.install()
        # 1. Default store (no opt-in, no approval) -> exit 3, 0 bootstrap calls.
        r0 = mgr.start(wait_ready=0.0)
        self.assertFalse(r0["started"])
        self.assertEqual(r0["exitCode"], 3)
        self.assertEqual(r0["bootstrapCalls"], 0)
        self.assertEqual(lc_calls, [])
        # 2. Gate 1 enabled + probe only (missing dylib) -> still denied, 0 bootstrap.
        store = AdmissionStore(self.cfg.store_path)
        store.env_enable()
        store.approve_module(self.cfg.module_id, DOCK_BUNDLE_ID, module_path=self.probe_js, module_kind=DOCK_ZERO_SLOT)
        r1 = mgr.start(wait_ready=0.0)
        self.assertFalse(r1["started"])
        self.assertEqual(r1["exitCode"], 3)
        self.assertEqual(lc_calls, [])
        # 3. Corrupt policy store even with both Gate 1 & Gate 2 approved -> exit 4, 0 bootstrap.
        store.approve_module(self.cfg.dylib_module_id, DOCK_BUNDLE_ID, module_path=self.dylib, module_kind=DOCK_ZERO_SLOT)
        self.cfg.policy_path.write_text("{corrupt", encoding="utf-8")
        r2 = mgr.start(wait_ready=0.0)
        self.assertFalse(r2["started"])
        self.assertEqual(r2["exitCode"], 4)
        self.assertEqual(lc_calls, [])

    def test_service_start_status_stop_rollback_and_uninstall_order(self):
        store = AdmissionStore(self.cfg.store_path)
        store.env_enable()
        store.approve_module(self.cfg.module_id, DOCK_BUNDLE_ID, module_path=self.probe_js, module_kind=DOCK_ZERO_SLOT)
        store.approve_module(self.cfg.dylib_module_id, DOCK_BUNDLE_ID, module_path=self.dylib, module_kind=DOCK_ZERO_SLOT)
        state = {"loaded": False, "pid": None, "events": []}
        def fake_lc(args):
            cmd = args[0]
            state["events"].append(cmd)
            if cmd == "bootstrap":
                state["loaded"] = True
                state["pid"] = 4242
                self.cfg.status_path.parent.mkdir(parents=True, exist_ok=True)
                self.cfg.status_path.write_text(json.dumps({"watchedDockPid": 719, "loaded": True, "hiddenBundles": ["com.example.App"], "lastAction": "loaded", "counters": {"reconcileCycles": 2, "restartReadmissionCount": 1}}), encoding="utf-8")
                return 0, "", ""
            if cmd == "bootout":
                state["loaded"] = False
                state["pid"] = None
                return 0, "", ""
            if cmd == "print":
                if state["loaded"]:
                    return 0, f"state = running" + chr(10) + f"pid = {state['pid']}" + chr(10) + "last exit code = 0", ""
                return 113, "", "Could not find service"
            return 1, "", "unknown"
        kills = []
        mgr = LaunchAgentManager(
            self.cfg, launchctl_fn=fake_lc, plutil_fn=lambda p: (0, "OK", ""),
            pid_alive_fn=lambda pid: state["loaded"] and pid == state["pid"],
            preflight_fn=lambda: {"host": {"pid": 719}},
            health_fn=lambda pid: {"pid": pid, "axTrusted": True, "axError": 0, "responsive": True},
            dock_kill_fn=lambda pid: (kills.append(pid) or 0),
            caches_fn=lambda: [], uid_fn=lambda: 501,
        )
        self.assertTrue(mgr.install()["installed"])
        st_start = mgr.start(wait_ready=1.0)
        self.assertTrue(st_start["started"])
        self.assertEqual(st_start["bootstrapCalls"], 1)
        st = mgr.status()
        self.assertTrue(st["launchctl"]["loaded"])
        self.assertEqual(st["launchctl"]["pid"], 4242)
        self.assertEqual(st["daemon"]["watchedDockPid"], 719)
        self.assertEqual(st["daemon"]["hiddenBundles"], ["com.example.App"])
        self.assertEqual(st["daemon"]["restartReadmissionCount"], 1)
        # Rollback: 1) env_disable, 2) bootout, 3) remove plist, 4) Dock AX healthy -> 0 kill.
        rb = mgr.rollback(wait_stop=1.0, check_dock_health=True)
        self.assertTrue(rb["rolledBack"], rb)
        self.assertFalse(AdmissionStore(self.cfg.store_path).status()["env_opt_in"])
        self.assertTrue(rb["daemonExited"])
        self.assertTrue(rb["plistRemoved"])
        self.assertFalse(self.cfg.plist_path.exists())
        self.assertFalse(rb["dockRecoveryAttempted"])
        self.assertEqual(kills, [])
        self.assertEqual([s["step"] for s in rb["steps"]], ["env_disable", "stop_daemon", "remove_plist", "dock_health_check"])
        # Rollback bounded recovery triggers ONLY when Dock AX is confirmed unresponsive (-25204).
        health_seq = iter([{"pid": 719, "axTrusted": True, "axError": -25204, "responsive": False}, {"pid": 888, "axTrusted": True, "axError": 0, "responsive": True}])
        pf_seq = iter([{"host": {"pid": 719}}, {"host": {"pid": 888}}])
        mgr_rec = LaunchAgentManager(
            self.cfg, launchctl_fn=fake_lc, plutil_fn=lambda p: (0, "OK", ""),
            pid_alive_fn=lambda pid: False, preflight_fn=lambda: next(pf_seq),
            health_fn=lambda pid: next(health_seq), dock_kill_fn=lambda pid: (kills.append(pid) or 0),
            caches_fn=lambda: [], uid_fn=lambda: 501,
        )
        rb2 = mgr_rec.rollback(wait_stop=0.5, check_dock_health=True)
        self.assertTrue(rb2["rolledBack"], rb2)
        self.assertTrue(rb2["dockRecoveryAttempted"])
        self.assertEqual(kills, [719])
        # Uninstall preserves ledger and purges runtime files only when --purge-state is True.
        mgr.install()
        self.cfg.events_path.write_text("{}" + chr(10), encoding="utf-8")
        u = mgr.uninstall(purge_state=True, wait_stop=0.5)
        self.assertTrue(u["uninstalled"])
        self.assertTrue(u["ledgerPreserved"])
        self.assertTrue(self.cfg.store_path.is_file())
        self.assertFalse(self.cfg.status_path.exists())
        self.assertFalse(self.cfg.events_path.exists())

    def test_service_start_restarts_loaded_daemon_stuck_in_circuit_open(self):
        store = AdmissionStore(self.cfg.store_path)
        store.env_enable()
        store.approve_module(self.cfg.module_id, DOCK_BUNDLE_ID, module_path=self.probe_js, module_kind=DOCK_ZERO_SLOT)
        store.approve_module(self.cfg.dylib_module_id, DOCK_BUNDLE_ID, module_path=self.dylib, module_kind=DOCK_ZERO_SLOT)
        state = {"loaded": True, "pid": 50621, "events": []}
        self.cfg.status_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.status_path.write_text(json.dumps({
            "watchedDockPid": 719,
            "loaded": False,
            "lastAction": "circuit_open",
            "circuitBreaker": {"open": True, "consecutiveFailures": 5},
            "writerIdentity": {"pid": 50621},
            "counters": {"reconcileCycles": 999},
        }), encoding="utf-8")
        def fake_lc(args):
            cmd = args[0]
            state["events"].append(cmd)
            if cmd == "bootout":
                state["loaded"] = False
                state["pid"] = None
                return 0, "", ""
            if cmd == "bootstrap":
                state["loaded"] = True
                state["pid"] = 77777
                self.cfg.status_path.write_text(json.dumps({
                    "watchedDockPid": 719,
                    "loaded": True,
                    "lastAction": "loaded",
                    "circuitBreaker": {"open": False, "consecutiveFailures": 0},
                    "writerIdentity": {"pid": 77777},
                    "counters": {"reconcileCycles": 1},
                }), encoding="utf-8")
                return 0, "", ""
            if cmd == "print":
                if state["loaded"]:
                    return 0, f"state = running\npid = {state['pid']}\nlast exit code = 0", ""
                return 113, "", "Could not find service"
            return 1, "", "unknown"
        mgr = LaunchAgentManager(
            self.cfg, launchctl_fn=fake_lc, plutil_fn=lambda p: (0, "OK", ""),
            pid_alive_fn=lambda pid: state["loaded"] and pid == state["pid"],
            caches_fn=lambda: [], uid_fn=lambda: 501,
        )
        mgr.install()
        res = mgr.start(wait_ready=1.0)
        self.assertTrue(res["started"])
        self.assertTrue(res["restartedFromCircuitOpen"])
        self.assertEqual(res["bootstrapCalls"], 1)
        self.assertIn("bootout", state["events"])
        self.assertIn("bootstrap", state["events"])
        self.assertEqual(res["status"]["launchctl"]["pid"], 77777)
        self.assertTrue(res["status"]["daemon"]["loaded"])

    def test_service_start_ignores_stale_circuit_open_status_from_prior_pid(self):
        store = AdmissionStore(self.cfg.store_path)
        store.env_enable()
        store.approve_module(self.cfg.module_id, DOCK_BUNDLE_ID, module_path=self.probe_js, module_kind=DOCK_ZERO_SLOT)
        store.approve_module(self.cfg.dylib_module_id, DOCK_BUNDLE_ID, module_path=self.dylib, module_kind=DOCK_ZERO_SLOT)
        state = {"loaded": True, "pid": 88888, "events": []}
        self.cfg.status_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.status_path.write_text(json.dumps({
            "watchedDockPid": 719,
            "loaded": False,
            "lastAction": "circuit_open",
            "circuitBreaker": {"open": True, "consecutiveFailures": 5},
            "writerIdentity": {"pid": 50621},
            "counters": {"reconcileCycles": 999},
        }), encoding="utf-8")
        def fake_lc(args):
            cmd = args[0]
            state["events"].append(cmd)
            if cmd == "bootout":
                state["loaded"] = False
                state["pid"] = None
                return 0, "", ""
            if cmd == "bootstrap":
                state["loaded"] = True
                state["pid"] = 99999
                return 0, "", ""
            if cmd == "print":
                if state["loaded"]:
                    return 0, f"state = running\npid = {state['pid']}\nlast exit code = 0", ""
                return 113, "", "Could not find service"
            return 1, "", "unknown"
        mgr = LaunchAgentManager(
            self.cfg, launchctl_fn=fake_lc, plutil_fn=lambda p: (0, "OK", ""),
            pid_alive_fn=lambda pid: state["loaded"] and pid == state["pid"],
            caches_fn=lambda: [], uid_fn=lambda: 501,
        )
        mgr.install()
        res = mgr.start(wait_ready=0.05)
        self.assertTrue(res["started"])
        self.assertFalse(res["restartedFromCircuitOpen"])
        self.assertEqual(res["bootstrapCalls"], 0)
        self.assertNotIn("bootout", state["events"])
        self.assertEqual(res["status"]["launchctl"]["pid"], 88888)


class _FakeDockResolver(HostResolver):
    requires_debug_preflight = True

    def __init__(self):
        self.current = None

    def resolve(self, target_bundle_id):
        return self.current


class _FakeZeroSlotStreamingBackend(SessionBackend):
    def __init__(self, policy_store):
        self.policy_store = policy_store
        self.loads = []
        self.unloads = []
        self.closed = 0

    def load(self, host, spec, expected_sha256, expected_dylib_sha256=None):
        self.loads.append((host.pid, expected_sha256, expected_dylib_sha256))
        return ActiveSession(
            host=host, module_id=spec.module_id, module_kind=spec.kind,
            code_sha256=expected_sha256, dylib_sha256=expected_dylib_sha256 or "",
            loaded_at="2026-12-14T00:00:00Z", receipt={"loaded": True, "nativePid": host.pid},
            handle={"alive": True, "hidden": set()},
        )

    def simulate_observer_event(self, active, bundle, decision):
        pdec = self.policy_store.evaluate_bundle(bundle, decision)
        hidden = active.handle["hidden"]
        if decision == "hide" and pdec.allow_hide:
            hidden.add(bundle)
        elif decision == "show" or (bundle in hidden and not pdec.allow_hide):
            hidden.discard(bundle)

    def is_alive(self, active):
        return bool(active.handle["alive"])

    def hidden_bundles(self, active):
        return sorted(active.handle["hidden"])

    def sync_policy(self, active, policy_store):
        hidden = active.handle["hidden"]
        restored = []
        for b in list(hidden):
            if not policy_store.evaluate_bundle(b, "hide").allow_hide:
                hidden.discard(b)
                restored.append(b)
        return {"restored": restored}

    def unload(self, active, reason):
        restored = len(active.handle["hidden"])
        active.handle["hidden"].clear()
        active.handle["alive"] = False
        res = {
            "reason": reason, "restoredCount": restored, "dlcloseAttempted": True,
            "dlcloseReturn": 0, "stillResidentAfterDlclose": False,
            "postUnloadRPCRejected": True, "sessionDetached": True, "observerStopped": True, "errors": [],
        }
        self.unloads.append((active.host.pid, res))
        return res

    def close(self):
        self.closed += 1
        return {"closed": True, "runtimeCacheRemoved": True}


def _dock_host(pid, start_time):
    report = {
        "observations": {
            "sip": {"state": "custom", "exitStatus": 0, "output": "Debugging Restrictions: disabled" + chr(10) + "Kext Signing: enabled"},
            "authenticatedRoot": {"state": "enabled", "exitStatus": 0, "output": "enabled"},
        }
    }
    return HostIdentity(
        target_bundle_id=DOCK_BUNDLE_ID, pid=pid, uid=501, start_time=start_time,
        cdhash="91d1d61bfde7bc9265248b6277734fdb38852f7e", executable=DOCK_EXECUTABLE,
        signing_identifier=DOCK_BUNDLE_ID, preflight_report=report,
    )


class DockRestartReadmissionAndRevokeTests(unittest.TestCase):
    def test_dock_pid_p1_to_p2_auto_readmission_policy_sync_and_revoke_restore_dlclose(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = AdmissionStore(root / "admission.json")
            pstore = ZeroSlotPolicyStore(root / "zero_slot_policy.json")
            probe = root / "DockZeroSlotProbe.js"
            probe.write_text("// dzs probe" + chr(10), encoding="utf-8")
            dylib = root / "libew_dock_zero_slot_arm64e.dylib"
            dylib.write_bytes(b"FAKE_DZS_ARM64E")
            store.env_enable()
            store.approve_module("dock-zero-slot-probe", DOCK_BUNDLE_ID, module_path=probe, module_kind=DOCK_ZERO_SLOT)
            store.approve_module("dock-zero-slot-dylib", DOCK_BUNDLE_ID, module_path=dylib, module_kind=DOCK_ZERO_SLOT)
            resolver = _FakeDockResolver()
            backend = _FakeZeroSlotStreamingBackend(pstore)
            spec = ProbeSpec("dock-zero-slot-probe", DOCK_ZERO_SLOT, probe, DOCK_BUNDLE_ID, dylib_module_id="dock-zero-slot-dylib", dylib_path=dylib)
            daemon = ReconcileDaemon(store=store, spec=spec, resolver=resolver, backend=backend, policy_store=pstore, status_path=root / "status.json", events_path=root / "events.jsonl")
            # 1. Dock P1 starts -> loads and respects protected list.
            resolver.current = _dock_host(719, "1797168107.375756")
            self.assertEqual(daemon.reconcile_once()["action"], "loaded")
            backend.simulate_observer_event(daemon.active, "com.tencent.xinWeChat", "hide")
            backend.simulate_observer_event(daemon.active, "com.example.AppA", "hide")
            backend.simulate_observer_event(daemon.active, "com.example.Unknown", "unknown")
            st1 = daemon.snapshot_status()
            self.assertEqual(st1["watchedDockPid"], 719)
            self.assertEqual(st1["hiddenBundles"], ["com.example.AppA"])
            self.assertEqual(st1["restartReadmissionCount"], 0)
            # 2. Dock restarts P1 (719) -> brief absent -> P2 (1402) -> automatic re-admission.
            resolver.current = None
            self.assertEqual(daemon.reconcile_once()["action"], "host_absent")
            self.assertEqual(len(backend.unloads), 1)
            resolver.current = _dock_host(1402, "1797169000.123456")
            r_p2 = daemon.reconcile_once()
            self.assertEqual(r_p2["action"], "reloaded")
            st2 = daemon.snapshot_status()
            self.assertEqual(st2["watchedDockPid"], 1402)
            self.assertEqual(st2["restartReadmissionCount"], 1)
            self.assertEqual(len(backend.loads), 2)
            # 3. Live policy exclude restores hidden app on next tick without restart.
            backend.simulate_observer_event(daemon.active, "com.example.AppA", "hide")
            backend.simulate_observer_event(daemon.active, "com.example.AppB", "hide")
            self.assertEqual(daemon.snapshot_status()["hiddenBundles"], ["com.example.AppA", "com.example.AppB"])
            pstore.update(add_exclude=["com.example.AppA"])
            self.assertEqual(daemon.reconcile_once()["action"], "already_loaded")
            self.assertEqual(daemon.snapshot_status()["hiddenBundles"], ["com.example.AppB"])
            # 4. Live revoke immediately restores remaining hidden slots + dlclose + post-unload RPC reject.
            store.revoke_module("dock-zero-slot-dylib", target_bundle_id=DOCK_BUNDLE_ID)
            r_rev = daemon.reconcile_once()
            self.assertEqual(r_rev["action"], "unloaded_denied")
            self.assertIsNone(daemon.active)
            last_pid, last_ul = backend.unloads[-1]
            self.assertEqual(last_pid, 1402)
            self.assertEqual(last_ul["restoredCount"], 1)
            self.assertTrue(last_ul["dlcloseAttempted"])
            self.assertEqual(last_ul["dlcloseReturn"], 0)
            self.assertFalse(last_ul["stillResidentAfterDlclose"])
            self.assertTrue(last_ul["postUnloadRPCRejected"])
            # 5. Subsequent Dock restart P2 -> P3 after revoke guarantees 0 new load attempts.
            resolver.current = _dock_host(1999, "1797170000.000000")
            self.assertEqual(daemon.reconcile_once()["action"], "denied")
            self.assertEqual(len(backend.loads), 2)
            daemon.shutdown(reason="test_done")
            self.assertEqual(backend.closed, 1)


if __name__ == "__main__":
    unittest.main()
