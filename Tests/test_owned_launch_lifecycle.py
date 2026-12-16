# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Compile the production adapter and exercise its shared guard/state machine.
The Swift consumer substitutes only OS primitives; no real App is opened.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == 'darwin', 'The production AppKit adapter requires the native macOS SDK')
class OwnedLaunchLifecycleNativeTests(unittest.TestCase):
    def test_production_build_and_isolated_lifecycle_consumers(self):
        with tempfile.TemporaryDirectory(prefix='mf-owned-lifecycle-') as build:
            result = subprocess.run(
                ['make', '-f', str(ROOT/'Verification/RealHostAcceptance/build.mk'),
                 'BUILD_DIR='+build, 'baseline', 'check-lifecycle'],
                cwd=ROOT, capture_output=True, text=True, timeout=30)
            destination = os.environ.get('MF_LIFECYCLE_RESULT_DIR')
            if destination:
                output = Path(destination)
                output.mkdir(parents=True, exist_ok=True, mode=0o700)
                (output/'lifecycle-build-and-consumers-stdout.log').write_text(result.stdout)
                (output/'lifecycle-build-and-consumers-stderr.log').write_text(result.stderr)
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)


if __name__ == '__main__':
    unittest.main()
