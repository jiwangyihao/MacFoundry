# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""LightWin admission, AppKit restoration and coexistence in an owned offscreen host."""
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

MODULE = ROOT / "Modules/LightWin"
FIXTURE = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"borderless": True, "shadowless": True, "movableByBackground": True, "preserveTabs": True}
ARCHES = ("arm64", "arm64e")


class LightWinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.package["configSchema"]

    def test_package_contract(self):
        self.assertEqual(self.package["id"], "com.macfoundry.light-win")
        self.assertEqual(self.package["entryDylib"], "libLightWin.dylib")
        self.assertEqual(self.package["abiVersion"], 1)
        self.assertEqual(self.package["license"], "MPL-2.0")
        self.assertEqual(self.package["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(self.package["capabilities"], ["observe", "hook_window", "config_ipc"])

    def test_exact_target_allowlist(self):
        self.assertCountEqual(self.package["targets"], [{"bundleId": target, "minOsVersion": "14.0"}
                                                       for target in ("com.apple.Terminal", FIXTURE)])

    def test_incremental_configuration(self):
        self.assertEqual(set(self.schema["properties"]), set(DEFAULTS))
        self.assertEqual(self.package["defaultConfig"], DEFAULTS)
        current = validate_config({}, self.schema)
        self.assertEqual(current, DEFAULTS)
        for value in (False, True):
            for key in DEFAULTS:
                patch = {key: value}
                updated = validate_config(patch, self.schema, current)
                self.assertEqual(updated, {**current, **patch})
                self.assertIs(updated[key], value)
                current = updated

    def test_strict_boolean_patches(self):
        for key in DEFAULTS:
            for wrong in (0, 1, 0.5, "true", "false", None, [], {}):
                with self.subTest(key=key, wrong=wrong), self.assertRaises(ManifestValidationError):
                    validate_config({key: wrong}, self.schema, DEFAULTS)
        for patch in ([], "", False, {"borderless": False, "hideShadow": True}, {"preservetabs": True}):
            with self.subTest(patch=patch), self.assertRaises(ManifestValidationError):
                validate_config(patch, self.schema, DEFAULTS)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() in ARCHES, "requires Apple silicon AppKit")
    def test_offscreen_lifecycle_and_coexistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = []
            for name in ("LightWin", "NoShadows", "NoTitleBarTerminal"):
                subprocess.run(["make", "-C", ROOT / "Modules" / name, f"OUT_DIR={root}"], check=True)
                image = root / f"lib{name}.dylib"
                self.assertCountEqual(subprocess.check_output(["lipo", "-archs", image], text=True).split(), ARCHES)
                subprocess.run(["codesign", "--verify", "--strict", "--all-architectures", image], check=True)
                images.append(image)
            for arch in ARCHES:
                with self.subTest(arch=arch):
                    slices = []
                    for image in images:
                        thin = root / f"{image.stem}-{arch}.dylib"
                        subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                        subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                        slices.append(thin)
                    app = root / f"LightWinFixture-{arch}.app"
                    binary = app / "Contents/MacOS/LightWinFixture"
                    binary.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": FIXTURE, "CFBundleExecutable": binary.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                                    "-fobjc-arc", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include",
                                    "-I", ROOT / "Modules/NoShadows",
                                    "-x", "objective-c", "-", "-framework", "AppKit", "-o", binary],
                                   input=APPKIT_HOST, text=True, check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", app], check=True)
                    subprocess.run([binary, arch, *slices], check=True, timeout=30,
                                   env={**os.environ, "MF_NO_ACTIVATE": "1"})


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <objc/runtime.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "CooperativeHooks.h"

#define LW_REQUIRE(expr) do { if (!(expr)) { fprintf(stderr, "%s:%d: %s\n", __func__, __LINE__, #expr); exit(1); } } while (0)

static NSPoint lwOrigin;
static const NSWindowStyleMask lwStyle = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
    NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable;
static const NSWindowStyleMask lwFull = NSWindowStyleMaskFullSizeContentView;

// AppKit can propose a display-relative frame when first ordering a window or attaching a sheet.
static NSRect lwConstrain(NSRect frame) {
    for (NSScreen *screen in NSScreen.screens) {
        if (NSIntersectsRect(frame, screen.frame)) {
            frame.origin = lwOrigin;
            break;
        }
    }
    return frame;
}

