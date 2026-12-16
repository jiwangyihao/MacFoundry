"""Regression coverage for actual P0 policy scope and stale/native Dock status."""
import sys
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Runtime"))
from ew_framework.ewctl import EwctlController
from ew_framework.policy import DEFAULT_PROTECTED_BUNDLE_IDS, ZeroSlotPolicyStore


class ProductionDockPolicyTests(unittest.TestCase):
    def test_pinned_running_mode_retains_explicit_protections(self):
        with tempfile.TemporaryDirectory() as directory:
            policy = ZeroSlotPolicyStore(Path(directory) / "policy.json")
            policy.update(mode="all_running", protect_defaults=True,
                          add_exclude=["com.example.Keep"])
            self.assertTrue(policy.evaluate_bundle("com.macfoundry.p0.fixture", "hide").allow_hide)
            self.assertFalse(policy.evaluate_bundle("com.example.Keep", "hide").allow_hide)
            for bundle in DEFAULT_PROTECTED_BUNDLE_IDS:
                self.assertEqual(policy.evaluate_bundle(bundle, "hide").code, "protected_default")
            for decision in ("show", "unknown"):
                self.assertFalse(policy.evaluate_bundle("com.macfoundry.p0.fixture", decision).allow_hide)

    def service(self):
        return {"launchctl": {"loaded": True, "pid": 58122, "state": "running"},
                "admission": {"env_opt_in": True}, "policy": {"hide_debounce_ms": 250},
                "daemon": {"loaded": True, "watchedDockPid": 22559, "hiddenBundles": [],
                           "windowStreamReady": True,
                           "nativeStatusPid": 22559, "nativeStatusAgeMs": 20,
                           "nativeStatusError": None,
                           "nativeStatus": {"state": "enabled", "activeHooks": 1, "faultCount": 0}}}

    def test_current_native_pid_replaces_old_builtin_metrics(self):
        controller = object.__new__(EwctlController)
        old = {"enabled": True, "metrics": {"watchedDockPid": 29441, "hiddenBundles": ["com.example.Old"]}}
        current, active = controller._build_dock_runtime_details(self.service(), old)
        self.assertTrue(active)
        self.assertEqual(current["watchedDockPid"], 22559)
        self.assertEqual(current["metrics"]["watchedDockPid"], 22559)
        self.assertEqual(current["metrics"]["hiddenBundles"], [])
        self.assertEqual(old["metrics"]["watchedDockPid"], 29441)

    def test_daemon_loaded_does_not_fabricate_native_activation(self):
        controller = object.__new__(EwctlController)
        for patch in ({"nativeStatusPid": 29441}, {"nativeStatusAgeMs": 6000},
                      {"nativeStatusError": "RPC disconnected"},
                      {"nativeStatus": {"state": "disabled", "activeHooks": 0}}):
            service = self.service()
            service["daemon"].update(patch)
            with self.subTest(patch=patch):
                current, active = controller._build_dock_runtime_details(service, {"enabled": True})
                self.assertFalse(active)
                self.assertEqual(current["activeHooks"], 0)

    def test_real_native_hook_does_not_replace_the_first_window_stream(self):
        controller=object.__new__(EwctlController)
        service=self.service();service['daemon']['windowStreamReady']=False
        current,active=controller._build_dock_runtime_details(service,{'enabled':True})
        self.assertFalse(active)
        self.assertTrue(current['enabled'])
        self.assertEqual(current['activeHooks'],1)


if __name__ == "__main__":
    unittest.main()
