"""Verification tests for native macOS Menu Bar + SwiftUI app (Apps/MacFoundryApp/ -> MacFoundry.app).

Cross-platform tests validate source hygiene, Info.plist schema, Makefile contract,
and isolated Scripts/macfoundry / Scripts/ewctl CLI JSON compatibility. On macOS,
builds MacFoundry.app with an explicit certificate, verifies its signature and CLI discovery priority
(Scripts/macfoundry & MF_* before Scripts/ewctl & EW_*), and exercises the compiled
Swift Codable parser self-test against Milestone 6 and legacy payloads.
"""
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = REPO_ROOT / "Apps" / "MacFoundryApp"
LEGACY_APP_DIR = REPO_ROOT / "Apps" / "ExtensionWorkbenchApp"


def _resolve_cli():
    for name in ("macfoundry", "ewctl"):
        cand = REPO_ROOT / "Scripts" / name
        if cand.is_file():
            return cand
    return REPO_ROOT / "Scripts" / "ewctl"


EXPECTED_APP_FILES = (
    "Makefile",
    "Resources/Info.plist",
    "Sources/Models.swift",
    "Sources/CatalogModels.swift",
    "Sources/EcosystemCatalogView.swift",
    "Sources/ModuleInstancesView.swift",
    "Sources/EwctlBridge.swift",
    "Sources/WorkbenchStore.swift",
    "Sources/LogTailReader.swift",
    "Sources/EnvironmentView.swift",
    "Sources/ModulesView.swift",
    "Sources/ActivityLogsView.swift",
    "Sources/MainWorkbenchView.swift",
    "Sources/AppDelegate.swift",
    "Sources/main.swift",
)

FORBIDDEN_APP_SOURCE_PATTERNS = (
    ("no_sudo_invocation", re.compile(r"\bsudo\b", re.I)),
    ("no_killall_dock", re.compile(r"killall\s+Dock", re.I)),
    ("no_task_for_pid", re.compile(r"\btask_for_pid\b")),
    ("no_activate_ignoring_other_apps", re.compile(r"activateIgnoringOtherApps")),
    ("no_direct_frida_attach", re.compile(r"frida\.attach")),
)