@interface LWOffscreenWindow : NSWindow
@end
@implementation LWOffscreenWindow
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return lwConstrain(rect); }
- (void)setFrame:(NSRect)frame display:(BOOL)display { [super setFrame:lwConstrain(frame) display:display]; }
// Sheet presentation can try to restore opacity and input independently of its parent.
- (void)setAlphaValue:(CGFloat)value { (void)value; [super setAlphaValue:0]; }
- (void)setIgnoresMouseEvents:(BOOL)value { (void)value; [super setIgnoresMouseEvents:YES]; }
@end

@interface LWOffscreenPanel : NSPanel
@end
@implementation LWOffscreenPanel
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return lwConstrain(rect); }
- (void)setFrame:(NSRect)frame display:(BOOL)display { [super setFrame:lwConstrain(frame) display:display]; }
@end

// A setter on NSWindow alone would never observe these same-value host requests.
@interface LWHostWindow : LWOffscreenWindow
@end
@implementation LWHostWindow
- (void)setStyleMask:(NSWindowStyleMask)value { if (self.styleMask != value) [super setStyleMask:value]; }
- (void)setTitleVisibility:(NSWindowTitleVisibility)value {
    if (self.titleVisibility != value) [super setTitleVisibility:value];
}
- (void)setHasShadow:(BOOL)value { if (self.hasShadow != value) [super setHasShadow:value]; }
- (void)setMovableByWindowBackground:(BOOL)value {
    if (self.movableByWindowBackground != value) [super setMovableByWindowBackground:value];
}
@end

static IMP lwPriorShadow;
static void lwForwardShadow(NSWindow *window, SEL cmd, BOOL value) {
    ((void (*)(NSWindow *, SEL, BOOL))lwPriorShadow)(window, cmd, value);
}

#define lwOffscreen(w) lwOffscreenAt(w, __LINE__)
static void lwOffscreenAt(NSWindow *w, int caller) {
    LW_REQUIRE(w.alphaValue == 0 && w.ignoresMouseEvents);
    for (NSScreen *screen in NSScreen.screens) {
        if (NSIntersectsRect(w.frame, screen.frame)) {
            fprintf(stderr, "line %d: %s screen intersection: %s\n", caller, object_getClassName(w),
                    NSStringFromRect(w.frame).UTF8String);
            exit(1);
        }
    }
}

static void lwPump(void) {
    [NSRunLoop.mainRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.01]];
    [NSApp updateWindows];
}

static NSButton *lwAwaitProxy(NSWindow *w, BOOL visible) {
    NSButton *proxy = [w standardWindowButton:NSWindowDocumentIconButton];
    if (proxy && (!visible || !proxy.hidden)) return proxy;
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:2];
    [w display];
    while ((!proxy || (visible && proxy.hidden)) && deadline.timeIntervalSinceNow > 0) @autoreleasepool {
        lwPump();
        proxy = [w standardWindowButton:NSWindowDocumentIconButton];
    }
    return proxy;
}

static NSWindow *lwDocument(Class cls, NSURL *url, BOOL order) {
    NSWindow *w = [[cls alloc] initWithContentRect:NSMakeRect(lwOrigin.x, lwOrigin.y, 460, 240)
        styleMask:lwStyle backing:NSBackingStoreBuffered defer:NO];
    w.releasedWhenClosed = NO;
    w.animationBehavior = NSWindowAnimationBehaviorNone;
    w.alphaValue = 0;
    w.ignoresMouseEvents = YES;
    w.level = NSNormalWindowLevel;
    w.title = @"LightWin fixture";
    if (url) w.representedURL = url;
    w.hasShadow = YES;
    w.movableByWindowBackground = NO;
    w.titlebarAppearsTransparent = NO;
    w.titleVisibility = NSWindowTitleVisible;
    [w setFrameOrigin:lwOrigin];
    lwOffscreen(w);
    if (order) {
        [w orderBack:nil];
        [w setFrameOrigin:lwOrigin];
        lwOffscreen(w);
        LW_REQUIRE(w.visible);
        if (url) {
            NSButton *proxy = lwAwaitProxy(w, NO);
            LW_REQUIRE(proxy);
            proxy.hidden = NO; // Establish the preference once, before any module is enabled.
        }
    }
    return w;
}

