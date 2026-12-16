# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Admission/build/install consumers only. No staging, attachment or code loading."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'Runtime'))
from ew_framework.admission import AdmissionStore, ValidationError
from ew_framework.manifest import validate_manifest
from Tests import test_module_toolchain as toolchain


class ReviewedModuleAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mf-reviewed-admission-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        helper = toolchain.ModuleToolchainOfflineLifecycleTests()
        self.factory, self.store, self.modules = helper._controller_factory(self.root, helper._make_fake_runner())
        self.source = self.root/'source'
        self.mid = 'org.example.reviewed'

    def cli(self, *args):
        return toolchain._run_ewctl_json([*args, '--json'], controller_factory=self.factory)

    def install_built(self):
        for args in (('new-module', self.mid, '--dir', str(self.source)), ('build-module', str(self.source)),
                     ('install-module', str(self.source))):
            code, value, error = self.cli(*args)
            self.assertEqual(code, 0, (value, error))
        self.manifest = json.loads((self.modules/self.mid/'module.json').read_text())
        self.digest = self.manifest['native']['binarySHA256']
        return value

    def test_matching_reviewed_digest_cli_approves_actual_installed_bytes(self):
        installed = self.install_built()
        code, value, error = self.cli('approve', self.mid, '--target', 'com.apple.TextEdit', '--expected-sha256', self.digest)
        self.assertEqual(code, 0, (value, error))
        self.assertTrue(value['approved'])
        self.assertEqual(value['dylibSha256'], installed['dylibSha256'])
        self.assertEqual(AdmissionStore(self.store).status()['approvals'][0]['code_sha256'], self.digest)

    def test_wrong_reviewed_digest_refuses_before_approval_or_state_mutation(self):
        self.install_built()
        state = self.modules/self.mid/'state.json'
        original = state.read_bytes()
        approvals = AdmissionStore(self.store).status()['approvals']
        code, value, _ = self.cli('approve', self.mid, '--expected-sha256', '0'*64)
        self.assertEqual(code, 2, value)
        self.assertEqual(value['kind'], 'validation_error')
        self.assertEqual(AdmissionStore(self.store).status()['approvals'], approvals)
        self.assertEqual(state.read_bytes(), original)

    def test_malformed_reviewed_digest_is_not_approved(self):
        self.install_built()
        code, value, _ = self.cli('approve', self.mid, '--expected-sha256', 'not-a-digest')
        self.assertEqual(code, 2, value)
        self.assertEqual(AdmissionStore(self.store).status()['approvals'], [])

    def test_build_pin_survives_manifest_normalization_and_install(self):
        installed = self.install_built()
        source = json.loads((self.source/'module.json').read_text())
        self.assertEqual(source['native']['binarySHA256'], installed['dylibSha256'])
        self.assertEqual(self.manifest['native'], source['native'])
        self.assertEqual(validate_manifest(source)['native'], source['native'])

    def test_changed_installed_bytes_cannot_be_silently_reapproved(self):
        self.install_built()
        code, value, error = self.cli('approve', self.mid, '--expected-sha256', self.digest)
        self.assertEqual(code, 0, (value, error))
        original = AdmissionStore(self.store).status()['approvals']
        (self.modules/self.mid/self.manifest['entryDylib']).write_bytes(b'changed-after-reviewed-build')
        code, value, _ = self.cli('approve', self.mid)
        self.assertEqual(code, 2, value)
        self.assertEqual(AdmissionStore(self.store).status()['approvals'], original)

    def test_install_rejects_bytes_that_differ_from_build_pin(self):
        for args in (('new-module', self.mid, '--dir', str(self.source)), ('build-module', str(self.source))):
            code, value, error = self.cli(*args)
            self.assertEqual(code, 0, (value, error))
        manifest = json.loads((self.source/'module.json').read_text())
        (self.source/manifest['entryDylib']).write_bytes(b'changed-before-install')
        code, value, _ = self.cli('install-module', str(self.source))
        self.assertEqual(code, 2, value)
        self.assertFalse((self.modules/self.mid).exists())
        self.assertEqual(AdmissionStore(self.store).status()['approvals'], [])

    def test_invalid_native_metadata_is_rejected_by_the_real_validator(self):
        for native in ('invalid', {}, {'binarySHA256': True}, {'binarySHA256': 'invalid'}):
            with self.subTest(native=native):
                manifest = toolchain._sample_manifest()
                manifest['native'] = native
                with self.assertRaises(ValidationError):
                    validate_manifest(manifest)


if __name__ == '__main__':
    unittest.main()
