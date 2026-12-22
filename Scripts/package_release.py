#!/usr/bin/env python3
"""Reproducible release packager for MacFoundry (tar.gz, macOS DMG, SHA256SUMS, Homebrew).

Produces:
- MacFoundry-<version>-macos-arm64.tar.gz  (bit-for-bit deterministic tar+gzip)
- MacFoundry-<version>-macos-arm64.dmg     (macOS UDZO image verified via hdiutil verify)
- SHA256SUMS.txt                           (standard sha256sum manifest)
- macfoundry.rb                            (Homebrew formula pointing to GitHub Release)

--unsigned-validation packages only the isolated Manager, with distinct archive
names, no optional native binaries and no Homebrew formula.

Strictly ordinary-user, zero hardcoded personal paths or machine names.
"""
import argparse
from collections.abc import Mapping
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

DEFAULT_REPO_SLUG = "jiwangyihao/MacFoundry"
PRODUCT_NAME = "MacFoundry"
FORMULA_FILENAME = "macfoundry.rb"
FIXED_MTIME = 1704067200  # 2024-01-01T00:00:00Z for deterministic archives
_VERSION_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")

INCLUDE_DIRS = (
    "Scripts",
    "Runtime",
    "SDK",
    "Modules",
    "Sources",
    "Verification",
    "Native",
    "Apps",
    "docs",
    "WebExtensions",
)

INCLUDE_FILES = (
    "README.md",
    "README.zh-CN.md",
    "LICENSE",
    "Makefile",
    "VERSION",
)

OPTIONAL_BUILD_ARTIFACTS = (
    "build/ew-preflight",
    "build/mf-catalog",
    "build/dock-space-observer/space-observer",
    "build/dock-space-observer/MacFoundry Observer.app/Contents/Info.plist",
    "build/dock-space-observer/MacFoundry Observer.app/Contents/MacOS/space-observer",
    "build/dock-space-observer/MacFoundry Observer.app/Contents/_CodeSignature/CodeResources",
    "build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib",
    "build/dock-zero-slot/mc-controls",
    "build/window-enhancer/libew_window_enhancer.dylib",
    "build/frida-verification/DockHealthProbe",
    "build/frida-verification/TaskPortProbe",
)

# Release-source identity of the checkout used for the signed 0.7.2 (8) App.
# The packaging tools themselves can evolve independently of this payload.
PRODUCTION_COMMIT = "04644a324f2c1e1b7bdd615c314423cc6b2a9dd4"
PRODUCTION_SOURCE_SHA256 = "34cdef73974204d4f16a251cd8b5ba98f8e86a35d8c967615cc3583b269f7ae4"
OBSERVER_APP = "build/dock-space-observer/MacFoundry Observer.app"
OBSERVER_BINARY = OBSERVER_APP + "/Contents/MacOS/space-observer"
DOCK_LIBRARY = "build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib"
CORE_BINARIES = ("build/ew-preflight", OBSERVER_BINARY, DOCK_LIBRARY, "build/frida-verification/DockHealthProbe")

SKIP_DIR_NAMES = frozenset({"__pycache__", ".git", "build", ".build", ".venv", "node_modules", ".DS_Store"})
SKIP_SUFFIXES = frozenset({".pyc", ".pyo", ".o", ".d"})


def validate_version(version):
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise ValueError(f"Invalid release version {version!r}; expected SemVer tag like 'v0.2.0'")
    return version


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _should_skip_file(path):
    if path.name == ".DS_Store":
        return True
    if path.suffix in SKIP_SUFFIXES:
        return True
    return False


def _copy_tree_filtered(src_root, dst_root):
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_NAMES)
        rel_dir = Path(dirpath).relative_to(src_root)
        out_dir = dst_root / rel_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        for fn in sorted(filenames):
            src_file = Path(dirpath) / fn
            if _should_skip_file(src_file):
                continue
            dst_file = out_dir / fn
            if src_file.is_symlink():
                if dst_file.exists() or dst_file.is_symlink():
                    dst_file.unlink()
                os.symlink(os.readlink(src_file), dst_file)
            elif src_file.is_file():
                shutil.copy2(src_file, dst_file)


