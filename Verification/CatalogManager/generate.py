# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Rebuild the offline resource from an audited plan and its public plist snapshots."""

import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'Runtime'))
from ew_framework.catalog import RESOURCE, validate_catalog


# Bind reviewed history IDs, not display names: two unrelated projects are called Goodbye.
MAPPINGS = {
    'history-D35': ('WindowTitleHider', 'window-title-hider', 'classic-window-modules'),
    'history-D34': ('WindowIconHider', 'window-icon-hider', 'classic-window-modules'),
    'history-D54': ('NoShadows', 'no-shadows', 'classic-window-modules'),
    'history-D44': ('MEMiniMe', 'memini-me', 'batch2-modules'),
    'history-04f99bf18f54087c': ('StopStoplightLight', 'stop-stoplight-light', 'batch2-modules'),
    'history-477e1042a6b8b346': ('LessWidgets', 'less-widgets', 'batch2-modules'),
    'history-D78': ('WinBuddy', 'win-buddy', 'batch2-modules'),
    'history-D02': ('Afloat', 'afloat', 'batch3-modules'),
    'history-D03': ('AfloatX', 'afloat-x', 'batch3-modules'),
    'history-D47-D48': ('MoreMenu', 'more-menu', 'batch3-modules'),
    'history-06860af5a1fc771f': ('MenuFinder', 'menu-finder', 'batch3-modules'),
    'history-D73': ('TerminalCopyOnSelect', 'terminal-copy-on-select', 'host-specific-modules'),
    'history-D63': ('PreviewNoSidebar', 'preview-no-sidebar', 'host-specific-modules'),
    'history-D18-D19': ('FinderSidebar', 'finder-sidebar', 'host-specific-modules'),
    'history-D36': ('Goodbye', 'goodbye', 'batch5-modules'),
    'history-03fc3c4d5abbf171': ('FFS', 'ffs-zoom', 'batch5-modules'),
    'history-D37-D38': ('GrayFocus', 'gray-focus', 'batch5-modules'),
    'history-D80': ('ZestyWin', 'zesty-win', 'batch5-modules'),
    'history-D10': ('BlurFocus', 'blur-focus', 'batch6-modules'),
    'history-D67': ('ScrollbarsOnTheLeft', 'scrollbars-on-the-left', 'batch6-modules'),
    # lightWin (D43) inspired the shadow option, not a second native association.
    'history-D58': ('NoTitleBarTerminal', 'no-titlebar-terminal', 'batch6-modules'),
    # The caffo/menufela fork has a different feature set from fjolnir/Menufela.
    'history-98c7e854805c08c2': ('Menufela', 'menufela', 'batch7-modules'),
    'history-82f6f6e4fa7a9a14': ('TrafficLightsDisabler', 'traffic-lights-disabler', 'batch7-modules'),
    'history-484f03cb016def38': ('WindowInverter', 'window-inverter', 'batch7-modules'),
}

# Fixture and direct SDK evidence are separate; neither is a Manager session result.
FIXTURE_HOSTS = {
    'classic-window-modules': 'com.macfoundry.ecosystem.fixture',
    'batch3-modules': 'com.macfoundry.ecosystem.batch3-fixture',
    'host-specific-modules': 'com.macfoundry.ecosystem.hosts-fixture',
}
# SHA-256 of the independent fixture reports, relative to each build group.
FIXTURE_RECEIPTS = {
    'classic-window-modules': {
        'acceptance.json': '9e7d8307a644e2d3f6bb6552e9f6e53148b270e96c652376055dde8d9ae9477e',
        'ecosystem-fixture/result-arm64.json': 'd7035ce0e9dd5814ac5c841b535a7765da9de992921f7331019501d009ac4aef',
        'ecosystem-fixture/result-arm64e.json': '748cd6bfca38729c861123245f0ba65b905d1af7a366ae217a16138bfa76b329',
    },
    'batch3-modules': {
        'cli.json': '1a6a2ea1c02b0f1b2489674fa06dc89ed55e42288e51fec10281b99f02565843',
        'arm64.json': '33a26ec694cf63d8852bbad1eb511a646b3de50004f6dbf55cffa14583e84a38',
        'arm64e.json': 'd412b4b18dc9bd7b3ec237b9dec4b6c4dee5453a854ad87d25027c80a049caef',
    },
}
FIXTURE_DIGESTS = {
    'WindowTitleHider': ('66c8e64b2163c9316363ce495079d6114d5078c556a98d563cb10219d07202d8',
                         '338e3ffc684933684596d9acbf2ee97bfd9d8f0f9b8f146253a17c185e082a7b'),
    'WindowIconHider': ('065ac29339d40a2a40ae90c4eb8320518ae134ff2e066ca873ec8aee9a9a4c8f',
                        '6b563a34513803d8f23a0d79d6327ae024680fa6d6a5b1a8406b0cff1fbc7231'),
    'NoShadows': ('15facdc020e288373840440cda5d01e9d39ec8eda124e00021b9f56eeceaaa14',
                  '5aa00a6def9bf55b89755ec6e24b4dd407e6e71b2cd72434dc27a6e4ec154850'),
    'Afloat': ('9fc0850bd73fd102818b0ed756543e39deff98c8954cb4c3207cd452416c8289',
               '7b0b278ea1cf41075180c2d3a3606e66e1ad2d03f94cdaa3d0f65c2f1d3c39ec'),
    'AfloatX': ('713c5768364b53ba801376bdb222dc846df11d37dc57a307ec9a6797034abbdd',
                '3653dee371350938a404ea6c2d97e037bc2d25e6c81a96b09d94f29e8effbd7a'),
    'MoreMenu': ('6030df6a26ffb82753ec256325427631f31ea082af6f313da6bab5c61b4fd5cb',
                 '3060aafb915d9d728c263ee416b1fa6fb4e355fc3864ca73c05d4cd8b9ee593a'),
    'MenuFinder': ('9514d1aa66cc3694b85d0154b3b9bb9f599427647127f27a64cef7e280d6952e',
                   'da16c2b20830e847619b7e5b9cbc690002b92e9917d69477f4f233075219fbaf'),
    'TerminalCopyOnSelect': ('f05c91cc0573ec4173695092baa504f62009ec6d200f630ef93872b05d694fef',
                             '72787391a4bf47fba265727d47855ba4c0ef78c452b60654897a021787514b13'),
    'PreviewNoSidebar': ('f5dabacffcbb88350fb91ac351f954223691be999136589093d03a60c7a88693',
                         'ef6eda87c29f43b30031a9440cf6f1d3817dcc225ffccff6a214d9e5669da1b5'),
    'FinderSidebar': ('c0415e8231005aa1c2d84c49b7f45c46f9c804501c96fc7362b2d67aad6e0229',
                      '064e173eb7d83682f1ada93ff87c6bb3621fbf79f8c3025ffb06e36f88eae302'),
}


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


