# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Run the Swift evidence model against JSON and non-executable data; never build or load modules."""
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
            (build / 'sha256.h').write_text('''#include <stddef.h>
typedef struct evp_md_ctx_st EVP_MD_CTX;
typedef struct evp_md_st EVP_MD;
typedef struct engine_st ENGINE;
EVP_MD_CTX *EVP_MD_CTX_new(void);
void EVP_MD_CTX_free(EVP_MD_CTX *);
const EVP_MD *EVP_sha256(void);
int EVP_DigestInit_ex(EVP_MD_CTX *, const EVP_MD *, ENGINE *);
int EVP_DigestUpdate(EVP_MD_CTX *, const void *, size_t);
int EVP_DigestFinal_ex(EVP_MD_CTX *, unsigned char *, unsigned int *);
''')
            (build / 'module.modulemap').write_text(
                'module CatalogTestCrypto [system] { header "sha256.h" export * }\n')
            portable = build / 'CatalogModels.swift'
            portable.write_text(MODEL.read_text().replace('import CryptoKit\n', 'import CatalogTestCrypto\n', 1))
            adapter = build / 'SHA256.swift'
            adapter.write_text('''import Foundation
import CatalogTestCrypto
struct SHA256 {
    private final class Context {
        let pointer = EVP_MD_CTX_new()!
        init() { precondition(EVP_DigestInit_ex(pointer, EVP_sha256(), nil) == 1) }
        deinit { EVP_MD_CTX_free(pointer) }
    }
    private let context = Context()
    mutating func update(data: Data) {
        let result = data.withUnsafeBytes { input in
            EVP_DigestUpdate(context.pointer, input.baseAddress, data.count)
        }
        precondition(result == 1)
    }
    mutating func finalize() -> [UInt8] {
        var digest = [UInt8](repeating: 0, count: 32)
        precondition(EVP_DigestFinal_ex(context.pointer, &digest, nil) == 1)
        return digest
    }
    static func hash(data: Data) -> [UInt8] {
        var hash = Self()
        hash.update(data: data)
        return hash.finalize()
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
            image = b'non-executable digest fixture: ' + directory.encode() + b'\n'
            self.binary(directory).write_bytes(image)
            native['verification']['binarySHA256'] = hashlib.sha256(image).hexdigest()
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

    def binary(self, directory=None):
        directory = directory or self.entries[0]['native']['directory']
        return self.index_path.parent / directory / f'lib{directory}.dylib'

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

    def invoke(self, argument, path, snapshot=True):
        before = self.snapshot(self.root) if snapshot else None
        result = subprocess.run([str(self.executable), str(argument), str(path)],
                                check=True, capture_output=True, text=True, timeout=3)
        if snapshot:
            self.assertEqual(self.snapshot(self.root), before, 'read-only review changed its inputs')
        return json.loads(result.stdout)

    def review(self, argument=None, catalog=None, snapshot=True):
        document = self.invoke(argument or self.root, catalog or self.catalog_path, snapshot)
        self.assertFalse(any(package['verified'] for package in document['packages']))
        self.assertTrue(all(package['directSDKHosts'] == 0 for package in document['packages']))
        return document

    def display(self, document):
        bundle = self.root / 'Catalog.bundle'
        bundle.mkdir(exist_ok=True)
        raw = document if isinstance(document, bytes) else json.dumps(document).encode()
        (bundle / RESOURCE.name).write_bytes(raw)
        return self.invoke('--display', self.root)

    def partial(self, rows, survivors, skipped, incomplete=0):
        result = self.display({'schemaVersion': 1, 'entries': rows})
        self.assertNotIn('error', result)
        self.assertFalse(result['strict'])
        self.assertFalse(result['complete'])
        self.assertCountEqual(result['entries'], [row['id'] for row in survivors])
        self.assertEqual(result['visible'], result['entries'])
        self.assertEqual((result['skipped'], result['incomplete']), (skipped, incomplete))
        self.assertIn(f'{skipped} skipped', result['warning'])
        self.assertIn(f'{incomplete} with missing details', result['warning'])
        self.assertIn('Read-only', result['warning'])
        self.assertEqual(result['packages'], [])
        self.assertEqual(result['resolved'], [])
        self.assertEqual(result['index'], 'disabled')
        self.assertEqual(result['comparison'], 'mismatch')

    def test_first_record_failure_cannot_grant_packages_or_index_agreement(self):
        # A matching package and a matching index would both be visible if the bad row were silently dropped.
        native = self.entries[0]['native']
        directory = native['directory']
        built = self.root / 'build' / native['group'] / directory
        shutil.copytree(self.index_path.parent / directory, built)
        complete = self.display(self.catalog)
        self.assertTrue(complete['strict'] and complete['complete'])
        self.assertEqual(complete['index'], 'match')
        self.assertEqual(complete['verified'], [native['id']])
        self.partial([None, *self.entries], self.entries, 1)

    def test_bad_middle_record_preserves_both_neighbors(self):
        first, last = self.entries
        bad = dict(first, id='broken', name=42, packages=[])
        del bad['native']
        self.partial([first, bad, last], self.entries, 1)
        del bad['name']
        self.partial([bad, first, last], self.entries, 1)
        self.partial([first, bad, last], self.entries, 1)

    def test_missing_display_metadata_keeps_the_record_read_only(self):
        first, last = self.entries
        minimal = {key: first[key] for key in ('id', 'kind', 'name', 'sourceURLs', 'native')}
        self.partial([minimal, last], self.entries, 0, 1)
        self.partial([minimal, False, last], self.entries, 1, 1)
        middle = dict(first, id='middle', packages=[], bundleIds=[])
        del middle['native'], middle['aliases']
        rows = [first, middle, last]
        self.partial(rows, rows, 0, 1)

    def test_duplicate_claims_exclude_every_owner_even_if_one_is_malformed(self):
        first, last = self.entries
        duplicate = dict(first, packages=[], name='Another owner')
        del duplicate['native']
        for claim in (duplicate, {'id': first['id']}, {'id': ' ' + first['id']},
                      {'native': {'id': first['native']['id']}},
                      {'native': {'directory': first['native']['directory'].lower()}},
                      {'packages': [{'bundleId': first['packages'][0]['bundleId']}]}):
            for rows in ([claim, last, first], [first, last, claim]):
                with self.subTest(claim=claim, bad_first=rows[0] is claim):
                    self.partial(rows, [last], 2)

    def test_no_usable_rows_is_an_explicit_failure(self):
        for rows in ([None, 2, {'id': 'broken'}], [*self.entries, *self.entries]):
            result = self.display({'schemaVersion': 1, 'entries': rows})
            self.assertFalse(result['strict'])
            self.assertIn(f'{len(rows)} rejected', result['error'])
            self.assertNotIn('entries', result)

    def test_malformed_or_ambiguous_structure_is_not_recovered(self):
        raw = json.dumps(self.catalog).encode()
        for document in ([], {}, {'schemaVersion': 2, 'entries': self.entries},
                         {'schemaVersion': True, 'entries': self.entries}, {'schemaVersion': 1, 'entries': {}},
                         {'schemaVersion': 1, 'entries': []}, raw[:-1], raw[:-2] + b',]}',
                         raw.replace(b'"entries":', b'"entries": [], "entries":', 1),
                         raw.replace(b'"id":', b'"\\u0069d": "other", "id":', 1)):
            with self.subTest(document=str(document)[:64]):
                result = self.display(document)
                self.assertFalse(result['strict'])
                self.assertTrue(result['error'])
                self.assertNotIn('entries', result)

    def test_invalid_sources_and_identities_are_never_displayed(self):
        first, last = self.entries
        for urls in ([], None, ['http://github.com/org/project'], ['https://github.com.invalid/a/b'],
                     ['https://user@github.com/a/b'], ['https://github.com:443/a/b'], ['https://github.com/'],
                     [first['sourceURLs'][0], 'file:///tmp/local']):
            with self.subTest(urls=urls):
                self.partial([dict(first, sourceURLs=urls), last], [last], 1)
        for fields in ({'id': ' '}, {'name': ''}, {'kind': 'excluded'}, {'kind': 'unknown'},
                       {'native': dict(first['native'], directory='../outside')}, {'aliases': 1}):
            with self.subTest(fields=list(fields)):
                self.partial([dict(first, **fields), last], [last], 1)

    def test_complete_bundled_catalog_preserves_candidates_and_exclusions(self):
        raw = RESOURCE.read_bytes()
        entries = json.loads(raw)['entries']
        result = self.display(raw)
        self.assertTrue(result['strict'] and result['complete'])
        self.assertEqual((result['skipped'], result['incomplete'], result['warning']), (0, 0, ''))
        self.assertCountEqual(result['entries'], [row['id'] for row in entries])
        self.assertCountEqual(result['visible'], [row['id'] for row in entries if row['kind'] == 'candidate'])
        self.assertCountEqual(result['packages'], [row['native']['id'] for row in self.entries])

    def mismatch(self):
        result = self.review()
        self.assertEqual(result['status'], 'mismatch')
        return result

    def one_mismatch(self, reason):
        result = self.mismatch()
        first, second = (entry['native']['id'] for entry in self.entries)
        modules = {row['id']: row for row in result['modules']}
        self.assertEqual({key: row['status'] for key, row in modules.items()},
                         {first: 'mismatch', second: 'match'})
        self.assertIn(reason, modules[first]['detail'])
        self.assertEqual(modules[first]['binarySHA256'], self.index['modules'][0]['binarySHA256'])

    def test_complete_index_matches_without_verification_or_installable_packages(self):
        result = self.review()
        self.assertEqual(result['status'], 'match')
        self.assertEqual({row['id'] for row in result['modules']}, {row['native']['id'] for row in self.entries})
        self.assertTrue(all(row['status'] == 'match' for row in result['modules']))
        self.assertEqual({row['id'] for row in result['packages']}, {row['native']['id'] for row in self.entries})
        self.assertTrue(all(row['sourceOnly'] for row in result['packages']))
        for entry in self.entries:
            self.assertFalse(self.binary(entry['native']['directory']).stat().st_mode & 0o111)

    def test_matching_claims_cannot_replace_missing_files(self):
        for entry in self.entries:
            self.binary(entry['native']['directory']).unlink()
        result = self.mismatch()
        self.assertEqual([row['status'] for row in result['modules']], ['mismatch', 'mismatch'])
        self.assertTrue(all(row['sourceOnly'] for row in result['packages']))
        self.assertFalse(list(self.root.rglob('*.dylib')))

    def test_missing_index_is_distinct_and_not_generated(self):
        self.index_path.unlink()
        result = self.review()
        self.assertEqual(result['status'], 'missing')
        self.assertEqual(result['modules'], [])
        self.assertTrue(all(row['sourceOnly'] for row in result['packages']))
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

    def test_unknown_path_claims_do_not_redirect_file_reads(self):
        self.index['sourceRoot'] = '/outside'
        self.index['modules'][0].update(manifestPath='/outside/module.json', binaryPath='/outside/image',
                                        group='../../outside')
        self.save()
        self.assertEqual(self.review()['status'], 'match')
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

    def test_missing_indexed_binary_cannot_use_an_alternate_path(self):
        image = self.binary()
        native = self.entries[0]['native']
        other = self.root / 'build' / native['group'] / native['directory'] / image.name
        other.parent.mkdir(parents=True)
        image.rename(other)
        self.index['modules'][0]['binaryPath'] = str(other)
        self.save()
        self.one_mismatch('Indexed binary is missing')

    def test_one_substituted_file_preserves_other_results_and_index_claims(self):
        self.binary().write_bytes(self.binary(self.entries[1]['native']['directory']).read_bytes())
        self.one_mismatch('Indexed binary SHA-256 differs')

    def test_full_digest_includes_the_last_chunk_and_rejects_empty_files(self):
        for data in (b'x' * 262_144 + b'y', b''):
            with self.subTest(size=len(data)):
                self.binary().write_bytes(data)
                digest = hashlib.sha256(data).hexdigest()
                self.entries[0]['native']['verification']['binarySHA256'] = digest
                self.index['modules'][0]['binarySHA256'] = digest
                self.save()
                if data:
                    self.assertEqual(self.review()['status'], 'match')
                    self.binary().write_bytes(data[:-1] + b'z')
                    self.one_mismatch('Indexed binary SHA-256 differs')
                else:
                    self.one_mismatch('empty')

    def test_indexed_binary_links_and_non_regular_files_fail_without_blocking(self):
        image = self.binary()
        original = image.with_suffix('.data')
        image.rename(original)
        for kind in ('symlink', 'dangling', 'hardlink', 'directory', 'fifo'):
            with self.subTest(kind=kind):
                if kind == 'symlink':
                    image.symlink_to(original)
                elif kind == 'dangling':
                    image.symlink_to(self.root / 'absent')
                elif kind == 'hardlink':
                    os.link(original, image)
                elif kind == 'directory':
                    image.mkdir()
                else:
                    os.mkfifo(image)
                try:
                    self.one_mismatch('Indexed binary')
                finally:
                    if kind == 'directory':
                        image.rmdir()
                    else:
                        image.unlink()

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
        self.one_mismatch('No current catalog binary hash')

    def test_history_cannot_override_current_file_or_catalog_evidence(self):
        proof = self.entries[0]['native']['verification']
        old = b'non-executable historical fixture\n'
        historical = hashlib.sha256(old).hexdigest()
        proof['historicalFixture'] = {'manifestSHA256': proof['manifestSHA256'], 'binarySHA256': historical}
        self.save()
        self.assertEqual(self.review()['status'], 'match')
        self.binary().write_bytes(old)
        self.one_mismatch('Indexed binary SHA-256 differs')
        self.index['modules'][0]['binarySHA256'] = historical
        self.save()
        self.one_mismatch('Binary hash claim differs from the catalog')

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
        self.assertEqual(self.review()['status'], 'match')
        self.index_path.write_bytes(data + b' ')
        self.mismatch()

    def test_manifest_byte_limit_accepts_exact_boundary_then_rejects_one_more(self):
        data = self.manifests()[0].read_bytes()
        data += b' ' * (262_144 - len(data))
        self.rebind_manifest(data)
        self.assertEqual(self.review()['status'], 'match')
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
