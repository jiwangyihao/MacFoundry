#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Build only the three classic modules and their opt-in AppKit verification host."""
import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
MODULES = ("NoShadows", "WindowTitleHider", "WindowIconHider")
EXPORTS = {"descriptor", "init", "enable", "disable", "configure", "status", "probe", "unload", "shutdown"}


def run(*args, cwd=None):
    result = subprocess.run([str(a) for a in args], cwd=cwd, text=True, capture_output=True, timeout=40)
    if result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}): {args!r}\n{result.stdout}\n{result.stderr}")
    return result.stdout


def verify(arch="all"):
    if sys.platform != "darwin":
        raise RuntimeError("Native verification requires macOS; it is not simulated on other platforms")
    out = ROOT / "build" / "classic-window-modules"
    out.mkdir(parents=True, exist_ok=True)
    (out / "acceptance.json").unlink(missing_ok=True)
    artifacts = out / "ecosystem-fixture"
    artifacts.mkdir(exist_ok=True)
    for name in MODULES:
        package = out / name
        package.mkdir(exist_ok=True)
        source = ROOT / "Modules" / name
        run("make", "-C", source, f"OUT_DIR={package}", f"SDK_INCLUDE={ROOT / 'SDK/include'}")
        shutil.copyfile(source / "module.json", package / "module.json")
        dylib = package / f"lib{name}.dylib"
        run("codesign", "--verify", "--strict", dylib)
        slices = set(run("lipo", "-archs", dylib).split())
        if slices != {"arm64", "arm64e"}:
            raise RuntimeError(f"Missing architecture: {name}: {slices}")
        sections = run("otool", "-l", dylib)
        if any(s in sections for s in ("__objc_classlist", "__objc_catlist", "__objc_nlclslist", "__thread_vars")):
            raise RuntimeError(f"Unsafe unload sections in {name}")
        if "BUNDLE" not in run("otool", "-hv", dylib):
            raise RuntimeError(f"ObjC plugin must be MH_BUNDLE for true unloading: {name}")
        symbols = run("nm", "-gU", dylib)
        if any(f"_ew_module_{s}_v1" not in symbols for s in EXPORTS):
            raise RuntimeError(f"Incomplete SDK lifecycle: {name}")
    packages = {name: {"binarySHA256": hashlib.sha256((out / name / f"lib{name}.dylib").read_bytes()).hexdigest(),
                       "manifestSHA256": hashlib.sha256((out / name / "module.json").read_bytes()).hexdigest()}
                for name in MODULES}
    executed = {}
    results = []
    for target in ("arm64", "arm64e") if arch == "all" else (arch,):
        execution = out / "execution" / target
        slice_hashes = {}
        for name in MODULES:
            package = execution / name
            package.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(out / name / "module.json", package / "module.json")
            image = package / f"lib{name}.dylib"
            run("lipo", out / name / image.name, "-thin", target, "-output", image)
            run("codesign", "--verify", "--strict", image)
            if run("lipo", "-archs", image).split() != [target]:
                raise RuntimeError(f"Wrong execution architecture: {image}")
            slice_hashes[name] = hashlib.sha256(image.read_bytes()).hexdigest()
        app = artifacts / f"EcosystemFixture-{target}.app"
        contents = app / "Contents"
        binary = contents / "MacOS" / "EcosystemWindowFixture"
        binary.parent.mkdir(parents=True, exist_ok=True)
        with (contents / "Info.plist").open("wb") as f:
            plistlib.dump({"CFBundleIdentifier": "com.macfoundry.ecosystem.fixture",
                          "CFBundleExecutable": binary.name, "CFBundleName": "MacFoundry Ecosystem Fixture",
                          "CFBundlePackageType": "APPL", "LSUIElement": True,
                          "NSHighResolutionCapable": True}, f)
        run("xcrun", "--sdk", "macosx", "clang", "-arch", target, "-fobjc-arc", "-fblocks",
            "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-O1",
            f"-I{ROOT / 'SDK/include'}", ROOT / "Verification/ClassicWindowModules/Fixture.m",
            "-framework", "AppKit", "-o", binary)
        run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
        result = json.loads(run(binary, execution, artifacts))
        for name in MODULES:
            if hashlib.sha256((execution / name / f"lib{name}.dylib").read_bytes()).hexdigest() != slice_hashes[name]:
                raise RuntimeError(f"Execution image changed during verification: {name}")
        executed[target] = slice_hashes
        if not result["ok"] or result["architecture"] != target or result["hostBundleId"] != "com.macfoundry.ecosystem.fixture":
            raise RuntimeError(f"Incorrect native result: {result!r}")
        results.append(result)
    for name in MODULES:
        if hashlib.sha256((out / name / f"lib{name}.dylib").read_bytes()).hexdigest() != packages[name]["binarySHA256"]:
            raise RuntimeError(f"Universal package changed during verification: {name}")
    (out / "acceptance.json").write_text(json.dumps({"packages":packages, "execution":executed, "results":results}, indent=2) + "\n")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=("all", "arm64", "arm64e"), default="all")
    args = parser.parse_args()
    results = verify(args.arch)
    print(json.dumps([{**{k: v for k, v in result.items() if k not in ("windowStates", "sdkWindowDiagnostics")},
                       "sdkDiagnosticCount": len(result["sdkWindowDiagnostics"]),
                       "windowStateCount": len(result["windowStates"])} for result in results], indent=2))
