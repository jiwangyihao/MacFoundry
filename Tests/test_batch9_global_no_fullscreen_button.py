# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""D33 admission and disposable, non-activating AppKit window tests."""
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
from Verification.Batch2Modules.run import ARCHES, BUNDLE, build_package, run

MODULE = "GlobalNoFullscreenButton"
DEFAULTS = {"disableNativeFullscreen": True, "hideGreenButton": False, "includePanels": False}
PEERS = ["FFS", "StopStoplightLight"]
HAS_TRAFFIC = (ROOT / "Modules/TrafficLightsDisabler/TrafficLightsDisabler.m").is_file()
if HAS_TRAFFIC:
    PEERS.append("TrafficLightsDisabler")


class GlobalNoFullscreenButton(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(ROOT / "Modules" / MODULE / "module.json")

    def test_admission_and_coexistence(self):
        module = self.module
        self.assertEqual(module["id"], "com.macfoundry.global-no-fullscreen-button")
        self.assertEqual(module["entryDylib"], "libGlobalNoFullscreenButton.dylib")
        self.assertEqual(module["abiVersion"], 1)
        self.assertEqual(module["license"], "MPL-2.0")
        self.assertEqual(module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(module["capabilities"], ["observe", "hook_window", "config_ipc"])
        targets = ("com.apple.TextEdit", "com.apple.Preview", "com.apple.Terminal", BUNDLE)
        self.assertCountEqual(module["targets"], [{"bundleId": t, "minOsVersion": "14.0"} for t in targets])
        peers = [load_manifest_file(ROOT / "Modules" / name / "module.json") for name in PEERS]
        self.assertEqual(check_manifest_conflicts(module, peers), [])

    def test_keep_zoom_by_default_and_merge_independent_switches(self):
        schema = self.module["configSchema"]
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, schema), DEFAULTS)
        self.assertEqual(set(schema["properties"]), set(DEFAULTS))
        for flags in product((False, True), repeat=3):
            current = dict(zip(DEFAULTS, flags))
            for key in DEFAULTS:
                patch = {key: not current[key]}
                with self.subTest(current=current, patch=patch):
                    self.assertEqual(validate_config(patch, schema, current), {**current, **patch})

    def test_reject_non_booleans_and_unknown_keys(self):
        schema = self.module["configSchema"]
        self.assertIs(schema["additionalProperties"], False)
        for key in DEFAULTS:
            for bad in (0, 1, 1.0, "true", None, [], {}):
                with self.subTest(key=key, bad=bad), self.assertRaises(ManifestValidationError):
                    validate_config({key: bad}, schema)
        for key in ("disableZoom", "hideZoom", "zoomOnGreenButton", "includeSheets"):
            with self.subTest(key=key), self.assertRaises(ManifestValidationError):
                validate_config({"hideGreenButton": True, key: True}, schema)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "Requires Apple silicon AppKit")
    def test_signed_slices_and_offscreen_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            packages = [root / name for name in [MODULE, *PEERS]]
            for package in packages:
                build_package(package)  # Signatures, both slices, MH_BUNDLE, unloadable sections and ABI exports.
            source = root / "Host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in ARCHES:
                with self.subTest(architecture=arch):
                    images = []
                    for package in packages:
                        image = root / f"{package.name}-{arch}.dylib"
                        run("lipo", package / f"lib{package.name}.dylib", "-thin", arch, "-output", image)
                        self.assertEqual(run("lipo", "-archs", image).split(), [arch])
                        run("codesign", "--verify", "--strict", image)
                        images.append(image)
                    app = root / f"D33Fixture-{arch}.app"
                    binary = app / "Contents/MacOS/D33Fixture"
                    binary.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": BUNDLE, "CFBundleExecutable": binary.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    run("xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-fobjc-arc", "-fblocks",
                        "-Wall", "-Wextra", "-Werror", "-mmacosx-version-min=14.0", "-I", ROOT / "SDK/include",
                        "-I", ROOT / "Modules/NoShadows", source, "-framework", "AppKit", "-o", binary)
                    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
                    run("codesign", "--verify", "--strict", app)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("arm64e built and verified; host disallows arm64e execution")
                    result = subprocess.run([binary, *images], text=True, capture_output=True, timeout=20,
                                            env={**os.environ, "MF_NO_ACTIVATE": "1"})
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    receipt = json.loads(result.stdout)
                    self.assertEqual(receipt["architecture"], arch)
                    self.assertIs(receipt["trafficLightsDisabler"], HAS_TRAFFIC)
                    self.assertIs(receipt["stillResident"], False)
                    print(result.stdout.strip(), flush=True)


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#import <objc/runtime.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "CooperativeHooks.h"

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Host.m:%d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define D33_ID "com.macfoundry.global-no-fullscreen-button"

