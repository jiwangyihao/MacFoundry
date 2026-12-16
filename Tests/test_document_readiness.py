# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Compile the real AX/KVO adapter; execute only controlled document-event and owner consumers.
No ordinary entry, real application, AX request, signal or old-run operation executes.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == 'darwin', 'The production AX observer adapter requires the macOS SDK')
class DocumentReadinessNativeTests(unittest.TestCase):
    def test_event_driven_document_readiness_and_direct_owner_consumers(self):
        records = []
        try:
            with tempfile.TemporaryDirectory(prefix='mf-document-events-') as directory:
                build = Path(directory)
                result = subprocess.run(
                    ['make', '-f', str(ROOT/'Verification/RealHostAcceptance/build.mk'),
                     'BUILD_DIR='+str(build), 'baseline', str(build/'OwnedLaunchLifecycleTests'),
                     str(build/'DocumentReadinessTests')],
                    cwd=ROOT, capture_output=True, text=True, timeout=45)
                records.append(('compile-only-ordinary-and-event-consumers', result))
                print('DOCUMENT_EVENTS_BUILD_EXIT='+str(result.returncode), flush=True)
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                result = subprocess.run([str(build/'OwnedLaunchLifecycleTests')],
                                        cwd=ROOT, capture_output=True, text=True, timeout=5)
                records.append(('production-owner-consumers', result))
                print('DOCUMENT_EVENTS_OWNER_EXIT='+str(result.returncode), flush=True)
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                result = subprocess.run([str(build/'DocumentReadinessTests')],
                                        cwd=ROOT, capture_output=True, text=True, timeout=5)
                records.append(('production-document-event-consumers', result))
                print('DOCUMENT_EVENTS_GATE_EXIT='+str(result.returncode), flush=True)
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        finally:
            destination = os.environ.get('MF_DOCUMENT_EVENT_RESULT_DIR')
            if destination:
                output = Path(destination)
                output.mkdir(parents=True, exist_ok=True, mode=0o700)
                for label, result in records:
                    (output/(label+'-stdout.log')).write_text(result.stdout)
                    (output/(label+'-stderr.log')).write_text(result.stderr)


if __name__ == '__main__':
    unittest.main()
