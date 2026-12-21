"""Unit tests for MacFoundry Finder Sync extension invariants and ewctl finder-sync CLI."""
import io
import json
from pathlib import Path
import plistlib
import subprocess
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
FINDER_SYNC_VERSION = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
RUNTIME_DIR = REPO_ROOT / "Runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))
from ew_framework.admission import ValidationError
from ew_framework.ewctl import (
    FINDER_SYNC_BUNDLE_ID,
    FINDER_SYNC_CONFIG_NOTIFICATION,
    EwctlController,
    _finder_sync_config_json_path,
    _normalize_finder_modules_root,
    _parse_pluginkit_entries,
    format_human,
    run_ewctl,
)
from ew_framework.launchagent import ServiceConfig


class FinderSyncSourceContractTests(unittest.TestCase):
    def test_entitlements_remain_strict_sandbox_without_extra_privileges(self):
        ent = plistlib.loads((REPO_ROOT / "Apps/FinderSync/FinderSync.entitlements").read_bytes())
        self.assertEqual(
            ent,
            {
                "com.apple.security.app-sandbox": True,
                "com.apple.security.files.user-selected.read-only": True,
            },
        )

    def test_swift_source_provides_default_root_hot_reload_and_menus(self):
        src = (REPO_ROOT / "Apps/FinderSync/FinderSync.swift").read_text(encoding="utf-8")
        self.assertIn("getpwuid(getuid())", src)
        self.assertIn(".local/share/MacFoundry/modules", src)
        self.assertIn("com.macfoundry.Manager.FinderSync.configChanged", src)
        self.assertIn("DistributedNotificationCenter.default()", src)
        for menu_kind in (".toolbarItemMenu", ".contextualMenuForContainer", ".contextualMenuForItems"):
            self.assertIn(menu_kind, src)
        self.assertIn("module.json", src)
        self.assertIn("config.json", src)
        self.assertIn("isTemplate = false", src)


