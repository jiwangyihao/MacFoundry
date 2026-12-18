# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""FullscreenER admission and signed, offscreen AppKit tests with the real FFS module."""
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
sys.path[:0] = [str(ROOT / "Runtime"), str(ROOT)]
from ew_framework.manifest import (ManifestValidationError, check_manifest_conflicts,
                                   load_manifest_file, validate_config)
from Tests.test_sdk_v1_hooks import _can_execute_arm64e
from Verification.Batch2Modules.run import ARCHES, build_package, run

HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"allowResize": True, "enableFullscreen": True, "includePanels": False, "relaxSizeLimits": True}


class FullscreenER(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(ROOT / "Modules/FullscreenER/module.json")

    def test_admission_and_ffs_coexistence(self):
        module = self.module
        self.assertEqual(module["id"], "com.macfoundry.fullscreen-er")
        self.assertEqual(module["entryDylib"], "libFullscreenER.dylib")
        self.assertEqual(module["abiVersion"], 1)
        self.assertEqual(module["license"], "MPL-2.0")
        self.assertEqual(module["author"], "MacFoundry")
        self.assertCountEqual(module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(module["targets"], [{"bundleId": target, "minOsVersion": "14.0"} for target in
                                                  ("com.apple.TextEdit", "com.apple.Preview", "com.apple.Terminal", HOST)])
        self.assertEqual(module["conflictPolicy"], "allow_coexist")
        ffs = load_manifest_file(ROOT / "Modules/FFS/module.json")
        self.assertEqual(check_manifest_conflicts(module, [ffs]), [])

    def test_independent_boolean_patches(self):
        schema = self.module["configSchema"]
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, schema), DEFAULTS)
        self.assertEqual(set(schema["properties"]), set(DEFAULTS))
        for flags in product((False, True), repeat=len(DEFAULTS)):
            current = dict(zip(DEFAULTS, flags))
            for key in DEFAULTS:
                with self.subTest(current=current, key=key):
                    patch = {key: not current[key]}
                    self.assertEqual(validate_config(patch, schema, current), {**current, **patch})

    def test_reject_unknown_keys_and_non_booleans(self):
        schema = self.module["configSchema"]
        self.assertIs(schema["additionalProperties"], False)
        for key in DEFAULTS:
            for value in (0, 1, 1.0, "true", None, [], {}):
                with self.subTest(key=key, value=value), self.assertRaises(ManifestValidationError):
                    validate_config({key: value}, schema)
        for key in ("zoomOnGreenButton", "optionClickEntersFullscreen", "includeSheets", "enabled"):
            with self.subTest(key=key), self.assertRaises(ManifestValidationError):
                validate_config({"allowResize": False, key: True}, schema)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "Requires Apple silicon AppKit")
    def test_signed_slices_and_offscreen_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            packages = [root / name for name in ("FullscreenER", "FFS")]
            for package in packages:
                build_package(package)  # Strict signatures, MH_BUNDLE, unload-safe sections and SDK exports.
            source = root / "Host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in ARCHES:
                with self.subTest(arch=arch):
                    images = []
                    for package in packages:
                        image = root / f"{package.name}-{arch}.dylib"
                        run("lipo", package / f"lib{package.name}.dylib", "-thin", arch, "-output", image)
                        self.assertEqual(run("lipo", "-archs", image).split(), [arch])
                        run("codesign", "--verify", "--strict", image)
                        images.append(image)
                    app = root / f"FullscreenHost-{arch}.app"
                    binary = app / "Contents/MacOS/FullscreenHost"
                    binary.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": binary.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    run("xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-fobjc-arc", "-fblocks",
                        "-Wall", "-Wextra", "-Werror", "-mmacosx-version-min=14.0", "-I", ROOT / "SDK/include",
                        source, "-framework", "AppKit", "-o", binary)
                    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
                    run("codesign", "--verify", "--strict", app)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("arm64e signed and verified; host disallows execution")
                    for first in ("FFS", "FullscreenER"):
                        with self.subTest(first=first):
                            result = subprocess.run([binary, *images, first], text=True, capture_output=True,
                                                    env={**os.environ, "MF_NO_ACTIVATE": "1"}, timeout=20)
                            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                            receipt = json.loads(result.stdout)
                            self.assertEqual(receipt["architecture"], arch)
                            self.assertEqual(receipt["loadedFirst"], first)
                            self.assertIs(receipt["stillResident"], False)
                            self.assertIs(receipt["ffsStillResident"], False)
                            print(result.stdout.strip(), flush=True)


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#import <objc/runtime.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <float.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Host.m:%d: %s\n", __LINE__, #expr); exit(1); } } while (0)

