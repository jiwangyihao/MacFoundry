# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Menufela admission, configuration and nonactivating AppKit lifecycle."""
from itertools import product
from pathlib import Path
import platform
import plistlib
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Runtime"), str(ROOT)]
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config
from Tests.test_sdk_v1_hooks import _can_execute_arm64e

MODULE = ROOT / "Modules/Menufela"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
MODES = ("default", "autoHide", "hide")
DEFAULTS = {"menuBarMode": "autoHide", "dockMode": "autoHide", "onlyWhenActive": True}


class MenufelaTests(unittest.TestCase):
    def test_package_and_target_allowlist(self):
        module = load_manifest_file(MODULE / "module.json")
        self.assertEqual(module["id"], "com.macfoundry.menufela")
        self.assertEqual(module["entryDylib"], "libMenufela.dylib")
        self.assertEqual(module["abiVersion"], 1)
        self.assertEqual(module["license"], "MPL-2.0")
        self.assertEqual(module["author"], "MacFoundry")
        self.assertEqual(module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(module["targets"], [{"bundleId": target, "minOsVersion": "14.0"}
                              for target in ("com.apple.TextEdit", "com.apple.Preview", HOST)])
        self.assertEqual(module["defaultConfig"], DEFAULTS)
        schema = module["configSchema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"].keys(), DEFAULTS.keys())
        self.assertEqual(validate_config({}, schema), DEFAULTS)

    def test_modes_and_partial_updates(self):
        schema = load_manifest_file(MODULE / "module.json")["configSchema"]
        for key in ("menuBarMode", "dockMode"):
            self.assertCountEqual(schema["properties"][key]["enum"], MODES)
        for menu, dock, active in product(MODES, MODES, (False, True)):
            with self.subTest(menu=menu, dock=dock, active=active):
                current = validate_config({"menuBarMode": menu, "onlyWhenActive": active}, schema)
                self.assertEqual(validate_config({"dockMode": dock}, schema, current),
                                 {"menuBarMode": menu, "dockMode": dock, "onlyWhenActive": active})

    def test_invalid_configuration(self):
        schema = load_manifest_file(MODULE / "module.json")["configSchema"]
        invalid = [None, [], "hide", {"extra": False}]
        invalid.extend({key: value} for key in ("menuBarMode", "dockMode")
                       for value in ("", "auto", "Hide", "autoHide ", 0, False, None, [], {}))
        invalid.extend({"onlyWhenActive": value} for value in (0, 1, "true", None, [], {}))
        for patch in invalid:
            with self.subTest(patch=patch), self.assertRaises(ManifestValidationError):
                validate_config(patch, schema)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_presentation_lifecycle(self):
        with tempfile.TemporaryDirectory(prefix="menufela-") as tmp:
            root = Path(tmp)
            subprocess.run(["make", "-C", MODULE, f"OUT_DIR={root}"], check=True)
            image = root / "libMenufela.dylib"
            arches = ("arm64", "arm64e")
            self.assertCountEqual(subprocess.check_output(["lipo", "-archs", image], text=True).split(), arches)
            subprocess.run(["codesign", "--verify", "--strict", "--all-architectures", image], check=True)
            source = root / "Host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in arches:
                with self.subTest(arch=arch):
                    # Force dyld to exercise the verified slice, even on arm64e-capable machines.
                    thin = root / f"libMenufela-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    self.assertEqual(subprocess.check_output(["lipo", "-archs", thin], text=True).split(), [arch])
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    bundle = root / f"MenufelaHost-{arch}.app"
                    exe = bundle / "Contents/MacOS/MenufelaHost"
                    exe.parent.mkdir(parents=True)
                    (bundle / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleExecutable": exe.name, "CFBundleIdentifier": HOST,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                                    "-fobjc-arc", "-fblocks", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include",
                                    "-I", ROOT / "Modules/NoShadows", source, "-framework", "AppKit", "-o", exe], check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", bundle], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", bundle], check=True)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("arm64e built and verified; host disallows arm64e execution")
                    subprocess.run([exe, thin, arch], check=True, timeout=20)


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>
#define MODULE_ID "com.macfoundry.ecosystem.batch2-fixture"
#include "CooperativeHooks.h"
#include "ScalarOwnership.h"

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)
#define EXPECT(bits) CHECK(NSApp.presentationOptions == (bits))

