"""Offline launchctl query and stop evidence; no system service or PID probes."""
from pathlib import Path
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch
import json
from datetime import datetime, timedelta, timezone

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


class WatchReadinessTests(unittest.TestCase):
    @staticmethod
    def transaction():
        previous_path = sys.path[:]
        previous_bytecode = sys.dont_write_bytecode
        try:
            sys.path.insert(0, str(RUNTIME.parent / 'Scripts'))
            import replace_manager
            return replace_manager
        finally:
            sys.path[:] = previous_path
            sys.dont_write_bytecode = previous_bytecode

    def test_completed_reconcile_is_not_necessarily_ready(self):
        watch_ready = self.transaction().watch_ready

        ready = dict(counters={'reconcileCycles': 1}, loaded=True, lastError=None,
                     observer={'alive': True}, circuitBreaker={'open': False}, lastAction='loaded')
        for action in ('loaded', 'reloaded', 'already_loaded'):
            with self.subTest(action=action):
                self.assertTrue(watch_ready(dict(ready, lastAction=action)))
        for changes in (dict(lastAction='load_failed', loaded=False, lastError='missing session'),
                        dict(lastAction='backoff_wait'), dict(lastAction='load_failed'),
                        dict(lastError='previous failure'), dict(loaded=False), dict(observer={'alive': False}),
                        dict(circuitBreaker={'open': True}), dict(circuitBreaker={}), dict(counters={'reconcileCycles': 0})):
            with self.subTest(changes=changes):
                self.assertFalse(watch_ready({**ready, **changes}))

    def test_restore_matches_only_original_degradation_not_counters(self):
        txn = self.transaction()
        failed = dict(loaded=False, lastAction='circuit_open', lastError='missing session.json',
                      observer={'alive': False, 'lastError': None}, circuitBreaker={'open': True},
                      nativeStatusError=None, counters={'reconcileCycles': 115035})
        baseline = txn.health_summary(failed)
        self.assertTrue(txn.original_degraded(dict(failed, counters={'reconcileCycles': 3}), baseline))
        for changes in (dict(lastError='permission denied'), dict(lastAction='load_failed'),
                        dict(observer={'alive': False, 'lastError': 'reader crashed'}),
                        dict(nativeStatusError='new native failure'), dict(circuitBreaker={'open': False})):
            with self.subTest(changes=changes):
                self.assertFalse(txn.original_degraded({**failed, **changes}, baseline))
        self.assertFalse(txn.original_degraded(failed, None))

    def test_ready_requires_current_registered_session_and_native_health(self):
        txn = self.transaction()
        watch = dict(pid=10, uid=501, startTime='1.0', executable='/python')
        meta = dict(reader=dict(pid=20, startTime='2.0'), owner=dict(pid=30, startTime='3.0'),
                    broker=dict(pid=40, startTime='4.0'), generation=5)
        observer = dict(alive=True, connected=True, launchMethod='main_app_session', backend='accessibility',
                        axTrusted=True, pid=20, startTime='2.0', ownerAppPid=30, ownerAppStart='3.0',
                        brokerPid=40, brokerStart='4.0', sourceGeneration=5, censusGeneration=5,
                        censusCount=1, censusAgeMs=0)
        ready = dict(loaded=True, writerIdentity=watch, observer=observer, nativeStatusAgeMs=0,
                     nativeStatus=dict(state='enabled', activeHooks=1, faultCount=0),
                     watchedDockPid=50, nativeStatusPid=50, nativeStatusError=None)
        self.assertTrue(txn.watch_session_matches(ready, meta, watch))
        for key, value in (('pid', 21), ('startTime', 'old'), ('ownerAppPid', 31),
                           ('ownerAppStart', 'old'), ('brokerPid', 41), ('brokerStart', 'old'),
                           ('sourceGeneration', 6), ('connected', False), ('censusAgeMs', 100000)):
            with self.subTest(key=key):
                self.assertFalse(txn.watch_session_matches(dict(ready, observer={**observer, key: value}), meta, watch))
        for changes in (dict(nativeStatusAgeMs=100000), dict(nativeStatusError='fault'),
                        dict(writerIdentity=dict(watch, startTime='old')),
                        dict(nativeStatus=dict(state='enabled', activeHooks=1, faultCount=1))):
            with self.subTest(changes=changes):
                self.assertFalse(txn.watch_session_matches({**ready, **changes}, meta, watch))

    def test_raw_status_derives_live_ages_and_preserves_health_guards(self):
        txn = self.transaction()
        watch = dict(pid=10, uid=501, startTime='1.0', executable='/python')
        meta = dict(reader=dict(pid=20, startTime='2.0'), owner=dict(pid=30, startTime='3.0'),
                    broker=dict(pid=40, startTime='4.0'), generation=5)
        now = datetime.now(timezone.utc).isoformat()
        observer = dict(alive=True, connected=True, launchMethod='main_app_session', backend='accessibility',
                        axTrusted=True, pid=20, startTime='2.0', ownerAppPid=30, ownerAppStart='3.0',
                        brokerPid=40, brokerStart='4.0', sourceGeneration=5, censusGeneration=5,
                        censusCount=1, lastCensusUTC=now)
        raw = dict(loaded=True, writerIdentity=watch, observer=observer, nativeStatusObservedUTC=now,
                   nativeStatus=dict(state='enabled', activeHooks=1, faultCount=0),
                   watchedDockPid=50, nativeStatusPid=50, nativeStatusError=None,
                   counters=dict(reconcileCycles=1), lastAction='loaded', lastError=None,
                   circuitBreaker=dict(open=False))
        self.assertFalse(txn.watch_session_matches(raw, meta, watch))
        status = txn.readiness_status(raw)
        self.assertTrue(txn.watch_ready(status))
        self.assertTrue(txn.watch_session_matches(status, meta, watch))
        self.assertEqual(txn.readiness_failures(status, dict(state='running'), watch, meta), {})
        self.assertNotIn('censusAgeMs', raw['observer'])
        self.assertNotIn('nativeStatusAgeMs', raw)
        stale = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        for stamp in (None, stale, 'invalid', (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()):
            with self.subTest(stamp=stamp):
                expired = txn.readiness_status(dict(raw, nativeStatusObservedUTC=stamp,
                                                   observer=dict(observer, lastCensusUTC=stamp)))
                self.assertFalse(txn.watch_session_matches(expired, meta, watch))
                failures = txn.readiness_failures(expired, dict(state='running'), watch, meta)
                self.assertIn('nativeStatusAgeMs', failures)
                self.assertIn('observer.censusAgeMs', failures)
        opened = txn.readiness_status(dict(raw, circuitBreaker=dict(open=True)))
        self.assertFalse(txn.watch_ready(opened))
        self.assertIn('circuitBreaker.open', txn.readiness_failures(opened, dict(state='running'), watch, meta))

    def test_timeout_evidence_retains_raw_identity_registration_error_and_unmet_fields(self):
        txn = self.transaction()
        raw = dict(loaded=False, lastError='observer missing')
        with tempfile.TemporaryDirectory() as directory:
            txn.write_watch_timeout(Path(directory), raw, txn.readiness_status(raw), dict(state='running'),
                                    None, None, 'FileNotFoundError: session.json', 'process exited')
            saved = json.loads(next(Path(directory).glob('watch-timeout-*.json')).read_text())
            self.assertEqual(saved['rawStatus'], raw)
            self.assertEqual(saved['registrationError'], 'FileNotFoundError: session.json')
            self.assertEqual(saved['watchIdentityError'], 'process exited')
            self.assertIsNone(saved['watchIdentity'])
            self.assertIn('writerIdentity', saved['unmet'])
            self.assertIn('registration', saved['unmet'])
            self.assertIn('lastError', saved['unmet'])
            self.assertIn('observer.censusAgeMs', saved['unmet'])


class TransactionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.txn = WatchReadinessTests.transaction()

    def test_unexchanged_pair_resumes_without_idle_or_quiesce(self):
        txn = self.txn
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / 'pair.json'
            record = dict(settings={'preferences': {}, 'links': {}}, phase='prepared')
            with patch.object(txn, 'guard'), patch.object(txn, 'originals', return_value=[(None, None, True)]), \
                 patch.object(txn, 'settings', return_value=record['settings']), \
                 patch.object(txn, 'quiesce', side_effect=ValueError('unrelated bad plist')), \
                 patch.object(txn, 'resume', side_effect=lambda r, b, **kw: r.update(resumeHealth='original-degraded')):
                txn.rollback(manifest, record, record['settings'])
            saved = json.loads(manifest.read_text())
            self.assertEqual(saved['phase'], 'restored')
            self.assertEqual(saved['resumeHealth'], 'original-degraded')

    def test_restore_keeps_only_exact_original_manager(self):
        txn = self.txn
        owner = dict(pid=10, uid=501, startTime='1.0', executable=str(txn.APP / 'Contents/MacOS/MacFoundry'))
        record = dict(managerIdentity=owner)
        with patch.object(txn, 'product_processes', return_value=[owner]):
            self.assertEqual(txn.start_manager(record, None, ensure_observer=False, preserve_original=True), owner)
        with patch.object(txn, 'product_processes', return_value=[dict(owner, startTime='2.0')]):
            with self.assertRaisesRegex(ValueError, 'original launch identity'):
                txn.start_manager(record, None, ensure_observer=False, preserve_original=True)

    def test_native_plist_fallback_still_blocks_related_consumer(self):
        txn = self.txn
        with tempfile.TemporaryDirectory() as directory:
            agents = Path(directory) / 'Library/LaunchAgents'
            agents.mkdir(parents=True)
            path = agents / 'legacy.plist'
            path.write_text('{ Label = legacy; }')
            for arguments in (['/usr/bin/unrelated'], [str(txn.RUNTIME / 'Scripts/macfoundry')]):
                native = subprocess.CompletedProcess([], 0, json.dumps(dict(ProgramArguments=arguments)), '')
                with self.subTest(arguments=arguments), patch.object(txn, 'HOME', Path(directory)), \
                     patch.object(txn.subprocess, 'run', return_value=native):
                    if arguments[0].startswith(str(txn.RUNTIME)):
                        with self.assertRaisesRegex(ValueError, 'configured dependency'):
                            txn.scan_launchagents(managed=False)
                    else:
                        txn.scan_launchagents(managed=False)

    def test_native_conversion_failure_reports_path_without_skipping(self):
        txn = self.txn
        with tempfile.TemporaryDirectory() as directory:
            agents = Path(directory) / 'Library/LaunchAgents'
            agents.mkdir(parents=True)
            path = agents / 'broken.plist'
            path.write_text('<plist><string>unescaped & text</string></plist>')
            for code, output in ((1, 'Unexpected character'), (2, 'conversion failed'), (0, 'not JSON')):
                rejected = subprocess.CompletedProcess([], code, output, '')
                with self.subTest(code=code), patch.object(txn, 'HOME', Path(directory)), \
                     patch.object(txn.subprocess, 'run', return_value=rejected):
                    with self.assertRaises(ValueError) as failure:
                        txn.scan_launchagents(managed=False)
                    self.assertIn(str(path), str(failure.exception))
            path.write_text('<plist>ew_framework & broken</plist>')
            with patch.object(txn, 'HOME', Path(directory)):
                with self.assertRaisesRegex(ValueError, 'configured dependency'):
                    txn.scan_launchagents(managed=False)

    def test_live_settings_backup_excludes_only_runtime_state(self):
        txn = self.txn
        with tempfile.TemporaryDirectory(dir='/tmp') as directory, socket.socket(socket.AF_UNIX) as sock:
            root = Path(directory).resolve()
            live = root / 'live'
            private = live / 'app-observer'
            private.mkdir(parents=True)
            sock.bind(str(private / 'stream.sock'))
            session = private / 'session.json'
            status = live / txn.WATCH.cfg.status_path.name
            for path in (session, status, live / txn.WATCH.cfg.events_path.name, private / 'control.lock',
                         private / 'session.lock', private / 'reader.stderr', private / 'broker.stderr',
                         private / '.session.json.abcd1234.tmp', live / '.daemon-status-abcd1234.tmp'):
                path.write_text('running')
            with patch.dict(txn.CONFIG, settings=live):
                self.assertEqual(txn.snapshot(live), {})
                for path in (live / 'admission.json', live / 'zero_slot_policy.json', private / 'custom',
                             live / 'session.json', private / status.name):
                    path.write_text('persistent')
                before = txn.snapshot(live)
                session.write_text('new owner')
                status.write_text('new metrics')
                txn._copy_config(live, root / 'settings', before)
                self.assertEqual(txn.snapshot(live), before)
                self.assertEqual(txn._saved_config(root, 'settings'), json.loads(json.dumps(before)))
                saved = root / 'settings' / 'app-observer'
                self.assertEqual(set(saved.iterdir()), {saved / 'custom', saved / status.name})
                self.assertTrue((private / 'stream.sock').is_socket())
                (private / 'custom').write_text('changed')
                self.assertNotEqual(txn.snapshot(live), before)
                (saved / 'session.json').write_text('stale')
                with self.assertRaisesRegex(ValueError, 'Runtime state'):
                    txn._saved_config(root, 'settings')

    def test_unexpected_special_settings_are_rejected(self):
        txn = self.txn
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            live = Path(directory).resolve()
            private = live / 'app-observer'
            private.mkdir()
            with patch.dict(txn.CONFIG, settings=live):
                for path in (live / 'stream.sock', private / 'other', private / 'stream.sock',
                             private / 'session.json', live / txn.WATCH.cfg.status_path.name):
                    os.mkfifo(path)
                    with self.assertRaises(ValueError):
                        txn.snapshot(live)
                    path.unlink()

    def test_configuration_failure_precedes_any_stop(self):
        txn = self.txn
        stopped = []
        with patch.object(txn, 'scan_launchagents', side_effect=ValueError('bad configuration')), \
             patch.object(txn, 'stop_manager', side_effect=lambda: stopped.append(True)):
            with self.assertRaisesRegex(ValueError, 'bad configuration'):
                txn.quiesce(dict(manageWatch=True))
        self.assertEqual(stopped, [])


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
