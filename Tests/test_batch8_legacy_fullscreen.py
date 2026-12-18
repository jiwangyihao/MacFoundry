# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Legacy Full Screen manifest and nonactivating AppKit lifecycle."""
from itertools import product
import json
import os
from pathlib import Path
import platform
import plistlib
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Runtime"))
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config

MODULE = ROOT / "Modules/LegacyFullScreen"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = dict(activeByDefault=False, coverMenuBar=True, hideMenuBar=True, hideDock=True,
                menuTitle="Legacy Full Screen")
FLAGS = ("activeByDefault", "coverMenuBar", "hideMenuBar", "hideDock")
INVALID = [None, [], True, "", {"extra": True}, {"activeByDefault": True, "coverMenubar": False}]
INVALID.extend({key: value} for key in FLAGS for value in (0, 1, 0.0, "false", None, [], {}))
INVALID.extend({"menuTitle": value} for value in ("", "x" * 81, True, 4, None, [], {}))


class LegacyFullScreenTests(unittest.TestCase):
    def test_admission_and_defaults(self):
        module = load_manifest_file(MODULE / "module.json")
        self.assertEqual(module["id"], "com.macfoundry.legacy-fullscreen")
        self.assertEqual(module["entryDylib"], "libLegacyFullScreen.dylib")
        self.assertEqual(module["abiVersion"], 1)
        self.assertEqual(module["license"], "MPL-2.0")
        self.assertEqual(module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(module["targets"], [{"bundleId": bundle, "minOsVersion": "14.0"}
                              for bundle in ("com.apple.TextEdit", "com.apple.Preview", "com.apple.Terminal", HOST)])
        schema = module["configSchema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"].keys(), DEFAULTS.keys())
        self.assertEqual(module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, schema), DEFAULTS)

    def test_incremental_configuration(self):
        schema = load_manifest_file(MODULE / "module.json")["configSchema"]
        for values in product((True, False), repeat=len(FLAGS)):
            with self.subTest(values=values):
                current = validate_config({"menuTitle": "切换全屏"}, schema)
                for key, value in zip(FLAGS, values):
                    current = validate_config({key: value}, schema, current)
                self.assertEqual(current, dict(zip(FLAGS, values), menuTitle="切换全屏"))
                title = "\U00020000" * 80
                self.assertEqual(validate_config({"menuTitle": title}, schema, current), dict(current, menuTitle=title))

    def test_reject_invalid_patches(self):
        schema = load_manifest_file(MODULE / "module.json")["configSchema"]
        for patch in INVALID:
            with self.subTest(patch=patch), self.assertRaises(ManifestValidationError):
                validate_config(patch, schema, DEFAULTS)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_offscreen_lifecycle(self):
        with tempfile.TemporaryDirectory(prefix="legacy-fullscreen-") as tmp:
            root = Path(tmp)
            subprocess.run(["make", "-C", MODULE, f"OUT_DIR={root}"], check=True)
            image = root / "libLegacyFullScreen.dylib"
            arches = ("arm64", "arm64e")
            self.assertCountEqual(subprocess.check_output(["lipo", "-archs", image], text=True).split(), arches)
            subprocess.run(["codesign", "--verify", "--strict", "--all-architectures", image], check=True)
            source = root / "Host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            invalid = root / "invalid.json"
            invalid.write_text(json.dumps(["{", ""] + [json.dumps(x) for x in INVALID]), encoding="utf-8")
            for arch in arches:
                with self.subTest(arch=arch):
                    thin = root / f"libLegacyFullScreen-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    self.assertEqual(subprocess.check_output(["lipo", "-archs", thin], text=True).split(), [arch])
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    bundle = root / f"LegacyHost-{arch}.app"
                    exe = bundle / "Contents/MacOS/LegacyHost"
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
                    subprocess.run([exe, thin, arch, invalid], check=True, timeout=25,
                                   env=dict(os.environ, MF_NO_ACTIVATE="1"))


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

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Host.m:%d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) api_##fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(api_##fn)

typedef NSApplicationPresentationOptions Presentation;
static const Presentation hidden = NSApplicationPresentationHideMenuBar | NSApplicationPresentationHideDock;
static const Presentation automatic = NSApplicationPresentationAutoHideMenuBar | NSApplicationPresentationAutoHideDock;
static IMP peerPrevious, displaced;
static BOOL rejectNext;