def _copy_app_bundle(app_src, dst_parent):
    src = Path(app_src).resolve()
    if not src.is_dir() or not src.name.endswith(".app"):
        raise FileNotFoundError(f"--include-app must point to an existing .app bundle directory: {src}")
    dst = dst_parent / src.name
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc"))
    return dst


def _stage_ecosystem_modules(repo, stage):
    """Stage verified build/ecosystem-modules packages into a formal release tree."""
    eco_dir = repo / "build" / "ecosystem-modules"
    if not eco_dir.exists() and not eco_dir.is_symlink():
        return 0
    if eco_dir.resolve() != eco_dir or not eco_dir.is_dir():
        raise ValueError(f"Invalid or linked ecosystem modules directory: {eco_dir}")
    index_path = eco_dir / "index.json"
    if index_path.resolve() != index_path or not index_path.is_file():
        raise ValueError(f"Missing, linked or non-regular ecosystem index: {index_path}")
    index = json.loads(index_path.read_bytes())
    rows = index.get("modules") if isinstance(index, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("Invalid ecosystem build index modules")
    expected_dirs = set()
    dst_root = stage / "build" / "ecosystem-modules"
    dst_root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(index_path, dst_root / "index.json")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid ecosystem build index record")
        directory = row.get("directory")
        entry_dylib = row.get("entryDylib")
        if (not isinstance(directory, str) or not directory or "/" in directory or directory.startswith(".") or
                not isinstance(entry_dylib, str) or not entry_dylib or "/" in entry_dylib):
            raise ValueError(f"Invalid ecosystem index entry: {directory!r}")
        if directory in expected_dirs:
            raise ValueError(f"Duplicate ecosystem index directory: {directory}")
        expected_dirs.add(directory)
        src_pkg = eco_dir / directory
        if src_pkg.resolve() != src_pkg or not src_pkg.is_dir():
            raise ValueError(f"Missing or linked ecosystem package directory: {src_pkg}")
        extra = {p.name for p in src_pkg.iterdir()} - {"module.json", entry_dylib}
        if extra:
            raise ValueError(f"Unindexed files in ecosystem package {directory}: {sorted(extra)}")
        dst_pkg = dst_root / directory
        dst_pkg.mkdir(parents=True, exist_ok=True)
        for fname, key in (("module.json", "manifestSHA256"), (entry_dylib, "binarySHA256")):
            src_file = src_pkg / fname
            if src_file.resolve() != src_file or not src_file.is_file() or not src_file.stat().st_size:
                raise ValueError(f"Missing or invalid ecosystem package file: {src_file}")
            if sha256_file(src_file) != row.get(key):
                raise ValueError(f"Ecosystem package hash mismatch for {directory}/{fname}")
            shutil.copy2(src_file, dst_pkg / fname)
    extra_top = {p.name for p in eco_dir.iterdir()} - {"index.json", *expected_dirs}
    if extra_top:
        raise ValueError(f"Unindexed entries in ecosystem output: {sorted(extra_top)}")
    return len(expected_dirs)


def stage_release_tree(repo_root, stage_dir, include_app=None, *, binaries=OPTIONAL_BUILD_ARTIFACTS):
    repo = Path(repo_root).resolve()
    stage = Path(stage_dir)
    stage.mkdir(parents=True, exist_ok=True)

    for fname in INCLUDE_FILES:
        src = repo / fname
        if src.is_file():
            shutil.copy2(src, stage / fname)

    for dname in INCLUDE_DIRS:
        src_dir = repo / dname
        if src_dir.is_dir():
            _copy_tree_filtered(src_dir, stage / dname)

    # Ship the documented SDK checks with their host and ABI layout sources.
    if (stage / "SDK").is_dir():
        tests = stage / "Tests"
        tests.mkdir(exist_ok=True)
        for name in ("test_sdk_contract.py", "test_sdk_v1_hooks.py", "sdk_observer_host.c", "sdk_v070_layout.c"):
            shutil.copy2(repo / "Tests" / name, tests / name)

    included_binaries = []
    for rel in binaries:
        src_bin = repo / rel
        if src_bin.is_file():
            dst_bin = stage / rel
            dst_bin.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_bin, dst_bin)
            included_binaries.append(rel)

    included_app = None
    if include_app is not None:
        dst_app = _copy_app_bundle(include_app, stage)
        included_app = dst_app.name

    eco_count = _stage_ecosystem_modules(repo, stage) if binaries else 0
    return {"includedBinaries": included_binaries, "includedApp": included_app, "includedEcosystemModules": eco_count}