@interface FixtureApp : NSApplication
@property(strong) NSEvent *clickEvent;
@end
@implementation FixtureApp
- (NSEvent *)currentEvent { return self.clickEvent; }
@end

@interface FixtureWindow : NSWindow
@property SEL received;
@end
@implementation FixtureWindow
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
- (void)setStyleMask:(NSWindowStyleMask)value {
    if (self.styleMask != value) [super setStyleMask:value];
}
- (void)setCollectionBehavior:(NSWindowCollectionBehavior)value {
    if (self.collectionBehavior != value) [super setCollectionBehavior:value];
}
// Observe dispatch without entering a Space, zooming or sending desktop events.
- (void)zoom:(id)sender { (void)sender; self.received = _cmd; }
- (void)toggleFullScreen:(id)sender { (void)sender; self.received = _cmd; }
- (void)hostAction:(id)sender { (void)sender; self.received = _cmd; }
@end

@interface FixturePanel : NSPanel
@end
@implementation FixturePanel
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

// A non-cooperating wrapper keeps calling the live predecessor until removed.
static IMP previousStyle;
static void externalStyle(NSWindow *window, SEL cmd, NSWindowStyleMask value) {
    ((void (*)(NSWindow *, SEL, NSWindowStyleMask))previousStyle)(window, cmd, value);
}

static NSButton *green(NSWindow *window) { return [window standardWindowButton:NSWindowZoomButton]; }

static NSWindow *makeWindow(Class cls, NSWindowCollectionBehavior behavior) {
    NSWindow *window = [[cls alloc] initWithContentRect:NSMakeRect(-30000, -30000, 460, 280)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable
        backing:NSBackingStoreBuffered defer:NO];
    // Before any ordering, including AppKit's initial placement of panels and sheets.
    window.alphaValue = 0;
    window.ignoresMouseEvents = YES;
    window.animationBehavior = NSWindowAnimationBehaviorNone;
    window.hidesOnDeactivate = NO;
    window.releasedWhenClosed = NO;
    window.collectionBehavior = behavior;
    window.minSize = window.frame.size;
    window.maxSize = window.frame.size;
    green(window).enabled = NO;
    return window;
}

static void checkOffscreen(NSWindow *window) {
    CHECK(window.visible && window.alphaValue == 0 && window.ignoresMouseEvents);
    for (NSScreen *screen in NSScreen.screens) CHECK(!NSIntersectsRect(window.frame, screen.frame));
}

static void placeOffscreen(NSWindow *window) {
    NSRect desktop = NSZeroRect;
    for (NSScreen *screen in NSScreen.screens) desktop = NSUnionRect(desktop, screen.frame);
    // AppKit clamps sheets moved alone. Translate their entire attached group instead.
    NSWindow *root = window.sheetParent ?: window;
    NSRect frame = root.frame;
    frame.origin = NSMakePoint(NSMaxX(desktop) + 1024, NSMinY(desktop) + 100);
    if (window.isSheet) frame.origin.x += NSWidth(desktop) + 1024;
    [root setFrame:frame display:NO];
    checkOffscreen(root);
    checkOffscreen(window);
}

static void show(NSWindow *window) { [window orderBack:nil]; placeOffscreen(window); }

typedef struct {
    NSWindowStyleMask style;
    NSWindowCollectionBehavior behavior;
    NSSize minimum, maximum;
    BOOL zoomEnabled;
} FixtureState;

static FixtureState capture(NSWindow *window) {
    return (FixtureState){window.styleMask, window.collectionBehavior, window.minSize, window.maxSize, green(window).enabled};
}

static void expectState(NSWindow *window, FixtureState expected) {
    FixtureState actual = capture(window);
    if (actual.style != expected.style || actual.behavior != expected.behavior ||
        !NSEqualSizes(actual.minimum, expected.minimum) || !NSEqualSizes(actual.maximum, expected.maximum) ||
        actual.zoomEnabled != expected.zoomEnabled) {
        NSLog(@"%@ style %lu/%lu behavior %lu/%lu min %@/%@ max %@/%@ enabled %d/%d", window.class,
            (unsigned long)actual.style, (unsigned long)expected.style, (unsigned long)actual.behavior,
            (unsigned long)expected.behavior, NSStringFromSize(actual.minimum), NSStringFromSize(expected.minimum),
            NSStringFromSize(actual.maximum), NSStringFromSize(expected.maximum), actual.zoomEnabled, expected.zoomEnabled);
        exit(1);
    }
}

