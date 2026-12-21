#!/usr/bin/env python3
"""Back up or replace the standalone Manager/Finder Sync and external runtime as a pair.

Use --backup-only alone to verify and copy the installation without stopping consumers.
Only a completed pair.json records matching before/copy/after observations, not an
atomic snapshot. CLI links are stored as raw targets, never as live links to production.

Use --check-recovery PATH/TO/pair.json alone to verify a completed backup in place.
Only the backup is checked, not the current installation. Archive extraction uses a
private temporary directory. The manifest must come from a trusted source.

Pass a release directory containing MacFoundry.app and CLI-SDK. Without --apply
only inspect the pair. Supply the independently approved pair SHA-256 to --apply;
never approve a digest merely because this command printed it. The digest covers
both sorted release inventories (relative paths, file hashes, execute bits, links).
For release inspection or replacement, stop all consumers first. Run as the login user.
No build, signing, registration, service control or preference edits.
"""
import argparse
import ast
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile

sys.dont_write_bytecode = True
import check_release_catalog as release
import sign_manager as signing

ROOT = Path(__file__).resolve().parents[1]
APP = Path('/Applications/MacFoundry.app')
HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
RUNTIME = HOME / '.local/share/MacFoundry/runtime'
LIBRARY = HOME / 'Library/Containers' / signing.FINDER_ID / 'Data/Library'
CONFIG = {
    'finder.json': LIBRARY / 'Application Support/MacFoundry/finder-sync-config.json',
    'finder.plist': LIBRARY / 'Preferences' / (signing.FINDER_ID + '.plist'),
    'manager.plist': HOME / 'Library/Preferences' / (signing.MANAGER_ID + '.plist'),
    'settings': HOME / '.config/MacFoundry',
}
FINDER = signing.FINDER_PATH
CLI = 'Scripts/macfoundry'
PACKAGE = 'Runtime/ew_framework'
# A mixed development/release tree is not a standalone runtime. Do not trim
# one into shape: the approved standalone distribution must be self-contained.
PYTHON = {'__init__', '__main__', 'cli', 'ewctl', 'finder_sync', 'catalog', 'manifest',
          'registry', 'policy', 'ipc', 'admission'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def executable(path):
    require(release._regular_file(path).stat().st_size and os.access(path, os.X_OK),
            f'Missing or unusable executable: {path}')


def check_pair(app, runtime, leaf, *, installed=False, require_finder=False):
    trees = [release._tree_inventory(path) for path in (app, runtime)]
    info = plistlib.loads(release._regular_file(app / 'Contents/Info.plist').read_bytes())
    version = release._regular_file(runtime / 'VERSION').read_text().strip()
    require(version and info.get('CFBundleShortVersionString') == version and
            info.get('CFBundleIdentifier') == signing.MANAGER_ID and
            info.get('CFBundleExecutable') == 'MacFoundry', 'Invalid Manager or runtime version mismatch')
    executable(app / 'Contents/MacOS/MacFoundry')
    executable(runtime / CLI)
    for module in ('__init__', '__main__', 'cli', 'ewctl'):
        release._regular_file(runtime / PACKAGE / (module + '.py'))
    require('Contents/Resources/runtime' not in trees[0], 'Embedded runtime is not supported')
    if installed:
        if require_finder or (app / FINDER).exists():
            signing.verify_manager(app, fingerprint=leaf)
        else:
            signing._verify_code(app, signing.MANAGER_ID, subprocess.run, leaf)
        return trees

    reference = ROOT / 'Apps/MacFoundryApp/Resources'
    require(version == (ROOT / 'VERSION').read_text().strip() and
            info == plistlib.loads((reference / 'Info.plist').read_bytes()), 'Not the formal Manager build')
    require((app / 'Contents/Resources/EcosystemCatalog.json').read_bytes() ==
            (reference / 'EcosystemCatalog.json').read_bytes(), 'Wrong Manager catalog')
    extension = plistlib.loads((app / FINDER / 'Contents/Info.plist').read_bytes())
    require(extension.get('CFBundleExecutable') == 'MacFoundryFinderSync', 'Wrong Finder executable')
    executable(app / FINDER / 'Contents/MacOS/MacFoundryFinderSync')
    files = {'Contents/Resources/EcosystemCatalog.json', 'Contents/Resources/MacFoundry.icns'}
    for prefix, binary in [('', 'MacFoundry'), (str(FINDER) + '/', 'MacFoundryFinderSync')]:
        files.update(prefix + 'Contents/' + name for name in
                     ('Info.plist', 'MacOS/' + binary, '_CodeSignature/CodeResources'))
    require({name for name, item in trees[0].items() if item[0] != 'directory'} == files,
            'Incomplete Manager or additional bundled components')
    for name in files:
        require(release._regular_file(app / name).stat().st_size, f'Empty bundle file: {name}')
    signing.verify_manager(app, fingerprint=leaf)

    for name, item in trees[1].items():
        if name in ('Scripts', 'Runtime', PACKAGE) and item == ('directory',):
            continue
        if name == 'Scripts/ewctl' and item == ('link', 'macfoundry'):
            continue
        require(item[0] == 'file', f'Unexpected runtime entry: {name}')
        if name in (CLI, 'VERSION', 'LICENSE', 'README.md', 'README.zh-CN.md'):
            continue
        path = Path(name)
        require(str(path.parent) == PACKAGE and path.suffix == '.py' and path.stem in PYTHON,
                f'Not a standalone runtime component: {name}')
        source = ast.parse((runtime / name).read_bytes(), filename=name)
        for node in ast.walk(source):
            if isinstance(node, ast.ImportFrom) and node.level and node.module:
                dependency = node.module.split('.')[0]
                require(node.level == 1 and f'{PACKAGE}/{dependency}.py' in trees[1],
                        f'Incomplete standalone runtime: {name} needs {node.module}')
    return trees


def digest(trees):
    return hashlib.sha256(json.dumps(trees, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def idle():
    # Check loaded jobs even when no process is running, and installed custom
    # jobs even when their launchd label differs from the product default.
    markers = ('com.macfoundry.dock-watch', str(RUNTIME), str(APP), 'ew_framework',
               'MacFoundryFinderSync', '/MacOS/MacFoundry')
    def check(text, origin):
        for marker in markers:
            require(marker not in text, f'Active or configured dependency ({origin}): {marker}')

    agents = HOME / 'Library/LaunchAgents'
    if agents.exists():
        for path in agents.iterdir():
            if path.suffix == '.plist':
                check(str(plistlib.loads(path.read_bytes())), path)
    for command in (['/bin/launchctl', 'print', f'gui/{os.getuid()}'],
                    ['/bin/ps', '-axww', '-o', 'pid=,command=']):
        text = subprocess.run(command, check=True, capture_output=True, text=True, timeout=15).stdout
        require(text.strip(), f'Cannot establish idle state: {command[0]}')
        if command[0] == '/bin/ps':
            text = '\n'.join(line for line in text.splitlines() if line.split()[0] != str(os.getpid()))
        check(text, command[0])


def snapshot(path):
    require(path.resolve() == path, f'Linked configuration path: {path}')
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    if path.is_dir():
        return release._tree_inventory(path)
    return release._file_digest(path)


def copy(source, target):
    subprocess.run(['/usr/bin/ditto', '--rsrc', '--extattr', '--acl', source, target], check=True)


def swap(left, right):
    # Darwin RENAME_SWAP keeps both names populated and preserves original
    # ownership, ACLs, extended attributes and nested signatures on rollback.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renamex_np(os.fsencode(left), os.fsencode(right), 0x00000002):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(left))


def identity(path):
    entry = path.stat()
    return entry.st_dev, entry.st_ino


def _cli_links():
    directory = HOME / '.local/bin'
    require(directory.resolve() == directory, f'Linked CLI directory: {directory}')
    links = {}
    for name in ('macfoundry', 'ewctl'):
        path = directory / name
        try:
            target = os.readlink(path)
        except FileNotFoundError:
            target = None
        else:
            require(path.resolve(strict=True) == RUNTIME / CLI, f'Unexpected CLI destination: {path}')
        links[str(path)] = target
    return links


def _backup_pair(app, runtime, leaf):
    release._directory(app / FINDER)
    executable(app / FINDER / 'Contents/MacOS/MacFoundryFinderSync')
    return check_pair(app, runtime, leaf, installed=True, require_finder=True)


_TAR_OPTIONS = ('--mac-metadata', '--acls', '--xattrs')


def _restore_command(archive):
    return ['/usr/bin/tar', '-xpf', str(archive), *_TAR_OPTIONS]


def _archive_and_restore(app, archive, directory):
    # Darwin bsdtar stores resource forks and Finder metadata via copyfile(3).
    restore = _restore_command(archive)
    with archive.open('xb') as stream:
        subprocess.run(['/usr/bin/tar', '-cf', '-', *_TAR_OPTIONS, '-C', app.parent, app.name],
                       stdout=stream, check=True)
        os.fsync(stream.fileno())
    subprocess.run(restore, cwd=directory, check=True)
    return restore


def _archive_app(backup, runtime, leaf, original, *, require_finder=False):
    archive = backup / (APP.name + '.tar')
    with tempfile.TemporaryDirectory(dir=backup, suffix='.noindex') as directory:
        restore = _archive_and_restore(APP, archive, directory)
        restored = Path(directory) / APP.name
        trees = (_backup_pair(restored, runtime, leaf) if require_finder else
                 check_pair(restored, runtime, leaf, installed=True))
        require(trees == original, 'Restored backup pair mismatch')
    return {'slots': [str(archive), str(backup / RUNTIME.name)],
            'appArchiveSHA256': release._file_digest(archive), 'extractAppInEmptyDirectory': restore}


def _backup_only():
    live = (APP, RUNTIME)
    original_ids = [identity(release._directory(path)) for path in live]
    backup = Path(tempfile.mkdtemp(prefix='.mf-pair-', suffix='.noindex', dir=RUNTIME.parent))
    print(f'Backup directory (incomplete until pair.json): {backup}', flush=True)
    # Keep the signing helper's temporary public certificate extraction private too.
    previous = tempfile.tempdir
    try:
        tempfile.tempdir = str(backup)
        leaf = signing._leaf_identity(APP, subprocess.run)
    finally:
        tempfile.tempdir = previous

    links = _cli_links()
    config = {name: snapshot(path) for name, path in CONFIG.items()}
    original = _backup_pair(*live, leaf)
    runtime = backup / RUNTIME.name
    copy(RUNTIME, runtime)
    recovery = _archive_app(backup, runtime, leaf, original, require_finder=True)
    for name, path in CONFIG.items():
        if config[name] is not None:
            copy(path, backup / name)

    for name, expected in config.items():
        require(snapshot(backup / name) == expected, f'Configuration backup mismatch: {name}')
    require(_backup_pair(*live, leaf) == original, 'Installed pair changed during backup')
    for name, path in CONFIG.items():
        require(snapshot(path) == config[name], f'Configuration changed during backup: {name}')
    require(_cli_links() == links, 'CLI links changed during backup')
    require([identity(path) for path in live] == original_ids, 'Installation replaced during backup')

    record = {'mode': 'backup-only', 'leaf': leaf, 'original': digest(original),
              'live': list(map(str, live)), **recovery, 'originalIds': original_ids,
              'cliLinks': links, 'config': {key: [str(path), config[key]] for key, path in CONFIG.items()}}
    pending = backup / 'pair.json.partial'
    with pending.open('x') as stream:
        json.dump(record, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    pending.rename(backup / 'pair.json')
    print(f'Backup verified against before/after checks (not atomic): {backup}/pair.json')


def _check_archive(archive, record, runtime):
    command = _restore_command(archive)
    require(record['extractAppInEmptyDirectory'] == command and
            release._file_digest(archive) == record['appArchiveSHA256'], 'App archive metadata or digest mismatch')
    # Darwin tar includes AppleDouble metadata alongside the bundle. Never run manifest argv.
    seen = set()
    with tarfile.open(archive, 'r:') as bundle:
        for member in bundle:
            path = Path(member.name)
            require((path.is_relative_to(APP.name) or (member.name == '._' + APP.name and member.isfile())) and
                    '..' not in path.parts and str(path) == member.name and path not in seen and
                    (member.isdir() or member.isfile() or member.issym()) and not member.issparse(),
                    f'Invalid App archive entry: {member.name!r}')
            if member.issym():
                target = Path(os.path.normpath(path.parent / member.linkname))
                require(target.is_relative_to(APP.name), f'Unsafe App archive link: {path}')
            seen.add(path)
    with tempfile.TemporaryDirectory(dir='/private/tmp', prefix='mf-recovery-', suffix='.noindex') as directory:
        subprocess.run(command, cwd=directory, check=True)
        return _backup_pair(Path(directory).resolve() / APP.name, runtime, record['leaf'])


def _check_recovery(manifest):
    backup = manifest.parent
    require(manifest.name == 'pair.json' and not any(
        backup.is_relative_to(path) or path.is_relative_to(backup) for path in (APP, RUNTIME, *CONFIG.values())),
        'Expected a separate backup pair.json')
    record = json.loads(release._regular_file(manifest).read_bytes(), object_pairs_hook=release._unique_keys)
    require(isinstance(record, dict) and record.get('mode') == 'backup-only', 'Expected backup-only manifest')
    fields = {'mode', 'leaf', 'original', 'live', 'slots', 'originalIds', 'cliLinks', 'config'}
    archived = 'appArchiveSHA256' in record
    if archived:
        fields.update(('appArchiveSHA256', 'extractAppInEmptyDirectory'))
    require(set(record) == fields and record['live'] == [str(APP), str(RUNTIME)] and
            isinstance(record['leaf'], str) and re.fullmatch('[0-9a-fA-F]{40}', record['leaf']),
            'Incomplete or incompatible backup manifest')
    ids = record['originalIds']
    require(isinstance(ids, list) and len(ids) == 2 and all(
        isinstance(pair, list) and len(pair) == 2 and all(type(n) is int and n >= 0 for n in pair)
        for pair in ids), 'Invalid original identities')
    links = record['cliLinks']
    require(isinstance(links, dict) and set(links) == {str(HOME / '.local/bin' / name)
            for name in ('macfoundry', 'ewctl')}, 'Invalid CLI link inventory')
    runtime = release._directory(backup / RUNTIME.name)
    for name, target in links.items():
        if target is None:
            continue
        visited = set()
        current = name
        while current in links:
            target = links[current]
            require(current not in visited and isinstance(target, str) and target, f'Invalid CLI link: {name}')
            visited.add(current)
            current = os.path.normpath(Path(current).parent / target)
        require(Path(current).is_relative_to(RUNTIME) and
                (runtime / Path(current).relative_to(RUNTIME)).resolve(strict=True) == runtime / CLI,
                f'Invalid CLI target: {name}')

    app = backup / (APP.name + '.tar' if archived else APP.name)
    require(record['slots'] == [str(app), str(runtime)], 'Backup slots mismatch')
    expected = {manifest.name, app.name, runtime.name}
    config = record['config']
    require(isinstance(config, dict) and set(config) == set(CONFIG), 'Incomplete configuration inventory')
    for name, source in CONFIG.items():
        saved = snapshot(backup / name)
        # JSON represents inventory tuples as arrays; distinguish booleans from integers.
        require(digest(config[name]) == digest([str(source), saved]), f'Configuration mismatch: {name}')
        if saved is not None:
            expected.add(name)
    require({path.name for path in backup.iterdir()} == expected, 'Unexpected or missing backup entries')
    trees = _check_archive(app, record, runtime) if archived else _backup_pair(app, runtime, record['leaf'])
    require(digest(trees) == record['original'], 'Backup pair digest mismatch')
    print(f'Recovery preflight passed (backup only; nothing installed): {manifest}')


def replace(candidate, original, proposed, leaf, config):
    live = (APP, RUNTIME)
    original_ids = [identity(path) for path in live]
    links = _cli_links()
    backup = Path(tempfile.mkdtemp(prefix='.mf-pair-', suffix='.noindex', dir=RUNTIME.parent))
    print(f'Recovery directory: {backup}', flush=True)
    recovery = _archive_app(backup, RUNTIME, leaf, original)
    for name, path in CONFIG.items():
        if config[name] is not None:
            copy(path, backup / name)
            require(snapshot(backup / name) == config[name], f'Configuration backup mismatch: {name}')
    record = {'leaf': leaf, 'original': digest(original), 'candidate': digest(proposed),
              'live': list(map(str, live)), **recovery, 'originalIds': original_ids, 'cliLinks': links,
              'config': {key: [str(path), config[key]] for key, path in CONFIG.items()}}
    app_slot = Path(tempfile.mkdtemp(prefix='.mf-manager-', suffix='.noindex', dir=APP.parent))
    slots = (app_slot / APP.name, backup / RUNTIME.name)
    try:
        _exchange(candidate, original, proposed, leaf, config, slots, record)
    except BaseException:
        # Never discard a possible original after an incomplete rollback.
        if identity(APP) == original_ids[0]:
            shutil.rmtree(app_slot)
        raise
    print(f'Pair installed and verified. Keep the recovery files listed in {backup}/pair.json')


def _exchange(candidate, original, proposed, leaf, config, slots, record):
    live = (APP, RUNTIME)
    backup = slots[1].parent
    original_ids = record['originalIds']
    links = record['cliLinks']
    for source, slot in zip(candidate, slots):
        copy(source, slot)
    require(check_pair(*slots, leaf) == proposed, 'Staged pair changed')
    require(check_pair(*live, leaf, installed=True) == original, 'Installed pair changed')
    pending = backup / 'pair.json.partial'
    with pending.open('x') as stream:
        json.dump(record, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())

    def unchanged():
        require(all(snapshot(path) == config[key] for key, path in CONFIG.items()),
                'Configuration changed externally; preserving live files and snapshots')

    idle()
    unchanged()
    require(_cli_links() == links, 'CLI links changed before replacement')
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGHUP, signal.SIGTERM})
    try:
        for path, slot, expected in zip(live, slots, original_ids):
            require(identity(path) == expected, f'Installation changed: {path}')
            swap(path, slot)
        require(check_pair(*live, leaf) == proposed, 'Installed candidate mismatch')
        require(check_pair(*slots, leaf, installed=True) == original, 'Backup pair mismatch')
        unchanged()
        require(_cli_links() == links, 'CLI links changed during replacement')
        pending.rename(backup / 'pair.json')
    except BaseException as failure:
        errors = []
        for path, slot, expected in reversed(list(zip(live, slots, original_ids))):
            try:
                if identity(path) != expected:
                    require(identity(slot) == expected, f'Original not found: {slot}')
                    swap(path, slot)
            except (ValueError, OSError) as error:
                errors.append(str(error))
        if errors:
            raise RuntimeError(f'Incomplete rollback; retain {backup}: {errors}') from failure
        require(check_pair(*live, leaf, installed=True) == original, f'Rollback mismatch; retain {backup}')
        print('Original App and runtime restored; configuration was not written.', file=sys.stderr)
        raise
    else:
        # The verified archive is now authoritative. Never swap back a partially
        # removed bundle if cleanup fails, and defer termination until it finishes.
        shutil.rmtree(slots[0].parent)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument('release', type=Path, nargs='?')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--backup-only', action='store_true', help='Back up the installed pair without a release')
    mode.add_argument('--check-recovery', type=Path, metavar='PAIR_JSON', help='Verify a backup without installing it')
    mode.add_argument('--apply', metavar='APPROVED_PAIR_SHA256', help='Replace only this approved pair')
    args = parser.parse_args()
    if (args.backup_only or args.check_recovery is not None) == (args.release is not None):
        parser.error('Specify --backup-only, --check-recovery PAIR_JSON or a release directory')
    require(sys.platform == 'darwin' and os.getuid() == os.geteuid() != 0 and Path.home() == HOME,
            'Requires a non-root macOS login user')
    if args.check_recovery is not None:
        return _check_recovery(args.check_recovery.absolute())
    require(not any(os.environ.get(prefix + key) for prefix in ('MF_', 'EW_')
                    for key in ('CLI_PATH', 'REPO_ROOT', 'STATE_DIR')), 'Runtime or state override is set')
    if not args.backup_only:
        root = release._directory(args.release.absolute())
        candidate = (root / APP.name, root / 'CLI-SDK')
        for path in candidate:
            release._directory(path)
            for live in (APP, RUNTIME):
                require(not (path.is_relative_to(live) or live.is_relative_to(path) or path.samefile(live)),
                        'Candidate and installed paths overlap')
    lock = os.open(release._directory(RUNTIME.parent), os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.backup_only:
            return _backup_only()
        idle()
        config = {key: snapshot(path) for key, path in CONFIG.items()}
        leaf = signing._leaf_identity(release._directory(APP), subprocess.run)
        original = check_pair(APP, RUNTIME, leaf, installed=True)
        proposed = check_pair(*candidate, leaf)
        approved = digest(proposed)
        print(f'Installed leaf: {leaf}\nStandalone pair SHA-256: {approved}')
        if args.apply is not None:
            require(args.apply == approved, 'Pair digest does not match approval')
            replace(candidate, original, proposed, leaf, config)
    finally:
        os.close(lock)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, SyntaxError, plistlib.InvalidFileException,
            tarfile.TarError, subprocess.SubprocessError) as exc:
        sys.exit(f'Manager replacement failed: {exc}')