def _validate_source_index(source_index):
    if not isinstance(source_index, Mapping) or not source_index:
        raise ValueError("Expected a non-empty source inventory mapping")
    for relative, record in source_index.items():
        if (not isinstance(relative, str) or "\\" in relative or "\x00" in relative or
                any(part in ("", ".", "..") for part in relative.split("/"))):
            raise ValueError(f"Expected a relative POSIX source inventory path: {relative!r}")
        if not isinstance(record, tuple) or not record:
            raise ValueError(f"Invalid source inventory record: {relative!r}")
        if record[0] == "directory":
            valid = record == ("directory",)
        elif record[0] == "file":
            valid = (len(record) == 3 and isinstance(record[1], str) and
                     re.fullmatch(r"[0-9a-f]{64}", record[1]) is not None and type(record[2]) is bool)
        elif record[0] == "link":
            valid = (len(record) == 2 and isinstance(record[1], str) and bool(record[1]) and
                     not posixpath.isabs(record[1]) and "\\" not in record[1] and "\x00" not in record[1])
        else:
            valid = False
        if not valid:
            raise ValueError(f"Invalid source inventory record: {relative!r}")

    for relative, record in source_index.items():
        parent = posixpath.dirname(relative)
        if parent and source_index.get(parent) != ("directory",):
            raise ValueError(f"Missing or invalid source inventory parent: {relative!r}")
        if record[0] != "link":
            continue
        visited = {relative}
        target = relative
        while record[0] == "link":
            target = posixpath.normpath(posixpath.join(posixpath.dirname(target), record[1]))
            if target in visited or target not in source_index:
                raise ValueError(f"Invalid source inventory link target: {relative!r}")
            visited.add(target)
            record = source_index[target]
        if record[0] != "file":
            raise ValueError(f"Invalid source inventory link target: {relative!r}")


def diff_stage_manifest(stage_dir, source_index):
    """Return complete sorted differences against an existing source inventory.

    source_index uses check_release_catalog._source_payload records: relative
    POSIX paths mapped to directory, file (SHA256/executable bit), or link tuples.
    No source files, links' targets, or unindexed file contents are opened. This
    only checks the stage; a matching inventory is not a packaging success.
    """
    _validate_source_index(source_index)

    stage = Path(stage_dir)
    try:
        stage_mode = stage.lstat().st_mode
    except FileNotFoundError:
        stage_mode = None
    if stage_mode is not None and not stat.S_ISDIR(stage_mode):
        raise ValueError(f"Expected a non-linked stage directory: {stage}")

    missing, extra, changed = set(source_index), [], []

    def unreadable(error):
        raise error

    if stage_mode is not None:
        for parent, directories, files in os.walk(stage, followlinks=False, onerror=unreadable):
            for names in (directories, files):
                for name in names:
                    path = Path(parent) / name
                    relative = path.relative_to(stage).as_posix()
                    if relative not in source_index:
                        extra.append(relative)
                        continue
                    missing.remove(relative)
                    expected = source_index[relative]
                    mode = path.lstat().st_mode
                    if stat.S_ISDIR(mode):
                        actual = ("directory",)
                    elif stat.S_ISLNK(mode):
                        actual = ("link", os.readlink(path))
                    elif stat.S_ISREG(mode) and expected[0] == "file":
                        actual = ("file", sha256_file(path), bool(mode & 0o111))
                    else:
                        actual = None
                    if actual != expected:
                        changed.append(relative)

    return {
        "matches": stage_mode is not None and not (missing or extra or changed),
        "missing": sorted(missing),
        "extra": sorted(extra),
        "changed": sorted(changed),
    }