class FinderSyncCLITests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.plist = self.root / "container" / f"{FINDER_SYNC_BUNDLE_ID}.plist"
        self.modules_dir = self.root / "modules"
        self.modules_dir.mkdir(parents=True)
        self.commands = []
        self.notifications = []
        self.election = " "
        self.running_pids = []

        def fake_run(argv, cwd=None, timeout=60.0):
            self.commands.append(list(argv))
            if argv[0] == "/usr/bin/pluginkit":
                if "-e" in argv:
                    mode = argv[argv.index("-e") + 1]
                    self.election = "+" if mode == "use" else ("-" if mode == "ignore" else " ")
                    self.running_pids = [42420] if mode == "use" else []
                    return 0, "", ""
                line = (
                    f"{self.election}    {FINDER_SYNC_BUNDLE_ID}({FINDER_SYNC_VERSION})\t"
                    "E15CF7A5-828F-4963-994E-1E8AAA776B7E\t2026-12-18 03:35:56 +0000\t"
                    "/Applications/MacFoundry.app/Contents/PlugIns/MacFoundryFinderSync.appex\n"
                    " (1 plug-in)\n"
                )
                return 0, line, ""
            if argv[0] == "/usr/bin/pgrep":
                if self.running_pids:
                    return 0, "\n".join(str(p) for p in self.running_pids) + "\n", ""
                return 1, "", ""
            raise AssertionError(f"Unexpected command: {argv}")

        def fake_notify(name, obj):
            self.notifications.append((name, obj))
            return True

        cfg = ServiceConfig(
            repo_root=REPO_ROOT,
            launch_agents_dir=self.root / "LaunchAgents",
            log_dir=self.root / "logs",
            state_dir=self.root / "state",
            store_path=self.root / "admission.json",
            policy_path=self.root / "policy.json",
        )
        self.ctrl = EwctlController(
            cfg,
            run_cmd_fn=fake_run,
            platform_name="darwin",
            modules_dir=self.modules_dir,
            finder_sync_plist_path=self.plist,
            post_notification_fn=fake_notify,
        )

    def test_pluginkit_parser_handles_default_use_and_ignore(self):
        sample = (
            f"     com.macfoundry.Manager.FinderSync({FINDER_SYNC_VERSION})\tE15CF7A5-828F-4963-994E-1E8AAA776B7E\t2026-12-18 03:35:56 +0000\t/Applications/A.appex\n"
            f"+    com.macfoundry.Manager.FinderSync({FINDER_SYNC_VERSION})\t1BDDF29B-7F8F-456F-B26E-895403B9CA20\t2026-12-18 03:35:56 +0000\t/Applications/B.appex\n"
            f"-    com.macfoundry.Manager.FinderSync({FINDER_SYNC_VERSION})\t4CF7DD34-0777-4ACB-B920-7D16946A7F24\t2026-12-18 03:35:56 +0000\t/Applications/C.appex\n"
        )
        entries = _parse_pluginkit_entries(sample)
        self.assertEqual([e["election"] for e in entries], ["default", "use", "ignore"])
        self.assertEqual(entries[1]["version"], FINDER_SYNC_VERSION)
        self.assertEqual(entries[1]["path"], "/Applications/B.appex")

    def test_normalize_root_enforces_modules_basename_and_private_prefix(self):
        self.assertEqual(_normalize_finder_modules_root("/tmp/demo/Modules/"), "/private/tmp/demo/Modules")
        self.assertEqual(_normalize_finder_modules_root("/var/tmp/x/modules"), "/private/var/tmp/x/modules")
        with self.assertRaises(ValidationError):
            _normalize_finder_modules_root("/tmp/demo/not-valid")

    def test_enable_set_root_stop_and_disable_lifecycle(self):
        st0 = self.ctrl.finder_sync("status")
        self.assertTrue(st0["registered"])
        self.assertFalse(st0["enabled"])
        self.assertEqual(st0["runningExtensionInstances"], 0)
        self.assertEqual(st0["effectiveRoot"], _normalize_finder_modules_root(self.modules_dir))

        custom = self.root / "isolated" / "Modules"
        custom.mkdir(parents=True)
        st1 = self.ctrl.finder_sync("enable", root=custom)
        self.assertTrue(st1["enabled"])
        self.assertEqual(st1["runningPids"], [42420])
        self.assertEqual(st1["effectiveRoot"], _normalize_finder_modules_root(custom))
        self.assertEqual(
            self.notifications[-1],
            (FINDER_SYNC_CONFIG_NOTIFICATION, f"set:{_normalize_finder_modules_root(custom)}"),
        )
        stored = plistlib.loads(self.plist.read_bytes())
        self.assertFalse(stored["monitoringDisabled"])
        self.assertEqual(stored["modulesDirectoryPath"], _normalize_finder_modules_root(custom))
        stored_json = json.loads(self.plist.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertFalse(stored_json["monitoringDisabled"])
        self.assertEqual(stored_json["modulesDirectoryPath"], _normalize_finder_modules_root(custom))
        st_def = self.ctrl.finder_sync("default-root")
        self.assertIsNone(st_def["configuredRoot"])
        self.assertEqual(st_def["effectiveRoot"], _normalize_finder_modules_root(self.modules_dir))
        self.assertEqual(self.notifications[-1], (FINDER_SYNC_CONFIG_NOTIFICATION, "default"))

        st_dis = self.ctrl.finder_sync("disable")
        self.assertFalse(st_dis["enabled"])
        self.assertTrue(st_dis["monitoringDisabled"])
        self.assertIsNone(st_dis["effectiveRoot"])
        self.assertEqual(st_dis["runningExtensionInstances"], 0)
        self.assertEqual(self.notifications[-1], (FINDER_SYNC_CONFIG_NOTIFICATION, "stop"))
        self.assertIn("FinderSync (disable)", format_human(st_dis))

    def test_macos_preferences_plist_maps_to_application_support_config_json(self):
        prefs_plist = (
            self.root
            / "Library"
            / "Containers"
            / FINDER_SYNC_BUNDLE_ID
            / "Data"
            / "Library"
            / "Preferences"
            / f"{FINDER_SYNC_BUNDLE_ID}.plist"
        )
        expected_json = (
            self.root
            / "Library"
            / "Containers"
            / FINDER_SYNC_BUNDLE_ID
            / "Data"
            / "Library"
            / "Application Support"
            / "MacFoundry"
            / "finder-sync-config.json"
        )
        self.assertEqual(_finder_sync_config_json_path(prefs_plist), expected_json)
        ctrl = EwctlController(
            self.ctrl.cfg,
            run_cmd_fn=self.ctrl._run,
            platform_name="darwin",
            modules_dir=self.modules_dir,
            finder_sync_plist_path=prefs_plist,
            post_notification_fn=self.ctrl._post_notification,
        )
        custom = self.root / "mapped" / "modules"
        custom.mkdir(parents=True)
        ctrl.finder_sync("set-root", root=custom)
        self.assertTrue(expected_json.is_file())
        data = json.loads(expected_json.read_text(encoding="utf-8"))
        self.assertEqual(data["modulesDirectoryPath"], _normalize_finder_modules_root(custom))
        self.assertFalse(data["monitoringDisabled"])

    def test_cli_json_invocation_roundtrip(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = run_ewctl(["finder-sync", "enable", "--json"], controller_factory=lambda _args: self.ctrl)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["command"], "finder-sync")
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["notificationObject"], "default")