typedef struct {
    const char *path;
    void *image;
    __typeof__(&ew_module_enable_v1) enable;
    __typeof__(&ew_module_configure_v1) configure;
    __typeof__(&ew_module_disable_v1) disable;
    __typeof__(&ew_module_status_v1) status;
    __typeof__(&ew_module_probe_v1) probe;
    __typeof__(&ew_module_unload_v1) unload;
} Plugin;

static Plugin openPlugin(const char *path, const char *identifier) {
    Plugin p = {.path = path, .image = dlopen(path, RTLD_NOW | RTLD_LOCAL)};
    if (!p.image) fprintf(stderr, "%s\n", dlerror());
    CHECK(p.image);
#define LOAD(op) p.op = dlsym(p.image, "ew_module_" #op "_v1"); CHECK(p.op)
    LOAD(enable); LOAD(configure); LOAD(disable); LOAD(status); LOAD(probe); LOAD(unload);
#undef LOAD
    __typeof__(&ew_module_descriptor_v1) descriptor = dlsym(p.image, "ew_module_descriptor_v1");
    __typeof__(&ew_module_init_v1) initialize = dlsym(p.image, "ew_module_init_v1");
    CHECK(descriptor && initialize && !strcmp(descriptor()->module_id, identifier));
    ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), "com.apple.finder",
        NSBundle.mainBundle.executablePath.UTF8String, EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC};
    CHECK(initialize(&ctx) == EW_ERR_CAPABILITY_DENIED);
    ctx.target_bundle_id = "com.apple.TextEdit";
    CHECK(initialize(&ctx) == EW_ERR_CAPABILITY_DENIED); // Not this process's bundle ID.
    ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
    ctx.granted_capabilities &= ~EW_CAP_HOOK_WINDOW;
    CHECK(initialize(&ctx) == EW_ERR_CAPABILITY_DENIED);
    ctx.granted_capabilities |= EW_CAP_HOOK_WINDOW;
    CHECK(initialize(&ctx) == EW_OK);
    return p;
}

static BOOL closePlugin(Plugin p) {
    CHECK(p.unload() == EW_OK);
    CHECK(dlclose(p.image) == 0);
    void *resident = dlopen(p.path, RTLD_NOW | RTLD_NOLOAD);
    if (resident) dlclose(resident);
    return resident != NULL;
}

static NSDictionary *snapshot(Plugin p) {
    char buf[4096];
    CHECK(p.status(buf, sizeof(buf)) == EW_OK);
    return [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)] options:0 error:NULL];
}

@interface D33App : NSApplication
@property(strong) NSEvent *fixtureEvent;
@end
@implementation D33App
- (NSEvent *)currentEvent { return self.fixtureEvent ?: [super currentEvent]; }
@end

// Observe actual FFS dispatch without ever creating or switching a desktop Space.
@interface D33Document : NSWindow
@property SEL receivedAction;
@property BOOL fixtureFullScreen;
@property BOOL fixtureModal;
@property(weak) NSWindow *fixtureParent;
@property(strong) NSButton *fixtureZoom;
@end
@implementation D33Document
- (NSRect)constrainFrameRect:(NSRect)frame toScreen:(NSScreen *)screen { (void)screen; return frame; }
- (NSWindowStyleMask)styleMask {
    return [super styleMask] | (self.fixtureFullScreen ? NSWindowStyleMaskFullScreen : 0) |
           (self.fixtureModal ? NSWindowStyleMaskDocModalWindow : 0);
}
- (NSWindow *)sheetParent { return self.fixtureParent ?: [super sheetParent]; }
- (NSButton *)standardWindowButton:(NSWindowButton)kind {
    if (kind == NSWindowZoomButton && self.fixtureZoom) return self.fixtureZoom;
    return [super standardWindowButton:kind];
}
- (void)zoom:(id)sender { (void)sender; self.receivedAction = _cmd; }
- (void)toggleFullScreen:(id)sender { (void)sender; self.receivedAction = _cmd; }
- (void)fixtureClick:(id)sender { (void)sender; self.receivedAction = _cmd; }
@end