typedef NSApplicationPresentationOptions Options;
typedef void (*Setter)(NSApplication *, SEL, Options);
static const Options autoMenu = NSApplicationPresentationAutoHideMenuBar, hideMenu = NSApplicationPresentationHideMenuBar;
static const Options autoDock = NSApplicationPresentationAutoHideDock, hideDock = NSApplicationPresentationHideDock;
// Never rely on any of these flags being valid without a Dock option.
static const Options marker = NSApplicationPresentationDisableAppleMenu | NSApplicationPresentationDisableHideApplication |
                              NSApplicationPresentationDisableMenuBarTransparency;
static Options received;
static BOOL resignNext, throwNext;

static void activation(BOOL active) {
    [NSNotificationCenter.defaultCenter postNotificationName:active ? NSApplicationDidBecomeActiveNotification :
        NSApplicationDidResignActiveNotification object:NSApp];
}

// The concrete implementation sits between the instance class and NSApplication.
// It can skip a same-value write, throw, or deliver a nested activation change.
@interface Presenter : NSApplication
@end
@implementation Presenter
- (void)setPresentationOptions:(Options)options {
    received = options;
    if (throwNext) {
        throwNext = NO;
        [NSException raise:@"HostSetterFailure" format:@"Host rejected this write"];
    }
    if (self.presentationOptions == options) return;
    [super setPresentationOptions:options];
    if (resignNext) {
        resignNext = NO;
        activation(NO);
    }
}
@end
@interface FixtureApp : Presenter
@end
@implementation FixtureApp
@end

static IMP peerPrevious, displaced;
static void peerSetter(NSApplication *app, SEL cmd, Options requested) {
    Options value = mfBeginRequest(app, @selector(presentationOptions), requested);
    @try { ((Setter)peerPrevious)(app, cmd, value); }
    @finally { mfEndRequest(app, @selector(presentationOptions)); }
}
static void externalSetter(NSApplication *app, SEL cmd, Options requested) {
    ((Setter)displaced)(app, cmd, requested);
}

static NSDictionary *json(const char *bytes) {
    NSData *data = [NSData dataWithBytes:bytes length:strlen(bytes)];
    NSDictionary *result = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CHECK([result isKindOfClass:NSDictionary.class]);
    return result;
}

static NSDictionary *snapshot(__typeof__(&ew_module_status_v1) status) {
    char buffer[4096];
    CHECK(status(buffer, sizeof(buffer)) == EW_OK);
    return json(buffer);
}

static void checkError(__typeof__(&ew_module_status_v1) status, NSUInteger activeHooks) {
    NSDictionary *report = snapshot(status);
    CHECK([report[@"state"] isEqualToString:@"error"] && [report[@"lastError"] intValue] == EW_ERR_RUNTIME);
    CHECK([report[@"activeHooks"] unsignedIntegerValue] == activeHooks);
}

