#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Build batch 2 and exercise it with first-batch consumers in an opt-in AppKit host."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "build" / "batch2-modules"
FIXTURE = OUT / "fixture"
SDK = ROOT / "SDK/include"
BUNDLE = "com.macfoundry.ecosystem.batch2-fixture"
ARCHES = ("arm64", "arm64e")
MODULES = ("MEMiniMe", "StopStoplightLight", "LessWidgets", "WinBuddy")
COMPAT = ("NoShadows", "WindowTitleHider", "WindowIconHider")
EXPORTS = {f"_ew_module_{op}_v1" for op in (
    "descriptor", "init", "enable", "disable", "configure", "status", "probe", "unload", "shutdown")}


def run(*args):
    result = subprocess.run(args, text=True, capture_output=True, timeout=40)
    if result.returncode:
        raise RuntimeError(f"{args!r} exited {result.returncode}:\n{result.stdout}\n{result.stderr}")
    return result.stdout


def build_package(package):
    source = ROOT / "Modules" / package.name
    package.mkdir(parents=True, exist_ok=True)
    run("make", "-C", source, f"OUT_DIR={package}", f"SDK_INCLUDE={SDK}")
    shutil.copyfile(source / "module.json", package / "module.json")
    image = package / f"lib{package.name}.dylib"
    run("codesign", "--verify", "--strict", "--all-architectures", image)
    slices = run("lipo", "-archs", image).split()
    if set(slices) != set(ARCHES):
        raise RuntimeError(f"Unexpected slices for {image}: {slices}")
    for arch in ARCHES:
        if "BUNDLE" not in run("otool", "-arch", arch, "-hv", image).split():
            raise RuntimeError(f"Expected MH_BUNDLE: {image} ({arch})")
        commands = run("otool", "-arch", arch, "-lv", image)
        # Class references are allowed. Definitions, categories and TLS prevent safe unload.
        for section in ("__objc_classlist", "__objc_nlclslist", "__objc_catlist", "__objc_nlcatlist",
                        "__thread_", "S_THREAD_LOCAL_"):
            if section in commands:
                raise RuntimeError(f"Unsafe unload section {section}: {image} ({arch})")
        missing = EXPORTS.difference(run("nm", "-arch", arch, "-gU", image).split())
        if missing:
            raise RuntimeError(f"Missing SDK lifecycle symbols in {image} ({arch}): {sorted(missing)}")


def package_hashes(packages):
    return {package.relative_to(OUT).as_posix(): {
        "manifestSHA256": hashlib.sha256((package / "module.json").read_bytes()).hexdigest(),
        "binarySHA256": hashlib.sha256((package / f"lib{package.name}.dylib").read_bytes()).hexdigest(),
    } for package in packages}


def execution_packages(arch, packages):
    # dyld may select arm64e from a universal image even in an arm64 host.
    # Extract exact signed slices so both implementations are actually executed.
    root = OUT / "execution" / arch
    for source in packages:
        package = root / source.relative_to(OUT)
        package.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / "module.json", package / "module.json")
        image = package / f"lib{source.name}.dylib"
        run("lipo", source / image.name, "-thin", arch, "-output", image)
        if run("lipo", "-archs", image).split() != [arch]:
            raise RuntimeError(f"Wrong execution slice: {image}")
        run("codesign", "--verify", "--strict", image)
    return root


def execution_hashes(root, packages):
    return {source.relative_to(OUT).as_posix(): {
        "manifestSHA256": hashlib.sha256((root / source.relative_to(OUT) / "module.json").read_bytes()).hexdigest(),
        "binarySHA256": hashlib.sha256((root / source.relative_to(OUT) / f"lib{source.name}.dylib").read_bytes()).hexdigest(),
    } for source in packages}


def build_fixture(arch):
    app = FIXTURE / f"Fixture-{arch}.app"
    binary = app / "Contents/MacOS/Batch2WindowFixture"
    binary.parent.mkdir(parents=True, exist_ok=True)
    with (app / "Contents/Info.plist").open("wb") as stream:
        plistlib.dump({"CFBundleIdentifier": BUNDLE, "CFBundleExecutable": binary.name,
                       "CFBundlePackageType": "APPL", "CFBundleName": "MacFoundry Batch 2 Fixture",
                       "LSUIElement": False, "NSHighResolutionCapable": True}, stream)
    run("xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-fobjc-arc", "-fblocks",
        "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-O1", f"-I{SDK}",
        Path(__file__).with_name("Fixture.m"), "-framework", "AppKit", "-framework", "QuartzCore",
        "-o", binary)
    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
    run("codesign", "--verify", "--strict", app)
    if run("lipo", "-archs", binary).split() != [arch]:
        raise RuntimeError(f"Expected thin {arch} fixture: {binary}")
    return binary


