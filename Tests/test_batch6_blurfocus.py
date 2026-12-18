# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""BlurFocus admission, live settings and a nonactivating AppKit consumer."""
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

MODULE = ROOT / "Modules/BlurFocus"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"blurUnfocused": True, "blurRadius": 4.0, "includeTitlebar": True}


class BlurFocusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.module["configSchema"]

    def test_package_contract(self):
        self.assertEqual(self.module["id"], "com.macfoundry.blur-focus")
        self.assertEqual(self.module["author"], "MacFoundry")
        self.assertEqual(self.module["license"], "MPL-2.0")
        self.assertEqual(self.module["abiVersion"], 1)
        self.assertEqual(self.module["entryDylib"], "libBlurFocus.dylib")
        self.assertEqual(self.module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(self.module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(self.module["targets"], [{"bundleId": name, "minOsVersion": "14.0"}
                                                   for name in ("com.apple.TextEdit", "com.apple.Preview", HOST)])
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(set(self.schema["properties"]), set(DEFAULTS))
        self.assertEqual(validate_config({}, self.schema), DEFAULTS)

    def test_radius_limits(self):
        for value in (0, 0.125, 4, 19.999, 20.0):
            with self.subTest(value=value):
                self.assertEqual(validate_config({"blurRadius": value}, self.schema), {**DEFAULTS, "blurRadius": value})
        for value in (-0.5, 20.001, 25, float("nan"), float("inf"), -float("inf"), True, False, "4", None):
            with self.subTest(value=value), self.assertRaises(ManifestValidationError):
                validate_config({"blurRadius": value}, self.schema)

    def test_strict_boolean_and_unknown_settings(self):
        for key in ("blurUnfocused", "includeTitlebar"):
            for value in (0, 1, "false", None):
                with self.subTest(key=key, value=value), self.assertRaises(ManifestValidationError):
                    validate_config({key: value}, self.schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"radius": 4}, self.schema)

    def test_partial_updates(self):
        current = validate_config({"includeTitlebar": False, "blurRadius": 8.5}, self.schema)
        current = validate_config({"blurUnfocused": False}, self.schema, current)
        self.assertEqual(current, {"blurUnfocused": False, "includeTitlebar": False, "blurRadius": 8.5})
        current = validate_config({"blurRadius": 0}, self.schema, current)
        self.assertEqual(validate_config({"blurUnfocused": True}, self.schema, current),
                         {"blurUnfocused": True, "includeTitlebar": False, "blurRadius": 0})

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_native_filter_lifecycle(self):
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
                    # A universal image can select arm64e even for the arm64 consumer.
                    thin = root / f"BlurFocus-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    self.assertEqual(subprocess.check_output(["lipo", "-archs", thin], text=True).split(), [arch])
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    bundle = root / f"BlurFocusHost-{arch}.app/Contents"
                    exe = bundle / "MacOS/BlurFocusHost"
                    exe.parent.mkdir(parents=True)
                    (bundle / "Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": exe.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                                    "-fobjc-arc", "-Wall", "-Wextra", "-Werror",
                                    "-I", ROOT / "SDK/include", source, "-framework", "AppKit",
                                    "-framework", "CoreImage", "-o", exe], check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", bundle.parent], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", bundle.parent], check=True)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("signed arm64e slice verified; host cannot execute the arm64e probe")
                    subprocess.run([exe, thin, arch], check=True, timeout=20)


