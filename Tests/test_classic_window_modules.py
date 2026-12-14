# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Scoped manifest behavior and genuine native consumer-window verification."""
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Runtime"))
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config


class ClassicWindowModules(unittest.TestCase):
    def test_only_explicit_targets_and_boolean_hot_config(self):
        for name, key in (("NoShadows", "hideShadow"), ("WindowTitleHider", "hideTitle"), ("WindowIconHider", "hideIcon")):
            with self.subTest(module=name):
                manifest = load_manifest_file(ROOT / "Modules" / name / "module.json")
                self.assertEqual({t["bundleId"] for t in manifest["targets"]},
                                 {"com.apple.TextEdit", "com.apple.Preview", "com.macfoundry.ecosystem.fixture",
                                  "com.macfoundry.ecosystem.batch2-fixture"})
                schema = manifest["configSchema"]
                self.assertEqual(validate_config({}, schema), {key: True})
                self.assertEqual(validate_config({key: False}, schema), {key: False})
                for invalid in ({key: 1}, {key: "false"}, {"wildcardTarget": "*"}):
                    with self.assertRaises(ManifestValidationError):
                        validate_config(invalid, schema)

    @unittest.skipUnless(sys.platform == "darwin", "Requires genuine AppKit windows and native dylibs")
    def test_native_reversible_consumers_in_both_architectures(self):
        spec = importlib.util.spec_from_file_location("classic_run", ROOT / "Verification/ClassicWindowModules/run.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        results = runner.verify("all")
        self.assertEqual({r["architecture"] for r in results}, {"arm64", "arm64e"})
        for result in results:
            self.assertEqual(result["hostBundleId"], "com.macfoundry.ecosystem.fixture")
            self.assertEqual(result["windowStateFields"], ["hasShadow", "titleVisibility", "proxyHidden"])
            for row in result["windowStates"]:
                with self.subTest(architecture=result["architecture"], step=row["step"]):
                    self.assertEqual(row["actual"], row["expected"])
                    self.assertIn("临时文档", row["accessibilityTitle"])
                    self.assertEqual(row["document"], "ecosystem-fixture-document.txt")
            expected_keys = {"windowNumber", "hasShadow", "titleVisibility", "proxyPresent", "proxyHidden"}
            observations = [row for receipt in result["sdkWindowDiagnostics"] for row in receipt["windows"]]
            self.assertTrue(any(row["proxyHidden"] is None for row in observations))
            for row in observations:
                self.assertEqual(set(row), expected_keys)
                self.assertIsInstance(row["hasShadow"], bool)
                self.assertIsInstance(row["proxyPresent"], bool)
                self.assertEqual(row["proxyPresent"], row["proxyHidden"] is not None)


if __name__ == "__main__":
    unittest.main()
