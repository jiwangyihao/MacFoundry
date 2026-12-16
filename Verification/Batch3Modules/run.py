# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Own-process AppKit verification and isolated MacFoundry CLI integration."""
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = ROOT / 'build/batch3-modules'
HOST = 'com.macfoundry.ecosystem.batch3-fixture'
NAMES = ('Afloat', 'AfloatX', 'MoreMenu', 'MenuFinder')


def run(*argv, env=None):
    p = subprocess.run(argv, text=True, capture_output=True, timeout=30, env=env)
    if p.returncode:
        raise RuntimeError(f'{argv} exit={p.returncode}\n{p.stdout}\n{p.stderr}')
    return p.stdout


def app(name, arch, source, *extra):
    bundle = OUT / f'{name}-{arch}.app'
    contents = bundle / 'Contents'
    exe = contents / 'MacOS' / name
    exe.parent.mkdir(parents=True, exist_ok=True)
    (contents / 'Info.plist').write_bytes(plistlib.dumps({
        'CFBundleIdentifier': HOST, 'CFBundleExecutable': name, 'CFBundleName': name,
        'CFBundlePackageType': 'APPL', 'LSUIElement': True, 'NSHighResolutionCapable': True,
    }))
    run('xcrun', '--sdk', 'macosx', 'clang', '-arch', arch, '-mmacosx-version-min=14.0',
        '-fobjc-arc', '-fblocks', '-Wall', '-Wextra', '-Werror', '-O2', '-I', ROOT / 'SDK/include',
        source, '-framework', 'Cocoa', *extra, '-o', exe)
    run('codesign', '--force', '--sign', '-', '--timestamp=none', bundle)
    run('codesign', '--verify', '--strict', bundle)
    return exe


def build(cli):
    # Stage sources so build-module can produce entryDylib in-package without
    # writing generated images into the source or any production install.
    inputs = OUT / 'inputs'
    common = inputs / 'NoShadows'
    common.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / 'Modules/NoShadows/CooperativeHooks.h', common)
    for name in NAMES:
        source = ROOT / 'Modules' / name
        dest = inputs / name
        dest.mkdir(exist_ok=True)
        for f in source.iterdir():
            if f.is_file() and (f.suffix in ('.m', '.h', '.mk', '.json') or f.name == 'Makefile'):
                shutil.copy2(f, dest)
    ids = []
    for name in NAMES:
        dest = inputs / name
        result = cli('build-module', dest)
        if not result['built'] or not result['codesignVerified'] or not result['zeroObjCClassSections']:
            raise RuntimeError(result)
        image = dest / result['entryDylib']
        assert set(run('lipo', '-archs', image).split()) == {'arm64', 'arm64e'}
        for arch in ('arm64', 'arm64e'):
            assert 'BUNDLE' in run('otool', '-arch', arch, '-hv', image)
            sections = run('otool', '-arch', arch, '-l', image)
            assert not any(s in sections for s in ('__objc_classlist', '__objc_catlist', '__thread_vars'))
            symbols = run('nm', '-arch', arch, '-gU', image)
            for fn in ('descriptor', 'init', 'enable', 'disable', 'configure', 'status', 'probe', 'unload', 'shutdown'):
                assert f'_ew_module_{fn}_v1' in symbols
        package = OUT / name
        package.mkdir(exist_ok=True)
        shutil.copy2(image, package)
        shutil.copy2(dest / 'module.json', package)
        ids.append(result['id'])
    return ids