@interface LegacyHost : NSApplication
@end
@implementation LegacyHost
- (void)setPresentationOptions:(Presentation)options {
    if (rejectNext) {
        rejectNext = NO;
        [NSException raise:@"HostRejected" format:@"Presentation write rejected"];
    }
    if (options != self.presentationOptions) [super setPresentationOptions:options];
}
@end

static void peerSetter(NSApplication *app, SEL cmd, Presentation request) {
    Presentation value = mfBeginRequest(app, @selector(presentationOptions), request);
    @try { ((void (*)(id, SEL, Presentation))peerPrevious)(app, cmd, value); }
    @finally { mfEndRequest(app, @selector(presentationOptions)); }
}

static void externalSetter(NSApplication *app, SEL cmd, Presentation request) {
    ((void (*)(id, SEL, Presentation))displaced)(app, cmd, request);
}

static NSDictionary *decode(const char *bytes) {
    NSData *data = [NSData dataWithBytes:bytes length:strlen(bytes)];
    NSDictionary *result = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CHECK([result isKindOfClass:NSDictionary.class]);
    return result;
}

static NSDictionary *snapshot(__typeof__(&ew_module_status_v1) statusFn) {
    char buffer[4096];
    CHECK(statusFn(buffer, sizeof(buffer)) == EW_OK);
    return decode(buffer);
}

static void event(NSNotificationName name, id sender) {
    [NSNotificationCenter.defaultCenter postNotificationName:name object:sender];
    CHECK(!NSApp.isActive);
}

static void toggle(NSMenuItem *item) {
    CHECK(item.enabled && item.target && item.action);
    CHECK([NSApp sendAction:item.action to:item.target from:item]);
}

typedef struct {
    NSRect frame;
    NSWindowStyleMask style;
    NSWindowLevel level;
    NSWindowCollectionBehavior behavior;
} Geometry;

static Geometry geometry(NSWindow *window) {
    return (Geometry){window.frame, window.styleMask, window.level, window.collectionBehavior};
}

static void offscreen(NSWindow *window) {
    CHECK(!NSApp.isActive && !window.visible && window.alphaValue == 0 && window.ignoresMouseEvents);
}

static NSWindow *document(Class cls, NSWindowStyleMask style, NSScreen *screen, CGFloat offset) {
    NSRect area = screen.visibleFrame;
    NSRect frame = NSMakeRect(NSMinX(area) + offset, NSMinY(area) + offset + 11, 421, 263);
    NSWindow *window = [[cls alloc] initWithContentRect:frame styleMask:style backing:NSBackingStoreBuffered defer:NO];
    window.alphaValue = 0;
    window.ignoresMouseEvents = YES;
    window.animationBehavior = NSWindowAnimationBehaviorNone;
    window.releasedWhenClosed = NO;
    [window setFrame:frame display:NO];
    offscreen(window);
    return window;
}

static void expectFrame(NSWindow *window, NSRect frame) {
    offscreen(window);
    if (!NSEqualRects(window.frame, frame))
        fprintf(stderr, "actual=%s expected=%s style=%#lx level=%ld behavior=%#lx\n", NSStringFromRect(window.frame).UTF8String,
                NSStringFromRect(frame).UTF8String, (unsigned long)window.styleMask, (long)window.level,
                (unsigned long)window.collectionBehavior);
    CHECK(NSEqualRects(window.frame, frame));
}

static void checkBorderless(NSWindow *window, NSRect frame) {
    expectFrame(window, frame);
    CHECK(!(window.styleMask & (NSWindowStyleMaskTitled | NSWindowStyleMaskFullScreen)));
    CHECK(window.styleMask & NSWindowStyleMaskFullSizeContentView);
    CHECK(window.collectionBehavior & NSWindowCollectionBehaviorFullScreenNone);
    CHECK(!(window.collectionBehavior & (NSWindowCollectionBehaviorFullScreenPrimary | NSWindowCollectionBehaviorFullScreenAuxiliary)));
}

static void covered(NSWindow *window, NSRect frame) {
    checkBorderless(window, frame);
    CHECK(window.level == NSFloatingWindowLevel);
}

static void checkVisibleArea(NSWindow *window, const char *phase) {
    NSScreen *screen = window.screen;
    CHECK(screen && [screen isEqual:NSScreen.screens.firstObject]);
    printf("%s: window=%s visibleFrame=%s level=%ld presentation=%#lx\n", phase, NSStringFromRect(window.frame).UTF8String,
           NSStringFromRect(screen.visibleFrame).UTF8String, (long)window.level, (unsigned long)NSApp.presentationOptions);
    checkBorderless(window, screen.visibleFrame);
    CHECK(window.level == NSNormalWindowLevel);
    CHECK(!objc_getAssociatedObject(window, mfScalarKey(@selector(level))));
}