@unittest.skipUnless(sys.platform == "darwin" or shutil.which("swiftc"), "Requires Swift compiler")
class NativeFinderSyncModuleRootTests(unittest.TestCase):
    def test_module_root_swift_behavior(self):
        self.run_swift(r"""
let def = ModuleRoot.defaultModulesURL()
assert(def.lastPathComponent == "modules", "default root must end with modules")
assert(ModuleRoot(URL(fileURLWithPath: "/tmp/a/not-mod")) == nil, "must reject non-modules")
let root = ModuleRoot(URL(fileURLWithPath: "/tmp/r118/Modules/"))!
assert(root.url.path == "/private/tmp/r118/Modules", "must normalize /tmp to /private/tmp: \(root.url.path)")
let existingBase = URL(fileURLWithPath: "/tmp/mf-r118-existing-test-\(ProcessInfo.processInfo.processIdentifier)/modules", isDirectory: true)
try! FileManager.default.createDirectory(at: existingBase, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: existingBase.deletingLastPathComponent()) }
let existingRoot = ModuleRoot(existingBase)!
assert(existingRoot.url.path.hasPrefix("/private/tmp/"), "existing /tmp dir must retain /private/tmp prefix: \(existingRoot.url.path)")
assert(root.badge(for: URL(fileURLWithPath: "/private/tmp/r118/Modules/demo/module.json")) == "module.json")
assert(root.badge(for: URL(fileURLWithPath: "/tmp/r118/Modules/demo/config.json")) == "config.json")
assert(root.badge(for: URL(fileURLWithPath: "/private/tmp/r118/Modules/demo/other.json")) == nil)
assert(root.badge(for: URL(fileURLWithPath: "/private/tmp/r118/Modules/module.json")) == nil)
assert(root.badge(for: URL(fileURLWithPath: "/private/tmp/r118/Modules/demo/sub/module.json")) == nil)
""")

    def test_single_file_badge_visibility(self):
        self.run_swift(r"""
let state = BadgeState()
let root = ModuleRoot(URL(fileURLWithPath: "/tmp/a/modules"))!
state.setRoot(root)
let module = URL(fileURLWithPath: "/tmp/a/modules/demo/module.json")
let alias = URL(fileURLWithPath: "/private/tmp/a/modules/demo/module.json")
let config = URL(fileURLWithPath: "/tmp/a/modules/demo/config.json")
assert(state.request(module) == "module.json")
assert(state.request(config) == "config.json")
let hide = state.action(for: module)!
let hidden = state.apply(hide)!
assert(hidden.identifier == "" && hidden.url == module)
assert(state.apply(hide) == nil)
for _ in 0..<2 {
    assert(state.request(module) == "")
    assert(state.request(alias) == "")
    assert(state.request(config) == "config.json")
    var updates = [URL: String]()
    state.refresh(state.observedURLs) { updates[$1] = $0 }
    assert(updates == [module: "", alias: "", config: "config.json"])
}
let restore = state.action(for: alias)!
let restored = state.apply(restore)!
assert(restored.identifier == "module.json" && restored.url == module)
assert(state.apply(restore) == nil)
assert(state.request(module) == "module.json")
assert(state.request(alias) == "module.json")
assert(state.request(config) == "config.json")
""")

    def test_root_change_invalidates_badge_actions(self):
        self.run_swift(r"""
let state = BadgeState()
let a = ModuleRoot(URL(fileURLWithPath: "/tmp/a/modules"))!
let b = ModuleRoot(URL(fileURLWithPath: "/tmp/b/modules"))!
let file = URL(fileURLWithPath: "/tmp/a/modules/demo/config.json")
state.setRoot(a)
let oldHide = state.action(for: file)!
assert(state.apply(oldHide)?.identifier == "")
let oldRestore = state.action(for: file)!
state.setRoot(a)
assert(state.request(file) == "")
state.setRoot(b)
assert(state.observedURLs.isEmpty)
assert(state.request(file) == nil && state.action(for: file) == nil)
state.setRoot(a)
assert(state.request(file) == "config.json")
assert(state.apply(oldHide) == nil)
assert(state.request(file) == "config.json")
assert(state.apply(state.action(for: file)!)?.identifier == "")
assert(state.apply(oldRestore) == nil)
assert(state.request(file) == "")
assert(state.apply(state.action(for: file)!)?.identifier == "config.json")
""")

    def test_menu_snapshot_requires_matching_single_selection(self):
        self.run_swift(r"""
let state = BadgeState()
let root = ModuleRoot(URL(fileURLWithPath: "/tmp/a/modules"))!
state.setRoot(root)
let file = URL(fileURLWithPath: "/tmp/a/modules/demo/module.json")
let alias = URL(fileURLWithPath: "/private/tmp/a/modules/demo/module.json")
let other = URL(fileURLWithPath: "/tmp/a/modules/demo/config.json")
assert(state.prepareMenu(for: [file, other]) == nil)
let stale = state.prepareMenu(for: [file])!
let current = state.prepareMenu(for: [file])!
assert(current.hide)
assert(state.applyMenu(tag: stale.tag, hide: true, selection: [file]) == nil)
assert(state.applyMenu(tag: nil, hide: true, selection: [file]) == nil)
let hidden = state.applyMenu(tag: current.tag, hide: true, selection: [alias])!
assert(hidden.identifier == "" && hidden.url == file)
let restore = state.prepareMenu(for: [alias])!
assert(!restore.hide)
let restored = state.applyMenu(tag: restore.tag, hide: false, selection: [file])!
assert(restored.identifier == "module.json" && restored.url == file)
let selections: [[URL]?] = [nil, [], [other], [file, other], [URL(fileURLWithPath: file.path, isDirectory: true)]]
for selection in selections {
    let item = state.prepareMenu(for: [file])!
    assert(state.applyMenu(tag: item.tag, hide: true, selection: selection) == nil)
    assert(state.applyMenu(tag: item.tag, hide: true, selection: [file]) == nil)
}
let wrongIntent = state.prepareMenu(for: [file])!
assert(state.applyMenu(tag: wrongIntent.tag, hide: false, selection: [file]) == nil)
assert(state.applyMenu(tag: wrongIntent.tag, hide: true, selection: [file]) == nil)
let dismissed = state.prepareMenu(for: [file])!
state.invalidateMenu()
assert(state.applyMenu(tag: dismissed.tag, hide: true, selection: [file]) == nil)
let old = state.prepareMenu(for: [file])!
state.setRoot(nil)
state.setRoot(root)
assert(state.applyMenu(tag: old.tag, hide: true, selection: [file]) == nil)
assert(state.request(file) == "module.json")
""")

    def run_swift(self, body):
        source = REPO_ROOT / "Apps/FinderSync/FinderSync.swift"
        compiler = ["xcrun", "--sdk", "macosx", "swiftc"] if sys.platform == "darwin" else ["swiftc"]
        with tempfile.TemporaryDirectory(prefix="mf-fs-swift-") as td:
            harness_path = Path(td) / "main.swift"
            bin_path = Path(td) / "test_root"
            harness_path.write_text("import Foundation\n" + body, encoding="utf-8")
            comp = subprocess.run(
                [*compiler, "-swift-version", "5", str(source), str(harness_path), "-o", str(bin_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(comp.returncode, 0, comp.stdout + comp.stderr)
            run = subprocess.run([str(bin_path)], capture_output=True, text=True, timeout=10)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
