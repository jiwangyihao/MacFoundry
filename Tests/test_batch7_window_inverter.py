# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""WindowInverter package admission and a nonactivating AppKit consumer."""
from pathlib import Path
import platform
import plistlib
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Runtime"), str(ROOT / "Tests")]
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config
from test_sdk_v1_hooks import _can_execute_arm64e

MODULE = ROOT / "Modules/WindowInverter"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"enabled": True, "includeTitlebar": True, "invertAllWindows": True, "addMenuItem": True}


class WindowInverterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.module["configSchema"]

    def test_package_contract(self):
        self.assertEqual(self.module["id"], "com.macfoundry.window-inverter")
        self.assertEqual(self.module["entryDylib"], "libWindowInverter.dylib")
        self.assertEqual(self.module["author"], "MacFoundry")
        self.assertEqual(self.module["license"], "MPL-2.0")
        self.assertEqual(self.module["abiVersion"], 1)
        self.assertEqual(self.module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(self.module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(self.module["targets"], [{"bundleId": name, "minOsVersion": "14.0"}
                                                     for name in ("com.apple.TextEdit", "com.apple.Preview", HOST)])

    def test_settings_and_defaults(self):
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(self.schema["type"], "object")
        self.assertIs(self.schema["additionalProperties"], False)
        self.assertEqual(set(self.schema["properties"]), set(DEFAULTS))
        for prop in self.schema["properties"].values():
            self.assertEqual(prop["type"], "boolean")
            self.assertIs(prop["default"], True)
        self.assertEqual(validate_config({}, self.schema), DEFAULTS)

    def test_strict_boolean_and_unknown_settings(self):
        for key in DEFAULTS:
            for value in (0, 1, 0.5, "true", None, [], {}):
                with self.subTest(key=key, value=value), self.assertRaises(ManifestValidationError):
                    validate_config({key: value}, self.schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"enabled": False, "invertWindow": True}, self.schema)

    def test_partial_updates(self):
        current = validate_config({"includeTitlebar": False, "invertAllWindows": False}, self.schema)
        current = validate_config({"enabled": False, "addMenuItem": False}, self.schema, current)
        self.assertEqual(current, dict.fromkeys(DEFAULTS, False))
        self.assertEqual(validate_config({"enabled": True}, self.schema, current),
                         {"enabled": True, "includeTitlebar": False, "invertAllWindows": False, "addMenuItem": False})

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_native_filter_menu_and_unload(self):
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
                    # Use a thin image so dyld cannot choose a different slice for this host.
                    thin = root / f"WindowInverter-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    self.assertEqual(subprocess.check_output(["lipo", "-archs", thin], text=True).split(), [arch])
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    bundle = root / f"WindowInverterHost-{arch}.app/Contents"
                    exe = bundle / "MacOS/WindowInverterHost"
                    exe.parent.mkdir(parents=True)
                    (bundle / "Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": exe.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                                    "-fobjc-arc", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include", source,
                                    "-framework", "AppKit", "-framework", "CoreImage", "-framework", "QuartzCore",
                                    "-o", exe], check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", bundle.parent], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", bundle.parent], check=True)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("signed arm64e slice verified; host cannot execute the arm64e probe")
                    subprocess.run([exe, thin, arch], check=True, timeout=20)


