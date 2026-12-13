"""Deterministic boundaries; never attaches to or restarts Dock."""
import copy
import json
import multiprocessing as mp
import os
from pathlib import Path
import signal
import subprocess
import stat
import tempfile
import sys
import unittest

import dock_identity as diagnostic
import frida_cache


def blocked_child(connection, ignore_interrupt):
    if ignore_interrupt:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    connection.send({"kind": "blocked"})
    try:
        signal.pause()
    except KeyboardInterrupt:
        pass
    finally:
        connection.close()


def host(pid=987, started=100, digest="same-signature"):
    return {"pid": pid, "uid": os.getuid(), "startSeconds": started, "startMicroseconds": 8,
            "cdhash": digest, "bundleVersion": "version", "executablePath": diagnostic.DOCK}


def observation():
    return {"host": host(), "system": {"buildVersion": "build"}, "observations": {
        "sip": {"state": "custom", "exitStatus": 0,
                "output": "Debugging Restrictions: disabled\nKernel Integrity Protections: enabled\n"},
        "authenticatedRoot": {"state": "enabled", "exitStatus": 0, "output": "enabled"}}}


class ReceiptBoundaries(unittest.TestCase):
    def test_receipt_binds_challenge_pid_uid_and_system_executable(self):
        receipt = {"protocolVersion": 1, "challenge": "one-use", "nativePid": 987, "runtimePid": 987,
                   "nativeUid": os.getuid(), "executable": diagnostic.DOCK, "platform": "darwin", "architecture": "arm64"}
        diagnostic.verify_receipt(receipt, host(), "one-use")
        changes = {"protocolVersion": 9, "challenge": "stale", "nativePid": 988, "runtimePid": 988,
                   "nativeUid": os.getuid() + 1, "executable": "/tmp/Dock", "platform": "linux", "architecture": "x64"}
        for key, value in changes.items():
            with self.subTest(field=key), self.assertRaises(RuntimeError):
                diagnostic.verify_receipt({**receipt, key: value}, host(), "one-use")

    def test_pid_reuse_restart_and_signature_changes_are_detected(self):
        before = observation()
        self.assertTrue(diagnostic.same_host(before, copy.deepcopy(before)))
        for field, value in (("pid", 988), ("startSeconds", 101), ("startMicroseconds", 9),
                             ("cdhash", "other-signature"), ("uid", os.getuid() + 1)):
            after = copy.deepcopy(before)
            after["host"][field] = value
            with self.subTest(field=field):
                self.assertFalse(diagnostic.same_host(before, after))

    def test_build_and_subfeature_changes_are_not_hidden_by_custom_label(self):
        before = observation()
        for change in ("build", "subfeature", "root"):
            after = copy.deepcopy(before)
            if change == "build":
                after["system"]["buildVersion"] = "new-build"
            elif change == "subfeature":
                after["observations"]["sip"]["output"] += "Filesystem Protections: disabled\n"
            else:
                after["observations"]["authenticatedRoot"]["state"] = "disabled"
            with self.subTest(change=change):
                self.assertFalse(diagnostic.same_policy(before, after))

    def test_debug_restricted_unknown_and_conflicting_environments_are_rejected(self):
        self.assertTrue(diagnostic.environment_enabled(observation()))
        for sip in (
            {"state": "enabled", "exitStatus": 0, "output": "enabled"},
            {"state": "unknown", "exitStatus": 0, "output": "Debugging Restrictions: disabled"},
            {"state": "disabled", "exitStatus": 1, "output": "disabled"},
            {"state": "custom", "exitStatus": 0, "output": "Filesystem Protections: disabled\nDebugging Restrictions: enabled"},
            {"state": "custom", "exitStatus": 0, "output": "Debugging Restrictions: disabled\nDebugging Restrictions: enabled"},
        ):
            report = observation()
            report["observations"]["sip"] = sip
            with self.subTest(sip=sip):
                self.assertFalse(diagnostic.environment_enabled(report))


