# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Batch 2 admission/config consumers and the native AppKit acceptance record."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Runtime"))
from ew_framework.manifest import (ManifestValidationError, check_manifest_conflicts,
                                   load_manifest_file, validate_config)

HOST = "com.macfoundry.ecosystem.batch2-fixture"
CLASSIC = ("NoShadows", "WindowTitleHider", "WindowIconHider")
DEFAULTS = {
    "MEMiniMe": {"compact": True},
    "StopStoplightLight": {"hideButtons": True},
    "LessWidgets": {"hideClose": False, "hideMinimize": True, "hideZoom": True},
    "WinBuddy": {"hideShadow": True, "hideTitleBar": False, "border": False, "borderWidth": 2,
                 "activeBorderColor": "#3B82F6", "inactiveBorderColor": "#808080",
                 "hideMenuBarWhenActive": False, "hideDockWhenActive": False},
}


def manifest(name):
    return load_manifest_file(ROOT / "Modules" / name / "module.json")


class Batch2Modules(unittest.TestCase):
    def test_only_explicit_hosts_and_coexistence_with_classic_modules(self):
        installed = [manifest(name) for name in CLASSIC]
        for name in DEFAULTS:
            with self.subTest(module=name):
                module = manifest(name)
                self.assertEqual({t["bundleId"]: t["minOsVersion"] for t in module["targets"]},
                                 {"com.apple.TextEdit": "14.0", "com.apple.Preview": "14.0", HOST: "14.0"})
                self.assertEqual(set(module["capabilities"]), {"observe", "hook_window", "config_ipc"})
                self.assertEqual(check_manifest_conflicts(module, installed), [])
                installed.append(module)

    def test_partial_boolean_changes_preserve_other_controls(self):
        for name, defaults in DEFAULTS.items():
            with self.subTest(module=name):
                module = manifest(name)
                schema = module["configSchema"]
                self.assertEqual(module["defaultConfig"], defaults)
                self.assertEqual(validate_config({}, schema), defaults)
                with self.assertRaises(ManifestValidationError):
                    validate_config({"target": "*"}, schema)
                for key, default in defaults.items():
                    if not isinstance(default, bool):
                        continue
                    change = {key: not default}
                    self.assertEqual(validate_config(change, schema, module["defaultConfig"]),
                                     {**defaults, **change})
                    for value in (0, 1, "false", None):
                        with self.subTest(key=key, invalid=value), self.assertRaises(ManifestValidationError):
                            validate_config({key: value}, schema)

    def test_win_buddy_border_range_and_color_types(self):
        schema = manifest("WinBuddy")["configSchema"]
        for width in (1, 2.5, 8):
            changes = {"border": True, "borderWidth": width, "activeBorderColor": "#aBc123",
                       "inactiveBorderColor": "#001122"}
            self.assertEqual(validate_config(changes, schema), {**DEFAULTS["WinBuddy"], **changes})
        for value in (0.99, 8.01, True, "2", float("inf"), float("nan")):
            with self.subTest(invalid=value), self.assertRaises(ManifestValidationError):
                validate_config({"borderWidth": value}, schema)
        for key in ("activeBorderColor", "inactiveBorderColor"):
            with self.subTest(key=key), self.assertRaises(ManifestValidationError):
                validate_config({key: 0xABC123}, schema)

    @unittest.skipUnless(sys.platform == "darwin", "Requires genuine AppKit windows and an Apple silicon Mac")
    def test_native_window_states_and_exact_package_evidence(self):
        spec = importlib.util.spec_from_file_location("batch2_run", ROOT / "Verification/Batch2Modules/run.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        runner.verify("all")
        out = ROOT / "build/batch2-modules"
        report = json.loads((out / "acceptance.json").read_text(encoding="utf-8"))
        self.assertIs(report["ok"], True)
        self.assertCountEqual([r["architecture"] for r in report["results"]], ["arm64", "arm64e"])
        for result in report["results"]:
            self.assertEqual(result["hostBundleId"], HOST)
            self.assertTrue(result["windowStates"])
            self.assertEqual(result["hostPid"], result["launch"]["hostPid"])
            self.assertEqual(result["runID"], result["launch"]["runID"])
            self.assertEqual(result["launch"]["hostBundleId"], HOST)
            self.assertIs(result["launch"]["terminationObserved"], True)
            for index, row in enumerate(result["windowStates"]):
                with self.subTest(architecture=result["architecture"], row=index):
                    self.assertEqual(row["actual"], row["expected"])
        packages = set(DEFAULTS) | {f"compat/{name}" for name in CLASSIC}
        self.assertEqual(set(report["packages"]), packages)
        for directory, hashes in report["packages"].items():
            with self.subTest(package=directory):
                package = out / directory
                source = ROOT / "Modules" / package.name / "module.json"
                entry = load_manifest_file(package / "module.json")["entryDylib"]
                self.assertEqual(hashes["manifestSHA256"], hashlib.sha256(source.read_bytes()).hexdigest())
                self.assertEqual(hashes["binarySHA256"], hashlib.sha256((package / entry).read_bytes()).hexdigest())
        self.assertEqual(set(report["execution"]), {"arm64", "arm64e"})
        for architecture, execution in report["execution"].items():
            self.assertEqual(set(execution["packages"]), packages)
            for directory, hashes in execution["packages"].items():
                package = out / execution["root"] / directory
                entry = load_manifest_file(package / "module.json")["entryDylib"]
                self.assertEqual(hashes["binarySHA256"], hashlib.sha256((package / entry).read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
