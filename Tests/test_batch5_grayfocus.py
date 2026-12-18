# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""GrayFocus manifest consumers and an owned, nonactivating AppKit host."""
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

MODULE = ROOT / "Modules/GrayFocus"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"desaturateUnfocused": True, "saturation": 0.0, "includeTitlebar": True}


class GrayFocusTests(unittest.TestCase):
    def test_package_contract(self):
        module = load_manifest_file(MODULE / "module.json")
        self.assertEqual(module["id"], "com.macfoundry.gray-focus")
        self.assertEqual(module["entryDylib"], "libGrayFocus.dylib")
        self.assertEqual(module["abiVersion"], 1)
        self.assertEqual(module["author"], "MacFoundry")
        self.assertEqual(module["license"], "MPL-2.0")
        self.assertEqual(module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(module["targets"], [{"bundleId": name, "minOsVersion": "14.0"}
                                                   for name in ("com.apple.TextEdit", "com.apple.Preview", HOST)])
        self.assertEqual(module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, module["configSchema"]), DEFAULTS)

    def test_saturation_limits_and_partial_updates(self):
        schema = load_manifest_file(MODULE / "module.json")["configSchema"]
        current = validate_config({"includeTitlebar": False}, schema)
        for value in (0, 0.375, 1):
            self.assertEqual(validate_config({"saturation": value}, schema, current),
                             {**DEFAULTS, "includeTitlebar": False, "saturation": value})
        for value in (-0.1, 1.5, float("nan"), float("inf"), True, "0.5", None):
            with self.subTest(value=value), self.assertRaises(ManifestValidationError):
                validate_config({"saturation": value}, schema)
        for key in ("desaturateUnfocused", "includeTitlebar", "unknown"):
            with self.subTest(key=key), self.assertRaises(ManifestValidationError):
                validate_config({key: 1}, schema)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_native_filter_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["make", "-C", MODULE, f"OUT_DIR={root}"], check=True)
            image = root / "libGrayFocus.dylib"
            self.assertCountEqual(subprocess.check_output(["lipo", "-archs", image], text=True).split(),
                                  ["arm64", "arm64e"])
            source = root / "host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in ("arm64", "arm64e"):
                with self.subTest(arch=arch):
                    # Force the matching slice: dyld can prefer arm64e even in an arm64 host.
                    thin = root / f"GrayFocus-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    bundle = root / f"GrayFocusHost-{arch}.app/Contents"
                    exe = bundle / "MacOS/GrayFocusHost"
                    exe.parent.mkdir(parents=True)
                    (bundle / "Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": exe.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "clang", "-arch", arch, "-fobjc-arc", "-Wall", "-Wextra", "-Werror",
                                    "-I", ROOT / "SDK/include", source, "-framework", "AppKit",
                                    "-framework", "CoreImage", "-o", exe], check=True)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        print("GrayFocus: arm64e built and verified; host disallows arm64e execution")
                        continue
                    subprocess.run([exe, thin], check=True, timeout=20)