class SupervisorBoundaries(unittest.TestCase):
    def run_child(self, seconds, ignore_interrupt, cancel=False):
        context = mp.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        process = context.Process(target=blocked_child, args=(child, ignore_interrupt))
        process.start()
        child.close()
        events = []

        def record(event):
            events.append(event)
            if cancel:
                os.kill(os.getpid(), signal.SIGINT)

        result = diagnostic.supervise(process, parent, seconds, record)
        self.assertTrue(result["workerReaped"])
        self.assertFalse(process.is_alive())
        process.close()
        return result, events

    def test_stuck_worker_is_reaped_after_deadline(self):
        result, _ = self.run_child(1.0, ignore_interrupt=True)
        self.assertEqual(result["failure"], "worker deadline exceeded")
        self.assertIn("SIGTERM", result["workerStopActions"])

    def test_owner_cancel_reaps_worker_without_a_late_timer(self):
        result, events = self.run_child(5, ignore_interrupt=False, cancel=True)
        self.assertEqual(events, [{"kind": "blocked"}])
        self.assertEqual(result["failure"], "owner cancelled verification")
        self.assertEqual(result["workerStopActions"], ["SIGINT"])


class ApprovalBoundaries(unittest.TestCase):
    def test_owner_and_exact_probe_approval_are_both_required_before_worker(self):
        script = Path(diagnostic.__file__).resolve()
        before_out = sorted(p.name for p in diagnostic.OUT.iterdir()) if diagnostic.OUT.exists() else []
        with tempfile.TemporaryDirectory() as tmpdir:
            for arguments in ([], ["--owner-opt-in", "--approve-probe-sha256", "wrong"]):
                with self.subTest(arguments=arguments):
                    result = subprocess.run([sys.executable, str(script), "--output-dir", tmpdir, *arguments],
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    evidence = json.loads(result.stdout)
                    self.assertTrue(Path(evidence["evidenceFile"]).resolve().is_relative_to(Path(tmpdir).resolve()))
                    self.assertFalse(evidence["completed"])
                    self.assertEqual(evidence["failure"]["stage"], "diagnostic-approval")
                    self.assertEqual(evidence["worker"]["attachAttempts"], 0)
                    self.assertEqual(evidence["worker"]["scriptLoadAttempts"], 0)
                    self.assertFalse(evidence["recovery"]["attempted"])
                    self.assertNotIn("before", evidence)
        after_out = sorted(p.name for p in diagnostic.OUT.iterdir()) if diagnostic.OUT.exists() else []
        self.assertEqual(after_out, before_out)


class RecoveryBoundaries(unittest.TestCase):
    def test_only_an_instrumented_unresponsive_original_can_be_restarted(self):
        before = observation()
        after = copy.deepcopy(before)
        unhealthy = {"axTrusted": True, "axError": -25204, "responsive": False}
        self.assertTrue(diagnostic.restart_needed(before, after, unhealthy, 1))
        self.assertFalse(diagnostic.restart_needed(before, after, unhealthy, 0))
        self.assertFalse(diagnostic.restart_needed(before, after, {"axTrusted": True, "axError": 0, "responsive": True}, 1))
        self.assertFalse(diagnostic.restart_needed(before, after, {"axTrusted": False, "axError": -25204}, 1))
        for field, value in (("pid", 988), ("startSeconds", 101), ("cdhash", "replacement")):
            replacement = copy.deepcopy(after)
            replacement["host"][field] = value
            with self.subTest(field=field):
                self.assertFalse(diagnostic.restart_needed(before, replacement, unhealthy, 1))


class CachePathBoundaries(unittest.TestCase):
    def _make_long_bridge_cache(self, root):
        nested = (Path(root) / "Application Support" / "Tern" / "plugin-data" / "omp-client-bridge"
                  / "bridge" / "runtime" / "8e2eb45d-9c76-4baf-9786-ecdb52891d58"
                  / "92de94de63943c2e640abbc92a4719812b96afafa25f40c0ed752aa6cbe017b7"
                  / "cc9dfbce-4e12-42ce-bd2d-92e66cd3c98a" / "xdg-cache")
        nested.mkdir(parents=True, exist_ok=True)
        self.assertGreaterEqual(len(str(nested).encode("utf-8")), 240)
        self.assertGreaterEqual(frida_cache.projected_dylib_path_bytes(nested), 256)
        return str(nested)

    def test_long_bridge_cache_is_isolated_for_real_frida_runtime_and_cleaned_up(self):
        module_dir = str(Path(diagnostic.__file__).resolve().parent)
        child_code = """
import json, os, stat
from pathlib import Path
import frida_cache

long_cache = os.environ["XDG_CACHE_HOME"]
with frida_cache.short_frida_cache() as info:
    short_dir = info["shortRuntimeCache"]
    mode = stat.S_IMODE(os.stat(short_dir).st_mode)
    env_inside = os.environ["XDG_CACHE_HOME"]
    import frida
    version = frida.__version__
    processes = frida.get_local_device().enumerate_processes()
    extracted = frida_cache.inspect_extracted_cache(short_dir)
    long_entries = [str(p) for p in Path(long_cache).rglob("*")]
print(json.dumps({
    "info": info,
    "mode": mode,
    "envInside": env_inside,
    "envAfter": os.environ.get("XDG_CACHE_HOME"),
    "shortExistsAfter": Path(short_dir).exists(),
    "version": version,
    "processCount": len(processes),
    "extracted": extracted,
    "longEntries": long_entries,
}))
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            long_cache = self._make_long_bridge_cache(tmpdir)
            env = {**os.environ, "XDG_CACHE_HOME": long_cache, "PYTHONPATH": module_dir}
            result = subprocess.run([sys.executable, "-c", child_code],
                                    capture_output=True, text=True, env=env, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["version"], "17.27.5")
            self.assertGreater(data["processCount"], 0)
            self.assertEqual(data["mode"], 0o700)
            self.assertEqual(data["envInside"], data["info"]["shortRuntimeCache"])
            self.assertEqual(data["envAfter"], long_cache)
            self.assertTrue(data["info"]["runtimeCacheRemoved"])
            self.assertFalse(data["shortExistsAfter"])
            self.assertGreaterEqual(data["info"]["inheritedXdgCacheHomeBytes"], 240)
            self.assertGreaterEqual(data["info"]["inheritedProjectedDylibBytes"], 256)
            self.assertLess(data["info"]["shortProjectedDylibBytes"], 256)
            self.assertTrue(data["extracted"]["withinFrida256ByteLimit"])
            self.assertEqual(data["longEntries"], [])
            self.assertEqual(list(Path(long_cache).rglob("*")), [])

    def test_short_cache_cleans_up_on_exception_and_rejects_oversized_base(self):
        previous = os.environ.get("XDG_CACHE_HOME")
        with tempfile.TemporaryDirectory() as tmpdir:
            long_cache = self._make_long_bridge_cache(tmpdir)
            os.environ["XDG_CACHE_HOME"] = long_cache
            try:
                captured = {}
                with self.assertRaises(RuntimeError):
                    with frida_cache.short_frida_cache() as info:
                        captured["info"] = info
                        raise RuntimeError("simulated failure")
                self.assertTrue(captured["info"]["runtimeCacheRemoved"])
                self.assertFalse(Path(captured["info"]["shortRuntimeCache"]).exists())
                self.assertEqual(os.environ.get("XDG_CACHE_HOME"), long_cache)
                with self.assertRaises(ValueError):
                    with frida_cache.short_frida_cache(base_dir=long_cache):
                        self.fail("oversized base_dir must be rejected")
                self.assertEqual(list(Path(long_cache).iterdir()), [])
                self.assertEqual(os.environ.get("XDG_CACHE_HOME"), long_cache)
            finally:
                if previous is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = previous

    def test_cli_under_long_bridge_cache_records_lengths_without_dirtying_build_dir(self):
        script = Path(diagnostic.__file__).resolve()
        before_out = sorted(p.name for p in diagnostic.OUT.iterdir()) if diagnostic.OUT.exists() else []
        with tempfile.TemporaryDirectory() as tmpdir:
            long_cache = self._make_long_bridge_cache(tmpdir)
            out_dir = Path(tmpdir) / "out"
            env = {**os.environ, "XDG_CACHE_HOME": long_cache}
            result = subprocess.run([sys.executable, str(script), "--output-dir", str(out_dir)],
                                    capture_output=True, text=True, env=env, timeout=5)
            self.assertEqual(result.returncode, 1, result.stderr)
            evidence = json.loads(result.stdout)
            self.assertTrue(Path(evidence["evidenceFile"]).resolve().is_relative_to(out_dir.resolve()))
            self.assertEqual(evidence["failure"]["stage"], "diagnostic-approval")
            self.assertGreaterEqual(evidence["cache"]["inheritedXdgCacheHomeBytes"], 240)
            self.assertGreaterEqual(evidence["cache"]["inheritedProjectedDylibBytes"], 256)
            self.assertEqual(evidence["worker"]["attachAttempts"], 0)
            self.assertEqual(list(Path(long_cache).rglob("*")), [])
        after_out = sorted(p.name for p in diagnostic.OUT.iterdir()) if diagnostic.OUT.exists() else []
        self.assertEqual(after_out, before_out)


if __name__ == "__main__":
    unittest.main()
