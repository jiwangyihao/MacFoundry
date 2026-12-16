# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Compile the ordinary/KVO adapter and run only shared readiness/owner consumers.
The event and process primitives are controlled; no App or AX operation is executed.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == 'darwin', 'The production KVO adapter requires the macOS SDK')
class LaunchReadinessNativeTests(unittest.TestCase):
    def test_production_readiness_wiring_and_owner_boundaries(self):
        records = []
        try:
            with tempfile.TemporaryDirectory(prefix='mf-launch-readiness-') as directory:
                build = Path(directory)
                result = subprocess.run(
                    ['make', '-f', str(ROOT/'Verification/RealHostAcceptance/build.mk'),
                     'BUILD_DIR='+str(build), 'baseline',
                     str(build/'OwnedLaunchLifecycleTests'), str(build/'LaunchReadinessTests')],
                    cwd=ROOT, capture_output=True, text=True, timeout=45)
                records.append(('compile-only-ordinary-legacy-interface-and-readiness', result))
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                # The ordinary entry is compiled only; both direct consumer groups execute.
                result = subprocess.run([str(build/'OwnedLaunchLifecycleTests')],
                                        cwd=ROOT, capture_output=True, text=True, timeout=5)
                records.append(('production-owner-lifecycle-consumers', result))
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                result = subprocess.run([str(build/'LaunchReadinessTests')],
                                        cwd=ROOT, capture_output=True, text=True, timeout=5)
                records.append(('production-readiness-and-owner-consumers', result))
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        finally:
            destination = os.environ.get('MF_READINESS_RESULT_DIR')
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