static NSArray *lwAppearance(NSWindow *w) {
    return @[@(w.styleMask), @(w.titleVisibility), @(w.titlebarAppearsTransparent), @(w.tabbingMode),
        @(w.movableByWindowBackground), @(w.hasShadow), @([w standardWindowButton:NSWindowCloseButton].hidden),
        @([w standardWindowButton:NSWindowMiniaturizeButton].hidden), @([w standardWindowButton:NSWindowZoomButton].hidden)];
}

static void lwCheckWindow(NSWindow *w, BOOL borderless, BOOL drag, BOOL shadow) {
    lwOffscreen(w);
    LW_REQUIRE(w.styleMask == (lwStyle | (borderless ? lwFull : 0)));
    LW_REQUIRE(w.titleVisibility == (borderless ? NSWindowTitleHidden : NSWindowTitleVisible));
    LW_REQUIRE(w.titlebarAppearsTransparent == borderless && [w.title isEqual:@"LightWin fixture"]);
    LW_REQUIRE(w.movableByWindowBackground == drag && w.hasShadow == shadow);
    for (NSWindowButton kind = NSWindowCloseButton; kind <= NSWindowZoomButton; ++kind) {
        NSButton *button = [w standardWindowButton:kind];
        LW_REQUIRE(button && button.hidden == borderless);
    }
    if (w.representedURL) {
        NSButton *proxy = borderless ? [w standardWindowButton:NSWindowDocumentIconButton] : lwAwaitProxy(w, YES);
        LW_REQUIRE(borderless ? (!proxy || proxy.hidden) : (proxy && !proxy.hidden));
    }
}

typedef struct {
    void *image;
    const char *path;
    __typeof__(&ew_module_init_v1) init;
    __typeof__(&ew_module_enable_v1) enable;
    __typeof__(&ew_module_configure_v1) configure;
    __typeof__(&ew_module_status_v1) status;
    __typeof__(&ew_module_disable_v1) disable;
    __typeof__(&ew_module_unload_v1) unload;
} LWModule;

static NSDictionary *lwJSON(const char *buffer) {
    return [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buffer length:strlen(buffer)]
        options:0 error:NULL];
}

