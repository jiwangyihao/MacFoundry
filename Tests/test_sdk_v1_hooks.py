"""Native SDK v1 hook primitives, crash isolation, Swift plugin, and zero-ObjC-class tests.

Runs static contract checks on every OS; on macOS (Darwin), compiles and executes:
1. arm64e (and arm64) ObjC swizzle + inheritance isolation + stacked LIFO revert;
2. Mach-O C symbol interpose (GOT / __auth_got PAC) + exact bit-for-bit revert;
3. Thread-local crash guard isolating SIGSEGV without crashing the host;
4. Pure-C SDK dylib zero-ObjC-class check + clean dlclose() (RTLD_NOLOAD == NULL);
5. Standalone Swift arm64e plugin build, strict codesign, nm exports, and dlopen ABI v1 lifecycle;
6. Zero regression on legacy SDK/examples/minimal_observer.
"""
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SDK_INCLUDE = REPO_ROOT / "SDK/include"
SDK_SRC = REPO_ROOT / "SDK/src"
SWIFT_EXAMPLE_DIR = REPO_ROOT / "SDK/examples/swift_observer"

HOOK_HARNESS_M = r'''
#include <ew_module_sdk.h>
#include <ew_hooks.h>
#import <Foundation/Foundation.h>
#include <dlfcn.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

@interface EwBaseTarget : NSObject
- (int)computeValue:(int)x;
+ (int)classTag;
@end

@implementation EwBaseTarget
- (int)computeValue:(int)x { return x + 10; }
+ (int)classTag { return 100; }
@end

@interface EwSubTarget : EwBaseTarget
/* Intentionally inherits -computeValue: without overriding it. */
@end

@implementation EwSubTarget
@end

typedef int (*ComputeImp)(id, SEL, int);
typedef int (*ClassTagImp)(id, SEL);
typedef pid_t (*GetPidFn)(void);

static ComputeImp g_orig_compute_1 = NULL;
static ComputeImp g_orig_compute_2 = NULL;
static ClassTagImp g_orig_class_tag = NULL;
static GetPidFn g_orig_getpid = NULL;
static int g_c_rebind_hits = 0;

static int swizzle_compute_1(id self, SEL _cmd, int x) {
    return g_orig_compute_1(self, _cmd, x) + 100;
}

static int swizzle_compute_2(id self, SEL _cmd, int x) {
    return g_orig_compute_2(self, _cmd, x) * 2;
}

static int swizzle_class_tag(id self, SEL _cmd) {
    return g_orig_class_tag(self, _cmd) + 77;
}

static pid_t interposed_getpid(void) {
    __atomic_fetch_add(&g_c_rebind_hits, 1, __ATOMIC_RELAXED);
    return g_orig_getpid();
}

__attribute__((noinline, optnone))
static int trigger_null_segv(void *ctx) {
    volatile int *bad = (volatile int *)ctx;
    return *bad;
}

__attribute__((noinline, optnone))
static int healthy_guarded_fn(void *ctx) {
    int *val = (int *)ctx;
    *val = 42;
    return EW_OK;
}

__attribute__((noinline))
static pid_t call_getpid_here(void) {
    return getpid();
}

int main(void) {
    @autoreleasepool {
        ew_hook_registry_t reg;
        if (ew_hook_registry_init(&reg) != EW_OK) return 10;

        EwBaseTarget *base_obj = [[EwBaseTarget alloc] init];
        EwSubTarget *sub_obj = [[EwSubTarget alloc] init];

        int base_before = [base_obj computeValue:5];
        int sub_before = [sub_obj computeValue:5];
        int cls_before = [EwBaseTarget classTag];
        if (base_before != 15 || sub_before != 15 || cls_before != 100) return 11;

        /* 1. ObjC swizzle on inherited subclass method must NOT pollute superclass. */
        ew_hook_handle_t h1 = EW_HOOK_HANDLE_INVALID;
        ew_hook_handle_t h2 = EW_HOOK_HANDLE_INVALID;
        ew_hook_handle_t h3 = EW_HOOK_HANDLE_INVALID;
        if (ew_hook_objc_swizzle(&reg, "EwSubTarget", "computeValue:", false,
                                 (IMP)swizzle_compute_1, (IMP *)&g_orig_compute_1, &h1) != EW_OK) return 12;
        int base_after_h1 = [base_obj computeValue:5];
        int sub_after_h1 = [sub_obj computeValue:5];
        if (base_after_h1 != 15 || sub_after_h1 != 115) return 13;

        /* 2. Stacked second swizzle + class method swizzle. */
        if (ew_hook_objc_swizzle(&reg, "EwSubTarget", "computeValue:", false,
                                 (IMP)swizzle_compute_2, (IMP *)&g_orig_compute_2, &h2) != EW_OK) return 14;
        if (ew_hook_objc_swizzle(&reg, "EwBaseTarget", "classTag", true,
                                 (IMP)swizzle_class_tag, (IMP *)&g_orig_class_tag, &h3) != EW_OK) return 15;
        int base_after_h2 = [base_obj computeValue:5];
        int sub_after_h2 = [sub_obj computeValue:5];
        int cls_after_h3 = [EwBaseTarget classTag];
        if (base_after_h2 != 15 || sub_after_h2 != 230 || cls_after_h3 != 177) return 16;
        if (ew_hook_registry_active_count(&reg) != 3) return 17;

        /* 3. C symbol interpose (Mach-O GOT / __auth_got PAC) + exact revert. */
        ew_hook_handle_t hc = EW_HOOK_HANDLE_INVALID;
        if (ew_hook_c_rebind(&reg, "harness_hooks", "getpid",
                             (void *)interposed_getpid, (void **)&g_orig_getpid, &hc) != EW_OK) return 18;
        if (ew_hook_registry_active_count(&reg) != 4) return 19;
        pid_t p1 = call_getpid_here();
        pid_t p2 = call_getpid_here();
        pid_t p3 = call_getpid_here();
        int hits_during = __atomic_load_n(&g_c_rebind_hits, __ATOMIC_RELAXED);
        if (p1 <= 0 || p1 != p2 || p2 != p3 || hits_during < 3) return 20;

        /* 4. Strict LIFO revert-all -> active_count == 0, original behavior 100% restored. */
        if (ew_hooks_revert_all(&reg) != EW_OK) return 21;
        if (ew_hook_registry_active_count(&reg) != 0) return 22;
        int base_reverted = [base_obj computeValue:5];
        int sub_reverted = [sub_obj computeValue:5];
        int cls_reverted = [EwBaseTarget classTag];
        if (base_reverted != 15 || sub_reverted != 15 || cls_reverted != 100) return 23;
        pid_t p_after = call_getpid_here();
        int hits_after = __atomic_load_n(&g_c_rebind_hits, __ATOMIC_RELAXED);
        if (p_after != p1 || hits_after != hits_during) return 24;

        /* 5. Crash isolation guard: catch NULL deref SIGSEGV without killing host. */
        ew_crash_guard_reset_fault_count_v1();
        int fault_sig = 0;
        int guard_rc = ew_crash_guard_run_v1(trigger_null_segv, NULL, &fault_sig);
        uint64_t faults = ew_crash_guard_fault_count_v1();
        if (guard_rc != EW_ERR_FAULT_ISOLATED) return 25;
        if (fault_sig != SIGSEGV && fault_sig != SIGBUS) return 26;
        if (faults != 1) return 27;
        int healthy_out = 0;
        int ok_sig = -1;
        int ok_rc = ew_crash_guard_run_v1(healthy_guarded_fn, &healthy_out, &ok_sig);
        if (ok_rc != EW_OK || healthy_out != 42 || ok_sig != 0) return 28;

        if (ew_hook_registry_destroy(&reg) != EW_OK) return 29;
        printf(
            "{\"objcBaseUnpolluted\":true,\"subBefore\":%d,\"subH1\":%d,\"subH2\":%d,\"subReverted\":%d,"
            "\"clsBefore\":%d,\"clsHooked\":%d,\"clsReverted\":%d,"
            "\"cRebindHitsDuring\":%d,\"cRebindHitsAfterRevert\":%d,"
            "\"crashGuardRc\":%d,\"crashGuardSig\":%d,\"faultCount\":%llu,\"postFaultHealthy\":%d}\n",
            sub_before, sub_after_h1, sub_after_h2, sub_reverted,
            cls_before, cls_after_h3, cls_reverted,
            hits_during, hits_after,
            guard_rc, fault_sig, (unsigned long long)faults, healthy_out
        );
    }
    return 0;
}
'''