static void restored(NSWindow *window, Geometry expected) {
    expectFrame(window, expected.frame);
    CHECK(window.styleMask == expected.style);
    CHECK(window.level == expected.level);
    CHECK(window.collectionBehavior == expected.behavior);
    CHECK(!objc_getAssociatedObject(window, mfScalarKey(@selector(styleMask))));
    CHECK(!objc_getAssociatedObject(window, mfScalarKey(@selector(level))));
    CHECK(!objc_getAssociatedObject(window, mfScalarKey(@selector(collectionBehavior))));
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 4 && getenv("MF_NO_ACTIVATE") && !strcmp(getenv("MF_NO_ACTIVATE"), "1"));
        CHECK([[NSBundle.mainBundle objectForInfoDictionaryKey:@"LSUIElement"] boolValue]);
        [LegacyHost sharedApplication];
        CHECK([NSApp isKindOfClass:LegacyHost.class] && !NSApp.isActive);
        CHECK(NSApp.activationPolicy == NSApplicationActivationPolicyAccessory);
        Presentation baseline = NSApp.presentationOptions;
        NSApp.presentationOptions = NSApplicationPresentationDefault;
        SEL presentationSetter = @selector(setPresentationOptions:);
        Method method = class_getInstanceMethod(LegacyHost.class, presentationSetter);
        IMP original = method_getImplementation(method);
        Method frameMethod = class_getInstanceMethod(NSWindow.class, @selector(setFrame:display:));
        IMP originalFrame = method_getImplementation(frameMethod);
        Method styleMethod = class_getInstanceMethod(NSWindow.class, @selector(setStyleMask:));
        IMP originalStyle = method_getImplementation(styleMethod);
        NSMenu *menu = [[NSMenu alloc] initWithTitle:@"Window"];
        NSMenuItem *existing = [menu addItemWithTitle:@"Host Command" action:NULL keyEquivalent:@""];
        existing.state = NSControlStateValueOn;
        NSApp.windowsMenu = menu;
        CHECK(NSApp.windowsMenu == menu);
        NSWindowStyleMask standard = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
            NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable;
        NSScreen *display = NSScreen.screens.firstObject;
        CHECK(display);
        NSWindow *first = document(NSWindow.class, standard, display, 57);
        first.collectionBehavior = NSWindowCollectionBehaviorFullScreenPrimary;
        Geometry initial = geometry(first);
        printf("%s: LSUIElement=YES active=false alphaValue=0 ignoresMouseEvents=YES screens=%lu\n",
               argv[2], (unsigned long)NSScreen.screens.count);
        void *image = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        LOAD(descriptor); LOAD(probe); LOAD(init); LOAD(configure); LOAD(enable);
        LOAD(status); LOAD(disable); LOAD(unload); LOAD(shutdown);
        uint64_t caps = EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC;
        const ew_module_manifest_v1_t *desc = api_descriptor();
        CHECK(desc && !strcmp(desc->module_id, "com.macfoundry.legacy-fullscreen"));
        CHECK(desc->abi_version == 1 && desc->capabilities == caps);
        char proof[4096];
        CHECK(api_probe("legacy-host", proof, sizeof(proof)) == EW_OK);
        CHECK([decode(proof)[@"architecture"] isEqualToString:@(argv[2])]);
        CHECK([decode(proof)[@"challenge"] isEqualToString:@"legacy-host"]);
        CHECK(api_enable(NULL) == EW_ERR_NOT_INITIALIZED);
        ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
                                    "com.apple.dock", argv[0], caps};
        CHECK(api_init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = "com.apple.Preview";
        CHECK(api_init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = MODULE_ID;
        ctx.granted_capabilities &= ~EW_CAP_HOOK_WINDOW;
        CHECK(api_init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.granted_capabilities = caps;
        CHECK(api_init(&ctx) == EW_OK && api_init(&ctx) == EW_ERR_ALREADY_INITIALIZED);
        CHECK(api_status(proof, 1) == EW_ERR_BUFFER_TOO_SMALL);
        CHECK(api_enable("{\"activeByDefault\":1}") == EW_ERR_INVALID_ARG);
        CHECK(api_configure(NULL) == EW_ERR_INVALID_ARG);
        CHECK(hookClass(LegacyHost.class, presentationSetter, (IMP)peerSetter, &peerPrevious) == EW_OK);
        CHECK(api_enable(NULL) == EW_OK && api_enable(NULL) == EW_ERR_ALREADY_ENABLED);
        NSMenuItem *item = [menu itemWithTitle:@"Legacy Full Screen"];
        CHECK(item && [item.identifier isEqualToString:@"com.macfoundry.legacy-fullscreen"]);
        event(NSApplicationDidBecomeActiveNotification, NSApp);
        event(NSWindowDidBecomeKeyNotification, first);
        CHECK(item.state == NSControlStateValueOff);
        restored(first, initial);
        toggle(item);
        CHECK(item.state == NSControlStateValueOn);
        covered(first, display.frame);
        CHECK(NSApp.presentationOptions == hidden);
        NSDictionary *prior = snapshot(api_status)[@"configuration"];
        NSData *data = [NSData dataWithContentsOfFile:@(argv[3])];
        NSArray *invalid = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        CHECK(invalid.count > 0);
        for (NSString *bad in invalid) {
            CHECK(api_configure(bad.UTF8String) == EW_ERR_INVALID_ARG);
            CHECK([snapshot(api_status)[@"configuration"] isEqualToDictionary:prior]);
            covered(first, display.frame);
        }
        NSString *longTitle = [@"" stringByPaddingToLength:160 withString:@"\U00020000" startingAtIndex:0];
        NSString *patch = [NSString stringWithFormat:@"{\"menuTitle\":\"%@\"}", longTitle];
        CHECK(api_configure(patch.UTF8String) == EW_OK && [item.title isEqualToString:longTitle]);
        // An auxiliary key window does not displace the front document. Test
        // application-wide presentation even on hosts with just one display.
        NSWindow *panel = document(NSPanel.class, standard, display, 41);
        Geometry panelInitial = geometry(panel);
        event(NSWindowDidBecomeKeyNotification, panel);
        CHECK(!item.enabled && NSApp.presentationOptions == hidden);
        covered(first, display.frame);
        restored(panel, panelInitial);
        CHECK(api_configure("{\"coverMenuBar\":false,\"menuTitle\":\"切换全屏\"}") == EW_OK);
        CHECK(api_configure("{}") == EW_OK && [item.title isEqualToString:@"切换全屏"]);
        checkVisibleArea(first, "visible area after configuration");
        CHECK(NSApp.presentationOptions == hidden);
        event(NSWindowDidResignKeyNotification, panel);
        [panel close];
        CHECK(NSApp.presentationOptions == hidden);
        checkVisibleArea(first, "after auxiliary key window closed");
        event(NSWindowDidBecomeKeyNotification, first);
        CHECK(item.enabled && item.state == NSControlStateValueOn);
        CHECK(api_configure("{\"hideMenuBar\":false}") == EW_OK);
        CHECK(NSApp.presentationOptions == NSApplicationPresentationHideDock);
        CHECK(api_configure("{\"hideDock\":false}") == EW_OK);
        CHECK(NSApp.presentationOptions == NSApplicationPresentationDefault);
        checkVisibleArea(first, "visible area with system UI");
        CHECK(api_configure("{\"hideMenuBar\":true}") == EW_OK);
        CHECK(NSApp.presentationOptions == hidden);
        // A lower cooperative setter recomputes the union. No illegal hide +
        // auto-hide pair can reach AppKit, and its rule survives our dispatch.
        mfClaimBits(NSApp, @selector(presentationOptions), presentationSetter, hidden | automatic, automatic);
        CHECK(NSApp.presentationOptions == automatic);
        mfReleaseClaims();
        CHECK(NSApp.presentationOptions == hidden);
        event(NSApplicationDidResignActiveNotification, NSApp);
        restored(first, initial);
        CHECK(NSApp.presentationOptions == NSApplicationPresentationDefault);
        event(NSApplicationDidBecomeActiveNotification, NSApp);
        checkVisibleArea(first, "visible area after reactivation");
        toggle(item);
        restored(first, initial);
        CHECK(item.state == NSControlStateValueOff);
        CHECK(api_configure("{\"coverMenuBar\":true}") == EW_OK);
        for (NSScreen *screen in NSScreen.screens) {
            NSWindow *probeWindow = document(NSWindow.class, standard, screen, 36);
            Geometry before = geometry(probeWindow);
            event(NSWindowDidBecomeKeyNotification, probeWindow);
            toggle(item);
            event(NSWindowDidChangeScreenNotification, probeWindow);
            event(NSApplicationDidChangeScreenParametersNotification, NSApp);
            covered(probeWindow, screen.frame);
            if (![screen isEqual:first.screen]) {
                event(NSWindowDidResignKeyNotification, probeWindow);
                event(NSWindowDidBecomeKeyNotification, first);
                CHECK(item.state == NSControlStateValueOff && NSApp.presentationOptions == hidden);
                restored(first, initial);
                covered(probeWindow, screen.frame);
                event(NSWindowDidBecomeKeyNotification, probeWindow);
            }
            NSRect expanded = probeWindow.frame;
            toggle(item);
            restored(probeWindow, before);
            printf("%s: original=%s fullscreen=%s restored=%s exact=true\n", argv[2],
                   NSStringFromRect(before.frame).UTF8String, NSStringFromRect(expanded).UTF8String,
                   NSStringFromRect(probeWindow.frame).UTF8String);
            [probeWindow close];
        }
        event(NSWindowDidBecomeKeyNotification, first);
        CHECK(api_configure("{\"activeByDefault\":true}") == EW_OK);
        covered(first, display.frame);
        NSWindow *second = document(NSWindow.class, standard, display, 96);
        Geometry secondInitial = geometry(second);
        event(NSWindowDidBecomeKeyNotification, second);
        restored(first, initial);
        covered(second, display.frame);
        toggle(item);
        restored(second, secondInitial);
        event(NSWindowDidBecomeKeyNotification, first);
        covered(first, display.frame);
        CHECK(item.state == NSControlStateValueOn);
        event(NSWindowDidBecomeKeyNotification, second);
        CHECK(item.state == NSControlStateValueOff);
        restored(second, secondInitial);
        toggle(item);
        event(NSWindowWillEnterFullScreenNotification, second);
        restored(second, secondInitial);
        CHECK(!item.enabled);
        event(NSWindowDidExitFullScreenNotification, second);
        covered(second, display.frame);
        [second close];
        restored(second, secondInitial);
        CHECK(NSApp.presentationOptions == NSApplicationPresentationDefault);
        CHECK(!objc_getAssociatedObject(NSApp, mfScalarKey(@selector(presentationOptions))));
        NSDictionary *afterClose = snapshot(api_status);
        CHECK([afterClose[@"state"] isEqualToString:@"enabled"] && [afterClose[@"lastError"] intValue] == EW_OK);
        CHECK([afterClose[@"metrics"][@"coveredWindows"] unsignedIntegerValue] == 0 && !item.enabled);
        printf("%s: covered document closed, restored=true presentationReleased=true\n", argv[2]);
        for (NSWindow *excluded in @[document(NSPanel.class, standard, display, 20),
                                     document(NSWindow.class, standard | NSWindowStyleMaskDocModalWindow, display, 21),
                                     document(NSWindow.class, NSWindowStyleMaskBorderless, display, 22)]) {
            Geometry before = geometry(excluded);
            event(NSWindowDidBecomeKeyNotification, excluded);
            CHECK(!item.enabled && item.state == NSControlStateValueOff);
            restored(excluded, before);
            [excluded close];
        }
        event(NSWindowDidBecomeKeyNotification, first);
        covered(first, display.frame);
        // AppKit can retain the original Window menu even after another
        // setWindowsMenu: call. Always follow the effective menu.
        NSApp.windowsMenu = [[NSMenu alloc] initWithTitle:@"Window 2"];
        NSMenu *effectiveMenu = NSApp.windowsMenu;
        CHECK(effectiveMenu && item.menu == effectiveMenu);
        CHECK(existing.menu == menu && existing.state == NSControlStateValueOn);
        [effectiveMenu removeItem:item];
        CHECK(item.menu == effectiveMenu && [effectiveMenu itemWithTitle:@"切换全屏"] == item);
        // Writes made while covered become the next restore point, not the
        // values imposed during the transition. Check both frame setters.
        Geometry requested = initial;
        requested.style &= ~NSWindowStyleMaskMiniaturizable;
        requested.level = NSModalPanelWindowLevel;
        requested.behavior = NSWindowCollectionBehaviorFullScreenAuxiliary;
        requested.frame = NSOffsetRect(initial.frame, 33, 47);
        requested.frame.size.width += 21;
        first.styleMask = requested.style;
        first.level = requested.level;
        first.collectionBehavior = requested.behavior;
        [first setFrame:requested.frame display:NO];
        covered(first, display.frame);
        CHECK(api_configure("{\"coverMenuBar\":false}") == EW_OK);
        checkBorderless(first, first.screen.visibleFrame);
        CHECK(first.level == requested.level && !objc_getAssociatedObject(first, mfScalarKey(@selector(level))));
        CHECK(api_configure("{\"coverMenuBar\":true}") == EW_OK);
        covered(first, first.screen.frame);
        requested.frame.size.height += 13;
        [first setFrame:requested.frame display:NO animate:NO];
        requested.frame.origin.x += 9;
        [first setFrameOrigin:requested.frame.origin];
        requested.frame.origin.y += 11;
        [first setFrameTopLeftPoint:NSMakePoint(NSMinX(requested.frame), NSMaxY(requested.frame))];
        NSApp.presentationOptions = automatic;
        CHECK(NSApp.presentationOptions == hidden);
        covered(first, display.frame);
        event(NSWindowDidResignKeyNotification, first);
        restored(first, requested);
        CHECK(NSApp.presentationOptions == automatic);
        event(NSWindowDidBecomeKeyNotification, first);
        CHECK(api_configure("{\"activeByDefault\":false}") == EW_OK);
        restored(first, requested);
        toggle(item);
        covered(first, display.frame);
        displaced = method_setImplementation(method, (IMP)externalSetter);
        CHECK(api_disable() == EW_ERR_RUNTIME && api_unload() == EW_ERR_RUNTIME);
        CHECK(item.menu == effectiveMenu && method_setImplementation(method, displaced) == (IMP)externalSetter);
        rejectNext = YES;
        CHECK(api_disable() == EW_ERR_RUNTIME && !rejectNext);
        CHECK(api_disable() == EW_OK);
        restored(first, requested);
        CHECK(!item.target && !item.action && !item.menu && NSApp.presentationOptions == automatic);
        CHECK(!objc_getAssociatedObject(NSApp, mfScalarKey(@selector(presentationOptions))));
        CHECK(method_getImplementation(method) == (IMP)peerSetter && canRevertHooks() == EW_OK);
        revertHooks();
        CHECK(method_getImplementation(method) == original && method_getImplementation(frameMethod) == originalFrame);
        CHECK(method_getImplementation(styleMethod) == originalStyle);
        CHECK(api_configure("{\"activeByDefault\":true}") == EW_OK);
        restored(first, requested);
        CHECK(api_enable(NULL) == EW_OK);
        NSMenuItem *lastItem = [effectiveMenu itemWithTitle:@"切换全屏"];
        CHECK(lastItem && lastItem != item);
        event(NSApplicationDidBecomeActiveNotification, NSApp);
        event(NSWindowDidBecomeKeyNotification, first);
        covered(first, display.frame);
        CHECK(hookClass(LegacyHost.class, presentationSetter, (IMP)peerSetter, &peerPrevious) == EW_OK);
        NSApp.presentationOptions = NSApplicationPresentationDefault;
        CHECK(NSApp.presentationOptions == hidden);
        CHECK(api_unload() == EW_OK);
        restored(first, requested);
        CHECK(!lastItem.menu && !lastItem.target && !lastItem.action);
        CHECK(!objc_getAssociatedObject(NSApp, mfScalarKey(@selector(presentationOptions))));
        CHECK(peerPrevious == original && canRevertHooks() == EW_OK);
        CHECK([snapshot(api_status)[@"state"] isEqualToString:@"uninitialized"]);
        CHECK(api_shutdown() == EW_OK && dlclose(image) == 0);
        CHECK(!dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD));
        CHECK(NSApp.presentationOptions == NSApplicationPresentationDefault);
        CHECK([item.title isEqualToString:@"切换全屏"]);
        event(NSApplicationDidBecomeActiveNotification, NSApp);
        event(NSWindowDidBecomeKeyNotification, first);
        restored(first, requested);
        NSApp.presentationOptions = automatic;
        CHECK(NSApp.presentationOptions == automatic);
        revertHooks();
        CHECK(method_getImplementation(method) == original && method_getImplementation(frameMethod) == originalFrame);
        CHECK(method_getImplementation(styleMethod) == originalStyle);
        NSApp.presentationOptions = baseline;
        [first close];
    }
    printf("LegacyFullScreen %s: pool drained, stillResident=false\n", argv[2]);
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
