#!/usr/bin/env python3
"""Back up or replace Manager/Finder Sync and the production runtime as a pair.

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
The transaction normally terminates only this user's exact installed Manager after
persisting the backup. --manage-dock-watch approves login job stop/restart;
--manage-finder approves deselection and stopping this product's appex, never Finder.
Use --restore PATH/TO/pair.json with the same approvals to reverse an installation
or finish interrupted rollback. Only use the trusted transaction's own manifest.
Run as the console login user. No build, signing, policy or permission changes.
"""
import argparse
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from xml.parsers.expat import ExpatError

sys.dont_write_bytecode = True
import check_release_catalog as release
import sign_manager as signing
import package_release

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
sys.path.insert(0, str(ROOT / 'Runtime'))
from ew_framework.ewctl import _parse_pluginkit_entries
from ew_framework.launchagent import (LaunchAgentManager, ServiceConfig, build_launchagent_plist,
                                      parse_launchctl_print, stop_succeeded, window_stream_ready,
                                      _observation_age_ms, NATIVE_STATUS_MAX_AGE_MS)
from ew_framework.observer_identity import IdentityError, process_identity, same_identity
from ew_framework.app_observer_session import _registration

WATCH = LaunchAgentManager(ServiceConfig(
    repo_root=RUNTIME, python_executable=RUNTIME.parent / 'venv/bin/python',
    state_dir=CONFIG['settings'], log_dir=HOME / 'Library/Logs/MacFoundry',
    modules_dir=RUNTIME.parent / 'modules', module_path=RUNTIME / 'Modules/DockZeroSlot/DockZeroSlotProbe.js'))
_LIVE_FILES = {WATCH.cfg.status_path.name, WATCH.cfg.events_path.name,
               'app-observer/session.json', 'app-observer/control.lock', 'app-observer/session.lock',
               'app-observer/broker.stderr', 'app-observer/reader.stderr'}
_LIVE_TEMP = re.compile(r'(?:\.daemon-status-|app-observer/\.session\.json\.)[a-z0-9_]{8}\.tmp')
PROTECTED = {'watch.plist': WATCH.cfg.plist_path, 'admission.json': WATCH.cfg.store_path,
             'zero_slot_policy.json': WATCH.cfg.policy_path}
PROTECTED['settings'] = CONFIG['settings']
PREFERENCES = {name: path for name, path in CONFIG.items() if name != 'settings'}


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

    package_release.check_production_runtime(runtime)
    return trees