def first_batch_evidence(summary, entries):
    raw = summary.read_bytes()
    report = json.loads(raw)
    apps = report['apps']
    if (report['firstBatchRealAppChecksPassed'] is not True or len(apps) != 2 or
            {app['bundleId'] for app in apps} != {'com.apple.TextEdit', 'com.apple.Preview'}):
        raise ValueError('Incomplete first-batch SDK host evidence')
    batch = [entry['native'] for entry in entries
             if entry.get('native', {}).get('group') == 'classic-window-modules']
    expected = {n['id']: n['verification']['binarySHA256'] for n in batch}
    hosts = []
    for app in apps:
        packages = app['packages']
        if len(packages) != 3 or {p['id']: p['sha256'] for p in packages} != expected:
            raise ValueError(f"{app['bundleId']}: SDK evidence does not match frozen binaries")
        checks = ('allImagesUnmapped', 'documentBytesUnchanged', 'accessibilityTitleAndDocumentUnchanged',
                  'restoredImageExactlyMatchesBaseline')
        if (app['steps'] != 13 or not all(app[key] is True for key in checks) or
                app['baseline'] != app['restored'] or app['baselineImageSha256'] != app['restoredImageSha256']):
            raise ValueError(f"{app['bundleId']}: incomplete SDK restoration evidence")
        hosts.append(dict(bundleId=app['bundleId'], steps=app['steps'],
                          proxyHiddenAtBaseline=app['baseline']['proxyHidden'],
                          restoredImageSHA256=app['restoredImageSha256']))
    for native in batch:
        native['verification']['directSDK'] = dict(summarySHA256=hashlib.sha256(raw).hexdigest(), hosts=hosts)


def generate(plan, sources, summary):
    raw = plan.read_bytes()
    local, community, excluded, ledger = map(rows, raw.decode().split('\n## ')[-4:])
    targets = current_targets(sources)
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
            if kind == 'candidate' and key in MAPPINGS:
                directory, suffix, group = MAPPINGS[key]
                native = dict(id='com.macfoundry.' + suffix, directory=directory, group=group)
                if directory in FIXTURE_DIGESTS:
                    manifest, binary = FIXTURE_DIGESTS[directory]
                    native['verification'] = dict(manifestSHA256=manifest, binarySHA256=binary,
                                                  host=FIXTURE_HOSTS[group])
                    if group in FIXTURE_RECEIPTS:
                        native['verification']['receiptSHA256'] = FIXTURE_RECEIPTS[group]
                item['native'] = native
            entries.append(item)
    first_batch_evidence(summary, entries)
    doc = dict(schemaVersion=1, planSHA256=hashlib.sha256(raw).hexdigest(), entries=entries)
    validate_catalog(doc)
    return doc


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    parser.add_argument('sources', type=Path)
    parser.add_argument('--first-batch-summary', type=Path, required=True,
                        help='Frozen first-batch-real-summary.json from the bounded SDK checks')
    args = parser.parse_args()
    document = generate(args.plan, args.sources, args.first_batch_summary)
    (ROOT / RESOURCE).write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