def _catalog_checker():
    spec = importlib.util.spec_from_file_location(
        "_trusted_stage_catalog", Path(__file__).with_name("check_release_catalog.py"))
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    return checker


def check_production_runtime(runtime):
    """Check a candidate against the signed release's sources without running its code."""
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        checker = _catalog_checker()
        root = checker._directory(Path(runtime).absolute())
        for name in (*CORE_BINARIES, OBSERVER_APP + "/Contents/Info.plist",
                     OBSERVER_APP + "/Contents/_CodeSignature/CodeResources",
                     "Scripts/macfoundry", "Modules/DockZeroSlot/DockZeroSlotProbe.js"):
            path = checker._regular_file(root / name)
            if not path.stat().st_size:
                raise ValueError(f"Empty production component: {name}")
            if name in CORE_BINARIES or name == "Scripts/macfoundry":
                if not os.access(path, os.X_OK):
                    raise ValueError(f"Non-executable production component: {name}")

        # Unlike the minimum service files above, the full distribution also
        # includes every catalog package and the SDK's public consumer tests.
        checker.check_catalog(root, expected_commit=PRODUCTION_COMMIT)
        index = checker._document((root / checker.INDEX).read_bytes())
        if index["provenance"]["sourceSHA256"] != PRODUCTION_SOURCE_SHA256:
            raise ValueError("CLI-SDK sources differ from the signed Manager release")
        expected = checker._source_payload(root, {})
        del expected["MacFoundry.app"]
        native = {name: expected[name][1] for name in OPTIONAL_BUILD_ARTIFACTS if name in expected}
        if index.get("runtimeSHA256") != native:
            raise ValueError("Runtime components differ from the production build index")
        checker._same_tree(checker._tree_inventory(root), expected, "Production CLI-SDK")
        if sys.platform != "darwin":
            raise ValueError("Production native verification requires macOS")
        for name in CORE_BINARIES:
            arch = "arm64e" if name == DOCK_LIBRARY else "arm64"
            subprocess.run(["/usr/bin/lipo", str(root / name), "-verify_arch", arch], check=True)
        for name, identifier in ((OBSERVER_APP, "com.macfoundry.Observer"),
                                 (DOCK_LIBRARY, "com.macfoundry.dock-zero-slot")):
            subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--all-architectures",
                            f'-R=identifier "{identifier}"', str(root / name)], check=True)
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Invalid native runtime component: {exc}") from exc
    finally:
        sys.dont_write_bytecode = previous


def check_stage_manifest(stage_dir, *, repo_root=None, include_app):
    """Check an existing stage against trusted local inputs, without packaging or repair."""
    repo = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[1]
    app = Path(include_app).resolve()
    # Both loaders use this checkout, not repo_root/stage code; neither may write bytecode.
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        checker = _catalog_checker()
        checker._directory(repo)
        checker.check_catalog(repo, app=app)
        source_index = checker._source_payload(repo, checker._tree_inventory(app))
        return diff_stage_manifest(stage_dir, source_index)
    finally:
        sys.dont_write_bytecode = previous


def _normalized_mode(path):
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return 0o777
    if stat.S_ISDIR(st.st_mode):
        return 0o755
    return 0o755 if (st.st_mode & 0o111) else 0o644


