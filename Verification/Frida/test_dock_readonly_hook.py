"""Focused consumer boundary tests for read-only Dock hook and arm64e dylib probes.

Never attaches to or restarts Dock; all CLI evidence writes into temporary directories.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import dock_identity as base
import dock_native_dylib_probe as dylib_probe
import dock_readonly_hook as hook_probe


def sample_host(pid=719):
    return {
        "pid": pid,
        "uid": os.getuid(),
        "startSeconds": 1797168107,
        "startMicroseconds": 375756,
        "cdhash": "91d1d61bfde7bc9265248b6277734fdb38852f7e",
        "bundleVersion": "2571.1.32.402",
        "executablePath": base.DOCK,
    }


def hook_status(hits=0, **overrides):
    status = {
        "protocolVersion": 1,
        "hookInstalled": True,
        "hookActive": True,
        "detached": False,
        "readOnly": True,
        "mutatedArgsOrReturn": False,
        "targetModule": "HIServices",
        "targetModulePath": "/System/Library/Frameworks/ApplicationServices.framework/Versions/A/Frameworks/HIServices.framework/HIServices",
        "targetSymbol": "AXSerializeCFType",
        "targetAddress": "0x1a788a464",
        "totalHits": hits,
        "lastThreadId": 1234,
        "lastArg0NonNull": True,
        "lastHitTimestampMs": 1797169000000,
    }
    status.update(overrides)
    return status


class ReadOnlyHookApprovalBoundaries(unittest.TestCase):
    def test_missing_approval_or_wrong_sha_never_attaches_and_isolates_output(self):
        script = Path(hook_probe.__file__).resolve()
        before_out = sorted(p.name for p in base.OUT.iterdir()) if base.OUT.exists() else []
        with tempfile.TemporaryDirectory() as tmpdir:
            for arguments in (
                [],
                ["--owner-opt-in"],
                ["--owner-opt-in", "--approve-probe-sha256", "0" * 64],
            ):
                with self.subTest(arguments=arguments):
                    res = subprocess.run(
                        [sys.executable, str(script), "--output-dir", tmpdir, *arguments],
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(res.returncode, 1, res.stderr)
                    evidence = json.loads(res.stdout)
                    self.assertTrue(Path(evidence["evidenceFile"]).resolve().is_relative_to(Path(tmpdir).resolve()))
                    self.assertFalse(evidence["completed"])
                    self.assertEqual(evidence["failure"]["stage"], "diagnostic-approval")
                    self.assertEqual(evidence["worker"]["attachAttempts"], 0)
                    self.assertEqual(evidence["worker"]["scriptLoadAttempts"], 0)
                    self.assertEqual(evidence["worker"]["identityCalls"], 0)
                    self.assertFalse(evidence["recovery"]["attempted"])
                    self.assertNotIn("before", evidence)
        after_out = sorted(p.name for p in base.OUT.iterdir()) if base.OUT.exists() else []
        self.assertEqual(after_out, before_out)


class ReadOnlyHookEvaluationBoundaries(unittest.TestCase):
    def test_zero_hits_regression_or_mutation_must_fail(self):
        valid = hook_probe.evaluate_hook_delta(hook_status(0), hook_status(2))
        self.assertEqual(valid["deltaHits"], 2)
        self.assertEqual(valid["hitsBefore"], 0)
        self.assertEqual(valid["hitsAfter"], 2)
        self.assertFalse(valid["mutatedArgsOrReturn"])
        bad_pairs = [
            ("zero_from_zero", hook_status(0), hook_status(0)),
            ("zero_from_nonzero", hook_status(4), hook_status(4)),
            ("negative_delta", hook_status(5), hook_status(3)),
            ("mutated_after", hook_status(0), hook_status(1, mutatedArgsOrReturn=True)),
            ("not_readonly", hook_status(0), hook_status(1, readOnly=False)),
            ("inactive", hook_status(0), hook_status(1, hookActive=False)),
            ("symbol_drift", hook_status(0), hook_status(1, targetSymbol="OtherSymbol")),
        ]
        for name, before, after in bad_pairs:
            with self.subTest(case=name), self.assertRaises(RuntimeError):
                hook_probe.evaluate_hook_delta(before, after)

    def test_uninstall_and_post_unload_rpc_rejection_are_enforced(self):
        after = hook_status(3)
        good_uninstall = {
            "protocolVersion": 1,
            "uninstalled": True,
            "hookInstalled": False,
            "hookActive": False,
            "detached": True,
            "readOnly": True,
            "mutatedArgsOrReturn": False,
            "targetModule": "HIServices",
            "targetSymbol": "AXSerializeCFType",
            "totalHits": 3,
        }
        hook_probe.verify_uninstall_result(good_uninstall, after)
        for field, value in (
            ("uninstalled", False),
            ("detached", False),
            ("hookInstalled", True),
            ("hookActive", True),
            ("mutatedArgsOrReturn", True),
            ("totalHits", 2),
        ):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                hook_probe.verify_uninstall_result({**good_uninstall, field: value}, after)
        hook_probe.verify_post_unload_rpc({"rejected": True, "error": "script has been destroyed"})
        for bad_rpc in ({"rejected": False, "error": None}, {}, None):
            with self.subTest(rpc=bad_rpc), self.assertRaises(RuntimeError):
                hook_probe.verify_post_unload_rpc(bad_rpc)

    def test_hook_identity_requires_read_only_installed_dock_match(self):
        host = sample_host()
        good = {
            "protocolVersion": 1,
            "challenge": "nonce-1",
            "runtimePid": host["pid"],
            "nativePid": host["pid"],
            "nativeUid": host["uid"],
            "executable": base.DOCK,
            "architecture": "arm64",
            "platform": "darwin",
            "targetModule": "HIServices",
            "targetSymbol": "AXSerializeCFType",
            "targetAddress": "0x1a788a464",
            "hookInstalled": True,
            "readOnly": True,
            "mutatedArgsOrReturn": False,
        }
        hook_probe.verify_hook_identity(good, host, "nonce-1")
        for field, value in (
            ("challenge", "wrong"),
            ("nativePid", host["pid"] + 1),
            ("hookInstalled", False),
            ("mutatedArgsOrReturn", True),
            ("targetSymbol", ""),
        ):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                hook_probe.verify_hook_identity({**good, field: value}, host, "nonce-1")


class NativeDylibApprovalAndResultBoundaries(unittest.TestCase):
    def test_dylib_approval_and_missing_artifact_reject_before_attach(self):
        script = Path(dylib_probe.__file__).resolve()
        probe_sha = hashlib.sha256(dylib_probe.PROBE.read_bytes()).hexdigest()
        before_out = sorted(p.name for p in base.OUT.iterdir()) if base.OUT.exists() else []
        with tempfile.TemporaryDirectory() as tmpdir:
            dummy_dylib = Path(tmpdir) / "dummy_arm64e.dylib"
            dummy_dylib.write_bytes(b"not-a-real-macho")
            dummy_sha = hashlib.sha256(dummy_dylib.read_bytes()).hexdigest()
            missing_dylib = Path(tmpdir) / "missing.dylib"
            cases = [
                ("no_opt_in", ["--approve-probe-sha256", probe_sha, "--approve-dylib-sha256", dummy_sha, "--dylib-path", str(dummy_dylib)]),
                ("wrong_probe_sha", ["--owner-opt-in", "--approve-probe-sha256", "1" * 64, "--approve-dylib-sha256", dummy_sha, "--dylib-path", str(dummy_dylib)]),
                ("wrong_dylib_sha", ["--owner-opt-in", "--approve-probe-sha256", probe_sha, "--approve-dylib-sha256", "2" * 64, "--dylib-path", str(dummy_dylib)]),
                ("missing_dylib", ["--owner-opt-in", "--approve-probe-sha256", probe_sha, "--approve-dylib-sha256", dummy_sha, "--dylib-path", str(missing_dylib)]),
            ]
            for name, arguments in cases:
                with self.subTest(case=name):
                    out_dir = Path(tmpdir) / name
                    res = subprocess.run(
                        [sys.executable, str(script), "--output-dir", str(out_dir), *arguments],
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(res.returncode, 1, res.stderr)
                    evidence = json.loads(res.stdout)
                    self.assertTrue(Path(evidence["evidenceFile"]).resolve().is_relative_to(out_dir.resolve()))
                    self.assertFalse(evidence["completed"])
                    self.assertEqual(evidence["failure"]["stage"], "diagnostic-approval")
                    self.assertEqual(evidence["worker"]["attachAttempts"], 0)
                    self.assertEqual(evidence["worker"]["scriptLoadAttempts"], 0)
                    self.assertEqual(evidence["worker"]["dlopenAttempts"], 0)
                    self.assertFalse(evidence["recovery"]["attempted"])
                    self.assertNotIn("before", evidence)
        after_out = sorted(p.name for p in base.OUT.iterdir()) if base.OUT.exists() else []
        self.assertEqual(after_out, before_out)

    def test_dlopen_policy_rejection_is_archived_without_faking_load(self):
        host = sample_host()
        with tempfile.TemporaryDirectory() as tmpdir:
            dylib = Path(tmpdir) / "libew_identity_probe_arm64e.dylib"
            dylib.write_bytes(b"x")
            err_msg = f"dlopen({dylib}, 0x0006): tried: '{dylib}' (code signature invalid: library validation)"
            classified = dylib_probe.classify_dylib_result(
                {"protocolVersion": 1, "loaded": False, "dlerror": err_msg},
                host, "chal-1", dylib,
            )
            self.assertEqual(classified["outcome"], "rejected_by_dlopen")
            self.assertFalse(classified["dylibLoaded"])
            self.assertFalse(classified["moduleReceiptVerified"])
            self.assertEqual(classified["dlerror"], err_msg)
            self.assertFalse(classified["dlcloseAttempted"])
            for missing_err in (None, "", "   "):
                with self.subTest(dlerror=missing_err), self.assertRaises(RuntimeError):
                    dylib_probe.classify_dylib_result(
                        {"protocolVersion": 1, "loaded": False, "dlerror": missing_err},
                        host, "chal-1", dylib,
                    )

    def test_loaded_dylib_receipt_validation_and_dyld_residency(self):
        host = sample_host()
        with tempfile.TemporaryDirectory() as tmpdir:
            dylib = (Path(tmpdir) / "libew_identity_probe_arm64e.dylib").resolve()
            dylib.write_bytes(b"x")
            good_receipt = {
                "protocolVersion": 1,
                "challenge": "chal-2",
                "modulePid": host["pid"],
                "moduleUid": host["uid"],
                "architecture": "arm64e",
                "dliFname": str(dylib),
                "dliFbase": "0x104000000",
                "dliSname": "ew_module_probe_v1",
            }
            good_result = {
                "protocolVersion": 1,
                "loaded": True,
                "symbolAddress": "0x104003c00",
                "symbolError": None,
                "moduleReturnCode": 0,
                "moduleReceipt": good_receipt,
                "dlcloseAttempted": True,
                "dlcloseReturn": 0,
                "stillResidentAfterDlclose": True,
                "postDlcloseNoloadHandle": "0x600001234",
            }
            classified = dylib_probe.classify_dylib_result(good_result, host, "chal-2", dylib)
            self.assertEqual(classified["outcome"], "loaded_and_probed")
            self.assertTrue(classified["dylibLoaded"])
            self.assertTrue(classified["moduleReceiptVerified"])
            self.assertTrue(classified["stillResidentAfterDlclose"])

            for name, mutated in (
                ("wrong_challenge", {**good_result, "moduleReceipt": {**good_receipt, "challenge": "stale"}}),
                ("wrong_pid", {**good_result, "moduleReceipt": {**good_receipt, "modulePid": host["pid"] + 1}}),
                ("wrong_uid", {**good_result, "moduleReceipt": {**good_receipt, "moduleUid": host["uid"] + 1}}),
                ("wrong_fname", {**good_result, "moduleReceipt": {**good_receipt, "dliFname": "/tmp/other.dylib"}}),
                ("bad_fbase", {**good_result, "moduleReceipt": {**good_receipt, "dliFbase": "invalid"}}),
                ("nonzero_rc", {**good_result, "moduleReturnCode": -2}),
                ("no_dlclose", {**good_result, "dlcloseAttempted": False}),
            ):
                with self.subTest(case=name), self.assertRaises(RuntimeError):
                    dylib_probe.classify_dylib_result(mutated, host, "chal-2", dylib)


if __name__ == "__main__":
    unittest.main()