def digest(trees):
    return hashlib.sha256(json.dumps(trees, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def check_dependency(text, origin):
    for marker in ('com.macfoundry.dock-watch', str(RUNTIME), str(APP), 'ew_framework',
                   'MacFoundryFinderSync', '/MacOS/MacFoundry'):
        require(marker not in text, f'Active or configured dependency ({origin}): {marker}')


def scan_launchagents(*, managed):
    agents = HOME / 'Library/LaunchAgents'
    if not agents.exists():
        return
    for path in agents.iterdir():
        if path.suffix != '.plist' or (managed and path == WATCH.cfg.plist_path):
            continue
        raw = path.read_bytes()
        try:
            value = plistlib.loads(raw)
        except (plistlib.InvalidFileException, ExpatError, ValueError):
            check_dependency(raw.decode('utf-8', errors='replace'), path)
            converted = subprocess.run(['/usr/bin/plutil', '-convert', 'json', '-o', '-', '--', str(path)],
                                       capture_output=True, text=True, timeout=10)
            require(converted.returncode == 0, f'Cannot parse LaunchAgent {path}: '
                    f'plutil exit={converted.returncode}: {converted.stdout}{converted.stderr}')
            try:
                value = json.loads(converted.stdout)
            except ValueError as error:
                raise ValueError(f'Invalid native LaunchAgent conversion for {path}: {error}') from error
        check_dependency(str(value), path)


def idle(*, managed):
    # Loaded jobs and process scans still apply to malformed on-disk jobs.
    scan_launchagents(managed=managed)
    for command in (['/bin/launchctl', 'print', f'gui/{os.getuid()}'],
                    ['/bin/ps', '-axww', '-o', 'pid=,command=']):
        text = subprocess.run(command, check=True, capture_output=True, text=True, timeout=15).stdout
        require(text.strip(), f'Cannot establish idle state: {command[0]}')
        if command[0] == '/bin/ps':
            text = '\n'.join(line for line in text.splitlines() if line.split()[0] != str(os.getpid()))
        elif managed:
            # A disabled-services override can remain visible after bootout.
            require(not watch_state()['loaded'], 'dock-watch reloaded during transaction')
            text = '\n'.join(line for line in text.splitlines() if not re.fullmatch(
                rf'\s*"{re.escape(WATCH.cfg.label)}"\s*=>\s*(?:enabled|disabled)\s*', line))
        check_dependency(text, command[0])


def _live_entry(path, relative):
    endpoint = relative == 'app-observer/stream.sock'
    if not endpoint and relative not in _LIVE_FILES and not _LIVE_TEMP.fullmatch(relative):
        return False
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        # Atomic publication or observer shutdown between readdir and lstat.
        return True
    require(stat.S_ISSOCK(mode) if endpoint else stat.S_ISREG(mode),
            f'Unexpected runtime entry type: {path}')
    return True


def _saved_entry(path, relative):
    require(not _live_entry(path, relative), f'Runtime state in settings backup: {path}')
    return False


def snapshot(path, *, saved_settings=False):
    require(path.resolve() == path, f'Linked configuration path: {path}')
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    if path == CONFIG['settings'] or saved_settings:
        tree = release._tree_inventory(path, skip_entry=_saved_entry if saved_settings else _live_entry)
        # An observer restart may create its private directory without any persistent files.
        if tree.get('app-observer') == ('directory',) and not any(
                name.startswith('app-observer/') for name in tree):
            del tree['app-observer']
        return {name: list(entry) for name, entry in tree.items()}
    if path.is_dir():
        return release._tree_inventory(path)
    return release._file_digest(path)


def _copy_config(source, target, inventory):
    if source != CONFIG['settings']:
        copy(source, target)
        return
    # Copy only inventoried entries, never a second unfiltered traversal of live state.
    target.mkdir(mode=0o700)
    for name, entry in inventory.items():
        original, saved = source / name, target / name
        if entry[0] == 'directory':
            saved.mkdir(mode=0o700)
        elif entry[0] == 'link':
            saved.symlink_to(entry[1])
        else:
            shutil.copy2(release._regular_file(original), saved, follow_symlinks=False)
    for name in reversed(inventory):
        if inventory[name][0] == 'directory':
            shutil.copystat(source / name, target / name, follow_symlinks=False)
    shutil.copystat(source, target, follow_symlinks=False)


def _saved_config(backup, key):
    return snapshot(backup / key, saved_settings=key == 'settings')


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
            _copy_config(path, backup / name, config[name])

    for name, expected in config.items():
        require(_saved_config(backup, name) == expected, f'Configuration backup mismatch: {name}')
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
        saved = _saved_config(backup, name)
        # JSON represents inventory tuples as arrays; distinguish booleans from integers.
        require(digest(config[name]) == digest([str(source), saved]), f'Configuration mismatch: {name}')
        if saved is not None:
            expected.add(name)
    require({path.name for path in backup.iterdir()} == expected, 'Unexpected or missing backup entries')
    trees = _check_archive(app, record, runtime) if archived else _backup_pair(app, runtime, record['leaf'])
    require(digest(trees) == record['original'], 'Backup pair digest mismatch')
    print(f'Recovery preflight passed (backup only; nothing installed): {manifest}')


def product_processes(executable_path):
    result = subprocess.run(['/bin/ps', '-axww', '-o', 'pid=,comm='], check=True,
                            capture_output=True, text=True, timeout=10)
    found = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) == 2 and fields[1] == str(executable_path):
            proc = process_identity(int(fields[0]))
            require(proc['uid'] == os.getuid() and proc['executable'] == str(executable_path),
                    'Unexpected product process owner or executable')
            found.append(proc)
    return found


def still_running(proc):
    try:
        return same_identity(proc, process_identity(proc['pid']))
    except IdentityError:
        return False


def stop_manager():
    owners = product_processes(APP / 'Contents/MacOS/MacFoundry')
    require(len(owners) <= 1, 'Multiple installed Manager owners')
    components = []
    registry = CONFIG['settings'] / 'app-observer/session.json'
    if registry.exists():
        meta = json.loads(release._regular_file(registry).read_bytes())
        if any(same_identity(meta.get('owner'), owner) for owner in owners):
            for name in ('broker', 'reader'):
                proc = meta.get(name)
                if isinstance(proc, dict) and still_running(proc):
                    require(proc['uid'] == os.getuid(), 'Unexpected App component owner')
                    components.append(proc)
    # Include App-child startup Python even if it has not published a registry yet.
    rows = subprocess.run(['/bin/ps', '-axww', '-o', 'pid=,ppid='], check=True,
                          capture_output=True, text=True, timeout=10).stdout
    parents = {proc['pid'] for proc in owners + components}
    pending = [(int(pid), int(ppid)) for pid, ppid in (line.split() for line in rows.splitlines())]
    while True:
        children = [(pid, ppid) for pid, ppid in pending if ppid in parents and pid not in parents]
        if not children:
            break
        for pid, ppid in children:
            proc = process_identity(pid)
            require(proc['uid'] == os.getuid() and proc['ppid'] == ppid, 'App child identity changed')
            components.append(proc)
            parents.add(pid)
    for proc in owners:
        require(still_running(proc), 'Manager launch identity changed before SIGTERM')
        os.kill(proc['pid'], signal.SIGTERM)
    deadline = time.monotonic() + 20
    while any(still_running(proc) for proc in owners + components):
        require(time.monotonic() < deadline, 'Manager or its observer components did not exit normally')
        time.sleep(0.2)
    require(not product_processes(APP / 'Contents/MacOS/MacFoundry'), 'Manager restarted during stop')


def health_summary(status):
    observer = status.get('observer') or {}
    return {'loaded': status.get('loaded'), 'lastAction': status.get('lastAction'),
            'lastError': status.get('lastError'), 'observerAlive': observer.get('alive'),
            'observerError': observer.get('lastError'),
            'circuitOpen': (status.get('circuitBreaker') or {}).get('open'),
            'nativeStatusError': status.get('nativeStatusError')}


def original_degraded(status, baseline):
    # Recovery may reproduce only the captured failure, not an unrelated new one.
    return (baseline is not None and baseline.get('lastError') is not None and
            health_summary(status) == baseline)


def watch_session_matches(status, meta, watch):
    observer = status.get('observer') or {}
    return (window_stream_ready(status, watch) and
            observer.get('pid') == meta['reader']['pid'] and
            observer.get('startTime') == meta['reader']['startTime'] and
            observer.get('ownerAppPid') == meta['owner']['pid'] and
            observer.get('ownerAppStart') == meta['owner']['startTime'] and
            observer.get('brokerPid') == meta['broker']['pid'] and
            observer.get('brokerStart') == meta['broker']['startTime'] and
            observer.get('sourceGeneration') == meta['generation'])


def watch_state():
    target = WATCH.service_target
    result = subprocess.run(['/bin/launchctl', 'print', target], capture_output=True, text=True, timeout=10)
    state = parse_launchctl_print(result.returncode, result.stdout, result.stderr, service_target=target)
    require(state['loaded'] is not None, f'Unknown {target}: {state["rawError"]}')
    if state['loaded']:
        expected = build_launchagent_plist(WATCH.cfg)
        fields = [line.strip() for line in result.stdout.splitlines()]
        require(fields[0] == target + ' = {' and f'path = {WATCH.cfg.plist_path}' in fields and
                'arguments = {' in fields, f'Unexpected loaded job: {target}')
        start = fields.index('arguments = {') + 1
        require(fields[start:fields.index('}', start)] == expected['ProgramArguments'],
                f'Loaded arguments differ from installed job: {target}')
    return state


def watch_snapshot(managed):
    state = watch_state()
    path = WATCH.cfg.plist_path
    if not managed:
        require(not state['loaded'] and not path.exists(), 'Installed dock-watch requires --manage-dock-watch')
    else:
        require(plistlib.loads(release._regular_file(path).read_bytes()) == build_launchagent_plist(WATCH.cfg),
                f'Not the production dock-watch plist: {path}')
        require(os.access(WATCH.cfg.python_executable, os.X_OK), 'Missing external venv Python')
    # RunAtLoad cannot reproduce a loaded-but-idle job without starting it.
    require(not state['loaded'] or state['state'] == 'running', 'Cannot reproduce idle or transitioning job')
    proc = process_identity(state['pid']) if state['loaded'] else None
    require(not proc or proc['uid'] == os.getuid(), 'Unexpected dock-watch owner')
    health = None
    if proc:
        status = WATCH._read_daemon_status() or {}
        require(same_identity(status.get('writerIdentity'), proc), 'No current baseline watch writer')
        health = health_summary(status)
    return {'loaded': state['loaded'], 'running': bool(proc), 'process': proc, 'health': health}


def stop_watch(record):
    current = watch_state()
    if not current['loaded']:
        if record['manageWatch']:
            leftovers = WATCH._caches()
            require(leftovers == [], f'dock-watch cleanup not confirmed: {leftovers}')
        return
    require(record['manageWatch'] and record['watch']['loaded'], 'Unexpected active dock-watch')
    if current['pid']:
        require(process_identity(current['pid'])['uid'] == os.getuid(), 'Unexpected dock-watch owner')
    stopped = WATCH.stop(wait_stop=20)
    require(stop_succeeded(stopped, plist_exists=True) and stopped['absenceConfirmed'] and
            stopped['previousPid'] == current['pid'], f'dock-watch stop not confirmed: {stopped}')


def watch_ready(status):
    # reconcileCycles counts attempts, including load_failed and backoff_wait.
    cycles = (status.get('counters') or {}).get('reconcileCycles')
    return (type(cycles) is int and cycles > 0 and status.get('loaded') is True and
            status.get('lastAction') in ('loaded', 'reloaded', 'already_loaded') and
            'lastError' in status and status['lastError'] is None and
            (status.get('observer') or {}).get('alive') is True and
            (status.get('circuitBreaker') or {}).get('open') is False)


def readiness_status(raw):
    # Match LaunchAgentManager.status() age derivation without its lossy projection.
    status = dict(raw)
    status['nativeStatusAgeMs'] = _observation_age_ms(raw.get('nativeStatusObservedUTC'))
    observer = dict(raw.get('observer') or {})
    observer['censusAgeMs'] = _observation_age_ms(observer.get('lastCensusUTC'))
    status['observer'] = observer
    return status


def readiness_failures(status, state, watch, meta, registration_error=None):
    observer = status.get('observer') or {}
    native = status.get('nativeStatus') or {}
    cycles = (status.get('counters') or {}).get('reconcileCycles')
    failures = {}
    def check(field, actual, expected, satisfied):
        if not satisfied:
            failures[field] = {'actual': actual, 'expected': expected}
    check('launchctl.state', state.get('state'), 'running', state.get('state') == 'running')
    check('writerIdentity', status.get('writerIdentity'), watch, same_identity(status.get('writerIdentity'), watch))
    check('counters.reconcileCycles', cycles, 'positive integer', type(cycles) is int and cycles > 0)
    check('lastAction', status.get('lastAction'), ['loaded', 'reloaded', 'already_loaded'],
          status.get('lastAction') in ('loaded', 'reloaded', 'already_loaded'))
    check('lastError', status.get('lastError'), None, 'lastError' in status and status['lastError'] is None)
    for field, actual, expected in (
            ('loaded', status.get('loaded'), True), ('observer.alive', observer.get('alive'), True),
            ('circuitBreaker.open', (status.get('circuitBreaker') or {}).get('open'), False),
            ('observer.connected', observer.get('connected'), True),
            ('observer.launchMethod', observer.get('launchMethod'), 'main_app_session'),
            ('observer.backend', observer.get('backend'), 'accessibility'),
            ('observer.axTrusted', observer.get('axTrusted'), True),
            ('nativeStatus.state', native.get('state'), 'enabled'),
            ('nativeStatus.activeHooks', native.get('activeHooks'), 1),
            ('nativeStatus.faultCount', native.get('faultCount'), 0)):
        check(field, actual, expected, actual is expected if type(expected) is bool else actual == expected)
    for field, actual in (('nativeStatusAgeMs', status.get('nativeStatusAgeMs')),
                          ('observer.censusAgeMs', observer.get('censusAgeMs'))):
        check(field, actual, f'0..{NATIVE_STATUS_MAX_AGE_MS} ms',
              type(actual) in (int, float) and 0 <= actual <= NATIVE_STATUS_MAX_AGE_MS)
    for field, actual in (('observer.pid', observer.get('pid')), ('observer.ownerAppPid', observer.get('ownerAppPid')),
                          ('observer.sourceGeneration', observer.get('sourceGeneration')),
                          ('observer.censusCount', observer.get('censusCount')), ('watchedDockPid', status.get('watchedDockPid'))):
        check(field, actual, 'positive integer', type(actual) is int and actual > 0)
    for field in ('startTime', 'ownerAppStart', 'brokerPid', 'brokerStart'):
        check('observer.' + field, observer.get(field), 'present', bool(observer.get(field)))
    check('observer.censusGeneration', observer.get('censusGeneration'), observer.get('sourceGeneration'),
          observer.get('censusGeneration') == observer.get('sourceGeneration'))
    check('nativeStatusPid', status.get('nativeStatusPid'), status.get('watchedDockPid'),
          status.get('nativeStatusPid') == status.get('watchedDockPid'))
    check('nativeStatusError', status.get('nativeStatusError'), 'empty', not status.get('nativeStatusError'))
    check('registration', registration_error, 'live validated registration', meta is not None)
    if meta is not None:
        for field, expected in (('pid', meta['reader']['pid']), ('startTime', meta['reader']['startTime']),
                                ('ownerAppPid', meta['owner']['pid']), ('ownerAppStart', meta['owner']['startTime']),
                                ('brokerPid', meta['broker']['pid']), ('brokerStart', meta['broker']['startTime']),
                                ('sourceGeneration', meta['generation'])):
            check('registeredObserver.' + field, observer.get(field), expected, observer.get(field) == expected)
    return failures


def write_watch_timeout(backup, raw, status, state, watch, meta, registration_error, identity_error):
    failures = readiness_failures(status, state, watch, meta, registration_error)
    value = {'rawStatus': raw, 'readinessStatus': status, 'launchctl': state, 'watchIdentity': watch,
             'watchIdentityError': identity_error, 'registration': meta, 'registrationError': registration_error,
             'unmet': failures}
    with tempfile.NamedTemporaryFile(mode='w', prefix='watch-timeout-', suffix='.json', dir=backup,
                                     delete=False) as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    print(f'dock-watch timeout evidence: {stream.name}', file=sys.stderr, flush=True)
    for field, detail in failures.items():
        print(f'Unmet {field}: {json.dumps(detail, sort_keys=True)}', file=sys.stderr, flush=True)


def resume_watch(record, backup, *, restoring=False):
    state = watch_state()
    if not record['watch']['loaded']:
        require(not state['loaded'], 'Unexpected dock-watch activation')
        return
    require(record['manageWatch'], 'Missing dock-watch approval')
    require(plistlib.loads(WATCH.cfg.plist_path.read_bytes()) == build_launchagent_plist(WATCH.cfg),
            'Unexpected installed dock-watch configuration')
    if not state['loaded']:
        require(WATCH._check_admission_and_policy()['allowed'], 'Existing dock-watch admission denied')
        subprocess.run(['/bin/launchctl', 'bootstrap', WATCH.domain, WATCH.cfg.plist_path], check=True, timeout=20)
    deadline = time.monotonic() + 20
    while True:
        state = watch_state()
        raw = WATCH._read_daemon_status() or {}
        status = readiness_status(raw)
        watch, identity_error = None, None
        if state.get('pid'):
            try:
                watch = process_identity(state['pid'])
            except IdentityError as error:
                identity_error = str(error)
        meta, registration_error = None, None
        try:
            meta = _registration()
        except (OSError, ValueError, RuntimeError) as error:
            registration_error = f'{type(error).__name__}: {error}'
        if state['state'] == 'running' and same_identity(status.get('writerIdentity'), watch):
            if restoring and original_degraded(status, record['watch'].get('health')):
                print('Original dock-watch degraded state restored (NOT healthy): ' +
                      json.dumps(health_summary(status), sort_keys=True), flush=True)
                return 'original-degraded'
            if watch_ready(status) and ((restoring and not record.get('observerReady')) or
                                       (meta is not None and watch_session_matches(status, meta, watch))):
                return 'healthy'
        if time.monotonic() >= deadline:
            write_watch_timeout(backup, raw, status, state, watch, meta, registration_error, identity_error)
            raise ValueError('No current healthy dock-watch status after bootstrap')
        time.sleep(0.2)


def finder_election():
    query = ['/usr/bin/pluginkit', '-m', '-A', '-D', '-v', '-i', signing.FINDER_ID]
    entries = _parse_pluginkit_entries(subprocess.run(query, check=True, capture_output=True,
                                                       text=True, timeout=15).stdout)
    require(len(entries) == 1 and entries[0]['path'] == str(APP / FINDER) and
            entries[0]['bundleId'] == signing.FINDER_ID, 'Missing or ambiguous installed Finder Sync registration')
    return entries[0]['election']


def elect(value, managed):
    if finder_election() != value:
        require(managed, 'Finder election change requires --manage-finder')
        subprocess.run(['/usr/bin/pluginkit', '-e', value, '-i', signing.FINDER_ID], check=True, timeout=15)
        require(finder_election() == value, 'Finder election not confirmed')


def quiesce(record):
    scan_launchagents(managed=record['manageWatch'])
    stop_manager()
    if record['manageFinder']:
        elect('ignore', True)
        processes = product_processes(APP / FINDER / 'Contents/MacOS/MacFoundryFinderSync')
        for proc in processes:
            require(still_running(proc), 'Finder Sync identity changed before SIGTERM')
            os.kill(proc['pid'], signal.SIGTERM)
        deadline = time.monotonic() + 15
        while product_processes(APP / FINDER / 'Contents/MacOS/MacFoundryFinderSync'):
            require(time.monotonic() < deadline, 'Finder Sync still running; not terminating Finder')
            time.sleep(0.2)
    guard(record)
    stop_watch(record)
    idle(managed=record['manageWatch'])


def save(manifest, record, phase):
    record['phase'] = phase
    with tempfile.NamedTemporaryFile(dir=manifest.parent, delete=False) as stream:
        stream.write(json.dumps(record, indent=2).encode())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, manifest)

    directory = os.open(manifest.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)

