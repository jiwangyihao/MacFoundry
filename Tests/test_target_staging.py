"""Staging boundaries using only temporary data roots and inert binary fixtures."""
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

RUNTIME_DIR = Path(__file__).resolve().parents[1] / "Runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from ew_framework import target_staging
from ew_framework.admission import ValidationError


class TargetStagingTests(unittest.TestCase):
    module_id = "com.example.reader"
    target = "com.apple.TextEdit"
    payload = b"installed fixture\x00\x80\xff\r\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.source = self.home / "modules" / self.module_id / "bin" / "Reader.dylib"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(self.payload)
        self.source.chmod(0o750)
        os.utime(self.source, (1700000000, 1700000000))
        self.digest = hashlib.sha256(self.payload).hexdigest()
        self.containers = self.home / "Library" / "Containers"
        self.data = self.containers / self.target / "Data"
        self.data.mkdir(parents=True)
        self.relative = (Path("Library/Application Support/MacFoundry/Verification")
                         / self.module_id / self.digest / self.source.name)
        self.destination = self.data / self.relative

    def check_signature(self, path):
        self.assertEqual(path.read_bytes(), self.payload)
        return {"checked": True, "verified": True, "artifact": path.name}

    def stage(self, **overrides):
        args = dict(source=self.source, module_id=self.module_id, target_bundle_id=self.target,
                    approved_sha256=self.digest, home=self.home, verify_signature=self.check_signature)
        args.update(overrides)
        return target_staging.stage_verified_binary(**args)

    def test_preserves_bytes_metadata_and_reverifies_reused_file(self):
        for bundle in (self.target, "com.apple.Preview"):
            with self.subTest(bundle=bundle):
                data = self.containers / bundle / "Data"
                data.mkdir(parents=True, exist_ok=True)
                dest = data / self.relative
                result = self.stage(target_bundle_id=bundle, approved_sha256=self.digest.upper())
                self.assertEqual(result["stagedPath"], str(dest))
                self.assertFalse(result["reused"])
                self.assertEqual(result["sourceSha256"], self.digest)
                self.assertEqual(result["stagedSha256"], self.digest)
                self.assertEqual(result["sourceCodesign"]["artifact"], self.source.name)
                self.assertTrue(result["codesign"]["verified"])
                self.assertNotIn("active", result)
                self.assertEqual(dest.read_bytes(), self.payload)
                self.assertEqual(self.source.read_bytes(), self.payload)
                self.assertFalse(dest.samefile(self.source))
                self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o750)
                self.assertEqual(dest.stat().st_mtime_ns, self.source.stat().st_mtime_ns)
                self.assertEqual(stat.S_IMODE(dest.parent.stat().st_mode), 0o700)
                before = dest.stat()
                reused = self.stage(target_bundle_id=bundle)
                self.assertTrue(reused["reused"])
                self.assertEqual(reused["codesign"]["artifact"], dest.name)
                self.assertTrue(os.path.samestat(before, dest.stat()))
                self.assertEqual(before.st_ctime_ns, dest.stat().st_ctime_ns)
                self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_terminal_and_finder_use_separate_owned_support_directories(self):
        support = self.home / "Library" / "Application Support"
        support.mkdir()
        paths = []
        for target in ("com.apple.Terminal", "com.apple.finder"):
            with self.subTest(target=target):
                result = self.stage(target_bundle_id=target)
                destination = (support / "MacFoundry" / "Verification" / target
                               / self.module_id / self.digest / self.source.name)
                self.assertEqual(Path(result["stagedPath"]), destination)
                self.assertEqual(destination.read_bytes(), self.payload)
                self.assertTrue(result["codesign"]["verified"])
                self.assertEqual(result["stagedSha256"], self.digest)
                self.assertFalse((self.containers / target).exists())
                paths.append(destination)
        self.assertFalse(paths[0].samefile(paths[1]))

    def test_unsandboxed_hosts_refuse_linked_support_without_writing_outside(self):
        outside = self.home / "outside"
        outside.mkdir()
        (self.home / "Library" / "Application Support").symlink_to(outside, target_is_directory=True)
        for target in ("com.apple.Terminal", "com.apple.finder"):
            with self.subTest(target=target), self.assertRaisesRegex(ValidationError, "symlinks refused"):
                self.stage(target_bundle_id=target)
        self.assertEqual(list(outside.iterdir()), [])

    def test_refuses_unapproved_source_or_invalid_scope_before_writing(self):
        for args in ({"module_id": "../escape"}, {"approved_sha256": "bad"},
                     {"approved_sha256": "0" * 64}, {"target_bundle_id": "../outside"},
                     {"target_bundle_id": ""}, {"target_bundle_id": "*"},
                     {"target_bundle_id": "com.apple.*"}, {"target_bundle_id": "com.apple.Safari"}):
            with self.subTest(args=args), self.assertRaises(ValidationError):
                self.stage(**args)
        link = self.source.with_name("link.dylib")
        link.symlink_to(self.source)
        with self.assertRaisesRegex(ValidationError, "symlink"):
            self.stage(source=link)
        self.assertEqual(list(self.data.iterdir()), [])
        self.assertEqual(list(self.containers.iterdir()), [self.data.parent])

    def test_never_creates_a_container_or_accepts_a_non_directory_data_root(self):
        with self.assertRaisesRegex(ValidationError, "Data directory"):
            self.stage(target_bundle_id="com.apple.Preview")
        self.assertFalse((self.containers / "com.apple.Preview").exists())
        self.data.rmdir()
        with self.assertRaisesRegex(ValidationError, "Data directory"):
            self.stage()
        self.assertFalse(self.data.exists())
        self.data.write_bytes(b"not a directory")
        with self.assertRaisesRegex(ValidationError, "directory"):
            self.stage()
        self.assertEqual(self.data.read_bytes(), b"not a directory")

    def test_data_must_belong_to_current_user(self):
        real_fstat = os.fstat
        data_info = self.data.stat()

        def other_owner(fd):
            info = real_fstat(fd)
            if os.path.samestat(info, data_info):
                fields = list(info)
                fields[stat.ST_UID] = os.getuid() + 1
                return os.stat_result(fields)
            return info

        with patch.object(os, "fstat", other_owner), self.assertRaisesRegex(ValidationError, "ownership"):
            self.stage()
        self.assertEqual(list(self.data.iterdir()), [])

    def test_refuses_linked_container_data_and_subdirectories(self):
        outside = self.home / "outside"
        outside.mkdir()
        for link in (self.data.parent, self.data, self.data / "Library",
                     self.data / "Library/Application Support/MacFoundry", self.destination.parent):
            with self.subTest(link=link):
                link.parent.mkdir(parents=True, exist_ok=True)
                if link.exists():
                    link.rename(outside / "saved")
                link.symlink_to(outside, target_is_directory=True)
                with self.assertRaisesRegex(ValidationError, "symlink"):
                    self.stage()
                link.unlink()
                if (outside / "saved").exists():
                    (outside / "saved").rename(link)
                self.assertEqual(list(outside.iterdir()), [])

    def test_refuses_existing_symlink_or_wrong_bytes_without_replacing_them(self):
        dest = self.destination
        dest.parent.mkdir(parents=True)
        dest.symlink_to(self.source)
        with self.assertRaisesRegex(ValidationError, "symlink"):
            self.stage()
        self.assertTrue(dest.is_symlink())
        dest.unlink()
        dest.write_bytes(b"other bytes")
        with self.assertRaisesRegex(ValidationError, "Existing destination SHA-256"):
            self.stage()
        self.assertEqual(dest.read_bytes(), b"other bytes")
        self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_copy_time_source_drift_refuses_publication_and_cleans_temp(self):
        copy = target_staging._copy_binary

        def drift(source, info, fd):
            copy(source, info, fd)
            source.write_bytes(b"changed while staging")

        with patch.object(target_staging, "_copy_binary", drift), self.assertRaisesRegex(
                ValidationError, "Installed source after staging SHA-256"):
            self.stage()
        self.assertEqual(self.source.read_bytes(), b"changed while staging")
        self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_signature_failure_removes_only_own_temp_and_preserves_existing_copy(self):
        dest = self.destination
        dest.parent.mkdir(parents=True)
        unrelated = dest.parent / ".stage-other.tmp"
        unrelated.write_bytes(b"unrelated")

        def refuse_copy(path):
            if path != self.source:
                raise ValidationError("strict signature refused")
            return self.check_signature(path)

        with self.assertRaisesRegex(ValidationError, "strict signature refused"):
            self.stage(verify_signature=refuse_copy)
        self.assertEqual(list(dest.parent.iterdir()), [unrelated])
        self.stage()
        with self.assertRaisesRegex(ValidationError, "strict signature refused"):
            self.stage(verify_signature=refuse_copy)
        self.assertEqual(dest.read_bytes(), self.payload)
        self.assertEqual(unrelated.read_bytes(), b"unrelated")

    def test_concurrent_destination_is_not_overwritten(self):
        def competing_write(path):
            if path != self.source:
                self.destination.write_bytes(b"another writer")
            return self.check_signature(path)

        with self.assertRaises(ValidationError):
            self.stage(verify_signature=competing_write)
        self.assertEqual(self.destination.read_bytes(), b"another writer")
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])

    def test_directory_swap_during_verification_cannot_redirect_cleanup(self):
        outside = self.home / "outside"
        outside.mkdir()
        original = self.home / "moved"

        def redirect(path):
            result = self.check_signature(path)
            if path != self.source:
                path.parent.rename(original)
                path.parent.symlink_to(outside, target_is_directory=True)
                (outside / path.name).write_bytes(b"unrelated")
            return result

        with self.assertRaises(ValidationError):
            self.stage(verify_signature=redirect)
        self.assertEqual(list(original.iterdir()), [])
        self.assertEqual([p.read_bytes() for p in outside.iterdir()], [b"unrelated"])


    def test_dynamic_sandboxed_targets_quicktime_stickies_and_third_party_container(self):
        # Known sandboxed targets QuickTimePlayerX and Stickies fail closed without container Data.
        for bundle in ("com.apple.QuickTimePlayerX", "com.apple.Stickies"):
            with self.subTest(missing_bundle=bundle), self.assertRaisesRegex(ValidationError, "Data directory"):
                self.stage(target_bundle_id=bundle)
            self.assertFalse((self.containers / bundle).exists())

        # With real container Data dirs, QuickTimePlayerX, Stickies, and third-party sandboxed apps stage safely.
        for bundle in ("com.apple.QuickTimePlayerX", "com.apple.Stickies", "com.example.SandboxedNote"):
            with self.subTest(sandboxed_bundle=bundle):
                data = self.containers / bundle / "Data"
                data.mkdir(parents=True, exist_ok=True)
                result = self.stage(target_bundle_id=bundle)
                expected = data / self.relative
                self.assertEqual(result["stagingScope"], "sandbox_container")
                self.assertEqual(Path(result["stagedPath"]), expected)
                self.assertEqual(expected.read_bytes(), self.payload)
                self.assertEqual(result["stagedSha256"], self.digest)

        # Symlinked third-party container fails closed (never falls back to Application Support).
        support = self.home / "Library" / "Application Support"
        support.mkdir(parents=True, exist_ok=True)
        outside = self.home / "outside-link"
        outside.mkdir()
        (self.containers / "com.example.LinkedContainer").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValidationError, "symlink"):
            self.stage(target_bundle_id="com.example.LinkedContainer")
        self.assertEqual(list(outside.iterdir()), [])

    def test_dynamic_unsandboxed_third_party_uses_application_support(self):
        support = self.home / "Library" / "Application Support"
        support.mkdir(parents=True, exist_ok=True)
        target = "com.example.UnsandboxedTool"
        result = self.stage(target_bundle_id=target)
        expected = support / "MacFoundry" / "Verification" / target / self.module_id / self.digest / self.source.name
        self.assertEqual(result["stagingScope"], "application_support")
        self.assertEqual(Path(result["stagedPath"]), expected)
        self.assertEqual(expected.read_bytes(), self.payload)
        self.assertFalse((self.containers / target).exists())

if __name__ == "__main__":
    unittest.main()
