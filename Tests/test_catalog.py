"""Offline contract tests for the mf-catalog CLI; no legacy executable is needed."""
import json
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


if __name__ == '__main__':
    CLI = Path(sys.argv.pop(1)).resolve()
else:
    CLI = Path(__file__).resolve().parents[1] / 'build/mf-catalog'


@unittest.skipUnless(__name__ == '__main__' or CLI.is_file(), 'requires the native mf-catalog CLI')
class CatalogContract(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.catalog = Path(temp.name, 'packages.plist')
        self.targets = [{'BundleIdentifier': 'example.Editor', 'MinBundleVersion': '20',
                         'MaxBundleVersion': '41', 'OptionalRules': {'keep': [True, 2]}}]
        base = {'name': 'Example', 'author': 'Example Author', 'version': '1.0',
                'package': 'example.inner', 'targets': self.targets, 'compat': 'macOS 10.9+'}
        self.entries = {'example.z': dict(base, package='example.z', type='Bundle'),
                        'example.a': base}
        self.save()

    def save(self):
        self.catalog.write_bytes(plistlib.dumps(self.entries, fmt=plistlib.FMT_BINARY))

    def cli(self, *ids):
        return subprocess.run([CLI, 'import', self.catalog, *ids], capture_output=True)

    def test_preserves_distinct_ids_unknown_type_and_target_constraints(self):
        run = self.cli('example.z', 'example.a', 'example.a')
        self.assertEqual(run.returncode, 0, run.stderr)
        doc = json.loads(run.stdout)
        self.assertEqual(doc['schemaVersion'], 1)
        self.assertEqual([p['id'] for p in doc['packages']], ['example.a', 'example.z'])
        first, second = doc['packages']
        self.assertEqual(first['package'], 'example.inner')
        self.assertEqual(first['packageType'], 'unknown')
        self.assertEqual(first['legacyTargets'], self.targets)
        self.assertEqual(second['packageType'], 'bundle')

    def test_mistyped_selector_never_produces_partial_catalog(self):
        run = self.cli('example.a', 'example.missing')
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(run.stdout, b'')

    def test_corrupt_unselected_record_does_not_publish_a_valid_catalog(self):
        self.entries['example.z'] = 42
        self.save()
        run = self.cli('example.a')
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(run.stdout, b'')


if __name__ == '__main__':
    unittest.main()
