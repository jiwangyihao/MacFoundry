# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Rebuild or check the reviewed catalog without network access or native builds.

Offline: python3 Verification/CatalogManager/generate.py [--check]
External: python3 Verification/CatalogManager/generate.py PLAN PLIST_DIR
          --first-batch-summary SUMMARY [--check]

history.json freezes reviewed plan tables and the current-package target projection.
Its tableSnapshotSHA256 checks those tables; planSHA256 retains the audited full-plan
provenance without shipping unrelated planning text. native.json is the sole historical
key/directory/group association and evidence ledger. Native identities and manifest
hashes come from the checkout, never from the generated resource or binary receipts.
"""

import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
# --check must not create repository bytecode caches either.
if __name__ == '__main__':
    sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'Runtime'))
from ew_framework.catalog import RESOURCE, validate_catalog
from Scripts.check_release_catalog import _document, _source_modules, _unique_keys


INPUTS = Path('Verification/CatalogManager')


def offline_history(root):
    snapshot = _document((root / INPUTS / 'history.json').read_bytes())
    raw = ''.join(snapshot['planTables']).encode('utf-8')
    if (snapshot['schemaVersion'] != 1 or
            hashlib.sha256(raw).hexdigest() != snapshot['tableSnapshotSHA256']):
        raise ValueError('Offline historical table snapshot SHA256 mismatch')
    targets = {bid: set(targets) for bid, targets in snapshot['currentTargets'].items()}
    return raw, targets, snapshot['planSHA256']


def native_associations(entries, root, summary):
    ledger = _document((root / INPUTS / 'native.json').read_bytes())
    if ledger['schemaVersion'] != 1:
        raise ValueError('Unsupported native evidence ledger version')
    sources = _source_modules(root)
    bindings = ledger['bindings']
    directories = [binding['directory'] for binding in bindings.values()]
    if len(directories) != len(set(directories)) or set(directories) != sources.keys():
        raise ValueError('Native bindings do not cover source modules exactly once')
    indexed = {entry['id']: entry for entry in entries}
    sdk = ledger['directSDK']
    if summary is not None:
        first_batch_evidence(summary, sdk, sources)
    for key, binding in bindings.items():
        entry = indexed.get(key)
        if entry is None or entry['kind'] != 'candidate':
            raise ValueError(f'{key}: missing candidate for native association')
        directory, group = binding['directory'], binding['group']
        source = sources[directory]
        defaults = ledger['groups'][group]
        source_test = binding.get('sourceTest', defaults.get('sourceTest'))
        host = defaults['host']
        if not source_test or not (root / source_test).is_file():
            raise ValueError(f'{directory}: missing reviewed source test')
        if host not in source['targets']:
            raise ValueError(f'{directory}: reviewed fixture host is not a manifest target')
        proof = dict(sourceVerified=True, sourceTest=source_test,
                     binaryVerification='build/ecosystem-modules/index.json',
                     manifestSHA256=source['manifestSHA256'])
        fixture = binding.get('fixture')
        release_build = binding.get('releaseBuild')
        current_release = release_build and release_build['manifestSHA256'] == source['manifestSHA256']
        current_fixture = fixture and fixture['manifestSHA256'] == source['manifestSHA256']
        if current_release:
            proof['binarySHA256'] = release_build['binarySHA256']
        elif current_fixture:
            proof['binarySHA256'] = fixture['binarySHA256']
        proof['host'] = host
        if current_fixture and (not current_release or release_build['binarySHA256'] == fixture['binarySHA256']):
            if 'receipts' in fixture:
                proof['receiptSHA256'] = ledger['receiptSets'][fixture['receipts']]
            # A shared report is not a grant to the entire group or a rebuilt binary.
            if sdk['packages'].get(directory) == fixture['binarySHA256']:
                if any(h['bundleId'] not in source['targets'] for h in sdk['hosts']):
                    raise ValueError(f'{directory}: SDK host is not a manifest target')
                proof['directSDK'] = {k: sdk[k] for k in ('summarySHA256', 'hosts')}
        elif fixture:
            proof['historicalFixture'] = {k: fixture[k] for k in ('manifestSHA256', 'binarySHA256')}
        entry['native'] = dict(id=source['id'], directory=directory, group=group, verification=proof)


def links(text):
    return re.findall(r'\((https://github\.com/[^)]+)\)', text)


def rows(section):
    return [[value.strip() for value in line[1:-1].split('|')]
            for line in section.splitlines() if line.startswith('| ')][2:]


def current_targets(sources):
    result = {}
    for filename in ('off.plist', 'packages_v2.plist', 'featuredRepo_packages_v2.plist',
                     'myPaidRepo_packages_v2.plist', 'mytweaks_packages_v2.plist', 'mytweaks_packages.plist'):
        data = plistlib.loads((sources / filename).read_bytes())
        for record in data.values() if isinstance(data, dict) else data:
            result.setdefault(record['package'], set()).update(
                target['BundleIdentifier'] for target in record.get('targets', [])
                if target.get('BundleIdentifier'))
    return result


def first_batch_evidence(summary, evidence, sources):
    raw = Path(summary).read_bytes()
    if hashlib.sha256(raw).hexdigest() != evidence['summarySHA256']:
        raise ValueError('Unreviewed first-batch SDK summary SHA256')
    report = json.loads(raw, object_pairs_hook=_unique_keys)
    apps = report['apps']
    expected_hosts = {host['bundleId'] for host in evidence['hosts']}
    if (report['firstBatchRealAppChecksPassed'] is not True or len(apps) != 2 or
            {app['bundleId'] for app in apps} != expected_hosts):
        raise ValueError('Incomplete first-batch SDK host evidence')
    expected = {sources[directory]['id']: binary for directory, binary in evidence['packages'].items()}
    hosts = []
    for app in apps:
        packages = app['packages']
        if len(packages) != len(expected) or {p['id']: p['sha256'] for p in packages} != expected:
            raise ValueError(f"{app['bundleId']}: SDK evidence does not match frozen binaries")
        checks = ('allImagesUnmapped', 'documentBytesUnchanged', 'accessibilityTitleAndDocumentUnchanged',
                  'restoredImageExactlyMatchesBaseline')
        if (app['steps'] != 13 or not all(app[key] is True for key in checks) or
                app['baseline'] != app['restored'] or app['baselineImageSha256'] != app['restoredImageSha256']):
            raise ValueError(f"{app['bundleId']}: incomplete SDK restoration evidence")
        hosts.append(dict(bundleId=app['bundleId'], steps=app['steps'],
                          proxyHiddenAtBaseline=app['baseline']['proxyHidden'],
                          restoredImageSHA256=app['restoredImageSha256']))
    if hosts != evidence['hosts']:
        raise ValueError('First-batch SDK host evidence differs from reviewed summary')


def generate(plan=None, sources=None, summary=None, *, root=ROOT):
    root = Path(root).resolve()
    if (plan is None) != (sources is None):
        raise ValueError('Supply both plan and plist sources, or neither')
    if plan is None:
        raw, targets, plan_sha256 = offline_history(root)
    else:
        raw, targets = Path(plan).read_bytes(), current_targets(Path(sources))
        plan_sha256 = hashlib.sha256(raw).hexdigest()
    local, community, excluded, ledger = map(rows, raw.decode('utf-8').split('\n## ')[-4:])
    records = {r[0]: r for r in ledger}
    entries = []
    for kind, section in [('candidate', local + community), ('excluded', excluded)]:
        for label, ids, host, feature, refs, license_text, reason in section:
            name, *aliases = label.split(' / ')
            urls = links(refs) + links(ids) + links(license_text)
            upstream = re.sub(r'\[([^]]+)\]\([^)]+\)', r'\1', license_text)
            gaps = []
            packages = []
            numbers = re.findall(r'\[(D\d+)\]', ids)
            for number in numbers:
                _, names, bid, evidence, presence, versions, _ = records[number]
                bid = bid.strip('`')
                if bid not in ids or (bid in targets) != (presence == '在录'):
                    raise ValueError(f'{number}: package identity or HEAD mismatch')
                if '误标' in names:
                    gaps.append(names)
                else:
                    aliases.extend(part for part in names.split(' / ') if part != name)
                versions = versions.split(', ')
                if '缺' in versions:
                    gaps.append(f'{bid}: 部分记录缺少版本')
                packages.append(dict(bundleId=bid, versions=sorted(set(versions) - {'缺'}),
                                     historicalOnly=bid not in targets, targets=sorted(targets.get(bid, ()))))
                urls.extend(links(evidence))
            if name == 'MouseTerm':
                aliases.append('MouseTerm_plus')
            if not links(refs):
                gaps.append('仅有目录证据，项目仓库未知')
            if '未知' in upstream or '未识别' in upstream or '未定' in upstream:
                gaps.append('上游授权待核实')
            if '未知' in feature or '未知' in host:
                gaps.append('宿主或功能证据不完整')
            if not packages:
                gaps.append('未核实历史版本')
            bundle_ids = re.findall(r'`([^`]+)`', ids)
            if not bundle_ids:
                gaps.append('原始 bundle ID 未知')
            priority = re.search(r'\bP[012]\b', reason) if kind == 'candidate' else None
            key = 'history-' + ('-'.join(numbers) or hashlib.sha256((name + '\n' + urls[0]).encode()).hexdigest()[:16])
            item = dict(id=key, kind=kind, name=name, aliases=list(dict.fromkeys(aliases)),
                        bundleIds=bundle_ids, packages=packages, host=host, feature=feature,
                        sourceURLs=list(dict.fromkeys(urls)), upstreamLicense=upstream,
                        priority=priority[0] if priority else None,
                        reason=reason[3:] if priority else reason,
                        evidenceGaps=gaps)
            entries.append(item)
    native_associations(entries, root, summary)
    doc = dict(schemaVersion=1, planSHA256=plan_sha256, entries=entries)
    validate_catalog(doc)
    return doc


def differences(actual, expected, path='catalog'):
    """Report changed leaves only; identify historical rows by stable key, not position."""
    if type(actual) is not type(expected):
        yield f'{path}: expected {type(expected).__name__}, found {type(actual).__name__}'
    elif isinstance(expected, dict):
        for key in sorted(actual.keys() - expected.keys()):
            yield f'{path}.{key}: unexpected'
        for key, value in expected.items():
            if key not in actual:
                yield f'{path}.{key}: missing'
            else:
                yield from differences(actual[key], value, f'{path}.{key}')
    elif isinstance(expected, list):
        if path == 'catalog.entries':
            if any(not isinstance(row, dict) or not isinstance(row.get('id'), str) for row in actual):
                yield f'{path}: invalid entry identity'
                return
            indexed = {row['id']: row for row in actual}
            if len(indexed) != len(actual):
                yield f'{path}: duplicate entry identity'
                return
            wanted = {row['id']: row for row in expected}
            if indexed.keys() == wanted.keys() and list(indexed) != list(wanted):
                yield f'{path}: entry order differs'
            for key in sorted(indexed.keys() - wanted.keys()):
                yield f'{path}[{key}]: unexpected'
            for key, row in wanted.items():
                if key not in indexed:
                    yield f'{path}[{key}]: missing'
                else:
                    yield from differences(indexed[key], row, f'{path}[{key}]')
        else:
            for i in range(max(len(actual), len(expected))):
                if i >= len(actual):
                    yield f'{path}[{i}]: missing'
                elif i >= len(expected):
                    yield f'{path}[{i}]: unexpected'
                else:
                    yield from differences(actual[i], expected[i], f'{path}[{i}]')
    elif actual != expected:
        yield f'{path}: {json.dumps(actual, ensure_ascii=False)} -> {json.dumps(expected, ensure_ascii=False)}'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('plan', type=Path, nargs='?')
    parser.add_argument('sources', type=Path, nargs='?')
    parser.add_argument('--first-batch-summary', type=Path,
                        help='Optional reviewed first-batch-real-summary.json; never grants new evidence')
    parser.add_argument('--output', type=Path, default=ROOT / RESOURCE)
    parser.add_argument('--check', action='store_true', help='Report drift without writing any files')
    args = parser.parse_args(argv)
    if (args.plan is None) != (args.sources is None):
        parser.error('Supply both plan and plist sources, or neither')
    try:
        document = generate(args.plan, args.sources, args.first_batch_summary)
        expected = (json.dumps(document, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        actual = args.output.read_bytes() if args.output.exists() else None
        if actual == expected:
            return 0
        if args.check:
            if actual is None:
                print(f'{args.output}: missing')
            else:
                changes = differences(json.loads(actual, object_pairs_hook=_unique_keys), document)
                first = next(changes, None)
                print(first if first is not None else 'catalog: serialization differs')
                for change in changes:
                    print(change)
            return 1
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(expected)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
