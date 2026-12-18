# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""ScrollbarsOnTheLeft manifest and offscreen AppKit lifecycle."""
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

MODULE = ROOT / "Modules/ScrollbarsOnTheLeft"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"enabled": True, "forceLegacyScrollerStyle": False, "skipRightToLeft": True}


class ScrollbarsOnTheLeftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.module["configSchema"]

    def test_package_contract(self):
        self.assertEqual(self.module["id"], "com.macfoundry.scrollbars-on-the-left")
        self.assertEqual(self.module["entryDylib"], "libScrollbarsOnTheLeft.dylib")
        self.assertEqual(self.module["abiVersion"], 1)
        self.assertEqual(self.module["author"], "MacFoundry")
        self.assertEqual(self.module["license"], "MPL-2.0")
        self.assertEqual(self.module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(self.module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(self.module["targets"], [{"bundleId": name, "minOsVersion": "14.0"}
                                                      for name in ("com.apple.TextEdit", "com.apple.Preview", HOST)])

    def test_defaults_and_partial_updates(self):
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, self.schema), DEFAULTS)
        current = validate_config({"forceLegacyScrollerStyle": True}, self.schema)
        current = validate_config({"enabled": False, "skipRightToLeft": False}, self.schema, current)
        self.assertEqual(current, {"enabled": False, "forceLegacyScrollerStyle": True, "skipRightToLeft": False})
        self.assertEqual(validate_config({"enabled": True}, self.schema, current), {**current, "enabled": True})

    def test_reject_invalid_changes(self):
        for key in DEFAULTS:
            for value in (0, 1, 0.5, "true", None, [], {}):
                with self.subTest(key=key, value=value), self.assertRaises(ManifestValidationError):
                    validate_config({key: value}, self.schema, DEFAULTS)
        for bad in ({"enabled": False, "unknown": True}, [], True, None):
            with self.subTest(bad=bad), self.assertRaises(ManifestValidationError):
                validate_config(bad, self.schema, DEFAULTS)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_native_layout_and_unload(self):
        from Tests.test_sdk_v1_hooks import _can_execute_arm64e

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
                    thin = root / f"Scrollbars-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    self.assertEqual(subprocess.check_output(["lipo", "-archs", thin], text=True).split(), [arch])
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    app = root / f"ScrollbarsHost-{arch}.app"
                    exe = app / "Contents/MacOS/ScrollbarsHost"
                    exe.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": exe.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "clang", "-arch", arch, "-mmacosx-version-min=14.0", "-fobjc-arc",
                                    "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include", source,
                                    "-I", ROOT / "Modules/NoShadows",
                                    "-framework", "AppKit", "-o", exe], check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", app], check=True)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("arm64e built and verified; host disallows arm64e execution")
                    subprocess.run([exe, thin], check=True, timeout=20)