PURE_C_SDK_MOD = r'''
#include <ew_module_sdk.h>
#include <ew_hooks.h>

EW_DEFINE_MODULE_V1(
    "org.extensionworkbench.test.pure_c_sdk",
    "1.0.0",
    "ExtensionWorkbench",
    "MPL-2.0",
    "com.extensionworkbench.ZeroSlotFixture",
    EW_CAP_OBSERVE | EW_CAP_HOOK_READONLY,
    "Pure C SDK dylib zero-ObjC-class dlclose check"
)

static ew_hook_registry_t g_reg;

EW_SDK_EXPORT int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    return ew_hook_registry_init(&g_reg);
}

EW_SDK_EXPORT int ew_module_unload_v1(void) {
    return ew_hook_registry_destroy(&g_reg);
}

EW_SDK_EXPORT int ew_module_shutdown_v1(void) {
    return ew_module_unload_v1();
}
'''

DLCLOSE_HARNESS_C = r'''
#include <ew_module_sdk.h>
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

typedef int (*init_fn)(const ew_host_context_v1_t *);
typedef int (*unload_fn)(void);

int main(int argc, char **argv) {
    if (argc < 3) return 2;
    const char *mode = argv[1];
    const char *dylib = argv[2];
    void *h = dlopen(dylib, RTLD_NOW | RTLD_LOCAL);
    if (!h) { fprintf(stderr, "dlopen failed: %s\n", dlerror()); return 10; }
    if (strcmp(mode, "pure-c-dlclose") == 0) {
        init_fn fn_init = (init_fn)dlsym(h, "ew_module_init_v1");
        unload_fn fn_un = (unload_fn)dlsym(h, "ew_module_unload_v1");
        if (!fn_init || !fn_un) return 11;
        ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), (int32_t)getpid(), (uint32_t)getuid(), "com.extensionworkbench.ZeroSlotFixture", "/tmp/h", EW_CAP_OBSERVE | EW_CAP_HOOK_READONLY};
        if (fn_init(&ctx) != EW_OK) return 12;
        if (fn_un() != EW_OK) return 13;
        int rc = dlclose(h);
        void *nl = dlopen(dylib, RTLD_NOLOAD | RTLD_LOCAL);
        if (nl) dlclose(nl);
        printf("{\"dlcloseReturn\":%d,\"stillResident\":%s}\n", rc, nl ? "true" : "false");
        return (rc == 0 && nl == NULL) ? 0 : 14;
    }
    return 3;
}
'''

