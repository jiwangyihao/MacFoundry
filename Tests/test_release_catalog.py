# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Offline catalog integrity tests using real source manifests and non-executable hash fixtures."""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release_catalog', ROOT / 'Scripts/check_release_catalog.py')
catalog_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog_check)


class ReleaseCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / catalog_check.RESOURCE
        self.path.parent.mkdir(parents=True)
        self.document = {'schemaVersion': 1, 'entries': []}
        for directory in ('Afloat', 'FFS'):
            source = ROOT / 'Modules' / directory / 'module.json'
            destination = self.root / 'Modules' / directory / 'module.json'
            destination.parent.mkdir(parents=True)
            shutil.copyfile(source, destination)
            manifest = json.loads(destination.read_bytes())
            self.document['entries'].append({
                'id': 'history-' + directory, 'kind': 'candidate',
                'native': {'id': manifest['id'], 'directory': directory, 'group': 'fixture-group',
                           'verification': {'manifestSHA256': hashlib.sha256(destination.read_bytes()).hexdigest(),
                                            'binaryVerification': catalog_check.INDEX.as_posix()}}})
        self.write_catalog()

    def write_catalog(self, document=None):
        self.path.write_text(json.dumps(self.document if document is None else document, indent=2) + '\n')

    def check(self, **kwargs):
        return catalog_check.check_catalog(self.root, **kwargs)

    def snapshot(self):
        return {str(path.relative_to(self.root)): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.root.rglob('*') if path.is_file()}

    def add_index(self):
        rows = []
        for entry in self.document['entries']:
            native = entry['native']
            directory = native['directory']
            source = self.root / 'Modules' / directory / 'module.json'
            manifest = json.loads(source.read_bytes())
            package = self.root / catalog_check.INDEX.parent / directory
            package.mkdir(parents=True)
            shutil.copyfile(source, package / 'module.json')
            # Plain text, never executable code, signatures or verification receipts.
            image = package / manifest['entryDylib']
            image.write_bytes(b'non-executable digest fixture: ' + directory.encode() + b'\n')
            binary = hashlib.sha256(image.read_bytes()).hexdigest()
            native['verification']['binarySHA256'] = binary
            rows.append({'id': manifest['id'], 'directory': directory,
                         'entryDylib': manifest['entryDylib'],
                         'manifestSHA256': hashlib.sha256(source.read_bytes()).hexdigest(),
                         'binarySHA256': binary,
                         'targets': [target['bundleId'] for target in manifest['targets']]})
        self.write_catalog()
        self.index = self.root / catalog_check.INDEX
        self.index.write_text(json.dumps({'schemaVersion': 1, 'modules': rows}))
        return {'schemaVersion': 1, 'modules': rows}

    def test_source_only_uses_declared_identity_without_inventing_binary_evidence(self):
        before = self.snapshot()
        self.assertEqual(self.check(), (len(self.document['entries']), False))
        self.assertEqual(self.document['entries'][1]['native']['id'], 'com.macfoundry.ffs-zoom')
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / 'build').exists())

    def test_missing_extra_duplicate_and_misidentified_associations_are_rejected(self):
        for change in ('missing', 'extra', 'duplicate-directory', 'duplicate-id', 'wrong-id', 'duplicate-entry'):
            with self.subTest(change=change):
                document = copy.deepcopy(self.document)
                entries = document['entries']
                if change == 'missing':
                    del entries[-1]['native']
                elif change == 'extra':
                    extra = copy.deepcopy(entries[0])
                    extra['id'] = 'history-extra'
                    extra['native'].update(directory='NotDeclared', id='com.macfoundry.not-declared')
                    entries.append(extra)
                elif change == 'duplicate-directory':
                    entries[1]['native']['directory'] = entries[0]['native']['directory']
                elif change == 'duplicate-id':
                    entries[1]['native']['id'] = entries[0]['native']['id']
                elif change == 'wrong-id':
                    entries[0]['native']['id'] = 'com.macfoundry.not-the-declared-id'
                else:
                    entries.append(copy.deepcopy(entries[0]))
                self.write_catalog(document)
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    self.check()
                self.assertEqual(self.snapshot(), before)

    def test_changed_source_manifest_is_rejected_despite_matching_file_times(self):
        declaration = self.root / 'Modules/FFS/module.json'
        before = declaration.stat()
        manifest = json.loads(declaration.read_bytes())
        manifest['version'] = '9.0.0'
        declaration.write_text(json.dumps(manifest))
        os.utime(declaration, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'manifestSHA256'):
            self.check()

    def test_duplicate_source_ids_and_missing_source_are_rejected(self):
        source = self.root / 'Modules/FFS/module.json'
        manifest = json.loads(source.read_bytes())
        manifest['id'] = self.document['entries'][0]['native']['id']
        source.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, 'duplicate ecosystem declaration'):
            self.check()
        source.unlink()
        with self.assertRaisesRegex(ValueError, 'identity does not match source'):
            self.check()

    def test_unsafe_catalog_paths_and_non_candidate_associations_are_rejected(self):
        for field, value in [('directory', '../FFS'), ('directory', '/FFS'),
                             ('group', '..'), ('group', 'build/elsewhere')]:
            with self.subTest(field=field, value=value):
                document = copy.deepcopy(self.document)
                document['entries'][0]['native'][field] = value
                self.write_catalog(document)
                with self.assertRaisesRegex(ValueError, 'directory'):
                    self.check()
        document = copy.deepcopy(self.document)
        document['entries'][0]['kind'] = 'excluded'
        self.write_catalog(document)
        with self.assertRaisesRegex(ValueError, 'native association'):
            self.check()

    def test_present_index_and_actual_file_hashes_match_read_only(self):
        self.add_index()
        before = self.snapshot()
        self.assertEqual(self.check(), (len(self.document['entries']), True))
        self.assertEqual(self.snapshot(), before)

    def test_present_index_requires_exact_set_and_declared_metadata(self):
        index = self.add_index()
        for change in ('missing', 'extra', 'duplicate', 'id', 'directory', 'entryDylib',
                       'targets', 'manifestSHA256', 'binarySHA256'):
            with self.subTest(change=change):
                changed = copy.deepcopy(index)
                rows = changed['modules']
                if change == 'missing':
                    rows.pop()
                elif change in ('extra', 'duplicate'):
                    extra = copy.deepcopy(rows[0])
                    if change == 'extra':
                        extra.update(id='com.macfoundry.extra', directory='Extra')
                    rows.append(extra)
                elif change == 'targets':
                    rows[0]['targets'] = ['not.the.declared.host']
                elif change in ('manifestSHA256', 'binarySHA256'):
                    rows[0][change] = '0' * 64
                else:
                    rows[0][change] = 'not-the-declared-value'
                self.index.write_text(json.dumps(changed))
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    self.check()
                self.assertEqual(self.snapshot(), before)

    def test_index_cannot_bless_changed_or_missing_package_files(self):
        self.add_index()
        package = self.root / catalog_check.INDEX.parent / 'FFS'
        for filename in ('module.json', 'libFFS.dylib'):
            with self.subTest(filename=filename):
                path = package / filename
                original = path.read_bytes()
                path.write_bytes(original + b'\n')
                with self.assertRaisesRegex(ValueError, 'Stale packaged|does not match file'):
                    self.check()
                path.unlink()
                with self.assertRaisesRegex(ValueError, 'metadata input'):
                    self.check()
                path.write_bytes(original)

    def test_index_requires_matching_catalog_binary_digest_and_index_reference(self):
        self.add_index()
        for field, value in [('binarySHA256', None), ('binarySHA256', '0' * 64),
                             ('binaryVerification', 'build/other/index.json')]:
            with self.subTest(field=field):
                document = copy.deepcopy(self.document)
                document['entries'][0]['native']['verification'][field] = value
                self.write_catalog(document)
                with self.assertRaises(ValueError):
                    self.check()

    def test_missing_index_cannot_downgrade_partial_output_to_source_only(self):
        self.add_index()
        self.index.unlink()
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, 'index.json'):
            self.check()
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.index.exists())

    def test_malformed_or_linked_index_is_not_treated_as_absent(self):
        self.add_index()
        for contents in ('{', '[]', '{"schemaVersion": 2, "modules": []}',
                         '{"schemaVersion": 1, "modules": null}',
                         '{"schemaVersion": 1, "schemaVersion": 1, "modules": []}'):
            with self.subTest(contents=contents):
                self.index.write_text(contents)
                with self.assertRaises(ValueError):
                    self.check()
        self.index.unlink()
        self.index.symlink_to(self.index.with_name('missing.json'))
        with self.assertRaisesRegex(ValueError, 'metadata input'):
            self.check()

    def test_linked_source_or_app_resource_is_rejected(self):
        declaration = self.root / 'Modules/FFS/module.json'
        real = declaration.with_name('declaration.json')
        declaration.rename(real)
        declaration.symlink_to(real)
        with self.assertRaisesRegex(ValueError, 'metadata input'):
            self.check()
        declaration.unlink()
        real.rename(declaration)
        app = self.root / 'MacFoundry.app'
        resource = app / 'Contents/Resources/EcosystemCatalog.json'
        resource.parent.mkdir(parents=True)
        resource.symlink_to(self.path)
        with self.assertRaisesRegex(ValueError, 'metadata input'):
            self.check(app=app)

    def test_app_resource_must_equal_expected_bytes_without_any_repair(self):
        app = self.root / 'MacFoundry.app'
        resource = app / 'Contents/Resources/EcosystemCatalog.json'
        resource.parent.mkdir(parents=True)
        resource.write_bytes(self.path.read_bytes())
        before = self.snapshot()
        self.assertEqual(self.check(app=app), (len(self.document['entries']), False))
        self.assertEqual(self.snapshot(), before)
        for contents in (self.path.read_bytes() + b'\n', b'{"schemaVersion":1,"entries":[]}'):
            with self.subTest(contents=contents):
                resource.write_bytes(contents)
                future = self.path.stat().st_mtime_ns + 10_000_000_000
                os.utime(resource, ns=(future, future))
                before = self.snapshot()
                with self.assertRaisesRegex(ValueError, 'never repair a signed bundle'):
                    self.check(app=app)
                self.assertEqual(self.snapshot(), before)
        resource.unlink()
        with self.assertRaisesRegex(ValueError, 'metadata input'):
            self.check(app=app)


if __name__ == '__main__':
    unittest.main()
