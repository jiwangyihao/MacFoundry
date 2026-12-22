#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Read-only release catalog checks; never build, sign, rewrite metadata or grant trust."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import posixpath
import re
import shutil
import stat
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
RESOURCE = Path('Apps/MacFoundryApp/Resources/EcosystemCatalog.json')
INDEX = Path('build/ecosystem-modules/index.json')

# Provenance v1 freezes the release's source scope independently of the packager.
# Outputs (including this index and the signed App) are checked separately.
SOURCE_DIRS = ('Scripts', 'Runtime', 'SDK', 'Modules', 'Sources', 'Verification',
               'Native', 'Apps', 'docs', 'WebExtensions')
SOURCE_FILES = ('README.md', 'README.zh-CN.md', 'LICENSE', 'Makefile', 'VERSION')
SDK_SOURCE_TESTS = ('Tests/test_sdk_contract.py', 'Tests/test_sdk_v1_hooks.py',
                    'Tests/sdk_observer_host.c', 'Tests/sdk_v070_layout.c')
SOURCE_SKIP_DIRS = frozenset({'__pycache__', '.git', 'build', '.build', '.venv', 'node_modules', '.DS_Store'})
SOURCE_SKIP_SUFFIXES = frozenset({'.pyc', '.pyo', '.o', '.d'})


def _regular_file(path):
    if path.resolve() != path or not path.is_file():
        raise ValueError(f'Missing, linked or non-regular metadata input: {path}')
    return path


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key: {key}')
        result[key] = value
    return result


def _document(data):
    document = json.loads(data, object_pairs_hook=_unique_keys)
    if not isinstance(document, dict) or type(document.get('schemaVersion')) is not int or document['schemaVersion'] != 1:
        raise ValueError('Expected a schemaVersion 1 metadata object')
    return document


def _segment(value):
    if (not isinstance(value, str) or not value or value.startswith('.') or
            any(char in value for char in ('/', '\\', '\0'))):
        raise ValueError(f'Invalid local catalog directory: {value!r}')
    return value


def _source_modules(repo):
    modules, ids = {}, set()
    for path in sorted((repo / 'Modules').glob('*/module.json')):
        data = _regular_file(path).read_bytes()
        manifest = _document(data)
        image = manifest.get('entryDylib')
        # Probe-backed built-ins and non-SDK packages have separate release artifacts.
        if (manifest.get('abiVersion') != 1 or manifest.get('entryProbe') or
                not isinstance(image, str) or not image.endswith('.dylib')):
            continue
        directory = _segment(path.parent.name)
        mid = manifest.get('id')
        targets = manifest.get('targets')
        if (not isinstance(mid, str) or not mid.startswith('com.macfoundry.') or mid in ids or
                image != f'lib{directory}.dylib' or manifest.get('license') != 'MPL-2.0' or
                not isinstance(targets, list) or not targets or
                any(not isinstance(target, dict) or not isinstance(target.get('bundleId'), str) or
                    not target['bundleId'] for target in targets)):
            raise ValueError(f'Invalid or duplicate ecosystem declaration: {path}')
        ids.add(mid)
        modules[directory] = dict(id=mid, directory=directory, entryDylib=image,
                                  manifestSHA256=hashlib.sha256(data).hexdigest(),
                                  targets=[target['bundleId'] for target in targets])
    if not modules:
        raise ValueError('No source ecosystem module declarations found')
    return modules


def _catalog_modules(document, sources):
    entries = document.get('entries')
    if not isinstance(entries, list) or not entries:
        raise ValueError('Missing catalog entries')
    natives, entry_ids, native_ids = {}, set(), set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('id'), str) or not entry['id']:
            raise ValueError('Invalid catalog entry')
        if entry['id'] in entry_ids:
            raise ValueError(f"Duplicate catalog entry: {entry['id']}")
        entry_ids.add(entry['id'])
        if 'native' not in entry:
            continue
        native = entry['native']
        if not isinstance(native, dict) or entry.get('kind') != 'candidate':
            raise ValueError(f"Invalid native association: {entry['id']}")
        directory = _segment(native.get('directory'))
        _segment(native.get('group'))
        mid = native.get('id')
        if not isinstance(mid, str) or mid in native_ids or directory in natives:
            raise ValueError(f'Duplicate or invalid native identity: {directory}')
        native_ids.add(mid)
        source = sources.get(directory)
        if source is None or mid != source['id']:
            raise ValueError(f'Catalog identity does not match source module.json: {directory}')
        verification = native.get('verification')
        if (not isinstance(verification, dict) or
                verification.get('manifestSHA256') != source['manifestSHA256']):
            raise ValueError(f'Stale catalog manifestSHA256: {directory}')
        if verification.get('binaryVerification') not in (None, INDEX.as_posix()):
            raise ValueError(f'Unexpected binary verification index: {directory}')
        natives[directory] = native
    if natives.keys() != sources.keys():
        raise ValueError(f'Incomplete native catalog; missing={sorted(sources.keys() - natives.keys())}, '
                         f'extra={sorted(natives.keys() - sources.keys())}')
    return natives