def build_launcher():
    binary = OUT / "LaunchFixture"
    run("xcrun", "swiftc", "-swift-version", "5", "-O", Path(__file__).with_name("LaunchFixture.swift"),
        "-framework", "AppKit", "-o", binary)
    return binary


def launch_fixture(launcher, target, execution):
    token = str(uuid.uuid4())
    directory = FIXTURE / f"run-{target}-{token}"
    directory.mkdir()
    final_result = FIXTURE / f"result-{target}.json"
    final_result.unlink(missing_ok=True)
    launch = json.loads(run(launcher, target, execution, directory, token))
    native_result = directory / final_result.name
    result = json.loads(native_result.read_text())
    shutil.copyfile(native_result, final_result)
    if result["hostPid"] != launch["hostPid"] or result["runID"] != token or launch["runID"] != token:
        raise RuntimeError(f"Native launch identity mismatch: {target}")
    if launch["terminationObserved"] is not True or launch["hostBundleId"] != BUNDLE:
        raise RuntimeError(f"Owned fixture termination or bundle identity mismatch: {target}")
    (directory / "launch.json").write_text(json.dumps(launch, indent=2) + "\n")
    for image in directory.glob(f"{target}-*.png"):
        shutil.copyfile(image, FIXTURE / image.name)
    result["launch"] = launch
    if result["ok"] is not True:
        raise RuntimeError(f"Native fixture failed ({target}): {result.get('failure')}; evidence={directory}")
    return result


def check_window_states(result):
    rows = result["windowStates"]
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"Missing window evidence for {result['architecture']}")
    for index, row in enumerate(rows):
        if row["actual"] != row["expected"]:
            raise RuntimeError(f"Window state mismatch ({result['architecture']}, row {index}): {row!r}")


def verify(arch="all"):
    if sys.platform != "darwin":
        raise RuntimeError("Native verification requires macOS with AppKit")
    if arch != "all" and arch not in ARCHES:
        raise ValueError(f"Unsupported fixture architecture: {arch}")
    FIXTURE.mkdir(parents=True, exist_ok=True)
    receipt = OUT / "acceptance.json"
    receipt.unlink(missing_ok=True)
    packages = [OUT / name for name in MODULES] + [OUT / "compat" / name for name in COMPAT]
    for package in packages:
        build_package(package)
    hosts = {target: build_fixture(target) for target in (ARCHES if arch == "all" else (arch,))}
    launcher = build_launcher()
    before = package_hashes(packages)
    results = []
    executed = {}
    for target, binary in hosts.items():
        execution = execution_packages(target, packages)
        slice_hashes = execution_hashes(execution, packages)
        result = launch_fixture(launcher, target, execution)
        if execution_hashes(execution, packages) != slice_hashes:
            raise RuntimeError(f"Execution slices changed during {target} verification")
        executed[target] = {"root": execution.relative_to(OUT).as_posix(), "packages": slice_hashes}
        after = package_hashes(packages)
        if after != before:
            changed = [name for name in before if before[name] != after[name]]
            raise RuntimeError(f"Packages changed during {target} verification: {changed}")
        identity = (result["hostBundleId"], result["architecture"])
        if result["ok"] is not True or identity != (BUNDLE, target):
            raise RuntimeError(f"Failed fixture or wrong identity for {target}: {identity!r}")
        if result["assertions"] <= 0 or not result["scenarios"] or "stockHosts" not in result:
            raise RuntimeError(f"Incomplete native evidence for {target}")
        check_window_states(result)
        results.append(result)
    with receipt.open("w", encoding="utf-8") as stream:
        json.dump({"ok": True, "packages": before, "execution": executed, "results": results}, stream, indent=2)
        stream.write("\n")
    return results


def verify_first_batch_consumers():
    """Run the unchanged classic driver in a private tree, not against frozen packages."""
    if sys.platform != "darwin":
        raise RuntimeError("Classic consumer verification requires macOS with AppKit")
    stage = OUT / "compat-repo"
    classic = ROOT / "Verification/ClassicWindowModules"
    helpers = ROOT / "Modules/NoShadows"
    sources = [SDK / "ew_module_sdk.h", classic / "run.py", classic / "Fixture.m",
               helpers / "ClassicWindow.mk", *helpers.glob("*.h")]
    for name in COMPAT:
        sources.extend(ROOT / "Modules" / name / file for file in (f"{name}.m", "Makefile", "module.json"))
    for source in sources:
        dest = stage / source.relative_to(ROOT)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    driver = stage / "Verification/ClassicWindowModules/run.py"
    spec = importlib.util.spec_from_file_location("batch2_classic_run", driver)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    results = module.verify("all")
    for result in results:
        check_window_states(result)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=("all", *ARCHES), default="all")
    results = verify(parser.parse_args().arch)
    print(json.dumps([{**{k: v for k, v in r.items() if k not in ("windowStates", "scenarios")},
                       "scenarioCount": len(r["scenarios"]), "windowStateCount": len(r["windowStates"])}
                      for r in results], indent=2))
