"""Manager build prerequisites, certificate selection, and read-only verification."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('manager_signing',ROOT/'Scripts/sign_manager.py')
signing=importlib.util.module_from_spec(spec);spec.loader.exec_module(signing)
spec=importlib.util.spec_from_file_location('mac_regression', ROOT/'Scripts/mac_regression.py')
regression=importlib.util.module_from_spec(spec);spec.loader.exec_module(regression)


def make_bundle(root):
    app=root/'MacFoundry.app'
    (app/'Contents/MacOS').mkdir(parents=True)
    (app/'Contents/Resources').mkdir()
    host=plistlib.loads((ROOT/'Apps/MacFoundryApp/Resources/Info.plist').read_bytes())
    (app/'Contents/Info.plist').write_bytes(plistlib.dumps(host))
    nested=app/signing.FINDER_PATH/'Contents'
    (nested/'MacOS').mkdir(parents=True)
    info=plistlib.loads((ROOT/'Apps/FinderSync/Info.plist').read_bytes())
    info.update({k:host[k] for k in ('CFBundleVersion','CFBundleShortVersionString')})
    (nested/'Info.plist').write_bytes(plistlib.dumps(info))
    (nested/'MacOS/MacFoundryFinderSync').write_bytes(b'extension executable')
    (app/'Contents/MacOS/MacFoundry').write_bytes(b'fixture executable')
    return app


class SigningBackend:
    """Certificate/content model: tests count actual --sign branches, not coincidental byte equality."""
    def __init__(self,app):
        self.app=app;self.calls=[];self.sealed={}
        self.certificates={hashlib.sha1(value).hexdigest().upper():(value,name)
                           for value,name in ((b'certificate one','Identity One'),(b'certificate two','Identity Two'))}
    def digest(self,bundle=None):
        root=bundle or self.app
        digest=hashlib.sha256()
        for path in sorted(root.rglob('*')):
            if path.is_file():
                digest.update(str(path.relative_to(root)).encode())
                digest.update(path.read_bytes())
        return digest.hexdigest()
    @property
    def sign_calls(self):return sum('--sign' in command for command in self.calls)
    def __call__(self,command,**kwargs):
        self.calls.append(command)
        if command[0]=='/usr/bin/security':
            output='\n'.join(f' {i}) {key} "{value[1]}"' for i,(key,value) in enumerate(self.certificates.items(),1))
            return subprocess.CompletedProcess(command,0,output,'')
        bundle=Path(command[-1])
        key=bundle.name
        if '--sign' in command:
            self.sealed[key]=[command[command.index('--sign')+1],self.digest(bundle)]
            return subprocess.CompletedProcess(command,0,'','')
        if '--verify' in command:
            good=key in self.sealed and self.sealed[key][1]==self.digest(bundle)
            return subprocess.CompletedProcess(command,0 if good else 1,'','' if good else 'signature invalid')
        if any(arg.startswith('--extract-certificates=') for arg in command):
            prefix=next(arg.split('=',1)[1] for arg in command if arg.startswith('--extract-certificates='))
            Path(prefix+'0').write_bytes(self.certificates[self.sealed[key][0]][0])
            return subprocess.CompletedProcess(command,0,'','')
        if '--entitlements' in command:
            return subprocess.CompletedProcess(command,0,signing.FINDER_ENTITLEMENTS.read_bytes(),b'')
        if '--display' in command:
            return subprocess.CompletedProcess(command,0,'designated => identifier "com.macfoundry.Manager" and anchor apple generic\n','CDHash=fixture\n')
        raise AssertionError(command)


def _trace_build_tools():
    """Process-local test adapter for the two macOS tools used by the real Make recipes."""
    root = Path(os.environ['BUILD_DIR'])
    backend = SigningBackend(root / 'MacFoundry.app')
    receipt = root / 'test-signature.json'
    if receipt.is_file():
        backend.sealed = json.loads(receipt.read_text())
    real_run = subprocess.run

    def run(command, **kwargs):
        if command[0] not in ('/usr/bin/security', '/usr/bin/codesign'):
            return real_run(command, **kwargs)
        with (root.parent / 'events').open('a') as log:
            if command[0] == '/usr/bin/security':
                log.write('lookup\n')
            elif '--sign' in command:
                log.write('sign\n')
            elif '--verify' in command and '--verify' in sys.argv:
                log.write('verify-only\n')
            else:
                log.write('inspect\n')
        result = backend(command, **kwargs)
        if '--sign' in command:
            receipt.write_text(json.dumps(backend.sealed))
        return result

    subprocess.run = run


class ManagerBuildPrerequisites(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.output = root / 'build'
        self.events = root / 'events'
        self.events.touch()
        (root / 'sitecustomize.py').write_text('from test_manager_signing import _trace_build_tools\n_trace_build_tools()\n')
        compiler = root / 'swiftc.py'
        compiler.write_text('''import json, sys
from pathlib import Path
if '-c' not in sys.argv:
    with Path(__file__).with_name("events").open("a") as log:
        print("compile", file=log)
Path(sys.argv[sys.argv.index("-o") + 1]).write_text(json.dumps(sys.argv[1:]))
''')
        env = patch.dict(os.environ, {
            'PYTHONPATH': os.pathsep.join([str(root), str(ROOT / 'Tests')]),
            'PYTHONDONTWRITEBYTECODE': '1', 'MAKEFLAGS': '-j', 'CODESIGN_IDENTITY': '',
            'BUILD_DIR': str(self.output), 'SWIFTC': f'"{sys.executable}" "{compiler}"',
            'CLANG': f'"{sys.executable}" "{compiler}"',
            'ICONUTIL': f'"{sys.executable}" "{compiler}"',
        })
        env.start()
        self.addCleanup(env.stop)

    def build(self, *, signed, identity=''):
        self.events.write_text('')
        with patch.dict(os.environ, {'CODESIGN_IDENTITY': identity}):
            step = regression._manager_app_step(ROOT, signed=signed)
        return step, self.events.read_text().splitlines()

    def test_offline_unsigned_build_on_clean_tree_never_uses_signing_tools(self):
        step, events = self.build(signed=False)
        self.assertTrue(step['passed'], step)
        self.assertEqual(step['signingMode'], 'unsigned')
        self.assertEqual(events, ['compile', 'compile'])
        contents = self.output / 'unsigned/MacFoundry.app/Contents'
        self.assertIn('-no_adhoc_codesign', json.loads((contents/'MacOS/MacFoundry').read_text()))
        finder = contents.parent / signing.FINDER_PATH / 'Contents'
        flags = json.loads((finder/'MacOS/MacFoundryFinderSync').read_text())
        self.assertIn('-no_adhoc_codesign', flags)
        self.assertIn('-application-extension', flags)
        extension = plistlib.loads((finder/'Info.plist').read_bytes())
        host = plistlib.loads((contents/'Info.plist').read_bytes())
        for key in ('CFBundleVersion', 'CFBundleShortVersionString', 'LSMinimumSystemVersion'):
            self.assertEqual(extension[key], host[key])
        self.assertTrue((contents/'Resources'/f"{host['CFBundleIconFile']}.icns").is_file())
        self.assertEqual(plistlib.loads((contents/'Info.plist').read_bytes())['CFBundleIdentifier'], signing.MANAGER_ID)
        self.assertTrue((contents/'Resources/EcosystemCatalog.json').is_file())
        self.assertFalse((self.output/'MacFoundry.app').exists())

    def test_formal_build_resolves_once_and_verifies_after_signing_under_parallel_make(self):
        step, events = self.build(signed=True, identity='Identity One')
        self.assertTrue(step['passed'], step)
        self.assertEqual(step['signingMode'], 'signed')
        self.assertEqual([e for e in events if e != 'inspect'],
                         ['lookup', 'compile', 'compile', 'sign', 'sign', 'verify-only', 'verify-only'])
        for identity, expected_signs in ((hashlib.sha1(b'certificate one').hexdigest(), 0), ('Identity Two', 2)):
            with self.subTest(identity=identity):
                step, events = self.build(signed=True, identity=identity)
                self.assertTrue(step['passed'], step)
                self.assertEqual(events.count('lookup'), 1)
                self.assertEqual(events.count('sign'), expected_signs)
                self.assertNotIn('compile', events)
                self.assertEqual(events.count('verify-only'), 2)

    def test_failed_identity_or_compilation_never_verifies_or_falls_back(self):
        for identity, expected in (('', []), ('-', []), ('Not present', ['lookup'])):
            with self.subTest(identity=identity):
                step, events = self.build(signed=True, identity=identity)
                self.assertFalse(step['passed'], step)
                self.assertEqual(events, expected)
                self.assertFalse(self.output.exists())
        with patch.dict(os.environ, {'SWIFTC': 'false'}):
            step, events = self.build(signed=True, identity='Identity One')
        self.assertFalse(step['passed'], step)
        self.assertEqual(events, ['lookup'])


class ManagerSigningTests(unittest.TestCase):
    def test_missing_dash_unknown_and_ambiguous_identity_never_select_fallback(self):
        def forbidden(*args,**kwargs):raise AssertionError('must fail before keychain/sign call')
        for chosen in (None,'',' ','-'):
            with self.subTest(chosen=chosen),self.assertRaises(signing.SigningError):signing.resolve_identity(chosen,forbidden)
        def run(command,**kwargs):return subprocess.CompletedProcess(command,0,f' 1) {"A"*40} "Duplicate"\n 2) {"B"*40} "Duplicate"\n','')
        for chosen in ('Duplicate','C'*40):
            with self.subTest(chosen=chosen),self.assertRaises(signing.SigningError):signing.resolve_identity(chosen,run)

    def test_same_content_and_real_certificate_including_alias_do_not_sign_again(self):
        with tempfile.TemporaryDirectory() as directory:
            app=make_bundle(Path(directory));backend=SigningBackend(app)
            identity=next(iter(backend.certificates))
            signing.sign_manager(app,identity,backend)
            self.assertEqual([Path(cmd[-1]) for cmd in backend.calls if '--sign' in cmd],
                             [app/signing.FINDER_PATH,app])
            signing.sign_manager(app,identity.lower(),backend)
            signing.sign_manager(app,'Identity One',backend)
            self.assertEqual(backend.sign_calls,2)
            (app/'Contents/Resources/changed').write_text('content changed')
            signing.sign_manager(app,identity,backend)
            self.assertEqual(backend.sign_calls,3)
            signing.sign_manager(app,'Identity Two',backend)
            self.assertEqual(backend.sign_calls,5)
            self.assertEqual({entry[0] for entry in backend.sealed.values()},{list(backend.certificates)[1]})
            signing.sign_manager(app,'Identity Two',backend)
            self.assertEqual(backend.sign_calls,5)

    def test_changed_extension_requires_inside_out_signing_and_missing_extension_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            app=make_bundle(Path(directory));backend=SigningBackend(app)
            signing.sign_manager(app,'Identity One',backend)
            finder=app/signing.FINDER_PATH
            (finder/'Contents/MacOS/MacFoundryFinderSync').write_bytes(b'new executable')
            backend.calls.clear()
            with self.assertRaises(signing.SigningError):signing.verify_manager(app,backend)
            signing.sign_manager(app,'Identity One',backend)
            self.assertEqual([Path(c[-1]) for c in backend.calls if '--sign' in c],[finder,app])
            (finder/'Contents/Info.plist').unlink()
            with self.assertRaisesRegex(signing.SigningError,'Missing embedded'):
                signing.sign_manager(app,'Identity One',backend)
            self.assertEqual(backend.sign_calls,2)

    def test_verify_is_read_only_and_never_selects_extracts_or_signs_an_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            app=make_bundle(Path(directory));backend=SigningBackend(app)
            signing.sign_manager(app,'Identity One',backend)
            before=backend.digest();backend.calls.clear()
            self.assertIn('designated =>',signing.verify_manager(app,backend))
            self.assertEqual(backend.digest(),before)
            self.assertEqual(backend.sign_calls,0)
            self.assertTrue(all(command[0]=='/usr/bin/codesign' and not any(arg.startswith('--extract-certificates') for arg in command) for command in backend.calls))
            (app/'Contents/Resources/invalid').write_text('unsealed')
            with self.assertRaises(signing.SigningError):signing.verify_manager(app,backend)
            self.assertEqual(backend.sign_calls,0)

    def test_make_verify_existing_or_missing_never_builds_or_signs(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);build=root/'build';app=make_bundle(build)
            site=root/'site';site.mkdir();trace=root/'calls'
            (site/'sitecustomize.py').write_text('''import subprocess,os,json
real=subprocess.run
def run(command,**kw):
    if command[0]=="/usr/bin/security":raise AssertionError("verify queried identity")
    if command[0]=="/usr/bin/codesign":
        with open(os.environ["SIGN_TRACE"],"a") as out:out.write(json.dumps(command)+"\\n")
        if "--sign" in command or any(s.startswith("--extract-certificates") for s in command):
            raise AssertionError("verify mutated signing state")
        if "--entitlements" in command:
            with open("Apps/FinderSync/FinderSync.entitlements","rb") as file:
                return subprocess.CompletedProcess(command,0,file.read(),b'')
        return subprocess.CompletedProcess(command,0,'designated => anchor apple generic\\n','')
    return real(command,**kw)
subprocess.run=run
''')
            env={**os.environ,'PYTHONPATH':str(site),'SIGN_TRACE':str(trace),'PYTHONDONTWRITEBYTECODE':'1'}
            command=['make','-f','Apps/MacFoundryApp/Makefile',f'BUILD_DIR={build}','CODESIGN_IDENTITY=','SWIFTC=false','verify-sign']
            result=subprocess.run(command,cwd=ROOT,env=env,capture_output=True,text=True,timeout=5)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            calls=[json.loads(line) for line in trace.read_text().splitlines()]
            self.assertEqual(sum('--sign' in command for command in calls),0)
            self.assertEqual({Path(c[-1]) for c in calls if '--verify' in c},{app,app/signing.FINDER_PATH})
            missing=root/'missing'
            result=subprocess.run(['make','-f','Apps/MacFoundryApp/Makefile',f'BUILD_DIR={missing}','CODESIGN_IDENTITY=','SWIFTC=false','verify-sign'],cwd=ROOT,env=env,capture_output=True,text=True,timeout=5)
            self.assertNotEqual(result.returncode,0)
            self.assertIn('bundle is missing',result.stderr)
            self.assertFalse(missing.exists())
            self.assertEqual(len(trace.read_text().splitlines()),len(calls))

    def test_missing_identity_app_fails_before_compiler(self):
        with tempfile.TemporaryDirectory() as tmp:
            result=subprocess.run(['make','-f','Apps/MacFoundryApp/Makefile',f'BUILD_DIR={tmp}','CODESIGN_IDENTITY=','app'],cwd=ROOT,capture_output=True,text=True,timeout=5)
            self.assertNotEqual(result.returncode,0);self.assertIn('Set CODESIGN_IDENTITY',result.stderr)
            self.assertFalse((Path(tmp)/'MacFoundry.app/Contents/MacOS/MacFoundry').exists())


@unittest.skipUnless(sys.platform=='darwin','R60 native signature behavior uses only a new isolated App build')
class NativeManagerSigningTests(unittest.TestCase):
    def test_isolated_make_sign_counts_and_pure_verification(self):
        identity=os.environ.get('CODESIGN_IDENTITY','').strip()
        if not identity:self.skipTest('Explicit existing certificate required for the isolated R60 test')
        with tempfile.TemporaryDirectory(prefix='mf-r60-sign-') as directory:
            root=Path(directory);build=root/'build';site=root/'site';site.mkdir();trace=root/'calls'
            (site/'sitecustomize.py').write_text('import subprocess,os,json\nreal=subprocess.run\ndef run(command,**kw):\n if command[0] in ("/usr/bin/codesign","/usr/bin/security"):\n  with open(os.environ["SIGN_TRACE"],"a") as out:out.write(json.dumps(command)+"\\n")\n return real(command,**kw)\nsubprocess.run=run\n')
            env={**os.environ,'PYTHONPATH':str(site),'SIGN_TRACE':str(trace),'PYTHONDONTWRITEBYTECODE':'1'}
            def invoke(target,selected=identity,where=build,success=True):
                start = len(calls())
                result=subprocess.run(['make','-f','Apps/MacFoundryApp/Makefile',f'BUILD_DIR={where}',f'CODESIGN_IDENTITY={selected}',target],cwd=ROOT,env=env,capture_output=True,text=True,timeout=35)
                self.assertEqual(result.returncode==0,success,result.stdout+result.stderr)
                lookups = sum(cmd[0] == '/usr/bin/security' for cmd in calls()[start:])
                self.assertEqual(lookups, int(target == 'app'))
            def calls():return [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
            def signs():return sum('--sign' in command for command in calls())
            invoke('app');self.assertEqual(signs(),2)
            invoke('app');self.assertEqual(signs(),2)
            found=subprocess.run(['/usr/bin/security','find-identity','-v','-p','codesigning'],capture_output=True,text=True,check=True)
            names=re.findall(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^"]+)"',found.stdout,re.M)
            name=next(name for key,name in names if key.lower()==signing.resolve_identity(identity).lower())
            invoke('app',selected=name);self.assertEqual(signs(),2)
            before=len(calls());invoke('verify-sign',selected='')
            self.assertEqual(signs(),2)
            self.assertTrue(all(command[0]=='/usr/bin/codesign' and '--sign' not in command and not any(arg.startswith('--extract-certificates') for arg in command) for command in calls()[before:]))
            before=len(calls());invoke('verify-sign',selected='',where=root/'absent',success=False)
            self.assertEqual(len(calls()),before);self.assertFalse((root/'absent').exists())
            catalog=build/'MacFoundry.app/Contents/Resources/EcosystemCatalog.json'
            with catalog.open('ab') as output:output.write(b'\n')
            invoke('verify-sign',selected='',success=False);self.assertEqual(signs(),2)
            # Reassembly restores the expected source bytes even with a newer tampered resource.
            invoke('app');self.assertEqual(signs(),2)
            self.assertEqual(catalog.read_bytes(),(ROOT/'Apps/MacFoundryApp/Resources/EcosystemCatalog.json').read_bytes())
            invoke('app');self.assertEqual(signs(),2)
            print('Isolated signing: extension + host, same/alias/verify unchanged, stale catalog restored before signing')


if __name__=='__main__':unittest.main()
