# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Synthetic pure-data boundaries and the exact CLI consumed by Batch2Baseline.
These fixtures are not reconstructed Preview observations or native acceptance.
"""
import copy
import importlib.util
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'Verification/RealHostAcceptance/window_match.py'
spec = importlib.util.spec_from_file_location('batch2_window_match', SCRIPT)
matcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(matcher)


def observation():
    return {'expectedPID': 777, 'expectedAXGeometry': {'x': 10, 'y': 20, 'width': 600, 'height': 400},
            'axObservationErrors': [], 'candidates': [
                {'ownerPID': 777, 'layer': 0, 'windowNumber': 91,
                 'bounds': {'X': 10, 'Y': 20, 'Width': 600, 'Height': 400}}]}


class WindowMatchDataTests(unittest.TestCase):
    def test_unique_exact_match_preserves_identity_and_observed_input(self):
        data = observation(); original = copy.deepcopy(data)
        report = matcher.assess_observation(data)
        self.assertEqual(report['status'], 'MATCHED')
        self.assertEqual(report['selectedWindowNumber'], 91)
        self.assertEqual(report['geometryMatchCount'], 1)
        self.assertEqual(report['candidates'][0]['rejectionReasons'], [])
        self.assertEqual(data, original)

    def test_each_geometry_axis_keeps_strict_less_than_two_boundary(self):
        for axis, key in matcher.AXES:
            for distance, accepted in ((1.999, True), (2.0, False), (2.001, False), (-2.0, False)):
                with self.subTest(axis=axis, distance=distance):
                    data = observation()
                    data['candidates'][0]['bounds'][key] += distance
                    report = matcher.assess_observation(data)
                    self.assertEqual(report['status'] == 'MATCHED', accepted)
                    self.assertAlmostEqual(report['candidates'][0]['absoluteGeometryDeltas'][axis], abs(distance))
                    if not accepted:
                        self.assertIn(axis + ':delta_not_lt_2', report['candidates'][0]['rejectionReasons'])
                        self.assertIsNone(report['selectedWindowNumber'])

    def test_pid_layer_and_window_number_cannot_be_missing_coerced_or_substituted(self):
        changes = [('ownerPID', value) for value in (778, None, True, 777.0, '777')]
        changes += [('layer', value) for value in (1, None, False, 0.0, '0')]
        changes += [('windowNumber', value) for value in (None, True, 0, -1, 91.0, '91')]
        for key, value in changes:
            with self.subTest(field=key, value=value):
                data = observation(); data['candidates'][0][key] = value
                report = matcher.assess_observation(data)
                self.assertNotEqual(report['status'], 'MATCHED')
                self.assertIsNone(report['selectedWindowNumber'])
                self.assertTrue(any(reason.startswith(key + ':') for reason in report['candidates'][0]['rejectionReasons']))

    def test_invalid_expected_identity_and_unobserved_candidates_cannot_match(self):
        for pid in (None, 0, -1, True, 777.0, "777"):
            with self.subTest(pid=pid):
                data = observation(); data["expectedPID"] = pid
                report = matcher.assess_observation(data)
                self.assertEqual(report["status"], "INVALID_OBSERVATION")
                self.assertIsNone(report["selectedWindowNumber"])
        data = observation(); data["candidates"] = None
        report = matcher.assess_observation(data)
        self.assertEqual(report["status"], "INVALID_OBSERVATION")
        self.assertIn("candidates:UNOBSERVED", report["rejectionReasons"])
        self.assertIsNone(report["observation"]["candidates"])

    def test_missing_geometry_is_unobserved_not_zero(self):
        for expected in (None, {}, {'x': 0, 'y': 0, 'width': 600}):
            data = observation(); data['expectedAXGeometry'] = expected
            report = matcher.assess_observation(data)
            self.assertEqual(report['status'], 'INVALID_OBSERVATION')
            self.assertIsNone(report['selectedWindowNumber'])
            self.assertEqual(report['observation']['expectedAXGeometry'], expected)
        data = observation(); data['candidates'][0]['bounds'] = None
        report = matcher.assess_observation(data)
        self.assertIn('bounds:UNOBSERVED', report['candidates'][0]['rejectionReasons'])
        self.assertIsNone(report['candidates'][0]['observed']['bounds'])

    def test_nonfinite_or_nonpositive_geometry_never_matches(self):
        for value in (math.nan, math.inf, -math.inf, True, 10 ** 400):
            for side in ('expected', 'candidate'):
                with self.subTest(value=value, side=side):
                    data = observation()
                    if side == 'expected': data['expectedAXGeometry']['x'] = value
                    else: data['candidates'][0]['bounds']['X'] = value
                    report = matcher.assess_observation(data)
                    self.assertNotEqual(report['status'], 'MATCHED')
                    self.assertIsNone(report['selectedWindowNumber'])
        for field in ('Width', 'Height'):
            data = observation(); data['candidates'][0]['bounds'][field] = 0
            report = matcher.assess_observation(data)
            self.assertIn('bounds.' + field + ':nonpositive', report['candidates'][0]['rejectionReasons'])

    def test_zero_and_multiple_matches_never_choose_first_or_nearest(self):
        data = observation(); data['candidates'] = []
        report = matcher.assess_observation(data)
        self.assertEqual(report['status'], 'NO_MATCH')
        self.assertEqual(report['rejectionReasons'], ['no_candidates'])
        self.assertIsNone(report['selectedWindowNumber'])
        for second_number in (91, 92):
            data = observation(); second = copy.deepcopy(data['candidates'][0])
            second['windowNumber'] = second_number; second['bounds']['X'] += 1
            data['candidates'].append(second)
            report = matcher.assess_observation(data)
            self.assertEqual(report['status'], 'AMBIGUOUS_MATCH')
            self.assertEqual(report['geometryMatchCount'], 2)
            self.assertIsNone(report['selectedWindowNumber'])

    def test_reasons_are_recorded_per_candidate_without_hiding_rejections(self):
        data = observation(); base = data['candidates'][0]
        wrong_layer = dict(base, layer=3)
        wrong_frame = copy.deepcopy(base); wrong_frame['bounds']['Y'] += 20
        data['candidates'] = [wrong_layer, wrong_frame, None]
        report = matcher.assess_observation(data)
        self.assertEqual(report['status'], 'NO_MATCH')
        self.assertIn('layer:not_zero', report['candidates'][0]['rejectionReasons'])
        self.assertIn('y:delta_not_lt_2', report['candidates'][1]['rejectionReasons'])
        self.assertIn('candidate:not_object', report['candidates'][2]['rejectionReasons'])

    def test_visibility_and_alpha_do_not_silently_change_the_original_rule(self):
        data = observation(); data['candidates'][0].update(onScreen=False, alpha=0)
        self.assertEqual(matcher.assess_observation(data)['selectedWindowNumber'], 91)


class WindowMatchCLIConsumerTests(unittest.TestCase):
    def run_cli(self, data, root, report=None):
        source = root / 'observation.json'; source.write_text(json.dumps(data))
        target = report if report is not None else root / 'report.json'
        result = subprocess.run([sys.executable, str(SCRIPT), str(source), str(target)],
                                capture_output=True, text=True, timeout=3)
        return result, target

    def test_success_returns_only_the_unique_observed_window(self):
        with tempfile.TemporaryDirectory() as directory:
            result, target = self.run_cli(observation(), Path(directory))
            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads(result.stdout); report = json.loads(target.read_text())
            self.assertEqual(summary, {'status': 'MATCHED', 'geometryMatchCount': 1, 'selectedWindowNumber': 91})
            self.assertEqual(report['candidates'][0]['observed']['ownerPID'], 777)

    def test_failure_publishes_full_diagnostics_before_returning_nonzero(self):
        for ambiguous in (False, True):
            with self.subTest(ambiguous=ambiguous), tempfile.TemporaryDirectory() as directory:
                data = observation()
                if ambiguous: data['candidates'].append(copy.deepcopy(data['candidates'][0]))
                else: data['candidates'][0]['bounds']['Width'] += 2
                result, target = self.run_cli(data, Path(directory))
                self.assertEqual(result.returncode, 1, result.stderr)
                report = json.loads(target.read_text())
                self.assertIsNone(report['selectedWindowNumber'])
                self.assertEqual(report['status'], 'AMBIGUOUS_MATCH' if ambiguous else 'NO_MATCH')
                self.assertEqual(len(report['candidates']), 2 if ambiguous else 1)
                if not ambiguous:
                    self.assertIn('width:delta_not_lt_2', report['candidates'][0]['rejectionReasons'])

    def test_invalid_observation_and_nonfinite_values_are_written_without_fabrication(self):
        with tempfile.TemporaryDirectory() as directory:
            data = observation(); data['expectedAXGeometry'] = None
            result, target = self.run_cli(data, Path(directory))
            self.assertEqual(result.returncode, 1, result.stderr)
            report = json.loads(target.read_text())
            self.assertEqual(report['status'], 'INVALID_OBSERVATION')
            self.assertIsNone(report['observation']['expectedAXGeometry'])
        with tempfile.TemporaryDirectory() as directory:
            data = observation(); data['candidates'][0]['bounds']['X'] = math.nan
            result, target = self.run_cli(data, Path(directory))
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(json.loads(target.read_text())['candidates'][0]['observed']['bounds']['X'], 'NaN')

    def test_bad_json_is_reported_before_the_cli_refuses_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); source = root / "bad.json"; target = root / "report.json"
            source.write_text("{")
            result = subprocess.run([sys.executable, str(SCRIPT), str(source), str(target)],
                                    capture_output=True, text=True, timeout=3)
            self.assertEqual(result.returncode, 1, result.stderr)
            report = json.loads(target.read_text())
            self.assertEqual(report["status"], "INVALID_OBSERVATION")
            self.assertEqual(report["rejectionReasons"], ["input:invalid_json"])
            self.assertIn("inputError", report)
            self.assertIsNone(report["selectedWindowNumber"])

    def test_report_io_failure_is_not_swallowed_or_returned_as_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result, target = self.run_cli(observation(), root, root / 'missing' / 'report.json')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('FileNotFoundError', result.stderr)
            self.assertEqual(result.stdout, '')
            self.assertFalse(target.exists())


if __name__ == '__main__':
    unittest.main()
