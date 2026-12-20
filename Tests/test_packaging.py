"""Reproducible signed-release and unsigned-validation archives, checksums, and formulas."""
import hashlib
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
from unittest import mock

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
            expected = {f"{m}.py" for m in modules} | {"sdk_observer_host.c", "sdk_v070_layout.c"}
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

    def test_unpacked_sdk_public_layout_without_source_tree(self):
        pkg = _load_packager()
        with tempfile.TemporaryDirectory() as td:
            archive = Path(td) / "sdk.tar.gz"
            with tempfile.TemporaryDirectory() as build:
                repo, stage = Path(build) / "source", Path(build) / "stage"
                shutil.copytree(REPO_ROOT / "SDK/include", repo / "SDK/include")
                (repo / "Tests").mkdir()
                for name in ("test_sdk_contract.py", "test_sdk_v1_hooks.py", "sdk_observer_host.c", "sdk_v070_layout.c"):
                    shutil.copy2(REPO_ROOT / "Tests" / name, repo / "Tests" / name)
                pkg.stage_release_tree(repo, stage, binaries=())
                pkg.build_deterministic_tarball(stage, "consumer", archive)

            shutil.unpack_archive(archive, td)
            proc = subprocess.run(
                [sys.executable, "-E", "-s", "-m", "unittest", "-v",
                 "test_sdk_contract.SDKContractTests.test_v070_public_layout"],
                cwd=Path(td) / "consumer/Tests", env={"PATH": os.environ["PATH"], "HOME": td, "TMPDIR": td},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertRegex(proc.stderr, r"test_v070_public_layout .* \.\.\. ok\b")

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

    def test_stage_ecosystem_modules_copies_verified_tree_and_rejects_unsigned_sign_dmg(self):
        pkg = _load_packager()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            eco = root / "build/ecosystem-modules"
            pkg_dir = eco / "Demo"
            pkg_dir.mkdir(parents=True)
            manifest = b'{"schemaVersion": 1, "id": "com.macfoundry.demo"}\n'
            dylib = b'inert universal dylib bytes\n'
            (pkg_dir / "module.json").write_bytes(manifest)
            (pkg_dir / "libDemo.dylib").write_bytes(dylib)
            index = {
                "schemaVersion": 1,
                "modules": [{
                    "directory": "Demo",
                    "id": "com.macfoundry.demo",
                    "entryDylib": "libDemo.dylib",
                    "manifestSHA256": hashlib.sha256(manifest).hexdigest(),
                    "binarySHA256": hashlib.sha256(dylib).hexdigest(),
                    "targets": ["com.example.App"],
                }],
            }
            (eco / "index.json").write_text(json.dumps(index), encoding="utf-8")
            stage = root / "stage"
            info = pkg.stage_release_tree(root, stage)
            self.assertEqual(info["includedEcosystemModules"], 1)
            self.assertEqual((stage / "build/ecosystem-modules/Demo/libDemo.dylib").read_bytes(), dylib)
            self.assertEqual((stage / "build/ecosystem-modules/index.json").read_bytes(), (eco / "index.json").read_bytes())
            unsigned = root / "build/manager-app/unsigned/MacFoundry.app"
            (unsigned / "Contents").mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "sign a DMG"):
                pkg.package_release(
                    version="v0.7.0", output_dir=root / "out", repo_root=root,
                    include_app=unsigned, unsigned_validation=True, skip_dmg=True, sign_dmg="Developer ID",
                )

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


class StageManifestDiffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pkg = _load_packager()
        spec = importlib.util.spec_from_file_location(
            "packaging_source_index", PACKAGER_PATH.with_name("check_release_catalog.py"))
        cls.indexer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.indexer)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo, self.stage = self.root / "source", self.root / "stage"
        app = self.root / "reference" / "MacFoundry.app"
        payload = {
            "README.md": b"inert release metadata\n",
            "docs/note.txt": b"inert note\n",
            "docs/other.txt": b"inert other note\n",
            "SDK/include/metadata.txt": b"inert SDK metadata\n",
            "Tests/test_sdk_contract.py": b"non-executable SDK contract data\n",
            "Tests/test_sdk_v1_hooks.py": b"non-executable SDK hook data\n",
            "Tests/sdk_observer_host.c": b"non-executable SDK host data\n",
            "Tests/sdk_v070_layout.c": b"non-executable SDK layout data\n",
            "Scripts/check_release_catalog.py": b"inert checker filename collision; not Python code\n",
            "Scripts/package_release.py": b"inert packager filename collision; not Python code\n",
        }
        rows = []
        for name in ("Alpha", "Beta", "Gamma"):
            image_name = f"lib{name}.dylib"
            manifest = json.dumps({
                "schemaVersion": 1,
                "id": f"com.macfoundry.fixture.{name}", "abiVersion": 1,
                "entryDylib": image_name, "license": "MPL-2.0",
                "targets": [{"bundleId": "org.example.Inert"}],
            }, sort_keys=True).encode()
            image = f"inert digest data for {name}; not an executable image\n".encode()
            payload[f"Modules/{name}/module.json"] = manifest
            payload[f"build/ecosystem-modules/{name}/module.json"] = manifest
            payload[f"build/ecosystem-modules/{name}/{image_name}"] = image
            rows.append({
                "directory": name, "id": f"com.macfoundry.fixture.{name}",
                "entryDylib": image_name, "targets": ["org.example.Inert"],
                "manifestSHA256": hashlib.sha256(manifest).hexdigest(),
                "binarySHA256": hashlib.sha256(image).hexdigest(),
            })
        payload["build/ecosystem-modules/index.json"] = json.dumps(
            {"schemaVersion": 1, "modules": rows}, sort_keys=True).encode()
        payload[self.indexer.RESOURCE.as_posix()] = json.dumps({
            "schemaVersion": 1,
            "entries": [{
                "id": "inert-" + row["directory"], "kind": "candidate",
                "native": {
                    "id": row["id"], "directory": row["directory"], "group": "inert-fixture",
                    "verification": {
                        "manifestSHA256": row["manifestSHA256"], "binarySHA256": row["binarySHA256"],
                        "binaryVerification": self.indexer.INDEX.as_posix(),
                    },
                },
            } for row in rows],
        }, sort_keys=True).encode()
        for root in (self.repo, self.stage):
            for relative, data in payload.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            (root / "docs/empty").mkdir()
            (root / "docs/current").symlink_to("note.txt")
        for root in (app, self.stage / "MacFoundry.app"):
            (root / "Contents/Resources").mkdir(parents=True)
            (root / "Contents/Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "org.example.Inert",
            }))
            (root / "Contents/Resources/data.txt").write_text("inert App metadata\n")
            (root / "Contents/Resources/EcosystemCatalog.json").write_bytes(
                payload[self.indexer.RESOURCE.as_posix()])
        self.source_index = self.indexer._source_payload(self.repo, self.indexer._tree_inventory(app))
        self.app = app

    def snapshot(self):
        result = {}
        for path in (self.root, *self.root.rglob("*")):
            state = path.lstat()
            data = (os.readlink(path) if path.is_symlink() else
                    path.read_bytes() if path.is_file() else None)
            result[path.relative_to(self.root).as_posix()] = (
                state.st_mode, state.st_size, state.st_mtime_ns, data)
        return result

    def assert_diff(self, *, missing=(), extra=(), changed=()):
        before = self.snapshot()
        source_before = self.source_index.copy()
        self.assertEqual(self.pkg.diff_stage_manifest(self.stage, self.source_index), {
            "matches": not (missing or extra or changed),
            "missing": sorted(missing), "extra": sorted(extra), "changed": sorted(changed),
        })
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.source_index, source_before)

    def test_matching_source_inventory_is_read_only_and_inert(self):
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertFalse(path.stat().st_mode & 0o111, str(path))
        self.assert_diff()

    def test_complete_missing_and_extra_paths_include_directories_without_filtering(self):
        shutil.rmtree(self.stage / "build/ecosystem-modules")
        missing = [name for name in self.source_index if name.startswith("build/ecosystem-modules")]
        extra = ["unexpected", "unexpected/empty", ".DS_Store",
                 "docs/__pycache__", "docs/__pycache__/stale.pyc"]
        (self.stage / "unexpected/empty").mkdir(parents=True)
        (self.stage / "docs/__pycache__").mkdir()
        for relative in (".DS_Store", "docs/__pycache__/stale.pyc"):
            (self.stage / relative).write_text("inert unindexed data\n")
        for number in range(12):
            relative = f"unexpected/{number:02}.txt"
            (self.stage / relative).write_text("inert extra data\n")
            extra.append(relative)
        self.assertGreater(len(missing), 8)
        self.assert_diff(missing=missing, extra=extra)

    def test_digest_drift_is_complete_despite_identical_sizes_and_mtimes(self):
        changed = [name for name, record in self.source_index.items() if record[0] == "file"]
        for relative in changed:
            path = self.stage / relative
            before = path.stat()
            path.write_bytes(b"!" * before.st_size)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(path.stat().st_size, before.st_size)
            self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertGreater(len(changed), 8)
        self.assert_diff(changed=changed)

    def test_directory_file_and_relative_link_type_changes(self):
        (self.stage / "README.md").unlink()
        (self.stage / "README.md").mkdir()
        (self.stage / "docs/empty").rmdir()
        (self.stage / "docs/empty").write_text("inert replacement data\n")
        (self.stage / "docs/current").unlink()
        (self.stage / "docs/current").symlink_to("other.txt")
        self.assert_diff(changed=("README.md", "docs/empty", "docs/current"))

    def test_links_do_not_open_targets_or_traverse_unindexed_directories(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "data.txt").write_text("inert outside data\n")
        (self.stage / "README.md").unlink()
        (self.stage / "README.md").symlink_to(outside / "missing.txt")
        (self.stage / "outside-link").symlink_to(outside, target_is_directory=True)
        digest = self.pkg.sha256_file

        def staged_regular_file(path):
            self.assertFalse(path.is_symlink())
            self.assertTrue(path.resolve().is_relative_to(self.stage))
            return digest(path)

        with mock.patch.object(self.pkg, "sha256_file", side_effect=staged_regular_file):
            self.assert_diff(changed=("README.md",), extra=("outside-link",))

    def test_absent_stage_reports_every_indexed_path_without_creating_it(self):
        shutil.rmtree(self.stage)
        self.assert_diff(missing=self.source_index)
        self.assertFalse(self.stage.exists())

    def test_source_inventory_paths_must_be_relative_and_canonical(self):
        before = self.snapshot()
        for relative in ("", ".", "..", "../outside", "/absolute", "docs/../note.txt",
                         "docs//note.txt", "docs/./note.txt", "docs/", "docs\\note.txt", "a\x00b", 42):
            with self.subTest(relative=relative), self.assertRaisesRegex(ValueError, "relative POSIX"):
                self.pkg.diff_stage_manifest(self.stage, {relative: ("directory",)})
        self.assertEqual(self.snapshot(), before)

    def test_file_or_symlink_stage_roots_are_input_errors_not_matches(self):
        file_root, link_root = self.root / "file-root", self.root / "link-root"
        file_root.write_text("inert root data\n")
        link_root.symlink_to(self.stage, target_is_directory=True)
        before = self.snapshot()
        for stage in (file_root, link_root):
            with self.subTest(stage=stage), self.assertRaisesRegex(ValueError, "stage directory"):
                self.pkg.diff_stage_manifest(stage, self.source_index)
        self.assertEqual(self.snapshot(), before)

    def test_unreadable_walk_is_an_error_not_a_partial_report(self):
        before = self.snapshot()
        with mock.patch.object(self.pkg.os, "scandir", side_effect=PermissionError("inert sample denied")):
            with self.assertRaisesRegex(PermissionError, "sample denied"):
                self.pkg.diff_stage_manifest(self.stage, self.source_index)
        self.assertEqual(self.snapshot(), before)

    def test_empty_or_nonmapping_source_indexes_are_input_errors(self):
        stage = self.root / "empty-stage"
        stage.mkdir()
        before = self.snapshot()
        for source_index in ({}, None, [], (), ""):
            with self.subTest(index=source_index), self.assertRaisesRegex(ValueError, "non-empty source inventory"):
                self.pkg.diff_stage_manifest(stage, source_index)
        self.assertEqual(self.snapshot(), before)

    def test_malformed_source_records_cannot_be_matched_or_ignored(self):
        before = self.snapshot()
        records = (None, (), "directory", ["directory"], ("directory", False),
                   ("file",), ("file", "a" * 64), ("file", "g" * 64, False),
                   ("file", "a" * 63, False), ("file", "a" * 64, 0),
                   ("link",), ("link", None), ("link", ""), ("link", "/outside"),
                   ("link", "a\\b"), ("link", "a\x00b"), ("other",))
        for record in records:
            with self.subTest(record=record), self.assertRaisesRegex(ValueError, "source inventory record"):
                self.pkg.diff_stage_manifest(self.stage, {"unseen": record})
        self.assertEqual(self.snapshot(), before)

    def test_incomplete_or_cyclic_source_inventories_are_input_errors(self):
        before = self.snapshot()
        inventories = (
            {"parent/child": ("directory",)},
            {"parent": ("file", "a" * 64, False), "parent/child": ("directory",)},
            {"link": ("link", "missing")},
            {"link": ("link", "../outside")},
            {"link": ("link", "directory"), "directory": ("directory",)},
            {"link": ("link", "link")},
            {"first": ("link", "second"), "second": ("link", "first")},
        )
        for source_index in inventories:
            with self.subTest(index=source_index), self.assertRaisesRegex(ValueError, "source inventory"):
                self.pkg.diff_stage_manifest(self.stage, source_index)
        self.assertEqual(self.snapshot(), before)

    def run_cli(self, *args):
        environment = os.environ.copy()
        for key in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONPATH"):
            environment.pop(key, None)
        return subprocess.run([sys.executable, str(PACKAGER_PATH), *map(str, args)],
                              cwd=self.root, env=environment, capture_output=True, text=True, timeout=5)

    def run_stage_check(self, *args):
        return self.run_cli("--check-stage", self.stage, "--repo-root", self.repo,
                            "--include-app", self.app, *args)

    def test_check_stage_cli_uses_trusted_checker_without_output_files(self):
        caches = [Path(importlib.util.cache_from_source(str(path)))
                  for path in (PACKAGER_PATH, PACKAGER_PATH.with_name("check_release_catalog.py"))]

        def cache_snapshot():
            return {path: (path.read_bytes(), path.stat().st_mtime_ns) if path.exists() else None for path in caches}

        before, caches_before = self.snapshot(), cache_snapshot()
        result = self.run_stage_check("--json")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout), {
            "matches": True, "missing": [], "extra": [], "changed": [],
        })
        readable = self.run_stage_check()
        self.assertEqual(readable.returncode, 0, readable.stderr + readable.stdout)
        self.assertIn("Stage manifest matches trusted source (read-only)", readable.stdout)
        self.assertNotIn("Packaged", readable.stdout + readable.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(cache_snapshot(), caches_before)

    def test_check_stage_cli_reports_full_differences_and_nonzero_exit(self):
        shutil.rmtree(self.stage / "build/ecosystem-modules")
        missing = sorted(name for name in self.source_index if name.startswith("build/ecosystem-modules"))
        (self.stage / "extra").mkdir()
        extra = ["extra"]
        for number in range(12):
            relative = f"extra/{number:02}.txt"
            (self.stage / relative).write_text("inert extra CLI data\n")
            extra.append(relative)
        (self.stage / "README.md").write_text("inert CLI digest drift\n")
        before = self.snapshot()
        result = self.run_stage_check("--json")
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout), {
            "matches": False, "missing": missing, "extra": sorted(extra), "changed": ["README.md"],
        })
        readable = self.run_stage_check()
        self.assertEqual(readable.returncode, 1, readable.stderr + readable.stdout)
        self.assertIn("Stage manifest differs from trusted source (read-only)", readable.stdout)
        for category, paths in (("missing", missing), ("extra", extra), ("changed", ["README.md"])):
            self.assertIn(f"{category} ({len(paths)}):", readable.stdout)
            for relative in paths:
                self.assertIn(f"  {relative}\n", readable.stdout)
        self.assertNotIn("Packaged", readable.stdout + readable.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_check_stage_cli_absent_directory_reports_all_missing_without_creation(self):
        shutil.rmtree(self.stage)
        before = self.snapshot()
        result = self.run_stage_check("--json")
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout), {
            "matches": False, "missing": sorted(self.source_index), "extra": [], "changed": [],
        })
        self.assertFalse(self.stage.exists())
        self.assertEqual(self.snapshot(), before)

    def test_check_stage_cli_rejects_packaging_options_and_missing_reference(self):
        before = self.snapshot()
        for options in (("--version", "v0.2.0"), ("--output-dir", self.root / "never-created"),
                        ("--homebrew-out", self.root / "never-written.rb"), ("--unsigned-validation",),
                        ("--skip-dmg",), ("--repo-slug", "unrelated/repository"), ("--sign-dmg", "id")):
            with self.subTest(options=options):
                result = self.run_stage_check(*options)
                self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
                self.assertIn("cannot be combined with packaging options", result.stderr)
                self.assertEqual(result.stdout, "")
        result = self.run_cli("--check-stage", self.stage, "--repo-root", self.repo)
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        self.assertIn("requires --include-app", result.stderr)
        for options in ((), ("--version", "v0.2.0"), ("--output-dir", self.root / "never-created")):
            result = self.run_cli(*options)
            self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
            self.assertIn("requires --version and --output-dir", result.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_check_stage_cli_reports_invalid_roots_without_output_files(self):
        file_root, link_root = self.root / "file-root", self.root / "link-root"
        file_root.write_text("inert invalid stage root\n")
        link_root.symlink_to(self.stage, target_is_directory=True)
        before = self.snapshot()
        for stage, repo, app in ((file_root, self.repo, self.app), (link_root, self.repo, self.app),
                                 (self.stage, self.root / "absent-source", self.app),
                                 (self.stage, self.repo, self.root / "absent-app")):
            with self.subTest(stage=stage, repo=repo, app=app):
                result = self.run_cli("--check-stage", stage, "--repo-root", repo, "--include-app", app, "--json")
                self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
                self.assertIn("Stage manifest check failed:", result.stderr)
                self.assertEqual(result.stdout, "")
        self.assertEqual(self.snapshot(), before)

    def test_check_stage_cli_rejects_invalid_existing_source_index(self):
        index = self.repo / self.indexer.INDEX
        for document in ({}, {"modules": []}, {"modules": [None]}):
            with self.subTest(document=document):
                index.write_text(json.dumps(document))
                before = self.snapshot()
                result = self.run_stage_check("--json")
                self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
                self.assertIn("Stage manifest check failed:", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
