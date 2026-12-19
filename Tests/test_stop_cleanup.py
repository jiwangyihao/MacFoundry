"""Offline stop receipts and preservation of LaunchAgent cleanup evidence."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

RUNTIME_DIR = Path(__file__).resolve().parents[1] / "Runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from ew_framework.admission import AdmissionStore
from ew_framework.ewctl import EwctlController, run_ewctl
from ew_framework.launchagent import LaunchAgentManager, ServiceConfig


def bootout(**changes):
    return dict({"stopped": True, "exitCode": 0, "processExited": True, "wasLoaded": True,
                 "bootoutCalled": True, "bootoutExitCode": 0, "fridaCacheLeftovers": []}, **changes)


def absent(**changes):
    return dict(bootout(wasLoaded=False, bootoutCalled=False, bootoutExitCode=None,
                        absenceConfirmed=True), **changes)


class StopCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = cfg = ServiceConfig(
            repo_root=root, python_executable=Path(sys.executable), launch_agents_dir=root / "agents",
            log_dir=root / "logs", state_dir=root / "state", modules_dir=root / "modules",
        ).resolved()
        self.files = {
            cfg.plist_path: b"<plist><dict/></plist>\n",
            cfg.status_path: b'{"lastAction":"loaded"}\n',
            cfg.events_path: b'{"event":"loaded"}\n{"event":"stop_requested"}\n',
            cfg.stdout_log: b"stdout\x00\xff\n",
            cfg.stderr_log: b"stderr\r\n",
        }
        for path, data in self.files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        AdmissionStore(cfg.store_path).env_disable(note="fixture")
        self.launchctl = Mock(side_effect=AssertionError("unexpected launchctl"))
        self.preflight = Mock(return_value={"host": {"pid": 719}})
        self.health = Mock(return_value={"responsive": True, "axTrusted": True, "axError": 0})
        self.kill = Mock(return_value=0)
        self.mgr = LaunchAgentManager(
            cfg, launchctl_fn=self.launchctl, preflight_fn=self.preflight, health_fn=self.health,
            dock_kill_fn=self.kill, pid_alive_fn=lambda pid: False, caches_fn=lambda: [], uid_fn=lambda: 501,
        )
        sessions = Mock()
        sessions.stop.return_value = {"stopped": True}
        self.ctrl = EwctlController(cfg, manager=self.mgr, observer_sessions=sessions, uid_fn=lambda: 501)

    def assert_files(self, removed=()):
        for path, original in self.files.items():
            if path in removed:
                self.assertFalse(path.exists(), path)
            else:
                self.assertEqual(path.read_bytes(), original, path)

    def assert_blocked(self, result, command, purge=False):
        steps = {s["step"]: s for s in result["steps"]}
        self.assertNotEqual(result["exitCode"], 0)
        self.assertIs(result["plistRemoved"], False)
        self.assertIs(steps["remove_plist"]["skipped"], True)
        if command == "rollback":
            self.assertIs(result["rolledBack"], False)
            self.assertNotIn("rolledBackAtUTC", result)
            self.assertIs(result["dockRecoveryAttempted"], False)
            self.assertIs(steps["dock_health_check"]["skipped"], True)
            self.assertIs(steps["bounded_dock_recovery"]["skipped"], True)
            self.preflight.assert_not_called()
            self.health.assert_not_called()
            self.kill.assert_not_called()
        else:
            self.assertIs(result["uninstalled"], False)
            self.assertEqual(result["purgedRuntimeFiles"], [])
            if purge:
                self.assertIs(steps["purge_state"]["skipped"], True)
        self.assert_files()
        return steps

    def test_unconfirmed_stop_blocks_rollback_and_both_uninstall_modes(self):
        failures = [
            PermissionError("print denied"), subprocess.TimeoutExpired("launchctl", 1),
            RuntimeError("stop failed"), None, "unknown", {}, {"stopped": True},
            {"stopped": False, "processExited": False, "exitCode": 5, "error": "domain unavailable"},
            bootout(stopped=False), bootout(stopped=1), bootout(exitCode=1), bootout(exitCode=False),
            bootout(processExited=False), bootout(processExited=1), bootout(error="permission denied"),
            bootout(bootoutExitCode=5, bootoutOutput="bootout refused"), bootout(bootoutExitCode=False),
            bootout(bootoutExitCode=None), bootout(bootoutCalled=1), bootout(bootoutCalled=False),
            bootout(fridaCacheLeftovers=["cache"]), bootout(fridaCacheLeftovers=None),
            absent(),  # A plist exists, so this receipt is inconsistent with the actual files.
        ]
        for field in ("stopped", "processExited", "exitCode", "bootoutCalled", "bootoutExitCode", "fridaCacheLeftovers"):
            incomplete = bootout()
            del incomplete[field]
            failures.append(incomplete)
        for failure in failures:
            behavior = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
            for command, purge in (("rollback", False), ("uninstall", False), ("uninstall", True)):
                with self.subTest(failure=failure, command=command, purge=purge), patch.object(self.mgr, "stop", **behavior):
                    result = self.mgr.rollback() if command == "rollback" else self.mgr.uninstall(purge_state=purge)
                    steps = self.assert_blocked(result, command, purge)
                    self.assertIs(steps["stop_daemon"]["ok"], False)
                    if command == "rollback":
                        self.assertIs(result["daemonExited"], False)
                    stop = steps["stop_daemon"]["result"] if command == "rollback" else result["stop"]
                    self.assertIs(stop["stopped"], False)
                    self.assertIs(stop["processExited"], False)
                    self.assertNotEqual(stop["exitCode"], 0)
                    self.assertTrue(stop["error"])
                    if isinstance(failure, Exception):
                        self.assertIn(str(failure), stop["error"])
                    if isinstance(failure, dict) and failure.get("error"):
                        self.assertEqual(stop["error"], failure["error"])
                    if isinstance(failure, dict) and "bootoutExitCode" in failure:
                        self.assertEqual(stop["bootoutExitCode"], failure["bootoutExitCode"])

    def test_missing_plist_alone_does_not_confirm_absence(self):
        self.cfg.plist_path.unlink()
        failures = [absent(bootoutExitCode=0), absent(wasLoaded=True), absent(previousPid=42),
                    absent(absenceConfirmed=False), absent(absenceConfirmed=1), absent(error="print denied")]
        for field in ("bootoutCalled", "bootoutExitCode", "wasLoaded", "absenceConfirmed"):
            incomplete = absent()
            del incomplete[field]
            failures.append(incomplete)
        for receipt in failures:
            with self.subTest(receipt=receipt), patch.object(self.mgr, "stop", return_value=receipt):
                result = self.ctrl.uninstall(purge_state=True)
                self.assertIs(result["uninstalled"], False)
                self.assertNotEqual(result["exitCode"], 0)
                self.assertEqual(result["purgedRuntimeFiles"], [])
                self.assert_files([self.cfg.plist_path])

    def test_ewctl_preserves_stop_exception_in_json_and_exit_status(self):
        for cmd in ("rollback", "uninstall"):
            args = [cmd, "--json"] + (["--purge-state"] if cmd == "uninstall" else [])
            out = io.StringIO()
            with patch.object(self.mgr, "stop", side_effect=OSError("print unavailable")), redirect_stdout(out):
                rc = run_ewctl(args, controller_factory=lambda args: self.ctrl)
            result = json.loads(out.getvalue())
            self.assertEqual(rc, result["exitCode"])
            steps = self.assert_blocked(result, cmd, purge=True)
            self.assertIn("print unavailable", steps["stop_daemon"]["error"])

    def test_ewctl_rejects_false_success_from_nested_receipt(self):
        self.cfg.plist_path.unlink()
        for stop in (absent(bootoutExitCode=0), absent(absenceConfirmed=False), bootout(bootoutCalled=None)):
            with self.subTest(stop=stop), patch.object(self.mgr, "stop", return_value=stop), \
                    patch.object(self.mgr, "rollback", return_value=dict(
                        rolledBack=True, envOptInAfter=False, daemonExited=True, plistRemoved=True, exitCode=0,
                        steps=[dict(step="stop_daemon", ok=True, result=stop)])), \
                    patch.object(self.mgr, "uninstall", return_value=dict(
                        uninstalled=True, plistRemoved=True, exitCode=0, stop=stop)):
                for method, flag in ((self.ctrl.disable, "disabled"), (self.ctrl.rollback, "rolledBack"),
                                     (self.ctrl.uninstall, "uninstalled")):
                    result = method()
                    self.assertIs(result[flag], False)
                    self.assertNotEqual(result["exitCode"], 0)
                self.assert_files([self.cfg.plist_path])

    def test_gate_failure_blocks_cleanup_even_after_confirmed_stop(self):
        for outcome in (PermissionError("gate denied"), {"env_opt_in": False, "corrupt": True},
                        {"env_opt_in": False, "error": "gate failed"}, {"env_opt_in": True}):
            behavior = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
            with self.subTest(outcome=outcome), patch.object(AdmissionStore, "env_disable", **behavior), \
                    patch.object(self.mgr, "stop", return_value=bootout()):
                for cmd, result in (("rollback", self.ctrl.rollback()), ("uninstall", self.ctrl.uninstall(purge_state=True))):
                    steps = self.assert_blocked(result, cmd, purge=True)
                    self.assertIs(steps["env_disable"]["ok"], False)
                    self.assertTrue(steps["env_disable"]["error"])
                    self.assertIs(steps["stop_daemon"]["ok"], True)

    def test_plist_unlink_failure_skips_recovery_and_purge(self):
        with patch.object(self.mgr, "stop", return_value=bootout()), \
                patch.object(Path, "unlink", side_effect=PermissionError("plist denied")):
            rollback = self.mgr.rollback()
            uninstall = self.mgr.uninstall(purge_state=True)
        for result, skipped in ((rollback, "dock_health_check"), (uninstall, "purge_state")):
            steps = {s["step"]: s for s in result["steps"]}
            self.assertNotEqual(result["exitCode"], 0)
            self.assertIn("plist denied", steps["remove_plist"]["error"])
            self.assertIs(steps[skipped]["skipped"], True)
        self.preflight.assert_not_called()
        self.kill.assert_not_called()
        self.assert_files()

    def test_failed_purge_restores_already_removed_files_and_stops(self):
        unlink = Path.unlink
        attempted = []

        def deny_stdout(path):
            attempted.append(path)
            if path == self.cfg.stdout_log:
                raise PermissionError("stdout denied")
            unlink(path)

        with patch.object(self.mgr, "stop", return_value=bootout()), patch.object(Path, "unlink", deny_stdout):
            result = self.mgr.uninstall(purge_state=True)
        self.assertNotEqual(result["exitCode"], 0)
        self.assertIs(result["plistRemoved"], False)
        self.assertEqual(result["purgedRuntimeFiles"], [])
        self.assertIn("stdout denied", result["steps"][-1]["error"])
        self.assertNotIn(self.cfg.stderr_log, attempted)
        self.assert_files()

    def test_dock_failures_restore_plist_and_report_actual_failed_step(self):
        with patch.object(self.mgr, "stop", return_value=bootout()):
            self.health.side_effect = RuntimeError("health unavailable")
            result = self.mgr.rollback()
            self.assertIs(result["rolledBack"], False)
            self.assertIn("health unavailable", result["steps"][-2]["error"])
            self.assertIs(result["steps"][-1]["skipped"], True)
            self.kill.assert_not_called()
            self.assert_files()
            self.health.side_effect = None
            self.health.return_value = {"responsive": False, "axTrusted": True, "axError": -25204}
            self.kill.return_value = 9
            result = self.mgr.rollback()
            self.assertIs(result["rolledBack"], False)
            self.assertEqual(result["dockRecovery"]["killExitCode"], 9)
            self.assertEqual(result["steps"][-1]["step"], "bounded_dock_recovery")
            self.assertIs(result["steps"][-1]["ok"], False)
            self.assert_files()

    def test_confirmed_rollback_then_already_absent_preserves_runtime_files(self):
        with patch.object(self.mgr, "stop", side_effect=[bootout(), absent()]):
            for _ in range(2):
                result = self.ctrl.rollback()
                self.assertIs(result["rolledBack"], True, result)
                self.assertEqual(result["exitCode"], 0)
                self.assertIs(result["plistRemoved"], True)
                self.assert_files([self.cfg.plist_path])
        self.kill.assert_not_called()

    def test_uninstall_purge_is_opt_in_and_repeatable_after_confirmed_absence(self):
        ledger = self.cfg.store_path.read_bytes()
        with patch.object(self.mgr, "stop", side_effect=[bootout(), absent(), absent()]):
            result = self.mgr.uninstall(purge_state=False)
            self.assertIs(result["uninstalled"], True, result)
            self.assertEqual(result["purgedRuntimeFiles"], [])
            self.assert_files([self.cfg.plist_path])
            for expected in ([str(path) for path in self.files if path != self.cfg.plist_path], []):
                result = self.mgr.uninstall(purge_state=True)
                self.assertIs(result["uninstalled"], True, result)
                self.assertEqual(result["exitCode"], 0)
                self.assertEqual(result["purgedRuntimeFiles"], expected)
                self.assert_files(self.files)
                self.assertEqual(self.cfg.store_path.read_bytes(), ledger)

    def test_actual_bootout_exit_code_controls_purge(self):
        for rc in (7, 0):
            self.launchctl.side_effect = [
                (0, "state = running\npid = 4242\n", ""),
                (rc, "", "bootout denied" if rc else ""),
                (113, "", f'Could not find service "{self.cfg.label}" in domain for user gui: 501'),
            ]
            result = self.ctrl.uninstall(wait_stop=0, purge_state=True)
            self.assertIs(result["stop"]["bootoutCalled"], True)
            self.assertEqual(result["stop"]["bootoutExitCode"], rc)
            self.assertIs(result["uninstalled"], rc == 0, result)
            self.assert_files(() if rc else self.files)
