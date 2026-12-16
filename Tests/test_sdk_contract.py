"""Standalone MPL-2.0 SDK v1 build, signing, symbol, and dlopen ABI contract tests.

Never attaches to or modifies Apple Dock. On macOS, builds the standalone
minimal_observer example into a temporary directory, checks arm64e architecture,
codesign --verify --strict, nm -gU exports, and runs an arm64e C dlopen harness
exercising descriptor/init/probe/shutdown and repeated-unload boundaries.
"""
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SDK_HEADER = REPO_ROOT / "SDK/include/ew_module_sdk.h"
EXAMPLE_DIR = REPO_ROOT / "SDK/examples/minimal_observer"
EXAMPLE_SRC = EXAMPLE_DIR / "observer_module.c"
SDK_README = REPO_ROOT / "SDK/README.md"

HARNESS_C_LINES = [
    "#include <ew_module_sdk.h>",
    "#include <dlfcn.h>",
    "#include <stdio.h>",
    "#include <stdlib.h>",
    "#include <string.h>",
    "#include <unistd.h>",
    "typedef const ew_module_manifest_v1_t *(*desc_fn)(void);",
    "typedef int (*init_fn)(const ew_host_context_v1_t *);",
    "typedef int (*probe_fn)(const char *, char *, size_t);",
    "typedef int (*shutdown_fn)(void);",
    "int main(int argc, char **argv) {",
    "    if (argc != 3) return 2;",
    "    const char *dylib = argv[1];",
    "    const char *challenge = argv[2];",
    "    void *h = dlopen(dylib, RTLD_NOW | RTLD_LOCAL);",
    "    if (!h) { fprintf(stderr, \"dlopen failed: %s\", dlerror()); return 10; }",
    "    desc_fn get_desc = (desc_fn)dlsym(h, \"ew_module_descriptor_v1\");",
    "    init_fn mod_init = (init_fn)dlsym(h, \"ew_module_init_v1\");",
    "    probe_fn mod_probe = (probe_fn)dlsym(h, \"ew_module_probe_v1\");",
    "    shutdown_fn mod_shutdown = (shutdown_fn)dlsym(h, \"ew_module_shutdown_v1\");",
    "    if (!get_desc || !mod_init || !mod_probe || !mod_shutdown) return 11;",
    "    const ew_module_manifest_v1_t *d = get_desc();",
    "    if (!d || d->abi_version != EW_MODULE_SDK_ABI_VERSION || d->struct_size != sizeof(ew_module_manifest_v1_t)) return 12;",
    "    if (!d->module_id || strcmp(d->license_spdx, \"MPL-2.0\") != 0 || (d->capabilities & EW_CAP_OBSERVE) == 0) return 13;",
    "    char desc_buf[512];",
    "    int dn = snprintf(desc_buf, sizeof(desc_buf), \"{\\\"abiVersion\\\":%u,\\\"moduleId\\\":\\\"%s\\\",\\\"moduleVersion\\\":\\\"%s\\\",\\\"license\\\":\\\"%s\\\",\\\"target\\\":\\\"%s\\\",\\\"capabilities\\\":%llu}\", d->abi_version, d->module_id, d->module_version, d->license_spdx, d->target_bundle_id, (unsigned long long)d->capabilities);",
    "    if (dn <= 0 || (size_t)dn >= sizeof(desc_buf)) return 13;",
    "    if (mod_init(NULL) != EW_ERR_INVALID_ARG) return 14;",
    "    ew_host_context_v1_t bad_abi = {99u, sizeof(ew_host_context_v1_t), (int32_t)getpid(), (uint32_t)getuid(), \"com.apple.dock\", \"/tmp/host\", EW_CAP_OBSERVE};",
    "    if (mod_init(&bad_abi) != EW_ERR_ABI_MISMATCH) return 15;",
    "    ew_host_context_v1_t bad_wild = {EW_MODULE_SDK_ABI_VERSION, sizeof(ew_host_context_v1_t), (int32_t)getpid(), (uint32_t)getuid(), \"*\", \"/tmp/host\", EW_CAP_OBSERVE};",
    "    if (mod_init(&bad_wild) != EW_ERR_INVALID_ARG) return 16;",
    "    ew_host_context_v1_t bad_cap = {EW_MODULE_SDK_ABI_VERSION, sizeof(ew_host_context_v1_t), (int32_t)getpid(), (uint32_t)getuid(), \"com.apple.dock\", \"/tmp/host\", EW_CAP_NONE};",
    "    if (mod_init(&bad_cap) != EW_ERR_CAPABILITY_DENIED) return 17;",
    "    if (mod_shutdown() != EW_OK) return 18;",
    "    ew_host_context_v1_t good = {EW_MODULE_SDK_ABI_VERSION, sizeof(ew_host_context_v1_t), (int32_t)getpid(), (uint32_t)getuid(), \"com.apple.dock\", \"/tmp/host\", EW_CAP_OBSERVE};",
    "    if (mod_init(&good) != EW_OK) return 19;",
    "    if (mod_init(&good) != EW_ERR_ALREADY_INITIALIZED) return 20;",
    "    char tiny[8];",
    "    if (mod_probe(challenge, tiny, sizeof(tiny)) != EW_ERR_BUFFER_TOO_SMALL) return 21;",
    "    if (mod_probe(\"\", tiny, sizeof(tiny)) != EW_ERR_INVALID_ARG) return 22;",
    "    char active_buf[2048];",
    "    if (mod_probe(challenge, active_buf, sizeof(active_buf)) != EW_OK) return 23;",
    "    if (mod_shutdown() != EW_OK) return 24;",
    "    if (mod_shutdown() != EW_OK) return 25;",
    "    char post_buf[2048];",
    "    if (mod_probe(challenge, post_buf, sizeof(post_buf)) != EW_OK) return 26;",
    "    if (mod_init(&good) != EW_OK) return 27;",
    "    if (mod_shutdown() != EW_OK) return 28;",
    "    d = NULL;",
    "    int dlclose_rc = dlclose(h);",
    "    printf(\"{\\\"descriptor\\\":%s,\\\"harnessPid\\\":%d,\\\"harnessUid\\\":%u,\\\"activeProbe\\\":%s,\\\"postShutdownProbe\\\":%s,\\\"dlcloseReturn\\\":%d}\", desc_buf, (int)getpid(), (unsigned)getuid(), active_buf, post_buf, dlclose_rc);",
    "    return dlclose_rc == 0 ? 0 : 29;",
    "}"
]

