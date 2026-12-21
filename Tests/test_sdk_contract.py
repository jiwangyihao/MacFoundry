"""Build the standalone observer and exercise ABI v1 inside an owned C process."""
import json
import logging
import platform
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SDK_HEADER = REPO_ROOT / "SDK/include/ew_module_sdk.h"
EXAMPLE_DIR = REPO_ROOT / "SDK/examples/minimal_observer"
EXAMPLE_SRC = EXAMPLE_DIR / "observer_module.c"
SDK_README = REPO_ROOT / "SDK/README.md"

HOST_SRC = REPO_ROOT / "Tests/sdk_observer_host.c"
SYMBOLS = {f"ew_module_{name}_v1" for name in (
    "descriptor", "init", "enable", "disable", "configure", "status", "probe", "unload", "shutdown",
)}
WARNINGS = ["-Wall", "-Wextra", "-Werror", "-O2"]
MAC_CC = ["xcrun", "--sdk", "macosx", "clang", "-mmacosx-version-min=14.0"]
CHALLENGE = 'sdk-"\\\b\f\n\r\t\x01-测试'


class SDKContractTests(unittest.TestCase):
    def test_v070_public_layout(self):
        source = REPO_ROOT / "Tests/sdk_v070_layout.c"
        for compiler, language, standard in (("cc", "c", "c11"), ("c++", "c++", "c++11")):
            with self.subTest(language=language):
                self.command(compiler, "-x", language, f"-std={standard}", "-fsyntax-only",
                             "-I", str(SDK_HEADER.parent), str(source))

    def test_sdk_header_and_example_have_mpl2_and_zero_internal_coupling(self):
        header = SDK_HEADER.read_text(encoding="utf-8")
        self.assertIn("Mozilla Public", header)
        self.assertIn("EW_MODULE_SDK_ABI_VERSION", header)
        for token in (
            "ew_module_manifest_v1_t", "ew_host_context_v1_t",
            "EW_CAP_OBSERVE", "EW_CAP_HOOK_READONLY", "EW_CAP_HOOK_LAYOUT",
            "EW_DEFINE_MODULE_V1", *SYMBOLS,
        ):
            self.assertIn(token, header)
        example = EXAMPLE_SRC.read_text(encoding="utf-8")
        self.assertIn("Mozilla Public", example)
        self.assertIn("#include <ew_module_sdk.h>", example)
        includes = re.findall(r"#include" + chr(92) + r"s+[<" + chr(34) + r"](" + chr(92) + r"S+)[>" + chr(34) + r"]", example)
        self.assertTrue(includes)
        for inc in includes:
            self.assertNotIn("..", inc)
            self.assertNotIn("Sources", inc)
            self.assertNotIn("Native", inc)
            self.assertNotIn("Verification", inc)
        self.assertTrue(SDK_README.is_file())

    def command(self, *args):
        result = subprocess.run(args, capture_output=True, text=True, timeout=60)
        logging.getLogger(__name__).info("%s exit=%d\n%s%s", args[0], result.returncode,
                                         result.stdout, result.stderr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def sign(self, path):
        self.command("/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", path)

    def mac_build(self, pkg, include, manifest):
        self.command("make", "-C", pkg, f"SDK_INCLUDE={include}")
        dylib = pkg / manifest["entryDylib"]
        self.assertTrue(dylib.is_file())
        info = self.command("/usr/bin/file", dylib)
        self.assertIn("arm64e", info)
        self.assertIn("dynamically linked shared library", info)
        self.command("/usr/bin/codesign", "--verify", "--strict", "--verbose=2", dylib)
        nm = self.command("/usr/bin/nm", "-gU", dylib)
        self.assertEqual({line.split()[-1] for line in nm.splitlines() if line.strip()},
                         {"_" + symbol for symbol in SYMBOLS})

        # Some hosts build and sign arm64e, but disallow ad-hoc arm64e execution.
        source, binary = pkg / "arch.c", pkg / "arch"
        source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
        self.command(*MAC_CC, "-arch", "arm64e", source, "-o", binary)
        self.sign(binary)
        result = subprocess.run([binary], capture_output=True, timeout=10)
        if result.returncode == 0:
            return dylib, "arm64e"
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        native = pkg / "build/libew_example_observer_arm64.dylib"
        self.command(*MAC_CC, "-arch", "arm64", *WARNINGS, "-fvisibility=hidden", f"-I{include}",
                     "-dynamiclib", pkg / EXAMPLE_SRC.name, "-o", native)
        self.sign(native)
        return native, "arm64"

    @unittest.skipUnless(sys.platform == "linux", "Native Linux shared objects")
    def test_missing_required_exports_rejected_before_lifecycle(self):
        with tempfile.TemporaryDirectory(prefix="ew-sdk-exports-") as tmpdir:
            root = Path(tmpdir)
            shutil.copy2(SDK_HEADER, root)
            host, dylib = root / "host", root / "observer.so"
            cc = ["cc", "-std=c11", *WARNINGS, "-D_GNU_SOURCE", "-pthread", f"-I{root}"]
            self.command(*cc, HOST_SRC, "-ldl", "-o", host)
            for symbol in sorted(SYMBOLS):
                with self.subTest(missing=symbol):
                    self.command(*cc, "-shared", "-fPIC", "-fvisibility=hidden",
                                 f"-D{symbol}=omitted_export", EXAMPLE_SRC, "-ldl", "-o", dylib)
                    result = subprocess.run([host, dylib, CHALLENGE], capture_output=True,
                                            text=True, timeout=10)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stderr, f"missing required symbol: {symbol}\n")
                    self.assertEqual(result.stdout, "")

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "Requires dlopen and RTLD_NOLOAD")
    def test_standalone_arm64e_build_signing_symbols_and_dlopen_lifecycle(self):
        with tempfile.TemporaryDirectory(prefix="ew-sdk-contract-") as tmpdir:
            # A consumer gets only this package and the public C header.
            root = Path(tmpdir).resolve()
            pkg, include = root / "observer", root / "include"
            pkg.mkdir()
            include.mkdir()
            shutil.copy2(SDK_HEADER, include)
            for name in (EXAMPLE_SRC.name, "Makefile", "module.json"):
                shutil.copy2(EXAMPLE_DIR / name, pkg)
            manifest = json.loads((pkg / "module.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["id"], "org.extensionworkbench.example.minimal_observer")
            self.assertEqual(manifest["targets"], [{"bundleId": "com.apple.dock", "minOsVersion": "14.0"}])
            self.assertEqual(manifest["capabilities"], ["observe"])
            self.assertEqual(manifest["license"], "MPL-2.0")
            self.assertEqual(manifest["defaultConfig"], {})
            self.assertEqual(manifest["configSchema"], {"type": "object", "properties": {}, "additionalProperties": False})
            host = root / "host"
            if sys.platform == "darwin":
                dylib, arch = self.mac_build(pkg, include, manifest)
                self.command(*MAC_CC, "-arch", arch, *WARNINGS, f"-I{include}", HOST_SRC, "-o", host)
                self.sign(host)
            else:
                dylib = pkg / "observer.so"
                arch = "arm64" if platform.machine() == "aarch64" else "unknown"
                cc = ["cc", *WARNINGS, "-D_GNU_SOURCE", "-pthread", f"-I{include}"]
                self.command(*cc, "-shared", "-fPIC", "-fvisibility=hidden", pkg / EXAMPLE_SRC.name,
                             "-ldl", "-o", dylib)
                nm = self.command("nm", "-D", "--defined-only", dylib)
                self.assertEqual({line.split()[-1] for line in nm.splitlines() if line.strip()}, SYMBOLS)
                self.command(*cc, HOST_SRC, "-ldl", "-o", host)
            reports = [json.loads(line) for line in self.command(host, dylib, CHALLENGE).splitlines()]
            self.assertEqual(len(reports), 2)
            self.assertEqual(reports[0]["harnessPid"], reports[1]["harnessPid"])
            for cycle, report in enumerate(reports):
                with self.subTest(cycle=cycle, arch=arch):
                    self.check_cycle(report, manifest, dylib, arch)

    def check_cycle(self, report, manifest, dylib, arch):
        desc = report["descriptor"]
        for key in ("abiVersion", "id", "version", "author", "license"):
            self.assertEqual(desc[key], manifest[key])
        self.assertEqual(desc["target"], manifest["targets"][0]["bundleId"])
        self.assertEqual(desc["capabilities"], 1)
        for step, state, inits, shutdowns in (
            ("cold", "uninitialized", 0, 0),
            ("bound", "disabled", 1, 0),
            ("shutdown", "uninitialized", 1, 1),
            ("ready", "disabled", 2, 1),
            ("enabled", "enabled", 2, 1),
            ("disabled", "disabled", 2, 1),
            ("reenabled", "enabled", 2, 1),
            ("unloaded", "uninitialized", 2, 2),
        ):
            with self.subTest(step=step):
                status, probe = report[step]["status"], report[step]["probe"]
                initialized = state != "uninitialized"
                self.assertEqual(status["state"], state)
                self.assertIs(status["initialized"], initialized)
                self.assertIs(status["enabled"], state == "enabled")
                self.assertEqual(status["activeHooks"], 0)
                self.assertEqual(status["faultCount"], 0)
                self.assertEqual(status["capabilities"], desc["capabilities"])
                self.assertEqual(status["config"], manifest["defaultConfig"])
                self.assertEqual(status["metrics"]["initCount"], inits)
                self.assertEqual(status["metrics"]["shutdownCount"], shutdowns)
                self.assertEqual(probe["protocolVersion"], 1)
                self.assertEqual(probe["sdkAbiVersion"], 1)
                self.assertEqual(probe["moduleId"], desc["id"])
                self.assertEqual(probe["moduleVersion"], desc["version"])
                self.assertEqual(probe["capabilities"], desc["capabilities"])
                self.assertIs(probe["initialized"], initialized)
                self.assertEqual(probe["initCount"], inits)
                self.assertEqual(probe["shutdownCount"], shutdowns)
                self.assertEqual(probe["boundPid"], report["harnessPid"] if initialized else 0)
                self.assertEqual(probe["boundTarget"], desc["target"] if initialized else "")
                self.assertEqual(probe["challenge"], CHALLENGE)
                self.assertEqual(probe["architecture"], arch)
                self.assertEqual(probe["modulePid"], report["harnessPid"])
                self.assertEqual(probe["moduleUid"], report["harnessUid"])
                self.assertEqual(Path(probe["dliFname"]).resolve(), dylib)
                self.assertTrue(probe["dliFbase"].startswith("0x"))
                self.assertIsInstance(probe["dliSname"], str)
        self.assertEqual(report["dlcloseReturn"], 0)
        self.assertIs(report["stillResident"], False)


if __name__ == "__main__":
    unittest.main()
