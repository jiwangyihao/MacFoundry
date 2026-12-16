# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Host isolation contracts and native consumer-visible adapter behavior."""
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Runtime"))
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config


class HostSpecificModules(unittest.TestCase):
    def test_only_assigned_host_and_independent_fixture_can_be_approved(self):
        for name, target, key in (("TerminalCopyOnSelect", "com.apple.Terminal", "copyOnSelect"),
                                  ("PreviewNoSidebar", "com.apple.Preview", "hideOnOpen"),
                                  ("FinderSidebar", "com.apple.finder", "colorIcons")):
            with self.subTest(module=name):
                m = load_manifest_file(ROOT / "Modules" / name / "module.json")
                self.assertEqual({t["bundleId"] for t in m["targets"]}, {target, "com.macfoundry.ecosystem.hosts-fixture"})
                self.assertIs(validate_config({key: False}, m["configSchema"])[key], False)
                for invalid in ({key: "false"}, {key: 1}, {"target": "*"}):
                    with self.assertRaises(ManifestValidationError):
                        validate_config(invalid, m["configSchema"])

    def test_finder_window_selection_rejects_invalid_scope(self):
        m = load_manifest_file(ROOT / "Modules/FinderSidebar/module.json")
        selected = validate_config({"windowNumber": 417, "colorIcons": False}, m["configSchema"], m["defaultConfig"], apply_defaults=True)
        self.assertEqual(selected["windowNumber"], 417)
        self.assertIs(selected["colorIcons"], False)
        for number in (-1, 2147483648, True, 0.0, 1.0, 1.5, "417"):
            with self.subTest(number=number), self.assertRaises(ManifestValidationError):
                validate_config({"windowNumber": number}, m["configSchema"])

    def native_receipts(self, packages, suffixes):
        spec = importlib.util.spec_from_file_location("hosts_runner", ROOT / "Verification/HostSpecificModules/run.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        receipts = runner.verify(packages)
        self.assertEqual({(r["moduleId"], r["architecture"]) for r in receipts},
                         {("com.macfoundry." + suffix, arch) for arch in ("arm64", "arm64e")
                          for suffix in suffixes})
        for r in receipts:
            self.assertTrue(r["unmapped"])
            self.assertEqual(r["afterDisable"]["activeHooks"], 0)
            self.assertGreater(r["beforeDisable"]["metrics"]["effectCount"], 0)
        return receipts

    @unittest.skipUnless(sys.platform == "darwin", "Native AppKit fixture requires macOS")
    def test_terminal_clipboard_isolation(self):
        for r in self.native_receipts(("TerminalCopyOnSelect",), ("terminal-copy-on-select",)):
            selection = r["selection"]
            self.assertTrue(selection["generalBoardUntouched"] and selection["generalGetterRestored"])
            self.assertTrue(selection["nativeDoubleClickCopied"])
            self.assertEqual(selection["ordinaryClickWrites"], 0)
            self.assertEqual(selection["writesAfterDisable"], 0)

    @unittest.skipUnless(sys.platform == "darwin", "Native AppKit fixture requires macOS")
    def test_preview_read_only_diagnostics_and_restoration(self):
        for r in self.native_receipts(("PreviewNoSidebar",), ("preview-no-sidebar",)):
            self.assertTrue(r["sidebar"]["userChoicePreserved"] and r["sidebar"]["restoredVisible"])
            failure = r["unmatched"]
            self.assertEqual(failure["lastOutcome"], "no-standard-sidebar")
            self.assertEqual(failure["effectCount"], 0)
            self.assertNotIn("windowStructures", r["afterDisable"]["metrics"])
            windows = failure["windowStructures"]
            self.assertEqual(len(windows), 2)
            nested = next(w for w in windows if w["contentViewController"] is not None)
            self.assertEqual(nested["children"][0]["class"], "NSSplitViewController")
            self.assertEqual(len(nested["children"][0]["children"]), 2)
            self.assertTrue(all(not i["sidebar"] for i in nested["splitViews"][0]["items"]))
            cases = r["delegateSidebar"]
            for case, outcome, delta, during, restored in (
                ("visible", "collapsed", 1, True, False),
                ("alreadyHidden", "already-collapsed", 0, True, True),
                ("programmaticOnly", "collapsed", 1, True, False),
                ("unrelated", "no-standard-sidebar", 0, False, False),
            ):
                with self.subTest(architecture=r["architecture"], case=case):
                    result = cases[case]
                    self.assertEqual((result["outcome"], result["effectDelta"], result["during"], result["restored"]),
                                     (outcome, delta, during, restored))
                    split = result["structure"]["splitViews"][0]
                    self.assertEqual([item["sidebar"] for item in split["items"]], [True, False, False])
                    self.assertEqual([item["collapsed"] for item in split["items"]], [during, False, True])
                    if case == "programmaticOnly":
                        self.assertFalse(split["items"][0]["canCollapse"])
            for window in [*windows, r["standardWindow"], *(case["structure"] for case in cases.values())]:
                self.assertEqual(set(window), {"windowNumber", "contentViewController", "children",
                                               "contentView", "splitViews", "truncated"})
                self.assertFalse(window["truncated"])
                self.assertNotIn("PRIVATE_", str(window))
                self.assertNotIn("sample.", str(window))
                self.assertNotIn("/", str(window))
                children = list(window["children"])
                while children:
                    node = children.pop()
                    self.assertEqual(set(node), {"class", "children"})
                    children.extend(node["children"])
                for split in window["splitViews"]:
                    self.assertEqual(set(split), {"class", "path", "vertical", "arrangedSubviewCount", "panes",
                                                  "delegate", "delegateIsSplitController", "controller",
                                                  "controllerIsSplitController", "items"})
                    self.assertEqual(split["path"][0], window["contentView"])
                    self.assertEqual(split["path"][-1], split["class"])
                    for pane in split["panes"]:
                        self.assertEqual(set(pane), {"class", "hidden", "isSubviewCollapsed"})
                    for item in split["items"]:
                        self.assertEqual(set(item), {"controller", "behavior", "sidebar", "canCollapse", "collapsed"})

    @unittest.skipUnless(sys.platform == "darwin", "Native AppKit fixture requires macOS")
    def test_finder_sidebar_restoration(self):
        for r in self.native_receipts(("FinderSidebar",), ("finder-sidebar",)):
            self.assertTrue(r["locations"]["unknownUnchanged"] and r["locations"]["contentUnchanged"])
            self.assertTrue(r["locations"]["hostChangePreserved"] and r["locations"]["restored"])