APPKIT_HOST = r"""
#import <AppKit/AppKit.h>
#import <CoreImage/CoreImage.h>
#include <dlfcn.h>
#include <unistd.h>
#include <ew_module_sdk.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)

// A titled document normally snaps back onto a screen when ordered.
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

@interface FocusView : NSView
@property (copy) dispatch_block_t onBlur;
@property BOOL watchRelease, countReads;
@property NSUInteger layerDrops, ciDrops, filterReads;
@end
@implementation FocusView
- (NSArray<__kindof CIFilter *> *)contentFilters {
    if (self.countReads) ++_filterReads;
    return [super contentFilters];
}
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
    if (!filters.count || !self.onBlur) return;
    dispatch_block_t action = self.onBlur;
    self.onBlur = nil;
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

static NSWindow *showWindow(NSWindow *window, NSWindowLevel level) {
    window.level = level;
    [window orderBack:nil];
    [window setFrameOrigin:NSMakePoint(-30000, -30000)];
    CHECK(window.visible);
    for (NSScreen *screen in NSScreen.screens) CHECK(!NSIntersectsRect(window.frame, screen.frame));
    return window;
}

static NSWindow *document(void) {
    return showWindow(makeWindow(OffscreenWindow.class, NSWindowStyleMaskTitled), NSNormalWindowLevel);
}

static NSDictionary *readStatus(__typeof__(&ew_module_status_v1) status, NSString *state, NSUInteger count) {
    char buf[16384];
    CHECK(status(buf, sizeof(buf)) == EW_OK);
    NSData *data = [NSData dataWithBytes:buf length:strlen(buf)];
    NSDictionary *result = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CHECK([result[@"state"] isEqual:state] && [result[@"lastError"] isEqual:@0]);
    CHECK([result[@"metrics"][@"blurredWindowCount"] isEqual:@(count)]);
    if (![state isEqual:@"enabled"]) CHECK([result[@"activeHooks"] isEqual:@0]);
    return result[@"metrics"];
}

static CIFilter *owned(NSView *view, double radius) {
    CIFilter *result = nil;
    for (CIFilter *filter in view.contentFilters) {
        if (![filter.name hasPrefix:@"com.macfoundry.blur-focus."]) continue;
        CHECK(!result);
        result = filter;
    }
    CHECK(result && [[result valueForKey:kCIInputRadiusKey] doubleValue] == radius);
    CHECK(view.wantsLayer && view.layerUsesCoreImageFilters);
    return result;
}

// Render a black/white step through the installed filter. Near-edge pixels
// must mix across the boundary while both distant endpoints stay sharp.
static void checkPixels(CIFilter *installed) {
    CIFilter *filter = [installed copy];
    CIImage *dark = [CIImage imageWithColor:[CIColor colorWithRed:0 green:0 blue:0]];
    CIImage *light = [CIImage imageWithColor:[CIColor colorWithRed:1 green:1 blue:1]];
    CIImage *edge = [[light imageByCroppingToRect:CGRectMake(0, -64, 64, 128)] imageByCompositingOverImage:dark];
    [filter setValue:edge forKey:kCIInputImageKey];
    uint8_t pixels[32][4] = {0};
    CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceLinearSRGB);
    [[CIContext contextWithOptions:nil] render:filter.outputImage toBitmap:pixels rowBytes:sizeof(pixels)
        bounds:CGRectMake(-16, 0, 32, 1) format:kCIFormatRGBA8 colorSpace:space];
    CGColorSpaceRelease(space);
    CHECK(pixels[0][0] < 8 && pixels[31][0] > 247);
    CHECK(pixels[15][0] > 16 && pixels[15][0] < pixels[16][0] && pixels[16][0] < 239);
    CHECK(pixels[15][3] == 255 && pixels[16][3] == 255);
    printf("edge: %u %u | %u %u\n", pixels[0][0], pixels[15][0], pixels[16][0], pixels[31][0]);
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 3);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
        NSWindow *first = document();
        NSWindow *panel = showWindow(makeWindow(OffscreenPanel.class, NSWindowStyleMaskTitled), NSNormalWindowLevel);
        NSWindow *plain = showWindow(makeWindow(OffscreenWindow.class, NSWindowStyleMaskBorderless), NSNormalWindowLevel);
        NSWindow *floating = showWindow(makeWindow(OffscreenWindow.class, NSWindowStyleMaskTitled), NSFloatingWindowLevel);
        NSWindow *sheet = makeWindow(OffscreenWindow.class, NSWindowStyleMaskTitled);
        [first beginSheet:sheet completionHandler:nil];
        [first setFrameOrigin:NSMakePoint(-30000, -30000)];
        CHECK(sheet.isSheet && sheet.visible && sheet.sheetParent == first);
        for (NSScreen *screen in NSScreen.screens) CHECK(!NSIntersectsRect(sheet.frame, screen.frame));
        NSView *content = first.contentView, *frame = content.superview;
        frame.wantsLayer = YES;
        frame.layerUsesCoreImageFilters = YES;
        CIFilter *host = [CIFilter filterWithName:@"CIGaussianBlur"];
        host.name = @"host.blur";
        [host setValue:@1.5 forKey:kCIInputRadiusKey];
        frame.contentFilters = @[host];
        content.wantsLayer = NO;
        BOOL backed = content.wantsLayer, hadFilters = content.contentFilters != nil;
        BOOL originalCI = content.layerUsesCoreImageFilters;
        void *image = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable); LOAD(unload);
        LOAD(status); LOAD(probe);
        char buf[4096];
        CHECK(probe("blur-check", buf, sizeof(buf)) == EW_OK);
        NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)]
            options:0 error:NULL];
        CHECK([identity[@"architecture"] isEqual:@(argv[2])] && [identity[@"challenge"] isEqual:@"blur-check"]);
        CHECK([identity[@"moduleId"] isEqual:@"com.macfoundry.blur-focus"]);
        CHECK(enable(NULL) == EW_ERR_NOT_INITIALIZED);
        ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
            NSBundle.mainBundle.bundleIdentifier.UTF8String, argv[0], EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC};
        --ctx.abi_version;
        CHECK(init(&ctx) == EW_ERR_ABI_MISMATCH);
        ++ctx.abi_version;
        ctx.granted_capabilities &= ~EW_CAP_CONFIG_IPC;
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.granted_capabilities |= EW_CAP_CONFIG_IPC;
        CHECK(init(&ctx) == EW_OK);
        CHECK(init(&ctx) == EW_ERR_ALREADY_INITIALIZED);
        CHECK(configure("{\"unknown\":true}") == EW_ERR_INVALID_ARG);
        CHECK(configure(NULL) == EW_ERR_INVALID_ARG);
        readStatus(status, @"disabled", 0);
        CHECK(enable("{\"blurRadius\":-0.5}") == EW_ERR_INVALID_ARG);
        CHECK(enable(NULL) == EW_OK);
        CHECK(enable(NULL) == EW_ERR_ALREADY_ENABLED);
        [center postNotificationName:NSApplicationDidResignActiveNotification object:NSApp];
        CHECK(frame.contentFilters.count == 2 && frame.contentFilters.firstObject == host);
        for (NSWindow *excluded in @[panel, plain, floating, sheet]) {
            CHECK(excluded.visible && !excluded.contentView.contentFilters.count);
            CHECK(!excluded.contentView.superview.contentFilters.count);
        }
        NSDictionary *metrics = readStatus(status, @"enabled", 1);
        CHECK([metrics[@"appActive"] isEqual:@NO] && [metrics[@"windows"] count] == 1);
        NSDictionary *row = [metrics[@"windows"] firstObject];
        CHECK([row[@"windowNumber"] isEqual:@(first.windowNumber)] && [row[@"blurred"] isEqual:@YES]);
        CHECK([row[@"blurRadius"] isEqual:@4]);
        checkPixels(owned(frame, 4));
        CHECK(configure("{\"blurRadius\":20}") == EW_OK);
        owned(frame, 20);
        for (NSString *bad in @[@"-0.5", @"25", @"NaN", @"true", @"null", @"\"2\""]) {
            NSString *patch = [NSString stringWithFormat:@"{\"blurRadius\":%@}", bad];
            CHECK(configure(patch.UTF8String) == EW_ERR_INVALID_ARG);
            owned(frame, 20);
        }
        CHECK(configure("{\"includeTitlebar\":1,\"blurRadius\":0}") == EW_ERR_INVALID_ARG);
        CHECK(configure("{\"blurUnfocused\":0}") == EW_ERR_INVALID_ARG);
        owned(frame, 20);
        CHECK(configure("{\"blurRadius\":0}") == EW_OK);
        readStatus(status, @"enabled", 0);
        CHECK([frame.contentFilters isEqual:@[host]] && frame.wantsLayer && frame.layerUsesCoreImageFilters);
        CHECK(configure("{\"blurRadius\":2.5}") == EW_OK);
        CIFilter *added = [CIFilter filterWithName:@"CIColorControls"];
        added.name = @"host.edited";
        frame.contentFilters = @[owned(frame, 2.5), added];
        CHECK(configure("{\"blurRadius\":3.5}") == EW_OK);
        CHECK(frame.contentFilters.firstObject == owned(frame, 3.5) && frame.contentFilters.lastObject == added);
        CHECK(configure("{\"includeTitlebar\":false}") == EW_OK);
        CHECK([frame.contentFilters isEqual:@[added]]);
        owned(content, 3.5);
        for (NSWindow *excluded in @[panel, plain, floating, sheet]) CHECK(!excluded.contentView.contentFilters.count);
        CHECK(configure("{\"blurUnfocused\":false}") == EW_OK);
        CHECK(!content.contentFilters.count && (content.contentFilters != nil) == hadFilters);
        CHECK(content.wantsLayer == backed && content.layerUsesCoreImageFilters == originalCI);
        CHECK(configure("{\"blurUnfocused\":true}") == EW_OK);
        owned(content, 3.5);
        CHECK(disable() == EW_OK);
        readStatus(status, @"disabled", 0);
        [first endSheet:sheet];
        [sheet close]; [panel close]; [plain close]; [floating close];
        CHECK(!content.contentFilters.count && content.wantsLayer == backed);

        NSWindow *second = document();
        FocusView *view = [[FocusView alloc] initWithFrame:second.contentView.bounds];
        second.contentView = view;
        view.wantsLayer = YES;
        view.contentFilters = @[];
        view.layerUsesCoreImageFilters = NO;
        BOOL hadArray = view.contentFilters != nil;
        CHECK(!view.layerUsesCoreImageFilters);
        NSWindow *third = document();
        FocusView *hot = [[FocusView alloc] initWithFrame:third.contentView.bounds];
        third.contentView = hot;
        hot.layerUsesCoreImageFilters = NO;
        hot.wantsLayer = NO;
        CHECK(!hot.wantsLayer && !hot.layerUsesCoreImageFilters);
        // This setter runs inside enable. The key and main windows differ;
        // neither may remain blurred when the app becomes active.
        view.onBlur = ^{
            [center postNotificationName:NSWindowDidBecomeKeyNotification object:first];
            [center postNotificationName:NSWindowDidBecomeMainNotification object:second];
            [center postNotificationName:NSApplicationDidBecomeActiveNotification object:NSApp];
        };
        CHECK(enable(NULL) == EW_OK);
        CHECK(!view.onBlur && !view.contentFilters.count && (view.contentFilters != nil) == hadArray);
        CHECK(view.wantsLayer && !view.layerUsesCoreImageFilters);
        CHECK(!content.contentFilters.count && content.wantsLayer == backed);
        [center postNotificationName:NSWindowDidResignKeyNotification object:first];
        owned(content, 3.5);
        CHECK(!view.contentFilters.count);
        [center postNotificationName:NSWindowDidResignMainNotification object:second];
        owned(view, 3.5);
        owned(hot, 3.5);
        CHECK(configure("{\"blurRadius\":4}") == EW_OK);
        hot.watchRelease = YES;
        CALayer *backing = hot.layer;
        CHECK(backing && configure("{\"blurRadius\":8}") == EW_OK);
        CHECK(hot.layer == backing && !hot.layerDrops && !hot.ciDrops);
        owned(hot, 8);
        readStatus(status, @"enabled", 3);
        CHECK(configure("{\"blurRadius\":0.0}") == EW_OK);
        CHECK(hot.layerDrops && hot.ciDrops && !hot.wantsLayer && !hot.layerUsesCoreImageFilters);
        hot.watchRelease = NO;
        readStatus(status, @"enabled", 0);
        CHECK(!view.contentFilters.count && view.wantsLayer && !view.layerUsesCoreImageFilters);
        CHECK(!content.contentFilters.count && content.wantsLayer == backed);
        hot.wantsLayer = YES;
        CHECK(!hot.layerUsesCoreImageFilters);
        CHECK(configure("{\"blurRadius\":4}") == EW_OK);
        // A same-value setter is still an explicit request by the host.
        hot.layerUsesCoreImageFilters = YES;
        hot.contentFilters = @[owned(hot, 4), host];
        [center postNotificationName:NSWindowDidBecomeKeyNotification object:third];
        CHECK([hot.contentFilters isEqual:@[host]] && hot.layerUsesCoreImageFilters && hot.wantsLayer);
        hot.contentFilters = @[];
        hot.layerUsesCoreImageFilters = NO;
        CHECK(!hot.layerUsesCoreImageFilters);
        [center postNotificationName:NSWindowDidResignKeyNotification object:third];
        owned(hot, 4);
        hot.layerUsesCoreImageFilters = YES;
        hot.contentFilters = @[host, owned(hot, 4)];
        [center postNotificationName:NSWindowDidBecomeMainNotification object:second];
        CHECK(!view.contentFilters.count);
        NSWindow *closing = document();
        NSView *closedContent = closing.contentView;
        owned(closedContent, 4);
        view.onBlur = ^{ [closing close]; };
        [center postNotificationName:NSApplicationDidResignActiveNotification object:NSApp];
        CHECK(!view.onBlur && !closing.visible && !closedContent.contentFilters.count);
        owned(view, 4);
        owned(content, 4);
        hot.countReads = YES;
        [center postNotificationName:NSApplicationDidResignActiveNotification object:NSApp];
        hot.countReads = NO;
        CHECK(hot.filterReads == 1);
        readStatus(status, @"enabled", 3);
        view.wantsLayer = NO;
        CHECK(view.wantsLayer);
        CHECK(unload() == EW_OK);
        readStatus(status, @"uninitialized", 0);
        CHECK(dlclose(image) == 0);
        CHECK(!dlopen(argv[1], RTLD_NOLOAD | RTLD_NOW));
        [center postNotificationName:NSWindowDidUpdateNotification object:first];
        [center postNotificationName:NSWindowDidBecomeMainNotification object:second];
        CHECK([frame.contentFilters isEqual:@[added]] && frame.wantsLayer && frame.layerUsesCoreImageFilters);
        CHECK(!content.contentFilters.count && content.wantsLayer == backed && content.layerUsesCoreImageFilters == originalCI);
        CHECK(!view.contentFilters.count && !view.wantsLayer && !view.layerUsesCoreImageFilters);
        CHECK([hot.contentFilters isEqual:@[host]] && hot.wantsLayer && hot.layerUsesCoreImageFilters);
        [third close]; [second close]; [first close];
        printf("%s: documents only, live CI claims, stable layer, status, nested focus/close, pixels; stillResident=false\n", argv[1]);
    }
    return 0;
}
"""


if __name__ == "__main__":
    unittest.main()
