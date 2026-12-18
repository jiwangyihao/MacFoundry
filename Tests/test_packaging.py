"""Reproducible signed-release and unsigned-validation archives, checksums, and formulas."""
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGER_PATH = REPO_ROOT / "Scripts" / "package_release.py"
FORMULA_PATH = REPO_ROOT / "Packaging" / "homebrew" / "macfoundry.rb"


def _load_packager():
    spec = importlib.util.spec_from_file_location("package_release", str(PACKAGER_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ReleasePackagingTests(unittest.TestCase):
    def test_deterministic_tarball_checksums_symlink_and_contents(self):
        pkg = _load_packager()
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            r1 = pkg.package_release(
                version="v0.2.0",
                output_dir=Path(td1),
                repo_root=REPO_ROOT,
                skip_dmg=True,
            )
            r2 = pkg.package_release(
                version="v0.2.0",
                output_dir=Path(td2),
                repo_root=REPO_ROOT,
                skip_dmg=True,
            )
            self.assertEqual(r1["tarball"]["name"], "MacFoundry-v0.2.0-macos-arm64.tar.gz")
            self.assertEqual(r1["tarball"]["sha256"], r2["tarball"]["sha256"])
            self.assertEqual(r1["tarball"]["sizeBytes"], r2["tarball"]["sizeBytes"])
            self.assertEqual(len(r1["tarball"]["sha256"]), 64)

            sums_text = Path(r1["sha256sumsPath"]).read_text(encoding="utf-8")
            self.assertIn(f"{r1['tarball']['sha256']}  MacFoundry-v0.2.0-macos-arm64.tar.gz", sums_text)

            with tarfile.open(r1["tarball"]["path"], "r:gz") as tf:
                members = {m.name: m for m in tf.getmembers()}
            prefix = "MacFoundry-v0.2.0-macos-arm64"
            for expected in (
                f"{prefix}/Scripts/macfoundry",
                f"{prefix}/Scripts/ewctl",
                f"{prefix}/Runtime/ew_framework/manifest.py",
                f"{prefix}/Runtime/ew_framework/registry.py",
                f"{prefix}/Runtime/ew_framework/ipc.py",
                f"{prefix}/SDK/include/ew_module_sdk.h",
                f"{prefix}/README.md",
                f"{prefix}/README.zh-CN.md",
                f"{prefix}/LICENSE",
            ):
                self.assertIn(expected, members)
            self.assertTrue(members[f"{prefix}/Scripts/ewctl"].issym())
            self.assertEqual(members[f"{prefix}/Scripts/ewctl"].linkname, "macfoundry")
            for n in members:
                self.assertNotIn("__pycache__", n)
                self.assertNotIn("/.git/", n)
                self.assertFalse(n.endswith(".pyc"))

            formula = Path(r1["homebrewFormulaPaths"][0]).read_text(encoding="utf-8")
            self.assertIn("class Macfoundry < Formula", formula)
            self.assertIn(
                "https://github.com/jiwangyihao/MacFoundry/releases/download/v0.2.0/MacFoundry-v0.2.0-macos-arm64.tar.gz",
                formula,
            )
            tar_sha = r1["tarball"]["sha256"]
            self.assertIn(f'sha256 "{tar_sha}"', formula)
            self.assertIn('license "MPL-2.0"', formula)
            self.assertIn('bin.install_symlink "macfoundry" => "ewctl"', formula)
            self.assertRegex(formula, r"libexec\.install %w\[[^\]]*\bTests\b")
            self.assertNotIn("/Users/", formula)
            self.assertNotIn("/root/", formula)
            self._check_unpacked_sdk(r1["tarball"]["path"], prefix)

    def _check_unpacked_sdk(self, archive, prefix):
        with tempfile.TemporaryDirectory() as td:
            shutil.unpack_archive(archive, td)
            root = Path(td) / prefix
            modules = ("test_sdk_contract", "test_sdk_v1_hooks")
            expected = {f"{m}.py" for m in modules} | {"sdk_observer_host.c"}
            self.assertEqual({p.name for p in (root / "Tests").iterdir()}, expected)
            proc = subprocess.run(
                ["make", "check-sdk", "check-sdk-v1-hooks"], cwd=root,
                env={"PATH": os.environ["PATH"], "HOME": td, "TMPDIR": td},
                capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            # unittest discovery can exit successfully with zero tests.
            for module in modules:
                self.assertRegex(proc.stderr, rf"\({module}\..*\) \.\.\. ok\b")

    def test_tracked_homebrew_formula(self):
        self.assertTrue(FORMULA_PATH.is_file())
        rb_text = FORMULA_PATH.read_text(encoding="utf-8")
        self.assertIn("class Macfoundry < Formula", rb_text)
        self.assertIn("https://github.com/jiwangyihao/MacFoundry/releases/download/", rb_text)
        self.assertIn('license "MPL-2.0"', rb_text)
        self.assertRegex(rb_text, r'sha256 "[0-9a-f]{64}"')
        self.assertNotIn("/Users/", rb_text)

        ruby = shutil.which("ruby") or ("/usr/bin/ruby" if Path("/usr/bin/ruby").is_file() else None)
        if ruby:
            proc = subprocess.run([ruby, "-c", str(FORMULA_PATH)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_validation_never_uses_the_default_manager_or_writes_a_formula(self):
        pkg = _load_packager()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            signed = root / 'build/manager-app/MacFoundry.app'
            unsigned = signed.parent / 'unsigned/MacFoundry.app'
            formula = root / 'Packaging/homebrew/macfoundry.rb'
            formula.parent.mkdir(parents=True)
            formula.write_text('existing release formula')
            options = dict(version='v0.2.1', output_dir=root/'out', repo_root=root,
                           unsigned_validation=True, skip_dmg=True)
            for included in (None, signed):
                with self.subTest(included=included), self.assertRaises(ValueError):
                    pkg.package_release(**options, include_app=included)
            with self.assertRaises(ValueError):
                pkg.package_release(**options, include_app=unsigned, homebrew_out=formula)
            with self.assertRaises(ValueError):
                pkg.package_release(version='v0.2.1', repo_root=root, output_dir=root/'out',
                                    include_app=unsigned, homebrew_out=formula, skip_dmg=True)
            self.assertEqual(formula.read_text(), 'existing release formula')
            self.assertFalse((root/'out').exists())

    def test_validation_rejects_an_incomplete_manager_before_archiving(self):
        pkg = _load_packager()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = root / 'build/manager-app/unsigned/MacFoundry.app'
            contents = app / 'Contents'
            contents.mkdir(parents=True)
            (contents/'Info.plist').write_bytes(plistlib.dumps({
                'CFBundleIdentifier': 'com.macfoundry.Manager', 'CFBundleShortVersionString': '0.2.1',
            }))
            with self.assertRaises(ValueError):
                pkg.package_release(version='v0.2.1', output_dir=root/'out', repo_root=root,
                                    include_app=app, unsigned_validation=True, skip_dmg=True)
            self.assertFalse(any((root/'out').glob('*.tar.gz')))

    def test_rejects_invalid_version_string(self):
        pkg = _load_packager()
        with tempfile.TemporaryDirectory() as td:
            for version in ('bad-version', 'v0.2.1\n', 'v0.2.1; false', 'v0.2.1/branch'):
                with self.subTest(version=version), self.assertRaises(ValueError):
                    pkg.package_release(version=version, output_dir=Path(td), repo_root=REPO_ROOT, skip_dmg=True)

    def test_bundle_version_must_match_release_before_writing_archive(self):
        pkg = _load_packager()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = root / "MacFoundry.app"
            (app / "Contents").mkdir(parents=True)
            plist = app / "Contents/Info.plist"
            out = root / "dist"
            for info in ({}, {"CFBundleShortVersionString": "0.2.0"}):
                plist.write_bytes(plistlib.dumps(info))
                with self.subTest(info=info), self.assertRaisesRegex(ValueError, "CFBundleShortVersionString"):
                    pkg.package_release(version="v0.2.1", output_dir=out, repo_root=root, include_app=app, skip_dmg=True)
                self.assertFalse(any(out.glob("*.tar.gz")))
            plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "0.2.1"}))
            result = pkg.package_release(version="v0.2.1-rc1", output_dir=out, repo_root=root, include_app=app, skip_dmg=True)
            with tarfile.open(result["tarball"]["path"]) as archive:
                path = "MacFoundry-v0.2.1-rc1-macos-arm64/MacFoundry.app/Contents/Info.plist"
                self.assertEqual(archive.extractfile(path).read(), plist.read_bytes())

    @unittest.skipUnless(sys.platform == "darwin", "hdiutil DMG build and verify runs on macOS")
    def test_macos_hdiutil_dmg_build_and_verify(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_app = tmp / "MacFoundry.app"
            (fake_app / "Contents" / "MacOS").mkdir(parents=True)
            (fake_app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "org.macfoundry.App",
                "CFBundleShortVersionString": "0.2.0",
            }))
            out_dir = tmp / "dist"
            hb_out = tmp / "formula" / "macfoundry.rb"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(PACKAGER_PATH),
                    "--version",
                    "v0.2.0-test",
                    "--output-dir",
                    str(out_dir),
                    "--include-app",
                    str(fake_app),
                    "--homebrew-out",
                    str(hb_out),
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            res = json.loads(proc.stdout)
            self.assertEqual(res["product"], "MacFoundry")
            self.assertTrue(res["dmg"]["created"])
            self.assertTrue(res["dmg"]["verified"])
            self.assertEqual(res["dmg"]["volumeName"], "MacFoundry v0.2.0-test")
            dmg_path = Path(res["dmg"]["dmgPath"])
            self.assertEqual(dmg_path.name, "MacFoundry-v0.2.0-macos-arm64.dmg".replace("v0.2.0", "v0.2.0-test"))
            self.assertTrue(dmg_path.is_file())
            self.assertGreater(dmg_path.stat().st_size, 1024)
            self.assertTrue(hb_out.is_file())
            self.assertTrue(res["rubySyntaxCheck"]["ok"])

            chk = subprocess.run(
                ["/usr/bin/shasum", "-a", "256", "-c", "SHA256SUMS.txt"],
                cwd=str(out_dir),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(chk.returncode, 0, chk.stderr + chk.stdout)


if __name__ == "__main__":
    unittest.main()
