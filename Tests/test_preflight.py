"""CLI failure contracts. No target process is attached to or modified."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from uuid import uuid4

if __name__ == '__main__':
    CLI = Path(sys.argv.pop(1)).resolve()
else:
    CLI = Path(__file__).resolve().parents[1] / 'build/ew-preflight'


@unittest.skipUnless(__name__ == '__main__' or CLI.is_file(), 'requires the macOS ew-preflight CLI')
class PreflightContract(unittest.TestCase):
    def test_absent_host_is_not_an_identity_or_authorization_success(self):
        identifier = "org.extensionworkbench.nonexistent." + uuid4().hex
        result = subprocess.run([CLI, identifier], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["host"]["requestedBundleIdentifier"], identifier)
        self.assertEqual(report["host"]["matchingProcesses"], 0)
        self.assertFalse(report["host"]["identityVerified"])
        self.assertTrue(report["errors"])

    def test_wildcard_or_multiple_targets_never_inspect_an_arbitrary_process(self):
        for arguments in (["*"], ["com.apple.dock", "com.apple.finder"], ["--force"], [""]):
            with self.subTest(arguments=arguments):
                result = subprocess.run([CLI, *arguments], capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    unittest.main()
