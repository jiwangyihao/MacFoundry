# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Offline catalog regeneration, drift and frozen-evidence regression checks."""
import copy
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from Verification.CatalogManager import generate as generator


class CatalogGenerationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reviewed_bytes = (ROOT / generator.RESOURCE).read_bytes()
        cls.reviewed = json.loads(cls.reviewed_bytes)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / generator.RESOURCE
        paths = [generator.INPUTS / name for name in ('generate.py', 'history.json', 'native.json')]
        paths += [Path('Runtime/ew_framework/catalog.py'), Path('Scripts/check_release_catalog.py')]
        paths += [path.relative_to(ROOT) for path in (ROOT / 'Modules').glob('*/module.json')]
        paths += sorted({Path(entry['native']['verification']['sourceTest'])
                         for entry in self.reviewed['entries'] if 'native' in entry})
        for path in paths:
            destination = self.root / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, destination)

    def read_json(self, relative):
        return json.loads((self.root / relative).read_bytes())

    def write_json(self, relative, document):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        return path

    def seed_output(self, document=None):
        self.output.parent.mkdir(parents=True, exist_ok=True)
        if document is None:
            self.output.write_bytes(self.reviewed_bytes)
        else:
            self.write_json(generator.RESOURCE, document)
        os.utime(self.output, ns=(1_600_000_000_123_456_789, 1_600_000_000_123_456_789))

    def state(self):
        return {str(path.relative_to(self.root)): (path.stat().st_mtime_ns,
                                                 hashlib.sha256(path.read_bytes()).hexdigest())
                for path in self.root.rglob('*') if path.is_file()}

    def cli(self, *args):
        return subprocess.run([sys.executable, str(self.root / generator.INPUTS / 'generate.py'),
                               *map(str, args)], cwd=self.root, capture_output=True, text=True, timeout=5)

    def natives(self, document):
        return {entry['native']['directory']: entry['native']
                for entry in document['entries'] if 'native' in entry}

    def legacy_inputs(self):
        snapshot = self.read_json(generator.INPUTS / 'history.json')
        plan = self.root / 'external-plan.md'
        plan.write_text(''.join(snapshot['planTables']), encoding='utf-8')
        sources = self.root / 'external-plists'
        sources.mkdir()
        filenames = ('off.plist', 'packages_v2.plist', 'featuredRepo_packages_v2.plist',
                     'myPaidRepo_packages_v2.plist', 'mytweaks_packages_v2.plist', 'mytweaks_packages.plist')
        records = [[] for _ in filenames]
        for index, (bid, targets) in enumerate(snapshot['currentTargets'].items()):
            records[index % len(records)].append(dict(package=bid, targets=[
                {'BundleIdentifier': target} for target in targets]))
        for index, filename in enumerate(filenames):
            # Exercise both plist container shapes and target union across files.
            data = records[index] if index % 2 else {str(i): r for i, r in enumerate(records[index])}
            (sources / filename).write_bytes(plistlib.dumps(data))
        return plan, sources

    def legacy_expected(self, plan):
        expected = copy.deepcopy(self.reviewed)
        expected['planSHA256'] = hashlib.sha256(plan.read_bytes()).hexdigest()
        return expected

    def sdk_report(self):
        ledger = self.read_json(generator.INPUTS / 'native.json')
        packages = [dict(id=self.read_json(Path('Modules') / directory / 'module.json')['id'], sha256=digest)
                    for directory, digest in ledger['directSDK']['packages'].items()]
        apps = []
        for host in ledger['directSDK']['hosts']:
            baseline = dict(proxyHidden=host['proxyHiddenAtBaseline'])
            apps.append(dict(bundleId=host['bundleId'], packages=copy.deepcopy(packages), steps=13,
                             baseline=baseline, restored=baseline.copy(),
                             baselineImageSha256=host['restoredImageSHA256'],
                             restoredImageSha256=host['restoredImageSHA256'],
                             allImagesUnmapped=True, documentBytesUnchanged=True,
                             accessibilityTitleAndDocumentUnchanged=True,
                             restoredImageExactlyMatchesBaseline=True))
        return dict(firstBatchRealAppChecksPassed=True, apps=apps)

    def freeze_test_report(self, report):
        # Synthetic reports and their trust roots exist only in this isolated test checkout.
        summary = self.write_json('synthetic-sdk-summary.json', report)
        ledger = self.read_json(generator.INPUTS / 'native.json')
        ledger['directSDK']['summarySHA256'] = hashlib.sha256(summary.read_bytes()).hexdigest()
        self.write_json(generator.INPUTS / 'native.json', ledger)
        return summary

    def test_offline_generation_preserves_entire_reviewed_catalog(self):
        document = generator.generate(root=self.root)
        self.assertEqual(document, self.reviewed)
        self.assertEqual(len(self.natives(document)), 34)
        self.assertEqual(sum(row['kind'] == 'candidate' for row in document['entries']), 174)
        self.assertEqual(sum(row['kind'] == 'excluded' for row in document['entries']), 42)
        self.assertEqual(sum(len(row['packages']) for row in document['entries']), 80)
        self.assertEqual(sum(len(p['versions']) for row in document['entries'] for p in row['packages']), 207)

    def test_pure_checkout_generates_without_reading_output_or_builds(self):
        self.assertFalse(self.output.exists())
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertEqual(self.output.read_bytes(), self.reviewed_bytes)
        self.assertFalse((self.root / 'build').exists())
        self.assertFalse(list(self.root.rglob('__pycache__')))

    def test_import_preserves_process_bytecode_policy(self):
        code = ("import json, runpy, sys; sys.dont_write_bytecode = bool(int(sys.argv[2])); "
                "before = sys.dont_write_bytecode; runpy.run_path(sys.argv[1], run_name='catalog_import'); "
                "print(json.dumps({'before': before, 'after': sys.dont_write_bytecode}))")
        for disabled in (False, True):
            with self.subTest(disabled=disabled):
                result = subprocess.run([sys.executable, '-c', code,
                                         str(self.root / generator.INPUTS / 'generate.py'), str(int(disabled))],
                                        cwd=self.root, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {'before': disabled, 'after': disabled})

    def test_generate_and_check_are_silent_and_mtime_idempotent(self):
        self.seed_output()
        before = self.state()
        for args in [(), (), ('--check',), ('--check',)]:
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
                self.assertEqual(self.state(), before)

    def test_check_reports_only_the_changed_leaf_and_never_rewrites(self):
        document = copy.deepcopy(self.reviewed)
        row = next(row for row in document['entries'] if row['id'] == 'history-D35')
        row['native']['verification']['manifestSHA256'] = '0' * 64
        self.seed_output(document)
        before = self.state()
        result = self.cli('--check')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, '')
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertIn('catalog.entries[history-D35].native.verification.manifestSHA256:', result.stdout)
        self.assertNotIn('history-D34', result.stdout)
        self.assertEqual(self.state(), before)
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), self.reviewed_bytes)

    def test_24_entry_drift_reports_only_ten_missing_native_fields(self):
        document = copy.deepcopy(self.reviewed)
        mapped = [row for row in document['entries'] if 'native' in row]
        for row in mapped[24:]:
            del row['native']
        self.seed_output(document)
        before = self.state()
        result = self.cli('--check')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.splitlines(), [f"catalog.entries[{row['id']}].native: missing"
                                                    for row in mapped[24:]])
        self.assertEqual(self.state(), before)

    def test_missing_malformed_and_duplicate_output_fail_read_only(self):
        cases = [None, b'{broken', b'{"schemaVersion":1,"schemaVersion":1}',
                 json.dumps({**self.reviewed, 'entries': self.reviewed['entries'] +
                             [self.reviewed['entries'][0]]}).encode()]
        for data in cases:
            with self.subTest(data=None if data is None else data[:40]):
                if data is None:
                    self.output.unlink(missing_ok=True)
                else:
                    self.output.parent.mkdir(parents=True, exist_ok=True)
                    self.output.write_bytes(data)
                before = self.state()
                result = self.cli('--check')
                self.assertEqual(result.returncode, 1)
                self.assertNotIn('Traceback', result.stderr)
                self.assertEqual(self.state(), before)

    def test_order_type_and_serialization_drift_are_detected(self):
        for change, message in [('order', 'entry order differs'), ('type', 'expected list'),
                                ('format', 'serialization differs')]:
            with self.subTest(change=change):
                document = copy.deepcopy(self.reviewed)
                if change == 'order':
                    document['entries'].reverse()
                elif change == 'type':
                    document['entries'] = None
                self.seed_output(document)
                if change == 'format':
                    self.output.write_text(json.dumps(document), encoding='utf-8')
                before = self.state()
                result = self.cli('--check')
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stdout)
                self.assertEqual(len(result.stdout.splitlines()), 1)
                self.assertEqual(self.state(), before)

    def test_changed_manifest_quarantines_old_fixture_and_sdk_credentials(self):
        path = Path('Modules/WindowIconHider/module.json')
        manifest = self.read_json(path)
        manifest['version'] = '2.0.0'
        self.write_json(path, manifest)
        ledger = self.read_json(generator.INPUTS / 'native.json')
        fixture = ledger['bindings']['history-D34']['fixture']
        proof = self.natives(generator.generate(root=self.root))['WindowIconHider']['verification']
        self.assertEqual(proof['manifestSHA256'], hashlib.sha256((self.root / path).read_bytes()).hexdigest())
        self.assertEqual(proof['historicalFixture'], {k: fixture[k] for k in ('manifestSHA256', 'binarySHA256')})
        for field in ('binarySHA256', 'receiptSHA256', 'directSDK'):
            self.assertNotIn(field, proof)

    def test_native_identity_is_read_from_manifest_not_a_suffix_map(self):
        path = Path('Modules/FullscreenER/module.json')
        manifest = self.read_json(path)
        manifest['id'] = 'com.macfoundry.fullscreen-er-revised'
        self.write_json(path, manifest)
        native = self.natives(generator.generate(root=self.root))['FullscreenER']
        self.assertEqual(native['id'], manifest['id'])
        self.assertEqual(native['verification']['manifestSHA256'],
                         hashlib.sha256((self.root / path).read_bytes()).hexdigest())
        self.assertNotIn('binarySHA256', native['verification'])

    def test_historical_fixture_and_rebuilt_title_do_not_acquire_direct_sdk(self):
        # Rebuilt release binaries never inherit old fixture receipts or directSDK proofs.
        natives = self.natives(generator.generate(root=self.root))
        finder = natives['FinderSidebar']['verification']
        self.assertIn('historicalFixture', finder)
        for field in ('receiptSHA256', 'directSDK'):
            self.assertNotIn(field, finder)
        for native in natives.values():
            self.assertNotIn('directSDK', native['verification'])
            self.assertNotIn('receiptSHA256', native['verification'])
        # Without releaseBuild, only current fixture hashes matching directSDK acquire it.
        ledger = self.read_json(generator.INPUTS / 'native.json')
        for binding in ledger['bindings'].values():
            binding.pop('releaseBuild', None)
        self.write_json(generator.INPUTS / 'native.json', ledger)
        fixture_natives = self.natives(generator.generate(root=self.root))
        finder_fx = fixture_natives['FinderSidebar']['verification']
        self.assertIn('historicalFixture', finder_fx)
        for field in ('binarySHA256', 'receiptSHA256', 'directSDK'):
            self.assertNotIn(field, finder_fx)
        title = fixture_natives['WindowTitleHider']['verification']
        icon = fixture_natives['WindowIconHider']['verification']
        sdk = ledger['directSDK']
        self.assertNotEqual(title['binarySHA256'], sdk['packages']['WindowTitleHider'])
        self.assertNotEqual(title['receiptSHA256'], icon['receiptSHA256'])
        self.assertNotIn('directSDK', title)
        self.assertIn('directSDK', icon)
        self.assertIn('directSDK', fixture_natives['NoShadows']['verification'])
        for native in fixture_natives.values():
            if 'binarySHA256' not in native['verification']:
                self.assertNotIn('directSDK', native['verification'])
                self.assertNotIn('receiptSHA256', native['verification'])

    def test_historical_keys_keep_same_names_and_forks_distinct(self):
        entries = {row['id']: row for row in generator.generate(root=self.root)['entries']}
        self.assertEqual(entries['history-D36']['native']['directory'], 'Goodbye')
        self.assertFalse(any('native' in row for row in entries.values() if 'Wowfunhappy.Goodbye' in row['bundleIds']))
        self.assertEqual(entries['history-98c7e854805c08c2']['native']['directory'], 'Menufela')
        self.assertIn('https://github.com/fjolnir/Menufela', entries['history-98c7e854805c08c2']['sourceURLs'])
        self.assertNotIn('native', entries['history-934e9fb95a4ba55a'])
        self.assertEqual(entries['history-D43']['native']['directory'], 'LightWin')
        self.assertEqual(entries['history-D58']['native']['directory'], 'NoTitleBarTerminal')

    def test_missing_duplicate_unknown_and_excluded_bindings_fail_closed(self):
        original = self.read_json(generator.INPUTS / 'native.json')
        excluded = next(row['id'] for row in self.reviewed['entries'] if row['kind'] == 'excluded')
        for change in ('missing', 'duplicate', 'unknown', 'excluded'):
            with self.subTest(change=change):
                ledger = copy.deepcopy(original)
                bindings = ledger['bindings']
                if change == 'missing':
                    del bindings['history-D35']
                elif change == 'duplicate':
                    bindings['history-D35']['directory'] = 'WindowIconHider'
                else:
                    bindings[excluded if change == 'excluded' else 'history-unknown'] = bindings.pop('history-D35')
                self.write_json(generator.INPUTS / 'native.json', ledger)
                with self.assertRaisesRegex(ValueError, 'cover source modules|missing candidate'):
                    generator.generate(root=self.root)

    def test_reviewed_host_and_source_test_must_exist_in_checkout(self):
        path = Path('Modules/FullscreenER/module.json')
        manifest = self.read_json(path)
        manifest['targets'] = [target for target in manifest['targets'] if 'fixture' not in target['bundleId']]
        self.write_json(path, manifest)
        with self.assertRaisesRegex(ValueError, 'fixture host is not a manifest target'):
            generator.generate(root=self.root)
        shutil.copyfile(ROOT / path, self.root / path)
        (self.root / 'Tests/test_batch8_fullscreen_er.py').unlink()
        with self.assertRaisesRegex(ValueError, 'missing reviewed source test'):
            generator.generate(root=self.root)

    def test_legacy_plan_and_plists_reproduce_offline_metadata(self):
        plan, sources = self.legacy_inputs()
        self.assertEqual(generator.generate(plan, sources, root=self.root), self.legacy_expected(plan))
        # The union must not drop a target found in a second plist or duplicate a repeated one.
        data = plistlib.loads((sources / 'off.plist').read_bytes())
        record = next(iter(data.values()))
        extra = dict(package=record['package'], targets=record['targets'] + [{'BundleIdentifier': 'org.example.extra'}])
        (sources / 'mytweaks_packages.plist').write_bytes(plistlib.dumps([extra]))
        targets = generator.current_targets(sources)
        self.assertEqual(targets[record['package']],
                         {target['BundleIdentifier'] for target in record['targets']} | {'org.example.extra'})

    def test_legacy_summary_entry_preserves_binary_scoped_sdk_evidence(self):
        plan, sources = self.legacy_inputs()
        ledger = self.read_json(generator.INPUTS / 'native.json')
        for binding in ledger['bindings'].values():
            binding.pop('releaseBuild', None)
        self.write_json(generator.INPUTS / 'native.json', ledger)
        summary = self.freeze_test_report(self.sdk_report())
        result = self.cli(plan, sources, '--first-batch-summary', summary)
        self.assertEqual(result.returncode, 0, result.stderr)
        generated = json.loads(self.output.read_bytes())
        icon_sdk = self.natives(generated)['WindowIconHider']['verification']['directSDK']
        self.assertEqual(icon_sdk['summarySHA256'], hashlib.sha256(summary.read_bytes()).hexdigest())
        self.assertNotIn('directSDK', self.natives(generated)['WindowTitleHider']['verification'])
        before = self.state()
        result = self.cli(plan, sources, '--first-batch-summary', summary, '--check')
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        self.assertEqual(self.state(), before)

    def test_unreviewed_sdk_summary_fails_without_writing(self):
        self.seed_output()
        summary = self.write_json('unreviewed-summary.json', self.sdk_report())
        before = self.state()
        result = self.cli('--first-batch-summary', summary, '--check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Unreviewed first-batch SDK summary SHA256', result.stderr)
        self.assertEqual(self.state(), before)

    def test_incomplete_or_misbound_sdk_reports_fail_even_with_matching_digest(self):
        report = self.sdk_report()
        for change in ('missing-host', 'duplicate-host', 'missing-package', 'wrong-binary', 'duplicate-package',
                       'rebuilt-title', 'steps', 'unmapped', 'document', 'accessibility', 'image-flag',
                       'restored-state', 'restored-image', 'changed-image'):
            with self.subTest(change=change):
                changed = copy.deepcopy(report)
                app = changed['apps'][0]
                if change == 'missing-host':
                    changed['apps'].pop()
                elif change == 'duplicate-host':
                    changed['apps'][1]['bundleId'] = app['bundleId']
                elif change == 'missing-package':
                    app['packages'].pop()
                elif change == 'wrong-binary':
                    app['packages'][0]['sha256'] = '0' * 64
                elif change == 'duplicate-package':
                    app['packages'].append(app['packages'][0].copy())
                elif change == 'rebuilt-title':
                    title = next(p for p in app['packages'] if p['id'] == 'com.macfoundry.window-title-hider')
                    title['sha256'] = self.natives(self.reviewed)['WindowTitleHider']['verification']['binarySHA256']
                elif change == 'steps':
                    app['steps'] = 12
                elif change in ('unmapped', 'document', 'accessibility', 'image-flag'):
                    field = {'unmapped': 'allImagesUnmapped', 'document': 'documentBytesUnchanged',
                             'accessibility': 'accessibilityTitleAndDocumentUnchanged',
                             'image-flag': 'restoredImageExactlyMatchesBaseline'}[change]
                    app[field] = False
                elif change == 'restored-state':
                    app['restored']['proxyHidden'] = not app['baseline']['proxyHidden']
                elif change == 'restored-image':
                    app['restoredImageSha256'] = '0' * 64
                elif change == 'changed-image':
                    app['restoredImageSha256'] = app['baselineImageSha256'] = '0' * 64
                summary = self.freeze_test_report(changed)
                with self.assertRaisesRegex(ValueError, 'SDK'):
                    generator.generate(summary=summary, root=self.root)

    def test_snapshot_plan_corruption_and_plist_head_mismatch_fail_closed(self):
        plan, sources = self.legacy_inputs()
        (sources / 'off.plist').write_bytes(plistlib.dumps({}))
        with self.assertRaisesRegex(ValueError, 'package identity or HEAD mismatch'):
            generator.generate(plan, sources, root=self.root)
        snapshot = self.read_json(generator.INPUTS / 'history.json')
        snapshot['planTables'][0] += 'drift'
        self.write_json(generator.INPUTS / 'history.json', snapshot)
        with self.assertRaisesRegex(ValueError, 'historical table snapshot SHA256 mismatch'):
            generator.generate(root=self.root)

    def test_external_plan_and_sources_are_an_atomic_pair(self):
        for kwargs in ({'plan': Path('unused')}, {'sources': Path('unused')}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, 'Supply both'):
                generator.generate(root=self.root, **kwargs)
        result = self.cli('unused-plan')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Supply both plan and plist sources', result.stderr)
        self.assertFalse(self.output.exists())


if __name__ == '__main__':
    unittest.main()
