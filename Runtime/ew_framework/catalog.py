# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Read the offline historical index. A mapping is never an installation grant."""

import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit


RESOURCE = Path('Apps/MacFoundryApp/Resources/EcosystemCatalog.json')


def validate_catalog(document):
    if document.get('schemaVersion') != 1:
        raise ValueError('Unsupported ecosystem catalog version')
    entries = document['entries']
    if Counter(row['kind'] for row in entries) != {'candidate': 174, 'excluded': 42}:
        raise ValueError('Incomplete ecosystem snapshot')
    if Counter(row['priority'] for row in entries if row['kind'] == 'candidate') != {
        'P0': 12, 'P1': 94, 'P2': 68,
    }:
        raise ValueError('Inconsistent whole-module priorities')
    ids, packages, native_ids = set(), set(), set()
    versions = 0
    for entry in entries:
        key = entry['id']
        if not key or key in ids:
            raise ValueError(f'Duplicate or empty entry ID: {key}')
        ids.add(key)
        for field in ('name', 'host', 'feature', 'reason', 'upstreamLicense'):
            if not entry[field].strip():
                raise ValueError(f'{key}: missing {field}')
        if not entry['sourceURLs']:
            raise ValueError(f'{key}: missing public source')
        for url in entry['sourceURLs']:
            parts = urlsplit(url)
            if parts.scheme != 'https' or parts.netloc != 'github.com':
                raise ValueError(f'{key}: unsupported reference')
        for package in entry['packages']:
            bid = package['bundleId']
            if not bid or bid in packages:
                raise ValueError(f'{key}: duplicate historical ID: {bid}')
            packages.add(bid)
            values = package['versions']
            if len(values) != len(set(values)) or any(not v or v == '缺' for v in values):
                raise ValueError(f'{key}: invalid or duplicate historical version')
            versions += len(values)
        native = entry.get('native')
        if native:
            mid = native['id']
            if entry['kind'] != 'candidate' or mid in native_ids or not mid.startswith('com.macfoundry.'):
                raise ValueError(f'{key}: invalid native association')
            native_ids.add(mid)
    if len(packages) != 80 or versions != 207:
        raise ValueError('Incomplete package history')
    return entries


def load_catalog(repo_root):
    return validate_catalog(json.loads((Path(repo_root) / RESOURCE).read_text(encoding='utf-8')))
