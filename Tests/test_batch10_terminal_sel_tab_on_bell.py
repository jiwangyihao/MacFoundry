# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Terminal bell admission, patch semantics and an owned offscreen AppKit host."""
from itertools import product
import json
from pathlib import Path
import platform
import plistlib
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Runtime"), str(ROOT)]
from ew_framework.manifest import (ManifestValidationError, check_manifest_conflicts,
                                   load_manifest_file, validate_config)
from Verification.Batch2Modules.run import ARCHES, build_package, run

MODULE = ROOT / "Modules/TerminalSelTabOnBell"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"selectTabOnBell": True, "onlyWhenBackgroundTab": True,
            "bringWindowToFront": False, "suppressBeepOnBackgroundTab": False}


class TerminalSelTabOnBellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.package["configSchema"]

    def test_admission_and_terminal_coexistence(self):
        self.assertEqual(self.package["id"], "com.macfoundry.terminal-sel-tab-on-bell")
        self.assertEqual(self.package["entryDylib"], "libTerminalSelTabOnBell.dylib")
        self.assertEqual(self.package["abiVersion"], 1)
        self.assertEqual(self.package["author"], "MacFoundry")
        self.assertEqual(self.package["license"], "MPL-2.0")
        self.assertCountEqual(self.package["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertEqual(self.package["conflictPolicy"], "allow_coexist")
        peer = load_manifest_file(ROOT / "Modules/NoTitleBarTerminal/module.json")
        self.assertEqual(check_manifest_conflicts(self.package, [peer]), [])

    def test_only_terminal_and_fixture_on_macos_14(self):
        self.assertCountEqual(self.package["targets"], [{"bundleId": name, "minOsVersion": "14.0"}
                                                       for name in ("com.apple.Terminal", HOST)])

    def test_default_selection_without_raising_or_muting(self):
        self.assertIs(self.schema["additionalProperties"], False)
        self.assertEqual(self.schema["properties"].keys(), DEFAULTS.keys())
        self.assertEqual(self.package["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, self.schema), DEFAULTS)

    def test_incremental_updates_preserve_unmentioned_switches(self):
        for values in product((False, True), repeat=len(DEFAULTS)):
            current = dict(zip(DEFAULTS, values))
            for key in current:
                with self.subTest(current=current, toggle=key):
                    patch = {key: not current[key]}
                    self.assertEqual(validate_config(patch, self.schema, current), {**current, **patch})

    def test_reject_unknown_keys_and_non_boolean_values(self):
        for key in DEFAULTS:
            for value in (0, 1, 0.5, "true", "false", None, [], {}):
                with self.subTest(key=key, value=value), self.assertRaises(ManifestValidationError):
                    validate_config({key: value}, self.schema, DEFAULTS)
        for patch in (None, [], True, "{}", {"selectTabOnBell": False, "activateApp": True}):
            with self.subTest(patch=patch), self.assertRaises(ManifestValidationError):
                validate_config(patch, self.schema, DEFAULTS)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_signed_slices_offscreen_selection_and_unload(self):
        with tempfile.TemporaryDirectory(prefix="terminal-bell-") as tmp:
            root = Path(tmp)
            package = root / MODULE.name
            build_package(package)  # Verify both signatures, MH_BUNDLE, unloadable sections and SDK exports.
            source = root / "BellHost.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in ARCHES:
                with self.subTest(arch=arch):
                    image = root / f"Bell-{arch}.dylib"
                    run("lipo", package / self.package["entryDylib"], "-thin", arch, "-output", image)
                    self.assertEqual(run("lipo", "-archs", image).split(), [arch])
                    run("codesign", "--verify", "--strict", image)
                    app = root / f"BellHost-{arch}.app"
                    binary = app / "Contents/MacOS/BellHost"
                    binary.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": binary.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    run("xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                        "-fobjc-arc", "-fblocks", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include",
                        "-I", ROOT / "Modules/NoShadows", source, "-framework", "AppKit", "-o", binary)
                    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
                    run("codesign", "--verify", "--strict", app)
                    self.assertEqual(run("lipo", "-archs", binary).split(), [arch])
                    run(binary, image, "--wrong-signature")
                    receipt = json.loads(run(binary, image))
                    self.assertEqual(receipt["architecture"], arch)
                    self.assertEqual(receipt["activations"], 0)
                    self.assertIs(receipt["stillResident"], False)
                    print(json.dumps(receipt))


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "CooperativeHooks.h"

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "BellHost.m:%d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)

#if defined(__arm64e__)
static const char *architecture = "arm64e";
#else
static const char *architecture = "arm64";
#endif

static NSUInteger activations;
static void (^duringBell)(void);

// Both TTView and a non-Terminal receiver inherit this implementation. No sound
// is played: a delivery records exactly which view received the original event.
@interface BellSurface : NSView
@property NSUInteger deliveries;
- (void)emulatorDidBeep:(NSNotification *)note;
@end
@implementation BellSurface
- (void)emulatorDidBeep:(NSNotification *)note {
    CHECK(note.object == self);
    ++_deliveries;
    void (^action)(void) = duringBell;
    duringBell = nil;
    if (action) action();
}
@end
static Class terminalViewClass;

@interface OffscreenWindow : NSWindow
@property NSUInteger frontOrders;
// Exercise the individual AppKit states without creating a Dock tile or
// presenting a modal session on the user's desktop.
@property (weak) NSWindow *attachingTo;
@property BOOL documentModal;
@property BOOL reportMiniaturized;
@end
@implementation OffscreenWindow
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
- (void)orderFront:(id)sender { ++_frontOrders; [super orderFront:sender]; }
- (NSWindow *)sheetParent { return _attachingTo ?: [super sheetParent]; }
- (NSWindowStyleMask)styleMask {
    return [super styleMask] | (_documentModal ? NSWindowStyleMaskDocModalWindow : 0);
}
- (BOOL)isMiniaturized { return _reportMiniaturized || [super isMiniaturized]; }
@end

@interface OffscreenPanel : NSPanel
@end
@implementation OffscreenPanel
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

static NSPoint offscreenOrigin(BOOL withSheet) {
    NSRect desktop = NSZeroRect;
    for (NSScreen *screen in NSScreen.screens) desktop = NSUnionRect(desktop, screen.frame);
    CGFloat inset = withSheet ? NSWidth(desktop) + 2048 : 1024;
    return NSMakePoint(NSMaxX(desktop) + inset, NSMinY(desktop) + 100);
}

static void checkOffscreen(NSWindow *window) {
    CHECK(window.alphaValue == 0 && window.ignoresMouseEvents);
    for (NSScreen *screen in NSScreen.screens) {
        if (NSIntersectsRect(window.frame, screen.frame)) {
            NSLog(@"%@ sheet=%d frame=%@ screen=%@", window.class, window.isSheet,
                  NSStringFromRect(window.frame), NSStringFromRect(screen.frame));
            exit(1);
        }
    }
}

static NSWindow *makeWindow(Class cls) {
    NSRect rect = NSMakeRect(0, 0, 480, 260);
    rect.origin = offscreenOrigin(NO);
    NSWindowStyleMask style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
        NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable;
    NSWindow *window = [[cls alloc] initWithContentRect:rect styleMask:style backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    window.animationBehavior = NSWindowAnimationBehaviorNone;
    window.alphaValue = 0;
    window.ignoresMouseEvents = YES;
    window.contentView = [[terminalViewClass alloc] initWithFrame:window.contentView.bounds];
    [window setFrameOrigin:rect.origin];
    checkOffscreen(window);
    return window;
}

static OffscreenWindow *document(void) {
    OffscreenWindow *window = (OffscreenWindow *)makeWindow(OffscreenWindow.class);
    [window orderBack:nil];
    // AppKit may reposition a titled window when first ordering it.
    [window setFrameOrigin:offscreenOrigin(NO)];
    checkOffscreen(window);
    return window;
}

static void ring(BellSurface *surface, BOOL delivered) {
    NSUInteger before = surface.deliveries;
    [surface emulatorDidBeep:[NSNotification notificationWithName:@"Bell" object:surface]];
    CHECK(surface.deliveries == before + (delivered ? 1 : 0));
    CHECK(!NSApp.isActive && !activations);
}

static void bell(NSWindow *window, BOOL delivered) {
    BellSurface *view = (BellSurface *)window.contentView;
    CHECK(view.window == window);
    ring(view, delivered);
    checkOffscreen(window);
}

static void expectNoRaise(OffscreenWindow *window) {
    NSUInteger orders = window.frontOrders;
    bell(window, YES);
    CHECK(window.frontOrders == orders);
}

static IMP predecessor;
static NSUInteger forwarded;
static void nextBell(id receiver, SEL selector, id event) {
    ++forwarded;
    ((void (*)(id, SEL, id))predecessor)(receiver, selector, event);
}

static NSDictionary *decode(const char *buffer) {
    return [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buffer length:strlen(buffer)]
        options:0 error:NULL];
}

static NSDictionary *snapshot(__typeof__(&ew_module_status_v1) status, NSString *state) {
    char buffer[4096];
    CHECK(status(buffer, sizeof(buffer)) == EW_OK);
    NSDictionary *data = decode(buffer);
    CHECK([data[@"state"] isEqual:state]);
    BOOL running = [state isEqual:@"enabled"], blocked = [state isEqual:@"error"];
    CHECK([data[@"lastError"] intValue] == (blocked ? EW_ERR_RUNTIME : EW_OK));
    CHECK([data[@"activeHooks"] unsignedIntegerValue] == (running || blocked ? 1u : 0u));
    NSDictionary *metrics = data[@"metrics"];
    CHECK([metrics[@"observingClose"] isEqual:@(running)]);
    if (!running) CHECK([metrics[@"selections"] isEqual:@0] && [metrics[@"suppressedBeeps"] isEqual:@0]);
    return data;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 2 || (argc == 3 && !strcmp(argv[2], "--wrong-signature")));
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [NSWindow setAllowsAutomaticWindowTabbing:NO];
        CHECK([NSBundle.mainBundle.infoDictionary[@"LSUIElement"] boolValue] && !NSApp.isActive);
        id observer = [NSNotificationCenter.defaultCenter addObserverForName:NSApplicationDidBecomeActiveNotification
            object:NSApp queue:nil usingBlock:^(NSNotification *note) { (void)note; ++activations; }];
        OffscreenWindow *a, *b;
        NSWindowTabGroup *group;
        void *image = dlopen(argv[1], RTLD_LOCAL | RTLD_NOW);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        @autoreleasepool {
            LOAD(descriptor); LOAD(init); LOAD(enable); LOAD(configure); LOAD(status);
            LOAD(probe); LOAD(disable); LOAD(unload);
            const ew_module_manifest_v1_t *desc = descriptor();
            CHECK(desc->abi_version == 1 && !strcmp(desc->module_id, "com.macfoundry.terminal-sel-tab-on-bell"));
            CHECK(!strcmp(desc->target_bundle_id, "com.apple.Terminal"));
            CHECK(desc->capabilities == (EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC));
            char buffer[4096];
            CHECK(probe("bell", buffer, sizeof(buffer)) == EW_OK);
            NSDictionary *info = decode(buffer);
            CHECK([info[@"architecture"] isEqual:@(architecture)] && [info[@"challenge"] isEqual:@"bell"]);
            ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), "com.apple.TextEdit",
                NSBundle.mainBundle.executablePath.fileSystemRepresentation, desc->capabilities};
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
            ctx.target_bundle_id = "com.apple.Terminal";
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED); // Allowed name but not this bundle.
            ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
            ctx.granted_capabilities &= ~EW_CAP_HOOK_WINDOW;
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
            ctx.granted_capabilities = desc->capabilities;
            CHECK(init(&ctx) == EW_OK);
            // Probe before TTView is registered, then retry with the actual host ABI.
            CHECK(enable(NULL) == EW_ERR_NOT_SUPPORTED);
            snapshot(status, @"disabled");
            SEL selector = @selector(emulatorDidBeep:);
            terminalViewClass = objc_allocateClassPair(BellSurface.class, "TTView", 0);
            CHECK(terminalViewClass);
            if (argc == 3) {
                // Same selector and arity, but the third argument is an integer.
                Method setter = class_getInstanceMethod(BellSurface.class, @selector(setDeliveries:));
                CHECK(class_addMethod(terminalViewClass, selector, method_getImplementation(setter),
                                      method_getTypeEncoding(setter)));
                objc_registerClassPair(terminalViewClass);
                CHECK(enable(NULL) == EW_ERR_NOT_SUPPORTED);
                snapshot(status, @"disabled");
                CHECK(class_getMethodImplementation(terminalViewClass, selector) == method_getImplementation(setter));
                CHECK(unload() == EW_OK);
                CHECK(dlclose(image) == 0 && !dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD));
                return 0;
            }
            objc_registerClassPair(terminalViewClass);
            Method method = class_getInstanceMethod(BellSurface.class, selector);
            CHECK(method && class_getInstanceMethod(terminalViewClass, selector) == method);
            IMP original = method_getImplementation(method);
            a = document();
            b = document();
            OffscreenWindow *c = document();
            [a addTabbedWindow:b ordered:NSWindowBelow];
            [a addTabbedWindow:c ordered:NSWindowBelow];
            group = a.tabGroup;
            CHECK(group.windows.count == 3 && b.tabGroup == group && c.tabGroup == group);
            group.selectedWindow = a;
            CHECK(group.selectedWindow == a);
            BellSurface *sibling = [[BellSurface alloc] initWithFrame:NSMakeRect(0, 0, 20, 20)];
            [b.contentView addSubview:sibling];
            CHECK(enable("{\"selectTabOnBell\":1}") == EW_ERR_INVALID_ARG);
            CHECK(method_getImplementation(method) == original);
            CHECK(enable(NULL) == EW_OK);
            NSDictionary *defaults = @{@"selectTabOnBell":@YES, @"onlyWhenBackgroundTab":@YES,
                @"bringWindowToFront":@NO, @"suppressBeepOnBackgroundTab":@NO};
            CHECK([snapshot(status, @"enabled")[@"configuration"] isEqual:defaults]);
            const char *invalid[] = {"[]", "{", "{\"selectTabOnBell\":false,\"activateApp\":true}",
                "{\"onlyWhenBackgroundTab\":0}", "{\"bringWindowToFront\":\"true\"}",
                "{\"selectTabOnBell\":false,\"suppressBeepOnBackgroundTab\":null}"};
            for (size_t i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i) {
                CHECK(configure(invalid[i]) == EW_ERR_INVALID_ARG);
                CHECK([snapshot(status, @"enabled")[@"configuration"] isEqual:defaults]);
            }

            ring(sibling, YES);
            CHECK(group.selectedWindow == a);
            bell(c, YES);
            CHECK(group.selectedWindow == c);
            bell(b, YES);
            CHECK(group.selectedWindow == b);
            bell(a, YES);
            CHECK(group.selectedWindow == a);
            CHECK([snapshot(status, @"enabled")[@"metrics"][@"selections"] isEqual:@3]);
            // A host selection made while dispatching the original bell wins.
            duringBell = ^{ group.selectedWindow = b; };
            bell(c, YES);
            CHECK(group.selectedWindow == b);

            CHECK(configure("{\"selectTabOnBell\":false}") == EW_OK);
            bell(a, YES);
            CHECK(group.selectedWindow == b);
            CHECK(configure("{\"suppressBeepOnBackgroundTab\":true}") == EW_OK);
            bell(a, NO);
            CHECK(group.selectedWindow == b);
            bell(b, YES);
            CHECK(configure("{\"selectTabOnBell\":true}") == EW_OK);
            bell(a, NO);
            CHECK(group.selectedWindow == a);
            CHECK(configure("{\"bringWindowToFront\":true}") == EW_OK);
            OffscreenWindow *single = document();
            CHECK(single.tabGroup.windows.count < 2);
            expectNoRaise(single);
            expectNoRaise(a);
            CHECK(configure("{\"onlyWhenBackgroundTab\":false}") == EW_OK);
            NSUInteger orders = a.frontOrders;
            bell(a, YES);
            CHECK(a.frontOrders == orders + 1);
            orders = single.frontOrders;
            bell(single, YES);
            CHECK(single.frontOrders == orders + 1 && group.selectedWindow == a);
            CHECK(configure("{\"selectTabOnBell\":false}") == EW_OK);
            expectNoRaise(single);
            CHECK(configure("{\"selectTabOnBell\":true}") == EW_OK);

            single.attachingTo = a;
            CHECK(single.sheetParent == a);
            expectNoRaise(single);
            single.attachingTo = nil;
            single.documentModal = YES;
            CHECK(single.styleMask & NSWindowStyleMaskDocModalWindow);
            expectNoRaise(single);
            single.documentModal = NO;
            duringBell = ^{ single.reportMiniaturized = YES; };
            expectNoRaise(single); // Minimized by the original callback.
            CHECK(single.miniaturized);
            expectNoRaise(single);
            single.reportMiniaturized = NO;
            b.reportMiniaturized = YES;
            expectNoRaise(b); // No muting or selection of a minimized background tab.
            CHECK(group.selectedWindow == a);
            b.reportMiniaturized = NO;

            NSWindow *panel = makeWindow(OffscreenPanel.class);
            panel.level = NSNormalWindowLevel;
            bell(panel, YES);
            CHECK(!panel.visible);
            [panel close];
            single.level = NSFloatingWindowLevel;
            expectNoRaise(single);
            single.level = NSNormalWindowLevel;
            OffscreenWindow *sheet = (OffscreenWindow *)makeWindow(OffscreenWindow.class);
            [a beginSheet:sheet completionHandler:nil];
            // A sheet is constrained separately on attachment. Translate its
            // parent far enough to carry both frames beyond every display.
            [a setFrameOrigin:offscreenOrigin(YES)];
            checkOffscreen(a);
            checkOffscreen(sheet);
            CHECK(sheet.isSheet && sheet.sheetParent == a && a.attachedSheet == sheet);
            expectNoRaise(sheet);
            expectNoRaise(a);
            bell(b, YES); // Do not leave a tab with an attached sheet, or silence its neighbor.
            CHECK(group.selectedWindow == a);
            [a endSheet:sheet];
            [sheet close];
            CHECK(configure("{\"bringWindowToFront\":false}") == EW_OK);
            expectNoRaise(a);
            expectNoRaise(single);
            [single close];
            CHECK(configure("{\"suppressBeepOnBackgroundTab\":false}") == EW_OK);
            duringBell = ^{ [c close]; };
            bell(c, YES);
            CHECK(group.selectedWindow == a && group.windows.count == 2);

            // Unlink underneath a cooperative successor registered on the defining class.
            CHECK(hookClass(BellSurface.class, selector, (IMP)nextBell, &predecessor) == EW_OK);
            CHECK(predecessor != original && disable() == EW_OK);
            CHECK(predecessor == original && method_getImplementation(method) == (IMP)nextBell);
            bell(b, YES);
            CHECK(forwarded == 1 && group.selectedWindow == a);
            CHECK(canRevertHooks() == EW_OK);
            revertHooks();
            CHECK(method_getImplementation(method) == original);
            CHECK(enable("{}") == EW_OK);
            duringBell = ^{ CHECK(disable() == EW_ERR_RUNTIME); };
            bell(b, YES);
            CHECK(group.selectedWindow == a);
            snapshot(status, @"error");
            CHECK(disable() == EW_OK);

            // A non-cooperating successor still calls the module. Both stop paths
            // must become transparent immediately, then succeed on a second try.
            for (int unloading = 0; unloading <= 1; ++unloading) {
                int (*stop)(void) = unloading ? unload : disable;
                CHECK(enable("{\"suppressBeepOnBackgroundTab\":true}") == EW_OK);
                group.selectedWindow = a;
                bell(b, NO);
                CHECK(group.selectedWindow == b);
                predecessor = method_setImplementation(method, (IMP)nextBell);
                CHECK(stop() == EW_ERR_RUNTIME);
                snapshot(status, @"error");
                CHECK(enable(NULL) == EW_ERR_RUNTIME && configure("{}") == EW_ERR_RUNTIME);
                NSUInteger before = forwarded;
                bell(a, YES);
                CHECK(forwarded == before + 1 && group.selectedWindow == b);
                CHECK(method_setImplementation(method, predecessor) == (IMP)nextBell);
                predecessor = NULL;
                CHECK(stop() == EW_OK);
                snapshot(status, unloading ? @"uninitialized" : @"disabled");
                CHECK(method_getImplementation(method) == original);
            }
        }
        CHECK(dlclose(image) == 0);
        void *resident = dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD);
        CHECK(!resident);
        bell(a, YES);
        CHECK(group.selectedWindow == b);
        checkOffscreen(b);
        [b close];
        [a close];
        [NSRunLoop.mainRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.02]];
        CHECK(!activations && !NSApp.isActive);
        [NSNotificationCenter.defaultCenter removeObserver:observer];
        printf("{\"architecture\":\"%s\",\"activations\":%lu,\"stillResident\":%s}\n",
            architecture, (unsigned long)activations, resident ? "true" : "false");
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