class SDKContractTests(unittest.TestCase):
    def test_sdk_header_and_example_have_mpl2_and_zero_internal_coupling(self):
        header = SDK_HEADER.read_text(encoding="utf-8")
        self.assertIn("Mozilla Public", header)
        self.assertIn("EW_MODULE_SDK_ABI_VERSION", header)
        for token in (
            "ew_module_manifest_v1_t", "ew_host_context_v1_t",
            "EW_CAP_OBSERVE", "EW_CAP_HOOK_READONLY", "EW_CAP_HOOK_LAYOUT",
            "ew_module_descriptor_v1", "ew_module_probe_v1",
            "ew_module_init_v1", "ew_module_shutdown_v1", "EW_DEFINE_MODULE_V1",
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

    @unittest.skipUnless(sys.platform == "darwin", "macOS arm64e build/codesign/dlopen contract runs on Darwin")
    def test_standalone_arm64e_build_signing_symbols_and_dlopen_lifecycle(self):
        with tempfile.TemporaryDirectory(prefix="ew-sdk-contract-") as tmpdir:
            out_dir = Path(tmpdir) / "out"
            build = subprocess.run(
                ["make", "-C", str(EXAMPLE_DIR), f"OUT_DIR={out_dir}"],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            dylib = (out_dir / "libew_example_observer_arm64e.dylib").resolve()
            self.assertTrue(dylib.is_file())
            f_res = subprocess.run(["/usr/bin/file", str(dylib)], capture_output=True, text=True, timeout=10)
            self.assertEqual(f_res.returncode, 0, f_res.stderr)
            self.assertIn("arm64e", f_res.stdout)
            self.assertIn("dynamically linked shared library", f_res.stdout)
            cs_res = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--verbose=2", str(dylib)], capture_output=True, text=True, timeout=10)
            self.assertEqual(cs_res.returncode, 0, cs_res.stdout + cs_res.stderr)
            nm_res = subprocess.run(["/usr/bin/nm", "-gU", str(dylib)], capture_output=True, text=True, timeout=10)
            self.assertEqual(nm_res.returncode, 0, nm_res.stderr)
            exported = {line.split()[-1] for line in nm_res.stdout.splitlines() if line.strip()}
            expected_syms = {"_ew_module_descriptor_v1", "_ew_module_init_v1", "_ew_module_probe_v1", "_ew_module_shutdown_v1"}
            self.assertEqual(exported, expected_syms, f"Unexpected exports: {exported}")
            # Probe whether this macOS host allows executing ad-hoc arm64e binaries (-arm64e_preview_abi).
            probe_c = Path(tmpdir) / "probe.c"
            probe_bin = Path(tmpdir) / "probe_arm64e"
            probe_c.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            p_cc = subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", "arm64e", "-mmacosx-version-min=14.0", str(probe_c), "-o", str(probe_bin)], capture_output=True, text=True, timeout=30)
            if p_cc.returncode == 0:
                subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(probe_bin)], capture_output=True, text=True, timeout=10)
                can_arm64e = subprocess.run([str(probe_bin)], capture_output=True, text=True, timeout=10).returncode == 0
            else:
                can_arm64e = False
            exec_arch = "arm64e" if can_arm64e else "arm64"
            if exec_arch == "arm64e":
                exec_dylib = dylib
            else:
                exec_dylib = (out_dir / "libew_example_observer_arm64.dylib").resolve()
                cc_d64 = subprocess.run(
                    ["xcrun", "--sdk", "macosx", "clang", "-arch", "arm64", "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-O2", "-fvisibility=hidden", f"-I{REPO_ROOT / 'SDK/include'}", "-dynamiclib", str(EXAMPLE_SRC), "-o", str(exec_dylib)],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(cc_d64.returncode, 0, cc_d64.stdout + cc_d64.stderr)
                subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(exec_dylib)], check=True)
            harness_c_path = Path(tmpdir) / "harness.c"
            harness_bin = Path(tmpdir) / f"harness_{exec_arch}"
            harness_c_path.write_text(chr(10).join(HARNESS_C_LINES) + chr(10), encoding="utf-8")
            cc = subprocess.run(
                ["xcrun", "--sdk", "macosx", "clang", "-arch", exec_arch, "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-O2", f"-I{REPO_ROOT / 'SDK/include'}", str(harness_c_path), "-o", str(harness_bin)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(cc.returncode, 0, cc.stdout + cc.stderr)
            sign = subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(harness_bin)], capture_output=True, text=True, timeout=10)
            self.assertEqual(sign.returncode, 0, sign.stderr)
            challenge = "sdk-" + secrets.token_hex(16)
            run = subprocess.run([str(harness_bin), str(exec_dylib), challenge], capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual(report["descriptor"]["abiVersion"], 1)
            self.assertEqual(report["descriptor"]["moduleId"], "org.extensionworkbench.example.minimal_observer")
            self.assertEqual(report["descriptor"]["license"], "MPL-2.0")
            self.assertEqual(report["descriptor"]["target"], "com.apple.dock")
            self.assertEqual(report["descriptor"]["capabilities"], 1)
            active = report["activeProbe"]
            self.assertEqual(active["protocolVersion"], 1)
            self.assertEqual(active["sdkAbiVersion"], 1)
            self.assertTrue(active["initialized"])
            self.assertEqual(active["initCount"], 1)
            self.assertEqual(active["shutdownCount"], 0)
            self.assertEqual(active["challenge"], challenge)
            self.assertEqual(active["architecture"], exec_arch)
            self.assertEqual(active["modulePid"], report["harnessPid"])
            self.assertEqual(active["moduleUid"], report["harnessUid"])
            self.assertEqual(Path(active["dliFname"]).resolve(), exec_dylib)
            self.assertTrue(active["dliFbase"].startswith("0x"))
            post = report["postShutdownProbe"]
            self.assertFalse(post["initialized"])
            self.assertEqual(post["initCount"], 1)
            self.assertEqual(post["shutdownCount"], 1)
            self.assertEqual(report["dlcloseReturn"], 0)


if __name__ == "__main__":
    unittest.main()
