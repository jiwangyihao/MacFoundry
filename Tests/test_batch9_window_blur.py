# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""WindowBlur admission and real, nonactivating Core Image consumers."""
import os
from pathlib import Path
import platform
import plistlib
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Tests"))
sys.path.insert(0, str(ROOT / "Runtime"))
from test_sdk_v1_hooks import _can_execute_arm64e
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config

MODULE = ROOT / "Modules/WindowBlur"
FIXTURE = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"radius": 6.0, "saturation": 1.0, "onlyWhenUnfocused": False}


class WindowBlurTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.module["configSchema"]

    def test_package_contract(self):
        self.assertEqual(self.module["id"], "com.macfoundry.window-blur")
        self.assertEqual(self.module["entryDylib"], "libWindowBlur.dylib")
        self.assertEqual(self.module["abiVersion"], 1)
        self.assertEqual(self.module["author"], "MacFoundry")
        self.assertEqual(self.module["license"], "MPL-2.0")
        self.assertEqual(self.module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(self.module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(self.module["targets"], [{"bundleId": app, "minOsVersion": "14.0"}
                                                       for app in ("com.apple.Terminal", FIXTURE)])
        self.assertEqual(set(self.schema["properties"]), set(DEFAULTS))
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, self.schema), DEFAULTS)

    def test_numeric_limits(self):
        for key, limit in (("radius", 24), ("saturation", 2)):
            for value in (0, 0.125, limit - 0.001, limit):
                with self.subTest(key=key, value=value):
                    self.assertEqual(validate_config({key: value}, self.schema), {**DEFAULTS, key: value})
            for value in (-0.001, limit + 0.001, True, False, "1", None, float("nan"), float("inf"), -float("inf")):
                with self.subTest(key=key, value=value), self.assertRaises(ManifestValidationError):
                    validate_config({key: value}, self.schema)

    def test_reject_invalid_patches(self):
        for value in (0, 1, "true", None, [], {}):
            with self.subTest(value=value), self.assertRaises(ManifestValidationError):
                validate_config({"radius": 0, "onlyWhenUnfocused": value}, self.schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"blurRadius": 5, "saturation": 0}, self.schema)

    def test_incremental_settings(self):
        current = validate_config({"radius": 8.5, "onlyWhenUnfocused": True}, self.schema)
        current = validate_config({"saturation": 0.25}, self.schema, current)
        self.assertEqual(current, {"radius": 8.5, "saturation": 0.25, "onlyWhenUnfocused": True})
        self.assertEqual(validate_config({"radius": 0}, self.schema, current), {**current, "radius": 0})

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_offscreen_filter_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["make", "-C", MODULE, f"OUT_DIR={root}"], check=True)
            image = root / self.module["entryDylib"]
            arches = ("arm64", "arm64e")
            self.assertCountEqual(subprocess.check_output(["lipo", "-archs", image], text=True).split(), arches)
            subprocess.run(["codesign", "--verify", "--strict", "--all-architectures", image], check=True)
            source = root / "host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in arches:
                with self.subTest(arch=arch):
                    thin = root / f"WindowBlur-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    self.assertEqual(subprocess.check_output(["lipo", "-archs", thin], text=True).split(), [arch])
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    bundle = root / f"WindowBlurHost-{arch}.app/Contents"
                    exe = bundle / "MacOS/WindowBlurHost"
                    exe.parent.mkdir(parents=True)
                    (bundle / "Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": FIXTURE, "CFBundleExecutable": exe.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                                    "-fobjc-arc", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include",
                                    "-I", ROOT / "Modules", source, "-framework", "AppKit", "-framework", "QuartzCore",
                                    "-framework", "CoreImage", "-o", exe], check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", bundle.parent], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", bundle.parent], check=True)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("arm64e signed and verified; this host does not permit arm64e execution")
                    subprocess.run([exe, thin, arch], env={**os.environ, "MF_NO_ACTIVATE": "1"}, check=True, timeout=30)


