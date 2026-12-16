# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Exercise the SDK bridge against native libraries in an owned C fixture only."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MODULE_SOURCE = r'''
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include "ew_module_sdk.h"
EW_DEFINE_MODULE_V1("com.macfoundry.sdk-probe-regression", "1.0.0", "MacFoundry",
                   "MPL-2.0", "com.macfoundry.sdk-probe-regression",
                   EW_CAP_OBSERVE, "Native SDK bridge regression fixture")
static int enabled;
static int initialized;
static int report(char *out, size_t cap) {
    int n = snprintf(out, cap,
        "{\"enabled\":%s,\"activeHooks\":%d,\"nativePid\":%d}",
        enabled ? "true" : "false", enabled, (int)getpid());
    return n >= 0 && (size_t)n < cap ? EW_OK : EW_ERR_BUFFER_TOO_SMALL;
}
int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx || ctx->abi_version != EW_MODULE_SDK_ABI_VERSION ||
        ctx->host_pid != getpid() || ctx->host_uid != getuid())
        return EW_ERR_INVALID_ARG;
    if (initialized) return EW_ERR_ALREADY_INITIALIZED;
    initialized = 1;
    return EW_OK;
}
int ew_module_enable_v1(const char *config) {
    (void)config;
    if (!initialized) return EW_ERR_NOT_INITIALIZED;
    enabled = 1;
    return EW_OK;
}
int ew_module_configure_v1(const char *config) {
    if (!initialized || !config) return EW_ERR_INVALID_ARG;
    enabled = strstr(config, "false") == NULL;
    return EW_OK;
}
int ew_module_status_v1(char *out, size_t cap) { return report(out, cap); }
int ew_module_probe_v1(const char *challenge, char *out, size_t cap) {
    return challenge && *challenge ? report(out, cap) : EW_ERR_INVALID_ARG;
}
int ew_module_disable_v1(void) { enabled = 0; return EW_OK; }
int ew_module_unload_v1(void) {
    /* Model a real module that cannot release an active resource yet. */
    if (enabled) return EW_ERR_RUNTIME;
    initialized = 0;
    return EW_OK;
}
#ifdef WITH_EXAMPLE_EXTENSION
int ew_window_enhancer_fault_selftest_v1(char *out, size_t cap) {
    return report(out, cap);
}
#endif
'''


@unittest.skipUnless(sys.platform == "darwin" and importlib.util.find_spec("frida"),
                     "Requires macOS and the project's isolated Frida environment")
class SDKProbeLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="mf-sdk-probe-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.work = Path(cls.temp.name)
        spec = importlib.util.spec_from_file_location(
            "mf_probe_cache", ROOT / "Verification/Frida/frida_cache.py")
        cache_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cache_module)
        cls.cache = cache_module.short_frida_cache()
        cls.cache.__enter__()
        cls.addClassCleanup(cls.cache.__exit__, None, None, None)
        import frida
        cls.frida = frida
        cls.source = (ROOT / "Modules/WindowEnhancer/WindowEnhancerProbe.js").read_text()
        cls.host = cls.work / "OwnedProbeHost"
        cls.command("xcrun", "clang", str(ROOT / "Verification/Frida/Fixture.c"),
                    "-o", str(cls.host))
        cls.command("codesign", "--force", "--sign", "-", "--timestamp=none",
                    "--options", "runtime", "--entitlements",
                    str(ROOT / "Verification/Frida/Fixture.entitlements"), str(cls.host))
        src = cls.work / "module.c"
        src.write_text(MODULE_SOURCE)
        for extension in (False, True):
            dylib = cls.work / ("extension.dylib" if extension else "core.dylib")
            flags = ["-DWITH_EXAMPLE_EXTENSION"] if extension else []
            cls.command("xcrun", "clang", "-bundle", "-I", str(ROOT / "SDK/include"),
                        *flags, str(src), "-o", str(dylib))
            cls.command("codesign", "--force", "--sign", "-", "--timestamp=none", str(dylib))

    @classmethod
    def command(cls, *argv):
        result = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        if result.returncode:
            raise RuntimeError(f"{argv}: {result.stdout}\n{result.stderr}")

    def exercise(self, extension):
        proc = subprocess.Popen([str(self.host)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        session = script = None
        try:
            ready = json.loads(proc.stdout.readline())
            self.assertEqual(ready["pid"], proc.pid)
            session = self.frida.attach(proc.pid)
            script = session.create_script(self.source, runtime="qjs")
            script.load()
            api = script.exports_sync
            lib = self.work / ("extension.dylib" if extension else "core.dylib")
            loaded = api.load_and_init(str(lib), "com.macfoundry.sdk-probe-regression", "owned-test", 1)
            self.assertTrue(loaded["loaded"])
            self.assertEqual(loaded["initReturnCode"], 0)
            self.assertEqual(loaded["nativePid"], proc.pid)
            if extension:
                result = api.fault_selftest()
                self.assertEqual(result["returnCode"], 0)
                self.assertEqual(result["data"]["nativePid"], proc.pid)
            else:
                with self.assertRaises(self.frida.RPCException):
                    api.fault_selftest()
            self.assertEqual(api.enable("{}"), {"returnCode": 0})
            refused = api.unload()
            self.assertFalse(refused["uninstalled"])
            self.assertEqual(refused["unloadReturnCode"], -3)
            self.assertFalse(refused["dlcloseAttempted"])
            active = api.status()
            self.assertEqual(active["returnCode"], 0)
            self.assertTrue(active["data"]["enabled"])
            self.assertEqual(active["data"]["activeHooks"], 1)
            self.assertEqual(api.disable(), {"returnCode": 0})
            released = api.unload()
            self.assertTrue(released["uninstalled"])
            self.assertEqual(released["unloadReturnCode"], 0)
            self.assertEqual(released["dlcloseReturn"], 0)
            self.assertFalse(released["stillResidentAfterDlclose"])
        finally:
            if script is not None:
                script.unload()
            if session is not None:
                session.detach()
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()

    def test_standard_sdk_module_without_example_extension(self):
        self.exercise(False)

    def test_example_extension_remains_callable(self):
        self.exercise(True)


if __name__ == "__main__":
    unittest.main()
