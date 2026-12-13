"""Deterministic boundary tests for ExtensionWorkbench two-gate runtime framework.

Never attaches to or restarts Dock, never imports Frida, and isolates all state
files inside temporary directories.
"""
from contextlib import contextmanager
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = REPO_ROOT / "Runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from ew_framework.admission import (
    AdmissionStore,
    StoreCorruptionError,
    ValidationError,
    sha256_file,
    validate_bundle_id,
    validate_module_id,
)
from ew_framework.engine import (
    DOCK_BUNDLE_ID,
    DOCK_EXECUTABLE,
    FrameworkEngine,
    FRAMEWORK_IPS_TOKENS,
    classify_ips_reports,
    environment_debugging_ready,
    restart_needed,
    same_host,
    same_policy,
)
from ew_framework.probes import (
    DOCK_ZERO_SLOT,
    IDENTITY_PROBE,
    NATIVE_DYLIB_PROBE,
    READ_ONLY_HOOK_PROBE,
    ProbeSpec,
    classify_dylib_result,
    evaluate_hook_delta,
    verify_hook_identity,
    verify_identity_receipt,
    verify_uninstall_result,
)


def sample_preflight(pid=719, started=1797168107, cdhash="91d1d61bfde7bc9265248b6277734fdb38852f7e", sip_state="custom", sip_output=None):
    if sip_output is None:
        sip_output = "System Integrity Protection status: unknown (Custom Configuration)." + chr(10) + "Debugging Restrictions: disabled" + chr(10) + "Kext Signing: enabled" + chr(10) + "Kernel Integrity Protections: enabled"
    return {
        "schemaVersion": 1,
        "system": {"productVersion": "27.2.1", "buildVersion": "26B131"},
        "observations": {
            "sip": {"state": sip_state, "exitStatus": 0, "output": sip_output},
            "authenticatedRoot": {"state": "enabled", "exitStatus": 0, "output": "Authenticated Root status: enabled"},
            "accessibilityTrusted": True,
        },
        "host": {
            "requestedBundleIdentifier": DOCK_BUNDLE_ID,
            "pid": pid,
            "uid": os.getuid(),
            "startSeconds": started,
            "startMicroseconds": 375756,
            "cdhash": cdhash,
            "bundleVersion": "2571.1.32.402",
            "executablePath": DOCK_EXECUTABLE,
            "originalSystemDockVerified": True,
            "identityStableDuringObservation": True,
            "appleAnchorSatisfied": True,
            "identityVerified": True,
        },
        "errors": [],
    }


@contextmanager
def fake_short_cache():
    info = {"shortRuntimeCache": "/tmp/ew-frida-fake", "runtimeCacheRemoved": False}
    try:
        yield info
    finally:
        info["runtimeCacheRemoved"] = True