@interface D33FastDocument : D33Document
@property NSUInteger droppedWrites;
@end
@implementation D33FastDocument
- (void)setCollectionBehavior:(NSWindowCollectionBehavior)value {
    if (self.collectionBehavior == value) { self.droppedWrites++; return; }
    [super setCollectionBehavior:value];
}
@end

@interface D33AuxiliaryButton : NSButton
@end
@implementation D33AuxiliaryButton
- (void)setHidden:(BOOL)value { [super setHidden:value]; }
@end

@interface D33Panel : NSPanel
@end
@implementation D33Panel
- (NSRect)constrainFrameRect:(NSRect)frame toScreen:(NSScreen *)screen { (void)screen; return frame; }
@end

static NSWindow *makeWindow(Class cls, NSWindowCollectionBehavior behavior) {
    NSWindow *w = [[cls alloc] initWithContentRect:NSMakeRect(-30000, -30000, 420, 260)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable |
                  NSWindowStyleMaskMiniaturizable backing:NSBackingStoreBuffered defer:NO];
    w.releasedWhenClosed = NO;
    w.alphaValue = 0;
    w.ignoresMouseEvents = YES;
    w.animationBehavior = NSWindowAnimationBehaviorNone;
    w.hidesOnDeactivate = NO;
    w.collectionBehavior = behavior;
    return w;
}

static void placeOffscreen(NSWindow *w) {
    NSRect desktop = NSZeroRect;
    for (NSScreen *screen in NSScreen.screens) desktop = NSUnionRect(desktop, screen.frame);
    // A sheet follows its parent; moving the sheet alone can clamp it to the display.
    NSWindow *root = w.sheetParent ?: w;
    NSRect frame = root.frame;
    frame.origin = NSMakePoint(NSMaxX(desktop) + 1024, NSMinY(desktop) + 100);
    if (w.isSheet) frame.origin.x += NSWidth(desktop) + 1024;
    [root setFrame:frame display:NO];
    CHECK(w.visible && w.alphaValue == 0 && w.ignoresMouseEvents);
    for (NSScreen *screen in NSScreen.screens) {
        CHECK(!NSIntersectsRect(w.frame, screen.frame) && !NSIntersectsRect(root.frame, screen.frame));
    }
}

static void show(NSWindow *w) {
    [w orderBack:nil];
    placeOffscreen(w);
}

static NSButton *green(NSWindow *w) {
    NSButton *button = [w standardWindowButton:NSWindowZoomButton];
    CHECK(button && button.window == w);
    return button;
}

static void click(D33Document *doc, NSEventModifierFlags flags, SEL expected) {
    NSButton *button = green(doc);
    CHECK(button.enabled && !button.hidden && button.target == doc && button.action == @selector(fixtureClick:));
    D33App *app = (D33App *)NSApp;
    app.fixtureEvent = [NSEvent mouseEventWithType:NSEventTypeLeftMouseUp location:NSZeroPoint modifierFlags:flags
        timestamp:0 windowNumber:doc.windowNumber context:nil eventNumber:1 clickCount:1 pressure:0];
    doc.receivedAction = NULL;
    CHECK([app sendAction:button.action to:button.target from:button]);
    app.fixtureEvent = nil;
    CHECK(doc.receivedAction == expected);
}

static void notifyWindow(NSWindow *w, NSNotificationName name) {
    [NSNotificationCenter.defaultCenter postNotificationName:name object:w];
}