def integrate(cli, ids, env, work):
    for name in NAMES:
        cli('install-module', OUT / name)
    run(sys.executable, '-m', 'ew_framework', 'env-enable', '--store', env['MF_STATE_PATH'],
        '--note', 'Opt-in batch three test host only', env=env)
    hashes = {}
    for mid in ids:
        hashes[mid] = cli('module-status', mid)['dylibSha256']
        cli('approve', mid, '--target', HOST, '--sha256', hashes[mid])
    host_source = ROOT / 'Verification/ModuleHost/CooperatingHost.m'
    if 'MF_HOST_BUNDLE_ID' not in host_source.read_text():
        raise RuntimeError('CooperatingHost lacks dedicated bundle ID support')
    native = app('BatchThreeHost', 'arm64', host_source,
                 f'-DMF_HOST_BUNDLE_ID="{HOST}"', '-I', HERE, '-lproc', '-framework', 'Security',
                 '-Wno-deprecated-declarations', '-Wno-unused-parameter')
    doc = work / 'batch3-local.txt'
    doc.write_text('Temporary verification document')
    child_env = dict(env, MF_HOST_MODULE_IDS=','.join(ids), MF_HOST_DOCUMENT=str(doc))
    records = []
    with (OUT / 'cooperating-host.log').open('w') as log:
        process = subprocess.Popen([native, '--socket', work / 'fixture.sock'], env=child_env,
                                   stdin=subprocess.PIPE, stdout=log, stderr=log)
        try:
            def status(mid):
                return cli('module-status', mid)['runtimeState']
            deadline = time.monotonic() + 5
            while not status(ids[0]).get('ipcConnected'):
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError((OUT / 'cooperating-host.log').read_text())
                time.sleep(0.04)
            for mid in ids:
                cli('toggle-module', mid, '--on')
                state = status(mid)
                assert state['state'] == 'active' and state['hostPid'] == process.pid, state
                assert state['targetBundleId'] == HOST and state['activeHooks'] > 0, state
                records.append({'id': mid, 'state': state['state'], 'hooks': state['activeHooks']})
            for flag in (True, False):
                cli('module-config', ids[0], '--set-json', json.dumps({'clickThrough': flag}))
                windows = status(ids[0])['metrics']['windows']
                assert windows and all(w['clickThrough'] is flag for w in windows), windows
                records.append({'externalController': 'module-config', 'windows': windows})
            for mid in ids:
                cli('toggle-module', mid, '--off')
                state = status(mid)
                assert state['state'] == 'disabled' and state['imageMapped'] is False, state
                records.append({'id': mid, 'state': state['state'], 'mapped': state['imageMapped']})
        finally:
            process.stdin.close()
            process.wait(timeout=6)
        assert process.returncode == 0, process.returncode
    return {'hostBundleId': HOST, 'hostPid': process.pid, 'sha256': hashes, 'records': records}


def verify():
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='mf-batch3-', dir='/tmp') as tmp:
        work = Path(tmp).resolve()
        env = dict(os.environ, MF_STATE_PATH=str(work/'admission.json'), MF_MODULES_DIR=str(work/'mods'),
                   MF_STATE_DIR=str(work), MF_LOG_DIR=str(work/'logs'), MF_POLICY_PATH=str(work/'policy.json'),
                   MF_LAUNCH_AGENTS_DIR=str(work/'agents'), MF_VENV_PYTHON=sys.executable,
                   MF_SDK_INCLUDE=str(ROOT/'SDK/include'), PYTHONPATH=str(ROOT/'Runtime'), PYTHONDONTWRITEBYTECODE='1')
        def cli(*args):
            return json.loads(run(ROOT / 'Scripts/macfoundry', *args, '--json', env=env))
        ids = build(cli)
        results = []
        for arch in ('arm64', 'arm64e'):
            binary = app('BatchThreeFixture', arch, HERE / 'Fixture.m')
            data = json.loads(run(binary, OUT))
            assert data['architecture'] == arch and data['hostBundleId'] == HOST
            for picture in ('menu-finder', 'command-result'):
                (OUT / f'{picture}.png').replace(OUT / f'{arch}-{picture}.png')
            (OUT / f'{arch}.json').write_text(json.dumps(data, indent=2))
            results.append(data)
        integration = integrate(cli, ids, env, work)
        (OUT / 'cli.json').write_text(json.dumps(integration, indent=2))
        assert not (work / 'policy.json').exists()
        return results, integration


if __name__ == '__main__':
    results, cli_result = verify()
    print(json.dumps({'native': results, 'cli': cli_result}, indent=2))
