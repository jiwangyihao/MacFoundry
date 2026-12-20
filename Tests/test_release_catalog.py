# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Offline integrity tests; every packaged image is non-executable text, never loaded."""
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release_catalog', ROOT / 'Scripts/check_release_catalog.py')
catalog_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog_check)

FIXTURE_COMMIT = '1' * 40


def fixture_provenance(root, commit=FIXTURE_COMMIT):
    """Independent v1 encoder for inert test data only; never stamp real build outputs."""
    directories = ('Scripts', 'Runtime', 'SDK', 'Modules', 'Sources', 'Verification',
                   'Native', 'Apps', 'docs', 'WebExtensions')
    files = ('README.md', 'README.zh-CN.md', 'LICENSE', 'Makefile', 'VERSION')
    if (root / 'SDK').is_dir():
        files += ('Tests/test_sdk_contract.py', 'Tests/test_sdk_v1_hooks.py',
                  'Tests/sdk_observer_host.c', 'Tests/sdk_v070_layout.c')
    skipped = {'__pycache__', '.git', 'build', '.build', '.venv', 'node_modules', '.DS_Store'}
    inventory = {}
    for name in directories + files:
        path = root / name
        if not path.exists() and not path.is_symlink():
            continue
        paths = [path, *path.rglob('*')] if name in directories else [path]
        for item in paths:
            relative = item.relative_to(root)
            if any(part in skipped for part in relative.parts):
                continue
            if item.is_symlink():
                value = ('link', os.readlink(item))
            elif item.is_dir():
                value = ('directory',)
            elif item.suffix not in {'.pyc', '.pyo', '.o', '.d'}:
                value = ('file', hashlib.sha256(item.read_bytes()).hexdigest(), bool(item.stat().st_mode & 0o111))
            else:
                continue
            inventory[relative.as_posix()] = value
    digest = hashlib.sha256(b'MacFoundry release source identity v1\n')
    for name, value in sorted(inventory.items()):
        digest.update(json.dumps([name, *value], ensure_ascii=True, separators=(',', ':')).encode('ascii') + b'\n')
    return {'schemaVersion': 1, 'sourceCommit': commit, 'sourceSHA256': digest.hexdigest()}