APPKIT_HOST = r"""
#import <AppKit/AppKit.h>
#import <objc/runtime.h>
#include <dlfcn.h>
#include <unistd.h>
#include <ew_module_sdk.h>
#include <CooperativeHooks.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)

static IMP hostSetter;
static void forwardStyle(NSScrollView *scroll, SEL cmd, NSScrollerStyle style) {
    ((void (*)(NSScrollView *, SEL, NSScrollerStyle))hostSetter)(scroll, cmd, style);
}

static NSScrollView *addView(NSWindow *window, CGFloat y, NSScrollerStyle style, BOOL rtl) {
    NSScrollView *scroll = [[NSScrollView alloc] initWithFrame:NSMakeRect(10, y, 360, 140)];
    scroll.borderType = NSLineBorder;
    scroll.userInterfaceLayoutDirection = rtl ? NSUserInterfaceLayoutDirectionRightToLeft :
                                                NSUserInterfaceLayoutDirectionLeftToRight;
    scroll.hasVerticalScroller = YES;
    scroll.hasHorizontalScroller = YES;
    scroll.autohidesScrollers = NO;
    scroll.documentView = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, 900, 2000)];
    [window.contentView addSubview:scroll];
    scroll.scrollerStyle = style;
    [scroll tile];
    CHECK(scroll.scrollerStyle == style);
    return scroll;
}

static NSScrollView *addRuledView(NSWindow *window, NSScrollerStyle style) {
    NSScrollView *scroll = addView(window, 475, style, NO);
    scroll.hasHorizontalRuler = YES;
    scroll.hasVerticalRuler = YES;
    scroll.rulersVisible = YES;
    [scroll tile];
    return scroll;
}

static void checkLeft(NSScrollView *scroll) {
    NSRect bar = scroll.verticalScroller.frame, clip = scroll.contentView.frame;
    CHECK(NSWidth(bar) > 0 && NSMinX(bar) < NSMinX(clip) && NSMaxX(bar) <= NSMinX(clip));
    CHECK(NSMaxX(clip) <= NSMaxX(scroll.bounds));
}

static void report(const char *phase, NSScrollView *scroll) {
    printf("%s: bar.x=%.1f clip.x=%.1f style=%ld\n", phase, NSMinX(scroll.verticalScroller.frame),
           NSMinX(scroll.contentView.frame), (long)scroll.scrollerStyle);
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 2);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        // Do not order or activate this window; it stays completely offscreen.
        NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(-30000, -30000, 400, 640)
            styleMask:NSWindowStyleMaskTitled backing:NSBackingStoreBuffered defer:NO];
        window.releasedWhenClosed = NO;
        NSScrollView *legacy = addView(window, 10, NSScrollerStyleLegacy, NO);
        NSScrollView *overlay = addView(window, 165, NSScrollerStyleOverlay, NO);
        NSScrollView *rtl = addView(window, 320, NSScrollerStyleOverlay, YES);
        NSScrollView *ruled = addRuledView(window, NSScrollerStyleLegacy);
        NSScrollView *overlaid = addRuledView(window, NSScrollerStyleOverlay);
        NSRect top = overlaid.horizontalRulerView.frame, side = overlaid.verticalRulerView.frame;
        NSRect bottom = overlaid.horizontalScroller.frame, viewport = overlaid.contentView.frame;
        NSScrollView *hostChoice = addView(window, 10, NSScrollerStyleLegacy, NO);
        NSRect hRuler = ruled.horizontalRulerView.frame, vRuler = ruled.verticalRulerView.frame;
        NSRect ruledContent = ruled.contentView.frame;
        NSScrollView *plain = addView(window, 10, NSScrollerStyleOverlay, NO);
        plain.hasVerticalScroller = NO;
        [plain tile];
        NSRect plainContent = plain.contentView.frame;
        NSRect content = legacy.contentView.frame, bar = legacy.verticalScroller.frame;
        NSRect horizontal = legacy.horizontalScroller.frame;
        NSRect overlayContent = overlay.contentView.frame, overlayBar = overlay.verticalScroller.frame;
        NSRect rtlContent = rtl.contentView.frame, rtlBar = rtl.verticalScroller.frame;
        NSUserInterfaceLayoutDirection direction = legacy.contentView.userInterfaceLayoutDirection;
        CHECK(NSMinX(bar) > NSMinX(content) && !window.visible);
        Method method = class_getInstanceMethod(NSScrollView.class, @selector(tile));
        IMP native = method_getImplementation(method);
        Method setter = class_getInstanceMethod(NSScrollView.class, @selector(setScrollerStyle:));
        Method order = class_getInstanceMethod(NSWindow.class, @selector(orderWindow:relativeTo:));
        IMP nativeSetter = method_getImplementation(setter), nativeOrder = method_getImplementation(order);
        report("before", legacy);
        void *image = dlopen(argv[1], RTLD_LOCAL | RTLD_NOW);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable); LOAD(unload);
        ew_host_context_v1_t context = {EW_MODULE_SDK_ABI_VERSION, sizeof(context), getpid(), getuid(),
            NSBundle.mainBundle.bundleIdentifier.UTF8String, argv[0], EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC};
        CHECK(init(&context) == EW_OK);
        CHECK(enable("{\"enabled\":1}") == EW_ERR_INVALID_ARG);
        CHECK(enable(NULL) == EW_OK);
        checkLeft(legacy);
        checkLeft(overlay);
        checkLeft(ruled);
        CGFloat dx = NSMinX(ruled.contentView.frame) - NSMinX(ruledContent);
        CHECK(dx > 0 && NSMaxX(ruled.verticalScroller.frame) <= NSMinX(ruled.verticalRulerView.frame));
        NSRect moved = ruled.horizontalRulerView.frame;
        CHECK(NSMinX(moved) == NSMinX(hRuler) + dx && NSMinY(moved) == NSMinY(hRuler));
        CHECK(NSMaxX(moved) == NSMaxX(ruled.bounds) && NSHeight(moved) == NSHeight(hRuler));
        CHECK(NSEqualRects(NSOffsetRect(vRuler, dx, 0), ruled.verticalRulerView.frame));
        CHECK(overlaid.scrollerStyle == NSScrollerStyleOverlay && overlaid.rulersVisible);
        checkLeft(overlaid);
        CGFloat offset = NSMinX(overlaid.contentView.frame) - NSMinX(viewport);
        CHECK(offset > 0 && NSMaxX(overlaid.contentView.frame) == NSMaxX(viewport));
        CHECK(NSMinX(overlaid.horizontalRulerView.frame) == NSMinX(top) + offset);
        CHECK(NSEqualRects(overlaid.verticalRulerView.frame, NSOffsetRect(side, offset, 0)));
        CHECK(NSMinX(overlaid.horizontalScroller.frame) == NSMinX(bottom) + offset);
        CHECK(NSMaxX(overlaid.horizontalScroller.frame) <= NSMaxX(overlaid.contentView.frame));
        for (NSView *part in @[overlaid.horizontalRulerView, overlaid.verticalRulerView, overlaid.horizontalScroller]) {
            CHECK(!part.hidden && !NSIsEmptyRect(part.frame));
            CHECK(!NSIntersectsRect(part.frame, overlaid.verticalScroller.frame));
        }
        CHECK(NSMinX(legacy.verticalScroller.frame) == NSMinX(content));
        CHECK(NSWidth(legacy.contentView.frame) == NSWidth(content));
        CHECK(NSMinX(legacy.horizontalScroller.frame) > NSMinX(horizontal));
        CHECK(NSMaxX(overlay.contentView.frame) == NSMaxX(overlayContent));
        CHECK(overlay.scrollerStyle == NSScrollerStyleOverlay);
        CHECK(legacy.contentView.userInterfaceLayoutDirection == direction);
        NSRect left = legacy.contentView.frame, reserved = overlay.contentView.frame;
        for (int i = 0; i < 3; i++) { [legacy tile]; [overlay tile]; }
        CHECK(NSEqualRects(left, legacy.contentView.frame) && NSEqualRects(reserved, overlay.contentView.frame));
        CHECK(configure("{\"forceLegacyScrollerStyle\":true}") == EW_OK);
        CHECK(overlay.scrollerStyle == NSScrollerStyleLegacy);
        CHECK(plain.scrollerStyle == NSScrollerStyleOverlay && NSEqualRects(plainContent, plain.contentView.frame));
        checkLeft(overlay);
        report("forced", overlay);
        CHECK(rtl.scrollerStyle == NSScrollerStyleOverlay && NSEqualRects(rtlBar, rtl.verticalScroller.frame));
        CHECK(NSEqualRects(rtlContent, rtl.contentView.frame));
        CHECK(configure("{\"skipRightToLeft\":false}") == EW_OK);
        CHECK(rtl.scrollerStyle == NSScrollerStyleLegacy);
        CHECK(rtl.userInterfaceLayoutDirection == NSUserInterfaceLayoutDirectionRightToLeft);
        checkLeft(rtl);
        CHECK(configure("{\"skipRightToLeft\":true}") == EW_OK);
        CHECK(rtl.scrollerStyle == NSScrollerStyleOverlay && NSEqualRects(rtlBar, rtl.verticalScroller.frame));
        CHECK(configure("{\"enabled\":false,\"forceLegacyScrollerStyle\":0}") == EW_ERR_INVALID_ARG);
        CHECK(configure("{\"unknown\":false}") == EW_ERR_INVALID_ARG);
        CHECK(overlay.scrollerStyle == NSScrollerStyleLegacy);
        checkLeft(overlay);
        CHECK(configure("{\"forceLegacyScrollerStyle\":false}") == EW_OK);
        CHECK(legacy.scrollerStyle == NSScrollerStyleLegacy && overlay.scrollerStyle == NSScrollerStyleOverlay);
        checkLeft(overlay);
        CHECK(configure("{\"forceLegacyScrollerStyle\":true}") == EW_OK);
        hostChoice.scrollerStyle = NSScrollerStyleOverlay;
        CHECK(hostChoice.scrollerStyle == NSScrollerStyleLegacy);
        CHECK(configure("{\"enabled\":false}") == EW_OK);
        CHECK(hostChoice.scrollerStyle == NSScrollerStyleOverlay);
        CHECK(method_getImplementation(method) == native);
        CHECK(NSEqualRects(content, legacy.contentView.frame) && NSEqualRects(bar, legacy.verticalScroller.frame));
        CHECK(NSEqualRects(horizontal, legacy.horizontalScroller.frame));
        CHECK(overlay.scrollerStyle == NSScrollerStyleOverlay && NSEqualRects(overlayContent, overlay.contentView.frame));
        // An outside setter replacement displaces a cooperative host hook.
        // Reject the entire resume, including order and tile, then retry.
        CHECK(hookClass(NSScrollView.class, @selector(setScrollerStyle:), (IMP)forwardStyle, &hostSetter) == EW_OK);
        IMP displaced = method_setImplementation(setter, nativeSetter);
        CHECK(configure("{\"enabled\":true}") == EW_ERR_RUNTIME);
        CHECK(method_getImplementation(order) == nativeOrder && method_getImplementation(method) == native);
        CHECK(method_getImplementation(setter) == nativeSetter);
        method_setImplementation(setter, displaced);
        CHECK(canRevertHooks() == EW_OK);
        revertHooks();
        CHECK(configure("{\"enabled\":true}") == EW_OK);
        CHECK(overlay.scrollerStyle == NSScrollerStyleLegacy);
        checkLeft(legacy);
        // Even a same-value request changes the host's desired restore style.
        CHECK(hostChoice.scrollerStyle == NSScrollerStyleLegacy);
        hostChoice.scrollerStyle = NSScrollerStyleLegacy;
        CHECK(disable() == EW_OK && method_getImplementation(method) == native);
        CHECK(hostChoice.scrollerStyle == NSScrollerStyleLegacy);
        CHECK(method_getImplementation(setter) == nativeSetter && method_getImplementation(order) == nativeOrder);
        CHECK(NSEqualRects(bar, legacy.verticalScroller.frame) && overlay.scrollerStyle == NSScrollerStyleOverlay);
        CHECK(enable("{\"enabled\":false}") == EW_OK && method_getImplementation(method) == native);
        CHECK(configure("{\"enabled\":true}") == EW_OK);
        NSScrollView *late = addView(window, 475, NSScrollerStyleLegacy, NO);
        checkLeft(late);
        [late setFrameSize:NSMakeSize(290, 145)];
        [late tile];
        checkLeft(late);
        hostChoice.scrollerStyle = NSScrollerStyleOverlay;
        CHECK(hostChoice.scrollerStyle == NSScrollerStyleLegacy);
        CHECK(unload() == EW_OK);
        CHECK(dlclose(image) == 0);
        CHECK(!dlopen(argv[1], RTLD_NOLOAD | RTLD_NOW));
        CHECK(method_getImplementation(method) == native);
        CHECK(method_getImplementation(setter) == nativeSetter && method_getImplementation(order) == nativeOrder);
        CHECK(hostChoice.scrollerStyle == NSScrollerStyleOverlay);
        CHECK(NSEqualRects(overlaid.contentView.frame, viewport) && NSEqualRects(overlaid.horizontalScroller.frame, bottom));
        CHECK(NSEqualRects(overlaid.horizontalRulerView.frame, top) && NSEqualRects(overlaid.verticalRulerView.frame, side));
        CHECK(NSEqualRects(content, legacy.contentView.frame) && NSEqualRects(bar, legacy.verticalScroller.frame));
        CHECK(NSMinX(legacy.verticalScroller.frame) > NSMinX(legacy.contentView.frame));
        CHECK(overlay.scrollerStyle == NSScrollerStyleOverlay && NSEqualRects(overlayBar, overlay.verticalScroller.frame));
        CHECK(NSEqualRects(overlayContent, overlay.contentView.frame));
        CHECK(NSEqualRects(hRuler, ruled.horizontalRulerView.frame));
        CHECK(NSEqualRects(vRuler, ruled.verticalRulerView.frame));
        CHECK(NSEqualRects(ruledContent, ruled.contentView.frame));
        CHECK(NSMinX(late.verticalScroller.frame) > NSMinX(late.contentView.frame));
        [late tile];
        report("unloaded", legacy);
        [window close];
        printf("%s: host style requests, conflict rollback, RTL, overlay/legacy rulers, no vertical bar, relayout, unload; stillResident=false\n", argv[1]);
    }
    return 0;
}
"""


if __name__ == "__main__":
    unittest.main()