static LWModule lwOpen(const char *path, const char *identifier, const char *arch) {
    LWModule m = {.path = path, .image = dlopen(path, RTLD_NOW | RTLD_LOCAL)};
    if (!m.image) fprintf(stderr, "%s\n", dlerror());
    LW_REQUIRE(m.image);
#define LW_LOAD(fn) m.fn = dlsym(m.image, "ew_module_" #fn "_v1"); LW_REQUIRE(m.fn)
    LW_LOAD(init); LW_LOAD(enable); LW_LOAD(configure); LW_LOAD(status); LW_LOAD(disable); LW_LOAD(unload);
#undef LW_LOAD
    __typeof__(&ew_module_descriptor_v1) descriptor = dlsym(m.image, "ew_module_descriptor_v1");
    __typeof__(&ew_module_probe_v1) probe = dlsym(m.image, "ew_module_probe_v1");
    LW_REQUIRE(descriptor && probe);
    const ew_module_manifest_v1_t *desc = descriptor();
    LW_REQUIRE(desc->abi_version == EW_MODULE_SDK_ABI_VERSION && !strcmp(desc->module_id, identifier));
    LW_REQUIRE(desc->capabilities == (EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC));
    char buffer[8192];
    LW_REQUIRE(probe("light-win", buffer, sizeof(buffer)) == EW_OK);
    NSDictionary *info = lwJSON(buffer);
    LW_REQUIRE([info[@"architecture"] isEqual:@(arch)] && [info[@"moduleId"] isEqual:@(identifier)]);
    ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
        NSBundle.mainBundle.bundleIdentifier.UTF8String, NSBundle.mainBundle.executablePath.fileSystemRepresentation,
        desc->capabilities};
    if (!strcmp(identifier, "com.macfoundry.light-win")) {
        LW_REQUIRE(!strcmp(desc->target_bundle_id, "com.apple.Terminal"));
        LW_REQUIRE(m.enable(NULL) == EW_ERR_NOT_INITIALIZED);
        ctx.target_bundle_id = "com.apple.TextEdit";
        LW_REQUIRE(m.init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = "com.apple.Terminal"; // Not this executable's bundle identifier.
        LW_REQUIRE(m.init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
        ctx.granted_capabilities &= ~EW_CAP_HOOK_WINDOW;
        LW_REQUIRE(m.init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.granted_capabilities = desc->capabilities;
    }
    LW_REQUIRE(m.init(&ctx) == EW_OK);
    return m;
}

static void lwClose(LWModule m) {
    LW_REQUIRE(m.unload() == EW_OK);
    LW_REQUIRE(dlclose(m.image) == 0);
    LW_REQUIRE(dlopen(m.path, RTLD_NOW | RTLD_NOLOAD) == NULL);
}

static NSDictionary *lwStatus(LWModule m, NSString *state) {
    char buffer[16384];
    LW_REQUIRE(m.status(buffer, sizeof(buffer)) == EW_OK);
    NSDictionary *report = lwJSON(buffer);
    LW_REQUIRE([report[@"state"] isEqual:state]);
    return report;
}

static NSDictionary *lwRow(NSDictionary *status, NSWindow *w) {
    for (NSDictionary *row in status[@"metrics"][@"windows"])
        if ([row[@"windowNumber"] isEqual:@(w.windowNumber)]) return row;
    return nil;
}

static void lwLifecycle(const char *path, const char *arch, NSURL *url) {
    NSWindow *w = lwDocument(LWHostWindow.class, url, YES);
    NSWindow *panel = lwDocument(LWOffscreenPanel.class, nil, YES);
    NSWindow *floating = lwDocument(LWOffscreenWindow.class, nil, YES);
    floating.level = NSFloatingWindowLevel;
    NSWindow *parent = lwDocument(LWOffscreenWindow.class, nil, YES);
    NSWindow *sheet = lwDocument(LWOffscreenWindow.class, nil, NO);
    [parent beginSheet:sheet completionHandler:nil];
    [parent setFrameOrigin:lwOrigin];
    lwOffscreen(parent);
    LW_REQUIRE(sheet.isSheet && ![sheet isKindOfClass:NSPanel.class]);
    lwOffscreen(sheet);
    NSArray *sheetBefore = lwAppearance(sheet), *panelBefore = lwAppearance(panel), *floatingBefore = lwAppearance(floating);
    NSView *content = w.contentView;
    NSWindowTabbingMode tabbing = w.tabbingMode;
    lwCheckWindow(w, NO, NO, YES);
    LWModule m = lwOpen(path, "com.macfoundry.light-win", arch);
    LW_REQUIRE(m.enable("{\"borderless\":1}") == EW_ERR_INVALID_ARG);
    LW_REQUIRE(m.configure("{\"shadowless\":false}") == EW_OK);
    lwCheckWindow(w, NO, NO, YES);
    Method order = class_getInstanceMethod(NSWindow.class, @selector(orderWindow:relativeTo:));
    IMP before = method_getImplementation(order);
    // Break the shadow setter chain so enable fails after hiding the document title.
    Method shadow = class_getInstanceMethod(LWHostWindow.class, @selector(setHasShadow:));
    LW_REQUIRE(hookClass(LWHostWindow.class, @selector(setHasShadow:), (IMP)lwForwardShadow, &lwPriorShadow) == EW_OK);
    LW_REQUIRE(method_setImplementation(shadow, lwPriorShadow) == (IMP)lwForwardShadow);
    LW_REQUIRE(m.enable("{\"shadowless\":true}") == EW_ERR_RUNTIME);
    NSDictionary *rolledBack = lwStatus(m, @"disabled");
    LW_REQUIRE([rolledBack[@"lastError"] isEqual:@(EW_OK)] && [rolledBack[@"activeHooks"] isEqual:@0]);
    LW_REQUIRE([rolledBack[@"configuration"][@"shadowless"] isEqual:@NO]);
    LW_REQUIRE(method_getImplementation(order) == before);
    LW_REQUIRE([w.representedURL isEqual:url]);
    lwCheckWindow(w, NO, NO, YES);
    // Draw the restored proxy, then force vibrancy on re-enable before any
    // simulated full-screen notifications or sheet teardown.
    [w display];
    LW_REQUIRE(m.enable("{}") == EW_OK);
    [w display]; // No intervening layout or run-loop turn before AppKit's vibrancy pass.
    lwCheckWindow(w, YES, YES, YES);
    LW_REQUIRE([w.representedURL isEqual:url]);
    LW_REQUIRE(method_setImplementation(shadow, (IMP)lwForwardShadow) == lwPriorShadow);
    LW_REQUIRE(canRevertHooks() == EW_OK);
    revertHooks();
    LW_REQUIRE(m.configure("{\"shadowless\":true}") == EW_OK);
    lwCheckWindow(w, YES, YES, NO);
    NSDictionary *active = lwStatus(m, @"enabled");
    NSDictionary *row = lwRow(active, w);
    LW_REQUIRE([row[@"hiddenButtons"] isEqual:@3] && [row[@"documentIconHidden"] boolValue]);
    LW_REQUIRE(!lwRow(active, sheet) && !lwRow(active, panel) && !lwRow(active, floating));
    LW_REQUIRE([lwAppearance(sheet) isEqual:sheetBefore] && [lwAppearance(panel) isEqual:panelBefore]);
    LW_REQUIRE([lwAppearance(floating) isEqual:floatingBefore]);
    for (NSString *patch in @[@"{\"borderless\":false,\"unknown\":true}", @"{\"shadowless\":0}",
            @"{\"movableByBackground\":\"true\"}", @"{\"preserveTabs\":null}", @"{\"borderless\":[]}", @"[]", @"{", @""])
        LW_REQUIRE(m.configure(patch.UTF8String) == EW_ERR_INVALID_ARG);
    LW_REQUIRE([lwStatus(m, @"enabled")[@"configuration"] isEqual:active[@"configuration"]]);
    lwCheckWindow(w, YES, YES, NO);
    LW_REQUIRE(w.tabbingMode == tabbing && w.movable);
    [w setContentSize:NSMakeSize(550, 310)];
    LW_REQUIRE(w.contentView == content && NSWidth(content.bounds) == 550);
    [w setFrameOrigin:NSMakePoint(lwOrigin.x + 40, lwOrigin.y + 30)];
    LW_REQUIRE(NSMinX(w.frame) == lwOrigin.x + 40);
    LW_REQUIRE(m.configure("{\"borderless\":false}") == EW_OK);
    lwCheckWindow(w, NO, YES, NO);
    LW_REQUIRE(m.configure("{\"movableByBackground\":false,\"preserveTabs\":false}") == EW_OK);
    lwCheckWindow(w, NO, NO, NO);
    LW_REQUIRE(w.tabbingMode == NSWindowTabbingModeDisallowed);
    w.tabbingMode = NSWindowTabbingModePreferred;
    LW_REQUIRE(w.tabbingMode == NSWindowTabbingModeDisallowed);
    LW_REQUIRE(m.configure("{\"preserveTabs\":true}") == EW_OK);
    LW_REQUIRE(w.tabbingMode == NSWindowTabbingModePreferred);
    w.tabbingMode = tabbing;
    LW_REQUIRE(m.configure("{\"borderless\":true,\"movableByBackground\":true}") == EW_OK);
    lwCheckWindow(w, YES, YES, NO);
    [NSNotificationCenter.defaultCenter postNotificationName:NSWindowWillEnterFullScreenNotification object:w];
    LW_REQUIRE(m.configure("{}") == EW_OK);
    lwCheckWindow(w, NO, NO, YES);
    [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidExitFullScreenNotification object:w];
    lwCheckWindow(w, YES, YES, NO);
    floating.level = NSNormalWindowLevel;
    [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:floating];
    lwCheckWindow(floating, YES, YES, NO);
    floating.level = NSFloatingWindowLevel;
    [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:floating];
    LW_REQUIRE([lwAppearance(floating) isEqual:floatingBefore]);
    // A broken predecessor chain must not be freed or reinstalled until it can be unlinked.
    IMP installed = method_setImplementation(order, before);
    LW_REQUIRE(m.disable() == EW_ERR_RUNTIME && m.enable(NULL) == EW_ERR_RUNTIME);
    lwCheckWindow(w, NO, NO, YES);
    LW_REQUIRE(method_setImplementation(order, installed) == before);
    LW_REQUIRE(m.disable() == EW_OK);
    LW_REQUIRE([lwStatus(m, @"disabled")[@"activeHooks"] unsignedIntegerValue] == 0);
    LW_REQUIRE([lwAppearance(sheet) isEqual:sheetBefore] && [lwAppearance(panel) isEqual:panelBefore]);
    [parent endSheet:sheet];
    [sheet close]; [parent close]; [panel close]; [floating close];

    NSButton *first = lwAwaitProxy(w, YES);
    LW_REQUIRE(first && m.enable(NULL) == EW_OK);
    first.hidden = YES;
    [w display];
    // A directory supplied while the title is hidden has no original proxy claim to restore.
    NSWindow *late = lwDocument(LWOffscreenWindow.class, nil, YES);
    late.representedURL = url;
    late.title = @"Host title independent of the directory";
    lwPump();
    LW_REQUIRE(m.disable() == EW_OK);
    LW_REQUIRE([late.representedURL isEqual:url] && [late.title isEqual:@"Host title independent of the directory"]);
    NSButton *lateProxy = lwAwaitProxy(late, YES);
    LW_REQUIRE(lateProxy && !lateProxy.hidden);
    [late close];
    NSButton *restored = lwAwaitProxy(w, NO);
    LW_REQUIRE(first.hidden && restored && restored.hidden);
    LW_REQUIRE(m.enable(NULL) == EW_OK);
    restored.hidden = NO;
    LW_REQUIRE(restored.hidden);
    w.styleMask = lwStyle & ~NSWindowStyleMaskTitled;
    w.styleMask = lwStyle;
    [w display];
    lwPump();
    lwCheckWindow(w, YES, YES, NO);
    LW_REQUIRE([w.representedURL isEqual:url]);
    LW_REQUIRE(m.disable() == EW_OK);
    lwCheckWindow(w, NO, NO, YES);
    LW_REQUIRE([w.representedURL isEqual:url]);

    NSButton *proxy = lwAwaitProxy(w, YES);
    LW_REQUIRE(m.enable(NULL) == EW_OK);
    NSWindow *other = lwDocument(LWOffscreenWindow.class, nil, YES);
    lwCheckWindow(other, YES, YES, NO);
    NSWindow *tab = lwDocument(LWOffscreenWindow.class, nil, YES);
    [other addTabbedWindow:tab ordered:NSWindowBelow];
    LW_REQUIRE([other.tabbedWindows containsObject:tab] && [tab.tabbedWindows containsObject:other]);
    NSWindow *selected = other.tabGroup.selectedWindow;
    LW_REQUIRE(m.configure("{\"preserveTabs\":false}") == EW_OK);
    LW_REQUIRE(w.tabbingMode == NSWindowTabbingModeDisallowed && [other.tabbedWindows containsObject:tab]);
    LW_REQUIRE(other.tabGroup.selectedWindow == selected);
    w.styleMask = lwStyle & ~NSWindowStyleMaskResizable;
    LW_REQUIRE(w.styleMask == ((lwStyle & ~NSWindowStyleMaskResizable) | lwFull));
    w.styleMask = lwStyle;
    w.titleVisibility = NSWindowTitleVisible;
    w.titlebarAppearsTransparent = NO;
    w.movableByWindowBackground = NO;
    w.hasShadow = YES;
    for (NSWindowButton kind = NSWindowCloseButton; kind <= NSWindowZoomButton; ++kind)
        [w standardWindowButton:kind].hidden = NO;
    proxy.hidden = NO;
    LW_REQUIRE(proxy.hidden);
    lwCheckWindow(w, YES, YES, NO);
    w.styleMask = lwStyle | lwFull;
    w.titleVisibility = NSWindowTitleHidden;
    w.titlebarAppearsTransparent = YES;
    w.movableByWindowBackground = YES;
    w.hasShadow = NO;
    [w standardWindowButton:NSWindowCloseButton].hidden = YES;
    [w standardWindowButton:NSWindowZoomButton].hidden = YES;
    lwClose(m);
    LW_REQUIRE(method_getImplementation(order) == before);
    LW_REQUIRE(w.styleMask == (lwStyle | lwFull) && w.titleVisibility == NSWindowTitleHidden);
    LW_REQUIRE(w.titlebarAppearsTransparent && w.movableByWindowBackground && !w.hasShadow);
    LW_REQUIRE(w.tabbingMode == tabbing && [w.representedURL isEqual:url] && !proxy.hidden);
    LW_REQUIRE([w standardWindowButton:NSWindowCloseButton].hidden);
    LW_REQUIRE(![w standardWindowButton:NSWindowMiniaturizeButton].hidden);
    LW_REQUIRE([w standardWindowButton:NSWindowZoomButton].hidden);
    LW_REQUIRE([other.tabbedWindows containsObject:tab] && other.tabGroup.selectedWindow == selected);
    lwCheckWindow(other, NO, NO, YES);
    lwOffscreen(tab);
    [tab close]; [other close];
    w.titleVisibility = NSWindowTitleVisible;
    w.styleMask = lwStyle;
    w.titlebarAppearsTransparent = NO;
    w.movableByWindowBackground = NO;
    w.hasShadow = YES;
    [w standardWindowButton:NSWindowCloseButton].hidden = NO;
    [w standardWindowButton:NSWindowZoomButton].hidden = NO;
    [w orderBack:nil];
    lwCheckWindow(w, NO, NO, YES);
    [w close];
    printf("LightWin %s: config, exclusions, drag, resize, tabs, representedURL, host requests, disable/unload; stillResident=false\n", arch);
}

static void lwCoexist(const char **paths, const char *arch, BOOL lightFirst) {
    NSWindow *w = lwDocument(LWOffscreenWindow.class, nil, YES);
    LWModule light;
    if (lightFirst) {
        light = lwOpen(paths[0], "com.macfoundry.light-win", arch);
        LW_REQUIRE(light.enable(NULL) == EW_OK);
    }
    LWModule shadows = lwOpen(paths[1], "com.macfoundry.no-shadows", arch);
    LW_REQUIRE(shadows.enable(NULL) == EW_OK);
    LWModule title = lwOpen(paths[2], "com.macfoundry.no-titlebar-terminal", arch);
    LW_REQUIRE(title.enable(NULL) == EW_OK);
    if (!lightFirst) {
        light = lwOpen(paths[0], "com.macfoundry.light-win", arch);
        LW_REQUIRE(light.enable(NULL) == EW_OK);
    }
    lwCheckWindow(w, YES, YES, NO);
    w.hasShadow = YES;
    w.titleVisibility = NSWindowTitleVisible;
    w.movableByWindowBackground = NO;
    if (lightFirst) {
        lwClose(light);
        lwCheckWindow(w, YES, YES, NO);
        w.hasShadow = YES;
        [w orderBack:nil];
        lwCheckWindow(w, YES, YES, NO);
        lwClose(title);
        lwCheckWindow(w, NO, NO, NO);
        lwClose(shadows);
    } else {
        lwClose(title);
        lwClose(shadows);
        w.styleMask = lwStyle;
        w.hasShadow = YES;
        [w orderBack:nil];
        lwCheckWindow(w, YES, YES, NO);
        lwClose(light);
    }
    lwCheckWindow(w, NO, NO, YES);
    [w close];
    printf("LightWin %s: NoShadows + NoTitleBarTerminal, LightWin unloaded %s; stillResident=false\n",
           arch, lightFirst ? "first" : "last");
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        LW_REQUIRE(argc == 5 && getenv("MF_NO_ACTIVATE") && !strcmp(getenv("MF_NO_ACTIVATE"), "1"));
        LW_REQUIRE([[NSBundle.mainBundle objectForInfoDictionaryKey:@"LSUIElement"] boolValue]);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [NSWindow setAllowsAutomaticWindowTabbing:NO];
        for (NSScreen *screen in NSScreen.screens) {
            lwOrigin.x = MIN(lwOrigin.x, NSMinX(screen.frame));
            lwOrigin.y = MIN(lwOrigin.y, NSMinY(screen.frame));
        }
        lwOrigin.x -= 8192;
        lwOrigin.y -= 8192;
        NSURL *url = [NSURL fileURLWithPath:NSFileManager.defaultManager.currentDirectoryPath isDirectory:YES];
        @autoreleasepool { lwLifecycle(argv[2], argv[1], url); }
        @autoreleasepool { lwCoexist(argv + 2, argv[1], YES); }
        @autoreleasepool { lwCoexist(argv + 2, argv[1], NO); }
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