def build_deterministic_tarball(stage_dir, top_prefix, out_tar_gz, mtime=FIXED_MTIME):
    """Create a bit-for-bit reproducible .tar.gz archive from stage_dir."""
    stage = Path(stage_dir)
    out_path = Path(out_tar_gz)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    entries = []
    for dirpath, dirnames, filenames in os.walk(stage, followlinks=False):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        rel_dir = cur.relative_to(stage)
        if str(rel_dir) != ".":
            entries.append((rel_dir.as_posix(), cur, True))
        for fn in filenames:
            fp = cur / fn
            rel_f = fp.relative_to(stage)
            entries.append((rel_f.as_posix(), fp, False))
    entries.sort(key=lambda item: item[0])

    with out_path.open("wb") as raw_fh:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, compresslevel=9, mtime=0) as gz_fh:
            with tarfile.open(fileobj=gz_fh, mode="w", format=tarfile.PAX_FORMAT) as tf:
                root_ti = tarfile.TarInfo(name=top_prefix)
                root_ti.type = tarfile.DIRTYPE
                root_ti.mode = 0o755
                root_ti.uid = 0
                root_ti.gid = 0
                root_ti.uname = ""
                root_ti.gname = ""
                root_ti.mtime = int(mtime)
                tf.addfile(root_ti)

                for rel_posix, fs_path, is_dir in entries:
                    arcname = f"{top_prefix}/{rel_posix}"
                    st = os.lstat(fs_path)
                    ti = tarfile.TarInfo(name=arcname)
                    ti.uid = 0
                    ti.gid = 0
                    ti.uname = ""
                    ti.gname = ""
                    ti.mtime = int(mtime)
                    ti.mode = _normalized_mode(fs_path)
                    if stat.S_ISLNK(st.st_mode):
                        ti.type = tarfile.SYMTYPE
                        ti.linkname = os.readlink(fs_path)
                        tf.addfile(ti)
                    elif is_dir:
                        ti.type = tarfile.DIRTYPE
                        tf.addfile(ti)
                    else:
                        ti.type = tarfile.REGTYPE
                        ti.size = st.st_size
                        with fs_path.open("rb") as src_fh:
                            tf.addfile(ti, src_fh)
    return out_path


def build_macos_dmg(stage_dir, version, out_dmg, include_app=None, *, sign_identity=None):
    """Create and verify a compressed macOS UDZO DMG via hdiutil."""
    out_path = Path(out_dmg)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()

    with tempfile.TemporaryDirectory(prefix="mf-dmg-stage-") as td:
        dmg_root = Path(td) / f"{PRODUCT_NAME}-{version}"
        dmg_root.mkdir(parents=True, exist_ok=True)
        cli_dst = dmg_root / "CLI-SDK"
        shutil.copytree(stage_dir, cli_dst, symlinks=True)
        for top_doc in ("README.md", "README.zh-CN.md", "LICENSE"):
            src_doc = Path(stage_dir) / top_doc
            if src_doc.is_file():
                shutil.copy2(src_doc, dmg_root / top_doc)
        if include_app is not None:
            bundled = cli_dst / Path(include_app).name
            if bundled.is_dir():
                shutil.move(str(bundled), str(dmg_root / bundled.name))

        vol_name = f"{PRODUCT_NAME} {version}"
        create_cmd = [
            "/usr/bin/hdiutil",
            "create",
            "-volname",
            vol_name,
            "-srcfolder",
            str(dmg_root),
            "-ov",
            "-format",
            "UDZO",
            str(out_path),
        ]
        c_proc = subprocess.run(create_cmd, capture_output=True, text=True, timeout=180)
        if c_proc.returncode != 0:
            raise RuntimeError(f"hdiutil create failed (exit {c_proc.returncode}): {c_proc.stderr or c_proc.stdout}")
        signed_fp = None
        if sign_identity is not None:
            spec = importlib.util.spec_from_file_location(
                "_macfoundry_sign_manager", Path(__file__).with_name("sign_manager.py"))
            signer = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(signer)
            signed_fp = signer.resolve_identity(sign_identity)
            s_proc = subprocess.run(
                ["/usr/bin/codesign", "--force", "--sign", signed_fp, "--timestamp=none", str(out_path)],
                capture_output=True, text=True, timeout=120,
            )
            if s_proc.returncode != 0:
                raise RuntimeError(f"codesign DMG failed (exit {s_proc.returncode}): {s_proc.stderr or s_proc.stdout}")
            sv_proc = subprocess.run(
                ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(out_path)],
                capture_output=True, text=True, timeout=120,
            )
            if sv_proc.returncode != 0:
                raise RuntimeError(f"codesign verify DMG failed (exit {sv_proc.returncode}): {sv_proc.stderr or sv_proc.stdout}")

        v_proc = subprocess.run(["/usr/bin/hdiutil", "verify", str(out_path)], capture_output=True, text=True, timeout=120)
        if v_proc.returncode != 0:
            raise RuntimeError(f"hdiutil verify failed (exit {v_proc.returncode}): {v_proc.stderr or v_proc.stdout}")

        result = {
            "dmgPath": str(out_path),
            "volumeName": vol_name,
            "verified": True,
            "verifyOutput": (v_proc.stdout or v_proc.stderr).strip(),
            "signed": signed_fp is not None,
        }
        if signed_fp is not None:
            result["signingIdentity"] = signed_fp
        return result