APPKIT_HOST = r"""
#import <AppKit/AppKit.h>
#import <CoreImage/CoreImage.h>
#include <dlfcn.h>
#include <unistd.h>
#include <ew_module_sdk.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)

// A layer-backed host can enable CI and change focus synchronously while
// receiving a new filter list. Both side effects must settle before enable returns.
@interface LayeredView : NSView
@property (copy) dispatch_block_t onFilter;
@end
@implementation LayeredView
- (void)setContentFilters:(NSArray<__kindof CIFilter *> *)filters {
    [super setContentFilters:filters];
    if (!filters.count) return;
    self.layerUsesCoreImageFilters = YES;
    dispatch_block_t action = self.onFilter;
    self.onFilter = nil;
    if (action) action();
}
@end

static NSWindow *document(void) {
    // Titled windows are clamped back onto a display when ordered.
    NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(-30000, -30000, 240, 160)
        styleMask:NSWindowStyleMaskBorderless backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    [window orderBack:nil];
    CHECK(window.visible);
    for (NSScreen *screen in NSScreen.screens) CHECK(!NSIntersectsRect(window.frame, screen.frame));
    return window;
}

static CIFilter *owned(NSView *view, double saturation) {
    CIFilter *match = nil;
    for (CIFilter *filter in view.contentFilters) {
        if (![filter.name hasPrefix:@"com.macfoundry.gray-focus."]) continue;
        CHECK(!match);
        match = filter;
    }
    CHECK(match && [[match valueForKey:kCIInputSaturationKey] doubleValue] == saturation);
    return match;
}

// Exercise the actual CI operation, not just the name or the window's appearance flags.
static void checkRedPixel(CIFilter *installed, BOOL gray) {
    CIFilter *filter = [installed copy];
    CIImage *red = [CIImage imageWithColor:[CIColor colorWithRed:1 green:0 blue:0]];
    [filter setValue:red forKey:kCIInputImageKey];
    uint8_t rgba[4] = {0};
    CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    [[CIContext contextWithOptions:nil] render:filter.outputImage toBitmap:rgba rowBytes:4
        bounds:CGRectMake(0, 0, 1, 1) format:kCIFormatRGBA8 colorSpace:space];
    CGColorSpaceRelease(space);
    CHECK(rgba[3] == 255);
    if (gray) CHECK(rgba[0] > 0 && rgba[0] < 255 && rgba[0] == rgba[1] && rgba[1] == rgba[2]);
    else CHECK(rgba[0] == 255 && rgba[1] == 0 && rgba[2] == 0);
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 2);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        NSWindow *first = document();
        NSView *content = first.contentView, *frame = content.superview;
        frame.wantsLayer = YES;
        content.wantsLayer = NO;
        BOOL contentLayer = content.wantsLayer;
        CIFilter *host = [CIFilter filterWithName:@"CIColorControls"];
        [host setDefaults];
        host.name = @"host.color";
        frame.contentFilters = @[host];
        BOOL frameCI = frame.layerUsesCoreImageFilters;
        CGFloat alpha = first.alphaValue;
        void *image = dlopen(argv[1], RTLD_LOCAL | RTLD_NOW);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable); LOAD(unload);
        ew_host_context_v1_t context = {EW_MODULE_SDK_ABI_VERSION, sizeof(context), getpid(), getuid(),
            NSBundle.mainBundle.bundleIdentifier.UTF8String, argv[0], EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC};
        CHECK(init(&context) == EW_OK);
        CHECK(enable("{\"saturation\":-0.1}") == EW_ERR_INVALID_ARG);
        CHECK(enable(NULL) == EW_OK);
        NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
        // Drive activation notifications in this process only, never take the desktop focus.
        [center postNotificationName:NSApplicationDidResignActiveNotification object:NSApp];
        CHECK(frame.contentFilters.count == 2 && frame.contentFilters.firstObject == host);
        checkRedPixel(owned(frame, 0), YES);
        CHECK(first.alphaValue == alpha);
        CHECK(configure("{\"saturation\":0.375}") == EW_OK);
        for (NSString *bad in @[@"-0.1", @"1.5", @"NaN", @"true", @"null"]) {
            NSString *json = [NSString stringWithFormat:@"{\"saturation\":%@}", bad];
            CHECK(configure(json.UTF8String) == EW_ERR_INVALID_ARG);
            owned(frame, 0.375);
        }
        CHECK(configure("{\"saturation\":1}") == EW_OK);
        CHECK([frame.contentFilters isEqual:@[host]] && frame.wantsLayer && frame.layerUsesCoreImageFilters == frameCI);
        checkRedPixel(frame.contentFilters.firstObject, NO);
        CHECK(configure("{\"saturation\":0}") == EW_OK);
        NSWindow *second = document();
        NSView *other = second.contentView.superview;
        owned(other, 0);
        [center postNotificationName:NSWindowDidBecomeMainNotification object:first];
        owned(frame, 0);
        [center postNotificationName:NSApplicationDidBecomeActiveNotification object:NSApp];
        CHECK([frame.contentFilters isEqual:@[host]]);
        owned(other, 0);
        [center postNotificationName:NSWindowDidBecomeKeyNotification object:second];
        CHECK(!other.contentFilters.count && [frame.contentFilters isEqual:@[host]]);
        [center postNotificationName:NSWindowDidResignMainNotification object:first];
        owned(frame, 0);
        [center postNotificationName:NSWindowDidResignKeyNotification object:second];
        owned(other, 0);
        [center postNotificationName:NSWindowDidBecomeMainNotification object:second];
        CHECK(!other.contentFilters.count);
        owned(frame, 0);
        [center postNotificationName:NSApplicationDidResignActiveNotification object:NSApp];
        owned(other, 0);
        [second close];
        CHECK(!other.contentFilters.count);

        CIFilter *newHost = [CIFilter filterWithName:@"CIGammaAdjust"];
        [newHost setDefaults];
        newHost.name = @"host.gamma";
        frame.contentFilters = @[owned(frame, 0), newHost];
        CHECK(configure("{\"includeTitlebar\":false}") == EW_OK);
        CHECK([frame.contentFilters isEqual:@[newHost]] && frame.wantsLayer);
        owned(content, 0);
        CHECK(content.wantsLayer);
        CHECK(configure("{\"desaturateUnfocused\":false}") == EW_OK);
        CHECK(!content.contentFilters.count && content.wantsLayer == contentLayer);
        CHECK(configure("{\"desaturateUnfocused\":true}") == EW_OK);
        owned(content, 0);
        CHECK(disable() == EW_OK);
        CHECK(!content.contentFilters.count && content.wantsLayer == contentLayer);

        NSWindow *third = document();
        LayeredView *layered = [[LayeredView alloc] initWithFrame:third.contentView.bounds];
        third.contentView = layered;
        layered.wantsLayer = YES;
        layered.layerUsesCoreImageFilters = NO;
        CHECK(layered.wantsLayer && !layered.layerUsesCoreImageFilters);
        layered.onFilter = ^{
            [center postNotificationName:NSWindowDidBecomeKeyNotification object:first];
            [center postNotificationName:NSWindowDidBecomeMainNotification object:third];
            [center postNotificationName:NSApplicationDidBecomeActiveNotification object:NSApp];
        };
        CHECK(enable(NULL) == EW_OK);
        CHECK(!layered.contentFilters.count && !layered.layerUsesCoreImageFilters && layered.wantsLayer);
        CHECK(!content.contentFilters.count && content.wantsLayer == contentLayer);
        [center postNotificationName:NSWindowDidResignMainNotification object:third];
        owned(layered, 0);
        CHECK(layered.layerUsesCoreImageFilters && !content.contentFilters.count);
        [center postNotificationName:NSApplicationDidResignActiveNotification object:NSApp];
        owned(content, 0);
        CHECK(configure("{\"saturation\":1.0}") == EW_OK);
        CHECK(!layered.contentFilters.count && !layered.layerUsesCoreImageFilters && layered.wantsLayer);
        CHECK(!content.contentFilters.count && content.wantsLayer == contentLayer);
        CHECK(configure("{\"saturation\":0.0}") == EW_OK);
        owned(layered, 0);
        CHECK(layered.layerUsesCoreImageFilters);
        owned(content, 0);
        CHECK(unload() == EW_OK);
        CHECK(dlclose(image) == 0);
        CHECK(!dlopen(argv[1], RTLD_NOLOAD | RTLD_NOW));
        [center postNotificationName:NSWindowDidUpdateNotification object:first];
        [center postNotificationName:NSWindowDidBecomeMainNotification object:first];
        CHECK([frame.contentFilters isEqual:@[newHost]] && frame.wantsLayer && frame.layerUsesCoreImageFilters == frameCI);
        CHECK(!content.contentFilters.count && content.wantsLayer == contentLayer && first.alphaValue == alpha);
        CHECK(!layered.contentFilters.count && !layered.layerUsesCoreImageFilters && layered.wantsLayer);
        [third close];
        [first close];
        printf("%s: reentrant focus, CI restoration, saturation bypass, pixels; stillResident=false\n", argv[1]);
    }
    return 0;
}
"""


if __name__ == "__main__":
    unittest.main()
