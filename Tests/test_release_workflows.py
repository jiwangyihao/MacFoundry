# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Exercise release gates with inert compiler fixtures, no native mounts, credentials or remotes."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

import yaml

from Tests.test_release_catalog import CatalogFixture, FIXTURE_COMMIT, catalog_check, fixture_provenance

ROOT = Path(__file__).resolve().parents[1]


def workflow(filename):
    return yaml.safe_load((ROOT / '.github/workflows' / filename).read_text())


HOSTED = workflow('release.yml')
TRUSTED = workflow('release-signed.yml')


def job(flow):
    only_job, = flow['jobs'].values()
    return only_job


def steps(flow):
    return {s['id']: s for s in job(flow)['steps'] if 'id' in s}


class ReleaseAuthorityTests(unittest.TestCase):
    def test_automatic_jobs_cannot_publish_or_access_the_signing_environment(self):
        self.assertIn('push', HOSTED['on'])
        for flow in (HOSTED, workflow('ci.yml')):
            for spec in flow['jobs'].values():
                self.assertEqual(spec.get('permissions', flow['permissions']), {'contents': 'read'})
                self.assertTrue(spec['runs-on'].startswith(('macos-', 'ubuntu-')))
                self.assertNotIn('environment', spec)
        allowed_actions = {'actions/checkout', 'actions/upload-artifact'}
        for step in job(HOSTED)['steps']:
            if 'uses' in step:
                self.assertIn(step['uses'].split('@')[0], allowed_actions)
            self.assertFalse(step.get('env'))
        self.assertEqual(set(job(HOSTED)['env']), {'RELEASE_VERSION'})
        self.assertFalse(HOSTED.get('env'))

    def test_only_manual_dispatch_reaches_the_dedicated_signer(self):
        self.assertEqual(set(TRUSTED['on']), {'workflow_dispatch'})
        self.assertTrue(TRUSTED['on']['workflow_dispatch']['inputs']['version']['required'])
        self.assertFalse(TRUSTED['permissions'])
        signer = job(TRUSTED)
        guards = {tuple(shlex.split(term)) for term in signer['if'].split('&&')}
        self.assertIn(('github.event_name', '==', 'workflow_dispatch'), guards)
        self.assertIn(('github.ref_protected',), guards)
        self.assertIn(('github.ref', '==', 'refs/heads/main'), guards)
        self.assertTrue({'self-hosted', 'macOS', 'ARM64', 'macfoundry-signing'} <= set(signer['runs-on']))
        self.assertEqual(signer['environment'], 'macfoundry-signing')
        self.assertEqual(signer['permissions'], {'contents': 'write'})
        self.assertEqual(set(signer['env']), {'RELEASE_VERSION'})
        for step in signer['steps']:
            if 'uses' in step:
                self.assertEqual(step['uses'].split('@')[0], 'actions/checkout')
                self.assertFalse(step['with']['persist-credentials'])
                self.assertNotIn('ref', step['with'])
            self.assertFalse(step.get('continue-on-error'))
            self.assertNotIn('${{', step.get('run', ''), 'Inputs must cross the environment boundary')
        stages = steps(TRUSTED)
        for key, permitted_stage in [('CODESIGN_IDENTITY', 'build'), ('GH_TOKEN', 'publish')]:
            self.assertEqual([s.get('id') for s in signer['steps'] if key in s.get('env', {})], [permitted_stage])
        order = [list(stages).index(stage) for stage in
                 ('tag', 'catalog', 'build', 'verify', 'app-catalog', 'package', 'checksums', 'integrity', 'publish')]
        self.assertEqual(order, sorted(order))
        self.assertNotIn('if', stages['publish'], 'Publication must retain the default success() guard')

    def test_source_preflight_precedes_strict_artifact_checks(self):
        stages = steps(TRUSTED)
        self.assertEqual(stages['catalog']['run'], 'python3 Scripts/check_release_catalog.py --source-only')
        self.assertNotIn('continue-on-error', stages['catalog'])
        for stage in ('app-catalog', 'integrity'):
            with self.subTest(stage=stage):
                run = stages[stage]['run']
                self.assertIn('python3 Scripts/check_release_catalog.py --require-index', run)
                self.assertIn('--expected-commit "$GITHUB_SHA"', run)
                self.assertNotIn('--source-only', run)
                self.assertNotIn('continue-on-error', stages[stage])
        self.assertEqual(stages['build']['run'], 'make manager-app')
        self.assertEqual(stages['verify']['run'], 'make verify-manager-app')
        self.assertIn('--app build/manager-app/MacFoundry.app', stages['app-catalog']['run'])
        self.assertIn('--include-app build/manager-app/MacFoundry.app', stages['package']['run'])
        self.assertNotIn('unsigned', stages['package']['run'])

    def test_hosted_validation_remains_unsigned_and_has_no_publish_command(self):
        stages = steps(HOSTED)
        self.assertEqual(stages['build']['run'], 'make manager-app-unsigned')
        self.assertIn('--unsigned-validation', stages['package']['run'])
        self.assertIn('--include-app build/manager-app/unsigned/MacFoundry.app', stages['package']['run'])
        self.assertIn('LC_CODE_SIGNATURE', stages['inspect']['run'])
        self.assertNotIn('gh release', '\n'.join(s.get('run', '') for s in job(HOSTED)['steps']))
        upload, = [s['with'] for s in job(HOSTED)['steps'] if s.get('uses', '').split('@')[0] == 'actions/upload-artifact']
        self.assertIn('unsigned-validation', upload['name'])
        self.assertEqual(upload['if-no-files-found'], 'error')
        self.assertTrue(all('unsigned-validation' in line for line in upload['path'].splitlines()))


