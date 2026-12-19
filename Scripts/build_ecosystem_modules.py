#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Build all universal SDK v1 ecosystem modules and publish a verified index.json."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = 'ecosystem-modules'
_COMMIT_RE = re.compile(r'^[0-9a-f]{40}$')


def _load_checker():
    spec = importlib.util.spec_from_file_location(
        '_release_catalog_checker', Path(__file__).with_name('check_release_catalog.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _resolve_source_commit(repo, requested):
    if requested is not None:
        if not _COMMIT_RE.fullmatch(requested):
            raise ValueError('Expected a full lowercase 40-character source commit SHA')
        return requested
    proc = subprocess.run(
        ['git', 'rev-parse', '--verify', 'HEAD^{commit}'],
        cwd=repo, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or 'Failed to resolve git HEAD commit SHA')
    commit = proc.stdout.strip()
    if not _COMMIT_RE.fullmatch(commit):
        raise ValueError(f'Unexpected git HEAD commit SHA: {commit!r}')
    return commit


def build_modules(repo, *, source_commit=None, include_provenance=True):
    if sys.platform != 'darwin':
        raise RuntimeError('Universal ecosystem builds require macOS, Xcode and codesign')
    repo = Path(repo).resolve()
    checker = _load_checker()
    sources = checker._source_modules(repo)
    build_root = repo / 'build'
    build_root.mkdir(exist_ok=True)
    output = build_root / OUTPUT

    commit = _resolve_source_commit(repo, source_commit) if include_provenance else None
    source_sha = checker._source_digest(repo) if include_provenance else None

    with tempfile.TemporaryDirectory(prefix='.ecosystem-', dir=build_root) as tmp:
        staged = Path(tmp) / OUTPUT
        staged.mkdir(parents=True, exist_ok=True)
        records = []
        for directory, source in sorted(sources.items()):
            mod_dir = repo / 'Modules' / directory
            makefile = mod_dir / 'Makefile'
            if mod_dir.is_symlink() or makefile.is_symlink() or not makefile.is_file():
                raise ValueError(f'Missing or linked module Makefile: {mod_dir}')
            package = staged / directory
            package.mkdir(parents=True, exist_ok=True)
            rel_out = os.path.relpath(package, mod_dir)
            subprocess.run(
                ['make', f'OUT_DIR={rel_out}', 'all'],
                cwd=mod_dir, check=True, stdout=sys.stderr,
            )
            image = package / source['entryDylib']
            if image.is_symlink() or not image.is_file() or not image.stat().st_size:
                raise ValueError(f'Missing or invalid built dylib: {image}')
            archs = subprocess.check_output(
                ['xcrun', 'lipo', '-archs', str(image)], text=True,
            ).strip().split()
            if set(archs) != {'arm64', 'arm64e'}:
                raise RuntimeError(f'{directory}: expected universal arm64/arm64e slices, got {archs}')
            req = '-R=identifier "' + source['id'] + '"'
            subprocess.run(
                ['/usr/bin/codesign', '--verify', '--strict', '--all-architectures', req, str(image)],
                check=True, stdout=sys.stderr,
            )
            shutil.copyfile(mod_dir / 'module.json', package / 'module.json')
            records.append({
                'id': source['id'],
                'directory': directory,
                'entryDylib': source['entryDylib'],
                'manifestSHA256': source['manifestSHA256'],
                'binarySHA256': _sha256_file(image),
                'targets': source['targets'],
            })

        index = {'schemaVersion': 1, 'modules': records}
        if include_provenance:
            index['provenance'] = {
                'schemaVersion': 1,
                'sourceCommit': commit,
                'sourceSHA256': source_sha,
            }
        (staged / 'index.json').write_text(json.dumps(index, indent=2) + '\n', encoding='utf-8')

        previous = Path(tmp) / 'previous'
        if output.exists() or output.is_symlink():
            output.rename(previous)
        try:
            staged.rename(output)
        except OSError:
            if previous.exists():
                previous.rename(output)
            raise
    return index


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root', type=Path, default=ROOT)
    parser.add_argument('--source-commit', help='Full 40-hex commit SHA for provenance (defaults to git HEAD)')
    parser.add_argument('--no-provenance', action='store_true', help='Omit schemaVersion 1 source provenance')
    args = parser.parse_args(argv)
    try:
        index = build_modules(
            args.repo_root,
            source_commit=args.source_commit,
            include_provenance=not args.no_provenance,
        )
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f'Ecosystem build failed: {exc}\n')
    print(f"Built {len(index['modules'])} modules: build/{OUTPUT}/index.json")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
