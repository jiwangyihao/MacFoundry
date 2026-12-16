# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Build the ordinary entry without running it; verify actual document matching and owner consumers.
All runtime inputs are private temporary files or controlled lifecycle primitives, never real Apps/AX.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == 'darwin', 'The production document path requires the native macOS SDK')
class DocumentBindingNativeTests(unittest.TestCase):
    def test_production_document_matching_and_captured_owner_binding(self):
        records = []
        try:
            with tempfile.TemporaryDirectory(prefix='mf-document-binding-') as directory:
                build = Path(directory)
                result = subprocess.run(
                    ['make', '-f', str(ROOT/'Verification/RealHostAcceptance/build.mk'),
                     'BUILD_DIR='+str(build), 'baseline', str(build/'OwnedLaunchLifecycleTests'),
                     str(build/'DocumentBindingTests')],
                    cwd=ROOT, capture_output=True, text=True, timeout=45)
                records.append(('compile-only-ordinary-and-direct-consumers', result))
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                result = subprocess.run([str(build/'OwnedLaunchLifecycleTests')],
                                        cwd=ROOT, capture_output=True, text=True, timeout=5)
                records.append(('production-lifecycle-consumers', result))
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                result = subprocess.run([str(build/'DocumentBindingTests'), str(build/'document-fixtures')],
                                        cwd=ROOT, capture_output=True, text=True, timeout=5)
                records.append(('production-document-binding-consumers', result))
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        finally:
            destination = os.environ.get('MF_DOCUMENT_RESULT_DIR')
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