APPKIT_HOST = r"""
#import <AppKit/AppKit.h>
#import <CoreImage/CoreImage.h>
#import <QuartzCore/QuartzCore.h>
#include <dlfcn.h>
#include <pthread.h>
#include <unistd.h>
#include <ew_module_sdk.h>
#define MODULE_ID "com.macfoundry.ecosystem.batch2-fixture"
#include "NoShadows/CooperativeHooks.h"
#include "NoShadows/ScalarOwnership.h"
#include "MEMiniMe/BooleanSetters.h"

#define CHECK(...) do { if (!(__VA_ARGS__)) { fprintf(stderr, "line %d: %s\n", __LINE__, #__VA_ARGS__); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)

@interface WBOffscreenWindow : NSWindow
@end
@implementation WBOffscreenWindow
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

// AppKit drops the document-modal bit on ordinary windows. Report it without starting a modal session.
@interface WBOffscreenModalWindow : WBOffscreenWindow
@end
@implementation WBOffscreenModalWindow
- (NSWindowStyleMask)styleMask {
    return NSWindowStyleMaskTitled | NSWindowStyleMaskDocModalWindow;
}
@end

@interface WBOffscreenPanel : NSPanel
@end
@implementation WBOffscreenPanel
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

// A cached superclass IMP bypasses a hook installed only on CALayer.
static IMP originalFilters;
@interface WBHostLayer : CALayer
@property (readonly) NSUInteger filterReads;
@end
@implementation WBHostLayer
- (NSArray *)filters {
    ++_filterReads;
    return [super filters];
}
- (void)setFilters:(NSArray *)filters {
    ((void (*)(CALayer *, SEL, NSArray *))originalFilters)(self, _cmd, filters);
}
@end

static void checkSteadyUpdates(NSWindow *window, WBHostLayer *layer) {
    NSUInteger before = layer.filterReads;
    for (int i = 0; i < 32; ++i)
        [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:window];
    CHECK(layer.filterReads == before);
}

// Same-value host requests must be captured before a subclass fast path.
@interface WBContentView : NSView
@end
@implementation WBContentView
- (void)setLayerUsesCoreImageFilters:(BOOL)value {
    if (self.layerUsesCoreImageFilters != value) [super setLayerUsesCoreImageFilters:value];
}
- (void)setWantsLayer:(BOOL)value {
    if (self.wantsLayer != value) [super setWantsLayer:value];
}
@end

static const NSPoint offscreenOrigin = {-30000, -30000};

static void checkOffscreen(NSWindow *window) {
    CHECK(window.alphaValue == 0 && window.ignoresMouseEvents);
    for (NSScreen *screen in NSScreen.screens) CHECK(!NSIntersectsRect(window.frame, screen.frame));
}

static NSWindow *fixtureWindow(Class cls, NSWindowStyleMask style, NSWindowLevel level, BOOL show) {
    NSWindow *window = [[cls alloc] initWithContentRect:NSMakeRect(offscreenOrigin.x, offscreenOrigin.y, 400, 240)
        styleMask:style backing:NSBackingStoreBuffered defer:NO];
    window.alphaValue = 0;
    window.ignoresMouseEvents = YES;
    window.animationBehavior = NSWindowAnimationBehaviorNone;
    window.hidesOnDeactivate = NO;
    window.releasedWhenClosed = NO;
    window.level = level;
    window.contentView = [[WBContentView alloc] initWithFrame:window.contentView.bounds];
    [window setFrameOrigin:offscreenOrigin];
    checkOffscreen(window);
    if (show) {
        [window orderBack:nil];
        // AppKit may reposition titled windows on ordering or attaching a sheet.
        [window setFrameOrigin:offscreenOrigin];
        CHECK(window.visible);
        checkOffscreen(window);
    }
    return window;
}

static NSWindow *terminalWindow(void) {
    return fixtureWindow(WBOffscreenWindow.class, NSWindowStyleMaskTitled, NSNormalWindowLevel, YES);
}

static NSDictionary *snapshot(__typeof__(&ew_module_status_v1) status, NSString *state, NSUInteger count) {
    char buf[8192];
    CHECK(status(buf, sizeof(buf)) == EW_OK);
    NSDictionary *result = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)]
        options:0 error:NULL];
    CHECK([result[@"state"] isEqual:state]);
    CHECK([result[@"lastError"] intValue] == ([state isEqual:@"error"] ? EW_ERR_RUNTIME : EW_OK));
    CHECK([result[@"metrics"][@"filteredWindowCount"] isEqual:@(count)]);
    CHECK([result[@"activeHooks"] boolValue] == ([state isEqual:@"enabled"] || [state isEqual:@"error"]));
    return result[@"configuration"];
}

static void expectChain(NSView *view, NSArray *host, double radius, double saturation) {
    NSArray<CIFilter *> *filters = view.layer.filters;
    NSUInteger index = host.count;
    CHECK(filters.count == index + (radius > 0) + (saturation != 1));
    for (NSUInteger i = 0; i < index; ++i) CHECK(filters[i] == host[i]);
    if (radius > 0 || saturation != 1) CHECK(view.wantsLayer && view.layerUsesCoreImageFilters);
    if (radius > 0) {
        CIFilter *blur = filters[index++];
        CHECK([blur.name hasPrefix:@"com.macfoundry.window-blur."] && [blur.name hasSuffix:@".blur"]);
        CHECK([[blur valueForKey:kCIInputRadiusKey] doubleValue] == radius);
    }
    if (saturation != 1) {
        CIFilter *color = filters[index];
        CHECK([color.name hasPrefix:@"com.macfoundry.window-blur."] && [color.name hasSuffix:@".color"]);
        CHECK([[color valueForKey:kCIInputSaturationKey] doubleValue] == saturation);
    }
}

typedef struct { uint8_t rgba[64][4]; } WBScanline;

// Render copies from the actual layer chain, not separately constructed filters.
static WBScanline renderEdge(CIContext *context, NSView *view) {
    CIImage *black = [CIImage imageWithColor:[CIColor colorWithRed:0 green:0 blue:0]];
    CIImage *red = [CIImage imageWithColor:[CIColor colorWithRed:1 green:0 blue:0]];
    CIImage *line = [[red imageByCroppingToRect:CGRectMake(0, -128, 128, 256)] imageByCompositingOverImage:black];
    for (CIFilter *installed in view.layer.filters) {
        CIFilter *copy = [installed copy];
        [copy setValue:line forKey:kCIInputImageKey];
        line = copy.outputImage;
        CHECK(line);
    }
    WBScanline pixels = {0};
    CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceLinearSRGB);
    [context render:line toBitmap:pixels.rgba rowBytes:sizeof(pixels) bounds:CGRectMake(-32, 0, 64, 1)
        format:kCIFormatRGBA8 colorSpace:space];
    CGColorSpaceRelease(space);
    return pixels;
}

static IMP installedOrder;
static void foreignOrder(NSWindow *window, SEL cmd, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))installedOrder)(window, cmd, mode, relative);
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 3 && getenv("MF_NO_ACTIVATE") && !strcmp(getenv("MF_NO_ACTIVATE"), "1"));
        CHECK([[NSBundle.mainBundle objectForInfoDictionaryKey:@"LSUIElement"] boolValue]);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [NSWindow setAllowsAutomaticWindowTabbing:NO];
        NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
        NSWindow *first = terminalWindow(), *second = terminalWindow();
        NSWindowStyleMask titled = NSWindowStyleMaskTitled;
        NSWindow *panel = fixtureWindow(WBOffscreenPanel.class, titled, NSNormalWindowLevel, YES);
        NSWindow *floating = fixtureWindow(WBOffscreenWindow.class, titled, NSFloatingWindowLevel, YES);
        NSWindow *popup = fixtureWindow(WBOffscreenWindow.class, NSWindowStyleMaskBorderless, NSNormalWindowLevel, YES);
        NSWindow *modal = fixtureWindow(WBOffscreenModalWindow.class, titled, NSNormalWindowLevel, YES);
        CHECK(!(popup.styleMask & titled) && popup.level == NSNormalWindowLevel);
        CHECK((modal.styleMask & titled) && (modal.styleMask & NSWindowStyleMaskDocModalWindow));
        NSWindow *sheet = fixtureWindow(WBOffscreenWindow.class, titled, NSNormalWindowLevel, NO);
        [first beginSheet:sheet completionHandler:nil];
        [first setFrameOrigin:offscreenOrigin];
        CHECK(sheet.isSheet && sheet.visible && sheet.sheetParent == first);
        for (NSWindow *w in @[first, second, panel, floating, popup, modal, sheet]) checkOffscreen(w);
        CHECK(!NSApp.isActive);
        NSView *a = first.contentView, *b = second.contentView;
        Method filters = class_getInstanceMethod(CALayer.class, @selector(setFilters:));
        originalFilters = method_getImplementation(filters);
        Method override = class_getInstanceMethod(WBHostLayer.class, @selector(setFilters:));
        IMP originalOverride = method_getImplementation(override);
        WBHostLayer *backing = [WBHostLayer layer];
        a.layer = backing;
        a.wantsLayer = YES;
        a.layerUsesCoreImageFilters = NO;
        CIFilter *existing = [CIFilter filterWithName:@"CIGaussianBlur"];
        existing.name = @"host.blur";
        [existing setValue:@1.5 forKey:kCIInputRadiusKey];
        backing.filters = @[existing];
        CHECK(a.layer == backing && !a.layerUsesCoreImageFilters);
        b.layerUsesCoreImageFilters = NO;
        b.wantsLayer = NO;
        CHECK(!b.wantsLayer && !b.layerUsesCoreImageFilters);
        CIContext *context = [CIContext contextWithOptions:nil];
        WBScanline sharp = renderEdge(context, b);
        CHECK(sharp.rgba[31][0] == 0 && sharp.rgba[32][0] == 255);
        Method order = class_getInstanceMethod(NSWindow.class, @selector(orderWindow:relativeTo:));
        IMP originalOrder = method_getImplementation(order);
        void *image = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        @autoreleasepool {
            LOAD(descriptor); LOAD(init); LOAD(enable); LOAD(configure); LOAD(status); LOAD(probe); LOAD(disable); LOAD(unload);
            const ew_module_manifest_v1_t *desc = descriptor();
            CHECK(!strcmp(desc->module_id, "com.macfoundry.window-blur") && !strcmp(desc->target_bundle_id, "com.apple.Terminal"));
            CHECK(desc->capabilities == (EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC));
            char buf[4096];
            CHECK(probe("window-blur", buf, sizeof(buf)) == EW_OK);
            NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)]
                options:0 error:NULL];
            CHECK([identity[@"architecture"] isEqual:@(argv[2])] && [identity[@"moduleId"] isEqual:@(desc->module_id)]);
            CHECK([identity[@"challenge"] isEqual:@"window-blur"]);
            CHECK(enable(NULL) == EW_ERR_NOT_INITIALIZED);
            ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), "com.apple.TextEdit", argv[0], desc->capabilities};
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
            ctx.target_bundle_id = "com.apple.Terminal";
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED); // Allowed identifier, wrong actual bundle.
            ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
            --ctx.abi_version;
            CHECK(init(&ctx) == EW_ERR_ABI_MISMATCH);
            ++ctx.abi_version;
            ctx.granted_capabilities &= ~EW_CAP_CONFIG_IPC;
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
            ctx.granted_capabilities = desc->capabilities;
            CHECK(init(&ctx) == EW_OK && init(&ctx) == EW_ERR_ALREADY_INITIALIZED);
            CHECK(configure(NULL) == EW_ERR_INVALID_ARG && enable("{\"saturation\":true}") == EW_ERR_INVALID_ARG);
            NSDictionary *defaults = @{@"radius":@6, @"saturation":@1, @"onlyWhenUnfocused":@NO};
            CHECK([snapshot(status, @"disabled", 0) isEqual:defaults]);
            CHECK(enable(NULL) == EW_OK && enable(NULL) == EW_ERR_ALREADY_ENABLED);
            [center postNotificationName:NSWindowDidBecomeKeyNotification object:first];
            [center postNotificationName:NSWindowDidBecomeMainNotification object:second];
            [center postNotificationName:NSApplicationDidBecomeActiveNotification object:NSApp];
            CHECK([snapshot(status, @"enabled", 2) isEqual:defaults]);
            expectChain(a, @[existing], 6, 1);
            expectChain(b, nil, 6, 1);
            CHECK(!a.superview.layer.filters.count && !b.superview.layer.filters.count);
            for (NSWindow *w in @[panel, floating, popup, modal, sheet]) {
                CHECK(w.visible && !w.contentView.layer.filters.count);
                [center postNotificationName:NSWindowDidUpdateNotification object:w];
                CHECK(!w.contentView.layer.filters.count);
            }
            checkSteadyUpdates(first, backing);
            WBScanline blurred = renderEdge(context, b);
            int delta = blurred.rgba[31][0] - sharp.rgba[31][0] + sharp.rgba[32][0] - blurred.rgba[32][0];
            CHECK(delta > 64 && blurred.rgba[31][0] > 16 && blurred.rgba[31][0] < blurred.rgba[32][0]);
            CHECK(blurred.rgba[32][0] < 239 && blurred.rgba[0][0] < 8 && blurred.rgba[63][0] > 247);
            CHECK(blurred.rgba[31][3] == 255 && blurred.rgba[32][3] == 255);
            CHECK(configure("{\"saturation\":0}") == EW_OK);
            expectChain(b, nil, 6, 0);
            WBScanline gray = renderEdge(context, b);
            CHECK(gray.rgba[63][0] > 8 && gray.rgba[63][0] < 247);
            CHECK(abs(gray.rgba[63][0] - gray.rgba[63][1]) <= 1 && abs(gray.rgba[63][1] - gray.rgba[63][2]) <= 1);
            printf("%s: edge %u|%u -> %u|%u delta=%d gray=%u/%u/%u\n", argv[2], sharp.rgba[31][0], sharp.rgba[32][0],
                blurred.rgba[31][0], blurred.rgba[32][0], delta, gray.rgba[63][0], gray.rgba[63][1], gray.rgba[63][2]);
            CHECK(configure("{\"radius\":0}") == EW_OK);
            expectChain(a, @[existing], 0, 0);
            CHECK(configure("{\"saturation\":1}") == EW_OK);
            snapshot(status, @"enabled", 0);
            CHECK(!b.wantsLayer && !b.layerUsesCoreImageFilters && !a.layerUsesCoreImageFilters && a.wantsLayer);
            expectChain(a, @[existing], 0, 1);
            WBScanline restored = renderEdge(context, b);
            CHECK(!memcmp(&sharp, &restored, sizeof(sharp)));
            CHECK(configure("{\"radius\":24,\"saturation\":2}") == EW_OK);
            expectChain(a, @[existing], 24, 2);
            NSDictionary *before = snapshot(status, @"enabled", 2);
            for (NSString *bad in @[@"[]", @"{", @"{\"unknown\":1}", @"{\"radius\":-0.01}", @"{\"radius\":24.01}",
                    @"{\"radius\":true}", @"{\"radius\":null}", @"{\"radius\":NaN}", @"{\"radius\":\"6\"}",
                    @"{\"saturation\":-1}", @"{\"saturation\":2.01}", @"{\"saturation\":false}", @"{\"saturation\":\"1\"}",
                    @"{\"radius\":0,\"onlyWhenUnfocused\":1}", @"{\"onlyWhenUnfocused\":0}", @"{\"onlyWhenUnfocused\":\"false\"}"]) {
                CHECK(configure(bad.UTF8String) == EW_ERR_INVALID_ARG);
                CHECK([snapshot(status, @"enabled", 2) isEqual:before]);
                expectChain(a, @[existing], 24, 2);
            }
            CHECK(configure("{\"radius\":3.5,\"saturation\":0.5}") == EW_OK);
            CHECK(a.layer == backing);
            CIFilter *edit = [CIFilter filterWithName:@"CIColorControls"];
            edit.name = @"host.color";
            backing.filters = @[edit];
            expectChain(a, @[edit], 3.5, 0.5);
            backing.filters = [backing.filters arrayByAddingObject:existing];
            expectChain(a, @[edit, existing], 3.5, 0.5);
            a.layerUsesCoreImageFilters = YES;
            b.wantsLayer = NO;
            b.layerUsesCoreImageFilters = NO;
            CHECK(configure("{\"onlyWhenUnfocused\":true}") == EW_OK);
            snapshot(status, @"enabled", 0);
            expectChain(a, @[edit, existing], 0, 1);
            CHECK(a.layerUsesCoreImageFilters && a.wantsLayer && !b.wantsLayer && !b.layerUsesCoreImageFilters);
            [center postNotificationName:NSWindowDidResignKeyNotification object:first];
            expectChain(a, @[edit, existing], 3.5, 0.5);
            checkSteadyUpdates(first, backing);
            expectChain(b, nil, 0, 1);
            [center postNotificationName:NSApplicationDidResignActiveNotification object:NSApp];
            expectChain(b, nil, 3.5, 0.5);
            [center postNotificationName:NSApplicationDidBecomeActiveNotification object:NSApp];
            expectChain(b, nil, 0, 1);
            [center postNotificationName:NSWindowDidResignMainNotification object:second];
            expectChain(b, nil, 3.5, 0.5);
            a.layerUsesCoreImageFilters = NO;
            CHECK(a.layerUsesCoreImageFilters);
            CHECK(disable() == EW_OK);
            snapshot(status, @"disabled", 0);
            CHECK(!a.layerUsesCoreImageFilters && a.wantsLayer && !b.wantsLayer && !b.layerUsesCoreImageFilters);
            expectChain(a, @[edit, existing], 0, 1);
            [first endSheet:sheet];
            [sheet close]; [panel close]; [floating close]; [popup close]; [modal close];
            CHECK(configure("{\"onlyWhenUnfocused\":false}") == EW_OK && enable(NULL) == EW_OK);
            expectChain(a, @[edit, existing], 3.5, 0.5);
            NSWindow *late = terminalWindow();
            NSView *old = late.contentView;
            expectChain(old, nil, 3.5, 0.5);
            NSView *replacement = [[WBContentView alloc] initWithFrame:old.bounds];
            replacement.layer = [CALayer layer];
            replacement.wantsLayer = YES;
            late.contentView = replacement;
            [center postNotificationName:NSWindowDidUpdateNotification object:late];
            expectChain(old, nil, 0, 1);
            expectChain(replacement, nil, 3.5, 0.5);
            CALayer *detached = replacement.layer;
            WBHostLayer *nextLayer = [WBHostLayer layer];
            nextLayer.filters = @[edit];
            replacement.layer = nextLayer;
            [center postNotificationName:NSWindowDidUpdateNotification object:late];
            CHECK(!detached.filters.count && replacement.layer == nextLayer);
            expectChain(replacement, @[edit], 3.5, 0.5);
            checkSteadyUpdates(late, nextLayer);
            [late close];
            CHECK(replacement.wantsLayer && !replacement.layerUsesCoreImageFilters);
            expectChain(replacement, @[edit], 0, 1);
            snapshot(status, @"enabled", 2);
            // A non-cooperating hook can prevent unlink but not leave visible changes.
            backing.filters = nil;
            expectChain(a, nil, 3.5, 0.5);
            installedOrder = method_setImplementation(order, (IMP)foreignOrder);
            CHECK(unload() == EW_ERR_RUNTIME && enable(NULL) == EW_ERR_RUNTIME);
            snapshot(status, @"error", 0);
            CHECK(a.layer == backing && !backing.filters && !a.layerUsesCoreImageFilters);
            CHECK(!b.wantsLayer && !b.layerUsesCoreImageFilters);
            backing.filters = @[edit];
            [first orderBack:nil];
            [first setFrameOrigin:offscreenOrigin];
            checkOffscreen(first);
            [center postNotificationName:NSWindowDidUpdateNotification object:first];
            [center postNotificationName:NSWindowDidBecomeKeyNotification object:second];
            expectChain(a, @[edit], 0, 1);
            CHECK(!b.wantsLayer && !b.layerUsesCoreImageFilters);
            CHECK(method_setImplementation(order, installedOrder) == (IMP)foreignOrder);
            CHECK(disable() == EW_OK && enable(NULL) == EW_OK);
            backing.filters = @[];
            expectChain(a, nil, 3.5, 0.5);
            // The fixture now owns the same bits. Its hooks and claim records
            // must remain usable after the module disappears from dyld.
            CHECK(mfEnsureBooleanSetter(b, @selector(wantsLayer), @selector(setWantsLayer:)) == EW_OK);
            CHECK(mfEnsureBooleanSetter(b, @selector(layerUsesCoreImageFilters), @selector(setLayerUsesCoreImageFilters:)) == EW_OK);
            mfClaimBits(b, @selector(wantsLayer), @selector(setWantsLayer:), 0, 1);
            mfClaimBits(b, @selector(layerUsesCoreImageFilters), @selector(setLayerUsesCoreImageFilters:), 0, 1);
            CHECK(unload() == EW_OK);
            snapshot(status, @"uninitialized", 0);
            CHECK(backing.filters && !backing.filters.count && !a.layerUsesCoreImageFilters && a.wantsLayer);
            CHECK(!b.layer.filters.count && b.wantsLayer && b.layerUsesCoreImageFilters);
            CHECK(method_getImplementation(order) == originalOrder && method_getImplementation(filters) == originalFilters);
            CHECK(method_getImplementation(override) == originalOverride);
        }
        CHECK(dlclose(image) == 0);
        CHECK(!dlopen(argv[1], RTLD_NOLOAD | RTLD_NOW));
        [center postNotificationName:NSWindowDidUpdateNotification object:first];
        [center postNotificationName:NSApplicationDidResignActiveNotification object:NSApp];
        backing.filters = @[existing];
        expectChain(a, @[existing], 0, 1);
        b.wantsLayer = NO;
        b.layerUsesCoreImageFilters = NO;
        CHECK(b.wantsLayer && b.layerUsesCoreImageFilters);
        mfReleaseProperty(b, @selector(layerUsesCoreImageFilters));
        mfReleaseProperty(b, @selector(wantsLayer));
        mfReleaseClaims();
        CHECK(!b.wantsLayer && !b.layerUsesCoreImageFilters && canRevertHooks() == EW_OK);
        revertHooks();
        mfDisposeBooleanSetters();
        checkOffscreen(first); checkOffscreen(second);
        CHECK(!NSApp.isActive);
        [first close]; [second close];
        printf("%s: offscreen, subclass setter, popup/modal/sheet exclusions, 32 steady updates=0 filter reads, "
               "layer swap, focus, close, blocked unload, shared claims; stillResident=false\n", argv[2]);
    }
    return 0;
}
"""


if __name__ == "__main__":
    unittest.main()