def _check_index(repo, sources, natives, *, source_only=False, expected_commit=None):
    index_path = repo / INDEX
    # Only explicit development checks may accept a completely absent output tree.
    # A partial tree is never source-only, even in development mode.
    if source_only and not index_path.parent.exists() and not index_path.parent.is_symlink():
        return False
    index = _document(_regular_file(index_path).read_bytes())
    rows = index.get('modules')
    if not isinstance(rows, list):
        raise ValueError('Invalid ecosystem build index modules')
    records, ids = {}, set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invalid ecosystem build index record')
        directory = _segment(row.get('directory'))
        mid = row.get('id')
        if not isinstance(mid, str) or mid in ids or directory in records:
            raise ValueError(f'Duplicate or invalid build index identity: {directory}')
        ids.add(mid)
        records[directory] = row
    if records.keys() != sources.keys():
        raise ValueError('Build index does not contain the complete source/catalog set')
    if {path.name for path in index_path.parent.iterdir()} - {'index.json', *sources}:
        raise ValueError('Unindexed files or directories in ecosystem output')
    for directory, source in sources.items():
        row = records[directory]
        if any(row.get(key) != value for key, value in source.items()):
            raise ValueError(f'Build index does not match source module.json: {directory}')
        verification = natives[directory]['verification']
        binary = row.get('binarySHA256')
        if (not isinstance(binary, str) or len(binary) != 64 or
                any(char not in '0123456789abcdef' for char in binary) or
                verification.get('binarySHA256') != binary or
                verification.get('binaryVerification') != INDEX.as_posix()):
            raise ValueError(f'Catalog/build index binarySHA256 mismatch: {directory}')
        package = index_path.parent / directory
        _directory(package)
        if {path.name for path in package.iterdir()} - {'module.json', source['entryDylib']}:
            raise ValueError(f'Unindexed package files: {directory}')
        if hashlib.sha256(_regular_file(package / 'module.json').read_bytes()).hexdigest() != source['manifestSHA256']:
            raise ValueError(f'Stale packaged module.json: {directory}')
        image = _regular_file(package / source['entryDylib'])
        digest = hashlib.sha256()
        with image.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        if not image.stat().st_size or digest.hexdigest() != binary:
            raise ValueError(f'Build index binarySHA256 does not match file: {directory}')
    if expected_commit is not None:
        _check_source_identity(repo, index.get('provenance'), expected_commit)
    return True


def check_catalog(repo, *, catalog=None, app=None, source_only=False, expected_commit=None):
    """Require indexed files; optionally bind their provenance to an independently trusted commit."""
    if source_only and app is not None:
        raise ValueError('--source-only cannot validate a release App')
    if expected_commit is not None:
        _validate_commit(expected_commit)
        if source_only or catalog is not None:
            raise ValueError('Source identity requires the strict index and checked-in catalog; no source-only/alternate catalog')
    repo = Path(repo).resolve()
    catalog = repo / RESOURCE if catalog is None else Path(catalog).absolute()
    data = _regular_file(catalog).read_bytes()
    sources = _source_modules(repo)
    natives = _catalog_modules(_document(data), sources)
    indexed = _check_index(repo, sources, natives, source_only=source_only, expected_commit=expected_commit)
    if app is not None:
        resource = Path(app).resolve() / 'Contents/Resources/EcosystemCatalog.json'
        if _regular_file(resource).read_bytes() != data:
            raise ValueError('App catalog differs from the expected source catalog; never repair a signed bundle')
    return len(natives), indexed


