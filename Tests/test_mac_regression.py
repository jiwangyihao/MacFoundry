# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from Scripts import mac_regression as regression


class RegressionModes(unittest.TestCase):
    def test_mode_order_and_report(self):
        for mode, failure, expected in (
            ('live', None, ['live']),
            ('live', 'live', ['live']),
            ('offline', None, ['offline']),
            ('fixture-daemon', None, ['offline', 'fixture']),
            ('all', 'offline', ['offline']),
            ('all', 'fixture', ['offline', 'fixture']),
            ('all', None, ['offline', 'fixture', 'live']),
        ):
            with self.subTest(mode=mode, failure=failure), tempfile.TemporaryDirectory() as tmp:
                report = Path(tmp) / 'report.json'
                (Path(tmp) / 'bin').mkdir()
                (Path(tmp) / 'bin/python').touch()
                offline = [{'name': 'offline', 'passed': failure != 'offline'}]
                fixture = ([{'name': 'fixture', 'passed': True}], {'fixtureDaemonInvariantsPassed': failure != 'fixture'})
                live = ([{'name': 'live', 'passed': True}], {'allInvariantsPassed': failure != 'live'})
                with patch.object(regression, 'list_frida_tmp_caches', return_value=[]), \
                     patch.object(regression, 'run_offline_suite', return_value=offline), \
                     patch.object(regression, 'run_fixture_daemon_suite', return_value=fixture), \
                     patch.object(regression, 'run_live_suite', return_value=live), patch('builtins.print'):
                    code = regression.main(['--mode', mode, '--skip-sync', '--managed-dir', tmp,
                                            '--venv', tmp, '--report', str(report)])
                data = json.loads(report.read_text())
                self.assertEqual([step['name'] for step in data['steps']], expected)
                self.assertEqual(data['passed'], failure is None)
                self.assertEqual(code, int(failure is not None))

    def test_run_live_suite_ensures_binaries_before_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            managed = Path(tmp)
            seen = []
            def fake_ensure(path):
                seen.append(('ensure', path))
                return [{'name': 'ensure-core-binaries', 'passed': False, 'exitCode': 2}]
            def fail_step(name, *_args, **_kwargs):
                seen.append(('step', name))
                raise AssertionError(f'unexpected step after build failure: {name}')
            with patch.object(regression, '_ensure_live_binaries', side_effect=fake_ensure), \
                 patch.object(regression, 'run_step', side_effect=fail_step):
                steps, invariants = regression.run_live_suite(managed, managed / 'py', managed / 'syspy', True, 30.0)
            self.assertEqual(seen, [('ensure', managed)])
            self.assertEqual([s['name'] for s in steps], ['ensure-core-binaries'])
            self.assertEqual(invariants, {})

    def test_run_live_suite_owner_opt_in_guard_precedes_binary_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            managed = Path(tmp)
            with patch.object(regression, '_ensure_live_binaries') as ensure:
                steps, invariants = regression.run_live_suite(managed, managed / 'py', managed / 'syspy', False, 30.0)
            ensure.assert_not_called()
            self.assertEqual(steps[0]['name'], 'live-owner-opt-in-guard')
            self.assertEqual(steps[0]['exitCode'], 2)
            self.assertEqual(invariants, {})
