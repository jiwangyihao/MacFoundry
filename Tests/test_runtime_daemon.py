"""Deterministic state-machine tests and Mac M5 fixture-restart live test for ReconcileDaemon.

Offline tests run everywhere without Frida or Dock. The Mac M5 live test uses
the harmless self-built ExecutableMemoryHost fixture and NEVER attaches to Apple Dock.
"""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = REPO_ROOT / "Runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from ew_framework.admission import AdmissionStore
from ew_framework.daemon import ActiveSession, HostIdentity, HostResolver, ReconcileDaemon, SessionBackend
from ew_framework.engine import DOCK_BUNDLE_ID
from ew_framework.probes import IDENTITY_PROBE, ProbeSpec


class FakeResolver(HostResolver):
    def __init__(self, requires_debug=False):
        self.requires_debug_preflight = requires_debug
        self.current = None

    def resolve(self, target_bundle_id):
        return self.current


class FakeBackend(SessionBackend):
    def __init__(self):
        self.fail_times = 0
        self.loaded = []
        self.unloaded = []
        self.alive_map = {}
        self.closed_count = 0

    def load(self, host, spec, expected_sha256, expected_dylib_sha256=None):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("simulated attach failure")
        token = f"sess-{len(self.loaded) + 1}"
        self.alive_map[token] = True
        sess = ActiveSession(
            host=host, module_id=spec.module_id, module_kind=spec.kind,
            code_sha256=expected_sha256, dylib_sha256=expected_dylib_sha256 or "",
            loaded_at="2026-12-13T15:00:00Z",
            receipt={"nativePid": host.pid, "challenge": "fake"},
            handle={"token": token},
        )
        self.loaded.append((host.key, expected_sha256))
        return sess

    def is_alive(self, active):
        return bool(self.alive_map.get(active.handle["token"], False))

    def unload(self, active, reason):
        token = active.handle["token"]
        self.alive_map[token] = False
        self.unloaded.append((active.host.key, reason))
        return {"reason": reason, "sessionDetached": True, "runtimeCacheRemoved": True, "errors": []}

    def close(self):
        self.closed_count += 1
        return {"closed": True, "runtimeCacheRemoved": True}


def make_host(pid, start_time, cdhash="cdhash-v1", target="org.extensionworkbench.TestHost", exe="/tmp/TestHost", preflight_report=None):
    return HostIdentity(
        target_bundle_id=target, pid=pid, uid=os.getuid(),
        start_time=start_time, cdhash=cdhash, executable=exe,
        signing_identifier=target, preflight_report=preflight_report,
    )


class ReconcileDaemonStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = AdmissionStore(self.root / "admission.json")
        self.probe = self.root / "probe.js"
        self.probe.write_text("// probe v1" + chr(10), encoding="utf-8")
        self.target = "org.extensionworkbench.TestHost"
        self.spec = ProbeSpec(module_id="test-mod", kind=IDENTITY_PROBE, module_path=self.probe, target_bundle_id=self.target)
        self.resolver = FakeResolver()
        self.backend = FakeBackend()
        self.now = [100.0]
        self.events_log = self.root / "events.jsonl"
        self.status_file = self.root / "status.json"
        self.daemon = ReconcileDaemon(
            store=self.store, spec=self.spec, resolver=self.resolver, backend=self.backend,
            max_consecutive_failures=3, backoff_base=1.0, backoff_max=4.0,
            events_path=self.events_log, status_path=self.status_file,
            clock=lambda: self.now[0],
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_and_single_gate_deny_produce_zero_loads_even_across_restarts(self):
        self.resolver.current = make_host(101, "100.0")
        r1 = self.daemon.reconcile_once()
        self.assertFalse(r1["admitted"])
        self.assertEqual(r1["action"], "denied")
        self.assertEqual(self.daemon.counters["loadAttempts"], 0)
        # Enable Gate 1 only -> still denied.
        self.store.env_enable()
        r2 = self.daemon.reconcile_once()
        self.assertFalse(r2["admitted"])
        self.assertEqual(self.daemon.counters["loadAttempts"], 0)
        # Restart host while denied -> still 0 loads.
        self.resolver.current = make_host(102, "200.0")
        self.daemon.reconcile_once()
        self.assertEqual(self.daemon.counters["loadAttempts"], 0)
        # Approve Gate 2 but disable Gate 1 -> still 0 loads.
        self.store.env_disable()
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        r3 = self.daemon.reconcile_once()
        self.assertFalse(r3["admitted"])
        self.assertEqual(r3["decision"]["code"], "env_not_opted_in")
        self.assertEqual(self.daemon.counters["loadAttempts"], 0)

    def test_idempotent_same_host_and_reload_on_pid_or_start_time_restart(self):
        self.store.env_enable()
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        # Host absent -> no load.
        self.assertEqual(self.daemon.reconcile_once()["action"], "host_absent")
        self.assertEqual(self.daemon.counters["loadAttempts"], 0)
        # Host A starts -> loads once.
        self.resolver.current = make_host(100, "100.000001")
        r_load = self.daemon.reconcile_once()
        self.assertEqual(r_load["action"], "loaded")
        self.assertEqual(self.daemon.counters["loadAttempts"], 1)
        # Same host identity -> idempotent, zero duplicate loads.
        r_idem = self.daemon.reconcile_once()
        self.assertEqual(r_idem["action"], "already_loaded")
        self.assertEqual(self.daemon.counters["loadAttempts"], 1)
        self.assertEqual(self.daemon.counters["idempotentSkips"], 1)
        # Host restarts with new PID -> unloads old and reloads.
        self.resolver.current = make_host(200, "200.000002")
        r_re1 = self.daemon.reconcile_once()
        self.assertEqual(r_re1["action"], "reloaded")
        self.assertEqual(self.daemon.counters["hostRestarts"], 1)
        self.assertEqual(self.daemon.counters["loadAttempts"], 2)
        self.assertEqual(self.daemon.counters["unloadSuccesses"], 1)
        self.assertEqual(self.daemon.active.host.pid, 200)
        # Same PID reused with new start_time -> detected as restart and reloaded.
        self.resolver.current = make_host(200, "300.000003")
        r_re2 = self.daemon.reconcile_once()
        self.assertEqual(r_re2["action"], "reloaded")
        self.assertEqual(self.daemon.counters["hostRestarts"], 2)
        self.assertEqual(self.daemon.counters["loadAttempts"], 3)
        self.assertEqual(self.daemon.counters["unloadSuccesses"], 2)

    def test_revoke_and_env_disable_immediately_unload_and_block_future_restarts(self):
        self.store.env_enable()
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        self.resolver.current = make_host(100, "100.0")
        self.assertEqual(self.daemon.reconcile_once()["action"], "loaded")
        self.assertIsNotNone(self.daemon.active)
        # Revoke while running -> immediate unload.
        self.store.revoke_module("test-mod", target_bundle_id=self.target)
        r_rev = self.daemon.reconcile_once()
        self.assertEqual(r_rev["action"], "unloaded_denied")
        self.assertEqual(r_rev["decision"]["code"], "module_revoked")
        self.assertIsNone(self.daemon.active)
        self.assertEqual(self.daemon.counters["unloadSuccesses"], 1)
        # Host restarts after revoke -> strictly 0 new loads.
        self.resolver.current = make_host(200, "200.0")
        self.assertEqual(self.daemon.reconcile_once()["action"], "denied")
        self.assertEqual(self.daemon.counters["loadAttempts"], 1)
        # Re-approve -> loads on new host, then env-disable -> immediate unload + 0 loads on next restart.
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        self.assertEqual(self.daemon.reconcile_once()["action"], "reloaded")
        self.assertEqual(self.daemon.counters["hostRestarts"], 1)
        self.assertEqual(self.daemon.counters["loadAttempts"], 2)
        self.store.env_disable()
        r_dis = self.daemon.reconcile_once()
        self.assertEqual(r_dis["action"], "unloaded_denied")
        self.assertEqual(r_dis["decision"]["code"], "env_not_opted_in")
        self.assertIsNone(self.daemon.active)
        self.resolver.current = make_host(300, "300.0")
        self.assertEqual(self.daemon.reconcile_once()["action"], "denied")
        self.assertEqual(self.daemon.counters["loadAttempts"], 2)

    def test_corrupt_store_missing_store_and_sha_drift_fail_closed_and_unload(self):
        self.store.env_enable()
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        self.resolver.current = make_host(100, "100.0")
        self.assertEqual(self.daemon.reconcile_once()["action"], "loaded")
        # SHA drift on disk -> immediate unload.
        self.probe.write_text("// drifted bytes" + chr(10), encoding="utf-8")
        r_drift = self.daemon.reconcile_once()
        self.assertEqual(r_drift["action"], "unloaded_denied")
        self.assertEqual(r_drift["decision"]["code"], "sha256_mismatch")
        self.assertIsNone(self.daemon.active)
        # Re-approve new SHA -> reloads.
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        self.assertEqual(self.daemon.reconcile_once()["action"], "loaded")
        # Corrupt store on disk -> immediate unload & 0 new loads.
        self.store.path.write_text("{corrupt json", encoding="utf-8")
        r_corrupt = self.daemon.reconcile_once()
        self.assertEqual(r_corrupt["action"], "unloaded_denied")
        self.assertTrue(r_corrupt["decision"]["storeCorrupt"])
        self.assertIsNone(self.daemon.active)
        self.resolver.current = make_host(200, "200.0")
        self.daemon.reconcile_once()
        self.assertEqual(self.daemon.counters["loadAttempts"], 2)
        # Missing store -> denied, 0 loads.
        self.store.path.unlink()
        r_missing = self.daemon.reconcile_once()
        self.assertEqual(r_missing["action"], "denied")
        self.assertEqual(self.daemon.counters["loadAttempts"], 2)

    def test_bounded_backoff_and_circuit_breaker_reset_on_host_restart(self):
        self.store.env_enable()
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        self.resolver.current = make_host(100, "100.0")
        self.backend.fail_times = 3
        self.assertEqual(self.daemon.reconcile_once()["action"], "load_failed")
        self.assertEqual(self.daemon.counters["loadAttempts"], 1)
        # Within 1s backoff window -> skip without calling backend.
        self.now[0] = 100.5
        self.assertEqual(self.daemon.reconcile_once()["action"], "backoff_wait")
        self.assertEqual(self.daemon.counters["loadAttempts"], 1)
        # At t=101.0 -> 2nd attempt fails, backoff doubles to 2s (until 103.0).
        self.now[0] = 101.0
        self.assertEqual(self.daemon.reconcile_once()["action"], "load_failed")
        self.assertEqual(self.daemon.counters["loadAttempts"], 2)
        self.now[0] = 102.0
        self.assertEqual(self.daemon.reconcile_once()["action"], "backoff_wait")
        # At t=103.0 -> 3rd failure trips circuit breaker.
        self.now[0] = 103.0
        self.assertEqual(self.daemon.reconcile_once()["action"], "circuit_opened")
        self.assertTrue(self.daemon.circuit_open)
        self.assertEqual(self.daemon.counters["circuitTrips"], 1)
        # Even much later on the same host, circuit stays open -> 0 extra attempts.
        self.now[0] = 500.0
        self.assertEqual(self.daemon.reconcile_once()["action"], "circuit_open")
        self.assertEqual(self.daemon.counters["loadAttempts"], 3)
        # New host restart resets circuit breaker and loads cleanly.
        self.resolver.current = make_host(200, "200.0")
        self.assertEqual(self.daemon.reconcile_once()["action"], "reloaded")
        self.assertFalse(self.daemon.circuit_open)
        self.assertEqual(self.daemon.counters["loadAttempts"], 4)
        self.assertEqual(self.daemon.counters["loadSuccesses"], 1)

    def test_circuit_breaker_resets_on_new_readiness_token_and_dedups_skip_events(self):
        self.store.env_enable()
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        self.resolver.current = make_host(100, "100.0")
        token_state = [None]
        token_calls = [0]
        def _fake_readiness(spec):
            token_calls[0] += 1
            return token_state[0]
        self.backend.readiness_token = _fake_readiness
        self.backend.fail_times = 3
        self.assertEqual(self.daemon.reconcile_once()["action"], "load_failed")
        self.now[0] = 101.0
        self.assertEqual(self.daemon.reconcile_once()["action"], "load_failed")
        self.now[0] = 103.0
        self.assertEqual(self.daemon.reconcile_once()["action"], "circuit_opened")
        # Repeated skips while still unready emit only one circuit_open_skip event.
        for step in range(5):
            self.now[0] = 110.0 + step
            self.assertEqual(self.daemon.reconcile_once()["action"], "circuit_open")
        events = [json.loads(line) for line in self.events_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        skip_events = [e for e in events if e["event"] == "circuit_open_skip"]
        self.assertEqual(len(skip_events), 1)
        # Once a fresh observer session readiness token appears on the same host, recover cleanly.
        token_state[0] = (9999, "9999.0", 1)
        self.now[0] = 120.0
        res = self.daemon.reconcile_once()
        self.assertEqual(res["action"], "loaded")
        self.assertFalse(self.daemon.circuit_open)
        self.assertEqual(self.daemon.counters["loadSuccesses"], 1)
        # Steady-state already_loaded cycle must not call readiness_token.
        calls_after_load = token_calls[0]
        self.assertEqual(self.daemon.reconcile_once()["action"], "already_loaded")
        self.assertEqual(token_calls[0], calls_after_load)

    def test_normal_load_skips_readiness_token_and_incomplete_broker_returns_none(self):
        from ew_framework import app_observer_session
        self.store.env_enable()
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        self.resolver.current = make_host(100, "100.0")
        token_calls = [0]
        self.backend.readiness_token = lambda spec: (token_calls.__setitem__(0, token_calls[0] + 1), (1, "1.0", 1))[1]
        self.assertEqual(self.daemon.reconcile_once()["action"], "loaded")
        self.assertEqual(self.daemon.reconcile_once()["action"], "already_loaded")
        self.assertEqual(token_calls[0], 0)
        orig_reg = app_observer_session._registration
        try:
            app_observer_session._registration = lambda ready=True: {"broker": {}, "generation": 1}
            self.assertIsNone(app_observer_session.ready_session_token())
            app_observer_session._registration = lambda ready=True: {"broker": {"pid": None, "startTime": None}, "generation": None}
            self.assertIsNone(app_observer_session.ready_session_token())
            app_observer_session._registration = lambda ready=True: {"broker": {"pid": 42, "startTime": ""}, "generation": 1}
            self.assertIsNone(app_observer_session.ready_session_token())
            app_observer_session._registration = lambda ready=True: {"broker": {"pid": 42, "startTime": "100.0"}, "generation": 2}
            self.assertEqual(app_observer_session.ready_session_token(), (42, "100.0", 2))
        finally:
            app_observer_session._registration = orig_reg

    def test_circuit_breaker_resets_on_dylib_sha_change(self):
        from ew_framework.probes import DOCK_ZERO_SLOT
        dylib = self.root / "libew_dock_zero_slot_arm64e.dylib"
        dylib.write_bytes(b"DYLIB_V1")
        self.store.env_enable()
        self.store.approve_module("dzs-probe", self.target, module_path=self.probe, module_kind=DOCK_ZERO_SLOT)
        self.store.approve_module("dzs-dylib", self.target, module_path=dylib, module_kind=DOCK_ZERO_SLOT)
        self.resolver.current = make_host(100, "100.0")
        spec = ProbeSpec("dzs-probe", DOCK_ZERO_SLOT, self.probe, self.target, dylib_module_id="dzs-dylib", dylib_path=dylib)
        d = ReconcileDaemon(
            store=self.store, spec=spec, resolver=self.resolver, backend=self.backend,
            max_consecutive_failures=3, backoff_base=1.0, backoff_max=4.0,
            events_path=self.root / "dzs-events.jsonl", status_path=self.root / "dzs-status.json",
            clock=lambda: self.now[0],
        )
        self.backend.fail_times = 3
        self.assertEqual(d.reconcile_once()["action"], "load_failed")
        self.now[0] = 101.0
        self.assertEqual(d.reconcile_once()["action"], "load_failed")
        self.now[0] = 103.0
        self.assertEqual(d.reconcile_once()["action"], "circuit_opened")
        self.assertTrue(d.circuit_open)
        # Updating only dylib (probe unchanged, same host PID) resets circuit and loads.
        dylib.write_bytes(b"DYLIB_V2")
        self.store.approve_module("dzs-dylib", self.target, module_path=dylib, module_kind=DOCK_ZERO_SLOT)
        self.now[0] = 110.0
        res = d.reconcile_once()
        self.assertEqual(res["action"], "loaded")
        self.assertFalse(d.circuit_open)
        self.assertEqual(d.counters["loadSuccesses"], 1)

    def test_watch_graceful_shutdown_unloads_and_logs_events_and_cli_sigterm(self):
        self.store.env_enable()
        self.store.approve_module("test-mod", self.target, module_path=self.probe)
        self.resolver.current = make_host(100, "100.0")
        res = self.daemon.watch(interval=0.01, max_cycles=3, install_signals=False)
        self.assertIsNone(self.daemon.active)
        self.assertEqual(res["reason"], "max_cycles_reached")
        self.assertEqual(self.backend.closed_count, 1)
        self.assertEqual(self.daemon.counters["loadSuccesses"], 1)
        self.assertEqual(self.daemon.counters["unloadSuccesses"], 1)
        status = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(status["lastAction"], "stopped")
        self.assertIsNone(status["activeSession"])
        events = [json.loads(line) for line in self.events_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        names = [e["event"] for e in events]
        self.assertIn("daemon_started", names)
        self.assertIn("loaded", names)
        self.assertIn("session_unloaded", names)
        self.assertIn("daemon_stopped", names)
        # CLI watch subprocess cleanly handles SIGTERM and writes stopped status.
        cli_events = self.root / "cli-events.jsonl"
        cli_status = self.root / "cli-status.json"
        denied_store = self.root / "denied.json"
        env = {**os.environ, "PYTHONPATH": str(RUNTIME_DIR)}
        proc = subprocess.Popen(
            [sys.executable, "-m", "ew_framework", "watch", "--store", str(denied_store),
             "--module-id", "test-mod", "--target", self.target, "--module-path", str(self.probe),
             "--executable-path", str(self.root / "nonexistent"), "--interval", "0.05",
             "--events-log", str(cli_events), "--status-file", str(cli_status)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not cli_status.is_file():
                time.sleep(0.05)
            self.assertTrue(cli_status.is_file(), "CLI watch did not write initial status")
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, err)
            final = json.loads(out)
            self.assertTrue(final["reason"].startswith("signal_"))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

    def test_preflight_debug_env_gate_blocks_when_sip_debug_restricted(self):
        self.store.env_enable()
        self.store.approve_module("test-mod", DOCK_BUNDLE_ID, module_path=self.probe)
        resolver = FakeResolver(requires_debug=True)
        restricted_report = {
            "observations": {"sip": {"state": "enabled", "exitStatus": 0, "output": "enabled"}},
        }
        resolver.current = make_host(719, "100.0", target=DOCK_BUNDLE_ID, preflight_report=restricted_report)
        d = ReconcileDaemon(
            store=self.store,
            spec=ProbeSpec("test-mod", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID),
            resolver=resolver, backend=self.backend,
        )
        res = d.reconcile_once()
        self.assertEqual(res["action"], "env_not_debug_ready")
        self.assertEqual(d.counters["loadAttempts"], 0)


def _spawn_fixture(executable):
    proc = subprocess.Popen(
        [str(executable)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1,
    )
    ready_sel = select.select([proc.stdout], [], [], 5.0)[0]
    if not ready_sel:
        proc.kill()
        raise RuntimeError("ExecutableMemoryHost did not become ready")
    line = proc.stdout.readline()
    reply = json.loads(line)
    if reply.get("ready") is not True or reply.get("pid") != proc.pid:
        proc.kill()
        raise RuntimeError(f"Unexpected fixture readiness: {reply}")
    return proc


def _ping_fixture(proc):
    proc.stdin.write("ping" + chr(10))
    proc.stdin.flush()
    if not select.select([proc.stdout], [], [], 5.0)[0]:
        raise RuntimeError("Fixture heartbeat timeout")
    return json.loads(proc.stdout.readline())


def _stop_fixture(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.stdin.write("quit" + chr(10))
            proc.stdin.flush()
            proc.wait(timeout=3)
    except Exception:
        proc.kill()
        proc.wait(timeout=2)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            stream.close()
        except Exception:
            pass


def _wait_status(status_path, predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        if status_path.is_file():
            try:
                last = json.loads(status_path.read_text(encoding="utf-8"))
                if predicate(last):
                    return last
            except Exception:
                pass
        time.sleep(0.08)
    raise AssertionError(f"Timed out waiting for daemon status condition; last={last}")


@unittest.skipUnless(
    sys.platform == "darwin" and os.environ.get("EW_RUN_FIXTURE_DAEMON_LIVE") == "1",
    "Set EW_RUN_FIXTURE_DAEMON_LIVE=1 on macOS with Frida venv to run real ExecutableMemoryHost restart integration test",
)
class MacExecutableHostRestartIntegrationTest(unittest.TestCase):
    """Real Mac M5 daemon test on harmless ExecutableMemoryHost; zero Dock attachment."""

    def test_restart_auto_reload_live_revoke_unload_and_zero_post_revoke_loads(self):
        fixture_bin = REPO_ROOT / "build/frida-verification/ExecutableMemoryHost"
        if not fixture_bin.is_file():
            build = subprocess.run(
                ["make", "-f", "Verification/Frida/build.mk", "build/frida-verification/ExecutableMemoryHost"],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertTrue(fixture_bin.is_file())
        probe_js = REPO_ROOT / "Verification/Frida/IdentityProbe.js"
        target_id = "org.extensionworkbench.ExecutableMemoryFixture"
        caches_before = sorted(str(p) for p in Path("/tmp").glob("ew-frida-*"))
        dock_pid_before = subprocess.run(["/usr/bin/pgrep", "-x", "Dock"], capture_output=True, text=True, timeout=5).stdout.strip()
        env = {**os.environ, "PYTHONPATH": str(RUNTIME_DIR)}
        with tempfile.TemporaryDirectory(prefix="ew-daemon-live-") as tmpdir:
            root = Path(tmpdir)
            store_path = root / "admission.json"
            events_log = root / "events.jsonl"
            status_file = root / "status.json"
            store = AdmissionStore(store_path)
            store.env_enable(note="fixture daemon live integration test")
            store.approve_module("fixture-identity", target_id, module_path=probe_js, module_kind=IDENTITY_PROBE)
            host1 = host2 = host3 = daemon_proc = None
            try:
                # 1. Start ExecutableMemoryHost #1 and launch real watch daemon.
                host1 = _spawn_fixture(fixture_bin)
                self.assertEqual(_ping_fixture(host1)["heartbeat"], 1)
                daemon_proc = subprocess.Popen(
                    [sys.executable, "-m", "ew_framework", "watch",
                     "--store", str(store_path), "--repo-root", str(REPO_ROOT),
                     "--module-id", "fixture-identity", "--target", target_id,
                     "--module-path", str(probe_js), "--kind", IDENTITY_PROBE,
                     "--executable-path", str(fixture_bin), "--interval", "0.15",
                     "--events-log", str(events_log), "--status-file", str(status_file)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                )
                st1 = _wait_status(
                    status_file,
                    lambda s: (s.get("activeSession") or {}).get("host", {}).get("pid") == host1.pid and s["counters"]["loadSuccesses"] == 1,
                )
                self.assertEqual(st1["activeSession"]["receipt"]["nativePid"], host1.pid)
                self.assertEqual(_ping_fixture(host1)["heartbeat"], 2)
                # Verify idempotency across multiple cycles on the same PID.
                time.sleep(0.45)
                st1_idem = json.loads(status_file.read_text(encoding="utf-8"))
                self.assertEqual(st1_idem["counters"]["loadAttempts"], 1)
                self.assertGreaterEqual(st1_idem["counters"]["idempotentSkips"], 1)

                # 2. Restart host (#1 -> #2) and verify automatic re-admission & reload.
                _stop_fixture(host1)
                host1 = None
                host2 = _spawn_fixture(fixture_bin)
                self.assertEqual(_ping_fixture(host2)["heartbeat"], 1)
                st2 = _wait_status(
                    status_file,
                    lambda s: (s.get("activeSession") or {}).get("host", {}).get("pid") == host2.pid and s["counters"]["loadSuccesses"] == 2,
                )
                self.assertEqual(st2["activeSession"]["receipt"]["nativePid"], host2.pid)
                self.assertEqual(st2["counters"]["loadAttempts"], 2)
                self.assertEqual(_ping_fixture(host2)["heartbeat"], 2)

                # 3. Revoke module live -> verify immediate clean unload while host #2 stays healthy.
                rev = store.revoke_module("fixture-identity", target_bundle_id=target_id, note="live revoke test")
                self.assertEqual(rev["revokedCount"], 1)
                st3 = _wait_status(
                    status_file,
                    lambda s: s.get("activeSession") is None and s.get("lastAction") in ("unloaded_denied", "denied") and s["counters"]["unloadSuccesses"] >= 2,
                )
                self.assertEqual(st3["lastDecision"]["code"], "module_revoked")
                self.assertEqual(_ping_fixture(host2)["heartbeat"], 3)

                # 4. Restart host again (#2 -> #3) after revoke -> strictly 0 new load attempts.
                _stop_fixture(host2)
                host2 = None
                host3 = _spawn_fixture(fixture_bin)
                self.assertEqual(_ping_fixture(host3)["heartbeat"], 1)
                time.sleep(0.65)
                st4 = json.loads(status_file.read_text(encoding="utf-8"))
                self.assertIsNone(st4["activeSession"])
                self.assertEqual(st4["counters"]["loadAttempts"], 2)
                self.assertEqual(_ping_fixture(host3)["heartbeat"], 2)

                # 5. Graceful SIGTERM shutdown of watch daemon.
                daemon_proc.send_signal(signal.SIGTERM)
                out, err = daemon_proc.communicate(timeout=8)
                self.assertEqual(daemon_proc.returncode, 0, err)
                final = json.loads(out)
                self.assertEqual(final["status"]["counters"]["loadAttempts"], 2)
                self.assertEqual(final["status"]["counters"]["loadSuccesses"], 2)
                self.assertEqual(_ping_fixture(host3)["heartbeat"], 3)
                events = [json.loads(l) for l in events_log.read_text(encoding="utf-8").splitlines() if l.strip()]
                ev_names = [e["event"] for e in events]
                self.assertIn("loaded", ev_names)
                self.assertIn("session_unloaded", ev_names)
                self.assertIn("daemon_stopped", ev_names)
            finally:
                if daemon_proc is not None and daemon_proc.poll() is None:
                    daemon_proc.terminate()
                    try:
                        daemon_proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        daemon_proc.kill()
                        daemon_proc.wait(timeout=2)
                _stop_fixture(host1)
                _stop_fixture(host2)
                _stop_fixture(host3)
        caches_after = sorted(str(p) for p in Path("/tmp").glob("ew-frida-*"))
        self.assertEqual(sorted(set(caches_after) - set(caches_before)), [])
        dock_pid_after = subprocess.run(["/usr/bin/pgrep", "-x", "Dock"], capture_output=True, text=True, timeout=5).stdout.strip()
        self.assertEqual(dock_pid_before, dock_pid_after)


if __name__ == "__main__":
    unittest.main()