def _file_digest(path):
    digest = hashlib.sha256()
    with _regular_file(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _directory(path):
    if path.resolve() != path or not path.is_dir():
        raise ValueError(f'Missing, linked or non-directory release input: {path}')
    return path


def _tree_inventory(root, *, skip_dirs=(), skip_suffixes=(), skip_names=(), skip_entry=None):
    """Hash files and record directories/relative file links without following directory links."""
    root = _directory(root)
    inventory = {}
    def unreadable(error):
        raise error

    for parent, directories, files in os.walk(root, followlinks=False, onerror=unreadable):
        directories[:] = [name for name in directories if name not in skip_dirs]
        files = [name for name in files if name not in skip_names and Path(name).suffix not in skip_suffixes]
        for name in directories + files:
            path = Path(parent) / name
            relative = path.relative_to(root).as_posix()
            if skip_entry is not None and skip_entry(path, relative):
                continue
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                target = os.readlink(path)
                resolved = path.resolve()
                if (os.path.isabs(target) or '\\' in target or not resolved.is_relative_to(root) or
                        not resolved.is_file()):
                    raise ValueError(f'Unsafe release link: {relative}')
                inventory[relative] = ('link', target)
            elif stat.S_ISDIR(mode):
                inventory[relative] = ('directory',)
            elif stat.S_ISREG(mode):
                inventory[relative] = ('file', _file_digest(path), bool(mode & 0o111))
            else:
                raise ValueError(f'Non-regular release entry: {relative}')
    return inventory


def _same_tree(actual, expected, label):
    if actual != expected:
        missing = sorted(expected.keys() - actual.keys())[:8]
        extra = sorted(actual.keys() - expected.keys())[:8]
        changed = sorted(key for key in actual.keys() & expected.keys() if actual[key] != expected[key])[:8]
        raise ValueError(f'{label} differs; missing={missing}, extra={extra}, changed={changed}')


def _validate_commit(commit):
    if not isinstance(commit, str) or re.fullmatch(r'[0-9a-f]{40}', commit) is None:
        raise ValueError('Expected a full lowercase 40-character trusted source commit')


def _source_digest(repo):
    """SHA256 of v1 domain prefix + canonical ASCII JSON records, each followed by LF.

    Records are [relative POSIX path, type, ...], ordered by path: directories;
    files with SHA256 and executable boolean; links with their relative target.
    Timestamps, outputs and caches are not source identity. Never write a receipt.
    """
    digest = hashlib.sha256(b'MacFoundry release source identity v1\n')

    def record(name, value):
        digest.update(json.dumps([name, *value], ensure_ascii=True, separators=(',', ':')).encode('ascii'))
        digest.update(b'\n')

    files = SOURCE_FILES + (SDK_SOURCE_TESTS if (repo / 'SDK').is_dir() else ())
    for name in sorted(SOURCE_DIRS + files):
        path = repo / name
        if not path.exists() and not path.is_symlink():
            continue
        if name in SOURCE_DIRS:
            record(name, ('directory',))
            inventory = _tree_inventory(path, skip_dirs=SOURCE_SKIP_DIRS,
                                        skip_suffixes=SOURCE_SKIP_SUFFIXES, skip_names=('.DS_Store',))
            for relative, value in sorted(inventory.items()):
                record(name + '/' + relative, value)
        else:
            record(name, ('file', _file_digest(path), bool(path.stat().st_mode & 0o111)))
    return digest.hexdigest()


def _check_source_identity(repo, provenance, expected_commit):
    # The index is evidence, never the authority for the expected commit.
    if (not isinstance(provenance, dict) or
            set(provenance) != {'schemaVersion', 'sourceCommit', 'sourceSHA256'} or
            type(provenance.get('schemaVersion')) is not int or provenance['schemaVersion'] != 1):
        raise ValueError('Expected complete schemaVersion 1 build index provenance')
    if provenance['sourceCommit'] != expected_commit:
        raise ValueError('Build index sourceCommit does not match the trusted source commit')
    recorded = provenance['sourceSHA256']
    if (not isinstance(recorded, str) or re.fullmatch(r'[0-9a-f]{64}', recorded) is None or
            recorded != _source_digest(repo)):
        raise ValueError('Release payload/source differs from build index sourceSHA256')


def _unpack_archive(archive, destination, prefix):
    """Validate all member paths/types before writing only to a private temporary directory."""
    with tarfile.open(archive, 'r:gz') as bundle:
        members = {}
        for member in bundle:
            name = member.name
            parts = name.split('/')
            if (not name or '\\' in name or '\0' in name or
                    any(part in ('', '.', '..') for part in parts) or parts[0] != prefix or
                    name in members or not (member.isdir() or member.isfile() or member.issym()) or
                    member.issparse()):
                raise ValueError(f'Unsafe or duplicate release archive member: {name!r}')
            members[name] = member
        if prefix not in members or not members[prefix].isdir():
            raise ValueError('Missing release archive root directory')
        for name, member in members.items():
            parent = posixpath.dirname(name)
            while parent:
                if parent in members and not members[parent].isdir():
                    raise ValueError(f'Archive member has a non-directory ancestor: {name}')
                parent = posixpath.dirname(parent)
            if member.issym():
                target = member.linkname
                linked = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                if (not target or target.startswith('/') or '\\' in target or '\0' in target or
                        not linked.startswith(prefix + '/') or linked not in members or
                        not members[linked].isfile()):
                    raise ValueError(f'Unsafe release archive link: {name}')
        for name, member in members.items():
            path = destination / name
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as source, path.open('xb') as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                # Preserve only executability for comparison, never privileged mode bits.
                path.chmod(0o700 if member.mode & 0o111 else 0o600)
        # No links exist while files/directories are being created.
        for name, member in members.items():
            if member.issym():
                path = destination / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(member.linkname)
    return destination / prefix


def _source_payload(repo, app_inventory):
    # Load layout constants only from this trusted checkout, never from an archive.
    spec = importlib.util.spec_from_file_location('_release_layout', Path(__file__).with_name('package_release.py'))
    layout = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(layout)
    expected = {}

    def add(relative, record):
        expected[relative] = record
        parent = posixpath.dirname(relative)
        while parent:
            expected[parent] = ('directory',)
            parent = posixpath.dirname(parent)

    def add_tree(relative, inventory):
        add(relative, ('directory',))
        for name, record in inventory.items():
            add(relative + '/' + name, record)

    for name in layout.INCLUDE_DIRS:
        if (repo / name).is_dir():
            add_tree(name, _tree_inventory(repo / name, skip_dirs=layout.SKIP_DIR_NAMES,
                                          skip_suffixes=layout.SKIP_SUFFIXES, skip_names=('.DS_Store',)))
    files = list(layout.INCLUDE_FILES) + list(layout.OPTIONAL_BUILD_ARTIFACTS)
    if (repo / 'SDK').is_dir():
        files.extend(SDK_SOURCE_TESTS)
    for name in files:
        path = repo / name
        if path.is_file():
            add(name, ('file', _file_digest(path), bool(path.stat().st_mode & 0o111)))
    # This is a strict acceptance requirement, even though the current packager omits it.
    add_tree(INDEX.parent.as_posix(), _tree_inventory(repo / INDEX.parent))
    add_tree('MacFoundry.app', app_inventory)
    return expected


def _release_version(root, app, version):
    numeric = version[1:].partition('-')[0]
    if _regular_file(root / 'VERSION').read_text(encoding='utf-8').strip() != numeric:
        raise ValueError(f'Release VERSION does not match {version}')
    info = plistlib.loads(_regular_file(app / 'Contents/Info.plist').read_bytes())
    if (not isinstance(info, dict) or info.get('CFBundleIdentifier') != 'com.macfoundry.Manager' or
            info.get('CFBundleShortVersionString') != numeric):
        raise ValueError(f'App version or identity does not match release {version}')
    executable = _segment(info.get('CFBundleExecutable'))
    if not _regular_file(app / 'Contents/MacOS' / executable).stat().st_size:
        raise ValueError('Release App executable is empty')


def _release_checksums(artifacts, prefix):
    expected = {prefix + '.tar.gz', prefix + '.dmg'}
    records = {}
    for line in _regular_file(artifacts / 'SHA256SUMS.txt').read_text(encoding='ascii').splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  ([^/\\]+)', line)
        if match is None or match[2] in records:
            raise ValueError('Invalid or duplicate release checksum record')
        records[match[2]] = match[1]
    if records.keys() != expected:
        raise ValueError('Release checksum manifest must contain exactly the tar.gz and DMG')
    for name, digest in records.items():
        path = _regular_file(artifacts / name)
        if not path.stat().st_size or _file_digest(path) != digest:
            raise ValueError(f'Release checksum does not match file: {name}')


def check_release_artifacts(repo, *, artifacts_dir, version, app, dmg_root, expected_commit):
    """Read existing archives and a read-only mounted volume; never run packaged code or repair inputs."""
    if not isinstance(version, str) or not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?', version):
        raise ValueError('Expected a release SemVer tag')
    _validate_commit(expected_commit)
    repo = Path(repo).resolve()
    # Canonicalize explicit roots once (macOS /tmp and /var are system aliases).
    # Descendants remain uncanonicalized so linked metadata/subdirectories are rejected.
    app = _directory(Path(app).resolve())
    artifacts = _directory(Path(artifacts_dir).resolve())
    volume = _directory(Path(dmg_root).resolve())
    _release_version(repo, app, version)
    result = check_catalog(repo, app=app, expected_commit=expected_commit)
    reference_app = _tree_inventory(app)
    reference_index = _regular_file(repo / INDEX).read_bytes()
    prefix = f'MacFoundry-{version}-macos-arm64'
    _release_checksums(artifacts, prefix)
    with tempfile.TemporaryDirectory(prefix='mf-release-inspect-') as temporary:
        unpacked = _unpack_archive(artifacts / (prefix + '.tar.gz'), Path(temporary).resolve(), prefix)
        for tree, bundled_app in ((unpacked, unpacked / 'MacFoundry.app'),
                                  (volume / 'CLI-SDK', volume / 'MacFoundry.app')):
            _release_version(tree, bundled_app, version)
            check_catalog(tree, app=bundled_app, expected_commit=expected_commit)
            if _regular_file(tree / INDEX).read_bytes() != reference_index:
                raise ValueError('Release build index differs from the checked source index')
            _same_tree(_tree_inventory(bundled_app), reference_app, 'Release App')
        tar_inventory = _tree_inventory(unpacked)
        _same_tree(tar_inventory, _source_payload(repo, reference_app), 'Release payload/source')
        cli_inventory = {key: value for key, value in tar_inventory.items()
                         if key != 'MacFoundry.app' and not key.startswith('MacFoundry.app/')}
        _same_tree(_tree_inventory(volume / 'CLI-SDK'), cli_inventory, 'DMG CLI-SDK')
        for name in ('README.md', 'README.zh-CN.md', 'LICENSE'):
            if name in cli_inventory and _file_digest(volume / name) != _file_digest(unpacked / name):
                raise ValueError(f'DMG document differs from tar.gz: {name}')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root', type=Path, default=ROOT)
    parser.add_argument('--catalog', type=Path, help='Expected catalog; defaults to the checked-in App resource')
    parser.add_argument('--app', type=Path, help='Compare an existing App resource without writing or rebuilding')
    parser.add_argument('--expected-commit', help='Trusted full Git SHA (formal workflow: GITHUB_SHA); require v1 source provenance')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--require-index', action='store_false', dest='source_only',
                      help='Require complete indexed files (the default, mandatory for formal releases)')
    mode.add_argument('--source-only', action='store_true',
                      help='Non-release development only: allow an entirely absent build output tree')
    parser.set_defaults(source_only=False)
    parser.add_argument('--artifacts-dir', type=Path, help='Existing formal tar.gz, DMG and SHA256SUMS directory')
    parser.add_argument('--version', help='Release tag for final artifact verification')
    parser.add_argument('--dmg-root', type=Path, help='Existing read-only mounted DMG root; caller must unmount it')
    args = parser.parse_args(argv)
    final = any(value is not None for value in (args.artifacts_dir, args.version, args.dmg_root))
    if final and (not all((args.artifacts_dir, args.version, args.dmg_root, args.app, args.expected_commit)) or
                  args.source_only or args.catalog is not None):
        parser.error('Final artifact verification requires --artifacts-dir, --version, --dmg-root, --app and --expected-commit; no source-only/alternate catalog')
    try:
        if final:
            count, indexed = check_release_artifacts(args.repo_root, artifacts_dir=args.artifacts_dir,
                                                     version=args.version, app=args.app, dmg_root=args.dmg_root,
                                                     expected_commit=args.expected_commit)
        else:
            count, indexed = check_catalog(args.repo_root, catalog=args.catalog, app=args.app,
                                           source_only=args.source_only, expected_commit=args.expected_commit)
    except (OSError, ValueError, tarfile.TarError, plistlib.InvalidFileException) as exc:
        parser.exit(1, f'Release catalog check failed: {exc}\n')
    print(f'Release catalog metadata consistent: {count} native declarations; '
          f'build index {"matched" if indexed else "absent (explicit source metadata only)"}'
          + ('; tar.gz and mounted DMG matched' if final else ''), file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