static void expectUnlocked(NSWindow *window, FixtureState requested) {
    CHECK(window.styleMask == (requested.style | NSWindowStyleMaskResizable));
    NSWindowCollectionBehavior conflicts = NSWindowCollectionBehaviorFullScreenNone |
                                           NSWindowCollectionBehaviorFullScreenAuxiliary;
    CHECK(window.collectionBehavior == ((requested.behavior & ~conflicts) | NSWindowCollectionBehaviorFullScreenPrimary));
    CHECK(window.minSize.width < requested.minimum.width && window.maxSize.width > requested.maximum.width);
    CHECK(window.minSize.height < requested.minimum.height && window.maxSize.height > requested.maximum.height);
    CHECK(green(window).enabled);
    checkOffscreen(window);
}

static void click(FixtureWindow *window, NSEventModifierFlags flags, SEL expected) {
    FixtureApp *app = (FixtureApp *)NSApp;
    NSButton *button = green(window);
    CHECK(button.enabled && button.target == window && button.action == @selector(hostAction:));
    app.clickEvent = [NSEvent mouseEventWithType:NSEventTypeLeftMouseUp location:NSZeroPoint modifierFlags:flags
        timestamp:0 windowNumber:window.windowNumber context:nil eventNumber:1 clickCount:1 pressure:0];
    window.received = NULL;
    CHECK([app sendAction:button.action to:button.target from:button]);
    app.clickEvent = nil;
    CHECK(window.received == expected);
}

typedef struct {
    void *handle;
    const char *path;
    __typeof__(&ew_module_init_v1) init;
    __typeof__(&ew_module_enable_v1) enable;
    __typeof__(&ew_module_configure_v1) configure;
    __typeof__(&ew_module_disable_v1) disable;
    __typeof__(&ew_module_unload_v1) unload;
    __typeof__(&ew_module_status_v1) status;
    __typeof__(&ew_module_probe_v1) probe;
    __typeof__(&ew_module_descriptor_v1) descriptor;
} FixtureModule;

static FixtureModule loadModule(const char *path, const char *identifier) {
    FixtureModule module = {.path = path, .handle = dlopen(path, RTLD_LOCAL | RTLD_NOW)};
    if (!module.handle) fprintf(stderr, "%s\n", dlerror());
    CHECK(module.handle);
#define LOAD(op) module.op = dlsym(module.handle, "ew_module_" #op "_v1"); CHECK(module.op)
    LOAD(descriptor); LOAD(probe); LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable); LOAD(unload); LOAD(status);
#undef LOAD
    CHECK(!strcmp(module.descriptor()->module_id, identifier));
    return module;
}

static BOOL closeModule(FixtureModule module) {
    CHECK(module.unload() == EW_OK);
    CHECK(dlclose(module.handle) == 0);
    void *resident = dlopen(module.path, RTLD_NOW | RTLD_NOLOAD);
    if (resident) dlclose(resident);
    return resident != NULL;
}