class ReleaseMetadataGateTests(unittest.TestCase):
    """Run the real gate commands on inert files; hdiutil and gh are local call sinks only."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = CatalogFixture(temporary.name).release()
        self.root = self.fixture.root
        for path in ('Scripts/check_release_catalog.py', 'Scripts/package_release.py'):
            destination = self.root / path
            destination.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / path, destination)
        self.runner_temp = self.root / 'runner-temp'
        self.runner_temp.mkdir()
        self.mount_log = self.root / 'mount-calls.jsonl'
        self.publish_log = self.root / 'publish-call.txt'
        self.mount_shim = self.root / 'metadata_mount.py'
        self.mount_shim.write_text('''import json, os, shutil, signal, sys
from pathlib import Path
args = sys.argv[1:]
operation = args[0]
if operation == 'attach':
    assert all(flag in args for flag in ('-readonly', '-nobrowse', '-noautoopen', '-mountpoint'))
    mount = Path(args[args.index('-mountpoint') + 1])
    assert Path(args[-1]).is_file()
else:
    assert operation == 'detach' and len(args) == 2
    mount = Path(args[1])
assert mount.parent == Path(os.environ['RUNNER_TEMP'])
with open(os.environ['MOUNT_LOG'], 'a') as log:
    log.write(json.dumps({'operation': operation, 'args': args, 'mount': str(mount)}) + '\\n')
failure = os.environ.get('MOUNT_FAILURE', '')
if operation == 'attach':
    if failure == 'attach-before':
        sys.exit(1)
    shutil.copytree(os.environ['METADATA_VOLUME'], mount, symlinks=True, dirs_exist_ok=True)
    if failure == 'attach-partial':
        sys.exit(1)
    if failure == 'signal':
        os.kill(os.getppid(), signal.SIGTERM)
else:
    if failure == 'detach':
        sys.exit(1)
    for path in mount.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
''')
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.root), 'PYTHONDONTWRITEBYTECODE': '1',
                    'RELEASE_VERSION': self.fixture.version, 'GITHUB_REPOSITORY': 'example/MacFoundry',
                    'GITHUB_SHA': FIXTURE_COMMIT,
                    'RUNNER_TEMP': str(self.runner_temp), 'METADATA_VOLUME': str(self.fixture.volume),
                    'MOUNT_LOG': str(self.mount_log), 'MOUNT_SHIM': str(self.mount_shim),
                    'METADATA_PYTHON': sys.executable, 'PUBLISH_LOG': str(self.publish_log)}
        self.prelude = '''hdiutil() { "$METADATA_PYTHON" "$MOUNT_SHIM" "$@"; }
gh() { printf '%s\\n' "$@" > "$PUBLISH_LOG"; }
'''

    def invoke(self, flow, stage, *, success=True, prelude=''):
        step = steps(flow)[stage]
        result = subprocess.run(['bash', '-eo', 'pipefail', '-c', self.prelude + prelude + step['run']],
                                cwd=self.root / step.get('working-directory', '.'), env=self.env,
                                text=True, capture_output=True, timeout=5)
        if success is not None:
            self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result

    def gates(self):
        # Fixtures replace already-produced inputs, not a build/signature/packager claim.
        # Each actual workflow command gets its own shell, including its EXIT cleanup.
        for stage in ('catalog', 'app-catalog', 'integrity', 'publish'):
            result = self.invoke(TRUSTED, stage, success=None)
            if result.returncode:
                return stage, result
        return None, result

    def mount_calls(self):
        return [json.loads(line) for line in self.mount_log.read_text().splitlines()] if self.mount_log.exists() else []

    def assert_unmounted(self):
        calls = self.mount_calls()
        self.assertEqual([call['operation'] for call in calls], ['attach', 'detach'])
        self.assertEqual(calls[0]['mount'], calls[1]['mount'])
        self.assertEqual(list(self.runner_temp.iterdir()), [])

    def test_complete_metadata_reaches_publish_only_after_readonly_inspection_and_detach(self):
        before = self.fixture.snapshot()
        stage, result = self.gates()
        self.assertIsNone(stage, result.stdout + result.stderr)
        self.assert_unmounted()
        publication = self.publish_log.read_text().splitlines()
        self.assertEqual(publication[:3], ['release', 'create', self.fixture.version])
        self.assertIn('--verify-tag', publication)
        self.assertIn(f'dist/{self.fixture.prefix}.tar.gz', publication)
        self.assertIn(f'dist/{self.fixture.prefix}.dmg', publication)
        after = self.fixture.snapshot()
        for name, metadata in before.items():
            self.assertEqual(after[name], metadata, name)

    def test_absent_tree_passes_only_preflight_and_partial_tree_fails_immediately(self):
        for change in ('entire-tree', 'index-only'):
            with self.subTest(change=change):
                if change == 'entire-tree':
                    shutil.rmtree(self.fixture.index.parent)
                else:
                    self.fixture.add_index()
                    self.fixture.index.unlink()
                stage, result = self.gates()
                expected = 'app-catalog' if change == 'entire-tree' else 'catalog'
                self.assertEqual(stage, expected, result.stdout + result.stderr)
                self.assertIn('index.json', result.stderr)
                self.assertFalse(self.publish_log.exists())
                self.assertEqual(self.mount_calls(), [])

    def test_source_preflight_still_rejects_unlisted_declaration_without_building(self):
        source = self.root / 'Modules/FFS/module.json'
        manifest = json.loads(source.read_bytes())
        manifest.update(id='com.macfoundry.not-in-catalog', entryDylib='libNotInCatalog.dylib')
        extra = self.root / 'Modules/NotInCatalog/module.json'
        extra.parent.mkdir()
        extra.write_text(json.dumps(manifest))
        result = self.invoke(TRUSTED, 'catalog', success=False)
        self.assertIn('Incomplete native catalog', result.stderr)
        self.assertFalse(self.publish_log.exists())
        self.assertEqual(self.mount_calls(), [])

    def test_each_actual_gate_rejects_old_missing_or_retagged_source_identity_independently(self):
        original = self.fixture.index.read_bytes()
        source = self.root / 'Modules/FFS/source.txt'
        content = source.read_bytes()
        for stage in ('app-catalog', 'integrity'):
            for change in ('old-commit', 'old-content', 'missing-provenance', 'sourceCommit', 'sourceSHA256', 'schemaVersion'):
                with self.subTest(stage=stage, change=change):
                    index = json.loads(original)
                    source.write_bytes(content)
                    if change == 'old-commit':
                        index['provenance']['sourceCommit'] = '2' * 40
                    elif change == 'old-content':
                        source.write_bytes(content + b'old inert source fixture\n')
                    elif change == 'missing-provenance':
                        del index['provenance']
                    else:
                        del index['provenance'][change]
                    self.fixture.index.write_text(json.dumps(index))
                    before = self.fixture.snapshot()
                    result = self.invoke(TRUSTED, stage, success=False)
                    self.assertRegex(result.stderr, 'provenance|sourceCommit|sourceSHA256')
                    after = self.fixture.snapshot()
                    for name, metadata in before.items():
                        self.assertEqual(after[name], metadata, name)
                    self.assertFalse(self.publish_log.exists())
                    if stage == 'integrity':
                        self.assert_unmounted()
                        self.mount_log.unlink()
                    else:
                        self.assertEqual(self.mount_calls(), [])
        source.write_bytes(content)
        self.fixture.index.write_bytes(original)

    def test_each_actual_gate_requires_the_workflow_trusted_sha_not_an_index_fallback(self):
        for stage in ('app-catalog', 'integrity'):
            for commit in ('', '1' * 7, 'A' * 40, '2' * 40):
                with self.subTest(stage=stage, commit=commit):
                    self.env['GITHUB_SHA'] = commit
                    result = self.invoke(TRUSTED, stage, success=False)
                    if stage == 'integrity' and not commit:
                        self.assertEqual(result.returncode, 2)
                        self.assertIn('--expected-commit', result.stderr)
                    else:
                        self.assertEqual(result.returncode, 1)
                        self.assertIn('trusted source commit', result.stderr)
                    self.assertFalse(self.publish_log.exists())
                    if stage == 'integrity':
                        self.assert_unmounted()
                        self.mount_log.unlink()
                    else:
                        self.assertEqual(self.mount_calls(), [])

    def test_actual_unpack_gate_rejects_matching_old_indexes_despite_earlier_passes(self):
        self.invoke(TRUSTED, 'catalog')
        self.invoke(TRUSTED, 'app-catalog')
        for root in (self.fixture.stage, self.fixture.volume / 'CLI-SDK'):
            path = root / catalog_check.INDEX
            index = json.loads(path.read_bytes())
            index['provenance']['sourceCommit'] = '2' * 40
            path.write_text(json.dumps(index))
        self.fixture.pack()
        result = self.invoke(TRUSTED, 'integrity', success=False)
        self.assertIn('sourceCommit', result.stderr)
        self.assert_unmounted()
        self.assertFalse(self.publish_log.exists())

    def test_stale_signed_app_catalog_stops_without_repair_or_publish(self):
        resource = self.fixture.app / 'Contents/Resources/EcosystemCatalog.json'
        resource.write_bytes(resource.read_bytes() + b'\n')
        future = self.fixture.path.stat().st_mtime_ns + 10_000_000_000
        os.utime(resource, ns=(future, future))
        before = self.fixture.snapshot()
        stage, result = self.gates()
        self.assertEqual(stage, 'app-catalog', result.stdout + result.stderr)
        self.assertIn('never repair a signed bundle', result.stderr)
        self.assertEqual(self.fixture.snapshot(), before)
        self.assertFalse(self.publish_log.exists())
        self.assertEqual(self.mount_calls(), [])

    def test_actual_workflow_rejects_index_absent_from_tar_and_unmounts(self):
        shutil.rmtree(self.fixture.stage / catalog_check.INDEX.parent)
        self.fixture.pack()
        stage, result = self.gates()
        self.assertEqual(stage, 'integrity', result.stdout + result.stderr)
        self.assertIn('index.json', result.stderr)
        self.assert_unmounted()
        self.assertFalse(self.publish_log.exists())

    def test_actual_workflow_rejects_index_absent_from_mounted_cli_and_unmounts(self):
        shutil.rmtree(self.fixture.volume / 'CLI-SDK' / catalog_check.INDEX.parent)
        stage, result = self.gates()
        self.assertEqual(stage, 'integrity', result.stdout + result.stderr)
        self.assertIn('index.json', result.stderr)
        self.assert_unmounted()
        self.assertFalse(self.publish_log.exists())

    def test_actual_workflow_rejects_mounted_payload_digest_mismatch_and_unmounts(self):
        image = self.fixture.volume / 'CLI-SDK' / catalog_check.INDEX.parent / 'FFS/libFFS.dylib'
        image.write_bytes(b'changed inert digest fixture\n')
        stage, result = self.gates()
        self.assertEqual(stage, 'integrity', result.stdout + result.stderr)
        self.assertIn('does not match file', result.stderr)
        self.assert_unmounted()
        self.assertFalse(self.publish_log.exists())

    def test_actual_workflow_rejects_tar_checksum_mismatch_and_unmounts(self):
        self.fixture.archive.write_bytes(b'changed archive bytes\n')
        stage, result = self.gates()
        self.assertEqual(stage, 'integrity', result.stdout + result.stderr)
        self.assertIn('checksum does not match', result.stderr)
        self.assert_unmounted()
        self.assertFalse(self.publish_log.exists())

    def test_attach_failure_before_or_after_mounting_still_runs_detach(self):
        for failure in ('attach-before', 'attach-partial'):
            with self.subTest(failure=failure):
                self.env['MOUNT_FAILURE'] = failure
                if self.mount_log.exists():
                    self.mount_log.unlink()
                stage, result = self.gates()
                self.assertEqual(stage, 'integrity', result.stdout + result.stderr)
                self.assert_unmounted()
                self.assertFalse(self.publish_log.exists())

    def test_signal_during_mounting_runs_cleanup_and_blocks_publish(self):
        self.env['MOUNT_FAILURE'] = 'signal'
        stage, result = self.gates()
        self.assertEqual(stage, 'integrity', result.stdout + result.stderr)
        self.assert_unmounted()
        self.assertFalse(self.publish_log.exists())

    def test_detach_failure_blocks_publish_even_after_successful_inspection(self):
        self.env['MOUNT_FAILURE'] = 'detach'
        stage, result = self.gates()
        self.assertEqual(stage, 'integrity', result.stdout + result.stderr)
        self.assertIn('tar.gz and mounted DMG matched', result.stderr)
        self.assertEqual([call['operation'] for call in self.mount_calls()], ['attach', 'detach'])
        self.assertFalse(self.publish_log.exists())

    def test_untrusted_version_and_mismatched_tag_cannot_reach_build(self):
        self.env['GITHUB_SHA'] = '1' * 40
        peel = 'git() { echo "$TAG_COMMIT"; }\n'
        self.env['TAG_COMMIT'] = '2' * 40
        self.invoke(TRUSTED, 'tag', prelude=peel, success=False)
        self.env['TAG_COMMIT'] = self.env['GITHUB_SHA']
        self.invoke(TRUSTED, 'tag', prelude=peel)
        self.env['RELEASE_VERSION'] = 'v0.2.1; touch unexpected'
        self.invoke(TRUSTED, 'tag', prelude=peel, success=False)
        self.assertFalse((self.root / 'unexpected').exists())


    def test_actual_workflow_rejects_common_unindexed_payload_and_unmounts(self):
        for root in (self.fixture.stage, self.fixture.volume / 'CLI-SDK'):
            (root / catalog_check.INDEX.parent / 'FFS/unindexed.dylib').write_bytes(b'inert extra payload')
        self.fixture.pack()
        stage, result = self.gates()
        self.assertEqual(stage, 'integrity', result.stdout + result.stderr)
        self.assertIn('Unindexed', result.stderr)
        self.assert_unmounted()
        self.assertFalse(self.publish_log.exists())

    def test_actual_workflow_rejects_runtime_missing_from_both_packages_and_unmounts(self):
        for root in (self.fixture.stage, self.fixture.volume / 'CLI-SDK'):
            (root / 'Runtime/ew_framework/__init__.py').unlink()
        self.fixture.pack()
        stage, result = self.gates()
        self.assertEqual(stage, 'integrity', result.stdout + result.stderr)
        self.assertIn('Release payload/source differs', result.stderr)
        self.assert_unmounted()
        self.assertFalse(self.publish_log.exists())


class ReleaseCommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for path in ('Makefile', 'Native/build.mk', 'Sources/Preflight/build.mk',
                     'Scripts/sign_manager.py', 'Scripts/package_release.py', 'Scripts/check_release_catalog.py'):
            dest = self.root / path
            dest.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / path, dest)
        for path in ('Apps/MacFoundryApp', 'Apps/FinderSync'):
            shutil.copytree(ROOT / path, self.root / path, ignore=shutil.ignore_patterns('build', '.build'))
        # Isolated source declarations; indexed images below are non-executable text only.
        self.catalog = self.root / 'Apps/MacFoundryApp/Resources/EcosystemCatalog.json'
        document = json.loads(self.catalog.read_bytes())
        for entry in document['entries']:
            if not entry.get('native'):
                continue
            native = entry['native']
            declaration = Path('Modules') / native['directory'] / 'module.json'
            destination = self.root / declaration
            destination.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / declaration, destination)
            native['verification'] = {'manifestSHA256': hashlib.sha256(destination.read_bytes()).hexdigest()}
        self.catalog.write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        # Complete indexed output is inert text, not compiled or loaded native code.
        rows = []
        for entry in document['entries']:
            native = entry.get('native')
            if not native:
                continue
            directory = native['directory']
            source = self.root / 'Modules' / directory / 'module.json'
            manifest = json.loads(source.read_bytes())
            package = self.root / catalog_check.INDEX.parent / directory
            package.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, package / 'module.json')
            image = package / manifest['entryDylib']
            image.write_bytes(b'non-executable module digest fixture: ' + directory.encode())
            binary = hashlib.sha256(image.read_bytes()).hexdigest()
            native['verification'].update(binaryVerification=catalog_check.INDEX.as_posix(), binarySHA256=binary)
            rows.append(dict(id=manifest['id'], directory=directory, entryDylib=manifest['entryDylib'],
                             manifestSHA256=hashlib.sha256(source.read_bytes()).hexdigest(),
                             binarySHA256=binary, targets=[target['bundleId'] for target in manifest['targets']]))
        self.catalog.write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        (self.root / catalog_check.INDEX).write_text(json.dumps({
            'schemaVersion': 1, 'modules': rows, 'provenance': fixture_provenance(self.root)}))
        plist = self.root / 'Apps/MacFoundryApp/Resources/Info.plist'
        self.version = 'v' + plistlib.loads(plist.read_bytes())['CFBundleShortVersionString']
        self.manager = self.root / 'build/manager-app/MacFoundry.app'
        self.unsigned = self.manager.parent / 'unsigned/MacFoundry.app'
        self.finder = 'Contents/PlugIns/MacFoundryFinderSync.appex/Contents'
        # Substitute platform tools only. Run the real make, identity gate and packager.
        (self.root / 'compiler.py').write_text('''import sys
from pathlib import Path
out = Path(sys.argv[sys.argv.index('-o') + 1])
if sys.argv[1:3] == ['-c', 'icns']:
    iconset = Path(sys.argv[-1])
    out.write_bytes((iconset / 'sidebar_16x16.png').read_bytes())
    sys.exit(0)
kind = 'extension compiler' if '-application-extension' in sys.argv else 'compiler'
mode = 'unsigned' if '-no_adhoc_codesign' in sys.argv else 'default'
out.write_text(f'{mode} {kind} fixture')
out.chmod(0o755)
''')
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.root), 'MAKEFLAGS': '-j',
                    'SWIFTC': f'"{sys.executable}" compiler.py', 'PYTHONDONTWRITEBYTECODE': '1',
                    'RELEASE_VERSION': self.version, 'GITHUB_REPOSITORY': 'example/MacFoundry'}
        self.env['GITHUB_SHA'] = FIXTURE_COMMIT
        if sys.platform != 'darwin':
            self.env['ICONUTIL'] = self.env['SWIFTC']

    def invoke(self, flow, stage, *, success=True, prelude=''):
        step = steps(flow)[stage]
        result = subprocess.run(['bash', '-eo', 'pipefail', '-c', prelude + step['run']],
                                cwd=self.root / step.get('working-directory', '.'), env=self.env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout

    def test_hosted_build_and_package_choose_only_unsigned_outputs(self):
        self.invoke(HOSTED, 'build')
        self.assertFalse(self.manager.exists())
        self.assertEqual((self.unsigned/'Contents/MacOS/MacFoundry').read_text(), 'unsigned compiler fixture')
        # Pre-existing formal outputs must not leak into the validation tarball.
        shutil.copytree(self.unsigned, self.manager)
        (self.manager/'Contents/MacOS/MacFoundry').write_text('formal path fixture')
        (self.manager/self.finder/'MacOS/MacFoundryFinderSync').write_text('formal extension fixture')
        (self.root/'build/ew-preflight').write_bytes(b'unrelated prebuilt binary')
        result = json.loads(self.invoke(HOSTED, 'package'))
        archive = Path(result['tarball']['path'])
        self.assertTrue(result['unsignedValidation'])
        self.assertEqual(result['homebrewFormulaPaths'], [])
        self.assertFalse(list(self.root.rglob('macfoundry.rb')))
        self.assertTrue(archive.name.endswith('-unsigned-validation.tar.gz'))
        self.assertEqual(result['checksums'][archive.name], hashlib.sha256(archive.read_bytes()).hexdigest())
        with tarfile.open(archive) as tar:
            prefix = archive.name[:-len('.tar.gz')]
            self.assertEqual(tar.extractfile(prefix + '/MacFoundry.app/Contents/MacOS/MacFoundry').read(), b'unsigned compiler fixture')
            app = prefix + '/MacFoundry.app/'
            host = plistlib.load(tar.extractfile(app + 'Contents/Info.plist'))
            self.assertGreater(tar.getmember(app + 'Contents/Resources/' + host['CFBundleIconFile'] + '.icns').size, 0)
            finder = app + self.finder
            info = plistlib.load(tar.extractfile(finder + '/Info.plist'))
            self.assertEqual(info['NSExtension']['NSExtensionPointIdentifier'], 'com.apple.FinderSync')
            self.assertEqual(info['CFBundleIdentifier'], host['CFBundleIdentifier'] + '.FinderSync')
            for key in ('CFBundleVersion', 'CFBundleShortVersionString'):
                self.assertEqual(info[key], host[key])
            binary = finder + '/MacOS/' + info['CFBundleExecutable']
            self.assertTrue(tar.getmember(binary).mode & 0o111)
            self.assertEqual(tar.extractfile(binary).read(), b'unsigned extension compiler fixture')
            self.assertNotIn(finder + '/_CodeSignature/CodeResources', tar.getnames())
            self.assertNotIn(prefix + '/build/ew-preflight', tar.getnames())
        upload, = [s['with'] for s in job(HOSTED)['steps'] if s.get('uses', '').split('@')[0] == 'actions/upload-artifact']
        self.assertIn('unsigned-validation', upload['name'])
        files = {p for pattern in upload['path'].splitlines() for p in self.root.glob(pattern)}
        self.assertEqual(files, {archive, Path(result['sha256sumsPath']), *archive.parent.glob('*-unsigned-validation.dmg')})

    def test_hosted_inspection_rejects_signed_or_unreadable_load_commands(self):
        self.invoke(HOSTED, 'build')
        # Exercise the workflow's decision on tool output, not a native signature claim.
        tools = '''
plutil() { python3 -c 'import plistlib,sys; plistlib.load(open(sys.argv[1], "rb"))' "$2"; }
xcrun() {
    case "$1" in
        lipo) test -x "$2" ;;
        otool) printf '%s\\n' "$LOAD_COMMANDS" ;;
        *) return 1 ;;
    esac
}
'''
        for commands, expected in [('  cmd LC_SEGMENT_64', True), ('', False),
                                   ('  cmd LC_SEGMENT_64\n  cmd LC_CODE_SIGNATURE', False)]:
            with self.subTest(commands=commands):
                self.env['LOAD_COMMANDS'] = commands
                self.invoke(HOSTED, 'inspect', prelude=tools, success=expected)

    def test_trusted_missing_identity_cannot_use_unsigned_build_or_package_it_instead(self):
        self.invoke(HOSTED, 'build')
        self.invoke(TRUSTED, 'build', success=False)
        self.assertFalse(self.manager.exists())
        self.invoke(TRUSTED, 'verify', success=False)
        self.invoke(TRUSTED, 'app-catalog', success=False)
        self.invoke(TRUSTED, 'package', success=False)
        self.assertFalse(list(self.root.rglob('*.tar.gz')))

    def test_trusted_package_consumes_the_formal_directory_and_produces_matching_formula(self):
        # Packaging input only: no claim of a native signature, signing runner or release.
        self.invoke(HOSTED, 'build')
        shutil.copytree(self.unsigned, self.manager)
        (self.manager/'Contents/MacOS/MacFoundry').write_bytes(b'formal path fixture')
        self.invoke(TRUSTED, 'app-catalog')
        result = json.loads(self.invoke(TRUSTED, 'package'))
        self.assertFalse(result['unsignedValidation'])
        prefix = f'MacFoundry-{self.version}-macos-arm64'
        archive = self.root / 'dist' / (prefix + '.tar.gz')
        with tarfile.open(archive) as tar:
            self.assertEqual(tar.extractfile(prefix + '/MacFoundry.app/Contents/MacOS/MacFoundry').read(), b'formal path fixture')
        formula = (archive.parent/'macfoundry.rb').read_text()
        self.assertIn(f'example/MacFoundry/releases/download/{self.version}/{archive.name}', formula)
        self.assertIn(hashlib.sha256(archive.read_bytes()).hexdigest(), formula)

    def test_trusted_catalog_preflight_rejects_new_unlisted_source_without_building(self):
        self.invoke(TRUSTED, 'catalog')
        before = {str(path): (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in (self.root / 'build').rglob('*') if path.is_file()}
        source = next((self.root / 'Modules').glob('*/module.json'))
        manifest = json.loads(source.read_bytes())
        manifest.update(id='com.macfoundry.not-in-catalog', entryDylib='libNotInCatalog.dylib')
        extra = self.root / 'Modules/NotInCatalog/module.json'
        extra.parent.mkdir()
        extra.write_text(json.dumps(manifest))
        self.invoke(TRUSTED, 'catalog', success=False)
        self.assertEqual({str(path): (path.read_bytes(), path.stat().st_mtime_ns)
                          for path in (self.root / 'build').rglob('*') if path.is_file()}, before)

    def test_trusted_package_rejects_stale_app_catalog_without_repair(self):
        # Packaging fixture, not a signed App or a claim of native verification.
        self.invoke(HOSTED, 'build')
        shutil.copytree(self.unsigned, self.manager)
        resource = self.manager / 'Contents/Resources/EcosystemCatalog.json'
        source_bytes = self.catalog.read_bytes()
        resource.write_bytes(source_bytes + b'\n')
        future = self.catalog.stat().st_mtime_ns + 10_000_000_000
        os.utime(resource, ns=(future, future))
        before = (resource.read_bytes(), resource.stat().st_mtime_ns)
        self.invoke(TRUSTED, 'app-catalog', success=False)
        self.assertEqual((resource.read_bytes(), resource.stat().st_mtime_ns), before)
        self.assertEqual(self.catalog.read_bytes(), source_bytes)
        self.assertFalse((self.root / 'dist').exists())

    def test_catalog_resources_refresh_even_when_stale_output_mtime_is_newer(self):
        source = self.catalog.read_bytes()
        for bundle in (self.manager, self.unsigned):
            with self.subTest(bundle=bundle):
                resource = bundle / 'Contents/Resources/EcosystemCatalog.json'
                resource.parent.mkdir(parents=True)
                resource.write_bytes(source + b'\n')
                future = self.catalog.stat().st_mtime_ns + 10_000_000_000
                os.utime(resource, ns=(future, future))
                command = ['make', '-f', 'Apps/MacFoundryApp/Makefile',
                           'SWIFTC=false', 'ICONUTIL=false', str(resource)]
                result = subprocess.run(command, cwd=self.root, env=self.env,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(resource.read_bytes(), source)
                before = resource.stat().st_mtime_ns
                result = subprocess.run(command, cwd=self.root, env=self.env,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(resource.stat().st_mtime_ns, before, 'Identical bytes must not disturb a valid seal')
                self.assertFalse((bundle / 'Contents/MacOS').exists())

    def test_untrusted_version_and_mismatched_tag_cannot_reach_build(self):
        # No repository or remote access: supply only the result of peeling a local test tag.
        self.env['GITHUB_SHA'] = '1' * 40
        peel = 'git() { echo "$TAG_COMMIT"; }\n'
        self.env['TAG_COMMIT'] = '2' * 40
        self.invoke(TRUSTED, 'tag', prelude=peel, success=False)
        self.env['TAG_COMMIT'] = self.env['GITHUB_SHA']
        self.invoke(TRUSTED, 'tag', prelude=peel)
        self.env['RELEASE_VERSION'] = 'v0.2.1; touch unexpected'
        self.invoke(TRUSTED, 'tag', prelude=peel, success=False)
        self.assertFalse((self.root/'unexpected').exists())

    def test_trusted_release_builds_frida_probes_for_core_binaries_and_rollback(self):
        build_runs = [s.get('run', '') for s in job(TRUSTED)['steps'] if 'build-ecosystem-modules' in s.get('run', '')]
        self.assertEqual(len(build_runs), 1)
        self.assertIn('frida-probes', build_runs[0])

if __name__ == '__main__':
    unittest.main()