def settings():
    links = {}
    directory = release._directory(HOME / '.local/bin')
    for name in ('macfoundry', 'ewctl'):
        try:
            links[str(directory / name)] = os.readlink(directory / name)
        except FileNotFoundError:
            links[str(directory / name)] = None
    return {'preferences': {key: snapshot(path) for key, path in PREFERENCES.items()}, 'links': links}


def guard(record):
    require(Path('/dev/console').stat().st_uid == os.getuid() == record['uid'], 'Console login changed')
    for key, path in PROTECTED.items():
        require(snapshot(path) == record['protected'][key], f'External policy or LaunchAgent change: {path}')


def restore_settings(backup, record, current):
    target = record['settings']
    require(settings() == current, 'Concurrent preference or CLI link change')
    if current == target:
        return
    displaced = Path(tempfile.mkdtemp(dir=backup, prefix='displaced-'))
    save(displaced / 'settings.json', current.copy(), 'displaced')
    for key, path in PREFERENCES.items():
        before = current['preferences'][key]
        if before == target['preferences'][key]:
            continue
        if before is not None:
            copy(path, displaced / key)
            require(snapshot(displaced / key) == before, f'Changed during copy: {path}')
        require(snapshot(path) == before, f'Concurrent preference change: {path}')
        if key.endswith('.plist'):
            domain = str(path.with_suffix(''))
            command = (['delete', domain] if target['preferences'][key] is None else
                       ['import', domain, str(backup / key)])
            subprocess.run(['/usr/bin/defaults', *command], timeout=15, check=True)
        elif target['preferences'][key] is None:
            path.unlink()
        else:
            with tempfile.TemporaryDirectory(dir=path.parent) as directory:
                staged = Path(directory) / key
                copy(backup / key, staged)
                os.replace(staged, path)
    for name, link in target['links'].items():
        if current['links'][name] == link:
            continue
        path = Path(name)
        require(settings()['links'][name] == current['links'][name], f'Concurrent CLI change: {path}')
        if link is None:
            path.unlink()
        else:
            with tempfile.TemporaryDirectory(dir=path.parent) as directory:
                staged = Path(directory) / path.name
                staged.symlink_to(link)
                os.replace(staged, path)
    require(_cli_links() == target['links'], 'CLI link restoration mismatch')
    for key, path in PREFERENCES.items():
        if snapshot(path) != target['preferences'][key]:
            # defaults may serialize the same property list in a different format.
            require(key.endswith('.plist') and plistlib.loads(path.read_bytes()) ==
                    plistlib.loads((backup / key).read_bytes()), f'Preference restoration mismatch: {path}')