class MenubarAppContractTests(unittest.TestCase):
    def test_required_app_files_present_and_legacy_dir_removed(self):
        self.assertFalse(LEGACY_APP_DIR.exists(), f"Legacy app directory should be removed: {LEGACY_APP_DIR}")
        for rel in EXPECTED_APP_FILES:
            path = APP_DIR / rel
            self.assertTrue(path.is_file(), f"Missing app source file: {path}")
            self.assertGreater(path.stat().st_size, 100, f"Unexpectedly small file: {path}")

    def test_info_plist_valid_and_matches_macfoundry_contract(self):
        plist_path = APP_DIR / "Resources" / "Info.plist"
        with plist_path.open("rb") as handle:
            info = plistlib.load(handle)
        self.assertEqual(info.get("CFBundleIdentifier"), "com.macfoundry.Manager")
        self.assertEqual(info.get("CFBundleExecutable"), "MacFoundry")
        self.assertEqual(info.get("CFBundleName"), "MacFoundry")
        self.assertEqual(info.get("CFBundleDisplayName"), "MacFoundry")
        self.assertEqual(info.get("CFBundlePackageType"), "APPL")
        self.assertTrue(info.get("NSHighResolutionCapable"))
        self.assertTrue(info.get("LSUIElement"))
        min_ver = str(info.get("LSMinimumSystemVersion", "0"))
        major = int(min_ver.split(".")[0])
        self.assertGreaterEqual(major, 14)

    def test_app_source_hygiene_and_safety_boundaries(self):
        violations = []
        for rel in EXPECTED_APP_FILES:
            lines = (APP_DIR / rel).read_text(encoding="utf-8").splitlines()
            code_only = "\n".join(ln for ln in lines if not ln.lstrip().startswith(("//", "#")))
            for rule_name, rx in FORBIDDEN_APP_SOURCE_PATTERNS:
                if rx.search(code_only):
                    violations.append(f"{rel}: matched forbidden pattern {rule_name}")
        self.assertEqual(violations, [], "Safety/hygiene violations: " + ", ".join(violations))

    def test_isolated_cli_json_bridge_contract(self):
        cli = _resolve_cli()
        self.assertTrue(cli.is_file(), f"Missing CLI script at {cli}")
        with tempfile.TemporaryDirectory(prefix="mf-app-cli-test-") as tmp:
            td = Path(tmp)
            store_path = td / "admission.json"
            policy_path = td / "zero_slot_policy.json"
            log_dir = td / "logs"
            la_dir = td / "LaunchAgents"
            common = [
                "--json",
                "--repo-root", str(REPO_ROOT),
                "--store", str(store_path),
                "--policy-file", str(policy_path),
                "--state-dir", str(td),
                "--log-dir", str(log_dir),
                "--launch-agents-dir", str(la_dir),
            ]
            env = os.environ.copy()
            env["EW_STATE_PATH"] = str(store_path)
            env["EW_POLICY_PATH"] = str(policy_path)

            proc_pol = subprocess.run([str(cli), "policy", "show"] + common, capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(proc_pol.returncode, 0, proc_pol.stderr)
            pol = json.loads(proc_pol.stdout)
            self.assertEqual(pol["command"], "policy")
            self.assertIn("hide_debounce_ms", pol)
            self.assertIn("exclude_bundles", pol)
            self.assertIn("protect_defaults", pol)

            proc_doc = subprocess.run([str(cli), "doctor"] + common, capture_output=True, text=True, env=env, timeout=20)
            self.assertIn(proc_doc.returncode, (0, 1), proc_doc.stderr)
            doc = json.loads(proc_doc.stdout)
            self.assertEqual(doc["command"], "doctor")
            self.assertIsInstance(doc["checks"], list)
            self.assertGreaterEqual(len(doc["checks"]), 8)
            check_names = {c["name"] for c in doc["checks"]}
            for required in ("sip_debugging", "authenticated_root", "boot_args", "clang", "frida_venv", "core_binaries", "dock_identity"):
                self.assertIn(required, check_names)

    def test_installed_doctor_never_borrows_an_unrelated_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            legacy = home / "Developer" / "ExtensionWorkbench" / "build" / "frida-verify-venv" / "bin" / "python"
            legacy.parent.mkdir(parents=True)
            legacy.symlink_to(sys.executable)
            root = home / ".local/share/MacFoundry/runtime"
            root.mkdir(parents=True)
            result = subprocess.run(
                [sys.executable, "-m", "ew_framework", "ewctl", "--repo-root", str(root), "doctor", "--json"],
                cwd=root, env={"HOME": tmp, "PATH": os.environ["PATH"], "PYTHONPATH": str(REPO_ROOT / "Runtime")},
                capture_output=True, text=True, timeout=20,
            )
            self.assertIn(result.returncode, (0, 1), result.stderr)
            checks = {check["name"]: check for check in json.loads(result.stdout)["checks"]}
            self.assertEqual(checks["frida_venv"]["details"]["python"], sys.executable)

    @unittest.skipUnless(shutil.which("swiftc"), "requires Swift Foundation")
    def test_installed_module_target_approval_coverage(self):
        editor, viewer, other = "org.example.Editor", "org.example.Viewer", "org.example.Other"
        dock = "com.apple.dock"
        module = {"id": "org.example.notes", "targets": [viewer, editor], "approved": True}
        legacy = {"id": "dock-zero-slot-probe", "source": "legacy-fallback", "targets": [dock], "approved": True}
        live = {"bundleId": editor, "pid": 17, "processStart": "start", "approved": True,
                "state": "active", "activeHooks": 1}
        cases = [
            dict(module, targets=[viewer, {"bundleId": editor}, {"bundleId": viewer, "minOsVersion": "14.0"}],
                 approvedTargets=[editor, editor, other], enabled=True, runtimeState="active",
                 instances=[live, dict(live, pid=18, state="disabled")]),
            dict(module, approvedTargets=[other, viewer, editor, editor], instances=[live]),
            dict(module, approvedTargets=[other], instances=[dict(live, processStart=" "),
                 dict(live, pid=0), dict(live, bundleId=other, state="host_absent")]),
            dict(module, runtimeState="active"),
            {"id": "missing", "approved": True, "approvedTargets": [editor]},
            dict(module, targets=["", " ", "*"], approvedTargets=["", " ", "*"]),
            dict(module, targets=[editor], approvedTargets=[editor], approved=False,
                 runtimeState={"state": "active", "ipcConnected": False}, instances=[live]),
            dict(module, id="com.macfoundry.dock-zero-slot", targets=[dock]),
            legacy, dict(legacy, approved=False), dict(module, targets=[dock]),
        ]
        with tempfile.TemporaryDirectory(prefix="mf-approval-coverage-") as tmp:
            main = Path(tmp) / "main.swift"
            main.write_text(r'''
import Foundation
let data = FileHandle.standardInput.readDataToEndOfFile()
let modules = try JSONDecoder().decode([ModuleDescriptor].self, from: data)
let rows = modules.map { ModuleApprovalCoverage($0, supportsModuleSubcommands: true) }
let compatibility = modules.suffix(3).map { ModuleApprovalCoverage($0, supportsModuleSubcommands: false) }
let result: [String: Any] = [
    "badges": rows.map(\.badgeTitle), "summary": ModuleApprovalCoverage.summary(Array(rows.prefix(3))),
    "labels": rows.map { row in row.targets.map(row.targetLabel) },
    "statuses": rows.map { row in row.targetStatuses.map { status in
        [status.id, status.summary] + status.instances.map(row.receiptLabel)
    } },
    "aggregate": rows.map { $0.aggregateState ?? "" },
    "compatibility": compatibility.map(\.badgeTitle), "dock": compatibility[0].targetLabel("com.apple.dock")
]
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: result))
''', encoding="utf-8")
            exe = Path(tmp) / "coverage"
            sources = APP_DIR / "Sources"
            catalog = sources / "CatalogModels.swift"
            if sys.platform == "linux":
                # Only the instance decoder is needed; catalog hashing requires Apple CryptoKit.
                instances = catalog.read_text().split("struct CatalogEntry:", 1)[0]
                catalog = Path(tmp) / "Instances.swift"
                catalog.write_text(instances.replace("import CryptoKit\n", ""))
            subprocess.run(["swiftc", "-swift-version", "5", sources / "Models.swift", catalog, main, "-o", exe],
                           check=True, timeout=30)
            run = subprocess.run([exe], input=json.dumps(cases), text=True, capture_output=True, timeout=5, check=True)
        result = json.loads(run.stdout)
        self.assertEqual(result["badges"], ["Partially approved (1/2)", "Fully approved"] +
                         ["Unapproved"] * 4 + ["Fully approved"] + ["Unapproved"] * 4)
        self.assertEqual(result["summary"], "1 fully approved · 1 partial · 1 unapproved · 1 requested on")
        self.assertEqual(result["labels"][:6], [[viewer, "✓ " + editor], ["✓ " + viewer, "✓ " + editor],
                                               [viewer, editor], [viewer, editor], [], []])
        self.assertEqual(result["compatibility"], ["Fully approved", "Unapproved", "Unapproved"])
        self.assertEqual(result["dock"], "✓ " + dock)
        statuses = result["statuses"]
        self.assertEqual(statuses[0], [
            [viewer, "Not approved · Module requested on · No receipt · Runtime unknown"],
            [editor, "Approved · Module requested on", "Running (active receipt)", "Receipt: disabled"]])
        self.assertEqual(statuses[1], [
            [viewer, "Approved · Module requested off · No receipt · Runtime unknown"],
            [editor, "Approved · Module requested off", "Running (active receipt)"]])
        missing = "Runtime unknown · Missing process identity"
        self.assertEqual(statuses[2][1:], [[editor, "Not approved · Module requested off", missing, missing],
                                          [other, "Not declared · Module requested off", "Receipt: host_absent"]])
        self.assertEqual(statuses[3], [[target, "Not approved · Module requested off · No receipt · Runtime unknown"]
                                       for target in (viewer, editor)])
        self.assertEqual(result["aggregate"][3], "")
        self.assertEqual(statuses[6], [[editor, "Approved · Module requested off", "Runtime unknown"]])
        self.assertEqual(result["aggregate"][0], "")
        self.assertEqual(result["aggregate"][6], "")

    @unittest.skipUnless(sys.platform == "darwin", "requires Swift Foundation and CryptoKit")
    def test_offline_manual_session_review_and_live_identity(self):
        editor = "com.apple.TextEdit"
        preview = "com.apple.Preview"
        fixture = "com.macfoundry.ecosystem.fixture"
        digest = "b" * 64
        legacy = {"id": "org.example.editor", "targets": [editor, {"bundleId": preview}, fixture],
                  "approvedTargets": [editor], "approved": True, "dylibSha256": digest}
        native = dict(legacy, manualSessionTargets=[editor, preview], stagingTargets=[preview, editor])
        live = {"bundleId": editor, "pid": 37, "processStart": "unit-identity", "approved": True,
                "state": "disabled", "activeHooks": 0}
        cases = {
            "legacy": legacy,
            "fixture_only": dict(native, approvedTargets=[fixture]),
            "native": native,
            "undeclared": dict(native, targets=[preview]),
            "wrong_digest": dict(native, dylibSha256="z" * 64),
            "connected": dict(native, instances=[live]),
            "disconnected": dict(native, enabled=True, instances=[live], runtimeState={"ipcConnected": False}),
            "absent": dict(native, instances=[dict(live, state="host_absent")]),
            "missing_start": dict(native, instances=[dict(live, processStart=" ")]),
            "other_target": dict(native, instances=[dict(live, bundleId=preview)]),
            "dock": dict(native, id="com.macfoundry.dock-zero-slot"),
        }
        with tempfile.TemporaryDirectory(prefix="mf-module-review-") as tmp:
            main = Path(tmp) / "main.swift"
            main.write_text(r'''
import Foundation
let data = FileHandle.standardInput.readDataToEndOfFile()
let modules = try JSONDecoder().decode([String: ModuleDescriptor].self, from: data)
let results = modules.mapValues { module -> [String: Any] in
    let inputs = ["", "0", "-1", "+8", "3.5", "37a", "2147483648", "37"]
    let requests = inputs.compactMap { ManualSessionRequest(module: module, target: "com.apple.TextEdit", pidText: $0) }
    return ["prompt": module.needsManualSession, "choices": module.approvedManualSessionTargets,
            "copies": module.stagingTargets.filter(module.canStageTarget), "pids": requests.map(\.pid),
            "digests": requests.map(\.sha256)]
}
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: results))
''', encoding="utf-8")
            exe = Path(tmp) / "review"
            sources = APP_DIR / "Sources"
            subprocess.run(["xcrun", "--sdk", "macosx", "swiftc", "-swift-version", "5",
                            sources / "Models.swift", sources / "CatalogModels.swift", main, "-o", exe],
                           check=True, timeout=30)
            run = subprocess.run([exe], input=json.dumps(cases), text=True, capture_output=True, timeout=5, check=True)
        results = json.loads(run.stdout)
        self.assertEqual(results["native"], {"prompt": True, "choices": [editor], "copies": [editor],
                                             "pids": [37], "digests": [digest]})
        for key in ("legacy", "fixture_only", "undeclared", "dock"):
            self.assertEqual(results[key], {"prompt": False, "choices": [], "copies": [],
                                            "pids": [], "digests": []}, key)
        self.assertEqual(results["wrong_digest"]["pids"], [])
        self.assertEqual(results["wrong_digest"]["copies"], [])
        self.assertFalse(results["connected"]["prompt"])
        for key in ("disconnected", "absent", "missing_start", "other_target"):
            self.assertTrue(results[key]["prompt"], key)

    @unittest.skipUnless(sys.platform == "darwin", "macOS-only SwiftUI app build, codesign, and Swift parser tests")
    def test_macos_build_codesign_resolve_and_parser_boundaries(self):
        identity=os.environ.get('CODESIGN_IDENTITY','').strip()
        if not identity:
            self.skipTest('Native Manager signing requires an explicitly selected valid CODESIGN_IDENTITY')
        with tempfile.TemporaryDirectory(prefix="mf-app-build-") as tmp:
            build_dir = Path(tmp) / "manager-app"
            make_proc = subprocess.run(
                ["make", "-f", str(APP_DIR / "Makefile"), f"BUILD_DIR={build_dir}", "app"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(make_proc.returncode, 0, f"Build/codesign failed:\n{make_proc.stdout}\n{make_proc.stderr}")
            verify_proc=subprocess.run(["make","-f",str(APP_DIR/"Makefile"),f"BUILD_DIR={build_dir}","verify-sign"],cwd=str(REPO_ROOT),capture_output=True,text=True,timeout=15)
            self.assertEqual(verify_proc.returncode,0,verify_proc.stdout+verify_proc.stderr)
            exe = build_dir / "MacFoundry.app" / "Contents" / "MacOS" / "MacFoundry"
            self.assertTrue(exe.is_file(), "Built MacFoundry executable missing")
            # Two real, content-distinct copies of this Main; neither proof copy is launched.
            signatures=[]
            for label in ('proof-a','proof-b'):
                app=Path(tmp)/label/'MacFoundry.app'
                shutil.copytree(build_dir/'MacFoundry.app',app)
                (app/'Contents/Resources/DRProof.txt').write_text(label)
                signed=subprocess.run([sys.executable,str(REPO_ROOT/'Scripts/sign_manager.py'),'--identity',identity,'--app',str(app)],capture_output=True,text=True,timeout=30)
                self.assertEqual(signed.returncode,0,signed.stdout+signed.stderr)
                dr=re.search(r'^designated => (.+)$',signed.stdout,re.M)
                cdhash=re.search(r'^CDHash=(.+)$',signed.stdout,re.M)
                self.assertIsNotNone(dr);self.assertIsNotNone(cdhash)
                self.assertNotIn('cdhash',dr.group(1).lower())
                signatures.append((dr.group(1),cdhash.group(1)))
            self.assertEqual(signatures[0][0],signatures[1][0])
            self.assertNotEqual(signatures[0][1],signatures[1][1])
            # Runtime-only deployment must leave these signed App bytes and DR untouched.
            app=build_dir/'MacFoundry.app'
            before={str(p.relative_to(app)):p.read_bytes() for p in app.rglob('*') if p.is_file()}
            before_dr=subprocess.run(['/usr/bin/codesign','-d','-r-',str(app)],capture_output=True,text=True,check=True).stderr
            deployed=subprocess.run([sys.executable,str(REPO_ROOT/'Scripts/deploy_runtime.py'),'--install-root',str(Path(tmp)/'external-runtime')],capture_output=True,text=True,timeout=10)
            self.assertEqual(deployed.returncode,0,deployed.stdout+deployed.stderr)
            self.assertEqual({str(p.relative_to(app)):p.read_bytes() for p in app.rglob('*') if p.is_file()},before)
            self.assertEqual(subprocess.run(['/usr/bin/codesign','-d','-r-',str(app)],capture_output=True,text=True,check=True).stderr,before_dr)

            # 0. Verify CLI resolution priority: Scripts/macfoundry preferred over Scripts/ewctl.
            fake_repo = Path(tmp) / "fake-repo"
            scripts = fake_repo / "Scripts"
            scripts.mkdir(parents=True)
            ew_stub = scripts / "ewctl"
            mf_stub = scripts / "macfoundry"
            ew_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            ew_stub.chmod(ew_stub.stat().st_mode | stat.S_IXUSR)

            env_ew = {k: v for k, v in os.environ.items() if not k.startswith(("MF_", "EW_"))}
            env_ew["EW_REPO_ROOT"] = str(fake_repo)
            env_ew["EW_STATE_PATH"] = str(Path(tmp) / "state.json")
            r_ew = subprocess.run([str(exe), "--selftest-resolve"], capture_output=True, text=True, env=env_ew, timeout=15)
            self.assertEqual(r_ew.returncode, 0, r_ew.stderr)
            self.assertEqual(json.loads(r_ew.stdout)["cliName"], "ewctl")

            mf_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            mf_stub.chmod(mf_stub.stat().st_mode | stat.S_IXUSR)
            env_mf = {k: v for k, v in os.environ.items() if not k.startswith(("MF_", "EW_"))}
            env_mf["MF_REPO_ROOT"] = str(fake_repo)
            env_mf["MF_STATE_PATH"] = str(Path(tmp) / "state.json")
            r_mf = subprocess.run([str(exe), "--selftest-resolve"], capture_output=True, text=True, env=env_mf, timeout=15)
            self.assertEqual(r_mf.returncode, 0, r_mf.stderr)
            self.assertEqual(json.loads(r_mf.stdout)["cliName"], "macfoundry")

            # 0b. Verify standalone production discovery with zero MF_*/EW_* env vars:
            #     (b) $HOME/.local/share/MacFoundry/runtime/Scripts/macfoundry
            #     (c) $HOME/.local/bin/macfoundry symlink -> dereferenced runtime repoRoot
            standalone_home = Path(tmp) / "standalone-home"
            std_runtime = standalone_home / ".local" / "share" / "MacFoundry" / "runtime"
            std_scripts = std_runtime / "Scripts"
            std_scripts.mkdir(parents=True)
            std_cli = std_scripts / "macfoundry"
            std_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            std_cli.chmod(std_cli.stat().st_mode | stat.S_IXUSR)
            with (APP_DIR / "Resources/Info.plist").open("rb") as handle:
                app_version = plistlib.load(handle)["CFBundleShortVersionString"]
            (std_runtime / "VERSION").write_text(app_version + "\n", encoding="utf-8")
            clean_env = {"HOME": str(standalone_home), "PATH": "/usr/bin:/bin"}
            isolated_app = Path(tmp) / "isolated-apps" / "MacFoundry.app"
            isolated_app.parent.mkdir(parents=True)
            subprocess.run(["/bin/cp", "-R", str(build_dir / "MacFoundry.app"), str(isolated_app)], check=True, timeout=30)
            iso_exe = isolated_app / "Contents" / "MacOS" / "MacFoundry"
            r_std = subprocess.run([str(iso_exe), "--selftest-resolve"], cwd="/tmp", capture_output=True, text=True, env=clean_env, timeout=15)
            self.assertEqual(r_std.returncode, 0, r_std.stderr)
            j_std = json.loads(r_std.stdout)
            self.assertEqual(j_std["cliName"], "macfoundry")
            self.assertEqual(Path(j_std["repoRoot"]).resolve(), std_runtime.resolve())

            # Now test (c): move runtime elsewhere and expose only $HOME/.local/bin/macfoundry symlink.
            alt_runtime = Path(tmp) / "alt-runtime"
            std_runtime.rename(alt_runtime)
            local_bin = standalone_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            (local_bin / "macfoundry").symlink_to(alt_runtime / "Scripts" / "macfoundry")
            r_sym = subprocess.run([str(iso_exe), "--selftest-resolve"], cwd="/tmp", capture_output=True, text=True, env=clean_env, timeout=15)
            self.assertEqual(r_sym.returncode, 0, r_sym.stderr)
            j_sym = json.loads(r_sym.stdout)
            self.assertEqual(j_sym["cliName"], "macfoundry")
            self.assertEqual(Path(j_sym["repoRoot"]).resolve(), alt_runtime.resolve())

            # Now test (a): embedded Contents/Resources/runtime takes precedence over ~/.local/bin.
            emb_runtime = isolated_app / "Contents" / "Resources" / "runtime"
            (emb_runtime / "Scripts").mkdir(parents=True)
            emb_cli = emb_runtime / "Scripts" / "macfoundry"
            emb_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            emb_cli.chmod(emb_cli.stat().st_mode | stat.S_IXUSR)
            r_emb = subprocess.run([str(iso_exe), "--selftest-resolve"], cwd="/tmp", capture_output=True, text=True, env=clean_env, timeout=15)
            self.assertEqual(r_emb.returncode, 0, r_emb.stderr)
            j_emb = json.loads(r_emb.stdout)
            self.assertEqual(Path(j_emb["repoRoot"]).resolve(), emb_runtime.resolve())

            # 1. Full Milestone 6 payload with object and string targets, active daemon, and rollback report.
            m6_payload = {
                "doctor": {
                    "schemaVersion": 1,
                    "command": "doctor",
                    "checkedAtUTC": "2026-12-14T00:00:00Z",
                    "environmentReady": True,
                    "ready": True,
                    "exitCode": 0,
                    "checks": [
                        {"name": "sip_debugging", "ok": True, "summary": "disabled"},
                        {"name": "authenticated_root", "ok": True, "summary": "enabled"},
                    ],
                },
                "status": {
                    "schemaVersion": 1,
                    "label": "com.extensionworkbench.dock-watch",
                    "plistExists": True,
                    "launchctl": {"loaded": True, "pid": 4242, "state": "running"},
                    "daemon": {
                        "loaded": True,
                        "watchedDockPid": 719,
                        "hiddenBundles": ["com.example.Windowless"],
                        "hideDebounceMs": 250,
                        "restartReadmissionCount": 1,
                        "observerRestartCount": 2,
                        "daemonRssKb": 14336,
                    },
                    "admission": {"corrupt": False, "env_opt_in": True, "approvalCount": 2},
                    "policy": {"corrupt": False, "mode": "all_non_pinned", "protect_defaults": True, "hide_debounce_ms": 250},
                },
                "policy": {
                    "corrupt": False,
                    "mode": "all_non_pinned",
                    "protect_defaults": True,
                    "hide_debounce_ms": 300,
                    "exclude_bundles": ["com.example.Keep"],
                    "include_bundles": [],
                    "effective_exclude_bundles": ["com.apple.finder", "com.example.Keep"],
                    "default_protected_bundles": ["com.apple.finder"],
                },
                "listModules": {
                    "modules": [
                        {
                            "id": "dock-zero-slot",
                            "name": "Dock Zero-Slot",
                            "version": "0.2.0",
                            "targets": [{"bundleId": "com.apple.dock", "minOsVersion": "14.0"}],
                            "capabilities": ["observe", "hook_layout", "config_ipc"],
                            "dylibSha256": "a" * 64,
                            "approved": True,
                            "enabled": True,
                            "config": {"hideDebounceMs": 250},
                            "runtimeState": "active",
                        },
                        {
                            "id": "sample-window-module",
                            "name": "Sample Window Module",
                            "version": "0.1.0",
                            "targets": ["com.example.Target"],
                            "capabilities": ["hook_window"],
                            "dylibSha256": "b" * 64,
                            "approved": False,
                            "enabled": False,
                            "config": {},
                            "runtimeState": "disabled",
                        },
                    ]
                },
                "rollback": {
                    "rolledBack": True,
                    "exitCode": 0,
                    "envOptInAfter": False,
                    "daemonExited": True,
                    "plistRemoved": True,
                    "dockPid": 719,
                    "steps": [
                        {"step": "env_disable", "ok": True},
                        {"step": "stop_daemon", "ok": True, "result": {
                            "stopped": True, "processExited": True, "exitCode": 0,
                            "bootoutCalled": True, "bootoutExitCode": 0, "fridaCacheLeftovers": [],
                        }},
                        {"step": "dock_health_check", "ok": True, "dockPid": 719},
                    ],
                },
            }
            m6_file = Path(tmp) / "m6.json"
            m6_file.write_text(json.dumps(m6_payload), encoding="utf-8")
            p1 = subprocess.run([str(exe), "--selftest-parse", str(m6_file)], capture_output=True, text=True, timeout=15)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            r1 = json.loads(p1.stdout)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["badgeState"], "Resident")
            self.assertEqual(r1["safeModeBadgeState"], "Safe Mode")
            self.assertEqual(r1["moduleCount"], 2)
            self.assertEqual(r1["policyHideDebounceMs"], 300)
            self.assertTrue(r1["rollbackVerified"])
            self.assertEqual(r1["rollbackStepCount"], 3)

            # 2. Legacy pre-M6 payload.
            legacy_payload = {
                "doctor": {
                    "environmentReady": False,
                    "ready": False,
                    "checks": [{"name": "sip_debugging", "ok": False, "summary": "enabled"}],
                },
                "status": {
                    "launchctl": {"loaded": False, "state": "unloaded"},
                    "daemon": {"loaded": False, "hiddenBundles": [], "restartReadmissionCount": 0, "observerRestartCount": 0},
                    "admission": {"corrupt": False, "env_opt_in": False, "approvalCount": 0},
                    "policy": {"corrupt": False, "mode": "all_non_pinned", "protect_defaults": True, "hide_debounce_ms": 250},
                },
                "policy": None,
                "listModules": None,
                "rollback": None,
            }
            leg_file = Path(tmp) / "legacy.json"
            leg_file.write_text(json.dumps(legacy_payload), encoding="utf-8")
            p2 = subprocess.run([str(exe), "--selftest-parse", str(leg_file)], capture_output=True, text=True, timeout=15)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            r2 = json.loads(p2.stdout)
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["badgeState"], "Env Warning")
            self.assertEqual(r2["moduleCount"], 0)
            self.assertEqual(r2["synthesizedLegacyModuleCount"], 2)

            # 3. Malformed JSON must fail closed cleanly.
            bad_file = Path(tmp) / "bad.json"
            bad_file.write_text("{not valid json", encoding="utf-8")
            p3 = subprocess.run([str(exe), "--selftest-parse", str(bad_file)], capture_output=True, text=True, timeout=15)
            self.assertNotEqual(p3.returncode, 0)


@unittest.skipUnless(shutil.which("swiftc"), "requires a local Swift Foundation compiler")
class RuntimeVersionResolutionTests(unittest.TestCase):
    """Run the production resolver/selftest with inert files, never the repository CLI."""

    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory(prefix="mf-resolve-build-")
        cls.addClassCleanup(cls.build.cleanup)
        build = Path(cls.build.name).resolve()
        # The model/UI-dependent half is irrelevant to resolution. Compile the unchanged
        # Foundation bridge prefix, including runEwctl, and the real selftest printer.
        bridge = (APP_DIR / "Sources/EwctlBridge.swift").read_text(encoding="utf-8")
        (build / "EwctlBridge.swift").write_text(bridge.split("    func fetchDoctor()", 1)[0] + "}\n", encoding="utf-8")
        main = (APP_DIR / "Sources/main.swift").read_text(encoding="utf-8")
        printer = "private func runResolveSelfTest(" + main.split("private func runResolveSelfTest(", 1)[1].split("\nprivate func runParserSelfTest(", 1)[0]
        (build / "main.swift").write_text("import Foundation\n" + printer + r'''
let environment = try JSONDecoder().decode([String: String].self, from: FileHandle.standardInput.readDataToEndOfFile())
let bridge = EwctlBridge(environment: environment, bundleURL: URL(fileURLWithPath: CommandLine.arguments[1]))
if CommandLine.arguments.contains("--run-cli") {
    Task {
        let result = await bridge.runEwctl(subcommand: ["doctor"])
        let output: [String: Any] = ["exitCode": result.exitCode, "stdout": result.stdout,
                                     "stderr": result.stderr, "commandLine": result.commandLine]
        FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: output))
        exit(0)
    }
    dispatchMain()
}
exit(runResolveSelfTest(bridge: bridge))
''', encoding="utf-8")
        cls.exe = build / "resolve"
        compiled = subprocess.run(["swiftc", "-swift-version", "5", build / "EwctlBridge.swift", build / "main.swift", "-o", cls.exe],
                                  capture_output=True, text=True, timeout=30)
        if compiled.returncode:
            raise AssertionError(compiled.stdout + compiled.stderr)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mf-runtime-version-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.bundle = self.base / "Applications/MacFoundry.app"
        (self.bundle / "Contents").mkdir(parents=True)
        self.info = self.bundle / "Contents/Info.plist"
        self.info.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "2.0.0", "CFBundleVersion": "777"}))
        self.runtime = self.home / ".local/share/MacFoundry/runtime"

    def make_runtime(self, root, version=b"2.0.0\n", name="macfoundry"):
        scripts = root / "Scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        cli = scripts / name
        # If a rejection regresses, this exits 86 without writing files or changing state.
        cli.write_text("#!/bin/sh\nexit 86\n", encoding="utf-8")
        cli.chmod(0o700)
        if version is not None:
            (root / "VERSION").write_bytes(version)
        return cli

    def resolve(self, *, run_cli=False, bundle=None, cwd=None, **overrides):
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "MF_NO_ACTIVATE": "1", **overrides}
        args = [self.exe, bundle or self.bundle]
        if run_cli:
            args.append("--run-cli")
        result = subprocess.run(args, input=json.dumps(env), cwd=cwd or self.base,
                                capture_output=True, text=True, timeout=5)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        data = json.loads(result.stdout)
        if not run_cli:
            self.assertEqual(result.returncode, 0 if data["ok"] else 1)
        return data

    def assert_refused(self, status, **options):
        result = self.resolve(**options)
        self.assertFalse(result["ok"])
        self.assertEqual(result["cliPath"], "")
        self.assertEqual(result["runtimeStatus"], status)
        self.assertIn("no CLI was run", result["runtimeReason"])
        run = self.resolve(run_cli=True, **options)
        self.assertEqual(run["exitCode"], 127)  # Executing the fixture would return 86.
        self.assertEqual(run["stdout"], "")
        self.assertEqual(run["stderr"], result["runtimeReason"])
        self.assertEqual(run["commandLine"], ["doctor"])
        return result

    def test_bundle_and_home_aliases_use_physical_runtime_root(self):
        cli = self.make_runtime(self.runtime)
        home_alias = self.base / "home-alias"
        home_alias.symlink_to(self.home, target_is_directory=True)
        result = self.resolve(HOME=str(home_alias))
        self.assertTrue(result["ok"])
        self.assertEqual(Path(result["cliPath"]).resolve(), cli.resolve())
        self.assertEqual(Path(result["repoRoot"]).resolve(), self.runtime.resolve())
        embedded = self.bundle / "Contents/Resources/runtime"
        self.make_runtime(embedded, None)
        bundle_alias = self.base / "bundle-alias.app"
        bundle_alias.symlink_to(self.bundle, target_is_directory=True)
        result = self.resolve(bundle=bundle_alias)
        self.assertTrue(result["ok"])
        self.assertEqual(result["runtimeStatus"], "embedded")
        self.assertEqual(Path(result["repoRoot"]).resolve(), embedded.resolve())

    def test_matching_standard_runtime_and_cli_priority(self):
        self.make_runtime(self.runtime, name="ewctl")
        cli = self.make_runtime(self.runtime)
        result = self.resolve()
        self.assertTrue(result["ok"])
        self.assertEqual(Path(result["cliPath"]).resolve(), cli.resolve())
        self.assertEqual(Path(result["repoRoot"]).resolve(), self.runtime.resolve())
        self.assertEqual(result["appVersion"], "2.0.0")
        self.assertEqual(result["runtimeVersion"], "2.0.0")
        self.assertEqual(result["runtimeStatus"], "matched")
        self.assertEqual(result["runtimeReason"], "")

    def test_mismatch_never_executes_or_falls_back(self):
        fallback = self.make_runtime(self.base / "matching-fallback")
        shim = self.home / ".local/bin/macfoundry"
        shim.parent.mkdir(parents=True)
        shim.symlink_to(fallback)
        for version in (b"1.0.0", b"3.0.0", b"not-a-version"):
            with self.subTest(version=version):
                self.make_runtime(self.runtime, version)
                result = self.assert_refused("version-mismatch")
                self.assertEqual(Path(result["repoRoot"]).resolve(), self.runtime.resolve())
                self.assertEqual(result["runtimeVersion"], version.decode())
                self.assertIn(version.decode(), result["runtimeReason"])
                self.assertIn("2.0.0", result["runtimeReason"])

    def test_missing_empty_unreadable_and_directory_version_refused(self):
        self.make_runtime(self.runtime, None)
        version_file = self.runtime / "VERSION"
        for value in (None, b"", b" \n", b"\xff", "directory"):
            with self.subTest(value=value):
                if version_file.exists():
                    version_file.unlink()
                if value == "directory":
                    version_file.mkdir()
                elif value is not None:
                    version_file.write_bytes(value)
                result = self.assert_refused("runtime-version-missing")
                self.assertEqual(result["runtimeVersion"], "")
                self.assertIn(result["repoRoot"], result["runtimeReason"])
                self.assertEqual(Path(result["repoRoot"]).resolve(), self.runtime.resolve())

    def test_actual_symlink_target_version_not_decoy_root(self):
        old_cli = self.make_runtime(self.base / "old-runtime", b"1.0.0")
        decoy_cli = self.make_runtime(self.runtime)
        decoy_cli.unlink()
        decoy_cli.symlink_to(old_cli)
        result = self.assert_refused("version-mismatch")
        self.assertEqual(Path(result["repoRoot"]).resolve(), old_cli.parent.parent.resolve())
        self.assertEqual(result["runtimeVersion"], "1.0.0")
        result = self.assert_refused("version-mismatch", MF_CLI_PATH=str(old_cli), MF_REPO_ROOT=str(self.runtime))
        self.assertEqual(result["runtimeVersion"], "1.0.0")

    def test_installed_symlink_and_embedded_layouts(self):
        cli = self.make_runtime(self.base / "alternate", name="ewctl")
        shim = self.home / ".local/bin/ewctl"
        shim.parent.mkdir(parents=True)
        shim.symlink_to(cli)
        result = self.resolve()
        self.assertTrue(result["ok"])
        self.assertEqual(Path(result["repoRoot"]).resolve(), cli.parent.parent.resolve())
        self.assertEqual(result["runtimeStatus"], "matched")
        embedded = self.bundle / "Contents/Resources/runtime"
        embedded_cli = self.make_runtime(embedded, None)
        result = self.resolve()
        self.assertTrue(result["ok"])
        self.assertEqual(Path(result["cliPath"]).resolve(), embedded_cli.resolve())
        self.assertEqual(result["runtimeStatus"], "embedded")

    def test_no_cli_and_executable_directory_not_accepted(self):
        self.assert_refused("cli-not-found")
        directory = self.runtime / "Scripts/macfoundry"
        directory.mkdir(parents=True)
        (self.runtime / "VERSION").write_text("2.0.0\n", encoding="utf-8")
        self.assert_refused("cli-not-found")

    def test_explicit_isolated_legacy_development_remains_usable(self):
        root = self.base / "development"
        cli = self.make_runtime(root, b"1.0.0", name="ewctl")
        for key in ("MF_STATE_PATH", "EW_STATE_PATH", "MF_POLICY_PATH", "EW_POLICY_PATH", "MF_MODULES_DIR", "EW_MODULES_DIR"):
            with self.subTest(key=key):
                result = self.resolve(EW_REPO_ROOT=str(root), **{key: str(self.base / "isolated")})
                self.assertTrue(result["ok"])
                self.assertTrue(result["isolated"])
                self.assertEqual(Path(result["cliPath"]).resolve(), cli.resolve())
                self.assertEqual(result["runtimeStatus"], "isolated")
        (root / "VERSION").unlink()
        result = self.resolve(MF_REPO_ROOT=str(root), MF_STATE_PATH=str(self.base / "state.json"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["runtimeVersion"], "")
        result = self.resolve(bundle=self.base / "command-line-build", MF_REPO_ROOT=str(root))
        self.assertTrue(result["ok"])
        self.assertEqual(result["runtimeStatus"], "development")

    def test_missing_or_broken_app_version_refused(self):
        self.make_runtime(self.runtime)
        for contents in (None, b"broken plist", plistlib.dumps({"CFBundleShortVersionString": " "}),
                         plistlib.dumps({"CFBundleVersion": "2.0.0"})):
            with self.subTest(contents=contents):
                self.info.unlink(missing_ok=True)
                if contents is not None:
                    self.info.write_bytes(contents)
                result = self.assert_refused("app-version-missing")
                self.assertEqual(result["runtimeVersion"], "2.0.0")
                self.assertEqual(result["appVersion"], "")


if __name__ == "__main__":
    unittest.main()
