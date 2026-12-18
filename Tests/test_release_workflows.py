"""Exercise the checked-in release jobs with no runner credentials or remote operations."""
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
        # All required guards must hold before GitHub can assign the runner.
        guards = {tuple(shlex.split(term)) for term in signer['if'].split('&&')}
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
        order = [list(stages).index(stage) for stage in ('tag', 'catalog', 'build', 'verify', 'package', 'checksums', 'publish')]
        self.assertEqual(order, sorted(order))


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
        # Isolated source-only metadata fixture; no native images or verification receipts.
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
        self.invoke(TRUSTED, 'package', success=False)
        self.assertFalse(list(self.root.rglob('*.tar.gz')))

    def test_trusted_package_consumes_the_formal_directory_and_produces_matching_formula(self):
        # Packaging input only: no claim of a native signature, signing runner or release.
        self.invoke(HOSTED, 'build')
        shutil.copytree(self.unsigned, self.manager)
        (self.manager/'Contents/MacOS/MacFoundry').write_bytes(b'formal path fixture')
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
        source = next((self.root / 'Modules').glob('*/module.json'))
        manifest = json.loads(source.read_bytes())
        manifest.update(id='com.macfoundry.not-in-catalog', entryDylib='libNotInCatalog.dylib')
        extra = self.root / 'Modules/NotInCatalog/module.json'
        extra.parent.mkdir()
        extra.write_text(json.dumps(manifest))
        self.invoke(TRUSTED, 'catalog', success=False)
        self.assertFalse((self.root / 'build').exists())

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
        self.invoke(TRUSTED, 'package', success=False)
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


if __name__ == '__main__':
    unittest.main()
