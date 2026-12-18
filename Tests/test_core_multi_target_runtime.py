"""Comprehensive unit tests for R125 Core Runtime multi-target resident loop and dynamic target resolution.

Pure Linux offline verification covering:
- Dynamic macOS target resolution in manual_sdk.py (QuickTimePlayerX, Stickies, third-party apps,
  fail-closed invalid/empty/wildcard bundleIds, NSRunningApplication/NSWorkspace identity validation,
  Apple anchor vs non-Apple codesign + CFBundleIdentifier verification).
- Multi-target ABI v1 resident orchestration via RegistryModuleReconciler & ReconcileDaemon:
  dual-gate admission (Gate 1 + per-target Gate 2 + TOCTOU SHA-256), multi-target & multi-PID
  auto-load, hot config via ew_module_configure_v1 with configVersion increment, target exit cleanup,
  target restart / PID-reuse automatic reentry, reversible disable -> unload -> dlclose, NACK
  session retention without forced dlclose, disk SHA tamper rejection, atomic state.json + daemon
  status JSON receipt write-back, LaunchAgent plist --modules-dir wiring, ewctl list-modules / 
  module-status live visibility, and 100% Dock Zero-Slot zero-regression.
"""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = REPO_ROOT / "Runtime"
TESTS_DIR = REPO_ROOT / "Tests"
for p in (str(RUNTIME_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from ew_framework import cli as ew_cli
from ew_framework import manual_sdk
from ew_framework.admission import AdmissionStore, ValidationError, sha256_file
from ew_framework.daemon import (
    ActiveSession,
    HostIdentity,
    HostResolver,
    ReconcileDaemon,
    RegistryModuleReconciler,
    SDKModuleLoaderBackend,
    SessionBackend,
    TargetProcessResolver,
)
from ew_framework.engine import DOCK_BUNDLE_ID, DOCK_EXECUTABLE
from ew_framework.ewctl import BUILTIN_DOCK_MODULE_ID, EwctlController
from ew_framework.ipc import load_module_state, save_module_state
from ew_framework.launchagent import (
    LaunchAgentManager,
    ServiceConfig,
    build_launchagent_plist,
)
from ew_framework.manual_sdk import ManualSDKSession, read_target_identity, supported_targets
from ew_framework.policy import ZeroSlotPolicyStore
from ew_framework.probes import DOCK_ZERO_SLOT, ProbeSpec
from ew_framework.registry import DEFAULT_MODULES_DIR, ModuleRegistry
from test_ewctl_and_debounce import _FakeAppSessions
from test_module_toolchain import _sample_manifest


class _FakeTargetResolver(TargetProcessResolver):
    def __init__(self):
        self.by_target = {}

    def set_processes(self, target_bundle_id, processes):
        self.by_target[target_bundle_id] = list(processes)

    def resolve_all(self, target_bundle_id):
        return list(self.by_target.get(target_bundle_id, []))


class _FakeSDKRPC:
    def __init__(self, module_id, identity, hooks_count=2):
        self.module_id = module_id
        self.identity = dict(identity)
        self.hooks_count = hooks_count
        self.loaded = False
        self.enabled = False
        self.config = {}
        self.init_rc = 0
        self.enable_rc = 0
        self.configure_rc = 0
        self.disable_rc = 0
        self.unload_rc = 0
        self.still_resident = False
        self.dlclose_rc = 0
        self.dlclose_calls = 0
        self.calls = []

    def load_and_init(self, dylib_path, target_bundle_id, challenge, granted_caps):
        self.calls.append(("load_and_init", dylib_path, target_bundle_id, granted_caps))
        self.loaded = True
        return {
            "loaded": True,
            "initReturnCode": self.init_rc,
            "probeReturnCode": 0,
            "nativePid": self.identity["pid"],
            "runtimePid": self.identity["pid"],
            "nativeUid": self.identity["uid"],
            "executable": self.identity["executablePath"],
            "manifest": {"abiVersion": 1, "moduleId": self.module_id},
            "probe": {
                "challenge": challenge,
                "modulePid": self.identity["pid"],
                "moduleId": self.module_id,
            },
        }

    def enable(self, config_json):
        self.calls.append(("enable", config_json))
        if self.enable_rc != 0:
            return {"returnCode": self.enable_rc}
        self.config = json.loads(config_json)
        self.enabled = True
        return {"returnCode": 0}

    def configure(self, config_json):
        self.calls.append(("configure", config_json))
        if self.configure_rc != 0:
            return {"returnCode": self.configure_rc}
        self.config = json.loads(config_json)
        return {"returnCode": 0}

    def disable(self):
        self.calls.append(("disable",))
        if self.disable_rc != 0:
            return {"returnCode": self.disable_rc}
        self.enabled = False
        return {"returnCode": 0}

    def status(self):
        self.calls.append(("status",))
        return {
            "returnCode": 0,
            "data": {
                "state": "enabled" if self.enabled else "disabled",
                "activeHooks": self.hooks_count if self.enabled else 0,
                "faultCount": 0,
                "metrics": {"label": self.config.get("label"), "pid": self.identity["pid"]},
            },
        }

    def unload(self):
        self.calls.append(("unload",))
        if self.unload_rc != 0:
            return {
                "uninstalled": False,
                "unloadReturnCode": self.unload_rc,
                "dlcloseAttempted": False,
                "dlcloseReturn": None,
                "stillResidentAfterDlclose": True,
            }
        self.dlclose_calls += 1
        if not self.still_resident and self.dlclose_rc == 0:
            self.loaded = False
        return {
            "uninstalled": True,
            "unloadReturnCode": 0,
            "dlcloseAttempted": True,
            "dlcloseReturn": self.dlclose_rc,
            "stillResidentAfterDlclose": self.still_resident,
        }


class _FakeSDKSessionHandle:
    def __init__(self, rpc):
        self.rpc = rpc
        self.detached = False
        self.detach_calls = 0

    def is_detached(self):
        return self.detached

    def detach(self):
        self.detach_calls += 1
        self.detached = True


class _FakeSDKBackend(SDKModuleLoaderBackend):
    def __init__(self):
        self.handles = []
        self.by_key = {}
        self.next_unload_rc = 0
        self.next_disable_rc = 0
        self.next_configure_rc = 0
        self.closed = 0
        self.before_attach_hook = None

    def attach(self, identity, module_id, dylib_path):
        if callable(self.before_attach_hook):
            self.before_attach_hook(identity, module_id, dylib_path)
        rpc = _FakeSDKRPC(module_id, identity)
        rpc.unload_rc = self.next_unload_rc
        rpc.disable_rc = self.next_disable_rc
        rpc.configure_rc = self.next_configure_rc
        handle = _FakeSDKSessionHandle(rpc)
        self.handles.append((module_id, identity["bundleId"], identity["pid"], handle))
        self.by_key[(module_id, identity["bundleId"], identity["pid"], identity["processStart"])] = handle
        return handle

    def close(self):
        self.closed += 1
        return {"closed": True, "runtimeCacheRemoved": True}


class _FakeDockResolver(HostResolver):
    def __init__(self):
        self.current = None

    def resolve(self, target_bundle_id):
        return self.current


class _FakeDockBackend(SessionBackend):
    def __init__(self):
        self.loads = []
        self.unloads = []
        self.closed = 0

    def load(self, host, spec, expected_sha256, expected_dylib_sha256=None):
        self.loads.append(host.pid)
        return ActiveSession(
            host=host,
            module_id=spec.module_id,
            module_kind=spec.kind,
            code_sha256=expected_sha256,
            dylib_sha256=expected_dylib_sha256 or "",
            loaded_at="2026-12-18T00:00:00Z",
            receipt={"loaded": True, "nativePid": host.pid},
            handle={"alive": True, "hidden": set()},
        )

    def is_alive(self, active):
        return bool(active.handle["alive"])

    def unload(self, active, reason):
        active.handle["alive"] = False
        self.unloads.append((active.host.pid, reason))
        return {"reason": reason, "dlcloseAttempted": True, "dlcloseReturn": 0, "stillResidentAfterDlclose": False, "errors": []}

    def close(self):
        self.closed += 1
        return {"closed": True, "runtimeCacheRemoved": True}


def _proc(bundle_id, pid, start, app_path=None, exe_path=None, uid=None):
    app = app_path or f"/System/Applications/{bundle_id.rsplit('.', 1)[-1]}.app"
    exe = exe_path or f"{app}/Contents/MacOS/{bundle_id.rsplit('.', 1)[-1]}"
    return {
        "bundleId": bundle_id,
        "pid": pid,
        "uid": os.getuid() if uid is None else uid,
        "processStart": start,
        "appPath": app,
        "executablePath": exe,
    }


def _install_module(registry, root, module_id, targets, payload=b"DYLIB_V1"):
    src = root / f"src-{module_id}"
    src.mkdir(parents=True, exist_ok=True)
    manifest = _sample_manifest(
        module_id,
        targets=[{"bundleId": t, "minOsVersion": "14.0"} for t in targets],
        capabilities=["observe", "hook_window", "config_ipc"],
    )
    (src / "module.json").write_text(json.dumps(manifest), encoding="utf-8")
    dylib = src / manifest["entryDylib"]
    dylib.parent.mkdir(parents=True, exist_ok=True)
    dylib.write_bytes(payload)
    return registry.install_module(src)


class DynamicTargetResolutionTests(unittest.TestCase):
    def test_supported_targets_accepts_dynamic_apple_and_third_party_apps_and_fails_closed(self):
        mf_qt_stickies = _sample_manifest(
            "org.example.media_notes",
            targets=[
                {"bundleId": "com.apple.QuickTimePlayerX", "minOsVersion": "14.0"},
                {"bundleId": "com.apple.Stickies", "minOsVersion": "14.0"},
                {"bundleId": "com.example.ThirdPartyEditor", "minOsVersion": "14.0"},
                {"bundleId": "com.apple.Stickies", "minOsVersion": "14.0"},
            ],
            capabilities=["observe", "hook_window", "config_ipc"],
        )
        self.assertEqual(
            supported_targets(mf_qt_stickies),
            ["com.apple.QuickTimePlayerX", "com.apple.Stickies", "com.example.ThirdPartyEditor"],
        )

        # License / capability / invalid bundleId / empty targets fail closed.
        bad_license = dict(mf_qt_stickies, license="MIT")
        self.assertEqual(supported_targets(bad_license), [])
        bad_cap = dict(mf_qt_stickies, capabilities=["observe", "kernel_root"])
        self.assertEqual(supported_targets(bad_cap), [])
        for bad_targets in (
            [],
            [{"bundleId": ""}],
            [{"bundleId": None}],
            [{"bundleId": "*"}],
            [{"bundleId": "com.apple.*"}],
            [{"bundleId": "nodot"}],
            [{"bundleId": "com.apple.QuickTimePlayerX"}, {"bundleId": ""}],
            ["com.apple.Stickies"],
        ):
            with self.subTest(bad_targets=bad_targets):
                self.assertEqual(supported_targets(dict(mf_qt_stickies, targets=bad_targets)), [])

    def test_read_target_identity_dynamic_apple_and_third_party_signature_checks(self):
        my_uid = os.getuid()

        def _mk_completed(rc=0, stdout="", stderr=""):
            return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)

        # 1. Invalid targets/PIDs fail closed before platform/subprocess.
        for bad_target in ("", None, "*", "com.apple.*", "nodot"):
            with self.assertRaises(ValidationError):
                read_target_identity(bad_target, 1234)
        for bad_pid in (0, -5, True, "1234"):
            with self.assertRaises(ValidationError):
                read_target_identity("com.apple.QuickTimePlayerX", bad_pid)

        # 2. Apple QuickTimePlayerX & Stickies dynamic identity + anchor apple codesign verification.
        for target, app_path, exe_path in (
            (
                "com.apple.QuickTimePlayerX",
                "/System/Applications/QuickTime Player.app",
                "/System/Applications/QuickTime Player.app/Contents/MacOS/QuickTime Player",
            ),
            (
                "com.apple.Stickies",
                "/System/Applications/Stickies.app",
                "/System/Applications/Stickies.app/Contents/MacOS/Stickies",
            ),
        ):
            with self.subTest(target=target):
                calls = []

                def fake_run(argv, **kwargs):
                    calls.append(list(argv))
                    if argv[0] == "/usr/bin/osascript":
                        return _mk_completed(
                            0,
                            json.dumps({
                                "pid": 4321,
                                "bundleId": target,
                                "appPath": app_path,
                                "executablePath": exe_path,
                                "processStart": "1797200000.5",
                            }),
                        )
                    if argv[0] == "/bin/ps":
                        return _mk_completed(0, f"{my_uid}\n")
                    if argv[0] == "/usr/bin/codesign":
                        return _mk_completed(0, "", "valid on disk")
                    raise AssertionError(f"Unexpected subprocess: {argv}")

                with patch.object(manual_sdk.sys, "platform", "darwin"), \
                     patch.object(manual_sdk.subprocess, "run", side_effect=fake_run):
                    ident = read_target_identity(target, 4321, verify_signature=True)
                self.assertEqual(ident["bundleId"], target)
                self.assertEqual(ident["appPath"], app_path)
                self.assertEqual(ident["executablePath"], exe_path)
                self.assertEqual(ident["uid"], my_uid)
                codesign_cmd = [c for c in calls if c[0] == "/usr/bin/codesign"][0]
                self.assertIn("-R", codesign_cmd)
                self.assertIn(f'=anchor apple and identifier "{target}"', codesign_cmd)
                self.assertEqual(codesign_cmd[-1], app_path)

        # 3. Third-party app: codesign --verify --deep --strict + Info.plist CFBundleIdentifier check.
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "CustomEditor.app"
            exe_file = app_dir / "Contents" / "MacOS" / "CustomEditor"
            exe_file.parent.mkdir(parents=True)
            exe_file.write_bytes(b"FAKE_MACHO")
            plist_path = app_dir / "Contents" / "Info.plist"
            plist_path.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.example.CustomEditor"}))
            calls = []

            def fake_third_party(argv, **kwargs):
                calls.append(list(argv))
                if argv[0] == "/usr/bin/osascript":
                    return _mk_completed(
                        0,
                        json.dumps({
                            "pid": 5555,
                            "bundleId": "com.example.CustomEditor",
                            "appPath": str(app_dir),
                            "executablePath": str(exe_file),
                            "processStart": "1797200100.25",
                        }),
                    )
                if argv[0] == "/bin/ps":
                    return _mk_completed(0, f"{my_uid}\n")
                if argv[0] == "/usr/bin/codesign":
                    return _mk_completed(0, "", "valid on disk")
                raise AssertionError(argv)

            with patch.object(manual_sdk.sys, "platform", "darwin"), \
                 patch.object(manual_sdk.subprocess, "run", side_effect=fake_third_party):
                ident = read_target_identity("com.example.CustomEditor", 5555, verify_signature=True)
            self.assertEqual(ident["bundleId"], "com.example.CustomEditor")
            cs = [c for c in calls if c[0] == "/usr/bin/codesign"][0]
            self.assertEqual(cs, ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app_dir)])

            # Mismatched CFBundleIdentifier fails closed.
            plist_path.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.evil.Spoofed"}))
            with patch.object(manual_sdk.sys, "platform", "darwin"), \
                 patch.object(manual_sdk.subprocess, "run", side_effect=fake_third_party):
                with self.assertRaisesRegex(RuntimeError, "CFBundleIdentifier mismatch"):
                    read_target_identity("com.example.CustomEditor", 5555, verify_signature=True)

        # 4. Path traversal / executable outside .app / non-.app path / UID mismatch fail closed.
        bad_identities = [
            {"pid": 7001, "bundleId": "com.apple.Stickies", "appPath": "/Applications/NotAnApp", "executablePath": "/Applications/NotAnApp/bin", "processStart": "1.0"},
            {"pid": 7001, "bundleId": "com.apple.Stickies", "appPath": "/System/Applications/Stickies.app", "executablePath": "/tmp/evil", "processStart": "1.0"},
            {"pid": 7001, "bundleId": "com.apple.Stickies", "appPath": "/System/Applications/Stickies.app", "executablePath": "/System/Applications/Stickies.app/../../tmp/evil", "processStart": "1.0"},
        ]
        for payload in bad_identities:
            with self.subTest(payload=payload):
                def fake_bad(argv, **kwargs):
                    if argv[0] == "/usr/bin/osascript":
                        return _mk_completed(0, json.dumps(payload))
                    return _mk_completed(0, f"{my_uid}\n")

                with patch.object(manual_sdk.sys, "platform", "darwin"), \
                     patch.object(manual_sdk.subprocess, "run", side_effect=fake_bad):
                    with self.assertRaises(ValidationError):
                        read_target_identity("com.apple.Stickies", 7001)

        # Different UID fails closed.
        def fake_other_uid(argv, **kwargs):
            if argv[0] == "/usr/bin/osascript":
                return _mk_completed(0, json.dumps({
                    "pid": 7002, "bundleId": "com.apple.Stickies",
                    "appPath": "/System/Applications/Stickies.app",
                    "executablePath": "/System/Applications/Stickies.app/Contents/MacOS/Stickies",
                    "processStart": "1.0",
                }))
            return _mk_completed(0, f"{my_uid + 1}\n")

        with patch.object(manual_sdk.sys, "platform", "darwin"), \
             patch.object(manual_sdk.subprocess, "run", side_effect=fake_other_uid):
            with self.assertRaises(ValidationError):
                read_target_identity("com.apple.Stickies", 7002)

    def test_manual_sdk_session_supports_quicktime_and_stickies_directly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            store = AdmissionStore(root / "admission.json")
            store.env_enable()
            registry = ModuleRegistry(root / "modules", store, platform_name="linux")
            mid = "org.example.quicktime_stickies"
            inst = _install_module(registry, root, mid, ["com.apple.QuickTimePlayerX", "com.apple.Stickies"])
            digest = inst["dylibSha256"]
            registry.approve_module(mid, "com.apple.QuickTimePlayerX", expected_sha256=digest)
            st = registry.module_status(mid)
            self.assertEqual(st["manualSessionTargets"], ["com.apple.QuickTimePlayerX", "com.apple.Stickies"])

            identity = _proc("com.apple.QuickTimePlayerX", 8801, "qt-start-1")
            rpc = _FakeSDKRPC(mid, identity)
            registry.stage_module = Mock(return_value={"stagedPath": str(root / "staged.dylib"), "stagedSha256": digest, "reused": True})
            sess = ManualSDKSession(registry, mid, "com.apple.QuickTimePlayerX", identity, rpc,
                                    identity_reader=lambda *_: identity)
            res = sess.handle({"op": "toggle", "enabled": True})
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["state"], "active")
            self.assertEqual(res["instances"][0]["bundleId"], "com.apple.QuickTimePlayerX")


class MultiTargetResidentRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.store_path = self.root / "admission.json"
        self.policy_path = self.root / "zero_slot_policy.json"
        self.modules_dir = self.root / "modules"
        self.status_path = self.root / "daemon.status.json"
        self.events_path = self.root / "daemon.events.jsonl"
        self.store = AdmissionStore(self.store_path)
        self.policy = ZeroSlotPolicyStore(self.policy_path)
        self.registry = ModuleRegistry(self.modules_dir, self.store, platform_name="linux")
        self.target_resolver = _FakeTargetResolver()
        self.sdk_backend = _FakeSDKBackend()

        # Dock fixtures for ReconcileDaemon zero-regression verification.
        self.dock_probe = self.root / "DockZeroSlotProbe.js"
        self.dock_probe.write_text("// dock probe\n", encoding="utf-8")
        self.dock_dylib = self.root / "libew_dock_zero_slot_arm64e.dylib"
        self.dock_dylib.write_bytes(b"DOCK_DYLIB_V1")
        self.dock_resolver = _FakeDockResolver()
        self.dock_backend = _FakeDockBackend()
        self.dock_spec = ProbeSpec(
            module_id="dock-zero-slot-probe",
            kind=DOCK_ZERO_SLOT,
            module_path=self.dock_probe,
            target_bundle_id=DOCK_BUNDLE_ID,
            dylib_module_id="dock-zero-slot-dylib",
            dylib_path=self.dock_dylib,
        )

    def _make_daemon(self):
        return ReconcileDaemon(
            store=self.store,
            spec=self.dock_spec,
            resolver=self.dock_resolver,
            backend=self.dock_backend,
            policy_store=self.policy,
            events_path=self.events_path,
            status_path=self.status_path,
            modules_dir=self.modules_dir,
            target_resolver=self.target_resolver,
            sdk_backend=self.sdk_backend,
        )

    def test_multi_target_load_hot_config_exit_restart_reentry_and_per_target_revoke(self):
        mid = "org.example.multi_gui"
        inst = _install_module(self.registry, self.root, mid, ["com.apple.QuickTimePlayerX", "com.apple.Stickies"])
        digest = inst["dylibSha256"]
        daemon = self._make_daemon()

        # Running processes exist (including one foreign UID that must be ignored).
        qt_p1 = _proc("com.apple.QuickTimePlayerX", 2001, "qt-1")
        qt_foreign = _proc("com.apple.QuickTimePlayerX", 2099, "qt-root", uid=os.getuid() + 1)
        st_p1 = _proc("com.apple.Stickies", 3001, "st-1")
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [qt_p1, qt_foreign])
        self.target_resolver.set_processes("com.apple.Stickies", [st_p1])

        # Approve only QuickTime initially, Gate 1 still OFF -> 0 loads.
        self.registry.approve_module(mid, "com.apple.QuickTimePlayerX", expected_sha256=digest)
        self.registry.toggle_module(mid, True)
        r0 = daemon.reconcile_once()
        self.assertEqual(len(self.sdk_backend.handles), 0)
        self.assertEqual(r0["registryModules"][mid]["state"], "denied")

        # Enable Gate 1 -> ONLY approved QuickTime same-UID PID loads (Stickies unapproved, foreign UID ignored).
        self.store.env_enable()
        r1 = daemon.reconcile_once()
        self.assertEqual(len(self.sdk_backend.handles), 1)
        mod_snap = r1["registryModules"][mid]
        self.assertEqual(mod_snap["state"], "active")
        self.assertEqual(mod_snap["activeHooks"], 2)
        self.assertEqual(len(mod_snap["instances"]), 1)
        qt_row = mod_snap["instances"][0]
        self.assertEqual(qt_row["bundleId"], "com.apple.QuickTimePlayerX")
        self.assertEqual(qt_row["pid"], 2001)
        self.assertEqual(qt_row["processStart"], "qt-1")
        self.assertTrue(qt_row["approved"])
        self.assertEqual(qt_row["state"], "active")
        self.assertEqual(qt_row["activeHooks"], 2)
        self.assertEqual(qt_row["configVersion"], 1)
        self.assertIsNone(qt_row["lastError"])

        # Approve Stickies too -> Stickies automatically loads on next reconcile cycle.
        self.registry.approve_module(mid, "com.apple.Stickies", expected_sha256=digest)
        r2 = daemon.reconcile_once()
        self.assertEqual(len(self.sdk_backend.handles), 2)
        mod_snap2 = r2["registryModules"][mid]
        self.assertEqual(mod_snap2["activeHooks"], 4)
        self.assertEqual({i["bundleId"] for i in mod_snap2["instances"]}, {"com.apple.QuickTimePlayerX", "com.apple.Stickies"})

        # Receipts atomically persisted to state.json AND daemon status.json, visible via registry & ewctl.
        disk_state = load_module_state(self.registry.module_dir(mid) / "state.json", mid)
        self.assertEqual(disk_state["state"], "active")
        self.assertEqual(len(disk_state["instances"]), 2)
        persisted_daemon = json.loads(self.status_path.read_text(encoding="utf-8"))
        self.assertIn(mid, persisted_daemon["registryModules"])
        reg_st = self.registry.module_status(mid)
        self.assertEqual(reg_st["runtimeState"]["state"], "active")
        self.assertEqual(len(reg_st["instances"]), 2)

        # Hot config change -> calls ew_module_configure_v1 on both live sessions & increments configVersion.
        self.registry.module_config(mid, set_config={"label": "hot-v2"})
        r3 = daemon.reconcile_once()
        mod_snap3 = r3["registryModules"][mid]
        self.assertEqual(mod_snap3["configVersion"], 2)
        for inst_row in mod_snap3["instances"]:
            self.assertEqual(inst_row["configVersion"], 2)
        qt_handle = self.sdk_backend.by_key[(mid, "com.apple.QuickTimePlayerX", 2001, "qt-1")]
        st_handle = self.sdk_backend.by_key[(mid, "com.apple.Stickies", 3001, "st-1")]
        self.assertEqual(qt_handle.rpc.config["label"], "hot-v2")
        self.assertEqual(st_handle.rpc.config["label"], "hot-v2")

        # Target exits -> session cleaned up and reported host_absent; target restarts -> auto-reentry.
        self.target_resolver.set_processes("com.apple.Stickies", [])
        r4 = daemon.reconcile_once()
        self.assertTrue(st_handle.detached)
        st_rows_absent = [i for i in r4["registryModules"][mid]["instances"] if i["bundleId"] == "com.apple.Stickies"]
        self.assertEqual(len(st_rows_absent), 1)
        self.assertEqual(st_rows_absent[0]["state"], "host_absent")
        self.assertIsNone(st_rows_absent[0]["pid"])

        # Restart Stickies with new PID 3002 -> auto-loads with current hot config!
        st_p2 = _proc("com.apple.Stickies", 3002, "st-2")
        self.target_resolver.set_processes("com.apple.Stickies", [st_p2])
        r5 = daemon.reconcile_once()
        st_rows_re = [i for i in r5["registryModules"][mid]["instances"] if i["bundleId"] == "com.apple.Stickies"]
        self.assertEqual(st_rows_re[0]["pid"], 3002)
        self.assertEqual(st_rows_re[0]["state"], "active")
        st_handle2 = self.sdk_backend.by_key[(mid, "com.apple.Stickies", 3002, "st-2")]
        self.assertEqual(st_handle2.rpc.config["label"], "hot-v2")

        # Same PID reused with new processStart -> detected as restart & re-admitted.
        qt_reused = _proc("com.apple.QuickTimePlayerX", 2001, "qt-reused-2")
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [qt_reused])
        r6 = daemon.reconcile_once()
        self.assertTrue(qt_handle.detached)
        qt_handle2 = self.sdk_backend.by_key[(mid, "com.apple.QuickTimePlayerX", 2001, "qt-reused-2")]
        self.assertTrue(qt_handle2.rpc.enabled)
        self.assertIn("qt-reused-2", [i["processStart"] for i in r6["registryModules"][mid]["instances"]])

        # Per-target revoke QuickTime ONLY -> QuickTime cleanly disables/unloads/dlcloses; Stickies stays active!
        self.registry.revoke_module(mid, "com.apple.QuickTimePlayerX")
        r7 = daemon.reconcile_once()
        self.assertFalse(qt_handle2.rpc.enabled)
        self.assertEqual(qt_handle2.rpc.dlclose_calls, 1)
        self.assertTrue(qt_handle2.detached)
        self.assertTrue(st_handle2.rpc.enabled)
        self.assertFalse(st_handle2.detached)
        self.assertEqual([i["bundleId"] for i in r7["registryModules"][mid]["instances"]], ["com.apple.Stickies"])

        # Daemon shutdown cleanly tears down Stickies too.
        sd = daemon.shutdown(reason="test_shutdown")
        self.assertEqual(st_handle2.rpc.dlclose_calls, 1)
        self.assertTrue(st_handle2.detached)
        self.assertEqual(sd["registryModules"]["unloadedCount"], 1)
        self.assertEqual(self.sdk_backend.closed, 1)

    def test_unload_nack_retains_session_without_forced_dlclose_and_recovers_on_retry(self):
        mid = "org.example.nack_mod"
        inst = _install_module(self.registry, self.root, mid, ["com.apple.Stickies"])
        self.store.env_enable()
        self.registry.approve_module(mid, "com.apple.Stickies", expected_sha256=inst["dylibSha256"])
        self.registry.toggle_module(mid, True)
        self.target_resolver.set_processes("com.apple.Stickies", [_proc("com.apple.Stickies", 4100, "st-nack")])
        daemon = self._make_daemon()
        daemon.reconcile_once()
        handle = self.sdk_backend.by_key[(mid, "com.apple.Stickies", 4100, "st-nack")]
        self.assertTrue(handle.rpc.enabled)

        # Force unload NACK -> disable succeeds, unload returns -3, MUST NOT force dlclose or detach!
        handle.rpc.unload_rc = -3
        self.registry.toggle_module(mid, False)
        r_nack = daemon.reconcile_once()
        self.assertEqual(handle.rpc.dlclose_calls, 0)
        self.assertFalse(handle.detached)
        self.assertEqual(len(daemon.registry_reconciler.sessions), 1)
        snap = r_nack["registryModules"][mid]
        self.assertEqual(snap["state"], "error")
        self.assertIn("unload NACK", snap["lastError"])
        self.assertEqual(snap["instances"][0]["state"], "error")
        self.assertIn("unload NACK", snap["instances"][0]["lastError"])

        # Clear NACK -> next cycle cleanly completes unload -> dlclose -> detach.
        handle.rpc.unload_rc = 0
        r_ok = daemon.reconcile_once()
        self.assertEqual(handle.rpc.dlclose_calls, 1)
        self.assertTrue(handle.detached)
        self.assertEqual(len(daemon.registry_reconciler.sessions), 0)
        self.assertEqual(r_ok["registryModules"][mid]["state"], "disabled")
        self.assertEqual(r_ok["registryModules"][mid]["instances"], [])

    def test_tampered_dylib_sha_rejected_on_load_and_unloaded_when_active(self):
        mid = "org.example.tamper_mod"
        inst = _install_module(self.registry, self.root, mid, ["com.apple.QuickTimePlayerX"], payload=b"CLEAN_V1")
        self.store.env_enable()
        self.registry.approve_module(mid, "com.apple.QuickTimePlayerX", expected_sha256=inst["dylibSha256"])
        self.registry.toggle_module(mid, True)
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 5100, "qt-t")])
        daemon = self._make_daemon()

        # 1. Load clean binary.
        r1 = daemon.reconcile_once()
        self.assertEqual(r1["registryModules"][mid]["state"], "active")
        handle = self.sdk_backend.by_key[(mid, "com.apple.QuickTimePlayerX", 5100, "qt-t")]

        # 2. Tamper dylib on disk while active -> immediately disabled, unloaded, dlclosed, and never reloaded.
        installed_dylib = self.registry.module_dir(mid) / "build/libew_sample_arm64e.dylib"
        installed_dylib.write_bytes(b"TAMPERED_BYTES")
        r2 = daemon.reconcile_once()
        self.assertEqual(handle.rpc.dlclose_calls, 1)
        self.assertTrue(handle.detached)
        self.assertEqual(len(self.sdk_backend.handles), 1)
        self.assertEqual(r2["registryModules"][mid]["state"], "error")
        self.assertIn("sha256", r2["registryModules"][mid]["lastError"].lower())

        # Next cycle still refuses tampered bytes with 0 new attach attempts.
        daemon.reconcile_once()
        self.assertEqual(len(self.sdk_backend.handles), 1)

    def test_gate1_disable_direct_config_hot_reload_and_disable_nack_retention(self):
        mid = "org.example.gate1_cfg_mod"
        inst = _install_module(self.registry, self.root, mid, ["com.apple.QuickTimePlayerX"])
        self.store.env_enable()
        self.registry.approve_module(mid, "com.apple.QuickTimePlayerX", expected_sha256=inst["dylibSha256"])
        self.registry.toggle_module(mid, True)
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 5200, "qt-g1")])
        daemon = self._make_daemon()

        r1 = daemon.reconcile_once()
        self.assertEqual(r1["registryModules"][mid]["state"], "active")
        self.assertEqual(r1["registryModules"][mid]["configVersion"], 1)
        handle = self.sdk_backend.by_key[(mid, "com.apple.QuickTimePlayerX", 5200, "qt-g1")]

        # Direct config.json update on disk hot-triggers ew_module_configure_v1 and increments configVersion.
        cfg_path = self.registry.module_dir(mid) / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["label"] = "direct-disk-hot"
        cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        r2 = daemon.reconcile_once()
        self.assertEqual(handle.rpc.config["label"], "direct-disk-hot")
        self.assertEqual(r2["registryModules"][mid]["configVersion"], 2)
        self.assertEqual(r2["registryModules"][mid]["instances"][0]["configVersion"], 2)

        # Disable NACK on Gate 1 disable retains session without calling unload or dlclose.
        handle.rpc.disable_rc = -7
        self.store.env_disable()
        r3 = daemon.reconcile_once()
        self.assertEqual(handle.rpc.dlclose_calls, 0)
        self.assertFalse(handle.detached)
        self.assertEqual(r3["registryModules"][mid]["state"], "error")
        self.assertIn("disable NACK", r3["registryModules"][mid]["lastError"])

        # Once disable NACK clears, Gate 1 disable cleanly runs disable -> unload -> dlclose.
        handle.rpc.disable_rc = 0
        r4 = daemon.reconcile_once()
        self.assertEqual(handle.rpc.dlclose_calls, 1)
        self.assertTrue(handle.detached)
        self.assertEqual(len(daemon.registry_reconciler.sessions), 0)
        self.assertEqual(r4["registryModules"][mid]["state"], "denied")

    def test_discover_running_targets_batch_and_non_apple_codesign_display_fallback(self):
        my_uid = os.getuid()

        def _mk(rc=0, stdout="", stderr=""):
            return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)

        batch_calls = []

        def fake_discover(argv, **kwargs):
            batch_calls.append(list(argv))
            if argv[0] == "/usr/bin/osascript":
                return _mk(0, json.dumps([
                    {"pid": 9002, "bundleId": "com.apple.QuickTimePlayerX", "appPath": "/System/Applications/QuickTime Player.app", "executablePath": "/System/Applications/QuickTime Player.app/Contents/MacOS/QuickTime Player", "processStart": "200.0"},
                    {"pid": 9001, "bundleId": "com.apple.QuickTimePlayerX", "appPath": "/System/Applications/QuickTime Player.app", "executablePath": "/System/Applications/QuickTime Player.app/Contents/MacOS/QuickTime Player", "processStart": "100.0"},
                    {"pid": 9003, "bundleId": "com.apple.QuickTimePlayerX", "appPath": "/System/Applications/QuickTime Player.app", "executablePath": "/System/Applications/QuickTime Player.app/Contents/MacOS/QuickTime Player", "processStart": "300.0"},
                    {"pid": 9004, "bundleId": "com.apple.QuickTimePlayerX", "appPath": "/System/Applications/QuickTime Player.app", "executablePath": "/tmp/escaped", "processStart": "400.0"},
                    {"pid": 9010, "bundleId": "com.apple.Stickies", "appPath": "/System/Applications/Stickies.app", "executablePath": "/System/Applications/Stickies.app/Contents/MacOS/Stickies", "processStart": None},
                ]))
            if argv[0] == "/bin/ps":
                return _mk(0, "\n".join([
                    f"9002 {my_uid} Fri Dec 18 10:00:00 2026",
                    f"9001 {my_uid} Fri Dec 18 09:00:00 2026",
                    f"9003 {my_uid + 1} Fri Dec 18 11:00:00 2026",
                    f"9004 {my_uid} Fri Dec 18 12:00:00 2026",
                    f"9010 {my_uid} Fri Dec 18 13:00:00 2026",
                ]) + "\n")
            raise AssertionError(argv)

        with patch.object(manual_sdk.sys, "platform", "darwin"), \
             patch.object(manual_sdk.subprocess, "run", side_effect=fake_discover):
            grouped = manual_sdk.discover_running_targets_batch(["com.apple.QuickTimePlayerX", "com.apple.Stickies"])
        self.assertEqual([p["pid"] for p in grouped["com.apple.QuickTimePlayerX"]], [9001, 9002])
        self.assertEqual([p["pid"] for p in grouped["com.apple.Stickies"]], [9010])
        self.assertTrue(grouped["com.apple.Stickies"][0]["processStart"].startswith("ps:"))
        # Exactly ONE osascript call + ONE ps call for both targets combined.
        self.assertEqual([c[0] for c in batch_calls], ["/usr/bin/osascript", "/bin/ps"])

        # Non-Apple mocked path (not present on Linux disk) verifies via codesign --verify + --display Identifier.
        def fake_display(argv, **kwargs):
            if argv[0] == "/usr/bin/osascript":
                return _mk(0, json.dumps({
                    "pid": 9100, "bundleId": "com.example.RemoteApp",
                    "appPath": "/Applications/RemoteApp.app",
                    "executablePath": "/Applications/RemoteApp.app/Contents/MacOS/RemoteApp",
                    "processStart": "999.0",
                }))
            if argv[0] == "/bin/ps":
                return _mk(0, f"{my_uid}\n")
            if argv[0] == "/usr/bin/codesign" and "--verify" in argv:
                return _mk(0, "", "valid on disk")
            if argv[0] == "/usr/bin/codesign" and "--display" in argv:
                return _mk(0, "", "Identifier=com.example.RemoteApp\n")
            raise AssertionError(argv)

        with patch.object(manual_sdk.sys, "platform", "darwin"), \
             patch.object(manual_sdk.subprocess, "run", side_effect=fake_display):
            ident = read_target_identity("com.example.RemoteApp", 9100, verify_signature=True)
        self.assertEqual(ident["bundleId"], "com.example.RemoteApp")

    def test_reconciler_stages_into_sandbox_container_and_cleans_up_on_unload(self):
        from ew_framework.target_staging import stage_verified_binary

        fake_home = self.root / "home"
        (fake_home / "Library" / "Containers" / "com.apple.QuickTimePlayerX" / "Data").mkdir(parents=True)
        (fake_home / "Library" / "Application Support").mkdir(parents=True)

        mid = "org.example.staged_mod"
        inst = _install_module(
            self.registry, self.root, mid,
            ["com.apple.QuickTimePlayerX", "com.apple.Stickies", "com.example.UnsandboxedTool"],
        )
        digest = inst["dylibSha256"]
        self.store.env_enable()
        for tid in ("com.apple.QuickTimePlayerX", "com.apple.Stickies", "com.example.UnsandboxedTool"):
            self.registry.approve_module(mid, tid, expected_sha256=digest)
        self.registry.toggle_module(mid, True)

        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 6201, "qt-s")])
        self.target_resolver.set_processes("com.apple.Stickies", [_proc("com.apple.Stickies", 6202, "st-s")])
        self.target_resolver.set_processes("com.example.UnsandboxedTool", [_proc("com.example.UnsandboxedTool", 6203, "ut-s")])

        def fake_stager(source, m_id, target_id, sha):
            return stage_verified_binary(
                source, m_id, target_id, sha,
                home=fake_home,
                verify_signature=lambda p: {"checked": True, "verified": True},
            )

        daemon = ReconcileDaemon(
            store=self.store, spec=self.dock_spec, resolver=self.dock_resolver, backend=self.dock_backend,
            policy_store=self.policy, status_path=self.status_path, modules_dir=self.modules_dir,
            target_resolver=self.target_resolver, sdk_backend=self.sdk_backend, stager=fake_stager,
        )
        res = daemon.reconcile_once()
        # QuickTimePlayerX loaded from its sandbox container Data path, NOT ~/.local/share/MacFoundry/modules.
        qt_handle = self.sdk_backend.by_key[(mid, "com.apple.QuickTimePlayerX", 6201, "qt-s")]
        qt_load_path = next(c[1] for c in qt_handle.rpc.calls if c[0] == "load_and_init")
        self.assertIn("Library/Containers/com.apple.QuickTimePlayerX/Data/Library/Application Support/MacFoundry/Verification", qt_load_path)
        self.assertTrue(Path(qt_load_path).is_file())
        # Unsandboxed third-party app loaded from ~/Library/Application Support/MacFoundry/Verification.
        ut_handle = self.sdk_backend.by_key[(mid, "com.example.UnsandboxedTool", 6203, "ut-s")]
        ut_load_path = next(c[1] for c in ut_handle.rpc.calls if c[0] == "load_and_init")
        self.assertIn("Library/Application Support/MacFoundry/Verification/com.example.UnsandboxedTool", ut_load_path)
        # Stickies (known sandboxed without container Data) failed closed at staging BEFORE attach.
        self.assertNotIn((mid, "com.apple.Stickies", 6202, "st-s"), self.sdk_backend.by_key)
        stickies_rows = [i for i in res["registryModules"][mid]["instances"] if i["bundleId"] == "com.apple.Stickies"]
        self.assertEqual(stickies_rows[0]["state"], "error")
        self.assertIn("staging failed", stickies_rows[0]["lastError"])

        # Clean unload removes owned non-reused staged binary.
        self.registry.toggle_module(mid, False)
        daemon.reconcile_once()
        self.assertFalse(Path(qt_load_path).exists())

    def test_per_instance_backoff_circuit_breaker_and_reset_on_restart_or_sha_change(self):
        mid = "org.example.backoff_mod"
        inst = _install_module(self.registry, self.root, mid, ["com.apple.QuickTimePlayerX"])
        self.store.env_enable()
        self.registry.approve_module(mid, "com.apple.QuickTimePlayerX", expected_sha256=inst["dylibSha256"])
        self.registry.toggle_module(mid, True)
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 7100, "qt-b1")])

        now = [100.0]
        fail_attach = [True]
        attach_attempts = [0]

        def hook(identity, m_id, dylib_path):
            attach_attempts[0] += 1
            if fail_attach[0]:
                raise RuntimeError("CS_REQUIRE_LV attach refused")

        self.sdk_backend.before_attach_hook = hook
        daemon = ReconcileDaemon(
            store=self.store, spec=self.dock_spec, resolver=self.dock_resolver, backend=self.dock_backend,
            policy_store=self.policy, status_path=self.status_path, modules_dir=self.modules_dir,
            target_resolver=self.target_resolver, sdk_backend=self.sdk_backend,
            clock=lambda: now[0], max_consecutive_failures=3, backoff_base=1.0, backoff_max=4.0,
        )
        rec = daemon.registry_reconciler

        # Failure 1 at t=100.0 -> backoff until 101.0.
        daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 1)
        now[0] = 100.5
        r_wait = daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 1)
        self.assertEqual(rec.counters["backoffSkips"], 1)
        self.assertIn("backoff_wait", r_wait["registryModules"][mid]["lastError"])

        # Failure 2 at t=101.0 -> backoff 2s until 103.0.
        now[0] = 101.0
        daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 2)
        now[0] = 102.0
        daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 2)

        # Failure 3 at t=103.0 -> trips circuit breaker; even at t=500.0 zero attach calls!
        now[0] = 103.0
        daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 3)
        self.assertEqual(rec.counters["circuitTrips"], 1)
        now[0] = 500.0
        r_open = daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 3)
        self.assertEqual(rec.counters["circuitSkips"], 1)
        self.assertIn("circuit_open", r_open["registryModules"][mid]["lastError"])

        # Host restart (new PID) resets circuit automatically and loads cleanly.
        fail_attach[0] = False
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 7101, "qt-b2")])
        r_re = daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 4)
        self.assertEqual(r_re["registryModules"][mid]["state"], "active")

        # Trip circuit on new PID 7102, then update dylib SHA + re-approve -> resets circuit on SAME PID!
        fail_attach[0] = True
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 7102, "qt-b3")])
        for t in (600.0, 601.0, 603.0):
            now[0] = t
            daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 7)
        now[0] = 700.0
        daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 7)
        # Update dylib & re-approve new SHA -> immediate reset without host restart.
        fail_attach[0] = False
        dylib_file = self.registry.module_dir(mid) / "build/libew_sample_arm64e.dylib"
        dylib_file.write_bytes(b"DYLIB_FIXED_V2")
        new_sha = sha256_file(dylib_file)
        self.registry.approve_module(mid, "com.apple.QuickTimePlayerX", expected_sha256=new_sha)
        now[0] = 701.0
        r_sha = daemon.reconcile_once()
        self.assertEqual(attach_attempts[0], 8)
        self.assertEqual(r_sha["registryModules"][mid]["state"], "active")

    def test_probe_throttle_steady_state_zero_redundant_writes_and_concurrent_toggle(self):
        mid = "org.example.throttle_mod"
        inst = _install_module(self.registry, self.root, mid, ["com.apple.QuickTimePlayerX"])
        self.store.env_enable()
        self.registry.approve_module(mid, "com.apple.QuickTimePlayerX", expected_sha256=inst["dylibSha256"])
        self.registry.toggle_module(mid, True)
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 7200, "qt-t1")])

        now = [100.0]
        daemon = ReconcileDaemon(
            store=self.store, spec=self.dock_spec, resolver=self.dock_resolver, backend=self.dock_backend,
            policy_store=self.policy, status_path=self.status_path, modules_dir=self.modules_dir,
            target_resolver=self.target_resolver, sdk_backend=self.sdk_backend,
            clock=lambda: now[0], probe_interval=2.0, state_heartbeat_interval=10.0,
        )
        rec = daemon.registry_reconciler
        state_path = self.registry.module_dir(mid) / "state.json"

        # Cycle 1 at t=100.0: probes once, loads, writes state.json once.
        daemon.reconcile_once()
        self.assertEqual(rec.counters["probeCalls"], 1)
        self.assertEqual(rec.counters["stateWrites"], 1)
        mtime1 = state_path.stat().st_mtime_ns

        # Cycles 2..4 at t=100.5, 101.0, 101.5: cached probes (0 new probe calls), 0 redundant state.json writes!
        for t in (100.5, 101.0, 101.5):
            now[0] = t
            daemon.reconcile_once()
        self.assertEqual(rec.counters["probeCalls"], 1)
        self.assertEqual(rec.counters["probeCacheHits"], 3)
        self.assertEqual(rec.counters["stateWrites"], 1)
        self.assertEqual(rec.counters["stateWriteSkips"], 3)
        self.assertEqual(state_path.stat().st_mtime_ns, mtime1)

        # At t=102.0 (>= probe_interval): probes again, still 0 state writes because semantics unchanged (< 10s).
        now[0] = 102.0
        daemon.reconcile_once()
        self.assertEqual(rec.counters["probeCalls"], 2)
        self.assertEqual(rec.counters["stateWrites"], 1)

        # At t=110.5 (>= state_heartbeat_interval): heartbeat writes state.json once.
        now[0] = 110.5
        daemon.reconcile_once()
        self.assertEqual(rec.counters["stateWrites"], 2)

        # Concurrent toggle-module --off mid-cycle: _write_module_state_back refuses to clobber disk enabled=False.
        disk_st = load_module_state(state_path, mid)
        disk_st["enabled"] = False
        save_module_state(state_path, disk_st)
        wrote = rec._write_module_state_back(
            state_path, mid, rec._latest_snapshot[mid],
            daemon_alive=True, expected_enabled=True, force=True, now=111.0,
        )
        self.assertFalse(wrote)
        self.assertEqual(rec.counters["stateWriteConflicts"], 1)
        self.assertFalse(load_module_state(state_path, mid)["enabled"])

    def test_explicit_init_nack_cleanly_detaches_without_zombie_and_trips_circuit(self):
        mid = "org.example.init_nack_mod"
        inst = _install_module(self.registry, self.root, mid, ["com.apple.QuickTimePlayerX"])
        self.store.env_enable()
        self.registry.approve_module(mid, "com.apple.QuickTimePlayerX", expected_sha256=inst["dylibSha256"])
        self.registry.toggle_module(mid, True)
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 7300, "qt-in")])

        class _InitFailBackend(_FakeSDKBackend):
            def __init__(self):
                super().__init__()
                self.init_rc = -5
                self.enable_rc = 0

            def attach(self, identity, module_id, dylib_path):
                h = super().attach(identity, module_id, dylib_path)
                h.rpc.init_rc = self.init_rc
                h.rpc.enable_rc = self.enable_rc
                return h

        backend = _InitFailBackend()
        now = [200.0]
        daemon = ReconcileDaemon(
            store=self.store, spec=self.dock_spec, resolver=self.dock_resolver, backend=self.dock_backend,
            policy_store=self.policy, status_path=self.status_path, modules_dir=self.modules_dir,
            target_resolver=self.target_resolver, sdk_backend=backend,
            clock=lambda: now[0], max_consecutive_failures=3, backoff_base=1.0, backoff_max=4.0,
        )
        rec = daemon.registry_reconciler

        # 1. Explicit initReturnCode == -5 -> immediately detached, NOT retained as zombie, 0 unloadNacks!
        r1 = daemon.reconcile_once()
        self.assertEqual(len(rec.sessions), 0)
        self.assertEqual(rec.counters["unloadNacks"], 0)
        self.assertEqual(len(backend.handles), 1)
        self.assertTrue(backend.handles[0][3].detached)
        self.assertEqual(r1["registryModules"][mid]["state"], "error")
        self.assertIn("initReturnCode=-5", r1["registryModules"][mid]["lastError"])

        # 2. Repeated failures obey backoff and trip circuit breaker cleanly.
        now[0] = 201.0
        daemon.reconcile_once()
        now[0] = 203.0
        daemon.reconcile_once()
        self.assertEqual(len(backend.handles), 3)
        self.assertEqual(rec.counters["circuitTrips"], 1)
        now[0] = 400.0
        daemon.reconcile_once()
        self.assertEqual(len(backend.handles), 3)
        self.assertEqual(len(rec.sessions), 0)

        # 3. Contrast: initReturnCode == 0 + enable failure retains initialized lifecycle & cleanly unloads on disable!
        backend.init_rc = 0
        backend.enable_rc = -9
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 7301, "qt-en")])
        r_en = daemon.reconcile_once()
        self.assertEqual(len(rec.sessions), 1)
        h_en = backend.by_key[(mid, "com.apple.QuickTimePlayerX", 7301, "qt-en")]
        self.assertFalse(h_en.detached)
        self.assertEqual(r_en["registryModules"][mid]["state"], "error")
        self.registry.toggle_module(mid, False)
        r_off = daemon.reconcile_once()
        self.assertEqual(h_en.rpc.dlclose_calls, 1)
        self.assertTrue(h_en.detached)
        self.assertEqual(len(rec.sessions), 0)
        self.assertEqual(r_off["registryModules"][mid]["state"], "disabled")

    def test_dock_zero_slot_zero_regression_alongside_multi_target_modules_and_ewctl_launchagent(self):
        # Setup Dock Zero-Slot approvals + built-in module in registry alongside QuickTime module.
        self.store.env_enable()
        self.store.approve_module(self.dock_spec.module_id, DOCK_BUNDLE_ID, module_path=self.dock_probe, module_kind=DOCK_ZERO_SLOT)
        self.store.approve_module(self.dock_spec.dylib_module_id, DOCK_BUNDLE_ID, module_path=self.dock_dylib, module_kind=DOCK_ZERO_SLOT)
        # Install a DockZeroSlot entry in modules_dir to verify RegistryModuleReconciler skips it.
        _install_module(self.registry, self.root, BUILTIN_DOCK_MODULE_ID, [DOCK_BUNDLE_ID], payload=b"DOCK_MOD")
        self.registry.approve_module(BUILTIN_DOCK_MODULE_ID, DOCK_BUNDLE_ID)
        self.registry.toggle_module(BUILTIN_DOCK_MODULE_ID, True)

        qt_mid = "org.example.qt_resident"
        qt_inst = _install_module(self.registry, self.root, qt_mid, ["com.apple.QuickTimePlayerX"])
        self.registry.approve_module(qt_mid, "com.apple.QuickTimePlayerX", expected_sha256=qt_inst["dylibSha256"])
        self.registry.toggle_module(qt_mid, True)

        self.dock_resolver.current = HostIdentity(
            target_bundle_id=DOCK_BUNDLE_ID, pid=719, uid=os.getuid(),
            start_time="1000.0", cdhash="a" * 40, executable=DOCK_EXECUTABLE,
            signing_identifier=DOCK_BUNDLE_ID,
        )
        self.target_resolver.set_processes("com.apple.QuickTimePlayerX", [_proc("com.apple.QuickTimePlayerX", 6100, "qt-6100")])

        daemon = self._make_daemon()
        res = daemon.reconcile_once()
        # Dock Zero-Slot loaded cleanly and RegistryModuleReconciler NEVER touched com.macfoundry.dock-zero-slot.
        self.assertEqual(res["action"], "loaded")
        self.assertEqual(self.dock_backend.loads, [719])
        self.assertNotIn(BUILTIN_DOCK_MODULE_ID, res["registryModules"])
        self.assertEqual(res["registryModules"][qt_mid]["state"], "active")
        self.assertEqual(res["status"]["watchedDockPid"], 719)
        self.assertEqual(res["status"]["registryModules"][qt_mid]["instances"][0]["pid"], 6100)

        # LaunchAgent plist includes --modules-dir and defaults to ~/.local/share/MacFoundry/modules.
        default_plist = build_launchagent_plist(ServiceConfig(
            repo_root=REPO_ROOT, python_executable=Path(sys.executable),
            launch_agents_dir=self.root / "LA", log_dir=self.root / "Logs", state_dir=self.root / "State",
        ))
        self.assertIn("--modules-dir", default_plist["ProgramArguments"])
        idx = default_plist["ProgramArguments"].index("--modules-dir")
        self.assertEqual(default_plist["ProgramArguments"][idx + 1], str(DEFAULT_MODULES_DIR))
        self.assertEqual(default_plist["EnvironmentVariables"]["MF_MODULES_DIR"], str(DEFAULT_MODULES_DIR))

        # cli.py watch parser accepts --modules-dir and defaults to default_modules_dir().
        parser = ew_cli.build_parser()
        args_watch = parser.parse_args([
            "watch", "--module-id", "m", "--target", DOCK_BUNDLE_ID, "--module-path", str(self.dock_probe),
        ])
        built = ew_cli._build_daemon(args_watch, self.store)
        self.assertIsNotNone(built.registry_reconciler)
        self.assertEqual(built.registry_reconciler.modules_dir, DEFAULT_MODULES_DIR)

        # LaunchAgentManager.status() + EwctlController list-modules / module-status surface live instances.
        cfg = ServiceConfig(
            label="com.macfoundry.dock-watch.test",
            repo_root=REPO_ROOT,
            python_executable=Path(sys.executable),
            launch_agents_dir=self.root / "LA",
            log_dir=self.root / "Logs",
            state_dir=self.root / "State",
            store_path=self.store_path,
            policy_path=self.policy_path,
            modules_dir=self.modules_dir,
            module_path=self.dock_probe,
            dylib_path=self.dock_dylib,
        ).resolved()
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        cfg.status_path.write_text(self.status_path.read_text(encoding="utf-8"), encoding="utf-8")
        mgr = LaunchAgentManager(
            cfg,
            launchctl_fn=lambda a, timeout=10.0: (0, "state = running\npid = 9999\n", ""),
            plutil_fn=lambda p: (0, "OK", ""),
            uid_fn=lambda: os.getuid(),
        )
        ctrl = EwctlController(
            cfg, manager=mgr, platform_name="linux", uid_fn=os.getuid,
            modules_dir=self.modules_dir, observer_sessions=_FakeAppSessions(),
        )
        lm = ctrl.list_modules()
        qt_entry = next(m for m in lm["modules"] if m["id"] == qt_mid)
        self.assertEqual(qt_entry["runtimeState"], "active")
        self.assertEqual(qt_entry["instances"][0]["bundleId"], "com.apple.QuickTimePlayerX")
        self.assertEqual(qt_entry["instances"][0]["pid"], 6100)
        ms = ctrl.module_status(qt_mid)
        self.assertEqual(ms["runtimeState"]["state"], "active")
        self.assertEqual(ms["instances"][0]["pid"], 6100)

        # A Dock-only toggle must reach the admission check without stopping the shared watch.
        off = ctrl.toggle_module(BUILTIN_DOCK_MODULE_ID, enabled=False)
        self.assertTrue(off["unloadPending"])
        denied = daemon.reconcile_once()
        self.assertEqual(denied["action"], "unloaded_denied")
        self.assertEqual(self.dock_backend.unloads, [(719, "admission_denied:module_revoked")])
        self.assertEqual(denied["registryModules"][qt_mid]["state"], "active")
        self.assertEqual(daemon.reconcile_once()["action"], "denied")
        self.assertEqual(self.dock_backend.loads, [719])
        self.assertEqual(len(self.sdk_backend.handles), 1)

        # Dead residentDaemon PID fails closed in ModuleRegistry.
        daemon.shutdown(reason="done")
        state_file = self.registry.module_dir(qt_mid) / "state.json"
        st_raw = load_module_state(state_file, qt_mid)
        st_raw["residentDaemon"] = {"pid": 99999999, "updatedAtUTC": "2026-12-18T00:00:00Z"}
        st_raw["state"] = "active"
        st_raw["instances"] = [{"bundleId": "com.apple.QuickTimePlayerX", "pid": 6100, "state": "active"}]
        save_module_state(state_file, st_raw)
        offline = self.registry.module_status(qt_mid)
        self.assertEqual(offline["runtimeState"]["state"], "waiting_for_host")
        self.assertEqual(offline["instances"], [])


if __name__ == "__main__":
    unittest.main()