static void checkExclusions(D33Document *floating, NSWindow *parent) {
    const NSWindowCollectionBehavior primary = NSWindowCollectionBehaviorFullScreenPrimary;
    const NSWindowCollectionBehavior none = NSWindowCollectionBehaviorFullScreenNone;
    CHECK(floating.level != NSNormalWindowLevel && floating.collectionBehavior == primary && !green(floating).hidden);
    floating.level = NSNormalWindowLevel;
    CHECK(floating.collectionBehavior == none && green(floating).hidden);
    floating.fixtureModal = YES;
    notifyWindow(floating, NSWindowDidUpdateNotification);
    CHECK(!floating.isSheet && floating.collectionBehavior == primary && !green(floating).hidden);
    floating.fixtureModal = NO;
    floating.fixtureParent = parent; // A parent can be assigned before isSheet becomes true.
    notifyWindow(floating, NSWindowDidUpdateNotification);
    CHECK(!floating.isSheet && floating.collectionBehavior == primary && !green(floating).hidden);
    floating.fixtureParent = nil;
    notifyWindow(floating, NSWindowDidUpdateNotification);
    CHECK(floating.collectionBehavior == none && green(floating).hidden);
    floating.level = NSFloatingWindowLevel;
    CHECK(floating.collectionBehavior == primary && !green(floating).hidden);
}

static IMP priorBehavior, priorHidden;
static void peerBehavior(NSWindow *window, SEL cmd, NSWindowCollectionBehavior value) {
    ((void (*)(NSWindow *, SEL, NSWindowCollectionBehavior))priorBehavior)(window, cmd, value);
}
static void peerHidden(NSButton *button, SEL cmd, BOOL value) {
    ((void (*)(NSButton *, SEL, BOOL))priorHidden)(button, cmd, value);
}

