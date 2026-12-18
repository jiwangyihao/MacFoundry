# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Temporary JSON boundaries only: no screenshots, native acceptance or real results."""
import copy
import importlib.util
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "Verification/RealHostAcceptance/run.py"
spec = importlib.util.spec_from_file_location(
    "mf_batch7_evidence_test_subject", SCRIPT.with_name("batch7_evidence.py"))
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)

# Exercise the real CLI with writes, runtime imports and execution unavailable.
GUARDED_RUNNER = r'''
import importlib.abc
import os
import runpy
import sys
class NoExecutionModules(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'ew_framework', 'frida', 'AppKit'}:
            raise AssertionError('offline CLI imported execution dependency: ' + fullname)
sys.meta_path.insert(0, NoExecutionModules())
def read_only(event, args):
    if event == 'open':
        mode, flags = args[1:3]
        if (isinstance(mode, str) and any(char in mode for char in 'wax+')) or (
                isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)):
            raise AssertionError('offline CLI attempted a write')
    if event in {'subprocess.Popen', 'os.system', 'os.posix_spawn', 'os.fork', 'os.exec',
                 'os.mkdir', 'os.remove', 'os.rmdir', 'os.rename', 'os.chmod', 'os.chown',
                 'os.link', 'os.symlink', 'os.truncate', 'os.utime'} or event.startswith(('socket.', 'ctypes.')):
        raise AssertionError('offline CLI attempted a side effect: ' + event)
sys.addaudithook(read_only)
sys.path.insert(0, os.path.dirname(sys.argv[1]))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
'''