class CatalogFixture:
    """Shared metadata-only fixture, independent of builders, signatures and native tools."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / catalog_check.RESOURCE
        self.index = self.root / catalog_check.INDEX
        self.path.parent.mkdir(parents=True)
        self.document = {'schemaVersion': 1, 'entries': []}
        for directory in ('Afloat', 'FFS'):
            source = ROOT / 'Modules' / directory / 'module.json'
            destination = self.root / 'Modules' / directory / 'module.json'
            destination.parent.mkdir(parents=True)
            shutil.copyfile(source, destination)
            (destination.parent / 'source.txt').write_text('non-executable source identity fixture: ' + directory + '\n')
            manifest = json.loads(destination.read_bytes())
            self.document['entries'].append({
                'id': 'history-' + directory, 'kind': 'candidate',
                'native': {'id': manifest['id'], 'directory': directory, 'group': 'fixture-group',
                           'verification': {'manifestSHA256': hashlib.sha256(destination.read_bytes()).hexdigest(),
                                            'binaryVerification': catalog_check.INDEX.as_posix()}}})
        self.write_catalog()

    def write_catalog(self, document=None):
        self.path.write_text(json.dumps(self.document if document is None else document, indent=2) + '\n')

    def snapshot(self):
        result = {}
        for path in self.root.rglob('*'):
            key = str(path.relative_to(self.root))
            if path.is_symlink():
                result[key] = (os.readlink(path), path.lstat().st_mtime_ns)
            elif path.is_file():
                result[key] = (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode)
        return result

    def add_index(self):
        rows = []
        for entry in self.document['entries']:
            native = entry['native']
            directory = native['directory']
            source = self.root / 'Modules' / directory / 'module.json'
            manifest = json.loads(source.read_bytes())
            package = self.index.parent / directory
            package.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, package / 'module.json')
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
        index = {'schemaVersion': 1, 'modules': rows, 'provenance': fixture_provenance(self.root)}
        self.index.write_text(json.dumps(index))
        return index

    def release(self):
        self.add_index()
        self.version = 'v1.2.3'
        self.prefix = f'MacFoundry-{self.version}-macos-arm64'
        (self.root / 'VERSION').write_text('1.2.3\n')
        self.app = self.root / 'build/manager-app/MacFoundry.app'
        contents = self.app / 'Contents'
        (contents / 'Resources').mkdir(parents=True)
        (contents / 'MacOS').mkdir()
        (contents / 'Resources/EcosystemCatalog.json').write_bytes(self.path.read_bytes())
        (contents / 'Info.plist').write_bytes(plistlib.dumps({
            'CFBundleIdentifier': 'com.macfoundry.Manager', 'CFBundleExecutable': 'MacFoundry',
            'CFBundleShortVersionString': '1.2.3', 'CFBundleVersion': '123'}))
        (contents / 'MacOS/MacFoundry').write_bytes(b'non-executable App digest fixture\n')
        self.stage = self.root / 'archive-input'
        self.stage.mkdir()
        for relative in (Path('Modules'), catalog_check.RESOURCE.parent, catalog_check.INDEX.parent):
            shutil.copytree(self.root / relative, self.stage / relative)
        shutil.copytree(self.app, self.stage / 'MacFoundry.app')
        shutil.copyfile(self.root / 'VERSION', self.stage / 'VERSION')
        for name in ('README.md', 'README.zh-CN.md', 'LICENSE', 'SDK/include/metadata.txt', 'Scripts/macfoundry'):
            path = self.stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('non-executable release metadata: ' + name + '\n')
        (self.stage / 'Scripts/ewctl').symlink_to('macfoundry')
        # Source and packaged inputs share only inert metadata and trusted Python source.
        for name in ('README.md', 'README.zh-CN.md', 'LICENSE'):
            shutil.copyfile(self.stage / name, self.root / name)
        for directory in ('Scripts', 'SDK'):
            shutil.copytree(self.stage / directory, self.root / directory, symlinks=True)
        for name in ('Scripts/check_release_catalog.py', 'Scripts/package_release.py'):
            for root in (self.root, self.stage):
                shutil.copyfile(ROOT / name, root / name)
        for name in ('Runtime/ew_framework/__init__.py', 'Tests/test_sdk_contract.py',
                     'Tests/test_sdk_v1_hooks.py', 'Tests/sdk_observer_host.c', 'Tests/sdk_v070_layout.c'):
            for root in (self.root, self.stage):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('non-executable release dependency fixture\n')
        index = json.loads(self.index.read_bytes())
        index['provenance'] = fixture_provenance(self.root)
        self.index.write_text(json.dumps(index))
        shutil.copyfile(self.index, self.stage / catalog_check.INDEX)
        self.volume = self.root / 'mounted-volume'
        self.volume.mkdir()
        shutil.copytree(self.stage, self.volume / 'CLI-SDK', symlinks=True,
                        ignore=shutil.ignore_patterns('MacFoundry.app'))
        shutil.copytree(self.app, self.volume / 'MacFoundry.app')
        for name in ('README.md', 'README.zh-CN.md', 'LICENSE'):
            shutil.copyfile(self.stage / name, self.volume / name)
        self.artifacts = self.root / 'dist'
        self.artifacts.mkdir()
        self.archive = self.artifacts / (self.prefix + '.tar.gz')
        self.dmg = self.artifacts / (self.prefix + '.dmg')
        self.dmg.write_bytes(b'inert DMG identity fixture; no filesystem image\n')
        self.pack()
        return self

    def pack(self):
        with tarfile.open(self.archive, 'w:gz') as bundle:
            bundle.add(self.stage, arcname=self.prefix)
        self.sums()

    def sums(self):
        (self.artifacts / 'SHA256SUMS.txt').write_text(''.join(
            f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n'
            for path in sorted((self.archive, self.dmg))))

    def check_release(self):
        return catalog_check.check_release_artifacts(self.root, artifacts_dir=self.artifacts,
                                                     version=self.version, app=self.app, dmg_root=self.volume,
                                                     expected_commit=FIXTURE_COMMIT)


class ReleaseCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = CatalogFixture(temporary.name)
        self.root, self.path = self.fixture.root, self.fixture.path
        self.document, self.index = self.fixture.document, self.fixture.index

    def write_catalog(self, document=None):
        self.fixture.write_catalog(document)

    def check(self, **kwargs):
        return catalog_check.check_catalog(self.root, **kwargs)

    def snapshot(self):
        return self.fixture.snapshot()

    def add_index(self):
        return self.fixture.add_index()

    def test_source_only_requires_explicit_opt_in_and_never_invents_binary_evidence(self):
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, 'index.json'):
            self.check()
        self.assertEqual(self.check(source_only=True), (len(self.document['entries']), False))
        self.assertEqual(self.document['entries'][1]['native']['id'], 'com.macfoundry.ffs-zoom')
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / 'build').exists())

    def test_cli_defaults_to_strict_and_rejects_ambiguous_or_release_source_only_modes(self):
        base = ['--repo-root', str(self.root)]
        with contextlib.redirect_stderr(io.StringIO()) as output:
            for flags in ([], ['--require-index']):
                with self.subTest(flags=flags), self.assertRaises(SystemExit) as error:
                    catalog_check.main(base + flags)
                self.assertEqual(error.exception.code, 1)
            self.assertEqual(catalog_check.main(base + ['--source-only']), 0)
            for flags in (['--source-only', '--require-index'],
                          ['--artifacts-dir', str(self.root)],
                          ['--source-only', '--app', str(self.root / 'MacFoundry.app')]):
                with self.subTest(flags=flags), self.assertRaises(SystemExit) as error:
                    catalog_check.main(base + flags)
                self.assertNotEqual(error.exception.code, 0)
        self.assertIn('explicit source metadata only', output.getvalue())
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

    def test_missing_index_cannot_downgrade_partial_output_even_with_source_only(self):
        self.add_index()
        self.index.unlink()
        before = self.snapshot()
        for source_only in (False, True):
            with self.subTest(source_only=source_only), self.assertRaisesRegex(ValueError, 'index.json'):
                self.check(source_only=source_only)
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
            self.check(source_only=True)

    def test_linked_source_or_app_resource_is_rejected(self):
        self.add_index()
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
        self.add_index()
        app = self.root / 'MacFoundry.app'
        resource = app / 'Contents/Resources/EcosystemCatalog.json'
        resource.parent.mkdir(parents=True)
        resource.write_bytes(self.path.read_bytes())
        before = self.snapshot()
        self.assertEqual(self.check(app=app), (len(self.document['entries']), True))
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


class ReleaseSourceIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = CatalogFixture(temporary.name)
        self.index = self.fixture.add_index()

    def check(self, **kwargs):
        return catalog_check.check_catalog(self.fixture.root, expected_commit=FIXTURE_COMMIT, **kwargs)

    def test_identity_matches_independent_encoding_without_writing_or_executing(self):
        before = self.fixture.snapshot()
        self.assertEqual(self.check(), (2, True))
        self.assertEqual(self.fixture.snapshot(), before)
        self.assertTrue(all(not path.stat().st_mode & 0o111
                            for path in self.fixture.index.parent.rglob('*') if path.is_file()))

    def test_missing_malformed_and_old_provenance_is_rejected_read_only(self):
        valid = self.index['provenance']
        cases = [None, [], {}, dict(valid, schemaVersion=True), dict(valid, schemaVersion=2),
                 dict(valid, sourceCommit='2' * 40), dict(valid, sourceCommit=FIXTURE_COMMIT[:7]),
                 dict(valid, sourceSHA256='0' * 64), dict(valid, sourceSHA256='A' * 64),
                 dict(valid, sourceSHA256=None), dict(valid, unexpected='field')]
        cases += [{key: value for key, value in valid.items() if key != missing} for missing in valid]
        for provenance in cases:
            with self.subTest(provenance=provenance):
                changed = dict(self.index)
                if provenance is None:
                    del changed['provenance']
                else:
                    changed['provenance'] = provenance
                self.fixture.index.write_text(json.dumps(changed))
                before = self.fixture.snapshot()
                with self.assertRaisesRegex(ValueError, 'provenance|sourceCommit|sourceSHA256'):
                    self.check()
                self.assertEqual(self.fixture.snapshot(), before)

    def test_retagged_old_source_bytes_modes_additions_and_deletions_cannot_match(self):
        path = self.fixture.root / 'Modules/FFS/source.txt'
        original, metadata = path.read_bytes(), path.stat()
        for change in ('bytes', 'mode', 'missing', 'extra'):
            with self.subTest(change=change):
                extra = path.with_name('extra.txt')
                if change == 'bytes':
                    path.write_bytes(original + b'old source content\n')
                elif change == 'mode':
                    path.chmod(0o700)
                elif change == 'missing':
                    path.unlink()
                else:
                    extra.write_text('non-executable unrecorded source fixture\n')
                if path.exists():
                    os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
                before = self.fixture.snapshot()
                with self.assertRaisesRegex(ValueError, 'sourceSHA256'):
                    self.check()
                self.assertEqual(self.fixture.snapshot(), before)
                path.write_bytes(original)
                path.chmod(metadata.st_mode & 0o777)
                if extra.exists():
                    extra.unlink()

    def test_only_declared_cache_and_output_exclusions_ignore_content_not_timestamps(self):
        source = self.fixture.root / 'Modules/FFS/source.txt'
        os.utime(source, ns=(1_000_000_000, 1_000_000_000))
        for name in ('Modules/FFS/build/cache.txt', 'SDK/.build/cache.txt',
                     'Modules/FFS/__pycache__/cache.pyc', 'Modules/FFS/cache.o'):
            path = self.fixture.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('non-executable ignored output fixture\n')
        # The new SDK root itself is source identity, even if it contains only output.
        with self.assertRaisesRegex(ValueError, 'sourceSHA256'):
            self.check()
        shutil.rmtree(self.fixture.root / 'SDK')
        self.assertEqual(self.check(), (2, True))

    def test_trusted_commit_is_explicit_full_and_never_read_from_the_index(self):
        for commit in ('', '1' * 7, 'A' * 40, 'g' * 40, '1' * 39, '1' * 41, None):
            with self.subTest(commit=commit), self.assertRaisesRegex(ValueError, 'trusted source commit'):
                catalog_check.check_release_artifacts(self.fixture.root, artifacts_dir=self.fixture.root,
                                                     version='v1.2.3', app=self.fixture.root,
                                                     dmg_root=self.fixture.root, expected_commit=commit)
        for kwargs in ({'source_only': True}, {'catalog': self.fixture.path}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, 'no source-only/alternate catalog'):
                self.check(**kwargs)


class ReleaseArtifactTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def fixture(self, name='fixture'):
        return CatalogFixture(self.root / name).release()

    def test_existing_tar_and_mounted_volume_match_read_only_including_safe_cli_link(self):
        fixture = self.fixture()
        before = fixture.snapshot()
        self.assertEqual(fixture.check_release(), (2, True))
        self.assertEqual(fixture.snapshot(), before)
        self.assertFalse((fixture.app / 'Contents/MacOS/MacFoundry').stat().st_mode & 0o111)

    def test_final_cli_requires_every_argument_and_never_allows_source_only(self):
        fixture = self.fixture()
        base = ['--repo-root', str(fixture.root), '--require-index', '--app', str(fixture.app),
                '--artifacts-dir', str(fixture.artifacts), '--version', fixture.version,
                '--dmg-root', str(fixture.volume), '--expected-commit', FIXTURE_COMMIT]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(catalog_check.main(base), 0)
            for flag in ('--app', '--artifacts-dir', '--version', '--dmg-root', '--expected-commit'):
                changed = base.copy()
                position = changed.index(flag)
                del changed[position:position + 2]
                with self.subTest(flag=flag), self.assertRaises(SystemExit) as error:
                    catalog_check.main(changed)
                self.assertEqual(error.exception.code, 2)
            changed = [value for value in base if value != '--require-index'] + ['--source-only']
            with self.assertRaises(SystemExit) as error:
                catalog_check.main(changed)
            self.assertEqual(error.exception.code, 2)

    def test_source_tar_and_mounted_cli_each_require_complete_index_and_files(self):
        for location in ('source', 'tar', 'volume'):
            for missing in ('tree', 'index.json', 'FFS/module.json', 'FFS/libFFS.dylib'):
                with self.subTest(location=location, missing=missing):
                    fixture = self.fixture(location + '-' + missing.replace('/', '-'))
                    root = {'source': fixture.root, 'tar': fixture.stage,
                            'volume': fixture.volume / 'CLI-SDK'}[location]
                    path = root / catalog_check.INDEX.parent
                    if missing == 'tree':
                        shutil.rmtree(path)
                    else:
                        (path / missing).unlink()
                    if location == 'tar':
                        fixture.pack()
                    before = fixture.snapshot()
                    with self.assertRaisesRegex(ValueError, 'metadata input'):
                        fixture.check_release()
                    self.assertEqual(fixture.snapshot(), before)

    def test_each_release_tree_independently_rejects_old_or_missing_source_identity(self):
        for location in ('source', 'tar', 'volume'):
            for change in ('old-commit', 'old-digest', 'missing-provenance', 'schemaVersion', 'sourceCommit', 'sourceSHA256'):
                with self.subTest(location=location, change=change):
                    fixture = self.fixture(location + '-' + change)
                    root = {'source': fixture.root, 'tar': fixture.stage,
                            'volume': fixture.volume / 'CLI-SDK'}[location]
                    path = root / catalog_check.INDEX
                    index = json.loads(path.read_bytes())
                    if change == 'old-commit':
                        index['provenance']['sourceCommit'] = '2' * 40
                    elif change == 'old-digest':
                        index['provenance']['sourceSHA256'] = '0' * 64
                    elif change == 'missing-provenance':
                        del index['provenance']
                    else:
                        del index['provenance'][change]
                    path.write_text(json.dumps(index))
                    if location == 'tar':
                        fixture.pack()
                    before = fixture.snapshot()
                    with self.assertRaisesRegex(ValueError, 'provenance|sourceCommit|sourceSHA256'):
                        fixture.check_release()
                    self.assertEqual(fixture.snapshot(), before)

    def test_source_content_is_rehashed_from_each_existing_release_tree(self):
        for location in ('source', 'tar', 'volume'):
            for name in ('Modules/FFS/source.txt', 'SDK/include/metadata.txt', 'Scripts/macfoundry'):
                with self.subTest(location=location, name=name):
                    fixture = self.fixture(location + '-' + name.replace('/', '-'))
                    root = {'source': fixture.root, 'tar': fixture.stage,
                            'volume': fixture.volume / 'CLI-SDK'}[location]
                    path = root / name
                    original = path.stat()
                    path.write_bytes(path.read_bytes() + b'old inert source fixture\n')
                    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
                    if location == 'tar':
                        fixture.pack()
                    before = fixture.snapshot()
                    with self.assertRaisesRegex(ValueError, 'sourceSHA256'):
                        fixture.check_release()
                    self.assertEqual(fixture.snapshot(), before)

    def test_mutually_matching_old_indexes_and_sources_do_not_override_trusted_commit(self):
        fixture = self.fixture()
        for root in (fixture.root, fixture.stage, fixture.volume / 'CLI-SDK'):
            path = root / catalog_check.INDEX
            index = json.loads(path.read_bytes())
            index['provenance']['sourceCommit'] = '2' * 40
            path.write_text(json.dumps(index))
        fixture.pack()
        with self.assertRaisesRegex(ValueError, 'sourceCommit'):
            fixture.check_release()

    def test_actual_package_hashes_are_checked_in_tar_and_mounted_cli(self):
        for location in ('tar', 'volume'):
            for name in ('module.json', 'libFFS.dylib'):
                with self.subTest(location=location, name=name):
                    fixture = self.fixture(location + '-' + name)
                    root = fixture.stage if location == 'tar' else fixture.volume / 'CLI-SDK'
                    path = root / catalog_check.INDEX.parent / 'FFS' / name
                    path.write_bytes(path.read_bytes() + b'tampered\n')
                    if location == 'tar':
                        fixture.pack()
                    with self.assertRaisesRegex(ValueError, 'Stale packaged|does not match file'):
                        fixture.check_release()

    def test_mounted_sdk_payload_and_app_bytes_or_modes_cannot_differ_from_tar_or_signed_input(self):
        for location, name, change in (
                ('volume/CLI-SDK', 'SDK/include/metadata.txt', 'bytes'),
                ('volume', 'MacFoundry.app/Contents/MacOS/MacFoundry', 'bytes'),
                ('volume', 'MacFoundry.app/Contents/MacOS/MacFoundry', 'mode'),
                ('tar', 'MacFoundry.app/Contents/MacOS/MacFoundry', 'bytes'),
                ('volume/CLI-SDK', 'unexpected.txt', 'bytes')):
            with self.subTest(location=location, name=name, change=change):
                fixture = self.fixture(str(len(list(self.root.iterdir()))))
                root = fixture.stage if location == 'tar' else fixture.volume
                if location == 'volume/CLI-SDK':
                    root /= 'CLI-SDK'
                path = root / name
                if change == 'mode':
                    path.chmod(0o755)
                else:
                    path.write_bytes(b'different metadata payload\n')
                if location == 'tar':
                    fixture.pack()
                with self.assertRaisesRegex(ValueError, 'differs'):
                    fixture.check_release()

    def test_versions_and_app_catalogs_must_match_without_repair(self):
        for location in ('source', 'tar', 'volume'):
            for field in ('version', 'catalog', 'release-version'):
                with self.subTest(location=location, field=field):
                    fixture = self.fixture(location + '-' + field)
                    root = {'source': fixture.root, 'tar': fixture.stage,
                            'volume': fixture.volume / 'CLI-SDK'}[location]
                    app = {'source': fixture.app, 'tar': fixture.stage / 'MacFoundry.app',
                           'volume': fixture.volume / 'MacFoundry.app'}[location]
                    if field == 'version':
                        path = app / 'Contents/Info.plist'
                        info = plistlib.loads(path.read_bytes())
                        info['CFBundleShortVersionString'] = '9.9.9'
                        path.write_bytes(plistlib.dumps(info))
                    elif field == 'catalog':
                        path = app / 'Contents/Resources/EcosystemCatalog.json'
                        path.write_bytes(path.read_bytes() + b'\n')
                    else:
                        (root / 'VERSION').write_text('9.9.9\n')
                    if location == 'tar':
                        fixture.pack()
                    before = fixture.snapshot()
                    with self.assertRaisesRegex(ValueError, 'version|VERSION|never repair'):
                        fixture.check_release()
                    self.assertEqual(fixture.snapshot(), before)

    def test_checksum_manifest_requires_both_existing_nonempty_artifacts_and_exact_digests(self):
        for change in ('missing-tar', 'missing-dmg', 'empty-tar', 'empty-dmg', 'changed-tar', 'changed-dmg',
                       'missing-sums', 'missing-row', 'extra-row', 'duplicate', 'wrong-digest', 'unsafe-name'):
            with self.subTest(change=change):
                fixture = self.fixture(change)
                sums = fixture.artifacts / 'SHA256SUMS.txt'
                lines = sums.read_text().splitlines(keepends=True)
                if change.startswith(('missing-', 'empty-', 'changed-')) and change.rsplit('-', 1)[-1] in ('tar', 'dmg'):
                    path = fixture.archive if change.endswith('-tar') else fixture.dmg
                    if change.startswith('missing-'):
                        path.unlink()
                    else:
                        path.write_bytes(b'' if change.startswith('empty-') else b'changed bytes')
                elif change == 'missing-sums':
                    sums.unlink()
                elif change == 'missing-row':
                    sums.write_text(lines[0])
                elif change == 'extra-row':
                    sums.write_text(''.join(lines) + '0' * 64 + '  extra.tar.gz\n')
                elif change == 'duplicate':
                    sums.write_text(''.join(lines) + lines[0])
                elif change == 'wrong-digest':
                    sums.write_text('0' * 64 + lines[0][64:] + lines[1])
                else:
                    sums.write_text('0' * 64 + '  ../outside\n' + lines[1])
                with self.assertRaises(ValueError):
                    fixture.check_release()

    def test_release_index_bytes_must_match_checked_source_even_if_semantically_equal(self):
        fixture = self.fixture()
        for root in (fixture.stage, fixture.volume / 'CLI-SDK'):
            index = root / catalog_check.INDEX
            index.write_bytes(index.read_bytes() + b'\n')
        fixture.pack()
        with self.assertRaisesRegex(ValueError, 'index differs'):
            fixture.check_release()

    def test_archive_paths_links_duplicates_and_special_files_never_escape_temporary_unpacking(self):
        attacks = ('parent', 'absolute', 'backslash', 'dot', 'other-root', 'duplicate', 'symlink',
                   'hardlink', 'directory-link', 'fifo', 'device', 'truncated')
        for attack in attacks:
            with self.subTest(attack=attack):
                fixture = self.fixture(attack)
                outside = self.root / 'outside'
                if attack == 'truncated':
                    fixture.archive.write_bytes(b'not a gzip archive')
                else:
                    with tarfile.open(fixture.archive, 'w:gz') as bundle:
                        root = tarfile.TarInfo(fixture.prefix)
                        root.type = tarfile.DIRTYPE
                        bundle.addfile(root)
                        member = tarfile.TarInfo(fixture.prefix + '/payload')
                        if attack == 'parent':
                            member.name = fixture.prefix + '/../../outside'
                        elif attack == 'absolute':
                            member.name = str(outside)
                        elif attack == 'backslash':
                            member.name = fixture.prefix + '/..\\outside'
                        elif attack == 'dot':
                            member.name = fixture.prefix + '/./payload'
                        elif attack == 'other-root':
                            member.name = 'unrelated/payload'
                        elif attack == 'duplicate':
                            bundle.addfile(member, io.BytesIO())
                        elif attack in ('symlink', 'directory-link'):
                            member.type = tarfile.SYMTYPE
                            member.linkname = '../../outside' if attack == 'symlink' else '.'
                        elif attack == 'hardlink':
                            member.type = tarfile.LNKTYPE
                            member.linkname = fixture.prefix + '/VERSION'
                        elif attack == 'fifo':
                            member.type = tarfile.FIFOTYPE
                        elif attack == 'device':
                            member.type = tarfile.CHRTYPE
                        bundle.addfile(member, io.BytesIO() if member.isfile() else None)
                        if attack == 'directory-link':
                            bundle.addfile(tarfile.TarInfo(fixture.prefix + '/payload/child'), io.BytesIO())
                fixture.sums()
                before = fixture.snapshot()
                with self.assertRaises((ValueError, tarfile.TarError)):
                    fixture.check_release()
                self.assertFalse(outside.exists())
                self.assertEqual(fixture.snapshot(), before)

    def test_mounted_payload_links_cannot_reach_outside_cli_sdk(self):
        fixture = self.fixture()
        path = fixture.volume / 'CLI-SDK/Scripts/ewctl'
        path.unlink()
        path.symlink_to(fixture.stage / 'Scripts/macfoundry')
        with self.assertRaisesRegex(ValueError, 'Unsafe release link'):
            fixture.check_release()


    def test_explicit_root_aliases_and_aliased_temporary_directory_use_physical_roots(self):
        fixture = self.fixture()
        alias = self.root / 'tmp-alias'
        alias.symlink_to(fixture.root, target_is_directory=True)
        self.assertEqual(catalog_check.check_release_artifacts(
            alias, artifacts_dir=alias / 'dist', version=fixture.version,
            app=alias / 'build/manager-app/MacFoundry.app', dmg_root=alias / 'mounted-volume',
            expected_commit=FIXTURE_COMMIT), (2, True))
        original = tempfile.TemporaryDirectory
        with mock.patch.object(catalog_check.tempfile, 'TemporaryDirectory',
                               side_effect=lambda **kwargs: original(dir=alias, **kwargs)):
            self.assertEqual(fixture.check_release(), (2, True))
        linked = fixture.volume / 'CLI-SDK' / catalog_check.INDEX.parent / 'FFS'
        shutil.rmtree(linked)
        linked.symlink_to(fixture.root / catalog_check.INDEX.parent / 'FFS', target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'linked|metadata input'):
            fixture.check_release()

    def test_unindexed_source_or_packaged_output_is_rejected_even_when_both_packages_match(self):
        for change in ('extra-file', 'extra-module', 'source-and-package-extra'):
            with self.subTest(change=change):
                fixture = self.fixture(change)
                roots = [fixture.stage, fixture.volume / 'CLI-SDK']
                if change == 'source-and-package-extra':
                    roots.append(fixture.root)
                for root in roots:
                    extra = root / catalog_check.INDEX.parent
                    if change == 'extra-module':
                        extra /= 'Unindexed/module.json'
                        extra.parent.mkdir()
                    else:
                        extra /= 'FFS/unindexed.dylib'
                    extra.write_bytes(b'inert unindexed payload\n')
                fixture.pack()
                with self.assertRaisesRegex(ValueError, 'Unindexed'):
                    fixture.check_release()

    def test_matching_packages_cannot_share_extra_modules_files_or_missing_runtime_dependencies(self):
        for change in ('extra-module', 'extra-runtime-file', 'missing-runtime', 'missing-cli', 'missing-sdk',
                       'missing-layout'):
            with self.subTest(change=change):
                fixture = self.fixture(change)
                for root in (fixture.stage, fixture.volume / 'CLI-SDK'):
                    if change.startswith('extra-'):
                        name = 'Modules/Unlisted/payload.dylib' if change == 'extra-module' else 'Runtime/extra.py'
                        path = root / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(b'inert unlisted payload\n')
                    else:
                        name = {'missing-runtime': 'Runtime/ew_framework/__init__.py',
                                'missing-cli': 'Scripts/macfoundry',
                                'missing-sdk': 'SDK/include/metadata.txt',
                                'missing-layout': 'Tests/sdk_v070_layout.c'}[change]
                        (root / name).unlink()
                        if change == 'missing-cli':
                            (root / 'Scripts/ewctl').unlink()
                fixture.pack()
                with self.assertRaisesRegex(ValueError, 'Release payload/source differs'):
                    fixture.check_release()

if __name__ == '__main__':
    unittest.main()