SWIFT_ABI_HARNESS_C = r'''
#include <ew_module_sdk.h>
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "failed: %s\n", #expr); exit(1); } } while (0)
#define EXPECT(call, expected) do {                  \
    int rc = (call);                                 \
    fprintf(stderr, "%s -> %d\n", #call, rc);        \
    CHECK(rc == (expected));                         \
} while (0)
#define BIND(name) __typeof__(&ew_module_##name##_v1) name = dlsym(h, "ew_module_" #name "_v1"); CHECK(name)

static void check_short_context(__typeof__(&ew_module_init_v1) init) {
    size_t page = (size_t)getpagesize();
    char *mem = mmap(NULL, 2 * page, PROT_READ | PROT_WRITE, MAP_ANON | MAP_PRIVATE, -1, 0);
    CHECK(mem != MAP_FAILED);
    CHECK(mprotect(mem + page, page, PROT_NONE) == 0);
    // Only the v1 header is readable. Copying the full context would fault.
    const uint32_t header[2] = {EW_MODULE_SDK_ABI_VERSION, sizeof(header)};
    void *prefix = mem + page - sizeof(header);
    memcpy(prefix, header, sizeof(header));
    EXPECT(init(prefix), EW_ERR_ABI_MISMATCH);
    CHECK(munmap(mem, 2 * page) == 0);
}

static void snapshot(__typeof__(&ew_module_status_v1) status, const char *step) {
    char buf[1024];
    EXPECT(status(buf, sizeof(buf)), EW_OK);
    printf(",\"%s\":%s", step, buf);
}

int main(int argc, char **argv) {
    CHECK(argc == 5);
    const char *challenge = argv[2], *boot = argv[3], *hot = argv[4];
    for (int load = 0; load < 2; ++load) {
        void *h = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!h) { fprintf(stderr, "dlopen failed: %s\n", dlerror()); return 1; }
        BIND(descriptor);
        BIND(init);
        BIND(enable);
        BIND(disable);
        BIND(configure);
        BIND(status);
        BIND(probe);
        BIND(unload);
        BIND(shutdown);

        const ew_module_manifest_v1_t *d = descriptor();
        CHECK(d && d->abi_version == EW_MODULE_SDK_ABI_VERSION && d->struct_size == sizeof(*d));
        CHECK(d->capabilities == (EW_CAP_OBSERVE | EW_CAP_CONFIG_IPC));
        CHECK(d->module_id && d->module_version && d->license_spdx && d->target_bundle_id);
        printf("{\"pid\":%d,\"abiVersion\":%u,\"moduleId\":\"%s\",\"version\":\"%s\","
               "\"license\":\"%s\",\"target\":\"%s\",\"capabilities\":%llu", getpid(), d->abi_version,
               d->module_id, d->module_version, d->license_spdx, d->target_bundle_id, d->capabilities);
        ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
                                    d->target_bundle_id, argv[0], d->capabilities};
        EXPECT(init(NULL), EW_ERR_INVALID_ARG);
        check_short_context(init);
        ew_host_context_v1_t bad = ctx;
        bad.abi_version++;
        EXPECT(init(&bad), EW_ERR_ABI_MISMATCH);
        bad = ctx;
        bad.struct_size--;
        EXPECT(init(&bad), EW_ERR_ABI_MISMATCH);
        bad = ctx;
        bad.host_pid = 0;
        EXPECT(init(&bad), EW_ERR_INVALID_ARG);
        bad = ctx;
        const char *targets[] = {NULL, "", "*", "com.extensionworkbench.OtherFixture"};
        for (size_t i = 0; i < sizeof(targets) / sizeof(*targets); ++i) {
            bad.target_bundle_id = targets[i];
            EXPECT(init(&bad), EW_ERR_INVALID_ARG);
        }
        bad = ctx;
        bad.granted_capabilities = EW_CAP_OBSERVE;
        EXPECT(init(&bad), EW_ERR_CAPABILITY_DENIED);
        bad.granted_capabilities = EW_CAP_CONFIG_IPC;
        EXPECT(init(&bad), EW_ERR_CAPABILITY_DENIED);
        EXPECT(enable(NULL), EW_ERR_NOT_INITIALIZED);
        EXPECT(configure(hot), EW_ERR_NOT_INITIALIZED);
        snapshot(status, "before");

        EXPECT(init(&ctx), EW_OK);
        EXPECT(init(&ctx), EW_ERR_ALREADY_INITIALIZED);
        EXPECT(enable(boot), EW_OK);
        EXPECT(enable(hot), EW_ERR_ALREADY_ENABLED);
        snapshot(status, "enabled");
        EXPECT(configure(hot), EW_OK);
        snapshot(status, "configured");
        char buf[2048];
        EXPECT(status(buf, 1), EW_ERR_BUFFER_TOO_SMALL);
        EXPECT(probe(challenge, buf, sizeof(buf)), EW_OK);
        printf(",\"probe\":%s", buf);
        EXPECT(disable(), EW_OK);
        EXPECT(disable(), EW_OK);
        snapshot(status, "disabled");
        EXPECT(enable(NULL), EW_OK);
        EXPECT(unload(), EW_OK);
        EXPECT(unload(), EW_OK);
        EXPECT(shutdown(), EW_OK);
        snapshot(status, "unloaded");

        // Reinitialize the same image, including a forward-compatible context tail.
        struct { ew_host_context_v1_t v1; uint64_t extra; } extended = {ctx, 0};
        extended.v1.struct_size = sizeof(extended);
        extended.v1.granted_capabilities |= UINT64_C(1) << 63;
        EXPECT(init(&extended.v1), EW_OK);
        EXPECT(enable(NULL), EW_OK);
        snapshot(status, "reinitialized");
        EXPECT(configure(boot), EW_OK);
        EXPECT(shutdown(), EW_OK);
        snapshot(status, "shutdown");
        CHECK(descriptor() == d && strcmp(d->license_spdx, "MPL-2.0") == 0);
        EXPECT(dlclose(h), 0);
        // Swift images can stay resident. A successful close alone does not prove unmapping.
        void *resident = dlopen(argv[1], RTLD_NOLOAD | RTLD_LOCAL);
        printf(",\"residentAfterClose\":%s}\n", resident ? "true" : "false");
        if (resident) EXPECT(dlclose(resident), 0);
    }
    return 0;
}
'''