def render_homebrew_formula(version, tarball_sha256, repo_slug=DEFAULT_REPO_SLUG):
    """Render a syntactically valid Homebrew formula pointing to GitHub Releases."""
    validate_version(version)
    clean_ver = version.lstrip("v")
    url = f"https://github.com/{repo_slug}/releases/download/{version}/{PRODUCT_NAME}-{version}-macos-arm64.tar.gz"
    homepage = f"https://github.com/{repo_slug}"
    return f'''# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

class Macfoundry < Formula
  desc "Modern Apple Silicon macOS plugin framework (MacForge successor), SDK v1, and Dock Zero-Slot"
  homepage "{homepage}"
  url "{url}"
  version "{clean_ver}"
  sha256 "{tarball_sha256}"
  license "MPL-2.0"

  depends_on :macos
  depends_on arch: :arm64
  depends_on "python@3.12"

  def install
    libexec.install %w[Scripts Runtime SDK Tests Modules Sources Verification Native Apps WebExtensions docs LICENSE README.md README.zh-CN.md Makefile VERSION]
    libexec.install "build" if Dir.exist?("build")
    (bin/"macfoundry").write_env_script libexec/"Scripts/macfoundry",
      MF_VENV_PYTHON: Formula["python@3.12"].opt_bin/"python3.12"
    bin.install_symlink "macfoundry" => "ewctl"
  end

  def caveats
    <<~EOS
      MacFoundry runs strictly as an ordinary user (no sudo, no root daemon)
      and keeps macOS Authenticated Root enabled.

      Run preflight diagnostics:
        macfoundry doctor

      Install fail-closed user service (does not attach until explicit opt-in):
        macfoundry install

      Legacy compatibility alias `ewctl` is also linked to `macfoundry`.
    EOS
  end

  test do
    assert_match "new-module", shell_output("#{{bin}}/macfoundry --help")
    assert_match "doctor", shell_output("#{{bin}}/ewctl --help")
  end
end
'''