// Displace a peer on the later window so the first owner's new setter must be
// unlinked. The previous configuration and all of its claims must survive.
static void checkRollback(Plugin p, D33Document *doc, D33FastDocument *fast) {
    NSArray *windows = NSApp.windows;
    BOOL docFirst = [windows indexOfObjectIdenticalTo:doc] < [windows indexOfObjectIdenticalTo:fast];
    D33Document *first = docFirst ? doc : fast, *last = docFirst ? fast : doc;
    NSWindowCollectionBehavior a = first.collectionBehavior, b = last.collectionBehavior;
    const NSWindowCollectionBehavior none = NSWindowCollectionBehaviorFullScreenNone;
    const char *both = "{\"disableNativeFullscreen\":true,\"hideGreenButton\":true}";
    const char *behaviorOnly = "{\"disableNativeFullscreen\":true,\"hideGreenButton\":false}";
    const char *hideOnly = "{\"disableNativeFullscreen\":false,\"hideGreenButton\":true}";
    SEL setter = @selector(setCollectionBehavior:);
    Class owner = docFirst ? D33FastDocument.class : NSWindow.class;
    Method early = class_getInstanceMethod(first.class, setter), late = class_getInstanceMethod(owner, setter);
    IMP original = method_getImplementation(early);
    CHECK(hookClass(owner, setter, (IMP)peerBehavior, &priorBehavior) == EW_OK);
    IMP displaced = method_setImplementation(late, priorBehavior);
    NSDictionary *disabled = snapshot(p);
    CHECK([disabled[@"state"] isEqual:@"disabled"] && [disabled[@"lastError"] isEqual:@0]);
    CHECK(p.enable(both) == EW_ERR_RUNTIME && [snapshot(p) isEqual:disabled]);
    CHECK(method_getImplementation(early) == original && first.collectionBehavior == a && last.collectionBehavior == b);
    CHECK(!green(first).hidden && !green(last).hidden);
    CHECK(p.enable(hideOnly) == EW_OK);
    NSDictionary *active = snapshot(p);
    CHECK([active[@"state"] isEqual:@"enabled"] && [active[@"lastError"] isEqual:@0]);
    CHECK(p.configure(behaviorOnly) == EW_ERR_RUNTIME && [snapshot(p) isEqual:active]);
    CHECK(method_getImplementation(early) == original && first.collectionBehavior == a && last.collectionBehavior == b);
    CHECK(green(first).hidden && green(last).hidden);
    method_setImplementation(late, displaced);
    CHECK(p.configure(behaviorOnly) == EW_OK && canRevertHooks() == EW_OK);
    revertHooks(); // Remove the peer from underneath D33 before releasing its claims.
    CHECK(p.disable() == EW_OK && first.collectionBehavior == a && last.collectionBehavior == b);

    last.fixtureZoom = [D33AuxiliaryButton new];
    [last.contentView addSubview:last.fixtureZoom];
    setter = @selector(setHidden:);
    early = class_getInstanceMethod(green(first).class, setter);
    late = class_getInstanceMethod(D33AuxiliaryButton.class, setter);
    original = method_getImplementation(early);
    CHECK(hookClass(D33AuxiliaryButton.class, setter, (IMP)peerHidden, &priorHidden) == EW_OK);
    displaced = method_setImplementation(late, priorHidden);
    disabled = snapshot(p);
    CHECK(p.enable(both) == EW_ERR_RUNTIME && [snapshot(p) isEqual:disabled]);
    CHECK(method_getImplementation(early) == original && first.collectionBehavior == a && last.collectionBehavior == b);
    CHECK(!green(first).hidden && !green(last).hidden);
    CHECK(p.enable(behaviorOnly) == EW_OK);
    active = snapshot(p);
    CHECK(p.configure(hideOnly) == EW_ERR_RUNTIME && [snapshot(p) isEqual:active]);
    CHECK(method_getImplementation(early) == original && !green(first).hidden && !green(last).hidden);
    CHECK((first.collectionBehavior & none) && (last.collectionBehavior & none));

    // A live eligibility change has no transaction caller: report the fault,
    // keep the sibling intact, then clear the error after a successful retry.
    last.level = NSFloatingWindowLevel;
    CHECK(p.configure(both) == EW_OK);
    last.level = NSNormalWindowLevel;
    NSDictionary *fault = snapshot(p);
    CHECK([fault[@"state"] isEqual:@"error"] && [fault[@"lastError"] intValue] == EW_ERR_RUNTIME);
    CHECK(last.collectionBehavior == b && !green(last).hidden && green(first).hidden && (first.collectionBehavior & none));
    CHECK(p.configure("{}") == EW_ERR_RUNTIME && [snapshot(p) isEqual:fault]);
    method_setImplementation(late, displaced);
    CHECK(p.configure("{}") == EW_OK && green(last).hidden && (last.collectionBehavior & none));
    active = snapshot(p);
    CHECK([active[@"state"] isEqual:@"enabled"] && [active[@"lastError"] isEqual:@0]);
    CHECK(canRevertHooks() == EW_OK);
    revertHooks();
    CHECK(p.disable() == EW_OK && first.collectionBehavior == a && last.collectionBehavior == b);
    CHECK(!green(first).hidden && !green(last).hidden && method_getImplementation(early) == original);
    [last.fixtureZoom removeFromSuperview];
    last.fixtureZoom = nil;
}

static void checkCapacity(Plugin p) {
    // Distinct owner methods exhaust the actual signed image's hook table.
    SEL sel = @selector(setCollectionBehavior:);
    Method base = class_getInstanceMethod(NSWindow.class, sel);
    NSMutableArray<NSWindow *> *documents = [NSMutableArray array];
    for (int i = 0; i < 64; ++i) {
        NSString *name = [NSString stringWithFormat:@"D33Capacity%d", i];
        Class cls = objc_allocateClassPair(D33Document.class, name.UTF8String, 0);
        CHECK(cls && class_addMethod(cls, sel, method_getImplementation(base), method_getTypeEncoding(base)));
        objc_registerClassPair(cls);
        NSWindow *w = makeWindow(cls, NSWindowCollectionBehaviorFullScreenPrimary);
        [w setContentSize:NSMakeSize(160, 60)];
        show(w);
        [documents addObject:w];
    }
    NSDictionary *before = snapshot(p);
    CHECK(p.enable(NULL) == EW_ERR_NOT_SUPPORTED && [snapshot(p) isEqual:before]);
    CHECK(p.enable("{\"disableNativeFullscreen\":false,\"hideGreenButton\":false}") == EW_OK);
    before = snapshot(p);
    CHECK(p.configure("{\"disableNativeFullscreen\":true}") == EW_ERR_NOT_SUPPORTED && [snapshot(p) isEqual:before]);
    for (NSWindow *w in documents) {
        CHECK(w.collectionBehavior == NSWindowCollectionBehaviorFullScreenPrimary && !green(w).hidden);
        CHECK(method_getImplementation(class_getInstanceMethod(w.class, sel)) == method_getImplementation(base));
        [w close];
    }
    CHECK(p.configure("{\"disableNativeFullscreen\":true}") == EW_OK && p.disable() == EW_OK);
}