static NSDictionary *statusOf(FixtureModule module) {
    char buf[4096];
    CHECK(module.status(buf, sizeof(buf)) == EW_OK);
    return [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)] options:0 error:NULL];
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 4 && getenv("MF_NO_ACTIVATE") && !strcmp(getenv("MF_NO_ACTIVATE"), "1"));
        [FixtureApp sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        CHECK([[NSBundle.mainBundle objectForInfoDictionaryKey:@"LSUIElement"] boolValue]);
        FixtureWindow *doc = (FixtureWindow *)makeWindow(FixtureWindow.class, NSWindowCollectionBehaviorFullScreenNone);
        NSWindow *other = makeWindow(FixtureWindow.class, NSWindowCollectionBehaviorFullScreenAuxiliary);
        other.styleMask |= NSWindowStyleMaskResizable;
        NSWindow *parent = makeWindow(FixtureWindow.class, NSWindowCollectionBehaviorFullScreenNone);
        NSWindow *panel = makeWindow(FixturePanel.class, NSWindowCollectionBehaviorFullScreenAuxiliary);
        NSWindow *sheet = makeWindow(FixtureWindow.class, NSWindowCollectionBehaviorFullScreenNone);
        NSWindow *late = makeWindow(FixtureWindow.class, NSWindowCollectionBehaviorFullScreenNone);
        show(doc); show(other); show(panel); show(parent);
        [parent beginSheet:sheet completionHandler:nil];
        CHECK(sheet.isSheet && sheet.sheetParent == parent);
        placeOffscreen(sheet);
        green(doc).target = doc;
        green(doc).action = @selector(hostAction:);
        green(doc).enabled = NO;
        green(other).enabled = YES;
        FixtureState initial = capture(doc), sibling = capture(other), palette = capture(panel);
        FixtureState attached = capture(sheet), pending = capture(late);
        CHECK(!initial.zoomEnabled);
        CHECK(sibling.zoomEnabled);
        CHECK(!late.visible);
        CHECK(!(initial.style & NSWindowStyleMaskResizable) && NSEqualSizes(initial.minimum, initial.maximum));
        // The native zoom widget can veto enabled=YES for a non-resizable
        // auxiliary window. Measure the same host requests without any hooks.
        NSWindow *reference = makeWindow(FixtureWindow.class, NSWindowCollectionBehaviorFullScreenNone);
        show(reference);
        reference.styleMask = initial.style & ~NSWindowStyleMaskMiniaturizable;
        reference.collectionBehavior = NSWindowCollectionBehaviorFullScreenAuxiliary |
                                       NSWindowCollectionBehaviorMoveToActiveSpace;
        reference.minSize = NSMakeSize(320, 170);
        reference.maxSize = NSMakeSize(320, 740);
        green(reference).enabled = YES;
        FixtureState nativeRequest = capture(reference);
        [reference close];
        Method styleSetter = class_getInstanceMethod(FixtureWindow.class, @selector(setStyleMask:));
        IMP nativeStyle = method_getImplementation(styleSetter);
        ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), NSBundle.mainBundle.bundleIdentifier.UTF8String,
            argv[0], EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC};
        Method dispatch = class_getInstanceMethod(NSApplication.class, @selector(sendAction:to:from:));
        IMP nativeAction = method_getImplementation(dispatch);
        BOOL ffsFirst = !strcmp(argv[3], "FFS");
        FixtureModule zoom;
        if (ffsFirst) {
            zoom = loadModule(argv[2], "com.macfoundry.ffs-zoom");
            CHECK(zoom.init(&ctx) == EW_OK && zoom.enable(NULL) == EW_OK);
        }
        IMP before = method_getImplementation(dispatch);
        FixtureModule er = loadModule(argv[1], "com.macfoundry.fullscreen-er");
        char buf[4096];
        CHECK(er.probe("fullscreen-fixture", buf, sizeof(buf)) == EW_OK);
        NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)]
            options:0 error:NULL];
        CHECK([identity[@"challenge"] isEqual:@"fullscreen-fixture"] &&
              [identity[@"moduleId"] isEqual:@"com.macfoundry.fullscreen-er"]);
        ew_host_context_v1_t invalid = ctx;
        invalid.target_bundle_id = "com.apple.Terminal";
        CHECK(er.init(&invalid) == EW_ERR_CAPABILITY_DENIED);  // Allowed, but not this host.
        invalid = ctx;
        invalid.granted_capabilities &= ~EW_CAP_HOOK_WINDOW;
        CHECK(er.init(&invalid) == EW_ERR_CAPABILITY_DENIED);
        CHECK(er.init(&ctx) == EW_OK);
        CHECK(er.enable("{\"allowResize\":1}") == EW_ERR_INVALID_ARG);
        expectState(doc, initial);
        CHECK(er.enable(NULL) == EW_OK && method_getImplementation(dispatch) == before);
        if (!ffsFirst) {
            zoom = loadModule(argv[2], "com.macfoundry.ffs-zoom");
            CHECK(zoom.init(&ctx) == EW_OK && zoom.enable(NULL) == EW_OK);
        }
        IMP zoomAction = method_getImplementation(dispatch);
        CHECK(zoomAction != nativeAction);
        expectUnlocked(doc, initial);
        expectUnlocked(other, sibling);
        expectState(panel, palette); expectState(sheet, attached); expectState(late, pending);
        click(doc, 0, @selector(zoom:));
        click(doc, NSEventModifierFlagOption, @selector(toggleFullScreen:));
        NSDictionary *snapshot = statusOf(er);
        CHECK([snapshot[@"state"] isEqual:@"enabled"] && [snapshot[@"activeHooks"] integerValue] > 0);
        for (NSString *bad in @[@"{", @"[]", @"{\"allowResize\":0}", @"{\"enableFullscreen\":1}",
                @"{\"includePanels\":\"true\"}", @"{\"relaxSizeLimits\":null}",
                @"{\"allowResize\":false,\"zoomOnGreenButton\":true}"]) {
            CHECK(er.configure(bad.UTF8String) == EW_ERR_INVALID_ARG && [statusOf(er) isEqual:snapshot]);
        }
        CHECK(er.configure("{\"includePanels\":true}") == EW_OK);
        expectUnlocked(panel, palette);
        expectState(sheet, attached); checkOffscreen(sheet);
        CHECK(er.configure("{\"allowResize\":false}") == EW_OK);
        CHECK(doc.styleMask == initial.style && (doc.collectionBehavior & NSWindowCollectionBehaviorFullScreenPrimary));
        CHECK(green(doc).enabled && doc.maxSize.width > initial.maximum.width);
        CHECK(er.configure("{\"enableFullscreen\":false}") == EW_OK);
        CHECK(doc.collectionBehavior == initial.behavior && !green(doc).enabled);
        CHECK(er.configure("{\"relaxSizeLimits\":false}") == EW_OK);
        expectState(doc, initial); expectState(other, sibling); expectState(panel, palette);
        CHECK([statusOf(er)[@"configuration"][@"includePanels"] boolValue]);
        CHECK(er.configure("{\"allowResize\":true,\"enableFullscreen\":true}") == EW_OK);
        CHECK(NSEqualSizes(doc.minSize, initial.minimum) && NSEqualSizes(doc.maxSize, initial.maximum));
        CHECK(er.configure("{\"relaxSizeLimits\":true}") == EW_OK);
        expectUnlocked(panel, palette);
        CHECK(er.configure("{\"includePanels\":false}") == EW_OK);
        expectState(panel, palette); expectState(sheet, attached);
        show(late);
        expectUnlocked(late, pending);
        NSSize unlimited = NSMakeSize(FLT_MAX, FLT_MAX);
        pending.minimum = NSMakeSize(300, 200);
        pending.maximum = NSMakeSize(500, 400);
        late.minSize = pending.minimum;
        late.maxSize = pending.maximum;
        CHECK(NSEqualSizes(late.minSize, pending.minimum) && NSEqualSizes(late.maxSize, unlimited));
        CHECK(er.configure("{\"includePanels\":true}") == EW_OK);
        expectUnlocked(panel, palette);

        previousStyle = method_setImplementation(styleSetter, (IMP)externalStyle);
        CHECK(previousStyle != nativeStyle && er.disable() == EW_ERR_RUNTIME);
        expectState(doc, initial); expectState(other, sibling); expectState(panel, palette);
        expectState(sheet, attached); expectState(late, pending);
        NSDictionary *blocked = statusOf(er);
        CHECK([blocked[@"lastError"] intValue] == EW_ERR_RUNTIME && [blocked[@"activeHooks"] integerValue] > 0);
        CHECK([blocked[@"metrics"][@"trackedWindows"] integerValue] == 0);
        CHECK(er.enable(NULL) == EW_ERR_RUNTIME && er.unload() == EW_ERR_RUNTIME);
        [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:doc];
        expectState(doc, initial);
        CHECK(method_setImplementation(styleSetter, previousStyle) == (IMP)externalStyle);
        previousStyle = NULL;
        if (ffsFirst) CHECK(er.disable() == EW_OK);
        else CHECK(er.unload() == EW_OK && er.init(&ctx) == EW_OK);
        CHECK(method_getImplementation(styleSetter) == nativeStyle && [statusOf(er)[@"activeHooks"] integerValue] == 0);
        CHECK(er.enable("{\"includePanels\":false}") == EW_OK);
        expectUnlocked(doc, initial);
        CHECK(NSEqualSizes(late.minSize, pending.minimum) && NSEqualSizes(late.maxSize, unlimited));
        [late orderOut:nil];
        expectState(late, pending);

        // Distinct requests on two windows, including a write equal to the forced value.
        FixtureState latest = initial;
        latest.style = nativeRequest.style;
        latest.behavior = nativeRequest.behavior;
        doc.styleMask = latest.style;
        doc.collectionBehavior = latest.behavior;
        expectUnlocked(doc, latest);
        latest.minimum = nativeRequest.minimum;
        doc.minSize = latest.minimum;
        CHECK(NSEqualSizes(doc.minSize, latest.minimum) && NSEqualSizes(doc.maxSize, unlimited));
        latest.maximum = nativeRequest.maximum;
        doc.maxSize = latest.maximum;
        CHECK(doc.minSize.width < 320 && doc.minSize.height == 170 && NSEqualSizes(doc.maxSize, unlimited));
        CHECK(er.configure("{\"relaxSizeLimits\":false}") == EW_OK);
        CHECK(NSEqualSizes(doc.minSize, latest.minimum) && NSEqualSizes(doc.maxSize, latest.maximum));
        CHECK(er.configure("{\"relaxSizeLimits\":true}") == EW_OK);
        green(doc).enabled = YES;
        latest.zoomEnabled = nativeRequest.zoomEnabled;
        CHECK(er.configure("{\"allowResize\":false,\"enableFullscreen\":false,\"relaxSizeLimits\":false}") == EW_OK);
        expectState(doc, latest);
        CHECK(er.configure("{\"allowResize\":true,\"enableFullscreen\":true,\"relaxSizeLimits\":true}") == EW_OK);
        // Explicitly adopting the forced style must survive disable, even
        // though FixtureWindow skips calls to super for same-value writes.
        latest.style |= NSWindowStyleMaskResizable;
        doc.styleMask = latest.style;
        green(doc).enabled = YES;
        latest.zoomEnabled = YES;
        green(other).enabled = NO;
        CHECK(green(other).enabled);
        sibling.zoomEnabled = NO;
        sibling.behavior = other.collectionBehavior;
        other.collectionBehavior = sibling.behavior;
        CHECK(er.disable() == EW_OK && [statusOf(er)[@"activeHooks"] integerValue] == 0);
        expectState(doc, latest); expectState(other, sibling); expectState(sheet, attached);
        CHECK(method_getImplementation(dispatch) == zoomAction);
        click(doc, 0, @selector(zoom:));
        CHECK(er.enable(NULL) == EW_OK);
        CHECK(doc.minSize.width < 320 && doc.minSize.height == 170 && NSEqualSizes(doc.maxSize, unlimited));
        click(doc, NSEventModifierFlagOption, @selector(toggleFullScreen:));
        CHECK(er.configure("{\"includePanels\":true}") == EW_OK);
        expectUnlocked(panel, palette);
        expectState(sheet, attached);
        BOOL zoomResident;
        if (!ffsFirst) {
            zoomResident = closeModule(zoom);
            CHECK(method_getImplementation(dispatch) == nativeAction);
            click(doc, 0, @selector(hostAction:));
        }
        latest.minimum = NSMakeSize(270, 190);
        latest.maximum = latest.minimum;
        doc.minSize = latest.minimum;
        doc.maxSize = latest.maximum;
        expectUnlocked(doc, latest);
        BOOL resident = closeModule(er);
        expectState(doc, latest); expectState(other, sibling); expectState(panel, palette); expectState(sheet, attached);
        if (ffsFirst) {
            CHECK(method_getImplementation(dispatch) == zoomAction);
            click(doc, 0, @selector(zoom:));
            zoomResident = closeModule(zoom);
        }
        CHECK(method_getImplementation(dispatch) == nativeAction);
        click(doc, 0, @selector(hostAction:));
        doc.styleMask = initial.style;
        doc.collectionBehavior = initial.behavior;
        doc.maxSize = initial.maximum;
        doc.minSize = initial.minimum;
        green(doc).enabled = NO;
        [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:doc];
        expectState(doc, initial);
        checkOffscreen(doc); checkOffscreen(other); checkOffscreen(sheet); checkOffscreen(panel); checkOffscreen(parent);
        [parent endSheet:sheet];
        [sheet orderOut:nil];
        [late close]; [panel close]; [sheet close]; [parent close]; [other close]; [doc close];
        printf("{\"architecture\":\"%s\",\"loadedFirst\":\"%s\",\"stillResident\":%s,\"ffsStillResident\":%s}\n",
               [identity[@"architecture"] UTF8String], argv[3], resident ? "true" : "false", zoomResident ? "true" : "false");
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
