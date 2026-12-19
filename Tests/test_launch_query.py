"""Offline launchctl query and stop evidence; no system service or PID probes."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

RUNTIME = Path(__file__).resolve().parents[1] / "Runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

from ew_framework.launchagent import LaunchAgentManager, ServiceConfig, parse_launchctl_print


LABEL = "com.example.watch"
TARGET = f"gui/501/{LABEL}"
PRINT = call(["print", TARGET])
BOOTOUT = call(["bootout", TARGET])
RUNNING = (0, "state = running\npid = 4242\n", "")
MISSING = (113, "", f'Bad request.\nCould not find service "{LABEL}" in domain for user gui: 501\n')
OK = (0, "", "")


class LaunchQueryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = ServiceConfig(label=LABEL, repo_root=root, python_executable=Path(sys.executable),
                                 launch_agents_dir=root / "Agents", state_dir=root / "State",
                                 log_dir=root / "Logs", modules_dir=root / "Modules").resolved()

    def manager(self, *replies):
        self.launchctl = Mock(side_effect=replies)
        self.pid_alive = Mock(return_value=False)
        return LaunchAgentManager(self.cfg, launchctl_fn=self.launchctl, pid_alive_fn=self.pid_alive,
                                  caches_fn=lambda: [], uid_fn=lambda: 501)

    def assert_unconfirmed(self, result, reason):
        self.assertIs(result["stopped"], False, result)
        self.assertIs(result["processExited"], False)
        self.assertIs(result["absenceConfirmed"], False)
        self.assertNotEqual(result["exitCode"], 0)
        self.assertIn(reason, result["error"])

    def test_loaded_record_uses_service_fields_not_nested_coalition(self):
        output = (f"{TARGET} = {{\n\tstate = running\n\tpid = 4242\n\tlast exit code = 7\n"
                  "\tresource coalition = {\n\t\tstate = active\n\t\tpid = 89\n\t}\n}\n")
        parsed = parse_launchctl_print(0, output, "", service_target=TARGET)
        self.assertIs(parsed["loaded"], True)
        self.assertEqual((parsed["state"], parsed["pid"], parsed["lastExitCode"]), ("running", 4242, 7))
        self.assertIsNone(parsed["rawError"])

    def test_only_explicit_missing_service_is_unloaded(self):
        for reply in (MISSING, (113, "", "Could not find service"), (113, MISSING[2], "")):
            with self.subTest(reply=reply):
                status = self.manager(reply).status()
                self.assertIs(status["launchctl"]["loaded"], False)
                self.assertEqual(status["launchctl"]["state"], "unloaded")
                self.assertIsNone(status["launchctl"]["pid"])
                self.launchctl.assert_called_once_with(["print", TARGET])

    def test_unknown_before_or_after_bootout_never_confirms_exit(self):
        cases = (
            ((1, "", "Operation not permitted"), "Operation not permitted"),
            ((113, "", "Permission denied"), "Permission denied"),
            ((113, "", "Could not find domain for user gui: 501"), "domain"),
            ((113, "", "not found"), "not found"),
            ((113, "", ""), "113"),
            ((3, "", MISSING[2]), "Could not find service"),
            ((113, "", MISSING[2].replace(LABEL, LABEL + ".other")), LABEL + ".other"),
            ((113, "", MISSING[2].replace("501", "502")), "502"),
            ((113, "", MISSING[2] + "Permission denied"), "Permission denied"),
            ((113, RUNNING[1], MISSING[2]), "Could not find service"),
            ((0, RUNNING[1], "transport failed"), "transport failed"),
            ((0, "", ""), "Invalid"),
            ((0, "unrecognized response", ""), "Invalid"),
            ((0, "state = unknown", ""), "state"),
            ((0, f"{TARGET} = {{\n{RUNNING[1]}", ""), "incomplete"),
            ((0, f"{TARGET}.other = {{\n{RUNNING[1]}}}", ""), "target"),
            (PermissionError("print denied"), "print denied"),
            (subprocess.TimeoutExpired(["launchctl", "print"], 1), "timed out"),
        )
        for reply, reason in cases:
            with self.subTest(reply=reply, phase="before"):
                result = self.manager(reply).stop(wait_stop=0)
                self.assert_unconfirmed(result, reason)
                self.assertIsNone(result["wasLoaded"])
                self.assertIs(result["bootoutCalled"], False)
                self.assertIsNone(result["bootoutExitCode"])
                self.assertEqual(self.launchctl.call_args_list, [PRINT])
            with self.subTest(reply=reply, phase="after"):
                result = self.manager(RUNNING, OK, reply).stop(wait_stop=0)
                self.assert_unconfirmed(result, reason)
                self.assertIs(result["wasLoaded"], True)
                self.assertIs(result["bootoutCalled"], True)
                self.assertEqual(result["bootoutExitCode"], 0)
                self.assertEqual(self.launchctl.call_args_list, [PRINT, BOOTOUT, PRINT])

    def test_invalid_or_missing_running_pid_cannot_skip_exit_check(self):
        for field in ("", "pid = ", "pid = unknown", "pid = 0", "pid = -2", "pid = 1.5",
                      "pid = 2147483648", "pid = 4242\npid = 9999"):
            with self.subTest(field=field):
                bad = (0, "state = running\n" + field, "")
                result = self.manager(bad).stop(wait_stop=0)
                self.assert_unconfirmed(result, "pid")
                self.assertIsNone(result["previousPid"])
                self.assertFalse(result["bootoutCalled"])
                self.pid_alive.assert_not_called()
                self.assert_unconfirmed(self.manager(RUNNING, OK, bad).stop(wait_stop=0), "pid")

    def test_read_only_status_and_stop_do_not_infer_absence_from_files(self):
        self.cfg.launch_agents_dir.mkdir()
        self.cfg.plist_path.write_bytes(b"installed")
        self.cfg.state_dir.mkdir()
        snapshot = b'{"loaded":true,"writerIdentity":{"pid":4242}}'
        self.cfg.status_path.write_bytes(snapshot)
        for reply, reason in (((113, "", "not found"), "not found"),
                              (TimeoutError("query timed out"), "timed out"),
                              ((0, "state = running\npid = invalid", ""), "pid")):
            with self.subTest(reply=reply), patch("ew_framework.launchagent.process_identity") as identity:
                manager = self.manager(reply, reply)
                status = manager.status()
                self.assertIsNone(status["launchctl"]["loaded"])
                self.assertEqual(status["launchctl"]["state"], "unknown")
                self.assertIn(reason, status["launchctl"]["rawError"])
                self.assertIsNone(status["daemon"]["watchIdentity"])
                self.assertFalse(status["daemon"]["windowStreamReady"])
                identity.assert_not_called()
                self.assert_unconfirmed(manager.stop(wait_stop=0), reason)
                self.assertEqual(self.launchctl.call_args_list, [PRINT, PRINT])
        self.assertEqual(self.cfg.status_path.read_bytes(), snapshot)
        self.assertEqual(self.cfg.plist_path.read_bytes(), b"installed")
        self.assertFalse(self.cfg.store_path.exists())
        self.assertFalse(self.cfg.policy_path.exists())

    def test_bootout_failure_preserves_real_result_even_if_absent(self):
        self.cfg.launch_agents_dir.mkdir()
        self.cfg.plist_path.touch()
        for before in (RUNNING, MISSING):
            for failure, code, reason in (((5, "", "I/O failure"), 5, "I/O failure"),
                                          (MISSING, 113, "Could not find service"),
                                          (TimeoutError("bootout timed out"), None, "timed out")):
                with self.subTest(before=before, failure=failure):
                    result = self.manager(before, failure, MISSING).stop(wait_stop=0)
                    self.assert_unconfirmed(result, reason)
                    self.assertIs(result["bootoutCalled"], True)
                    self.assertEqual(result["bootoutExitCode"], code)
                    self.assertIn(reason, result["bootoutOutput"])

    def test_absence_must_be_accompanied_by_previous_pid_exit(self):
        for alive in (True, None, PermissionError("pid check denied")):
            with self.subTest(alive=alive):
                manager = self.manager(RUNNING, OK, MISSING)
                self.pid_alive.side_effect = [alive]
                self.assert_unconfirmed(manager.stop(wait_stop=0), "4242")
                self.pid_alive.assert_called_once_with(4242)
        replaced = (0, "state = running\npid = 4243", "")
        self.assert_unconfirmed(self.manager(RUNNING, OK, replaced).stop(wait_stop=0), "4243")

    def test_stop_without_plist_and_repeat_require_explicit_evidence(self):
        manager = self.manager(RUNNING, OK, MISSING, MISSING)
        stopped = manager.stop(wait_stop=0)
        self.assertIs(stopped["wasLoaded"], True)
        self.assertIs(stopped["bootoutCalled"], True)
        self.assertEqual(stopped["bootoutExitCode"], 0)
        self.assertEqual(stopped["previousPid"], 4242)
        self.pid_alive.assert_called_once_with(4242)
        repeat = manager.stop(wait_stop=0)
        self.assertIs(repeat["wasLoaded"], False)
        self.assertIs(repeat["bootoutCalled"], False)
        self.assertIsNone(repeat["bootoutExitCode"])
        for result in (stopped, repeat):
            self.assertIs(result["absenceConfirmed"], True)
            self.assertIs(result["stopped"], True)
            self.assertIs(result["processExited"], True)
            self.assertEqual(result["exitCode"], 0)
            self.assertIsNone(result["error"])
        self.assertEqual(self.launchctl.call_args_list, [PRINT, BOOTOUT, PRINT, PRINT])

    def test_idle_loaded_service_needs_bootout_and_confirmation_without_pid(self):
        idle = (0, "state = not running\nlast exit code = (never exited)", "")
        result = self.manager(idle, OK, MISSING).stop(wait_stop=0)
        self.assertTrue(result["wasLoaded"])
        self.assertTrue(result["stopped"])
        self.assertEqual(self.launchctl.call_args_list, [PRINT, BOOTOUT, PRINT])
        self.pid_alive.assert_not_called()

    def test_sigtermed_and_removing_states_poll_until_absence(self):
        for transient in (
            (0, "state = SIGTERMed\npid = 4242\nlast exit code = (never exited)\n", ""),
            (0, "state = SIGKILLed\npid = 4242\n", ""),
            (0, "state = removing\n", ""),
        ):
            with self.subTest(transient=transient[1].strip()):
                manager = self.manager(RUNNING, OK, transient, MISSING)
                with patch("ew_framework.launchagent.time.sleep"):
                    result = manager.stop(wait_stop=1)
                self.assertIs(result["stopped"], True, result)
                self.assertEqual(result["exitCode"], 0)
                self.assertEqual(self.launchctl.call_args_list, [PRINT, BOOTOUT, PRINT, PRINT])
                self.pid_alive.assert_called_once_with(4242)

    def test_sigtermed_without_pid_remains_unconfirmed(self):
        for state in ("SIGTERMed", "SIGKILLed"):
            with self.subTest(state=state):
                bad = (0, f"state = {state}\n", "")
                self.assert_unconfirmed(self.manager(RUNNING, OK, bad).stop(wait_stop=0), "pid")


if __name__ == "__main__":
    unittest.main()