static IMP displacedSetter;
static void foreignSetter(NSWindow *w, SEL cmd, NSWindowCollectionBehavior value) {
    ((void (*)(NSWindow *, SEL, NSWindowCollectionBehavior))displacedSetter)(w, cmd, value);
}

static void checkBlockedUnload(Plugin p, NSWindow *doc, NSWindow *other, NSWindow *panel) {
    NSWindowCollectionBehavior original = doc.collectionBehavior, originalPanel = panel.collectionBehavior;
    NSWindowCollectionBehavior latest = NSWindowCollectionBehaviorFullScreenAuxiliary | NSWindowCollectionBehaviorIgnoresCycle;
    CHECK(p.enable("{\"includePanels\":true,\"hideGreenButton\":true}") == EW_OK);
    other.collectionBehavior = latest;
    CHECK(green(doc).hidden && green(other).hidden && green(panel).hidden);
    CHECK(doc.collectionBehavior != original && other.collectionBehavior != latest && panel.collectionBehavior != originalPanel);
    Method method = class_getInstanceMethod(D33FastDocument.class, @selector(setCollectionBehavior:));
    displacedSetter = method_setImplementation(method, (IMP)foreignSetter);
    CHECK(p.unload() == EW_ERR_RUNTIME);
    CHECK(method_getImplementation(method) == (IMP)foreignSetter);
    CHECK(doc.collectionBehavior == original && other.collectionBehavior == latest && panel.collectionBehavior == originalPanel);
    CHECK(!green(doc).hidden && !green(other).hidden && !green(panel).hidden);
    NSDictionary *status = snapshot(p);
    CHECK([status[@"activeHooks"] integerValue] > 0 && [status[@"lastError"] intValue] == EW_ERR_RUNTIME);
    CHECK([status[@"metrics"][@"trackedObjects"] isEqual:@0] && [status[@"metrics"][@"observers"] isEqual:@0]);
    CHECK(p.enable(NULL) == EW_ERR_RUNTIME);
    doc.collectionBehavior = latest;
    notifyWindow(doc, NSWindowDidUpdateNotification);
    [other orderOut:nil];
    show(other);
    CHECK(doc.collectionBehavior == latest && other.collectionBehavior == latest && !green(other).hidden);
    CHECK(method_setImplementation(method, displacedSetter) == (IMP)foreignSetter);
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 4 || argc == 5);
        CHECK(getenv("MF_NO_ACTIVATE") && !strcmp(getenv("MF_NO_ACTIVATE"), "1"));
        [D33App sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        const NSWindowCollectionBehavior primary = NSWindowCollectionBehaviorFullScreenPrimary;
        const NSWindowCollectionBehavior auxiliary = NSWindowCollectionBehaviorFullScreenAuxiliary;
        const NSWindowCollectionBehavior none = NSWindowCollectionBehaviorFullScreenNone;
        const NSWindowCollectionBehavior extra = NSWindowCollectionBehaviorParticipatesInCycle;
        D33Document *doc = (D33Document *)makeWindow(D33Document.class, primary | extra);
        D33FastDocument *other = (D33FastDocument *)makeWindow(D33FastDocument.class, auxiliary);
        D33Document *floating = (D33Document *)makeWindow(D33Document.class, primary);
        floating.level = NSFloatingWindowLevel;
        D33Document *full = (D33Document *)makeWindow(D33Document.class, primary);
        NSWindow *panel = makeWindow(D33Panel.class, auxiliary);
        panel.level = NSFloatingWindowLevel;
        NSWindow *sheet = makeWindow(D33Document.class, primary);
        show(doc); show(other); show(panel); show(full); show(floating);
        full.fixtureFullScreen = YES;
        [other beginSheet:sheet completionHandler:nil];
        CHECK(sheet.isSheet);
        placeOffscreen(sheet);
        NSWindowCollectionBehavior sheetBehavior = sheet.collectionBehavior;
        // AppKit can remove the Zoom control entirely when attaching a sheet.
        NSButton *sheetButton = [sheet standardWindowButton:NSWindowZoomButton];
        BOOL sheetHidden = sheetButton.hidden;
        NSButton *button = green(doc);
        button.target = doc;
        button.action = @selector(fixtureClick:);
        green(other).hidden = YES;
        CHECK(doc.collectionBehavior == (primary | extra) && other.collectionBehavior == auxiliary);
        CHECK(!button.hidden && button.enabled && !green(panel).hidden && !green(full).hidden);

        Plugin ffs = openPlugin(argv[2], "com.macfoundry.ffs-zoom");
        CHECK(ffs.enable(NULL) == EW_OK);
        click(doc, NSEventModifierFlagOption, @selector(toggleFullScreen:));
        Plugin p = openPlugin(argv[1], D33_ID);
        char buf[4096];
        CHECK(p.probe("offscreen", buf, sizeof(buf)) == EW_OK);
        NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)]
            options:0 error:NULL];
        CHECK([identity[@"moduleId"] isEqual:@D33_ID] && [identity[@"challenge"] isEqual:@"offscreen"]);
        CHECK(p.enable("{\"hideGreenButton\":1}") == EW_ERR_INVALID_ARG);
        CHECK(p.enable(NULL) == EW_OK);
        CHECK(doc.collectionBehavior == (none | extra) && other.collectionBehavior == none);
        CHECK(button == green(doc) && green(other).hidden);
        click(doc, 0, @selector(zoom:));
        click(doc, NSEventModifierFlagOption, @selector(fixtureClick:));
        CHECK(panel.collectionBehavior == auxiliary && full.collectionBehavior == primary);
        CHECK(p.configure("{\"hideGreenButton\":true}") == EW_OK);
        CHECK(button.hidden && button.enabled && !green(panel).hidden);
        CHECK(![doc standardWindowButton:NSWindowCloseButton].hidden && ![doc standardWindowButton:NSWindowMiniaturizeButton].hidden);
        NSDictionary *before = snapshot(p);
        for (NSString *bad in @[@"[]", @"{", @"{\"hideGreenButton\":0}", @"{\"includePanels\":null}",
                @"{\"disableNativeFullscreen\":\"false\"}", @"{\"includePanels\":true,\"disableZoom\":true}"]) {
            CHECK(p.configure(bad.UTF8String) == EW_ERR_INVALID_ARG && [snapshot(p) isEqual:before]);
        }
        CHECK(p.configure("{\"includePanels\":true}") == EW_OK);
        notifyWindow(sheet, NSWindowDidUpdateNotification);
        CHECK(panel.collectionBehavior == none && green(panel).hidden);
        checkExclusions(floating, doc);
        CHECK(sheet.isSheet && sheet.collectionBehavior == sheetBehavior);
        CHECK([sheet standardWindowButton:NSWindowZoomButton] == sheetButton && sheetButton.hidden == sheetHidden);
        CHECK(full.collectionBehavior == primary && !green(full).hidden);
        [other endSheet:sheet];
        [sheet orderOut:nil];

        // Same-value and opposite-value host writes must both survive the claim.
        doc.collectionBehavior = auxiliary | NSWindowCollectionBehaviorIgnoresCycle;
        NSUInteger dropped = other.droppedWrites;
        other.collectionBehavior = none;
        CHECK(other.droppedWrites == dropped + 1);
        button.hidden = YES;
        green(other).hidden = NO;
        CHECK(doc.collectionBehavior == (none | NSWindowCollectionBehaviorIgnoresCycle) && green(other).hidden);
        CHECK(p.configure("{\"disableNativeFullscreen\":false}") == EW_OK);
        CHECK(doc.collectionBehavior == (auxiliary | NSWindowCollectionBehaviorIgnoresCycle));
        CHECK(other.collectionBehavior == none && panel.collectionBehavior == auxiliary && green(panel).hidden);
        CHECK(p.configure("{\"includePanels\":false}") == EW_OK && !green(panel).hidden && button.hidden);
        CHECK(p.configure("{\"hideGreenButton\":false}") == EW_OK && button.hidden && !green(other).hidden);
        button.hidden = NO;
        doc.collectionBehavior = primary | extra;
        other.collectionBehavior = auxiliary;
        click(doc, NSEventModifierFlagOption, @selector(toggleFullScreen:));
        CHECK(p.configure("{\"disableNativeFullscreen\":true,\"hideGreenButton\":true}") == EW_OK);
        full.fixtureFullScreen = NO;
        notifyWindow(full, NSWindowDidExitFullScreenNotification);
        CHECK(full.collectionBehavior == none && green(full).hidden);
        notifyWindow(full, NSWindowWillEnterFullScreenNotification);
        notifyWindow(full, NSWindowDidUpdateNotification);
        CHECK(full.collectionBehavior == primary && !green(full).hidden);
        full.fixtureFullScreen = YES;
        notifyWindow(full, NSWindowDidEnterFullScreenNotification);
        CHECK(full.collectionBehavior == primary && !green(full).hidden);
        full.fixtureFullScreen = NO;
        notifyWindow(full, NSWindowDidExitFullScreenNotification);
        [full orderOut:nil];
        CHECK(full.collectionBehavior == primary && !green(full).hidden);
        show(full);
        CHECK(full.collectionBehavior == none && green(full).hidden);
        CHECK(p.disable() == EW_OK && [snapshot(p)[@"activeHooks"] isEqual:@0]);
        CHECK(doc.collectionBehavior == (primary | extra) && other.collectionBehavior == auxiliary);
        CHECK(full.collectionBehavior == primary && !button.hidden && !green(other).hidden && !green(full).hidden);
        click(doc, NSEventModifierFlagOption, @selector(toggleFullScreen:));
        CHECK(p.enable(NULL) == EW_OK && button.hidden);

        Plugin traffic = {0};
        if (argc == 5) {
            traffic = openPlugin(argv[4], "com.macfoundry.traffic-lights-disabler");
            CHECK(traffic.enable(NULL) == EW_OK && !button.enabled);
            button.enabled = YES;
            CHECK(!button.enabled && button.hidden);
        }
        Plugin lights = openPlugin(argv[3], "com.macfoundry.stop-stoplight-light");
        CHECK(lights.enable(NULL) == EW_OK);
        CHECK(p.configure("{\"hideGreenButton\":false}") == EW_OK && button.hidden);
        CHECK(p.configure("{\"hideGreenButton\":true}") == EW_OK);
        CHECK(!closePlugin(p));
        CHECK(doc.collectionBehavior == (primary | extra) && button.hidden);
        // The peer still owns the same isHidden record after D33 has unmapped.
        button.hidden = NO;
        CHECK(button.hidden && !closePlugin(lights) && !button.hidden);
        if (traffic.image) CHECK(!button.enabled && !closePlugin(traffic) && button.enabled);
        click(doc, 0, @selector(zoom:));
        click(doc, NSEventModifierFlagOption, @selector(toggleFullScreen:));
        CHECK(!closePlugin(ffs));
        click(doc, 0, @selector(fixtureClick:));

        p = openPlugin(argv[1], D33_ID);
        [full orderOut:nil];
        checkRollback(p, doc, other);
        checkCapacity(p);
        checkBlockedUnload(p, doc, other, panel);
        BOOL resident = closePlugin(p);
        notifyWindow(doc, NSWindowDidUpdateNotification);
        doc.collectionBehavior = primary;
        button.hidden = YES;
        button.hidden = NO;
        CHECK(doc.collectionBehavior == primary && !button.hidden && button.enabled);
        [floating close]; [sheet close]; [panel close]; [full close]; [other close]; [doc close];
        printf("{\"architecture\":\"%s\",\"hostWrites\":true,\"ffsZoom\":true,\"sharedHidden\":true,"
               "\"subclassWrite\":true,\"exclusions\":true,\"setterRollback\":true,\"capacityRollback\":true,"
               "\"trafficLightsDisabler\":%s,\"blockedUnloadRestored\":true,\"stillResident\":%s}\n",
               [identity[@"architecture"] UTF8String], traffic.image ? "true" : "false", resident ? "true" : "false");
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