def locations(record, backup):
    app_slot = Path(record['appSlot'])
    require(app_slot.parent.parent == APP.parent and app_slot.name == 'Manager' and
            re.fullmatch(r'\.mf-manager-[\w-]+\.noindex', app_slot.parent.name), 'Unexpected Manager slot')
    pairs = []
    for index, (path, slot) in enumerate(((APP, app_slot), (RUNTIME, backup / RUNTIME.name))):
        old, new = record['originalIds'][index], record['candidateIds'][index]
        actual = [list(identity(release._directory(p))) for p in (path, slot)]
        require(old != new and actual in ([old, new], [new, old]), f'Unknown installation or slot: {path}')
        pairs.append((path, slot, actual[0] == old))
    return pairs


def originals(record, backup):
    pairs = locations(record, backup)
    paths = [path if old else slot for path, slot, old in pairs]
    require(digest(_backup_pair(*paths, record['leaf'])) == record['original'], 'Original pair changed')
    return pairs


def interpreter_executable(record):
    baseline = record['watch'].get('process')
    if baseline:
        return baseline['executable']
    # Observe the fixed interpreter after Python starts, not its launcher/symlink.
    child = subprocess.Popen([str(WATCH.cfg.python_executable), '-c',
                              'import sys; print("ready", flush=True); sys.stdin.read(1)'],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        require(select.select([child.stdout], [], [], 5)[0] and child.stdout.readline() == b'ready\n',
                'Fixed interpreter did not start for kernel identity observation')
        actual = process_identity(child.pid)
        require(actual['uid'] == os.getuid(), 'Unexpected fixed interpreter UID')
        return actual['executable']
    finally:
        child.communicate(input=b'\n', timeout=5)


def start_manager(record, backup, *, ensure_observer, preserve_original=False):
    owners = product_processes(APP / 'Contents/MacOS/MacFoundry')
    if preserve_original and owners:
        require(len(owners) == 1 and same_identity(owners[0], record.get('managerIdentity')),
                'Existing Manager is not the original launch identity')
        if ensure_observer:
            meta = _registration()
            require(same_identity(meta['owner'], owners[0]) and
                    meta['broker']['executable'] == interpreter_executable(record),
                    'Original Manager observer identity changed')
        return owners[0]
    require(not owners, 'Manager already running before resume')
    expected_python = interpreter_executable(record) if ensure_observer else None
    attempt = Path(tempfile.mkdtemp(prefix='manager-resume-', dir=backup))
    report = attempt / 'observer.json'
    command = ['/usr/bin/open', '-g', '-n', '-a', str(APP), '--args', '--background']
    if ensure_observer:
        command.extend(['--ensure-approved-observer', '--observer-report', str(report),
                        '--capture-directory', str(attempt / 'captures')])
    subprocess.run(command, check=True, timeout=15)
    deadline = time.monotonic() + 35
    while True:
        owners = product_processes(APP / 'Contents/MacOS/MacFoundry')
        require(len(owners) <= 1, 'Ambiguous resumed Manager')
        if owners and not ensure_observer:
            return owners[0]
        if report.exists():
            value = json.loads(release._regular_file(report).read_bytes())
            print(f'Manager observer report {report}: {json.dumps(value, sort_keys=True)}', flush=True)
            require(value.get('ok') is True, f'Manager observer failed: {value}')
            meta = _registration()
            require(len(owners) == 1 and same_identity(meta['owner'], owners[0]) and
                    all(value.get(name + 'Pid') == meta[name]['pid'] for name in ('owner', 'reader', 'broker')) and
                    meta['broker']['executable'] == expected_python,
                    'Manager report differs from live registered owner/reader/broker')
            return owners[0]
        require(time.monotonic() < deadline, f'No Manager observer report: {report}')
        time.sleep(0.2)


def resume(record, backup, *, restoring=False):
    guard(record)
    if record['manageFinder']:
        subprocess.run(['/usr/bin/pluginkit', '-a', APP / FINDER], check=True, timeout=15)
    elect(record['election'], record['manageFinder'])
    guard(record)
    if not restoring:
        start_manager(record, backup, ensure_observer=record['watch']['loaded'])
    elif record.get('managerRunning'):
        # A missing-session baseline must not be silently upgraded during rollback.
        start_manager(record, backup, ensure_observer=record.get('observerReady', False), preserve_original=True)
    record['resumeHealth'] = resume_watch(record, backup, restoring=restoring)
    guard(record)


def exchange(record, backup, *, restoring):
    # Only defer cancellation between the two Darwin swaps. The durable receipt
    # and inode pairs also cover interruption after either individual rename.
    pairs = locations(record, backup)
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGHUP, signal.SIGTERM})
    try:
        for path, slot, old in (reversed(pairs) if restoring else pairs):
            if restoring and old:
                continue
            require((path, slot, not restoring) in locations(record, backup), 'Installation changed during exchange')
            swap(path, slot)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)