def check_ruby_syntax(formula_path):
    ruby = shutil.which("ruby") or ("/usr/bin/ruby" if Path("/usr/bin/ruby").is_file() else None)
    if not ruby:
        return {"checked": False, "ok": None, "reason": "ruby_not_installed"}
    proc = subprocess.run([ruby, "-c", str(formula_path)], capture_output=True, text=True, timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(f"Ruby syntax check failed for {formula_path}: {proc.stderr or proc.stdout}")
    return {"checked": True, "ok": True, "output": proc.stdout.strip()}


def package_release(
    *,
    version,
    output_dir,
    repo_root=None,
    include_app=None,
    repo_slug=DEFAULT_REPO_SLUG,
    homebrew_out=None,
    skip_dmg=False,
    platform_name=None,
    unsigned_validation=False,
    sign_dmg=None,
):
    validate_version(version)
    plat = platform_name if platform_name is not None else sys.platform
    repo = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parents[1]
    unsigned_app = repo / 'build/manager-app/unsigned/MacFoundry.app'
    uses_unsigned_app = include_app is not None and Path(include_app).resolve() == unsigned_app
    if uses_unsigned_app and not unsigned_validation:
        raise ValueError('The unsigned Manager can only be packaged with --unsigned-validation')
    if unsigned_validation:
        if not uses_unsigned_app:
            raise ValueError('--unsigned-validation requires --include-app build/manager-app/unsigned/MacFoundry.app')
        if homebrew_out is not None:
            raise ValueError('Unsigned validation cannot write a Homebrew formula')
        if sign_dmg is not None:
            raise ValueError('Unsigned validation cannot sign a DMG')
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    top_prefix = f"{PRODUCT_NAME}-{version}-macos-arm64"
    if unsigned_validation:
        top_prefix += '-unsigned-validation'
    tar_name = f"{top_prefix}.tar.gz"
    dmg_name = f"{top_prefix}.dmg"
    tar_path = out_dir / tar_name
    dmg_path = out_dir / dmg_name

    with tempfile.TemporaryDirectory(prefix="mf-release-stage-") as td:
        stage_dir = Path(td) / "stage"
        stage_info = stage_release_tree(repo, stage_dir, include_app=include_app,
                                        binaries=() if unsigned_validation else OPTIONAL_BUILD_ARTIFACTS)
        if stage_info["includedApp"]:
            contents = stage_dir / stage_info['includedApp'] / 'Contents'
            plist = contents / 'Info.plist'
            with plist.open("rb") as handle:
                info = plistlib.load(handle)
            app_version = info.get('CFBundleShortVersionString')
            if unsigned_validation:
                exe = contents / 'MacOS/MacFoundry'
                if (info.get('CFBundleIdentifier') != 'com.macfoundry.Manager' or
                        not exe.is_file() or not exe.stat().st_size or not os.access(exe, os.X_OK)):
                    raise ValueError('Expected a complete unsigned MacFoundry Manager bundle')
            # A prerelease suffix belongs to the archive tag, not the numeric bundle version.
            if app_version != version[1:].partition("-")[0]:
                raise ValueError(f"App CFBundleShortVersionString {app_version!r} does not match release {version}")
        build_deterministic_tarball(stage_dir, top_prefix, tar_path)
        tar_sha = sha256_file(tar_path)

        dmg_info = {"created": False, "verified": None, "reason": "skipped"}
        dmg_sha = None
        if not skip_dmg and plat == "darwin":
            volume_version = f'{version} unsigned' if unsigned_validation else version
            dmg_res = build_macos_dmg(stage_dir, volume_version, dmg_path, include_app=include_app, sign_identity=sign_dmg)
            dmg_sha = sha256_file(dmg_path)
            dmg_info = {"created": True, "sha256": dmg_sha, **dmg_res}
        elif plat != "darwin":
            dmg_info = {"created": False, "verified": None, "reason": "non_darwin_host"}

    checksum_entries = [(tar_sha, tar_name)]
    if dmg_sha is not None:
        checksum_entries.append((dmg_sha, dmg_name))
    checksum_entries.sort(key=lambda item: item[1])

    sums_path = out_dir / "SHA256SUMS.txt"
    sums_lines = [f"{digest}  {name}\n" for digest, name in checksum_entries]
    sums_path.write_text("".join(sums_lines), encoding="utf-8")

    written_formulas = []
    if unsigned_validation:
        ruby_check = {"checked": False, "ok": None, "reason": "unsigned_validation"}
    else:
        formula_text = render_homebrew_formula(version, tar_sha, repo_slug=repo_slug)
        out_formula = out_dir / FORMULA_FILENAME
        out_formula.write_text(formula_text, encoding="utf-8")
        written_formulas.append(str(out_formula))
        if homebrew_out is not None:
            hb_target = Path(homebrew_out)
            if not hb_target.is_absolute():
                hb_target = repo / hb_target
            hb_target.parent.mkdir(parents=True, exist_ok=True)
            hb_target.write_text(formula_text, encoding="utf-8")
            written_formulas.append(str(hb_target))
        ruby_check = check_ruby_syntax(out_formula)

    return {
        "schemaVersion": 1,
        "product": PRODUCT_NAME,
        "version": version,
        "unsignedValidation": unsigned_validation,
        "repoSlug": repo_slug,
        "outputDir": str(out_dir),
        "tarball": {"name": tar_name, "path": str(tar_path), "sha256": tar_sha, "sizeBytes": tar_path.stat().st_size},
        "dmg": dmg_info,
        "sha256sumsPath": str(sums_path),
        "checksums": {name: digest for digest, name in checksum_entries},
        "homebrewFormulaPaths": written_formulas,
        "rubySyntaxCheck": ruby_check,
        "stage": stage_info,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build release artifacts, or check an existing stage without writing.")
    ap.add_argument("--version", help="Release SemVer tag (required for packaging, e.g. v0.2.0)")
    ap.add_argument("--output-dir", type=Path, help="Release artifact destination (required for packaging)")
    ap.add_argument("--repo-root", type=Path, default=None, help="Repository root directory")
    ap.add_argument("--include-app", type=Path, help="Reference App required for --check-stage; optional App to package otherwise")
    ap.add_argument("--check-stage", type=Path, help="Read-only check of an existing stage against local source and App inventories")
    ap.add_argument("--homebrew-out", type=Path, default=None, help="Optional additional path to write Homebrew formula")
    ap.add_argument('--unsigned-validation', action='store_true', help='Package the isolated unsigned Manager for validation only, without Homebrew assets')
    ap.add_argument("--repo-slug", default=None, help="GitHub owner/repo slug")
    ap.add_argument("--skip-dmg", action="store_true", help="Skip macOS DMG generation even on darwin")
    ap.add_argument("--sign-dmg", default=None, help="Sign the generated macOS DMG with this certificate identity before checksumming")
    ap.add_argument("--json", action="store_true", help="Print JSON summary")
    args = ap.parse_args(argv)
    if args.check_stage is not None:
        if (any(value is not None for value in (args.version, args.output_dir, args.homebrew_out, args.repo_slug, args.sign_dmg)) or
                args.unsigned_validation or args.skip_dmg):
            ap.error("--check-stage cannot be combined with packaging options")
        if args.include_app is None:
            ap.error("--check-stage requires --include-app as the trusted reference App")
        try:
            result = check_stage_manifest(args.check_stage, repo_root=args.repo_root, include_app=args.include_app)
        except (OSError, ValueError) as exc:
            print(f"Stage manifest check failed: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            status = "matches" if result["matches"] else "differs from"
            print(f"Stage manifest {status} trusted source (read-only): {args.check_stage}")
            for category in ("missing", "extra", "changed"):
                print(f"{category} ({len(result[category])}):")
                for relative in result[category]:
                    print(f"  {relative}")
        return 0 if result["matches"] else 1
    if args.version is None or args.output_dir is None:
        ap.error("Packaging requires --version and --output-dir")

    result = package_release(
        version=args.version,
        output_dir=args.output_dir,
        repo_root=args.repo_root,
        include_app=args.include_app,
        repo_slug=DEFAULT_REPO_SLUG if args.repo_slug is None else args.repo_slug,
        homebrew_out=args.homebrew_out,
        skip_dmg=args.skip_dmg,
        unsigned_validation=args.unsigned_validation,
        sign_dmg=args.sign_dmg,
    )
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"Packaged {PRODUCT_NAME} {result['version']} -> {result['outputDir']}")
        print(f"  tar.gz: {result['tarball']['name']}  sha256={result['tarball']['sha256']}")
        if result["dmg"].get("created"):
            print(f"  dmg:    {Path(result['dmg']['dmgPath']).name}  sha256={result['dmg']['sha256']} (verified={result['dmg']['verified']})")
        print(f"  sums:   {result['sha256sumsPath']}")
        if result['homebrewFormulaPaths']:
            print(f"  brew:   {', '.join(result['homebrewFormulaPaths'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