_ARM64E_EXEC_CACHE = None


def _can_execute_arm64e():
    """Return True when this macOS host allows executing ad-hoc signed arm64e binaries.

    Standard Apple Silicon hosts (including GitHub-hosted macOS runners) without the
    `-arm64e_preview_abi` boot-arg compile and codesign arm64e binaries normally, but
    AMFI kills them with SIGKILL (-9) upon exec().
    """
    global _ARM64E_EXEC_CACHE
    if _ARM64E_EXEC_CACHE is not None:
        return _ARM64E_EXEC_CACHE
    if sys.platform != "darwin":
        _ARM64E_EXEC_CACHE = False
        return False
    with tempfile.TemporaryDirectory(prefix="ew-arm64e-probe-") as tmpdir:
        tmp = Path(tmpdir)
        src = tmp / "probe.c"
        exe = tmp / "probe_arm64e"
        src.write_text("int main(void) { return 0; }\n", encoding="utf-8")
        cc = subprocess.run([
            "xcrun", "--sdk", "macosx", "clang", "-arch", "arm64e",
            "-mmacosx-version-min=14.0", str(src), "-o", str(exe),
        ], capture_output=True, text=True, timeout=30)
        if cc.returncode != 0:
            _ARM64E_EXEC_CACHE = False
            return False
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(exe)],
                       capture_output=True, text=True, timeout=15)
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=10)
        _ARM64E_EXEC_CACHE = (run.returncode == 0)
        return _ARM64E_EXEC_CACHE


