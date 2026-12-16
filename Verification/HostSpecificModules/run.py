# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Build and exercise the three host adapters in a private AppKit process only."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "build" / "host-specific-modules"
BUNDLE = "com.macfoundry.ecosystem.hosts-fixture"
PACKAGES = ("TerminalCopyOnSelect", "PreviewNoSidebar", "FinderSidebar")
CLI = ROOT / "Scripts" / "macfoundry"


def run(*args, env=None, reject=False):
    proc = subprocess.run(args, capture_output=True, text=True, env=env, timeout=25)
    if (proc.returncode == 0) == reject:
        raise RuntimeError(f"{args}: exit {proc.returncode}: {proc.stderr} {proc.stdout}")
    return proc.stdout


def build(name):
    source = ROOT / "Modules" / name
    dest = OUT / name
    dest.mkdir(parents=True, exist_ok=True)
    run("make", "-C", source, f"OUT_DIR={dest}")
    shutil.copyfile(source / "module.json", dest / "module.json")
    image = dest / f"lib{name}.dylib"
    run("codesign", "--verify", "--strict", image)
    slices = set(run("lipo", "-archs", image).split())
    if slices != {"arm64", "arm64e"}:
        raise RuntimeError(f"Unexpected architectures for {name}: {slices}")
    for arch in ("arm64", "arm64e"):
        sections = run("otool", "-arch", arch, "-l", image)
        if any(s in sections for s in ("__objc_classlist", "__objc_catlist", "__objc_nlclslist", "__thread_vars")):
            raise RuntimeError(f"Non-unloadable sections: {name} {arch}")
        if "BUNDLE" not in run("otool", "-arch", arch, "-hv", image):
            raise RuntimeError(f"Expected unloadable plugin image: {name} {arch}")
        symbols = run("nm", "-arch", arch, "-gU", image)
        for key in ("descriptor", "init", "enable", "disable", "configure", "status", "probe", "unload", "shutdown"):
            if f"_ew_module_{key}_v1" not in symbols:
                raise RuntimeError(f"Missing {key}: {name} {arch}")
    return hashlib.sha256(image.read_bytes()).hexdigest()


def host(arch):
    app = OUT / f"HostsFixture-{arch}.app"
    binary = app / "Contents/MacOS/HostsFixture"
    binary.parent.mkdir(parents=True, exist_ok=True)
    with (app / "Contents/Info.plist").open("wb") as f:
        plistlib.dump(dict(CFBundleIdentifier=BUNDLE, CFBundleExecutable=binary.name,
                           CFBundleName="Host Adapter Verification", CFBundlePackageType="APPL",
                           LSUIElement=True, NSHighResolutionCapable=True), f)
    run("xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-fobjc-arc", "-fblocks",
        "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-Wno-unused-parameter",
        f"-I{ROOT / 'SDK/include'}", Path(__file__).with_name("Fixture.m"), "-framework", "AppKit", "-o", binary)
    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
    run("codesign", "--verify", "--strict", app)
    return binary


def package_for_host(name, arch, profile):
    # dyld can pick arm64e from a universal plugin even inside an arm64 executable.
    # Exercise the actual arm64 slice with its own install and digest approval.
    if arch == "arm64e":
        return OUT / name
    package = profile / "slices" / name
    package.mkdir(parents=True)
    shutil.copyfile(OUT / name / "module.json", package / "module.json")
    image = package / f"lib{name}.dylib"
    run("lipo", OUT / name / image.name, "-thin", arch, "-output", image)
    run("codesign", "--verify", "--strict", image)
    return package


def verify(packages=PACKAGES):
    if sys.platform != "darwin":
        raise RuntimeError("AppKit is required for native host verification")
    digests = {name: build(name) for name in packages}
    hosts = {arch: host(arch) for arch in ("arm64", "arm64e")}
    result = []
    failures = []
    with tempfile.TemporaryDirectory(prefix="hosts-profile-", dir=OUT) as tmp:
        profile = Path(tmp)
        env = dict(os.environ, MF_MODULES_DIR=str(profile / "modules"), MF_STATE_PATH=str(profile / "admission.json"),
                   MF_STATE_DIR=tmp, MF_POLICY_PATH=str(profile / "policy.json"), MF_LOG_DIR=str(profile / "logs"),
                   MF_LAUNCH_AGENTS_DIR=str(profile / "agents"), MF_VENV_PYTHON=sys.executable,
                   HOSTS_CLI=str(CLI), PYTHONPATH=str(ROOT / "Runtime"))
        run(sys.executable, "-m", "ew_framework", "env-enable", "--store", env["MF_STATE_PATH"],
            "--note", "Opt-in isolated hosts fixture", env=env)
        for arch, binary in hosts.items():
            env["MF_MODULES_DIR"] = str(profile / arch / "modules")
            for name, universal_digest in digests.items():
                package = package_for_host(name, arch, profile)
                digest = hashlib.sha256((package / f"lib{name}.dylib").read_bytes()).hexdigest()
                installed = json.loads(run(CLI, "install-module", package, "--json", env=env))
                mid = installed["id"]
                folder = Path(env["MF_MODULES_DIR"]) / mid
                if installed["dylibSha256"] != digest or Path(installed["installedPath"]) != folder:
                    raise RuntimeError(f"Installation mismatch: {name}")
                run(CLI, "toggle-module", mid, "--on", "--json", env=env, reject=True)
                run(CLI, "approve", mid, "--target", "com.example.not-approved", "--json", env=env, reject=True)
                run(CLI, "approve", mid, "--target", BUNDLE, "--sha256", digest, "--json", env=env)
                evidence = OUT / "evidence" / arch / name
                evidence.mkdir(parents=True, exist_ok=True)
                (evidence / "result.json").unlink(missing_ok=True)
                run(CLI, "toggle-module", mid, "--on", "--json", env=env)
                if hashlib.sha256((folder / f"lib{name}.dylib").read_bytes()).hexdigest() != digest:
                    raise RuntimeError("Installed image changed after approval")
                try:
                    receipt = json.loads(run(binary, folder, evidence, name, env=env))
                except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
                    failures.append(f"{name} {arch}: {exc}")
                    continue
                finally:
                    run(CLI, "revoke", mid, "--target", BUNDLE, "--json", env=env)
                actual = receipt["hostBundleId"], receipt["architecture"], receipt["moduleId"]
                expected = BUNDLE, arch, mid
                if actual != expected:
                    failures.append(f"Native identity mismatch: {actual!r}, expected {expected!r}")
                    continue
                receipt["sha256"] = digest
                receipt["universalSha256"] = universal_digest
                (evidence / "result.json").write_text(json.dumps(receipt, indent=2) + "\n")
                result.append(receipt)
    if failures:
        raise RuntimeError("\n".join(failures))
    return result


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
