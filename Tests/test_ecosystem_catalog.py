# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'Runtime'))
from ew_framework.catalog import RESOURCE, load_catalog, validate_catalog


class EcosystemCatalogTests(unittest.TestCase):
    def setUp(self):
        self.entries = load_catalog(ROOT)
        self.document = {'schemaVersion': 1, 'entries': self.entries}

    def named(self, name):
        return next(row for row in self.entries if row['name'] == name)

    def test_missing_and_duplicate_entries_fail_closed(self):
        removed = self.entries.pop()
        with self.assertRaisesRegex(ValueError, 'Incomplete'):
            validate_catalog(self.document)
        self.entries.append(next(row for row in self.entries if row['kind'] == removed['kind']))
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            validate_catalog(self.document)

    def test_renames_consolidate_versions_without_losing_case_or_unknowns(self):
        self.assertIn('captainFullscreen', self.named('_fullscreenER')['aliases'])
        self.assertIn('iTunesPlus', self.named('MusicPlus')['aliases'])
        self.assertNotIn('Flashlight', self.named('Dark Boot')['aliases'])
        battery = self.named('BatteryExtra')['packages']
        self.assertEqual({x['bundleId'] for x in battery}, {'com.kuglee.BatteryExtra', 'com.kuglee.batteryextra'})
        self.assertEqual(sum(p['historicalOnly'] for row in self.entries for p in row['packages']), 10)
        mouse = self.named('MouseTerm')
        self.assertIn('MouseTerm_plus', mouse['aliases'])
        self.assertEqual(mouse['packages'][0]['versions'], ['plus-1.0a10'])
        self.assertTrue(any('版本' in item for item in mouse['evidenceGaps']))
        mouse['packages'][0]['versions'].append('plus-1.0a10')
        with self.assertRaisesRegex(ValueError, 'duplicate historical version'):
            validate_catalog(self.document)

    def test_historical_exclusions_cannot_acquire_native_actions(self):
        for entry in self.entries:
            if entry['kind'] == 'excluded':
                self.assertIsNone(entry['priority'])
                self.assertNotIn('native', entry)
        self.named('Mousecape')['native'] = self.named('noShadows')['native']
        with self.assertRaisesRegex(ValueError, 'native association'):
            validate_catalog(self.document)

    def test_distinct_upstream_and_independent_license(self):
        for name, upstream in [('GlobalNoWindowTitle', 'GPL-3.0-or-later'),
                               ('GlobalNoWindowIcon', 'GPL-3.0-or-later'), ('noShadows', 'BSD-2-Clause')]:
            item = self.named(name)
            self.assertEqual(item['upstreamLicense'], upstream)
            mapping = item['native']
            manifest = json.loads((ROOT / 'Modules' / mapping['directory'] / 'module.json').read_bytes())
            self.assertEqual(manifest['license'], 'MPL-2.0')
            self.assertEqual(mapping['id'], manifest['id'])
            self.assertNotIn(mapping['id'], item['bundleIds'])
            self.assertEqual(mapping['verification']['host'], 'com.macfoundry.ecosystem.fixture')
        self.assertEqual(self.named('winBuddy')['priority'], 'P1')
        self.assertEqual(self.named('PaintCan')['priority'], 'P1')
        self.assertEqual(self.named('MenuFinder')['bundleIds'], [])

    def test_batch5_associations_distinguish_unrelated_goodbye_projects(self):
        entries = {row['id']: row for row in self.entries}
        for key, directory in [('history-D36', 'Goodbye'), ('history-03fc3c4d5abbf171', 'FFS'),
                               ('history-D37-D38', 'GrayFocus'), ('history-D80', 'ZestyWin')]:
            with self.subTest(directory=directory):
                native = entries[key]['native']
                manifest = json.loads((ROOT / 'Modules' / directory / 'module.json').read_bytes())
                self.assertEqual(native['directory'], directory)
                self.assertEqual(native['id'], manifest['id'])
        unrelated = next(row for row in self.entries if 'Wowfunhappy.Goodbye' in row['bundleIds'])
        self.assertNotIn('native', unrelated)

    def test_batch6_associations_keep_lightwin_separate(self):
        entries = {row['id']: row for row in self.entries}
        for key, directory in [('history-D10', 'BlurFocus'), ('history-D67', 'ScrollbarsOnTheLeft'),
                               ('history-D58', 'NoTitleBarTerminal')]:
            with self.subTest(directory=directory):
                native = entries[key]['native']
                manifest = json.loads((ROOT / 'Modules' / directory / 'module.json').read_bytes())
                self.assertEqual(native['directory'], directory)
                self.assertEqual(native['id'], manifest['id'])
                self.assertEqual(native['group'], 'batch6-modules')
        self.assertNotIn('native', entries['history-D43'])
        entries['history-D43']['native'] = entries['history-D58']['native']
        with self.assertRaisesRegex(ValueError, 'native association'):
            validate_catalog(self.document)

    def test_batch7_associations_distinguish_the_menufela_fork(self):
        entries = {row['id']: row for row in self.entries}
        for key, directory, priority in [('history-98c7e854805c08c2', 'Menufela', 'P0'),
                                         ('history-82f6f6e4fa7a9a14', 'TrafficLightsDisabler', 'P0'),
                                         ('history-484f03cb016def38', 'WindowInverter', 'P1')]:
            with self.subTest(directory=directory):
                row = entries[key]
                native = row['native']
                manifest = json.loads((ROOT / 'Modules' / directory / 'module.json').read_bytes())
                self.assertEqual(row['priority'], priority)
                self.assertEqual(native['directory'], directory)
                self.assertEqual(native['id'], manifest['id'])
                self.assertEqual(native['group'], 'batch7-modules')
        self.assertNotIn('native', entries['history-934e9fb95a4ba55a'])
        self.assertEqual(sum(row['priority'] == 'P0' and 'native' in row for row in self.entries), 12)

    @unittest.skipUnless(sys.platform == 'darwin', 'requires native SwiftUI and codesign')
    def test_native_search_evidence_and_isolated_manager_import(self):
        app = ROOT / RESOURCE.parent.parent
        with tempfile.TemporaryDirectory(prefix='catalog-manager-') as tmp:
            contents = Path(tmp) / 'CatalogCheck.app' / 'Contents'
            (contents / 'Resources').mkdir(parents=True)
            shutil.copyfile(ROOT / RESOURCE, contents / 'Resources' / RESOURCE.name)
            exe = contents / 'MacOS' / 'CatalogCheck'
            exe.parent.mkdir()
            sources = [app / 'Sources' / (stem + '.swift') for stem in (
                'Models', 'EwctlBridge', 'CatalogModels', 'EcosystemCatalogView', 'ModuleInstancesView')]
            subprocess.run(['xcrun', '--sdk', 'macosx', 'swiftc', '-swift-version', '5',
                            '-parse-as-library', *sources, ROOT / 'Verification/CatalogManager/CatalogCheck.swift',
                            '-o', exe], check=True, timeout=50)
            subprocess.run([exe, ROOT, tmp], check=True, timeout=25)


if __name__ == '__main__':
    unittest.main()