APPKIT_HOST = r"""
#import <AppKit/AppKit.h>
#import <CoreImage/CoreImage.h>
#import <QuartzCore/QuartzCore.h>
#include <dlfcn.h>
#include <string.h>
#include <unistd.h>
#include <ew_module_sdk.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)
static NSString *const title = @"Invert Window Colors";

// Prevent AppKit from pulling titled windows back onto a display when ordered.
@interface OffscreenWindow : NSWindow
@end
@implementation OffscreenWindow
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end
@interface OffscreenPanel : NSPanel
@end
@implementation OffscreenPanel
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

@interface TrackingView : NSView
@property BOOL watchRelease;
@property NSUInteger layerDrops, ciDrops;
@property (copy) dispatch_block_t onInstall;
@end
@implementation TrackingView
- (void)setLayerUsesCoreImageFilters:(BOOL)value {
    if (self.watchRelease && !value) {
        CHECK(!self.contentFilters.count && self.wantsLayer);
        ++_ciDrops;
    }
    [super setLayerUsesCoreImageFilters:value];
}
- (void)setWantsLayer:(BOOL)value {
    if (self.watchRelease && !value) {
        CHECK(!self.contentFilters.count && !self.layerUsesCoreImageFilters);
        ++_layerDrops;
    }
    [super setWantsLayer:value];
}
- (void)setContentFilters:(NSArray<__kindof CIFilter *> *)filters {
    [super setContentFilters:filters];
    if (!filters.count || !self.onInstall) return;
    dispatch_block_t action = self.onInstall;
    self.onInstall = nil;
    action();
}
@end

static NSWindow *makeWindow(Class cls, NSWindowStyleMask style) {
    NSWindow *window = [[cls alloc] initWithContentRect:NSMakeRect(-30000, -30000, 400, 240)
        styleMask:style backing:NSBackingStoreBuffered defer:NO];
    window.alphaValue = 0;
    window.animationBehavior = NSWindowAnimationBehaviorNone;
    window.hidesOnDeactivate = NO;
    window.releasedWhenClosed = NO;
    return window;
}

static NSWindow *show(NSWindow *window, NSWindowLevel level) {
    window.level = level;
    [window orderBack:nil];
    [window setFrameOrigin:NSMakePoint(-30000, -30000)];
    CHECK(window.visible);
    for (NSScreen *screen in NSScreen.screens) CHECK(!NSIntersectsRect(window.frame, screen.frame));
    return window;
}

static NSWindow *document(void) {
    return show(makeWindow(OffscreenWindow.class, NSWindowStyleMaskTitled), NSNormalWindowLevel);
}

static NSDictionary *readStatus(__typeof__(&ew_module_status_v1) status, NSString *state, NSUInteger count, BOOL menu) {
    char buf[16384];
    CHECK(status(buf, sizeof(buf)) == EW_OK);
    NSData *data = [NSData dataWithBytes:buf length:strlen(buf)];
    NSDictionary *result = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CHECK([result[@"state"] isEqual:state] && [result[@"lastError"] isEqual:@0]);
    if (![state isEqual:@"enabled"]) CHECK([result[@"activeHooks"] isEqual:@0]);
    NSDictionary *metrics = result[@"metrics"];
    CHECK([metrics[@"invertedWindowCount"] isEqual:@(count)] && [metrics[@"menuItemInstalled"] isEqual:@(menu)]);
    return metrics;
}

static void checkWindow(NSDictionary *metrics, NSWindow *window, BOOL inverted) {
    NSUInteger matches = 0;
    for (NSDictionary *row in metrics[@"windows"]) {
        if (![row[@"windowNumber"] isEqual:@(window.windowNumber)]) continue;
        CHECK([row[@"inverted"] isEqual:@(inverted)]);
        ++matches;
    }
    CHECK(matches == 1);
}

static CIFilter *owned(NSView *view) {
    CIFilter *result = nil;
    for (CIFilter *filter in view.contentFilters) {
        if (![filter.name hasPrefix:@"com.macfoundry.window-inverter."]) continue;
        CHECK(!result);
        result = filter;
    }
    CHECK(result && view.wantsLayer && view.layerUsesCoreImageFilters);
    return result;
}

// Render a copy of the actual installed filter. Linear input, working and
// output spaces keep the byte complements independent of display profiles.
static void checkPixels(CIFilter *installed) {
    const uint8_t input[2][4] = {{0, 0, 0, 255}, {32, 101, 210, 255}};
    uint8_t output[2][4] = {0};
    CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceLinearSRGB);
    CIImage *image = [CIImage imageWithBitmapData:[NSData dataWithBytes:input length:sizeof(input)]
        bytesPerRow:sizeof(input) size:CGSizeMake(2, 1) format:kCIFormatRGBA8 colorSpace:space];
    CIFilter *filter = [installed copy];
    [filter setValue:image forKey:kCIInputImageKey];
    CIContext *context = [CIContext contextWithOptions:@{kCIContextWorkingColorSpace:(__bridge id)space}];
    [context render:filter.outputImage toBitmap:output rowBytes:sizeof(output) bounds:CGRectMake(0, 0, 2, 1)
        format:kCIFormatRGBA8 colorSpace:space];
    CGColorSpaceRelease(space);
    CHECK(output[0][0] == 255 && output[0][1] == 255 && output[0][2] == 255 && output[0][3] == 255);
    CHECK(output[1][0] == 223 && output[1][1] == 154 && output[1][2] == 45 && output[1][3] == 255);
}

static NSMenuItem *singleCommand(NSMenu *menu) {
    NSMenuItem *result = nil;
    for (NSMenuItem *item in menu.itemArray) {
        if (![item.title isEqual:title]) continue;
        CHECK(!result);
        result = item;
    }
    CHECK(result && result.target && result.action);
    return result;
}

static void toggle(NSMenu *menu, BOOL expected) {
    NSMenuItem *item = singleCommand(menu);
    CHECK(item.enabled && item.state == (expected ? NSControlStateValueOff : NSControlStateValueOn));
    [menu performActionForItemAtIndex:[menu indexOfItem:item]];
    CHECK(item.state == (expected ? NSControlStateValueOn : NSControlStateValueOff));
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 3);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
        NSMenu *menu = [[NSMenu alloc] initWithTitle:@"Window"];
        NSApp.windowsMenu = menu;
        NSButton *hostTarget = [NSButton new];
        NSMenuItem *conflict = [menu addItemWithTitle:title action:@selector(performClick:) keyEquivalent:@""];
        conflict.target = hostTarget;
        NSWindow *first = document();
        NSWindow *panel = show(makeWindow(OffscreenPanel.class, NSWindowStyleMaskTitled), NSNormalWindowLevel);
        NSWindow *plain = show(makeWindow(OffscreenWindow.class, NSWindowStyleMaskBorderless), NSNormalWindowLevel);
        NSWindow *floating = show(makeWindow(OffscreenWindow.class, NSWindowStyleMaskTitled), NSFloatingWindowLevel);
        NSWindow *sheet = makeWindow(OffscreenWindow.class, NSWindowStyleMaskTitled);
        [first beginSheet:sheet completionHandler:nil];
        [first setFrameOrigin:NSMakePoint(-30000, -30000)];
        CHECK(sheet.visible && sheet.isSheet && sheet.sheetParent == first);
        for (NSScreen *screen in NSScreen.screens) CHECK(!NSIntersectsRect(sheet.frame, screen.frame));
        NSView *content = first.contentView, *frame = content.superview;
        frame.wantsLayer = YES;
        frame.layerUsesCoreImageFilters = YES;
        CIFilter *host = [CIFilter filterWithName:@"CIColorInvert"];
        host.name = @"host.invert";
        frame.contentFilters = @[host];
        content.wantsLayer = NO;
        BOOL backed = content.wantsLayer, originalCI = content.layerUsesCoreImageFilters;
        BOOL hadArray = content.contentFilters != nil;

        void *image = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        LOAD(init); LOAD(enable); LOAD(disable); LOAD(configure); LOAD(unload); LOAD(status); LOAD(probe);
        char buf[4096];
        CHECK(probe("invert-check", buf, sizeof(buf)) == EW_OK);
        NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)]
            options:0 error:NULL];
        CHECK([identity[@"architecture"] isEqual:@(argv[2])] && [identity[@"challenge"] isEqual:@"invert-check"]);
        CHECK([identity[@"moduleId"] isEqual:@"com.macfoundry.window-inverter"]);
        CHECK(enable(NULL) == EW_ERR_NOT_INITIALIZED);
        ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
            NSBundle.mainBundle.bundleIdentifier.UTF8String, argv[0], EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW};
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.granted_capabilities |= EW_CAP_CONFIG_IPC;
        --ctx.abi_version;
        CHECK(init(&ctx) == EW_ERR_ABI_MISMATCH);
        ++ctx.abi_version;
        CHECK(init(&ctx) == EW_OK && init(&ctx) == EW_ERR_ALREADY_INITIALIZED);
        CHECK(configure(NULL) == EW_ERR_INVALID_ARG && enable("{\"enabled\":1}") == EW_ERR_INVALID_ARG);
        readStatus(status, @"disabled", 0, NO);
        CHECK(enable(NULL) == EW_OK && enable(NULL) == EW_ERR_ALREADY_ENABLED);
        CHECK(singleCommand(menu) == conflict && conflict.target == hostTarget);
        CHECK(frame.contentFilters.count == 2 && frame.contentFilters.firstObject == host);
        checkPixels(owned(frame));
        for (NSWindow *excluded in @[panel, plain, floating, sheet]) {
            CHECK(excluded.visible && !excluded.contentView.contentFilters.count);
            CHECK(!excluded.contentView.superview.contentFilters.count);
        }
        NSDictionary *metrics = readStatus(status, @"enabled", 1, NO);
        CHECK([metrics[@"windows"] count] == 1);
        checkWindow(metrics, first, YES);
        for (NSString *key in @[@"enabled", @"includeTitlebar", @"invertAllWindows", @"addMenuItem"]) {
            for (NSString *bad in @[@"0", @"1", @"null", @"\"true\"", @"[]", @"{}"] ) {
                NSString *json = [NSString stringWithFormat:@"{\"%@\":%@}", key, bad];
                CHECK(configure(json.UTF8String) == EW_ERR_INVALID_ARG);
            }
        }
        CHECK(configure("{\"enabled\":false,\"unknown\":true}") == EW_ERR_INVALID_ARG);
        owned(frame);
        [first endSheet:sheet];
        [sheet close]; [floating close]; [plain close]; [panel close];
        [menu removeItem:conflict];
        NSWindow *second = document();
        NSView *secondFrame = second.contentView.superview;
        owned(secondFrame);
        // Drive focus in the fixture without activating the application.
        [center postNotificationName:NSWindowDidBecomeMainNotification object:first];
        [center postNotificationName:NSWindowDidBecomeKeyNotification object:first];
        NSMenuItem *item = singleCommand(menu);
        CHECK(item != conflict && item.target != hostTarget);
        toggle(menu, NO);
        CHECK([frame.contentFilters isEqual:@[host]] && frame.wantsLayer && frame.layerUsesCoreImageFilters);
        owned(secondFrame);
        metrics = readStatus(status, @"enabled", 1, YES);
        checkWindow(metrics, first, NO);
        checkWindow(metrics, second, YES);
        CHECK(configure("{\"addMenuItem\":false}") == EW_OK);
        CHECK(!item.menu && !item.action && !item.target && ![menu itemWithTitle:title]);
        readStatus(status, @"enabled", 1, NO);
        CHECK(configure("{\"addMenuItem\":true}") == EW_OK);
        toggle(menu, YES);
        CIFilter *added = [CIFilter filterWithName:@"CIColorControls"];
        added.name = @"host.edited";
        frame.contentFilters = @[owned(frame), added];
        CHECK(configure("{\"invertAllWindows\":false}") == EW_OK);
        CHECK([frame.contentFilters isEqual:@[added]] && !secondFrame.contentFilters.count);
        readStatus(status, @"enabled", 0, YES);
        toggle(menu, YES);
        owned(frame);
        CHECK(!secondFrame.contentFilters.count);
        [center postNotificationName:NSWindowDidBecomeKeyNotification object:second];
        toggle(menu, YES);
        owned(secondFrame);
        toggle(menu, NO);
        CHECK(!secondFrame.contentFilters.count);
        [center postNotificationName:NSWindowDidResignKeyNotification object:second];
        CHECK(singleCommand(menu).state == NSControlStateValueOn);
        CHECK(configure("{\"includeTitlebar\":false}") == EW_OK);
        CHECK([frame.contentFilters isEqual:@[added]] && !second.contentView.contentFilters.count);
        owned(content);
        [first orderWindow:NSWindowOut relativeTo:0];
        CHECK(!first.visible && !content.contentFilters.count && content.wantsLayer == backed);
        show(first, NSNormalWindowLevel);
        owned(content);
        CHECK(configure("{\"enabled\":false}") == EW_OK);
        CHECK(![menu itemWithTitle:title] && !content.contentFilters.count && (content.contentFilters != nil) == hadArray);
        CHECK(content.wantsLayer == backed && content.layerUsesCoreImageFilters == originalCI);
        CHECK(configure("{\"enabled\":true}") == EW_OK);
        owned(content);
        CHECK(!second.contentView.contentFilters.count);

        // Respect a replacement Window menu and both identifier and title collisions.
        item = singleCommand(menu);
        NSMenu *replacement = [[NSMenu alloc] initWithTitle:@"Window"];
        NSMenuItem *other = [replacement addItemWithTitle:@"Host item" action:@selector(performClick:) keyEquivalent:@""];
        other.target = hostTarget;
        other.identifier = item.identifier;
        NSApp.windowsMenu = replacement;
        CHECK(!item.menu && !item.action && !item.target && ![replacement itemWithTitle:title]);
        CHECK(other.menu == replacement && other.target == hostTarget);
        [replacement removeItem:other];
        item = singleCommand(replacement);
        [replacement addItem:conflict];
        CHECK(singleCommand(replacement) == conflict && !item.target && !item.action);
        CHECK(disable() == EW_OK);
        readStatus(status, @"disabled", 0, NO);
        CHECK(singleCommand(replacement) == conflict && conflict.target == hostTarget);
        CHECK(!content.contentFilters.count && content.wantsLayer == backed);
        [replacement removeItem:conflict];
        [second close];

        NSWindow *third = document();
        TrackingView *hot = [[TrackingView alloc] initWithFrame:third.contentView.bounds];
        third.contentView = hot;
        hot.layerUsesCoreImageFilters = NO;
        hot.wantsLayer = NO;
        CHECK(!hot.wantsLayer && !hot.layerUsesCoreImageFilters);
        CHECK(enable("{\"invertAllWindows\":true}") == EW_OK);
        CIFilter *installed = owned(hot);
        CALayer *backing = hot.layer;
        hot.watchRelease = YES;
        CHECK(configure("{\"addMenuItem\":false}") == EW_OK);
        CHECK(configure("{\"addMenuItem\":true}") == EW_OK);
        CHECK(backing && hot.layer == backing && !hot.layerDrops && !hot.ciDrops && owned(hot) == installed);
        CHECK(configure("{\"enabled\":false}") == EW_OK);
        CHECK(hot.layerDrops && hot.ciDrops && !hot.wantsLayer && !hot.layerUsesCoreImageFilters);
        hot.watchRelease = NO;
        hot.wantsLayer = YES;
        hot.layerUsesCoreImageFilters = YES;
        CHECK(configure("{\"enabled\":true}") == EW_OK);
        hot.layerUsesCoreImageFilters = NO;
        hot.wantsLayer = NO;
        owned(hot);

        NSWindow *closing = document();
        NSView *closedContent = closing.contentView;
        owned(closedContent);
        NSWindow *fourth = makeWindow(OffscreenWindow.class, NSWindowStyleMaskTitled);
        TrackingView *live = [[TrackingView alloc] initWithFrame:fourth.contentView.bounds];
        fourth.contentView = live;
        live.wantsLayer = YES;
        live.layerUsesCoreImageFilters = NO;
        CHECK(!live.layerUsesCoreImageFilters);
        live.onInstall = ^{ [closing close]; };
        show(fourth, NSNormalWindowLevel);
        CHECK(!live.onInstall && !closing.visible && !closedContent.contentFilters.count);
        // A same-value host request must outlive our claim, including on unload.
        live.layerUsesCoreImageFilters = YES;
        live.contentFilters = @[host, owned(live)];
        [center postNotificationName:NSWindowDidUpdateNotification object:fourth];
        CHECK(live.contentFilters.count == 2 && live.contentFilters.firstObject == host);
        owned(live);
        readStatus(status, @"enabled", 3, YES);
        item = singleCommand(replacement);
        CHECK(unload() == EW_OK);
        readStatus(status, @"uninitialized", 0, NO);
        CHECK(!item.menu && !item.action && !item.target && ![replacement itemWithTitle:title]);
        CHECK(dlclose(image) == 0);
        CHECK(!dlopen(argv[1], RTLD_NOLOAD | RTLD_NOW));
        [center postNotificationName:NSWindowDidUpdateNotification object:first];
        [replacement addItem:conflict];
        CHECK(singleCommand(replacement) == conflict && conflict.target == hostTarget);
        CHECK([frame.contentFilters isEqual:@[added]] && frame.wantsLayer && frame.layerUsesCoreImageFilters);
        CHECK(!content.contentFilters.count && content.wantsLayer == backed && content.layerUsesCoreImageFilters == originalCI);
        CHECK(!hot.contentFilters.count && !hot.wantsLayer && !hot.layerUsesCoreImageFilters);
        CHECK([live.contentFilters isEqual:@[host]] && live.wantsLayer && live.layerUsesCoreImageFilters);
        [fourth close]; [third close]; [first close];
        printf("%s: black and color inversion, per-window menu, host requests, ordered restore; stillResident=false\n", argv[1]);
    }
    return 0;
}
"""


if __name__ == "__main__":
    unittest.main()