class Batch7EvidenceTests(unittest.TestCase):
    target = "com.apple.TextEdit"
    package = "Menufela"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temporary = Path(temporary.name)
        self.root = self.temporary / "MF-temporary-json-boundaries-only"
        self.root.mkdir()

    @staticmethod
    def dump(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def fixture(self, package=None, target=None, process_start="ps:temporary-test-identity-only"):
        package, target = package or self.package, target or self.target
        directory = self.root / target / package
        directory.mkdir(parents=True, exist_ok=True)
        host = {"runID": self.root.name, "bundleId": target, "pid": 71,
                "processStart": process_start, "windowNumber": 901}
        window = {"runID": self.root.name, "windowNumber": 901, "pid": 71,
                  "processStart": process_start, "testDataOnly": True}
        record = {"runID": self.root.name, "package": package, "target": target,
                  "moduleId": evidence.BATCH7_MODULES[package], "host": host,
                  "binarySHA256": "1" * 64, "lifecyclePassed": True,
                  "effectPassed": True, "exitCode": 0, "workerExitCode": 0,
                  "baseline": copy.deepcopy(window), "after": copy.deepcopy(window),
                  "restored": copy.deepcopy(window),
                  "steps": [{"operation": "enable", "response": {"ok": True, "state": "active"}},
                            {"operation": "disable-and-unload", "response": {"ok": True, "imageMapped": False}}]}
        rows = []
        for index, operation in enumerate(("enable", "disable", "unload"), 1):
            response = 0 if operation != "unload" else {
                "uninstalled": True, "unloadReturnCode": 0, "dlcloseAttempted": True,
                "dlcloseReturn": 0, "stillResidentAfterDlclose": False}
            row = {key: copy.deepcopy(record[key]) for key in ("runID", "moduleId", "host", "binarySHA256")}
            row.update(operation=operation, response=response, window=copy.deepcopy(window))
            rows.append(row)
            self.dump(directory / f"rpc-{index:03}-{operation}.json", row)
        self.dump(directory / "result.json", record)
        self.dump(directory.parent / "host.json", host)
        return directory, record, rows

    def select(self, package=None, target=None):
        return evidence.select_batch7(self.root, target or self.target, package or self.package)["results"][0]

    def assert_state(self, report, state):
        self.assertEqual(report["evidenceState"], state, report)
        self.assertEqual(report["exitCode"], 0 if state == "visible-effect" else 1)
        self.assertIs(report["effectPassed"], state == "visible-effect")
        self.assertIs(report["lifecyclePassed"], state != "no-real-evidence")
        if state != "visible-effect":
            self.assertTrue(report["reasons"])

    def run_cli(self, *arguments):
        return subprocess.run(
            [sys.executable, "-B", "-c", GUARDED_RUNNER, str(SCRIPT), *map(str, arguments)],
            capture_output=True, text=True, timeout=5,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))

    def snapshot(self):
        return {str(path.relative_to(self.root)): path.read_bytes() if path.is_file() else None
                for path in self.root.rglob("*") if not path.is_symlink()}

    def test_single_package_selection_does_not_require_other_packages(self):
        self.fixture()
        before = self.snapshot()
        process = self.run_cli("batch7", self.root, self.target, self.package)
        self.assertEqual(process.returncode, 1, process.stderr)
        report = json.loads(process.stdout)
        self.assertTrue(report["readOnly"])
        self.assertEqual([row["package"] for row in report["results"]], [self.package])
        self.assert_state(report["results"][0], "lifecycle-only")
        self.assertIn("PNG image reference", report["results"][0]["reasons"][0])
        self.assertEqual(before, self.snapshot())

    def test_whole_batch_cli_reports_each_package_for_both_declared_real_hosts(self):
        for target in ("com.apple.TextEdit", "com.apple.Preview"):
            with self.subTest(target=target):
                for package in evidence.BATCH7:
                    self.fixture(package, target)
                before = self.snapshot()
                process = self.run_cli("batch7", self.root, target)
                self.assertEqual(process.returncode, 1, process.stderr)
                report = json.loads(process.stdout)
                self.assertEqual(report["target"], target)
                self.assertEqual([row["package"] for row in report["results"]], list(evidence.BATCH7))
                for row in report["results"]:
                    self.assert_state(row, "lifecycle-only")
                self.assertEqual(before, self.snapshot())

    def test_mixed_batch_never_hides_lifecycle_only_or_missing_evidence(self):
        self.fixture()
        directory, record, _ = self.fixture("TrafficLightsDisabler")
        record.pop("effectPassed")
        self.dump(directory / "result.json", record)
        process = self.run_cli("batch7", self.root, self.target)
        self.assertEqual(process.returncode, 1, process.stderr)
        report = json.loads(process.stdout)
        self.assertEqual(report["exitCode"], 1)
        self.assertEqual([row["evidenceState"] for row in report["results"]],
                         ["lifecycle-only", "lifecycle-only", "no-real-evidence"])

    def test_standalone_three_state_receipt_preserves_and_reverifies_native_rpcs(self):
        directory, record, rows = self.fixture()
        record.update(evidenceState="visible-effect", receipts=rows)
        self.dump(directory / "receipt.json", record)
        (directory / "result.json").unlink()
        for path in directory.glob("rpc-*.json"):
            path.unlink()
        process = self.run_cli("batch7", self.root, self.target, self.package)
        self.assertEqual(process.returncode, 1, process.stderr)
        report = json.loads(process.stdout)["results"][0]
        self.assert_state(report, "lifecycle-only")
        self.assertEqual(report["sources"], [f"{self.target}/{self.package}/receipt.json"])

    def test_three_state_label_alone_and_no_real_evidence_receipt_never_pass(self):
        directory, record, _ = self.fixture()
        (directory / "result.json").unlink()
        for value in ({"runID": self.root.name, "target": self.target, "package": self.package,
                       "evidenceState": "visible-effect"},
                      dict(record, evidenceState="no-real-evidence"),
                      dict(record, evidenceState="unknown")):
            with self.subTest(value=value.get("evidenceState")):
                self.dump(directory / "receipt.json", value)
                self.assert_state(self.select(), "no-real-evidence")

    def test_successful_legacy_result_is_not_an_implicit_visible_effect(self):
        directory, record, _ = self.fixture()
        for claim in (None, False, "true", 1):
            with self.subTest(claim=claim):
                record["effectPassed"] = claim
                self.dump(directory / "result.json", record)
                self.assert_state(self.select(), "lifecycle-only")
        record.pop("effectPassed")
        self.dump(directory / "result.json", record)
        self.assert_state(self.select(), "lifecycle-only")

    def test_effect_only_failure_retains_lifecycle_but_does_not_pass(self):
        directory, record, _ = self.fixture()
        record.update(exitCode=1, effectFailure="temporary effect boundary failure")
        self.dump(directory / "result.json", record)
        report = self.select()
        self.assert_state(report, "lifecycle-only")
        self.assertEqual(report["resultExitCode"], 1)
        record["failure"] = "worker failed too"
        self.dump(directory / "result.json", record)
        self.assert_state(self.select(), "no-real-evidence")

    def test_explicit_lifecycle_only_receipt_caps_a_positive_effect_claim(self):
        directory, record, _ = self.fixture()
        self.dump(directory / "receipt.json", dict(record, evidenceState="lifecycle-only"))
        self.assert_state(self.select(), "lifecycle-only")

    def test_result_and_receipt_cannot_disagree_or_fallback_from_bad_result(self):
        for key, value in (("runID", "MF-other"), ("package", "WindowInverter"),
                           ("binarySHA256", "2" * 64), ("workerExitCode", 3),
                           ("exitCode", 1), ("lifecyclePassed", False)):
            with self.subTest(key=key):
                directory, record, _ = self.fixture()
                receipt = copy.deepcopy(record)
                receipt[key] = value
                self.dump(directory / "receipt.json", receipt)
                self.assert_state(self.select(), "no-real-evidence")
        self.dump(directory / "receipt.json", record)
        (directory / "result.json").write_text("{", encoding="utf-8")
        self.assert_state(self.select(), "no-real-evidence")

    def test_missing_root_package_result_or_rpc_never_creates_evidence(self):
        missing_root = self.root / "not-created"
        report = evidence.select_batch7(missing_root, self.target)
        self.assertFalse(missing_root.exists())
        self.assertEqual(len(report["results"]), 3)
        for row in report["results"]:
            self.assert_state(row, "no-real-evidence")
        self.assert_state(self.select(), "no-real-evidence")
        directory, _, _ = self.fixture()
        for name in ("result.json", "rpc-001-enable.json", "rpc-002-disable.json", "rpc-003-unload.json"):
            with self.subTest(name=name):
                data = (directory / name).read_bytes()
                (directory / name).unlink()
                self.assert_state(self.select(), "no-real-evidence")
                (directory / name).write_bytes(data)

    def test_run_target_package_module_and_binary_identity_must_match(self):
        for key, value in (("runID", "MF-other"), ("target", "com.apple.Preview"),
                           ("package", "WindowInverter"), ("moduleId", evidence.BATCH7_MODULES["WindowInverter"]),
                           ("binarySHA256", "")):
            with self.subTest(key=key):
                directory, record, _ = self.fixture()
                record[key] = value
                self.dump(directory / "result.json", record)
                self.assert_state(self.select(), "no-real-evidence")

    def test_rpc_identity_mismatch_is_not_rescued_by_successful_result(self):
        for key, value in (("runID", "MF-other"), ("target", "com.apple.Preview"),
                           ("package", "WindowInverter"), ("moduleId", "different"),
                           ("binarySHA256", "2" * 64)):
            with self.subTest(key=key):
                directory, _, rows = self.fixture()
                rows[1][key] = value
                self.dump(directory / "rpc-002-disable.json", rows[1])
                self.assert_state(self.select(), "no-real-evidence")

    def test_embedded_host_and_canonical_host_json_bind_the_same_process(self):
        for canonical in (True, False):
            for key, value in (("runID", "MF-other"), ("bundleId", "com.apple.Preview"),
                               ("pid", 72), ("pid", True), ("processStart", "different")):
                with self.subTest(canonical=canonical, key=key, value=value):
                    directory, record, _ = self.fixture()
                    if canonical:
                        host = dict(record["host"], **{key: value})
                        self.dump(directory.parent / "host.json", host)
                    else:
                        record["host"][key] = value
                        self.dump(directory / "result.json", record)
                    self.assert_state(self.select(), "no-real-evidence")

    def test_missing_identity_and_exit_fields_are_unobserved_not_defaults(self):
        for key in ("runID", "package", "moduleId", "host", "binarySHA256", "exitCode", "workerExitCode", "lifecyclePassed"):
            with self.subTest(key=key):
                directory, record, _ = self.fixture()
                record.pop(key)
                self.dump(directory / "result.json", record)
                self.assert_state(self.select(), "no-real-evidence")

    def test_exit_codes_require_integer_zero_and_failure_paths_are_not_success(self):
        for key in ("exitCode", "workerExitCode"):
            for value in (None, False, True, 0.0, "0", -1, 2):
                with self.subTest(key=key, value=value):
                    directory, record, _ = self.fixture()
                    record[key] = value
                    self.dump(directory / "result.json", record)
                    self.assert_state(self.select(), "no-real-evidence")
        for key, value in (("failure", "failed"), ("retainedForCleanup", True), ("lifecyclePassed", 1)):
            with self.subTest(key=key):
                directory, record, _ = self.fixture()
                record[key] = value
                self.dump(directory / "result.json", record)
                self.assert_state(self.select(), "no-real-evidence")

    def test_true_unload_requires_all_observations_with_strict_boolean_and_exit_types(self):
        for key, values in (("uninstalled", (None, False, 1, "true")),
                            ("dlcloseAttempted", (None, False, 1)),
                            ("unloadReturnCode", (None, False, 0.0, "0", 1)),
                            ("dlcloseReturn", (None, False, 0.0, "0", 1)),
                            ("stillResidentAfterDlclose", (None, True, 0, "false")),
                            ("imageMapped", (None, True, 0))):
            for value in values:
                with self.subTest(key=key, value=value):
                    directory, _, rows = self.fixture()
                    if value is None:
                        if key == "imageMapped":
                            rows[2]["response"][key] = None
                        else:
                            rows[2]["response"].pop(key)
                    else:
                        rows[2]["response"][key] = value
                    self.dump(directory / "rpc-003-unload.json", rows[2])
                    self.assert_state(self.select(), "no-real-evidence")

    def test_managed_steps_and_response_identity_must_confirm_the_same_teardown(self):
        for index, key, value in ((0, "ok", False), (0, "state", "disabled"),
                                  (0, "moduleId", "different"), (0, "targetBundleId", "com.apple.Preview"),
                                  (0, "hostPid", True), (1, "imageMapped", True), (1, "ok", False)):
            with self.subTest(index=index, key=key):
                directory, record, _ = self.fixture()
                record["steps"][index]["response"][key] = value
                self.dump(directory / "result.json", record)
                self.assert_state(self.select(), "no-real-evidence")

    def test_rpc_enable_disable_order_and_duplicates_cannot_select_a_favorable_unload(self):
        for index, operation in ((0, "disable"), (1, "enable"), (2, "disable")):
            with self.subTest(index=index):
                directory, _, rows = self.fixture()
                path = directory / f"rpc-{index + 1:03}-{rows[index]['operation']}.json"
                rows[index]["operation"] = operation
                self.dump(path, rows[index])
                self.assert_state(self.select(), "no-real-evidence")
        directory, _, rows = self.fixture()
        self.dump(directory / "rpc-004-unload.json", rows[2])
        self.assert_state(self.select(), "no-real-evidence")
        (directory / "rpc-004-unload.json").unlink()
        for index in (0, 1):
            for value in (False, "0", 0.0, 1):
                with self.subTest(index=index, value=value):
                    directory, _, rows = self.fixture()
                    rows[index]["response"] = value
                    self.dump(directory / f"rpc-{index + 1:03}-{rows[index]['operation']}.json", rows[index])
                    self.assert_state(self.select(), "no-real-evidence")

    def test_embedded_and_file_receipts_cannot_conflict(self):
        directory, record, rows = self.fixture()
        record["receipts"] = copy.deepcopy(rows)
        record["receipts"][2]["response"]["stillResidentAfterDlclose"] = True
        self.dump(directory / "result.json", record)
        self.assert_state(self.select(), "no-real-evidence")

    def test_missing_capture_retains_lifecycle_but_mismatched_identity_is_rejected(self):
        for key, value in (("baseline", None), ("after", {})):
            with self.subTest(key=key):
                directory, record, _ = self.fixture()
                record[key] = value
                self.dump(directory / "result.json", record)
                self.assert_state(self.select(), "lifecycle-only")
        for index in range(3):
            directory, _, rows = self.fixture()
            rows[index]["captureError"] = "temporary capture boundary failure"
            self.dump(directory / f"rpc-{index + 1:03}-{rows[index]['operation']}.json", rows[index])
            self.assert_state(self.select(), "lifecycle-only")
        directory, record, rows = self.fixture()
        record["restored"]["runID"] = "MF-other"
        self.dump(directory / "result.json", record)
        self.assert_state(self.select(), "no-real-evidence")
        directory, _, rows = self.fixture()
        rows[0]["window"]["windowNumber"] = 902
        self.dump(directory / "rpc-001-enable.json", rows[0])
        self.assert_state(self.select(), "no-real-evidence")

    def test_missing_or_outside_referenced_capture_never_passes_and_is_not_created(self):
        for image in ("not-created.png", str(self.temporary / "outside.png")):
            with self.subTest(image=image):
                directory, record, _ = self.fixture()
                record["after"]["image"] = image
                record["baseline"]["image"] = str(directory / "result.json")
                record["restored"]["image"] = str(directory.parent / "host.json")
                self.dump(directory / "result.json", record)
                self.assert_state(self.select(), "lifecycle-only")
                self.assertFalse((self.root / image).exists())

    def test_symlinked_evidence_cannot_escape_run_root(self):
        directory, record, _ = self.fixture()
        outside = self.temporary / "outside.json"
        self.dump(outside, record)
        for name in ("result.json", "rpc-003-unload.json"):
            with self.subTest(name=name):
                path = directory / name
                original = path.read_bytes()
                path.unlink()
                path.symlink_to(outside)
                self.assert_state(self.select(), "no-real-evidence")
                path.unlink()
                path.write_bytes(original)
        (directory.parent / "host.json").unlink()
        (directory.parent / "host.json").symlink_to(outside)
        self.assert_state(self.select(), "no-real-evidence")
        directory = self.root / self.target / "WindowInverter"
        directory.symlink_to(self.temporary, target_is_directory=True)
        self.assert_state(self.select("WindowInverter"), "no-real-evidence")

    def test_bad_json_utf8_duplicate_keys_and_nonobjects_are_reported_not_tracebacks(self):
        directory, _, _ = self.fixture()
        for data in (b"{", b"[]", b"null", b"\xff", b'{"runID":"a","runID":"b"}', b'{"exitCode":NaN}'):
            with self.subTest(data=data):
                (directory / "result.json").write_bytes(data)
                process = self.run_cli("batch7", self.root, self.target, self.package)
                self.assertEqual(process.returncode, 1, process.stderr)
                self.assert_state(json.loads(process.stdout)["results"][0], "no-real-evidence")
                self.assertEqual(process.stderr, "")
        directory, _, _ = self.fixture()
        for data in ([], {}, {"operation": "unload"}):
            self.dump(directory / "rpc-003-unload.json", data)
            self.assert_state(self.select(), "no-real-evidence")

    def test_cli_rejects_unrelated_packages_targets_and_execution_options(self):
        self.fixture()
        before = self.snapshot()
        for tail in (("WinBuddy",), ("--drag", "1,2,3,4"), ("Menufela", "WindowInverter")):
            with self.subTest(tail=tail):
                process = self.run_cli("batch7", self.root, self.target, *tail)
                self.assertEqual(process.returncode, 2, process.stderr)
                self.assertIn("error:", process.stderr)
        process = self.run_cli("batch7", self.root, "not-a-declared-host")
        self.assertEqual(process.returncode, 2, process.stderr)
        self.assertEqual(before, self.snapshot())

    def test_offline_help_does_not_import_runtime_or_open_a_host(self):
        process = self.run_cli("batch7", "--help")
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("root", process.stdout)
        self.assertIn("visible-effect", process.stdout)
        self.assertIn("receipt", process.stdout)


    def initialization_archive(self, response):
        directory, record, rows = self.fixture(process_start=1700000000.125)
        for path in directory.glob("rpc-*.json"):
            path.unlink()
        metadata = {key: record[key] for key in ("runID", "moduleId", "host", "binarySHA256")}
        data = {"state": "enabled", "faultCount": 0, "lastError": 0, "metrics": {}}
        extra = lambda operation, value: dict(metadata, operation=operation, response=value)
        archive = (("rpc-001-load_and_init.json", extra("load_and_init", response)),
                   ("rpc-002-enable.json", rows[0]),
                   ("rpc-003-status.json", extra("status", {"returnCode": 0, "data": data, "raw": json.dumps(data)})),
                   ("rpc-004-configure.json", extra("configure", {"returnCode": 0})),
                   ("rpc-006-disable.json", rows[1]),
                   ("rpc-008-unload.json", rows[2]))
        for name, row in archive:
            self.dump(directory / name, row)
        return directory

    def test_native_and_legacy_initialization_archives_keep_proven_lifecycle(self):
        native = {"loaded": True, "initReturnCode": 0, "probeReturnCode": 0}
        rich = dict(native, nativePid=71, runtimePid=71,
                    manifest={"moduleId": evidence.BATCH7_MODULES[self.package], "targetBundleId": self.target},
                    probe={"moduleId": evidence.BATCH7_MODULES[self.package], "modulePid": 71})
        for response in (native, rich, 0, {"returnCode": 0}):
            with self.subTest(response=response):
                self.initialization_archive(response)
                before = self.snapshot()
                process = self.run_cli("batch7", self.root, self.target, self.package)
                self.assertEqual(process.returncode, 1, process.stderr)
                report = json.loads(process.stdout)["results"][0]
                self.assert_state(report, "lifecycle-only")
                self.assertIn("PNG image reference", report["reasons"][0])
                self.assertEqual(before, self.snapshot())

    def test_native_initialization_requires_loaded_and_integer_init_probe_success(self):
        native = {"loaded": True, "initReturnCode": 0, "probeReturnCode": 0, "returnCode": 0}
        for key, values in (("loaded", (None, False, 1, 1.0, "true")),
                            ("initReturnCode", (None, False, True, 0.0, "0", 1, -1)),
                            ("probeReturnCode", (None, False, True, 0.0, "0", 1, -1))):
            for value in values:
                with self.subTest(key=key, value=value):
                    response = dict(native)
                    if value is None:
                        response.pop(key)
                    else:
                        response[key] = value
                    self.initialization_archive(response)
                    self.assert_state(self.select(), "no-real-evidence")
        for response in ({}, {"loaded": True}, {"initReturnCode": 0}, {"probeReturnCode": 0},
                         {"returnCode": 0, "loaded": True}, {"returnCode": 0, "initReturnCode": 0},
                         False, 0.0, "0", {"returnCode": False}):
            with self.subTest(response=response):
                self.initialization_archive(response)
                self.assert_state(self.select(), "no-real-evidence")

    def test_native_initialization_rejects_conflicting_failure_and_identity_fields(self):
        native = {"loaded": True, "initReturnCode": 0, "probeReturnCode": 0}
        for key, value in (("returnCode", 1), ("returnCode", False), ("exitCode", 1),
                           ("unloadReturnCode", 1), ("dlcloseReturn", 1),
                           ("ok", False), ("error", "failed"), ("imageMapped", False),
                           ("nativePid", 72), ("nativePid", True), ("runtimePid", 71.0),
                           ("manifest", None), ("manifest", {"moduleId": "different"}),
                           ("manifest", {"targetBundleId": "com.apple.Preview"}),
                           ("probe", []), ("probe", {"moduleId": "different"}),
                           ("probe", {"modulePid": 72}), ("probe", {"modulePid": True}),
                           ("probe", {"error": "failed"})):
            with self.subTest(key=key, value=value):
                self.initialization_archive(dict(native, **{key: value}))
                self.assert_state(self.select(), "no-real-evidence")

    def test_initialization_success_shape_cannot_substitute_for_toggle_returns(self):
        native = {"loaded": True, "initReturnCode": 0, "probeReturnCode": 0}
        for name in ("rpc-002-enable.json", "rpc-004-configure.json", "rpc-006-disable.json"):
            with self.subTest(name=name):
                directory = self.initialization_archive(native)
                path = directory / name
                row = json.loads(path.read_text(encoding="utf-8"))
                row["response"] = native
                self.dump(path, row)
                self.assert_state(self.select(), "no-real-evidence")

    def test_status_and_unload_keep_their_independent_return_types(self):
        native = {"loaded": True, "initReturnCode": 0, "probeReturnCode": 0}
        for name, field, value in (("rpc-003-status.json", "returnCode", False),
                                    ("rpc-003-status.json", "returnCode", 1),
                                    ("rpc-008-unload.json", "unloadReturnCode", 0.0),
                                    ("rpc-008-unload.json", "stillResidentAfterDlclose", True)):
            with self.subTest(name=name, field=field):
                directory = self.initialization_archive(native)
                path = directory / name
                row = json.loads(path.read_text(encoding="utf-8"))
                row["response"][field] = value
                self.dump(path, row)
                self.assert_state(self.select(), "no-real-evidence")

    def test_legacy_numeric_and_ps_starts_and_wrapped_returns_prove_only_lifecycle(self):
        for start in (1700000000, 1700000000.125, "ps:temporary-start-identity"):
            with self.subTest(start=start):
                directory, _, rows = self.fixture(process_start=start)
                for index, operation in ((0, "enable"), (1, "disable")):
                    rows[index]["response"] = {"returnCode": 0}
                    self.dump(directory / f"rpc-{index + 1:03}-{operation}.json", rows[index])
                report = self.select()
                self.assert_state(report, "lifecycle-only")
                self.assertIn("PNG image reference", report["reasons"][0])

    def test_invalid_process_starts_never_coerce_to_an_identity(self):
        for start in (None, False, True, 0, -1, 0.0, -0.5, float("nan"), float("inf"),
                      -float("inf"), "", "ps:", "nan", "1700000000.125"):
            with self.subTest(start=start):
                self.fixture(process_start=start)
                self.assert_state(self.select(), "no-real-evidence")

    def test_optional_window_identity_fields_must_match_without_coercion(self):
        for location in ("result", "rpc"):
            for key, value in (("pid", 72), ("pid", True), ("hostPid", 72),
                               ("processStart", 1700000001.25), ("processStart", False),
                               ("hostProcessStart", "ps:wrong-start")):
                with self.subTest(location=location, key=key, value=value):
                    directory, record, rows = self.fixture(process_start=1700000000.125)
                    if location == "result":
                        record["after"][key] = value
                        self.dump(directory / "result.json", record)
                    else:
                        rows[0]["window"][key] = value
                        self.dump(directory / "rpc-001-enable.json", rows[0])
                    self.assert_state(self.select(), "no-real-evidence")

    def test_host_json_window_number_and_top_level_aliases_cannot_conflict(self):
        for key, value in (("windowNumber", 902), ("windowNumber", True), ("processStart", 1700000001.125)):
            with self.subTest(key=key, value=value):
                directory, record, _ = self.fixture(process_start=1700000000.125)
                host = dict(record["host"], **{key: value})
                self.dump(directory.parent / "host.json", host)
                self.assert_state(self.select(), "no-real-evidence")
        for key, value in (("pid", 72), ("hostPid", 72), ("processStart", "ps:wrong-start"),
                           ("bundleId", "com.apple.Preview")):
            with self.subTest(key=key):
                directory, record, _ = self.fixture()
                record[key] = value
                self.dump(directory / "result.json", record)
                self.assert_state(self.select(), "no-real-evidence")

    def test_wrapped_return_codes_reject_boolean_nonzero_or_contradictory_fields(self):
        for response in ({"returnCode": False}, {"returnCode": 0.0}, {"returnCode": "0"},
                         {"returnCode": 1}, {"returnCode": 0, "ok": False},
                         {"returnCode": 0, "exitCode": 1}, {"returnCode": 0, "error": "failed"},
                         {"returnCode": 0, "hostPid": 72}, {"returnCode": 0, "pid": True},
                         {"returnCode": 0, "processStart": "ps:wrong-start"},
                         {"returnCode": 0, "instances": [{"pid": 72}]}):
            with self.subTest(response=response):
                directory, _, rows = self.fixture()
                rows[0]["response"] = response
                self.dump(directory / "rpc-001-enable.json", rows[0])
                self.assert_state(self.select(), "no-real-evidence")

    def test_unload_cannot_contradict_its_success_flags(self):
        for key, value in (("returnCode", 1), ("ok", False), ("dlcloseError", "failed"),
                           ("postDlcloseNoloadHandle", "0x123")):
            with self.subTest(key=key):
                directory, _, rows = self.fixture()
                rows[2]["response"][key] = value
                self.dump(directory / "rpc-003-unload.json", rows[2])
                self.assert_state(self.select(), "no-real-evidence")

    def test_finder_terminal_and_fixture_cannot_claim_real_batch7_evidence(self):
        for target in ("com.apple.finder", "com.apple.Terminal", "com.macfoundry.ecosystem.batch2-fixture"):
            with self.subTest(target=target):
                self.fixture(target=target)
                self.assert_state(self.select(target=target), "no-real-evidence")
                process = self.run_cli("batch7", self.root, target, self.package)
                self.assertEqual(process.returncode, 2, process.stderr)

    def test_existing_empty_directories_and_missing_host_stay_nonpassing(self):
        for package in evidence.BATCH7:
            (self.root / self.target / package).mkdir(parents=True)
        before = self.snapshot()
        process = self.run_cli("batch7", self.root, self.target)
        self.assertEqual(process.returncode, 1, process.stderr)
        for report in json.loads(process.stdout)["results"]:
            self.assert_state(report, "no-real-evidence")
        self.assertEqual(before, self.snapshot())
        directory, _, _ = self.fixture()
        (directory.parent / "host.json").unlink()
        report = self.select()
        self.assert_state(report, "lifecycle-only")
        self.assertIn("host.json", report["reasons"][0])

    def test_empty_invalid_and_reused_png_references_cannot_make_cli_visible(self):
        for case in ("empty", "invalid", "reused"):
            with self.subTest(case=case):
                directory, record, _ = self.fixture()
                paths = [directory / f"invalid-input-{index}.png" for index in range(3)]
                for path in paths:
                    # Deliberately invalid inputs, never generated screenshot fixtures.
                    path.write_bytes(b"" if case == "empty" else b"not PNG data")
                if case == "reused":
                    paths = [paths[0]] * 3
                for key, path in zip(("baseline", "after", "restored"), paths):
                    record[key]["image"] = str(path)
                self.dump(directory / "result.json", record)
                before = self.snapshot()
                process = self.run_cli("batch7", self.root, self.target, self.package)
                self.assertEqual(process.returncode, 1, process.stderr)
                report = json.loads(process.stdout)["results"][0]
                self.assert_state(report, "lifecycle-only")
                expected = {"empty": "empty PNG", "invalid": "not a PNG", "reused": "paths are reused"}[case]
                self.assertIn(expected, report["reasons"][0])
                self.assertEqual(before, self.snapshot())

    def test_hardlinked_stage_aliases_are_rejected_without_decoding(self):
        paths = [self.root / f"invalid-input-{index}.png" for index in range(3)]
        paths[0].write_bytes(b"not PNG data")
        for path in paths[1:]:
            path.hardlink_to(paths[0])
        with self.assertRaisesRegex(evidence.EvidenceError, "files are aliases"):
            evidence._verify_png_triplet(paths, self.root)

    def test_existing_repository_png_decodes_but_no_effect_cannot_pass(self):
        # Existing documentation asset, not a generated or attributed App screenshot.
        source = ROOT / "docs/assets/macfoundry-app-showcase.png"
        api = evidence._png_api()
        image = api.load_png(source)
        proof = api.triplet(image, image, image)
        self.assertFalse(proof["passed"])
        self.assertFalse(proof["before_vs_after"]["passed"])
        self.assertEqual(proof["before_vs_after"]["changedPixels"], 0)
        self.assertTrue(proof["before_vs_unloaded"]["passed"])

    def test_legacy_library_helpers_and_offline_main_restore_interpreter_state(self):
        directory, _, _ = self.fixture()
        path_before, bytecode_before = list(sys.path), sys.dont_write_bytecode
        try:
            sys.path.insert(0, str(SCRIPT.parent))
            subject = importlib.util.spec_from_file_location("mf_legacy_runner_consumer", SCRIPT)
            runner = importlib.util.module_from_spec(subject)
            subject.loader.exec_module(runner)
            source = directory / "result.json"
            self.assertEqual(runner.document_digest(source), hashlib.sha256(source.read_bytes()).hexdigest())
            for previous in (False, True):
                sys.dont_write_bytecode = previous
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(runner.main(["batch7", str(self.root), self.target, self.package]), 1)
                self.assertIs(sys.dont_write_bytecode, previous)
                with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as result:
                    runner.main(["batch7", "--help"])
                self.assertEqual(result.exception.code, 0)
                self.assertIs(sys.dont_write_bytecode, previous)
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as result:
                    runner.main(["batch7", str(self.root), "com.apple.Terminal"])
                self.assertEqual(result.exception.code, 2)
                self.assertIs(sys.dont_write_bytecode, previous)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as result:
                runner.main(["package", str(self.root), self.target, self.package])
            self.assertEqual(result.exception.code, 2)
        finally:
            sys.path[:] = path_before
            sys.dont_write_bytecode = bytecode_before


if __name__ == "__main__":
    unittest.main()