def rollback(manifest, record, current):
    backup = manifest.parent
    guard(record)
    pairs = originals(record, backup)
    require(settings() == current, 'External configuration change during rollback')
    if not all(old for _, _, old in pairs) or current != record['settings']:
        quiesce(record)
        guard(record)
        require(settings() == current, 'External configuration change during rollback')
        originals(record, backup)
        save(manifest, record, 'restoring')
        exchange(record, backup, restoring=True)
        require(all(old for _, _, old in originals(record, backup)), 'Rollback mismatch')
        restore_settings(backup, record, current)
    save(manifest, record, 'resuming-original')
    resume(record, backup, restoring=True)
    save(manifest, record, 'restored')


def restore(manifest, args):
    backup = manifest.parent
    require(manifest.name == 'pair.json' and backup.parent == RUNTIME.parent and
            re.fullmatch(r'\.mf-pair-[\w-]+\.noindex', backup.name), 'Expected installed transaction pair.json')
    record = json.loads(release._regular_file(manifest).read_bytes(), object_pairs_hook=release._unique_keys)
    require(record.get('mode') == 'replacement' and record.get('phase') in
            ('prepared', 'installed', 'restoring', 'resuming-original', 'restored'), 'Not a replacement receipt')
    require(record['phase'] != 'restored', 'Already restored; refusing a second exchange')
    require((args.manage_dock_watch, args.manage_finder) == (record['manageWatch'], record['manageFinder']),
            'Reauthorize the original lifecycle operations explicitly')
    guard(record)
    for key in (*PREFERENCES, *PROTECTED):
        expected = record['protected'] if key in PROTECTED else record['settings']['preferences']
        require(_saved_config(backup, key) == expected[key], f'Backup configuration changed: {key}')
    current = settings()
    require(set(current['links']) == set(record['settings']['links']), 'Unexpected CLI link paths')
    if current != record['settings']:
        require(args.restore_settings == digest(current), 'Preferences or CLI links changed. Review displaced state '
                f'before approving --restore-settings {digest(current)}: {current}')
    try:
        rollback(manifest, record, current)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise RuntimeError(f'Restore incomplete ({record["phase"]}); keep both slots, '
                           f'resolve the error and retry --restore {manifest}: {error}') from error
    print(f'Original pair, configuration and lifecycle restored: {manifest}')