static void rejectHostWrite(Options value) {
    Options before = NSApp.presentationOptions;
    throwNext = YES;
    @try { NSApp.presentationOptions = value; CHECK(0); }
    @catch (NSException *exception) { CHECK([exception.name isEqualToString:@"HostSetterFailure"]); }
    CHECK(!throwNext && received == value);
    EXPECT(before);
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 3);
        [FixtureApp sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        CHECK(!NSApp.isActive && [NSApp isKindOfClass:FixtureApp.class]);
        // No windows, launch services, or desktop activation. Only this app's
        // presentationOptions are written, through the real AppKit setter.
        SEL setter = @selector(setPresentationOptions:);
        Method method = class_getInstanceMethod(Presenter.class, setter);
        Method base = class_getInstanceMethod(NSApplication.class, setter);
        IMP original = method_getImplementation(method), baseOriginal = method_getImplementation(base);
        Options baseline = NSApp.presentationOptions;
        // Without a full-screen window AppKit may leave the preceding options
        // in place. Replay the same starting state and write order without hooks.
        Options toolbar = NSApplicationPresentationFullScreen | NSApplicationPresentationAutoHideToolbar;
        Options hostToolbar = toolbar | autoMenu | autoDock, forcedToolbar = toolbar | autoMenu | hideDock;
        NSApp.presentationOptions = hideMenu | hideDock;
        EXPECT(hideMenu | hideDock);
        NSApp.presentationOptions = forcedToolbar;
        Options nativeForced = NSApp.presentationOptions;
        NSApp.presentationOptions = hostToolbar;
        Options nativeHost = NSApp.presentationOptions;
        printf("%s: unhooked toolbar request/readback: %#lx/%#lx, %#lx/%#lx\n", argv[2],
               (unsigned long)forcedToolbar, (unsigned long)nativeForced,
               (unsigned long)hostToolbar, (unsigned long)nativeHost);
        NSApp.presentationOptions = marker | hideDock;
        void *image = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        LOAD(descriptor); LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable);
        LOAD(status); LOAD(probe); LOAD(unload); LOAD(shutdown);
        const ew_module_manifest_v1_t *desc = descriptor();
        uint64_t caps = EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC;
        CHECK(desc && desc->abi_version == 1 && desc->capabilities == caps);
        CHECK(!strcmp(desc->module_id, "com.macfoundry.menufela") && !strcmp(desc->license_spdx, "MPL-2.0"));
        char proof[4096];
        CHECK(probe("menufela-host", proof, sizeof(proof)) == EW_OK);
        CHECK([json(proof)[@"architecture"] isEqualToString:@(argv[2])]);
        CHECK([json(proof)[@"challenge"] isEqualToString:@"menufela-host"]);
        CHECK(enable(NULL) == EW_ERR_NOT_INITIALIZED);
        ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
                                    "com.apple.dock", argv[0], caps};
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = "com.apple.Preview";
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
        ctx.granted_capabilities &= ~EW_CAP_HOOK_WINDOW;
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.granted_capabilities = caps;
        CHECK(init(&ctx) == EW_OK && init(&ctx) == EW_ERR_ALREADY_INITIALIZED);
        CHECK(enable("{\"onlyWhenActive\":1}") == EW_ERR_INVALID_ARG);
        CHECK(status(proof, 1) == EW_ERR_BUFFER_TOO_SMALL);

        // Refuse a broken existing chain without committing enable's config.
        CHECK(hookClass(Presenter.class, setter, (IMP)peerSetter, &peerPrevious) == EW_OK);
        displaced = method_setImplementation(method, (IMP)externalSetter);
        CHECK(enable("{\"onlyWhenActive\":false}") == EW_ERR_RUNTIME);
        checkError(status, 0);
        CHECK([snapshot(status)[@"configuration"][@"onlyWhenActive"] boolValue]);
        CHECK(method_setImplementation(method, displaced) == (IMP)externalSetter);
        // A setter exception must not escape enable or leave a claim, hook or observer.
        throwNext = YES;
        CHECK(enable("{\"onlyWhenActive\":false}") == EW_ERR_RUNTIME);
        checkError(status, 0);
        CHECK(!throwNext && method_getImplementation(method) == (IMP)peerSetter);
        CHECK(!objc_getAssociatedObject(NSApp, mfScalarKey(@selector(presentationOptions))));
        activation(YES);
        EXPECT(marker | hideDock);
        CHECK(enable(NULL) == EW_OK && enable(NULL) == EW_ERR_ALREADY_ENABLED);
        CHECK(method_getImplementation(method) != (IMP)peerSetter && method_getImplementation(base) == baseOriginal);
        EXPECT(marker | hideDock);
        throwNext = YES;
        activation(YES);
        checkError(status, 1);
        EXPECT(marker | hideDock);
        activation(YES);
        CHECK([snapshot(status)[@"lastError"] intValue] == EW_OK);
        EXPECT(marker | autoMenu | autoDock);
        // A new preference equal to the forced value must replace the old one.
        NSApp.presentationOptions = marker | autoMenu | autoDock;
        activation(NO);
        EXPECT(marker | autoMenu | autoDock);
        NSApp.presentationOptions = hideMenu | hideDock;
        activation(YES);
        EXPECT(autoMenu | autoDock);
        NSApp.presentationOptions = marker | autoDock;
        EXPECT(marker | autoMenu | autoDock);
        activation(NO);
        EXPECT(marker | autoDock);
        resignNext = YES;
        activation(YES);
        CHECK(!resignNext && ![snapshot(status)[@"metrics"][@"applied"] boolValue]);
        EXPECT(marker | autoDock);
        CHECK(configure("{\"onlyWhenActive\":false}") == EW_OK);
        activation(NO);
        NSApp.presentationOptions = NSApplicationPresentationDefault;
        EXPECT(autoMenu | autoDock);
        throwNext = YES;
        CHECK(configure("{\"dockMode\":\"hide\"}") == EW_ERR_RUNTIME);
        checkError(status, 1);
        CHECK([snapshot(status)[@"configuration"][@"dockMode"] isEqualToString:@"autoHide"]);
        EXPECT(autoMenu | autoDock);
        NSApp.presentationOptions = marker | hideDock;
        EXPECT(marker | autoMenu | autoDock);
        NSApp.presentationOptions = NSApplicationPresentationDefault;

        NSString *modes[] = {@"default", @"autoHide", @"hide"};
        Options expected[3][3] = {
            {0, autoDock, hideDock},
            {autoMenu | autoDock, autoMenu | autoDock, autoMenu | hideDock},
            {hideMenu | hideDock, hideMenu | hideDock, hideMenu | hideDock},
        };
        for (int m = 0; m < 3; ++m) for (int d = 0; d < 3; ++d) {
            NSString *patch = [NSString stringWithFormat:@"{\"menuBarMode\":\"%@\",\"dockMode\":\"%@\"}", modes[m], modes[d]];
            CHECK(configure(patch.UTF8String) == EW_OK);
            EXPECT(expected[m][d]);
            CHECK([snapshot(status)[@"configuration"][@"dockMode"] isEqualToString:modes[d]]);
        }
        NSDictionary *before = snapshot(status)[@"configuration"];
        for (NSString *bad in @[@"[]", @"{", @"{\"menuBarMode\":null}", @"{\"menuBarMode\":\"auto\"}",
                 @"{\"dockMode\":true}", @"{\"dockMode\":\"Hide\"}", @"{\"onlyWhenActive\":0}",
                 @"{\"onlyWhenActive\":\"false\"}", @"{\"menuBarMode\":\"default\",\"extra\":1}"]) {
            CHECK(configure(bad.UTF8String) == EW_ERR_INVALID_ARG);
            CHECK([snapshot(status)[@"configuration"] isEqualToDictionary:before]);
            EXPECT(hideMenu | hideDock);
        }

        // FullScreen and AutoHideToolbar are host-owned. The latter mandates
        // AutoHideMenuBar, even when the user selected a hidden menu bar.
        NSApp.presentationOptions = hostToolbar;
        CHECK(received == forcedToolbar);
        EXPECT(nativeForced);
        rejectHostWrite(NSApplicationPresentationAutoHideToolbar | autoMenu | autoDock);
        EXPECT(nativeForced);
        CHECK(configure("{\"menuBarMode\":\"default\",\"dockMode\":\"default\"}") == EW_OK);
        CHECK(received == hostToolbar);
        EXPECT(nativeHost);
        NSApp.presentationOptions = marker | hideDock;
        CHECK(configure("{\"menuBarMode\":\"autoHide\"}") == EW_OK);
        EXPECT(marker | autoMenu | hideDock);
        CHECK(configure("{\"menuBarMode\":\"default\",\"dockMode\":\"autoHide\"}") == EW_OK);
        // The host pair is valid. Our auto-hiding Dock alone would break it.
        NSApp.presentationOptions = hideMenu | hideDock;
        EXPECT(hideMenu | hideDock);
        rejectHostWrite(hideMenu | autoDock);
        rejectHostWrite(hideMenu | autoMenu | hideDock | autoDock);
        rejectHostWrite(autoMenu);
        CHECK(configure("{\"dockMode\":\"default\"}") == EW_OK);
        EXPECT(hideMenu | hideDock);

        // Both owners must see a legal union even if a lower hook recomputes it.
        CHECK(configure("{\"menuBarMode\":\"autoHide\",\"dockMode\":\"autoHide\"}") == EW_OK);
        NSApp.presentationOptions = marker | autoDock;
        mfClaimBits(NSApp, @selector(presentationOptions), setter, autoMenu | hideMenu | autoDock | hideDock,
                    hideMenu | hideDock);
        EXPECT(marker | hideMenu | hideDock);
        mfReleaseClaims();
        EXPECT(marker | autoMenu | autoDock);
        throwNext = YES;
        @try { NSApp.presentationOptions = hideDock; CHECK(0); }
        @catch (NSException *exception) { CHECK([exception.name isEqualToString:@"HostSetterFailure"]); }
        NSApp.presentationOptions = marker | hideMenu | hideDock;
        EXPECT(marker | autoMenu | autoDock);

        // No partial reconfiguration or detach while an unknown IMP owns the top.
        displaced = method_setImplementation(method, (IMP)externalSetter);
        activation(YES);
        checkError(status, 1);
        CHECK(configure("{\"dockMode\":\"hide\"}") == EW_ERR_RUNTIME);
        CHECK(disable() == EW_ERR_RUNTIME && unload() == EW_ERR_RUNTIME);
        checkError(status, 1);
        CHECK([snapshot(status)[@"configuration"][@"dockMode"] isEqualToString:@"autoHide"]);
        EXPECT(marker | autoMenu | autoDock);
        CHECK(method_setImplementation(method, displaced) == (IMP)externalSetter);
        throwNext = YES;
        CHECK(disable() == EW_ERR_RUNTIME);
        checkError(status, 1);
        EXPECT(marker | autoMenu | autoDock);
        NSApp.presentationOptions = marker | hideDock;
        EXPECT(marker | autoMenu | autoDock);
        CHECK(disable() == EW_OK);
        EXPECT(marker | hideDock);
        CHECK([snapshot(status)[@"lastError"] intValue] == EW_OK);
        CHECK(method_getImplementation(method) == (IMP)peerSetter && canRevertHooks() == EW_OK);
        revertHooks();
        CHECK(method_getImplementation(method) == original);

        // Unload from below a newer cooperative hook, without a prior disable.
        CHECK(configure("{\"menuBarMode\":\"hide\",\"dockMode\":\"default\"}") == EW_OK);
        NSApp.presentationOptions = NSApplicationPresentationDefault;
        EXPECT(NSApplicationPresentationDefault);
        CHECK(enable(NULL) == EW_OK);
        EXPECT(hideMenu | hideDock);
        CHECK(hookClass(Presenter.class, setter, (IMP)peerSetter, &peerPrevious) == EW_OK);
        NSApp.presentationOptions = autoDock;
        EXPECT(hideMenu | hideDock);
        throwNext = YES;
        CHECK(unload() == EW_ERR_RUNTIME);
        checkError(status, 1);
        CHECK(peerPrevious != original);
        EXPECT(hideMenu | hideDock);
        CHECK(unload() == EW_OK);
        EXPECT(autoDock);
        CHECK(peerPrevious == original && canRevertHooks() == EW_OK);
        CHECK([snapshot(status)[@"state"] isEqualToString:@"uninitialized"]);
        CHECK(shutdown() == EW_OK && dlclose(image) == 0);
        CHECK(!dlopen(argv[1], RTLD_NOLOAD | RTLD_NOW));
        activation(YES);
        NSApp.presentationOptions = marker | autoDock;
        activation(NO);
        EXPECT(marker | autoDock);
        revertHooks();
        CHECK(method_getImplementation(method) == original && method_getImplementation(base) == baseOriginal);
        NSApp.presentationOptions = baseline;
        printf("Menufela %s: stillResident=false\n", argv[2]);
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
