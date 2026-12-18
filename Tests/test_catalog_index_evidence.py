# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Run the real Swift evidence model against inert JSON only; never build or load modules."""
import copy
import ctypes.util
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RESOURCE = ROOT / 'Apps/MacFoundryApp/Resources/EcosystemCatalog.json'
MODEL = ROOT / 'Apps/MacFoundryApp/Sources/CatalogModels.swift'


@unittest.skipUnless(shutil.which('swiftc'), 'requires a local Swift Foundation compiler')
class CatalogIndexEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiler_files = tempfile.TemporaryDirectory(prefix='catalog-index-compiler-')
        cls.addClassCleanup(cls.compiler_files.cleanup)
        build = Path(cls.compiler_files.name)
        sources = [MODEL, ROOT / 'Tests/CatalogIndexEvidenceCheck.swift']
        flags = []
        if sys.platform == 'linux':
            # Linux lacks Apple's CryptoKit. Bind its SHA256 call to real system OpenSSL,
            # not a digest stub; all production parsing, I/O and comparison code stays intact.
            library = ctypes.util.find_library('crypto')
            if not library:
                raise RuntimeError('Linux evidence checks require the system OpenSSL SHA256 library')
            (build / 'sha256.h').write_text(
                '#include <stddef.h>\n'
                'unsigned char *SHA256(const unsigned char *, size_t, unsigned char *);\n')
            (build / 'module.modulemap').write_text(
                'module CatalogTestCrypto [system] { header "sha256.h" export * }\n')
            portable = build / 'CatalogModels.swift'
            portable.write_text(MODEL.read_text().replace('import CryptoKit\n', 'import CatalogTestCrypto\n', 1))
            adapter = build / 'SHA256.swift'
            adapter.write_text('''import Foundation
import CatalogTestCrypto
enum SHA256 {
    static func hash(data: Data) -> [UInt8] {
        var digest = [UInt8](repeating: 0, count: 32)
        digest.withUnsafeMutableBufferPointer { output in
            data.withUnsafeBytes { input in
                _ = CatalogTestCrypto.SHA256(input.bindMemory(to: UInt8.self).baseAddress,
                                            data.count, output.baseAddress)
            }
        }
        return digest
    }
}
''')
            sources = [portable, adapter, sources[1]]
            flags = ['-I', str(build), '-Xlinker', '-l:' + library]
        cls.executable = build / 'catalog-index-check'
        subprocess.run(['swiftc', '-swift-version', '5', '-parse-as-library', *flags,
                        *map(str, sources), '-o', str(cls.executable)], check=True, timeout=20)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='catalog-index-evidence-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'repository'
        self.root.mkdir()
        entries = json.loads(RESOURCE.read_bytes())['entries']
        self.entries = copy.deepcopy([row for row in entries if row.get('native', {}).get('directory')
                                      in ('NoShadows', 'WindowIconHider')])
        self.assertEqual(len(self.entries), 2)
        self.catalog = {'schemaVersion': 1, 'entries': self.entries}
        self.catalog_path = self.root / 'reviewed-catalog.json'
        self.index_path = self.root / 'build/ecosystem-modules/index.json'
        self.index_path.parent.mkdir(parents=True)
        self.index = {'schemaVersion': 1, 'modules': []}
        for entry in self.entries:
            native = entry['native']
            directory = native['directory']
            data = (ROOT / 'Modules' / directory / 'module.json').read_bytes()
            manifest = json.loads(data)
            for path in self.manifests(directory):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            self.index['modules'].append({
                'id': native['id'], 'directory': directory, 'entryDylib': manifest['entryDylib'],
                'manifestSHA256': hashlib.sha256(data).hexdigest(),
                'binarySHA256': native['verification']['binarySHA256'],
                'targets': [target['bundleId'] for target in manifest['targets']]})
        self.save()

    def manifests(self, directory=None):
        directory = directory or self.entries[0]['native']['directory']
        return (self.root / 'Modules' / directory / 'module.json',
                self.index_path.parent / directory / 'module.json')

    def save(self, index=None):
        self.catalog_path.write_text(json.dumps(self.catalog))
        self.index_path.write_text(json.dumps(self.index if index is None else index))

    def rebind_manifest(self, data):
        for path in self.manifests():
            path.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        self.entries[0]['native']['verification']['manifestSHA256'] = digest
        self.index['modules'][0]['manifestSHA256'] = digest
        self.save()

    @staticmethod
    def snapshot(root):
        result = {}
        for path in sorted(root.rglob('*')):
            info = path.lstat()
            value = None
            if stat.S_ISLNK(info.st_mode):
                value = os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                value = path.read_bytes()
            result[str(path.relative_to(root))] = (info.st_mode, info.st_mtime_ns, value)
        return result

    def review(self, argument=None, catalog=None, snapshot=True):
        before = self.snapshot(self.root) if snapshot else None
        result = subprocess.run([str(self.executable), str(argument or self.root), str(catalog or self.catalog_path)],
                                check=True, capture_output=True, text=True, timeout=3)
        if snapshot:
            self.assertEqual(self.snapshot(self.root), before, 'read-only review changed its inputs')
        document = json.loads(result.stdout)
        self.assertFalse(any(package['verified'] for package in document['packages']))
        self.assertTrue(all(package['directSDKHosts'] == 0 for package in document['packages']))
        return document

    def mismatch(self):
        result = self.review()
        self.assertEqual(result['status'], 'mismatch')
        return result

    def test_matching_metadata_never_verifies_or_creates_binaries(self):
        result = self.review()
        self.assertEqual(result['status'], 'metadata')
        self.assertEqual({row['id'] for row in result['modules']}, {row['native']['id'] for row in self.entries})
        self.assertTrue(all(row['status'] == 'metadata' for row in result['modules']))
        self.assertTrue(all(row['sourceOnly'] for row in result['packages']))
        self.assertFalse(list(self.root.rglob('*.dylib')))

    def test_missing_index_is_distinct_and_not_generated(self):
        self.index_path.unlink()
        self.assertEqual(self.review()['status'], 'missing')
        self.assertFalse(self.index_path.exists())

    def test_repository_unavailable_and_non_file_roots(self):
        self.assertEqual(self.review('--no-repository')['status'], 'missing')
        self.assertEqual(self.review('--non-file-repository')['status'], 'mismatch')

    def test_malformed_schema_and_record_types(self):
        for document in (None, [], {}, {'schemaVersion': 2, 'modules': []},
                         {'schemaVersion': True, 'modules': self.index['modules']},
                         {'schemaVersion': 1, 'modules': [None]}, {'schemaVersion': 1, 'modules': []}):
            with self.subTest(document=document):
                self.index_path.write_text(json.dumps(document))
                self.mismatch()
        self.index_path.write_bytes(b'{"schemaVersion":1,"modules":[')
        self.mismatch()

    def test_missing_extra_duplicate_and_swapped_identities(self):
        for change in ('missing', 'extra', 'duplicate-id', 'duplicate-directory', 'swapped'):
            with self.subTest(change=change):
                index = copy.deepcopy(self.index)
                rows = index['modules']
                if change == 'missing':
                    rows.pop()
                elif change == 'extra':
                    extra = copy.deepcopy(rows[0])
                    extra.update(id='com.example.unreviewed', directory='Unreviewed')
                    rows.append(extra)
                elif change == 'duplicate-id':
                    rows[1]['id'] = rows[0]['id']
                elif change == 'duplicate-directory':
                    rows[1]['directory'] = rows[0]['directory']
                else:
                    rows[0]['id'], rows[1]['id'] = rows[1]['id'], rows[0]['id']
                self.save(index)
                self.mismatch()

    def test_duplicate_json_keys_including_escaped_aliases(self):
        original = json.dumps(self.index)
        cases = [original.replace('"schemaVersion": 1', '"schemaVersion": 1, "schemaVersion": 1', 1),
                 original.replace('"schemaVersion": 1', '"schemaVersion": 1, "\\u0073chemaVersion": 1', 1),
                 original.replace('"directory":', '"directory": "Ignored", "directory":', 1)]
        for raw in cases:
            with self.subTest(raw=raw[:100]):
                self.index_path.write_text(raw)
                self.mismatch()

    def test_index_paths_are_never_used_as_filesystem_authority(self):
        for field, values in {
            'directory': ['../outside', '/absolute', 'nested/path', 'nested\\path', '.hidden', 'bad\u0000name', 'bad\nname'],
            'entryDylib': ['../../outside', '/outside.dylib', 'nested/lib.dylib', 'libOther.dylib'],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    index = copy.deepcopy(self.index)
                    index['modules'][0][field] = value
                    self.save(index)
                    self.mismatch()

    def test_unknown_path_claims_do_not_redirect_manifest_reads(self):
        self.index['sourceRoot'] = '/outside'
        self.index['modules'][0].update(manifestPath='/outside/module.json', binaryPath='/outside/image',
                                        group='../../outside')
        self.save()
        self.assertEqual(self.review()['status'], 'metadata')
        self.manifests()[1].unlink()
        self.mismatch()

    def test_canonical_hashes_and_ordered_unique_targets(self):
        for field, values in {
            'manifestSHA256': ['', 'g' * 64, 'A' * 64, '0' * 63, True],
            'binarySHA256': ['', 'g' * 64, 'A' * 64, '0' * 65, None, '0' * 64],
            'targets': [[], [''], ['org.example.Host', 'org.example.Host'], ['org.example.Unreviewed'], None],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    index = copy.deepcopy(self.index)
                    index['modules'][0][field] = value
                    self.save(index)
                    self.mismatch()
        targets = self.index['modules'][0]['targets']
        self.assertGreater(len(targets), 1)
        index = copy.deepcopy(self.index)
        index['modules'][0]['targets'] = list(reversed(targets))
        self.save(index)
        self.mismatch()

    def test_metadata_only_does_not_even_open_indexed_binary(self):
        if not hasattr(os, 'mkfifo'):
            self.skipTest('requires inert FIFO support')
        row = self.index['modules'][0]
        os.mkfifo(self.index_path.parent / row['directory'] / row['entryDylib'])
        self.assertEqual(self.review()['status'], 'metadata')

    def test_missing_or_drifted_source_and_package_manifests(self):
        for path in self.manifests():
            original = path.read_bytes()
            with self.subTest(path=str(path), change='missing'):
                path.unlink()
                self.mismatch()
                path.write_bytes(original)
            with self.subTest(path=str(path), change='raw-digest-drift'):
                path.write_bytes(original + b'\n')
                self.mismatch()
                path.write_bytes(original)

    def test_invalid_manifests_cannot_be_rescued_by_matching_claimed_hashes(self):
        original = json.loads(self.manifests()[0].read_bytes())
        for field, value in [('schemaVersion', 2), ('abiVersion', 2), ('license', 'GPL-3.0'),
                             ('version', ''), ('id', 'com.example.wrong'), ('entryDylib', '../outside')]:
            with self.subTest(field=field):
                manifest = dict(original)
                manifest[field] = value
                self.rebind_manifest(json.dumps(manifest).encode())
                self.mismatch()

    def test_duplicate_manifest_keys_are_rejected_even_with_matching_digests(self):
        raw = self.manifests()[0].read_text().replace('"schemaVersion": 1',
                                                     '"schemaVersion": 1, "schemaVersion": 1', 1)
        self.assertGreater(raw.count('"schemaVersion"'), 1)
        self.rebind_manifest(raw.encode())
        self.mismatch()

    def test_unrecorded_current_binary_evidence_is_not_invented_from_history_or_index(self):
        proof = self.entries[0]['native']['verification']
        binary = proof.pop('binarySHA256')
        proof['historicalFixture'] = {'manifestSHA256': proof['manifestSHA256'], 'binarySHA256': binary}
        self.save()
        result = self.mismatch()
        module = next(row for row in result['modules'] if row['id'] == self.entries[0]['native']['id'])
        self.assertEqual(module['status'], 'mismatch')
        self.assertIn('No current catalog binary hash', module['detail'])

    def test_catalog_source_and_index_references_are_required(self):
        proof = self.entries[0]['native']['verification']
        original = copy.deepcopy(proof)
        for field, value in [('sourceVerified', False), ('manifestSHA256', '0' * 64),
                             ('binaryVerification', '../../untrusted-index.json')]:
            with self.subTest(field=field):
                proof.clear()
                proof.update(original)
                proof[field] = value
                self.save()
                self.mismatch()

    def test_unsafe_catalog_association_cannot_supply_a_local_path(self):
        self.entries[0]['native']['directory'] = '../outside'
        self.index['modules'][0]['directory'] = '../outside'
        self.save()
        self.mismatch()

    def test_file_and_parent_links_are_rejected(self):
        source, package = self.manifests()
        for target in (self.index_path, self.index_path.parent, source, source.parent, package, package.parent):
            with self.subTest(target=str(target)):
                saved = target.with_name(target.name + '-original')
                target.rename(saved)
                target.symlink_to(saved, target_is_directory=saved.is_dir())
                try:
                    self.mismatch()
                finally:
                    target.unlink()
                    saved.rename(target)

    def test_dangling_index_link_is_inconsistent_not_absent(self):
        self.index_path.unlink()
        self.index_path.symlink_to(self.root / 'no-such-index.json')
        self.mismatch()

    def test_non_regular_index_is_rejected_without_blocking(self):
        self.index_path.unlink()
        self.index_path.mkdir()
        self.mismatch()
        self.index_path.rmdir()
        if hasattr(os, 'mkfifo'):
            os.mkfifo(self.index_path)
            self.mismatch()

    def test_index_byte_limit_accepts_exact_boundary_then_rejects_one_more(self):
        data = json.dumps(self.index).encode()
        data += b' ' * (1_048_576 - len(data))
        self.index_path.write_bytes(data)
        self.assertEqual(self.review()['status'], 'metadata')
        self.index_path.write_bytes(data + b' ')
        self.mismatch()

    def test_manifest_byte_limit_accepts_exact_boundary_then_rejects_one_more(self):
        data = self.manifests()[0].read_bytes()
        data += b' ' * (262_144 - len(data))
        self.rebind_manifest(data)
        self.assertEqual(self.review()['status'], 'metadata')
        self.rebind_manifest(data + b' ')
        self.mismatch()

    def test_unknown_nested_metadata_has_a_depth_limit(self):
        padding = None
        for _ in range(80):
            padding = {'padding': padding}
        self.index['padding'] = padding
        self.save()
        self.mismatch()


if __name__ == '__main__':
    unittest.main()
