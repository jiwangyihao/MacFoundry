# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Batch three manifest consumers and real, isolated AppKit hosts only."""
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'Runtime'))
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config


class BatchThreeTests(unittest.TestCase):
    def test_window_and_menu_packages_are_restricted_to_their_document_hosts(self):
        for name in ('Afloat', 'AfloatX', 'MoreMenu', 'MenuFinder'):
            with self.subTest(module=name):
                manifest = load_manifest_file(ROOT / 'Modules' / name / 'module.json')
                self.assertEqual({target['bundleId'] for target in manifest['targets']}, {
                    'com.apple.TextEdit', 'com.apple.Preview', 'com.macfoundry.ecosystem.batch3-fixture'})
                effect = 'hook_window' if name in ('Afloat', 'AfloatX') else 'hook_layout'
                self.assertEqual(set(manifest['capabilities']), {'observe', effect, 'config_ipc'})

    def test_click_through_does_not_reset_window_filter_opacity_or_spaces(self):
        for name in ('Afloat', 'AfloatX'):
            with self.subTest(module=name):
                schema = load_manifest_file(ROOT / 'Modules' / name / 'module.json')['configSchema']
                current = validate_config({'windowNumber': 417, 'opacity': 0.6, 'allSpaces': True}, schema)
                for flag in (True, False):
                    current = validate_config({'clickThrough': flag}, schema, current)
                    self.assertIs(current['clickThrough'], flag)
                    self.assertEqual(current['windowNumber'], 417)
                    self.assertEqual(current['opacity'], 0.6)
                    self.assertIs(current['allSpaces'], True)

    def test_window_limits_and_independent_escape(self):
        for name in ('Afloat', 'AfloatX'):
            with self.subTest(name=name):
                data = load_manifest_file(ROOT / 'Modules' / name / 'module.json')
                schema = data['configSchema']
                self.assertFalse(validate_config({}, schema)['clickThrough'])
                for alpha in (0.2, 1):
                    value = validate_config({'opacity': alpha, 'windowNumber': 17, 'clickThrough': False}, schema)
                    self.assertEqual(value['opacity'], alpha)
                    self.assertFalse(value['clickThrough'])
                for bad in ({'opacity': 0.199}, {'opacity': 1.01}, {'windowNumber': -1},
                            {'windowNumber': True}, {'clickThrough': 1}, {'allSpaces': 'true'}):
                    with self.assertRaises(ManifestValidationError):
                        validate_config(bad, schema)

    def test_menu_controls_cannot_submit_scripts_or_commands(self):
        for name, key in (('MoreMenu', 'collapsed'), ('MenuFinder', 'shortcutEnabled')):
            schema = load_manifest_file(ROOT / 'Modules' / name / 'module.json')['configSchema']
            self.assertFalse(validate_config({key: False}, schema)[key])
            for bad in ({key: 'false'}, {'command': 'Anything'}, {'query': 'document'}):
                with self.assertRaises(ManifestValidationError):
                    validate_config(bad, schema)

    @unittest.skipUnless(sys.platform == 'darwin', 'requires real AppKit and the signed native module toolchain')
    def test_native_consumers_and_external_cli(self):
        spec = importlib.util.spec_from_file_location('batch3_run', ROOT / 'Verification/Batch3Modules/run.py')
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        native, cli = runner.verify()
        self.assertEqual({r['architecture'] for r in native}, {'arm64', 'arm64e'})
        for result in native:
            self.assertTrue(result['imagesUnmapped'])
            self.assertEqual(result['hostBundleId'], 'com.macfoundry.ecosystem.batch3-fixture')
            self.assertTrue(any(x.get('fullScreenRoundTrip') for x in result['trace']))
            self.assertEqual({x['menuFirstUnload'] for x in result['trace'] if 'menuFirstUnload' in x},
                             {'MenuFinder', 'MoreMenu'})
            self.assertEqual(result['actions'], 5)
        self.assertEqual([x['windows'][0]['clickThrough'] for x in cli['records'] if 'windows' in x], [True, False])
        self.assertEqual({x['id'] for x in cli['records'] if x.get('mapped') is False}, set(cli['sha256']))
