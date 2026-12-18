#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Read-only release catalog checks; never build, sign, rewrite metadata or grant trust."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
RESOURCE = Path('Apps/MacFoundryApp/Resources/EcosystemCatalog.json')
INDEX = Path('build/ecosystem-modules/index.json')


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


def _check_index(repo, sources, natives):
    index_path = repo / INDEX
    # A source checkout may have no build output. Once the output directory
    # exists, a missing index is a partial build, not a source-only release.
    if not index_path.parent.exists() and not index_path.parent.is_symlink():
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
        if hashlib.sha256(_regular_file(package / 'module.json').read_bytes()).hexdigest() != source['manifestSHA256']:
            raise ValueError(f'Stale packaged module.json: {directory}')
        image = _regular_file(package / source['entryDylib'])
        digest = hashlib.sha256()
        with image.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        if not image.stat().st_size or digest.hexdigest() != binary:
            raise ValueError(f'Build index binarySHA256 does not match file: {directory}')
    return True


def check_catalog(repo, *, catalog=None, app=None):
    """Validate declarations and optional built-file hashes, then compare the sealed resource read-only."""
    repo = Path(repo).resolve()
    catalog = repo / RESOURCE if catalog is None else Path(catalog).absolute()
    data = _regular_file(catalog).read_bytes()
    sources = _source_modules(repo)
    natives = _catalog_modules(_document(data), sources)
    indexed = _check_index(repo, sources, natives)
    if app is not None:
        resource = Path(app).absolute() / 'Contents/Resources/EcosystemCatalog.json'
        if _regular_file(resource).read_bytes() != data:
            raise ValueError('App catalog differs from the expected source catalog; never repair a signed bundle')
    return len(natives), indexed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root', type=Path, default=ROOT)
    parser.add_argument('--catalog', type=Path, help='Expected catalog; defaults to the checked-in App resource')
    parser.add_argument('--app', type=Path, help='Compare an existing App resource without writing or rebuilding')
    args = parser.parse_args(argv)
    try:
        count, indexed = check_catalog(args.repo_root, catalog=args.catalog, app=args.app)
    except (OSError, ValueError) as exc:
        parser.exit(1, f'Release catalog check failed: {exc}\n')
    print(f'Release catalog metadata consistent: {count} native declarations; '
          f'build index {"matched" if indexed else "absent (source metadata only)"}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
