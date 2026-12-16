# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Build the ordinary entry without executing it; test the production Swift recorder.
Only synthetic JSON and private temporary files are used. No host or AX operation runs.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == 'darwin', 'Native production-recorder consumers require the macOS SDK')
class InitialIdentityRecorderNativeTests(unittest.TestCase):
    def test_ordinary_build_and_in_process_recorder_consumers(self):
        records = []
        try:
            with tempfile.TemporaryDirectory(prefix='mf-identity-recorder-') as directory:
                build = Path(directory)
                binary = build/'InitialIdentityObservationTests'
                result = subprocess.run(
                    ['make', '-f', str(ROOT/'Verification/RealHostAcceptance/build.mk'),
                     'BUILD_DIR='+str(build), 'baseline', str(binary)],
                    cwd=ROOT, capture_output=True, text=True, timeout=30)
                records.append(('build-only-ordinary-and-consumer', result))
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                # The ordinary Batch2Baseline executable is never invoked.
                result = subprocess.run([str(binary), '--cases', str(build/'cases')],
                                        cwd=ROOT, capture_output=True, text=True, timeout=5)
                records.append(('production-recorder-cases', result))
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                report = build/'absent-parent'/'report.json'
                result = subprocess.run([str(binary), '--io-failure', str(report)],
                                        cwd=ROOT, capture_output=True, text=True, timeout=5)
                records.append(('production-recorder-io-failure', result))
                self.assertEqual(result.returncode, 1, result.stdout+result.stderr)
                for error in ('identity_diagnostic_io:', 'binding:original failure',
                              'proc_pidinfo:original failure', 'AXDocument:original not-run reason'):
                    self.assertIn(error, result.stderr)
                self.assertEqual(result.stdout, '')
                self.assertFalse(report.exists())
        finally:
            destination = os.environ.get('MF_IDENTITY_RESULT_DIR')
            if destination:
                output = Path(destination)
                output.mkdir(parents=True, exist_ok=True, mode=0o700)
                for label, result in records:
                    (output/(label+'-stdout.log')).write_text(result.stdout)
                    (output/(label+'-stderr.log')).write_text(result.stderr)
                (output/'exit-codes.log').write_text(''.join(
                    label+'='+str(result.returncode)+'\n' for label, result in records))


if __name__ == '__main__':
    unittest.main()