class SDKV1HooksAndCrashGuardTests(unittest.TestCase):
    def test_sdk_v1_headers_sources_modulemap_and_swift_example_exist(self):
        for rel in (
            "SDK/include/MacFoundrySDK.h",
            "SDK/include/ew_compat_sdk.h",
            "SDK/include/ew_module_sdk.h",
            "SDK/include/ew_hooks.h",
            "SDK/include/ew_swift_bridge.h",
            "SDK/include/module.modulemap",
            "SDK/src/ew_hooks.c",
            "SDK/src/ew_crash_guard.c",
            "SDK/examples/swift_observer/SwiftObserverModule.swift",
            "SDK/examples/swift_observer/Makefile",
            "SDK/examples/swift_observer/module.json",
            "Modules/DockZeroSlot/module.json",
            "Modules/WindowEnhancer/module.json",
        ):
            p = REPO_ROOT / rel
            self.assertTrue(p.is_file(), f"Missing SDK v1 artifact: {rel}")
        sdk_h = (SDK_INCLUDE / "ew_module_sdk.h").read_text(encoding="utf-8")
        for sym in (
            "EW_CAP_HOOK_WINDOW", "EW_CAP_CONFIG_IPC", "EW_ERR_FAULT_ISOLATED",
            "ew_module_enable_v1", "ew_module_disable_v1", "ew_module_configure_v1",
            "ew_module_status_v1", "ew_module_unload_v1", "ew_crash_guard_run_v1",
        ):
            self.assertIn(sym, sdk_h)
        mm = (SDK_INCLUDE / "module.modulemap").read_text(encoding="utf-8")
        self.assertIn("module MacFoundrySDK", mm)
        self.assertIn("module ExtensionWorkbenchSDK", mm)
        swift_manifest = json.loads((SWIFT_EXAMPLE_DIR / "module.json").read_text(encoding="utf-8"))
        self.assertEqual(swift_manifest["schemaVersion"], 1)
        self.assertEqual(swift_manifest["id"], "com.macfoundry.example.swift-observer")
        self.assertEqual(swift_manifest["license"], "MPL-2.0")
        for t in swift_manifest["targets"]:
            self.assertNotIn("*", t["bundleId"])
        dzs_m = json.loads((REPO_ROOT / "Modules/DockZeroSlot/module.json").read_text(encoding="utf-8"))
        self.assertEqual(dzs_m["id"], "com.macfoundry.dock-zero-slot")
        self.assertEqual(dzs_m["name"], "MacFoundry Dock Zero-Slot")
        we_m = json.loads((REPO_ROOT / "Modules/WindowEnhancer/module.json").read_text(encoding="utf-8"))
        self.assertEqual(we_m["id"], "com.macfoundry.window-enhancer")
        self.assertEqual(we_m["name"], "MacFoundry Window Enhancer")
        self.assertEqual(we_m["defaultConfig"]["titlePrefix"], "[MF] ")
    @unittest.skipUnless(sys.platform == "darwin", "macOS native arm64e/arm64 runtime test")
    def test_objc_swizzle_c_rebind_lifo_revert_and_crash_isolation_arm64e_and_arm64(self):
        for arch in ("arm64e", "arm64"):
            with self.subTest(arch=arch), tempfile.TemporaryDirectory(prefix=f"ew-hooks-{arch}-") as tmpdir:
                tmp = Path(tmpdir)
                src = tmp / "harness_hooks.m"
                bin_path = tmp / f"harness_hooks_{arch}"
                src.write_text(HOOK_HARNESS_M, encoding="utf-8")
                cc = subprocess.run([
                    "xcrun", "--sdk", "macosx", "clang", "-arch", arch,
                    "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-O2",
                    "-fobjc-arc", f"-I{SDK_INCLUDE}",
                    str(src), str(SDK_SRC / "ew_hooks.c"), str(SDK_SRC / "ew_crash_guard.c"),
                    "-framework", "Foundation", "-lobjc", "-o", str(bin_path),
                ], capture_output=True, text=True, timeout=60)
                self.assertEqual(cc.returncode, 0, cc.stdout + cc.stderr)
                sign = subprocess.run(
                    ["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(bin_path)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(sign.returncode, 0, sign.stderr)
                cs_v = subprocess.run(
                    ["/usr/bin/codesign", "--verify", "--strict", str(bin_path)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(cs_v.returncode, 0, cs_v.stdout + cs_v.stderr)
                if arch == "arm64e" and not _can_execute_arm64e():
                    continue
                run = subprocess.run([str(bin_path)], capture_output=True, text=True, timeout=15)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                rep = json.loads(run.stdout.strip().splitlines()[-1])
                self.assertTrue(rep["objcBaseUnpolluted"])
                self.assertEqual((rep["subBefore"], rep["subH1"], rep["subH2"], rep["subReverted"]), (15, 115, 230, 15))
                self.assertEqual((rep["clsBefore"], rep["clsHooked"], rep["clsReverted"]), (100, 177, 100))
                self.assertGreaterEqual(rep["cRebindHitsDuring"], 3)
                self.assertEqual(rep["cRebindHitsAfterRevert"], rep["cRebindHitsDuring"])
                self.assertEqual(rep["crashGuardRc"], -10)
                self.assertIn(rep["crashGuardSig"], (10, 11))
                self.assertEqual(rep["faultCount"], 1)
                self.assertEqual(rep["postFaultHealthy"], 42)

    @unittest.skipUnless(sys.platform == "darwin", "macOS native dlclose test")
    def test_pure_c_sdk_dylib_zero_objc_classes_clean_dlclose(self):
        with tempfile.TemporaryDirectory(prefix="ew-sdk-v1-abi-") as tmpdir:
            tmp = Path(tmpdir)
            # 1. Pure C dylib with ew_hooks.c + ew_crash_guard.c -> zero ObjC classes + dlclose=0 + RTLD_NOLOAD=NULL.
            mod_c = tmp / "pure_c_mod.c"
            mod_dylib = tmp / "libpure_c_arm64e.dylib"
            mod_c.write_text(PURE_C_SDK_MOD, encoding="utf-8")
            cc_mod = subprocess.run([
                "xcrun", "--sdk", "macosx", "clang", "-arch", "arm64e",
                "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-O2",
                "-fvisibility=hidden", f"-I{SDK_INCLUDE}", "-dynamiclib",
                str(mod_c), str(SDK_SRC / "ew_hooks.c"), str(SDK_SRC / "ew_crash_guard.c"),
                "-lobjc", "-o", str(mod_dylib),
            ], capture_output=True, text=True, timeout=60)
            self.assertEqual(cc_mod.returncode, 0, cc_mod.stdout + cc_mod.stderr)
            ot = subprocess.run(["/usr/bin/otool", "-l", str(mod_dylib)], capture_output=True, text=True, timeout=15)
            self.assertEqual(ot.returncode, 0)
            self.assertNotIn("__objc_classlist", ot.stdout)
            self.assertNotIn("__objc_data", ot.stdout)
            self.assertNotIn("__thread_vars", ot.stdout)
            cs_mod = subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(mod_dylib)], capture_output=True, text=True, timeout=15)
            self.assertEqual(cs_mod.returncode, 0, cs_mod.stderr)
            cs_mod_v = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(mod_dylib)], capture_output=True, text=True, timeout=15)
            self.assertEqual(cs_mod_v.returncode, 0, cs_mod_v.stdout + cs_mod_v.stderr)

            # 2. Live dlopen/dlclose on arm64e when enabled, else arm64.
            exec_arch = "arm64e" if _can_execute_arm64e() else "arm64"
            if exec_arch == "arm64e":
                exec_pure_c = mod_dylib
            else:
                exec_pure_c = tmp / "libpure_c_arm64.dylib"
                cc_mod64 = subprocess.run([
                    "xcrun", "--sdk", "macosx", "clang", "-arch", "arm64",
                    "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-O2",
                    "-fvisibility=hidden", f"-I{SDK_INCLUDE}", "-dynamiclib",
                    str(mod_c), str(SDK_SRC / "ew_hooks.c"), str(SDK_SRC / "ew_crash_guard.c"),
                    "-lobjc", "-o", str(exec_pure_c),
                ], capture_output=True, text=True, timeout=60)
                self.assertEqual(cc_mod64.returncode, 0, cc_mod64.stdout + cc_mod64.stderr)
                subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(exec_pure_c)], check=True)

            harness_c = tmp / "dlclose_harness.c"
            harness_bin = tmp / f"dlclose_harness_{exec_arch}"
            harness_c.write_text(DLCLOSE_HARNESS_C, encoding="utf-8")
            cc_h = subprocess.run([
                "xcrun", "--sdk", "macosx", "clang", "-arch", exec_arch,
                "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-O2",
                f"-I{SDK_INCLUDE}", str(harness_c), "-o", str(harness_bin),
            ], capture_output=True, text=True, timeout=30)
            self.assertEqual(cc_h.returncode, 0, cc_h.stdout + cc_h.stderr)
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(harness_bin)], check=True)

            r_dl = subprocess.run([str(harness_bin), "pure-c-dlclose", str(exec_pure_c)], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_dl.returncode, 0, r_dl.stdout + r_dl.stderr)
            dl_rep = json.loads(r_dl.stdout.strip())
            self.assertEqual(dl_rep["dlcloseReturn"], 0)
            self.assertFalse(dl_rep["stillResident"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS Swift ABI v1 C host test")
    def test_swift_observer_abi_v1_lifecycle(self):
        manifest = json.loads((SWIFT_EXAMPLE_DIR / "module.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="ew-swift-abi-") as tmpdir:
            tmp = Path(tmpdir)
            # Build in a clean copy so a stale local artifact cannot satisfy entryDylib.
            example = shutil.copytree(SWIFT_EXAMPLE_DIR, tmp / "swift_observer",
                                      ignore=shutil.ignore_patterns("build"))
            exec_arch = "arm64e" if _can_execute_arm64e() else "arm64"
            for arch in ("arm64e", "arm64"):
                flags = [] if arch == "arm64e" else ["ARCH=arm64"]
                build = subprocess.run([
                    "make", "-C", str(example), f"SDK_INCLUDE={SDK_INCLUDE}", *flags, "verify",
                ], capture_output=True, text=True, timeout=90)
                self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
                dylib = (example / manifest["entryDylib"] if arch == "arm64e" else
                         example / "build/libew_swift_observer_arm64.dylib")
                self.assertTrue(dylib.is_file(), dylib)
                self.assertEqual(subprocess.check_output(["/usr/bin/lipo", "-archs", str(dylib)], text=True).strip(), arch)
                sections = subprocess.check_output(["/usr/bin/otool", "-l", str(dylib)], text=True)
                self.assertNotIn("__objc_classlist", sections)
                if arch == exec_arch:
                    break

            src = tmp / "swift_host.c"
            host = tmp / "swift_host"
            src.write_text(SWIFT_ABI_HARNESS_C, encoding="utf-8")
            subprocess.run([
                "xcrun", "--sdk", "macosx", "clang", "-arch", exec_arch,
                "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-O2",
                f"-I{SDK_INCLUDE}", str(src), "-o", str(host),
            ], check=True, timeout=30)
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(host)],
                           check=True, timeout=15)
            challenge = "swift-" + secrets.token_hex(12)
            boot, hot = '{"note":"boot"}', '{"note":"hot update"}'
            run = subprocess.run([str(host), str(dylib), challenge, boot, hot],
                                 capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            first, second = map(json.loads, run.stdout.splitlines())
            self.assertEqual(first["pid"], second["pid"])
            self.assertCountEqual(manifest["capabilities"], ["observe", "config_ipc"])
            for report in (first, second):
                self.assertEqual(report["abiVersion"], manifest["abiVersion"])
                self.assertEqual(report["moduleId"], manifest["id"])
                self.assertEqual(report["version"], manifest["version"])
                self.assertEqual(report["license"], manifest["license"])
                self.assertEqual([report["target"]], [t["bundleId"] for t in manifest["targets"]])
                probe = report["probe"]
                self.assertEqual(probe["challenge"], challenge)
                self.assertEqual(probe["language"], "swift")
                self.assertEqual(probe["moduleId"], manifest["id"])
                self.assertEqual(probe["modulePid"], report["pid"])
                self.assertTrue(probe["initialized"] and probe["enabled"])
                for step, state, size in (
                    ("before", "uninitialized", 0), ("enabled", "enabled", len(boot)),
                    ("configured", "enabled", len(hot)), ("disabled", "disabled", len(hot)),
                    ("unloaded", "uninitialized", 0), ("reinitialized", "enabled", 0),
                    ("shutdown", "uninitialized", 0),
                ):
                    self.assertEqual(report[step]["state"], state, step)
                    metrics = report[step]["metrics"]
                    self.assertEqual(metrics["configBytes"], size, step)
                    target = "" if state == "uninitialized" else report["target"]
                    self.assertEqual(metrics["boundTarget"], target, step)
                before = report["before"]["metrics"]
                for step, counter, delta in (
                    ("enabled", "initCount", 1), ("enabled", "enableCount", 1),
                    ("configured", "configureCount", 1), ("disabled", "disableCount", 1),
                    ("unloaded", "disableCount", 2), ("unloaded", "unloadCount", 1),
                    ("shutdown", "unloadCount", 2),
                ):
                    self.assertEqual(report[step]["metrics"][counter], before[counter] + delta, step)


if __name__ == "__main__":
    unittest.main()
