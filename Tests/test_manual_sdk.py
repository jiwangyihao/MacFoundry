"""Contract tests for explicit SDK sessions. Fake RPC tests are not native App acceptance."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from ew_framework.admission import AdmissionStore, ValidationError
from ew_framework.manual_sdk import ManualSDKSession
from ew_framework.registry import ModuleRegistry
from test_module_toolchain import _sample_manifest


class BridgeRPC:
    def __init__(self, mid, identity):
        self.mid, self.identity = mid, identity
        self.enabled = False
        self.init_rc = self.unload_rc = self.disable_rc = self.configure_rc = 0
        self.load_calls = self.enable_calls = self.configure_calls = 0
        self.config = {}

    def load_and_init(self, path, target, challenge, capabilities):
        self.load_calls += 1
        return {"loaded": True, "initReturnCode": self.init_rc, "probeReturnCode": 0,
                "nativePid": self.identity["pid"], "runtimePid": self.identity["pid"],
                "nativeUid": self.identity["uid"], "executable": self.identity["executablePath"],
                "manifest": {"abiVersion": 1, "moduleId": self.mid},
                "probe": {"challenge": challenge, "modulePid": self.identity["pid"], "moduleId": self.mid}}

    def enable(self, value):
        self.enable_calls += 1
        self.config = json.loads(value)
        self.enabled = True
        return {"returnCode": 0}

    def configure(self, value):
        self.configure_calls += 1
        if not self.configure_rc: self.config = json.loads(value)
        return {"returnCode": self.configure_rc}

    def status(self):
        return {"returnCode": 0, "data": {"state": "enabled" if self.enabled else "disabled",
                "activeHooks": 3 if self.enabled else 0, "metrics": {"label": self.config.get("label")}}}

    def disable(self):
        if not self.disable_rc: self.enabled = False
        return {"returnCode": self.disable_rc}

    def unload(self):
        if self.unload_rc:
            return {"uninstalled": False, "unloadReturnCode": self.unload_rc, "dlcloseAttempted": False}
        return {"uninstalled": True, "unloadReturnCode": 0, "dlcloseAttempted": True,
                "dlcloseReturn": 0, "stillResidentAfterDlclose": False}


class ManualSDKContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.mid = "com.macfoundry.test-window-module"
        self.target = "com.apple.TextEdit"
        self.store = AdmissionStore(self.root / "admission.json")
        self.store.env_enable()
        self.registry = ModuleRegistry(self.root / "modules", self.store, platform_name="linux")
        source = self.root / "source"
        source.mkdir()
        manifest = _sample_manifest(self.mid)
        (source / "module.json").write_text(json.dumps(manifest))
        binary = source / manifest["entryDylib"]
        binary.parent.mkdir()
        binary.write_bytes(b"unit-image")
        result = self.registry.install_module(source)
        self.digest = result["dylibSha256"]
        self.registry.approve_module(self.mid, self.target, expected_sha256=self.digest)
        self.identity = {"bundleId": self.target, "pid": 1234, "processStart": "unit-start",
                         "uid": os.getuid(), "executablePath": "/System/Applications/TextEdit.app/Contents/MacOS/TextEdit"}
        self.current = dict(self.identity)
        self.rpc = BridgeRPC(self.mid, self.identity)
        self.registry.stage_module = Mock(return_value={"stagedPath": str(binary), "stagedSha256": self.digest, "reused": True})
        self.session = ManualSDKSession(self.registry, self.mid, self.target, self.identity, self.rpc,
                                        identity_reader=lambda *_: self.current)

    def test_confirmed_lifecycle_and_hot_configuration(self):
        started = self.session.handle({"op": "toggle", "enabled": True})
        self.assertTrue(started["ok"], started)
        self.assertEqual(started["state"], "active")
        self.assertEqual(started["instances"][0]["processStart"], "unit-start")
        self.registry.stage_module.assert_called_once_with(self.mid, self.target, expected_sha256=self.digest)
        configured = self.session.handle({"op": "configure", "config": {"label": "updated"}})
        self.assertTrue(configured["ok"], configured)
        self.assertEqual(configured["metrics"]["label"], "updated")
        self.assertEqual(configured["configVersion"], 2)
        stopped = self.session.handle({"op": "toggle", "enabled": False})
        self.assertTrue(stopped["ok"], stopped)
        self.assertFalse(stopped["imageMapped"])
        self.assertEqual(stopped["state"], "disabled")
        self.assertTrue(self.session.stop.is_set())

    def test_init_nack_is_not_success_or_adopted_lifecycle(self):
        self.rpc.init_rc = -5
        result = self.session.handle({"op": "toggle", "enabled": True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "error")
        self.assertIn('-5', result["error"])
        self.assertEqual(self.rpc.enable_calls, 0)
        self.assertTrue(result["imageMapped"])
        self.assertFalse(self.session.stop.is_set())

    def test_unload_nack_retains_real_control_and_status(self):
        self.assertTrue(self.session.handle({"op": "toggle", "enabled": True})["ok"])
        self.rpc.unload_rc = -3
        nack = self.session.handle({"op": "toggle", "enabled": False})
        self.assertFalse(nack["ok"])
        self.assertTrue(nack["imageMapped"])
        self.assertFalse(self.session.stop.is_set())
        self.assertIn('dlcloseAttempted', nack["error"])
        status = self.session.handle({"op": "status"})
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["instances"][0]["pid"], 1234)
        self.rpc.unload_rc = 0
        retry = self.session.handle({"op": "toggle", "enabled": False})
        self.assertTrue(retry["ok"], retry)
        self.assertFalse(retry["imageMapped"])

    def test_pid_reuse_or_app_exit_never_reattaches(self):
        self.assertTrue(self.session.handle({"op": "toggle", "enabled": True})["ok"])
        self.current = dict(self.identity, processStart="new-process")
        changed = self.session.handle({"op": "status"})
        self.assertEqual(changed["state"], "disconnected")
        self.assertIsNone(changed["instances"][0]["pid"])
        self.assertEqual(self.rpc.load_calls, 1)
        self.assertTrue(self.session.stop.is_set())

    def test_revoke_digest_change_and_unknown_config_refuse_execution(self):
        self.registry.revoke_module(self.mid, self.target)
        denied = self.session.handle({"op": "toggle", "enabled": True})
        self.assertFalse(denied["ok"])
        self.assertEqual(self.rpc.load_calls, 0)
        self.registry.approve_module(self.mid, self.target, expected_sha256=self.digest)
        self.assertTrue(self.session.handle({"op": "toggle", "enabled": True})["ok"])
        invalid = self.session.handle({"op": "configure", "config": {"unexpected": True}})
        self.assertFalse(invalid["ok"])
        self.assertEqual(self.rpc.configure_calls, 0)

    def test_registered_staging_requires_specific_approval_and_same_sha(self):
        # Test the real registry gate separately from the RPC contract fixture.
        del self.registry.stage_module
        # This is the registry gate contract, not a native signed-library test.
        self.registry._verify_dylib_codesign = Mock(return_value={"checked": True, "verified": True})
        home = self.root / "home"
        (home / "Library/Containers/com.apple.TextEdit/Data").mkdir(parents=True)
        result = self.registry.stage_module(self.mid, self.target, self.digest, home_dir=home)
        self.assertEqual(result["sourceSha256"], result["stagedSha256"])
        self.assertFalse(result["loaded"])
        self.assertFalse(self.registry.module_status(self.mid)["enabled"])
        with self.assertRaises(ValidationError):
            self.registry.stage_module(self.mid, "com.apple.Preview", self.digest, home_dir=home)
        with self.assertRaises(ValidationError):
            self.registry.stage_module(self.mid, self.target, "0" * 64, home_dir=home)
        self.store.env_disable()
        with self.assertRaises(ValidationError):
            self.registry.stage_module(self.mid, self.target, self.digest, home_dir=home)
