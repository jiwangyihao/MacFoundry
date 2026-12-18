# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Traffic Lights Disabler admission, live configuration and offscreen AppKit lifecycle."""
from itertools import product
import json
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
DEFAULTS = {"disableClose": True, "disableMinimize": True, "disableZoom": True}


class TrafficLightsDisabler(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(ROOT / "Modules/TrafficLightsDisabler/module.json")

    def test_admission_and_coexistence_with_visibility_modules(self):
        module = self.module
        self.assertEqual(module["id"], "com.macfoundry.traffic-lights-disabler")
        self.assertEqual(module["entryDylib"], "libTrafficLightsDisabler.dylib")
        self.assertEqual(module["abiVersion"], 1)
        self.assertEqual(module["license"], "MPL-2.0")
        self.assertEqual(module["author"], "MacFoundry")
        self.assertEqual(module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(module["targets"], [{"bundleId": target, "minOsVersion": "14.0"}
                                                  for target in ("com.apple.TextEdit", "com.apple.Preview", HOST)])
        peers = [load_manifest_file(ROOT / "Modules" / name / "module.json")
                 for name in ("StopStoplightLight", "LessWidgets")]
        self.assertEqual(check_manifest_conflicts(module, peers), [])

    def test_independent_switches_and_partial_updates(self):
        schema = self.module["configSchema"]
        self.assertEqual(set(schema["properties"]), set(DEFAULTS))
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, schema), DEFAULTS)
        for flags in product((False, True), repeat=3):
            current = dict(zip(DEFAULTS, flags))
            for key in DEFAULTS:
                with self.subTest(current=current, toggle=key):
                    patch = {key: not current[key]}
                    self.assertEqual(validate_config(patch, schema, current), {**current, **patch})

    def test_reject_non_booleans_and_visibility_keys(self):
        schema = self.module["configSchema"]
        self.assertIs(schema["additionalProperties"], False)
        for key in DEFAULTS:
            for bad in (0, 1, 1.0, "true", None, [], {}):
                with self.subTest(key=key, value=bad), self.assertRaises(ManifestValidationError):
                    validate_config({key: bad}, schema)
        for key in ("hideButtons", "hideClose", "hideMinimize", "hideZoom", "enabled"):
            with self.subTest(key=key), self.assertRaises(ManifestValidationError):
                validate_config({"disableClose": False, key: True}, schema)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "Requires Apple silicon AppKit")
    def test_signed_slices_and_offscreen_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "TrafficLightsDisabler"
            build_package(package)  # Strict all-architecture signature, MH_BUNDLE, unloadable sections, ABI exports.
            source = root / "Host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in ARCHES:
                with self.subTest(arch=arch):
                    image = root / f"TrafficLightsDisabler-{arch}.dylib"
                    run("lipo", package / self.module["entryDylib"], "-thin", arch, "-output", image)
                    self.assertEqual(run("lipo", "-archs", image).split(), [arch])
                    run("codesign", "--verify", "--strict", image)
                    app = root / f"TrafficLightsHost-{arch}.app"
                    binary = app / "Contents/MacOS/TrafficLightsHost"
                    binary.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": binary.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    run("xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-fobjc-arc", "-fblocks",
                        "-Wall", "-Wextra", "-Werror", "-mmacosx-version-min=14.0", "-I", ROOT / "SDK/include",
                        "-I", ROOT / "Modules/NoShadows", source, "-framework", "AppKit", "-o", binary)
                    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
                    run("codesign", "--verify", "--strict", app)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("arm64e built and verified; host disallows arm64e execution")
                    result = subprocess.run([binary, image], text=True, capture_output=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    receipt = json.loads(result.stdout)
                    self.assertEqual(receipt["architecture"], arch)
                    self.assertIs(receipt["stillResident"], False)
                    print(result.stdout.strip())


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "CooperativeHooks.h"

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Host.m:%d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(op) __typeof__(&ew_module_##op##_v1) op = dlsym(image, "ew_module_" #op "_v1"); CHECK(op)

@interface HostApp : NSApplication
@property NSUInteger windowScans;
@end
@implementation HostApp
- (NSArray<NSWindow *> *)windows { self.windowScans++; return [super windows]; }
@end

// Keep titled windows offscreen even when AppKit normally constrains their frames.
@interface Document : NSWindow
@property NSUInteger lookups;
@property BOOL fullScreenStyle;
@property(strong) NSButton *customMinimize;
@property(strong) NSButton *customZoom;
@end
@implementation Document
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
- (NSWindowStyleMask)styleMask {
    // Exercise the full-screen transition without creating or switching a desktop Space.
    return [super styleMask] | (self.fullScreenStyle ? NSWindowStyleMaskFullScreen : 0);
}
- (NSButton *)standardWindowButton:(NSWindowButton)kind {
    self.lookups++;
    if (kind == NSWindowMiniaturizeButton && self.customMinimize) return self.customMinimize;
    if (kind == NSWindowZoomButton && self.customZoom) return self.customZoom;
    return [super standardWindowButton:kind];
}
@end

@interface Palette : NSPanel
@end
@implementation Palette
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

static NSWindow *makeWindow(Class cls) {
    NSWindow *window = [[cls alloc] initWithContentRect:NSMakeRect(-30000, -30000, 420, 260)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable |
                  NSWindowStyleMaskResizable backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    // AppKit can constrain titled windows while ordering them or attaching a sheet.
    // Keep them invisible and non-interactive even during that initial placement.
    window.alphaValue = 0;
    window.ignoresMouseEvents = YES;
    window.animationBehavior = NSWindowAnimationBehaviorNone;
    window.hidesOnDeactivate = NO;
    window.level = NSNormalWindowLevel;
    return window;
}

static void placeOffscreen(NSWindow *window) {
    NSArray<NSScreen *> *screens = NSScreen.screens;
    NSRect desktop = NSZeroRect;
    for (NSScreen *screen in screens) desktop = NSUnionRect(desktop, screen.frame);
    // Moving an attached sheet directly clamps it to the display. Translate
    // the parent instead so AppKit moves the entire window group together.
    NSWindow *root = window.sheetParent ?: window;
    NSRect frame = root.frame;
    frame.origin = NSMakePoint(NSMaxX(desktop) + 1024, NSMinY(desktop) + 100);
    if (window.isSheet) frame.origin.x += NSWidth(desktop) + 1024;
    [root setFrame:frame display:NO];
    CHECK(window.visible && window.alphaValue == 0 && window.ignoresMouseEvents);
    for (NSScreen *screen in screens) {
        if (NSIntersectsRect(window.frame, screen.frame) || NSIntersectsRect(root.frame, screen.frame)) {
            NSLog(@"%@ sheet=%d requested=%@ actual=%@ screen=%@", window.class, window.isSheet,
                  NSStringFromRect(frame), NSStringFromRect(window.frame), NSStringFromRect(screen.frame));
            exit(1);
        }
    }
}

static void show(NSWindow *window) {
    [window orderBack:nil];
    placeOffscreen(window);
}

static void update(NSWindow *window) {
    [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:window];
}

static __typeof__(&ew_module_status_v1) status;
static NSDictionary *snapshot(void) {
    char buf[4096];
    CHECK(status(buf, sizeof(buf)) == EW_OK);
    return [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)] options:0 error:NULL];
}

static void checkMetrics(NSWindow *window, BOOL close, BOOL minimize, BOOL zoom) {
    NSDictionary *metrics = snapshot()[@"metrics"];
    NSArray *windows = metrics[@"windows"];
    CHECK(windows.count == 1);
    NSDictionary *row = windows.firstObject;
    CHECK([row[@"windowNumber"] isEqual:@(window.windowNumber)]);
    CHECK([row[@"closeDisabled"] isEqual:@(close)] && [row[@"minimizeDisabled"] isEqual:@(minimize)]);
    CHECK([row[@"zoomDisabled"] isEqual:@(zoom)]);
    CHECK([metrics[@"disabledButtonCount"] isEqual:@(close + minimize + zoom)]);
}

// Different concrete setter owners let the second install fail after the first
// succeeded. The same-value fast path must not swallow the host's latest NO.
@interface CountingButton : NSButton
@property NSUInteger writes;
@property(copy) dispatch_block_t onDisable;
@end
@implementation CountingButton
- (void)setEnabled:(BOOL)value {
    self.writes++;
    if (self.enabled != value) [super setEnabled:value];
    if (!value && self.onDisable) {
        dispatch_block_t action = self.onDisable;
        self.onDisable = nil;
        action();
    }
}
@end
@interface PeerButton : NSButton
@end
@implementation PeerButton
- (void)setEnabled:(BOOL)value { [super setEnabled:value]; }
@end
static IMP previousPeer;
static void peerSetter(id receiver, SEL cmd, BOOL value) {
    ((void (*)(id, SEL, BOOL))previousPeer)(receiver, cmd, value);
}

static void checkRollback(Document *window, NSWindow *sibling, __typeof__(&ew_module_configure_v1) configure,
                          __typeof__(&ew_module_unload_v1) unload) {
    NSButton *red = [window standardWindowButton:NSWindowCloseButton];
    CHECK(configure("{\"disableClose\":true,\"disableMinimize\":false,\"disableZoom\":false}") == EW_OK);
    CountingButton *yellow = [CountingButton new];
    PeerButton *green = [PeerButton new];
    [window.contentView addSubview:yellow];
    [window.contentView addSubview:green];
    window.customMinimize = yellow;
    window.customZoom = green;
    yellow.enabled = green.enabled = YES;
    Method first = class_getInstanceMethod(CountingButton.class, @selector(setEnabled:));
    Method second = class_getInstanceMethod(PeerButton.class, @selector(setEnabled:));
    IMP original = method_getImplementation(first);
    CHECK(hookClass(PeerButton.class, @selector(setEnabled:), (IMP)peerSetter, &previousPeer) == EW_OK);
    IMP installed = method_setImplementation(second, previousPeer);
    NSDictionary *before = snapshot();
    const char *patch = "{\"disableClose\":false,\"disableMinimize\":true,\"disableZoom\":true}";
    CHECK(configure(patch) == EW_ERR_RUNTIME);
    CHECK([snapshot() isEqual:before] && method_getImplementation(first) == original);
    CHECK(!red.enabled && yellow.enabled && green.enabled);
    red.enabled = YES;
    CHECK(!red.enabled);
    method_setImplementation(second, installed);
    show(sibling);
    NSButton *siblingZoom = [sibling standardWindowButton:NSWindowZoomButton];
    siblingZoom.enabled = YES;
    yellow.onDisable = ^{ [sibling orderOut:nil]; };
    CHECK(configure(patch) == EW_OK);
    CHECK(!sibling.visible && siblingZoom.enabled);
    CHECK(red.enabled && !yellow.enabled && !green.enabled);
    CHECK(canRevertHooks() == EW_OK);
    revertHooks();  // The peer can leave from below the module's setter.
    green.enabled = YES;
    CHECK(!green.enabled);

    NSUInteger writes = yellow.writes;
    for (int i = 0; i < 64; ++i) update(window);
    CHECK(yellow.writes == writes);
    yellow.enabled = NO;
    before = snapshot();
    installed = method_setImplementation(first, original);
    CHECK(configure("{\"disableMinimize\":false}") == EW_ERR_RUNTIME);
    CHECK(unload() == EW_ERR_RUNTIME && [snapshot() isEqual:before]);
    method_setImplementation(first, installed);
    CHECK(configure("{\"disableMinimize\":false,\"disableZoom\":false}") == EW_OK);
    CHECK(!yellow.enabled && green.enabled);

    // Keep the window visible through both events. An ordinary refresh must
    // not cancel the pending close, even before orderOut: takes effect.
    show(sibling);
    yellow.enabled = siblingZoom.enabled = YES;
    yellow.onDisable = ^{
        NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
        [center postNotificationName:NSWindowWillCloseNotification object:sibling];
        [center postNotificationName:NSWindowDidChangeOcclusionStateNotification object:sibling];
    };
    CHECK(configure(patch) == EW_OK);
    CHECK(!yellow.enabled && !green.enabled && sibling.visible && siblingZoom.enabled);
    [sibling orderOut:nil];
    window.customMinimize = window.customZoom = nil;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 2);
        HostApp *app = (HostApp *)[HostApp sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        Document *doc = (Document *)makeWindow(Document.class);
        Document *other = (Document *)makeWindow(Document.class);
        Document *sheet = (Document *)makeWindow(Document.class);
        NSWindow *panel = makeWindow(Palette.class);
        NSWindow *floating = makeWindow(Document.class);
        NSWindow *late = makeWindow(Document.class);
        floating.level = NSFloatingWindowLevel;
        show(doc); show(other); show(panel); show(floating);
        [other beginSheet:sheet completionHandler:nil];
        CHECK(sheet.isSheet);
        placeOffscreen(sheet);
        NSButton *red = [doc standardWindowButton:NSWindowCloseButton];
        NSButton *yellow = [doc standardWindowButton:NSWindowMiniaturizeButton];
        NSButton *green = [doc standardWindowButton:NSWindowZoomButton];
        NSButton *panelClose = [panel standardWindowButton:NSWindowCloseButton];
        NSButton *floatingClose = [floating standardWindowButton:NSWindowCloseButton];
        NSButton *lateClose = [late standardWindowButton:NSWindowCloseButton];
        NSButton *custom = [NSButton buttonWithTitle:@"Save" target:nil action:NULL];
        [doc.contentView addSubview:custom];
        red.enabled = yellow.enabled = green.enabled = YES;
        panelClose.enabled = floatingClose.enabled = lateClose.enabled = YES;
        yellow.hidden = YES;
        CHECK(red.enabled && yellow.enabled && green.enabled && !red.hidden && yellow.hidden && !green.hidden);
        CHECK(!late.visible && panel.level == NSNormalWindowLevel && floating.level == NSFloatingWindowLevel);
        NSUInteger sheetLookups = sheet.lookups;

        void *image = dlopen(argv[1], RTLD_LOCAL | RTLD_NOW);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        LOAD(descriptor); LOAD(probe); LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable); LOAD(unload);
        status = dlsym(image, "ew_module_status_v1");
        CHECK(status && !strcmp(descriptor()->module_id, "com.macfoundry.traffic-lights-disabler"));
        char buf[4096];
        CHECK(probe("traffic-fixture", buf, sizeof(buf)) == EW_OK);
        NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)]
            options:0 error:NULL];
        CHECK([identity[@"challenge"] isEqual:@"traffic-fixture"] && [identity[@"moduleId"] isEqual:@(descriptor()->module_id)]);
        ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), "com.apple.TextEdit", argv[0],
            EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC};
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
        CHECK(init(&ctx) == EW_OK);
        CHECK(enable("{\"disableClose\":1}") == EW_ERR_INVALID_ARG && red.enabled);
        CHECK(enable(NULL) == EW_OK);
        CHECK(!red.enabled && !yellow.enabled && !green.enabled && custom.enabled);
        CHECK(!red.hidden && yellow.hidden && !green.hidden);
        update(panel); update(floating); update(sheet);
        CHECK(panelClose.enabled && floatingClose.enabled && lateClose.enabled && sheet.lookups == sheetLookups);
        NSUInteger scans = app.windowScans, lookups = doc.lookups;
        for (int i = 0; i < 64; ++i) update(doc);
        CHECK(app.windowScans == scans && doc.lookups == lookups);
        [other endSheet:sheet];
        [sheet orderOut:nil];
        [other orderOut:nil];
        checkMetrics(doc, YES, YES, YES);

        NSDictionary *initial = snapshot();
        for (NSString *bad in @[@"[]", @"{", @"{\"disableZoom\":0}", @"{\"disableClose\":null}",
                @"{\"disableMinimize\":\"true\"}", @"{\"disableZoom\":false,\"hideButtons\":true}"]) {
            CHECK(configure(bad.UTF8String) == EW_ERR_INVALID_ARG && [snapshot() isEqual:initial]);
        }
        yellow.hidden = NO;
        red.hidden = YES;
        CHECK(configure("{\"disableClose\":false}") == EW_OK);
        CHECK(red.enabled && !yellow.enabled && !green.enabled);
        checkMetrics(doc, NO, YES, YES);
        CHECK(configure("{\"disableMinimize\":false}") == EW_OK);
        CHECK(red.enabled && yellow.enabled && !green.enabled);
        checkMetrics(doc, NO, NO, YES);
        CHECK(configure("{\"disableZoom\":false}") == EW_OK);
        CHECK(red.enabled && yellow.enabled && green.enabled && red.hidden && !yellow.hidden && !green.hidden);
        checkMetrics(doc, NO, NO, NO);
        green.enabled = NO;
        checkMetrics(doc, NO, NO, YES);  // The host, not a module switch, disabled Zoom.
        const char *all = "{\"disableClose\":true,\"disableMinimize\":true,\"disableZoom\":true}";
        CHECK(configure(all) == EW_OK);
        red.enabled = NO;       // Same as the forced value, different from the original request.
        yellow.enabled = NO;
        yellow.enabled = YES;
        green.enabled = YES;    // Opposite of its initial preference.
        CHECK(!red.enabled && !yellow.enabled && !green.enabled);
        CHECK(disable() == EW_OK && !red.enabled && yellow.enabled && green.enabled);
        CHECK(red.hidden && !yellow.hidden && !green.hidden && [snapshot()[@"activeHooks"] integerValue] == 0);
        red.enabled = YES;
        CHECK(enable(NULL) == EW_OK);

        show(late);
        CHECK(!lateClose.enabled);
        late.level = NSFloatingWindowLevel;
        CHECK(lateClose.enabled);
        late.level = NSNormalWindowLevel;
        CHECK(!lateClose.enabled);
        [late orderOut:nil];
        CHECK(lateClose.enabled);
        NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
        [center postNotificationName:NSWindowWillEnterFullScreenNotification object:doc];
        CHECK(!(doc.styleMask & NSWindowStyleMaskFullScreen) && red.enabled && yellow.enabled && green.enabled);
        update(doc);
        CHECK(red.enabled && yellow.enabled && green.enabled);
        CHECK([snapshot()[@"metrics"][@"windows"] count] == 0);
        doc.fullScreenStyle = YES;
        [center postNotificationName:NSWindowDidEnterFullScreenNotification object:doc];
        update(doc);
        CHECK(red.enabled && yellow.enabled && green.enabled);
        doc.fullScreenStyle = NO;
        [center postNotificationName:NSWindowDidExitFullScreenNotification object:doc];
        CHECK(!red.enabled && !yellow.enabled && !green.enabled);
        checkMetrics(doc, YES, YES, YES);

        checkRollback(doc, late, configure, unload);
        CHECK(configure(all) == EW_OK);
        CHECK(!red.enabled && !yellow.enabled && !green.enabled);
        green.enabled = NO;
        CHECK(unload() == EW_OK && red.enabled && yellow.enabled && !green.enabled);
        CHECK(red.hidden && !yellow.hidden && !green.hidden && [snapshot()[@"activeHooks"] integerValue] == 0);
        CHECK(dlclose(image) == 0);
        void *resident = dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD);
        if (resident) dlclose(resident);
        green.enabled = YES;
        update(doc);
        CHECK(red.enabled && yellow.enabled && green.enabled && red.hidden);
        [late close]; [floating close]; [panel close]; [sheet close]; [other close]; [doc close];
        printf("{\"architecture\":\"%s\",\"stillResident\":%s}\n", [identity[@"architecture"] UTF8String],
               resident ? "true" : "false");
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