class TwoGateAdmissionBoundaries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = AdmissionStore(self.root / "admission.json")
        self.probe = self.root / "IdentityProbe.js"
        self.probe.write_text("// test probe v1" + chr(10), encoding="utf-8")
        self.probe_sha = sha256_file(self.probe)
        self.dylib = self.root / "libew_test_arm64e.dylib"
        self.dylib.write_bytes(b"FAKE_ARM64E_DYLIB_V1")
        self.dylib_sha = sha256_file(self.dylib)

    def tearDown(self):
        self.tmp.cleanup()

    def _engine_with_spies(self, worker_fn=None, health_after=None, after_preflight=None):
        calls = {"preflight": 0, "health": 0, "task_port": 0, "worker": 0, "recovery_signal": 0, "recovery_launch": 0, "amfi": 0}
        before_obs = sample_preflight()

        def fake_preflight(target, directory, label):
            calls["preflight"] += 1
            if label == "after" and after_preflight is not None:
                return copy.deepcopy(after_preflight)
            return copy.deepcopy(before_obs)

        def fake_health(pid, directory, label):
            calls["health"] += 1
            if label == "health-after" and health_after is not None:
                return dict(health_after)
            return {"pid": pid, "axTrusted": True, "axError": 0, "responsive": True}

        def fake_task_port(pid, directory, label):
            calls["task_port"] += 1
            return 0, {"taskPortAcquired": True, "machResult": 0, "portReleaseResult": 0, "sameDockProcessAfterQuery": True}

        def default_worker(spec, adapter, before, source_text, challenge, directory, cache_info, timeout, evidence):
            calls["worker"] += 1
            if worker_fn is not None:
                return worker_fn(spec, adapter, before, source_text, challenge, directory, cache_info, timeout, evidence)
            state = {
                "completed": True, "attachAttempts": 1, "scriptLoadAttempts": 1,
                "receiptCalls": 1, "statusCalls": 0, "dlopenAttempts": 0, "teardownCalls": 0,
                "scriptUnloadAttempts": 1, "detachAttempts": 1, "sessionDetached": True,
                "receiptVerified": True, "postUnloadRPC": {"rejected": True, "error": "script has been destroyed"},
            }
            return state, {"failure": None, "workerExitCode": 0, "workerReaped": True, "workerStopActions": []}

        def fake_signal(pid, directory):
            calls["recovery_signal"] += 1
            return 0

        def fake_launch(directory):
            calls["recovery_launch"] += 1
            return 0

        def fake_amfi(directory, dylib_name, pid):
            calls["amfi"] += 1
            return {"captured": True, "exitCode": 0, "matchedLineCount": 1, "lines": ["Library Validation rejected"]}

        engine = FrameworkEngine(
            store=self.store,
            repo_root=REPO_ROOT,
            preflight_fn=fake_preflight,
            bootargs_fn=lambda d, l: (0, "-arm64e_preview_abi"),
            health_fn=fake_health,
            task_port_fn=fake_task_port,
            worker_fn=default_worker,
            recovery_signal_fn=fake_signal,
            recovery_launch_fn=fake_launch,
            ips_fn=lambda: [],
            amfi_fn=fake_amfi,
            cache_cm_factory=fake_short_cache,
        )
        return engine, calls

    def test_default_deny_blocks_before_any_probe_or_worker(self):
        decision = self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        self.assertFalse(decision.allowed)
        self.assertFalse(decision.gate1_env_opt_in)
        self.assertFalse(decision.gate2_module_approved)
        self.assertEqual(decision.code, "env_not_opted_in")
        engine, calls = self._engine_with_spies()
        spec = ProbeSpec(module_id="dock-identity", kind=IDENTITY_PROBE, module_path=self.probe, target_bundle_id=DOCK_BUNDLE_ID)
        evidence = engine.execute(spec)
        self.assertFalse(evidence["completed"])
        self.assertFalse(evidence["admitted"])
        self.assertEqual(evidence["stage"], "admission")
        self.assertEqual(evidence["worker"]["attachAttempts"], 0)
        self.assertEqual(evidence["worker"]["scriptLoadAttempts"], 0)
        self.assertEqual(calls, {"preflight": 0, "health": 0, "task_port": 0, "worker": 0, "recovery_signal": 0, "recovery_launch": 0, "amfi": 0})

    def test_single_gate_env_only_denies_with_zero_attempts(self):
        self.store.env_enable(note="owner test")
        decision = self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        self.assertFalse(decision.allowed)
        self.assertTrue(decision.gate1_env_opt_in)
        self.assertFalse(decision.gate2_module_approved)
        self.assertEqual(decision.code, "module_not_approved")
        engine, calls = self._engine_with_spies()
        evidence = engine.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID))
        self.assertFalse(evidence["admitted"])
        self.assertEqual(calls["worker"], 0)
        self.assertEqual(calls["preflight"], 0)
        self.assertEqual(calls["task_port"], 0)

    def test_single_gate_module_only_denies_even_when_sip_debug_disabled(self):
        # Gate 1 must never be inferred from SIP/AX observations.
        self.assertTrue(environment_debugging_ready(sample_preflight()))
        self.store.approve_module("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        decision = self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        self.assertFalse(decision.allowed)
        self.assertFalse(decision.gate1_env_opt_in)
        self.assertTrue(decision.gate2_module_approved)
        self.assertEqual(decision.code, "env_not_opted_in")
        engine, calls = self._engine_with_spies()
        evidence = engine.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID))
        self.assertFalse(evidence["admitted"])
        self.assertEqual(calls["worker"], 0)
        self.assertEqual(calls["preflight"], 0)

    def test_sha256_drift_and_wrong_target_deny_with_zero_attempts(self):
        self.store.env_enable()
        self.store.approve_module("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        wrong_target = self.store.evaluate("dock-identity", "com.apple.finder", module_path=self.probe)
        self.assertFalse(wrong_target.allowed)
        self.assertEqual(wrong_target.code, "module_not_approved")
        self.probe.write_text("// drifted module bytes" + chr(10), encoding="utf-8")
        drifted = self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        self.assertFalse(drifted.allowed)
        self.assertEqual(drifted.code, "sha256_mismatch")
        self.assertEqual(drifted.approved_sha256, self.probe_sha)
        self.assertNotEqual(drifted.actual_sha256, self.probe_sha)
        engine, calls = self._engine_with_spies()
        evidence = engine.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID))
        self.assertFalse(evidence["admitted"])
        self.assertEqual(calls["worker"], 0)

    def test_toctou_mid_flight_file_drift_blocks_before_worker(self):
        self.store.env_enable()
        self.store.approve_module("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        calls = {"worker": 0}
        def mutate_during_task_port(pid, directory, label):
            self.probe.write_text("// tampered after admission" + chr(10), encoding="utf-8")
            return 0, {"taskPortAcquired": True, "machResult": 0, "portReleaseResult": 0, "sameDockProcessAfterQuery": True}
        engine = FrameworkEngine(
            store=self.store, repo_root=REPO_ROOT,
            preflight_fn=lambda t, d, l: sample_preflight(),
            bootargs_fn=lambda d, l: (0, "-arm64e_preview_abi"),
            health_fn=lambda p, d, l: {"pid": p, "axTrusted": True, "axError": 0, "responsive": True},
            task_port_fn=mutate_during_task_port,
            worker_fn=lambda *a, **kw: calls.__setitem__("worker", calls["worker"] + 1),
            ips_fn=lambda: [], cache_cm_factory=fake_short_cache,
        )
        evidence = engine.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID))
        self.assertFalse(evidence["completed"])
        self.assertEqual(evidence["failure"]["stage"], "toctou-rehash")
        self.assertEqual(calls["worker"], 0)

    def test_wildcards_empty_and_malformed_targets_are_rejected(self):
        self.store.env_enable()
        bad_targets = ["", "*", "com.apple.*", "com.apple.dock com.apple.finder", "../com.apple.dock", "dock", "com.apple.?"]
        for bad in bad_targets:
            with self.subTest(target=bad):
                with self.assertRaises(ValidationError):
                    validate_bundle_id(bad)
                with self.assertRaises(ValidationError):
                    self.store.approve_module("dock-identity", bad, code_sha256=self.probe_sha)
                decision = self.store.evaluate("dock-identity", bad, module_path=self.probe)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.code, "invalid_request")
        for bad_mod in ("", "*", "../bad", "a/b", "mod name"):
            with self.subTest(module_id=bad_mod):
                with self.assertRaises(ValidationError):
                    validate_module_id(bad_mod)

    def test_revocation_and_env_disable_block_with_zero_attempts(self):
        self.store.env_enable()
        self.store.approve_module("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        self.assertTrue(self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe).allowed)
        revoked = self.store.revoke_module("dock-identity", target_bundle_id=DOCK_BUNDLE_ID, note="owner revoked")
        self.assertEqual(revoked["revokedCount"], 1)
        dec = self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.code, "module_revoked")
        engine, calls = self._engine_with_spies()
        ev = engine.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID))
        self.assertFalse(ev["admitted"])
        self.assertEqual(calls["worker"], 0)
        self.assertEqual(calls["preflight"], 0)
        # Re-approve then disable Gate 1.
        self.store.approve_module("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        self.assertTrue(self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe).allowed)
        self.store.env_disable(note="turn off")
        dec2 = self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        self.assertFalse(dec2.allowed)
        self.assertEqual(dec2.code, "env_not_opted_in")
        # Re-enable and test --all-targets revocation.
        self.store.env_enable()
        self.store.approve_module("dock-identity", "com.apple.finder", module_path=self.probe)
        all_rev = self.store.revoke_module("dock-identity", all_targets=True)
        self.assertEqual(all_rev["revokedCount"], 2)
        self.assertFalse(self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe).allowed)

    def test_corrupt_store_fails_closed_and_refuses_silent_overwrite(self):
        corrupt_cases = [
            "{not valid json",
            json.dumps({"schemaVersion": 1, "env_opt_in": "true", "approvals": {}}),
            json.dumps({"schemaVersion": 99, "env_opt_in": True, "approvals": {}}),
            json.dumps({"schemaVersion": 1, "env_opt_in": True, "approvals": {"m::*": {"module_id": "m", "target_bundle_id": "*", "code_sha256": self.probe_sha, "module_kind": "identity_probe", "status": "approved"}}}),
        ]
        for payload in corrupt_cases:
            with self.subTest(payload=payload[:40]):
                self.store.path.write_text(payload, encoding="utf-8")
                dec = self.store.evaluate("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
                self.assertFalse(dec.allowed)
                self.assertTrue(dec.store_corrupt)
                self.assertEqual(dec.code, "store_corrupt")
                st = self.store.status()
                self.assertTrue(st["corrupt"])
                self.assertFalse(st["env_opt_in"])
                with self.assertRaises(StoreCorruptionError):
                    self.store.env_enable()
                engine, calls = self._engine_with_spies()
                ev = engine.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID))
                self.assertFalse(ev["admitted"])
                self.assertEqual(calls["worker"], 0)
                self.assertEqual(calls["preflight"], 0)

    def test_dual_gate_pass_executes_identity_readonly_hook_and_native_dylib(self):
        self.store.env_enable(note="approved test session")
        self.store.approve_module("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe, module_kind=IDENTITY_PROBE)
        engine, calls = self._engine_with_spies()
        ev_id = engine.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID), output_dir=self.root / "out")
        self.assertTrue(ev_id["completed"], ev_id)
        self.assertTrue(ev_id["admitted"])
        self.assertTrue(ev_id["productionAdmissionAssessed"])
        self.assertEqual(calls["worker"], 1)
        self.assertEqual(calls["recovery_signal"], 0)
        self.assertTrue(Path(ev_id["evidenceFile"]).is_file())

        # Read-only hook probe: verifies duplex trigger & uninstall contract.
        hook_js = self.root / "ReadOnlyHookProbe.js"
        hook_js.write_text("// hook probe" + chr(10), encoding="utf-8")
        self.store.approve_module("dock-readonly-hook", DOCK_BUNDLE_ID, module_path=hook_js, module_kind=READ_ONLY_HOOK_PROBE)
        def hook_worker(spec, adapter, before, source_text, challenge, directory, cache_info, timeout, evidence):
            evidence["healthTrigger"] = {"pid": 719, "axTrusted": True, "axError": 0, "responsive": True}
            delta = evaluate_hook_delta(
                {"protocolVersion": 1, "readOnly": True, "mutatedArgsOrReturn": False, "hookInstalled": True, "hookActive": True, "targetModule": "HIServices", "targetSymbol": "AXSerializeCFType", "totalHits": 0},
                {"protocolVersion": 1, "readOnly": True, "mutatedArgsOrReturn": False, "hookInstalled": True, "hookActive": True, "targetModule": "HIServices", "targetSymbol": "AXSerializeCFType", "totalHits": 3},
            )
            return {
                "completed": True, "attachAttempts": 1, "scriptLoadAttempts": 1, "receiptCalls": 1,
                "statusCalls": 2, "dlopenAttempts": 0, "teardownCalls": 1, "scriptUnloadAttempts": 1,
                "detachAttempts": 1, "hookDelta": delta, "hookHitVerified": True,
                "postUnloadRPC": {"rejected": True, "error": "script has been destroyed"},
            }, {"failure": None, "workerExitCode": 0, "workerReaped": True, "workerStopActions": []}
        engine_hook, calls_hook = self._engine_with_spies(worker_fn=hook_worker)
        ev_hook = engine_hook.execute(ProbeSpec("dock-readonly-hook", READ_ONLY_HOOK_PROBE, hook_js, DOCK_BUNDLE_ID))
        self.assertTrue(ev_hook["completed"], ev_hook)
        self.assertEqual(ev_hook["worker"]["hookDelta"]["deltaHits"], 3)
        self.assertEqual(calls_hook["worker"], 1)

        # Native dylib probe: requires BOTH loader script and native dylib approvals.
        loader_js = self.root / "NativeDylibProbe.js"
        loader_js.write_text("// dylib loader" + chr(10), encoding="utf-8")
        self.store.approve_module("dock-dylib-loader", DOCK_BUNDLE_ID, module_path=loader_js, module_kind=NATIVE_DYLIB_PROBE)
        # Missing dylib approval must still deny with 0 worker attempts.
        engine_deny, calls_deny = self._engine_with_spies()
        ev_deny = engine_deny.execute(ProbeSpec("dock-dylib-loader", NATIVE_DYLIB_PROBE, loader_js, DOCK_BUNDLE_ID, dylib_module_id="dock-dylib-bin", dylib_path=self.dylib))
        self.assertFalse(ev_deny["admitted"])
        self.assertEqual(ev_deny["failure"]["code"], "module_not_approved")
        self.assertEqual(calls_deny["worker"], 0)
        # Approve dylib too -> rejected_by_dlopen captures honest classification & AMFI logs.
        self.store.approve_module("dock-dylib-bin", DOCK_BUNDLE_ID, module_path=self.dylib, module_kind=NATIVE_DYLIB_PROBE)
        def dylib_rejected_worker(spec, adapter, before, source_text, challenge, directory, cache_info, timeout, evidence):
            cls = classify_dylib_result({"protocolVersion": 1, "loaded": False, "dlerror": "code signature invalid for Library Validation"}, before["host"], challenge, str(self.dylib))
            return {
                "completed": True, "attachAttempts": 1, "scriptLoadAttempts": 1, "receiptCalls": 1,
                "statusCalls": 0, "dlopenAttempts": 1, "teardownCalls": 0, "scriptUnloadAttempts": 1,
                "detachAttempts": 1, "classification": cls,
            }, {"failure": None, "workerExitCode": 0, "workerReaped": True, "workerStopActions": []}
        engine_rej, calls_rej = self._engine_with_spies(worker_fn=dylib_rejected_worker)
        ev_rej = engine_rej.execute(ProbeSpec("dock-dylib-loader", NATIVE_DYLIB_PROBE, loader_js, DOCK_BUNDLE_ID, dylib_module_id="dock-dylib-bin", dylib_path=self.dylib))
        self.assertTrue(ev_rej["completed"], ev_rej)
        self.assertEqual(ev_rej["dylibOutcome"], "rejected_by_dlopen")
        self.assertFalse(ev_rej["dylibLoaded"])
        self.assertEqual(calls_rej["amfi"], 1)
        # Loaded dylib case verifies dylib-authored receipt & dlclose residency reporting.
        def dylib_loaded_worker(spec, adapter, before, source_text, challenge, directory, cache_info, timeout, evidence):
            cls = classify_dylib_result({
                "protocolVersion": 1, "loaded": True, "dlcloseAttempted": True, "dlcloseReturn": 0,
                "stillResidentAfterDlclose": False, "postDlcloseNoloadHandle": None,
                "symbolAddress": "0x104001000", "symbolError": None, "moduleReturnCode": 0,
                "moduleReceipt": {"protocolVersion": 1, "challenge": challenge, "modulePid": before["host"]["pid"], "moduleUid": before["host"]["uid"], "architecture": "arm64e", "dliFbase": "0x104000000", "dliFname": str(self.dylib.resolve())},
            }, before["host"], challenge, str(self.dylib))
            return {
                "completed": True, "attachAttempts": 1, "scriptLoadAttempts": 1, "receiptCalls": 1,
                "statusCalls": 0, "dlopenAttempts": 1, "teardownCalls": 0, "scriptUnloadAttempts": 1,
                "detachAttempts": 1, "classification": cls,
            }, {"failure": None, "workerExitCode": 0, "workerReaped": True, "workerStopActions": []}
        engine_ok, calls_ok = self._engine_with_spies(worker_fn=dylib_loaded_worker)
        ev_ok = engine_ok.execute(ProbeSpec("dock-dylib-loader", NATIVE_DYLIB_PROBE, loader_js, DOCK_BUNDLE_ID, dylib_module_id="dock-dylib-bin", dylib_path=self.dylib))
        self.assertTrue(ev_ok["completed"], ev_ok)
        self.assertEqual(ev_ok["dylibOutcome"], "loaded_and_probed")
        self.assertTrue(ev_ok["dylibLoaded"])
        self.assertEqual(calls_ok["amfi"], 0)

    def test_scoped_recovery_only_signals_instrumented_unresponsive_original(self):
        self.store.env_enable()
        self.store.approve_module("dock-identity", DOCK_BUNDLE_ID, module_path=self.probe)
        unresponsive = {"pid": 719, "axTrusted": True, "axError": -25204, "responsive": False}
        engine, calls = self._engine_with_spies(health_after=unresponsive)
        ev = engine.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID))
        self.assertFalse(ev["completed"])
        self.assertTrue(ev["recovery"]["attempted"])
        self.assertEqual(calls["recovery_signal"], 1)
        # Replacement Dock PID must NEVER be signaled even if unresponsive.
        replacement = sample_preflight(pid=888, started=1797169000)
        engine2, calls2 = self._engine_with_spies(health_after=unresponsive, after_preflight=replacement)
        ev2 = engine2.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID))
        self.assertFalse(ev2["completed"])
        self.assertFalse(ev2["recovery"]["attempted"])
        self.assertEqual(calls2["recovery_signal"], 0)
        # Untrusted AX must NEVER trigger recovery kill.
        engine3, calls3 = self._engine_with_spies(health_after={"pid": 719, "axTrusted": False, "axError": -25204, "responsive": False})
        ev3 = engine3.execute(ProbeSpec("dock-identity", IDENTITY_PROBE, self.probe, DOCK_BUNDLE_ID))
        self.assertFalse(ev3["recovery"]["attempted"])
        self.assertEqual(calls3["recovery_signal"], 0)

    def test_cli_lifecycle_and_fail_closed_exit_codes(self):
        env = {**os.environ, "PYTHONPATH": str(RUNTIME_DIR)}
        store_arg = ["--store", str(self.store.path)]
        def cli(*args):
            return subprocess.run([sys.executable, "-m", "ew_framework", *args], capture_output=True, text=True, env=env, timeout=10)
        # Default evaluate -> exit 3 (denied).
        r0 = cli("evaluate", *store_arg, "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(self.probe))
        self.assertEqual(r0.returncode, 3, r0.stderr)
        self.assertFalse(json.loads(r0.stdout)["allowed"])
        # Approve + enable -> evaluate exits 0.
        self.assertEqual(cli("env-enable", *store_arg).returncode, 0)
        self.assertEqual(cli("module-approve", *store_arg, "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(self.probe)).returncode, 0)
        r1 = cli("evaluate", *store_arg, "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(self.probe))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertTrue(json.loads(r1.stdout)["allowed"])
        # Status reports active approval.
        rs = cli("status", *store_arg)
        self.assertEqual(rs.returncode, 0)
        st = json.loads(rs.stdout)
        self.assertTrue(st["env_opt_in"])
        self.assertEqual(len(st["approvals"]), 1)
        # Revoke -> evaluate exits 3 and run exits 1 with 0 attach.
        self.assertEqual(cli("module-revoke", *store_arg, "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID).returncode, 0)
        r2 = cli("evaluate", *store_arg, "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(self.probe))
        self.assertEqual(r2.returncode, 3)
        rr = cli("run", *store_arg, "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(self.probe))
        self.assertEqual(rr.returncode, 1)
        ev = json.loads(rr.stdout)
        self.assertFalse(ev["admitted"])
        self.assertEqual(ev["worker"]["attachAttempts"], 0)
        # Wildcard target -> exit 2.
        rw = cli("module-approve", *store_arg, "--module-id", "dock-identity", "--target", "*", "--sha256", self.probe_sha)
        self.assertEqual(rw.returncode, 2)
        # Corrupt store -> status and evaluate exit 4.
        self.store.path.write_text("{corrupt", encoding="utf-8")
        self.assertEqual(cli("status", *store_arg).returncode, 4)
        self.assertEqual(cli("evaluate", *store_arg, "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(self.probe)).returncode, 4)

    def test_dock_zero_slot_requires_dual_sha256_gates_and_executes_when_admitted(self):
        dzs_js = self.root / "DockZeroSlotProbe.js"
        dzs_js.write_text("// dzs probe v1" + chr(10), encoding="utf-8")
        dzs_dylib = self.root / "libew_dock_zero_slot_arm64e.dylib"
        dzs_dylib.write_bytes(b"FAKE_DZS_ARM64E_V1")
        dzs_js_sha = sha256_file(dzs_js)
        dzs_dylib_sha = sha256_file(dzs_dylib)
        invocations = []
        def fake_zero_slot(spec, probe_sha, dylib_sha, timeout, directory):
            invocations.append((probe_sha, dylib_sha, spec.options.get("dzs_mode")))
            return 0, {
                "completed": True,
                "mode": spec.options.get("dzs_mode", "verify-5-states"),
                "sameDockProcessThroughout": True,
                "securityPolicyUnchanged": True,
                "bootargsUnchanged": True,
                "cache": {"runtimeCacheRemoved": True},
                "recovery": {"attempted": False},
                "newIpsReports": [],
                "worker": {"attachAttempts": 1, "scriptLoadAttempts": 1, "dylibLoadAttempts": 1, "applyCalls": 4, "uninstallCalls": 1, "scriptUnloadAttempts": 1, "detachAttempts": 1, "postUnloadRPC": {"rejected": True}},
                "summaryMetrics": {"all5StatesVerified": True, "state1CollapsedDeltaPx": -68.0, "state2RestoredDeltaPx": 68.0, "state4UnloadRestoredDeltaPx": 68.0},
            }
        engine = FrameworkEngine(store=self.store, repo_root=REPO_ROOT, zero_slot_fn=fake_zero_slot, ips_fn=lambda: [], cache_cm_factory=fake_short_cache)
        spec = ProbeSpec("dock-zero-slot-probe", DOCK_ZERO_SLOT, dzs_js, DOCK_BUNDLE_ID, dylib_module_id="dock-zero-slot-dylib", dylib_path=dzs_dylib, options={"dzs_mode": "verify-5-states"})
        # 1. Default deny -> 0 calls.
        ev0 = engine.execute(spec)
        self.assertFalse(ev0["admitted"])
        self.assertEqual(len(invocations), 0)
        # 2. Gate 1 + probe approved only (missing dylib approval) -> 0 calls.
        self.store.env_enable()
        self.store.approve_module("dock-zero-slot-probe", DOCK_BUNDLE_ID, module_path=dzs_js, module_kind=DOCK_ZERO_SLOT)
        ev1 = engine.execute(spec)
        self.assertFalse(ev1["admitted"])
        self.assertEqual(ev1["failure"]["code"], "module_not_approved")
        self.assertEqual(len(invocations), 0)
        # 3. Approve dylib too -> dual-gate pass executes 5-state runner.
        self.store.approve_module("dock-zero-slot-dylib", DOCK_BUNDLE_ID, module_path=dzs_dylib, module_kind=DOCK_ZERO_SLOT)
        ev2 = engine.execute(spec, timeout=45.0, output_dir=self.root / "dzs-out")
        self.assertTrue(ev2["completed"], ev2)
        self.assertTrue(ev2["admitted"])
        self.assertTrue(ev2["productionAdmissionAssessed"])
        self.assertEqual(invocations, [(dzs_js_sha, dzs_dylib_sha, "verify-5-states")])
        self.assertTrue(ev2["summaryMetrics"]["all5StatesVerified"])
        self.assertEqual(ev2["worker"]["attachAttempts"], 1)
        # 4. Dylib SHA drift -> denied with 0 additional calls.
        dzs_dylib.write_bytes(b"TAMPERED_DZS_ARM64E_V2")
        ev3 = engine.execute(spec)
        self.assertFalse(ev3["admitted"])
        self.assertEqual(ev3["failure"]["code"], "sha256_mismatch")
        self.assertEqual(len(invocations), 1)
        # 5. Re-approve then revoke dylib -> denied with 0 additional calls.
        self.store.approve_module("dock-zero-slot-dylib", DOCK_BUNDLE_ID, module_path=dzs_dylib, module_kind=DOCK_ZERO_SLOT)
        self.store.revoke_module("dock-zero-slot-dylib", target_bundle_id=DOCK_BUNDLE_ID)
        ev4 = engine.execute(spec)
        self.assertFalse(ev4["admitted"])
        self.assertEqual(ev4["failure"]["code"], "module_revoked")
        self.assertEqual(len(invocations), 1)

    def test_ips_classification_separates_framework_crashes_from_unrelated_apps(self):
        before = ["/Users/example/Library/Logs/DiagnosticReports/old-Dock.ips"]
        after = before + [
            "/Users/example/Library/Logs/DiagnosticReports/Dock-2026-12-14.ips",
            "/Users/example/Library/Logs/DiagnosticReports/frida-helper-2026-12-14.ips",
            "/Users/example/Library/Logs/DiagnosticReports/ZeroSlotFixture-2026-12-14.ips",
            "/Users/example/Library/Logs/DiagnosticReports/wine64-preloader-2026-12-14.ips",
            "/Users/example/Library/Logs/DiagnosticReports/bilibili-2026-12-14.ips",
        ]
        fw, unrelated = classify_ips_reports(before, after)
        self.assertEqual(len(fw), 3)
        self.assertEqual(len(unrelated), 2)
        self.assertTrue(any("wine64" in p for p in unrelated))
        self.assertTrue(any("bilibili" in p for p in unrelated))

    def test_dock_zero_slot_passes_through_complex_and_spaces_modes_and_policy_mode(self):
        dzs_js = self.root / "DockZeroSlotProbe.js"
        dzs_js.write_text("// dzs probe" + chr(10), encoding="utf-8")
        dzs_dylib = self.root / "libew_dock_zero_slot_arm64e.dylib"
        dzs_dylib.write_bytes(b"FAKE_DZS_ARM64E")
        self.store.env_enable()
        self.store.approve_module("dock-zero-slot-probe", DOCK_BUNDLE_ID, module_path=dzs_js, module_kind=DOCK_ZERO_SLOT)
        self.store.approve_module("dock-zero-slot-dylib", DOCK_BUNDLE_ID, module_path=dzs_dylib, module_kind=DOCK_ZERO_SLOT)
        seen = []
        def fake_zero_slot(spec, probe_sha, dylib_sha, timeout, directory):
            seen.append((spec.options.get("dzs_mode"), spec.options.get("policy_mode"), timeout))
            return 0, {"completed": True, "mode": spec.options.get("dzs_mode"), "policy": {"policyMode": "all-non-pinned"}, "finalSpaceTopology": [1], "sameDockProcessThroughout": True, "securityPolicyUnchanged": True, "bootargsUnchanged": True, "cache": {"runtimeCacheRemoved": True}, "recovery": {"attempted": False}, "newIpsReports": [], "worker": {"attachAttempts": 1}}
        engine = FrameworkEngine(store=self.store, repo_root=REPO_ROOT, zero_slot_fn=fake_zero_slot, ips_fn=lambda: [], cache_cm_factory=fake_short_cache)
        for mode_name in ("verify-complex-nondisruptive", "verify-spaces-fullscreen"):
            spec = ProbeSpec("dock-zero-slot-probe", DOCK_ZERO_SLOT, dzs_js, DOCK_BUNDLE_ID, dylib_module_id="dock-zero-slot-dylib", dylib_path=dzs_dylib, options={"dzs_mode": mode_name, "policy_mode": "all_non_pinned"})
            ev = engine.execute(spec, timeout=120.0)
            self.assertTrue(ev["completed"], ev)
            self.assertEqual(ev["mode"], mode_name)
            self.assertEqual(ev["finalSpaceTopology"], [1])
        self.assertEqual(seen, [("verify-complex-nondisruptive", "all_non_pinned", 120.0), ("verify-spaces-fullscreen", "all_non_pinned", 120.0)])

    def test_dock_zero_slot_passes_through_everyday_edges_and_soak_options(self):
        dzs_js = self.root / "DockZeroSlotProbe.js"
        dzs_js.write_text("// dzs probe" + chr(10), encoding="utf-8")
        dzs_dylib = self.root / "libew_dock_zero_slot_arm64e.dylib"
        dzs_dylib.write_bytes(b"FAKE_DZS_ARM64E")
        seen = []
        def fake_zero_slot(spec, probe_sha, dylib_sha, timeout, directory):
            seen.append((spec.options.get("dzs_mode"), spec.options.get("hide_debounce_ms"), spec.options.get("soak_seconds"), timeout))
            return 0, {"completed": True, "mode": spec.options.get("dzs_mode"), "summaryMetrics": {"ok": True}, "sameDockProcessThroughout": True, "securityPolicyUnchanged": True, "bootargsUnchanged": True, "cache": {"runtimeCacheRemoved": True}, "recovery": {"attempted": False}, "newIpsReports": [], "worker": {"attachAttempts": 1}}
        engine = FrameworkEngine(store=self.store, repo_root=REPO_ROOT, zero_slot_fn=fake_zero_slot, ips_fn=lambda: [], cache_cm_factory=fake_short_cache)
        spec_denied = ProbeSpec("dock-zero-slot-probe", DOCK_ZERO_SLOT, dzs_js, DOCK_BUNDLE_ID, dylib_module_id="dock-zero-slot-dylib", dylib_path=dzs_dylib, options={"dzs_mode": "verify-soak", "hide_debounce_ms": 250.0, "soak_seconds": 60.0})
        ev_denied = engine.execute(spec_denied, timeout=120.0)
        self.assertFalse(ev_denied["admitted"])
        self.assertEqual(seen, [])
        self.store.env_enable()
        self.store.approve_module("dock-zero-slot-probe", DOCK_BUNDLE_ID, module_path=dzs_js, module_kind=DOCK_ZERO_SLOT)
        self.store.approve_module("dock-zero-slot-dylib", DOCK_BUNDLE_ID, module_path=dzs_dylib, module_kind=DOCK_ZERO_SLOT)
        for mode_name, soak_s in (("verify-everyday-edges", None), ("verify-soak", 60.0)):
            spec = ProbeSpec("dock-zero-slot-probe", DOCK_ZERO_SLOT, dzs_js, DOCK_BUNDLE_ID, dylib_module_id="dock-zero-slot-dylib", dylib_path=dzs_dylib, options={"dzs_mode": mode_name, "policy_mode": "all_non_pinned", "hide_debounce_ms": 250.0, "soak_seconds": soak_s})
            ev = engine.execute(spec, timeout=120.0)
            self.assertTrue(ev["completed"], ev)
            self.assertEqual(ev["mode"], mode_name)
            self.assertEqual(ev["summaryMetrics"], {"ok": True})
        self.assertEqual(seen, [("verify-everyday-edges", 250.0, None, 120.0), ("verify-soak", 250.0, 60.0, 120.0)])


if __name__ == "__main__":
    unittest.main()
