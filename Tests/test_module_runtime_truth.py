"""Narrow regression tests for module admission and honest runtime reporting."""
import json
from pathlib import Path
import tempfile
import unittest
from ew_framework.admission import AdmissionStore, ValidationError
from ew_framework.ipc import ModuleIPCServer, default_ipc_socket_path, load_module_state, save_module_state
from ew_framework.registry import ModuleRegistry
from ew_framework.ewctl import format_human
from test_module_toolchain import _sample_manifest, _run_ewctl_json
import test_module_toolchain as toolchain


class ModuleRuntimeTruthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = AdmissionStore(self.root / "admission.json")
        self.store.env_enable()
        self.registry = ModuleRegistry(self.root / "modules", self.store, platform_name="linux")
        self.mid = "org.example.local-module"
        self.source = self.root / "source"
        self.source.mkdir()
        manifest = _sample_manifest(self.mid, targets=[{"bundleId": "com.apple.TextEdit", "minOsVersion": "14.0"},
                                                      {"bundleId": "com.apple.Preview", "minOsVersion": "14.0"}])
        (self.source / "module.json").write_text(json.dumps(manifest))
        dylib = self.source / manifest["entryDylib"]
        dylib.parent.mkdir()
        dylib.write_bytes(b"test-plugin")
        installed = self.registry.install_module(self.source)
        self.digest = installed["dylibSha256"]
        self.directory = self.registry.module_dir(self.mid)
        self.socket = default_ipc_socket_path(self.mid, self.directory)

    def approve(self):
        return self.registry.approve_module(self.mid, "com.apple.TextEdit", expected_sha256=self.digest)

    def test_target_choice_and_reviewed_digest_are_enforced(self):
        with self.assertRaisesRegex(ValidationError, "choose one"):
            self.registry.approve_module(self.mid)
        with self.assertRaisesRegex(ValidationError, "SHA-256 changed"):
            self.registry.approve_module(self.mid, "com.apple.TextEdit", expected_sha256="0" * 64)
        with self.assertRaisesRegex(ValidationError, "not declared"):
            self.registry.approve_module(self.mid, "com.example.Undeclared")
        self.approve()
        status = self.registry.module_status(self.mid)
        self.assertEqual(status["approvedTargets"], ["com.apple.TextEdit"])
        self.assertFalse(status["allTargetsApproved"])
        self.assertFalse(status["enabled"])
        self.registry.revoke_module(self.mid, "com.apple.TextEdit")
        self.assertFalse(self.registry.module_status(self.mid)["approved"])

    def test_offline_saved_active_is_not_a_live_runtime(self):
        self.approve()
        self.registry.toggle_module(self.mid, True)
        path = self.directory / "state.json"
        state = load_module_state(path, self.mid)
        state.update(state="active", activeHooks=9, metrics={"events": 88}, hostPid=999, targetBundleId="com.apple.TextEdit",
                     instances=[{"bundleId": "com.apple.TextEdit", "pid": 999, "processStart": "old", "approved": True,
                                 "state": "active", "activeHooks": 9, "configVersion": 1, "lastError": None}])
        save_module_state(path, state)
        status = self.registry.module_status(self.mid)
        self.assertTrue(status["enabled"])
        self.assertEqual(status["runtimeState"]["state"], "waiting_for_host")
        self.assertEqual(status["runtimeState"]["activeHooks"], 0)
        self.assertEqual(status["runtimeState"]["metrics"], {})
        self.assertFalse(status["runtimeState"]["ipcConnected"])
        self.assertNotIn("hostPid", status["runtimeState"])
        self.assertNotIn("targetBundleId", status["runtimeState"])
        self.assertEqual(status["instances"], [])
        self.assertIn("No live host", status["runtimeState"]["reason"])
        self.registry.toggle_module(self.mid, False)
        self.assertEqual(self.registry.list_modules()[0]["runtimeState"]["state"], "disabled")

    def test_live_identity_disconnect_and_revocation_order(self):
        self.approve()
        def handler(req):
            state = load_module_state(self.directory / "state.json", self.mid)
            if req["op"] == "toggle" and req["enabled"] is False:
                self.assertFalse(state["enabled"])
            return {"ok": True, "moduleId": self.mid, "state": "active" if state["enabled"] else "disabled",
                    "enabled": state["enabled"], "activeHooks": 3 if state["enabled"] else 0,
                    "targetBundleId": "com.apple.TextEdit", "hostPid": 123,
                    "instances": [{"bundleId": "com.apple.TextEdit", "pid": 123, "processStart": "unit-identity",
                                   "approved": True, "state": "active" if state["enabled"] else "disabled",
                                   "activeHooks": 3 if state["enabled"] else 0, "configVersion": 1, "lastError": None}]}
        with ModuleIPCServer(self.mid, self.socket, handler=handler):
            response = self.registry.toggle_module(self.mid, True)
            self.assertEqual(response["state"], "active")
            disk = load_module_state(self.directory / "state.json", self.mid)
            self.assertNotEqual(disk["state"], "active")
            status = self.registry.module_status(self.mid)
            self.assertEqual(status["runtimeState"]["hostPid"], 123)
            self.assertEqual(status["instances"][0]["pid"], 123)
            self.assertEqual(status["instances"][0]["processStart"], "unit-identity")
            human = format_human({"command": "module-status", **status})
            self.assertIn("com.apple.TextEdit: pid=123 processStart=unit-identity", human)
            self.registry.revoke_module(self.mid, "com.apple.TextEdit")
            self.assertEqual(self.registry.module_status(self.mid)["runtimeState"]["state"], "disabled")
        self.approve()
        self.registry.toggle_module(self.mid, True)
        self.assertEqual(self.registry.module_status(self.mid)["runtimeState"]["state"], "waiting_for_host")
        with ModuleIPCServer(self.mid, self.socket, handler=lambda req: {"ok": True, "moduleId": "other", "state": "active"}):
            self.assertEqual(self.registry.module_status(self.mid)["runtimeState"]["state"], "error")

    def test_host_rejection_reaches_cli_exit_and_error(self):
        helper = toolchain.ModuleToolchainOfflineLifecycleTests()
        factory, _, _ = helper._controller_factory(self.root / "cli", helper._make_fake_runner(), platform_name="linux")
        # A real local test socket tests transport/error handling, not native module execution.
        def reject(req):
            return {"ok": False, "moduleId": self.mid, "state": "error", "error": "SDK enable failed",
                    "activeHooks": 7, "imageMapped": True}
        def configured(args):
            ctrl = factory(args)
            ctrl.registry = self.registry
            return ctrl
        self.approve()
        with ModuleIPCServer(self.mid, self.socket, handler=reject):
            for args in (["toggle-module", self.mid, "--on"],
                         ["module-config", self.mid, "--set-json", '{"label":"changed"}'],
                         ["revoke", self.mid, "--target", "com.apple.TextEdit"]):
                rc, response, _ = _run_ewctl_json(args + ["--json"], controller_factory=configured)
                self.assertEqual(rc, 1, response)
                self.assertEqual(response["error"], "SDK enable failed")
                self.assertIn("ipcResponse", response)
                if response["command"] == "toggle-module":
                    self.assertEqual(response["runtimeState"]["activeHooks"], 7)
                    self.assertTrue(response["runtimeState"]["imageMapped"])
                    self.assertEqual(response["runtimeState"]["state"], "error")
                if response["command"] != "revoke":
                    self.assertEqual(response["deliveredVia"], "socket-rejected")