def replace(candidate, original, proposed, leaf, args):
    live = (APP, RUNTIME)
    require(Path('/dev/console').stat().st_uid == os.getuid(), 'Not the console login user')
    watch = watch_snapshot(args.manage_dock_watch)
    managers = product_processes(APP / 'Contents/MacOS/MacFoundry')
    require(len(managers) <= 1, 'Multiple installed Manager owners')
    observer_ready = False
    if managers:
        try:
            observer_ready = same_identity(_registration()['owner'], managers[0])
        except (OSError, ValueError, RuntimeError):
            pass
    if watch['running']:
        require(WATCH._check_admission_and_policy()['allowed'], 'Installed dock-watch admission denied')
        for path in (WATCH.cfg.module_path, WATCH.cfg.dylib_path):
            name = str(path.relative_to(RUNTIME))
            require(original[1][name] == proposed[1][name], f'Would require new approval: {name}')
    election = finder_election()
    require(args.manage_finder or election == 'ignore', 'Enabled Finder Sync requires --manage-finder')
    record = {'mode': 'replacement', 'uid': os.getuid(), 'leaf': leaf, 'original': digest(original),
              'candidate': digest(proposed), 'originalIds': [list(identity(p)) for p in live],
              'manageWatch': args.manage_dock_watch, 'watch': watch, 'manageFinder': args.manage_finder,
              'election': election, 'settings': settings(),
              'managerRunning': bool(managers), 'managerIdentity': managers[0] if managers else None,
              'observerReady': observer_ready,
              'protected': {key: snapshot(path) for key, path in PROTECTED.items()}}
    require(record['settings']['links'] == _cli_links(), 'CLI targets changed')
    backup = Path(tempfile.mkdtemp(prefix='.mf-pair-', suffix='.noindex', dir=RUNTIME.parent))
    manifest = backup / 'pair.json'
    print(f'Recovery transaction: {manifest}', flush=True)
    record.update(_archive_app(backup, RUNTIME, leaf, original, require_finder=True))
    for key, path in {**PREFERENCES, **PROTECTED}.items():
        expected = record['protected'] if key in PROTECTED else record['settings']['preferences']
        if expected[key] is not None:
            _copy_config(path, backup / key, expected[key])
        require(_saved_config(backup, key) == expected[key], f'Configuration backup mismatch: {key}')
    # The non-.app slot keeps the original inode without advertising another installed Manager.
    app_slot = Path(tempfile.mkdtemp(prefix='.mf-manager-', suffix='.noindex', dir=APP.parent)) / 'Manager'
    slots = (app_slot, backup / RUNTIME.name)
    for source, slot in zip(candidate, slots):
        copy(source, slot)
    record.update(appSlot=str(app_slot), candidateIds=[list(identity(p)) for p in slots])
    require(check_pair(*slots, leaf) == proposed, 'Staged pair changed')
    require(all(old for _, _, old in originals(record, backup)), 'Installed pair changed')
    guard(record)
    require(settings() == record['settings'] and watch_snapshot(args.manage_dock_watch) == watch and
            finder_election() == election, 'External state changed during preparation')
    require(product_processes(APP / 'Contents/MacOS/MacFoundry') == managers,
            'Manager changed during preparation')
    save(manifest, record, 'prepared')
    try:
        quiesce(record)
        guard(record)
        require(settings() == record['settings'], 'External configuration change before replacement')
        exchange(record, backup, restoring=False)
        require(check_pair(*live, leaf) == proposed, 'Installed candidate mismatch')
        require(not any(old for _, _, old in originals(record, backup)), 'Original pair not in slots')
        require(settings() == record['settings'] and _cli_links() == record['settings']['links'],
                'Configuration changed during replacement')
        resume(record, backup)
        save(manifest, record, 'installed')
    except Exception as failure:
        try:
            rollback(manifest, record, record['settings'])
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            raise RuntimeError(f'Incomplete rollback; retain both slots and use --restore {manifest}: {error}') from failure
        print(f'Original pair and lifecycle restored automatically ({record.get("resumeHealth")}).', file=sys.stderr)
        raise
    print(f'Production pair installed. Retain both slots and {manifest} for --restore.')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument('release', type=Path, nargs='?')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--backup-only', action='store_true', help='Back up the installed pair without a release')
    mode.add_argument('--check-recovery', type=Path, metavar='PAIR_JSON', help='Verify a backup without installing it')
    mode.add_argument('--apply', metavar='APPROVED_PAIR_SHA256', help='Replace only this approved pair')
    mode.add_argument('--restore', type=Path, metavar='PAIR_JSON', help='Restore the original installation')
    parser.add_argument('--manage-dock-watch', action='store_true', help='Approve login dock-watch stop and restart')
    parser.add_argument('--manage-finder', action='store_true', help='Approve Finder Sync election changes')
    parser.add_argument('--restore-settings', metavar='CURRENT_SHA256', help='Approve replacing changed preferences and CLI links')
    args = parser.parse_args()
    if args.restore_settings is not None and args.restore is None:
        parser.error('--restore-settings requires --restore')
    if (args.backup_only or args.check_recovery is not None or args.restore is not None) == (args.release is not None):
        parser.error('Specify --backup-only, --check-recovery PAIR_JSON, --restore PAIR_JSON or a release directory')
    if (args.manage_dock_watch or args.manage_finder) and args.apply is None and args.restore is None:
        parser.error('Lifecycle approvals require --apply or --restore')
    require(sys.platform == 'darwin' and os.getuid() == os.geteuid() != 0 and Path.home() == HOME,
            'Requires a non-root macOS login user')
    if args.check_recovery is not None:
        return _check_recovery(args.check_recovery.absolute())
    require(not any(os.environ.get(prefix + key) for prefix in ('MF_', 'EW_')
                    for key in ('CLI_PATH', 'REPO_ROOT', 'STATE_DIR')), 'Runtime or state override is set')
    if args.release is not None:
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
        if args.restore is not None:
            return restore(args.restore.absolute(), args)
        leaf = signing._leaf_identity(release._directory(APP), subprocess.run)
        original = check_pair(APP, RUNTIME, leaf, installed=True)
        proposed = check_pair(*candidate, leaf)
        approved = digest(proposed)
        print(f'Installed leaf: {leaf}\nProduction pair SHA-256: {approved}')
        if args.apply is not None:
            require(args.apply == approved, 'Pair digest does not match approval')
            replace(candidate, original, proposed, leaf, args)
    finally:
        os.close(lock)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, SyntaxError, plistlib.InvalidFileException,
            tarfile.TarError, subprocess.SubprocessError) as exc:
        sys.exit(f'Manager replacement failed: {exc}')
