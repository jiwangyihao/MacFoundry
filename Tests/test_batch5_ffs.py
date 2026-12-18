# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Manifest validation and a disposable, non-activating AppKit host for FFS."""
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
from Verification.Batch2Modules.run import ARCHES, build_package

HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"zoomOnGreenButton": True, "optionClickEntersFullscreen": True}


def manifest(name):
    return load_manifest_file(ROOT / "Modules" / name / "module.json")


class FFS(unittest.TestCase):
    def test_admission_and_coexistence(self):
        module = manifest("FFS")
        self.assertEqual(module["id"], "com.macfoundry.ffs-zoom")
        self.assertEqual(module["entryDylib"], "libFFS.dylib")
        self.assertEqual(module["abiVersion"], 1)
        self.assertEqual(module["license"], "MPL-2.0")
        self.assertEqual(module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(module["targets"], [{"bundleId": bundle, "minOsVersion": "14.0"}
                                                  for bundle in ("com.apple.TextEdit", "com.apple.Preview", HOST)])
        self.assertEqual(check_manifest_conflicts(module, [manifest("LessWidgets"),
                                                           manifest("StopStoplightLight")]), [])

    def test_only_boolean_overrides(self):
        module = manifest("FFS")
        schema = module["configSchema"]
        self.assertEqual(module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, schema), DEFAULTS)
        self.assertEqual(set(schema["properties"]), set(DEFAULTS))
        for key in DEFAULTS:
            self.assertEqual(validate_config({key: False}, schema), {**DEFAULTS, key: False})
            for value in (0, 1, "true", None):
                with self.subTest(key=key, value=value), self.assertRaises(ManifestValidationError):
                    validate_config({key: value}, schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"hideZoom": True}, schema)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "Requires Apple silicon AppKit")
    def test_appkit_clicks_and_true_unload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "FFS"
            build_package(package)  # Checks signatures, both slices, unloadable sections and ABI exports.
            for arch in ARCHES:
                with self.subTest(architecture=arch):
                    self.run_fixture(root, package, arch)

    @staticmethod
    def run_fixture(root, package, arch):
        image = root / f"libFFS-{arch}.dylib"
        subprocess.run(["lipo", package / "libFFS.dylib", "-thin", arch, "-output", image], check=True)
        subprocess.run(["codesign", "--verify", "--strict", image], check=True)
        app = root / f"FFSFixture-{arch}.app"
        binary = app / "Contents/MacOS/FFSFixture"
        binary.parent.mkdir(parents=True)
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": HOST, "CFBundleExecutable": binary.name,
            "CFBundlePackageType": "APPL", "LSBackgroundOnly": True,
        }))
        subprocess.run(["xcrun", "clang", "-arch", arch, "-fobjc-arc", "-Wall", "-Wextra", "-Werror",
                        "-mmacosx-version-min=14.0", "-I", ROOT / "SDK/include", "-framework", "AppKit",
                        "-x", "objective-c", "-", "-o", binary], input=APPKIT, text=True, check=True)
        subprocess.run(["codesign", "-fs", "-", "--timestamp=none", app], check=True)
        if arch == "arm64e" and not _can_execute_arm64e():
            print("FFS: arm64e built and verified; host disallows arm64e execution")
            return
        subprocess.run([binary, image], check=True, timeout=15)


# Record the selectors AppKit actually delivers without taking over a desktop
# Space. Only the isolated host defines classes; the loaded bundle must unmap.
APPKIT = r'''
#import <AppKit/AppKit.h>
#import <objc/runtime.h>
#include <dlfcn.h>
#include <unistd.h>
#include <ew_module_sdk.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "%d: %s\n", __LINE__, #expr); exit(1); } } while (0)

@interface FixtureApp : NSApplication
@property(strong) NSEvent *clickEvent;
@end
@implementation FixtureApp
- (NSEvent *)currentEvent { return self.clickEvent; }
@end

@interface FixtureWindow : NSWindow
@property SEL received;
@property(weak) id source;
@property BOOL redispatch;
@property SEL redispatchedFrom;
@property NSUInteger zoomLookups;
@end
@implementation FixtureWindow
- (NSButton *)standardWindowButton:(NSWindowButton)kind {
    if (kind == NSWindowZoomButton) self.zoomLookups++;
    return [super standardWindowButton:kind];
}
- (void)record:(SEL)action from:(id)sender {
    self.received = action;
    self.source = sender;
    if (self.redispatch) {
        self.redispatch = NO;
        self.redispatchedFrom = action;
        NSButton *button = sender;
        CHECK([NSApp sendAction:button.action to:button.target from:button]);
    }
}
- (void)zoom:(id)sender { [self record:_cmd from:sender]; }
- (void)toggleFullScreen:(id)sender { [self record:_cmd from:sender]; }
- (void)performZoom:(id)sender { self.received = _cmd; self.source = sender; }
- (void)tileWindowLeft:(id)sender { self.received = _cmd; self.source = sender; }
- (void)hostClick:(id)sender { self.received = _cmd; self.source = sender; }
@end

static FixtureWindow *makeWindow(void) {
    FixtureWindow *w = [[FixtureWindow alloc] initWithContentRect:NSMakeRect(80, 80, 480, 360)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable
        backing:NSBackingStoreBuffered defer:NO];
    w.releasedWhenClosed = NO;
    w.collectionBehavior = NSWindowCollectionBehaviorFullScreenPrimary;
    return w;
}

static NSEvent *mouseUp(NSWindow *w, NSEventModifierFlags flags) {
    return [NSEvent mouseEventWithType:NSEventTypeLeftMouseUp location:NSZeroPoint
        modifierFlags:flags timestamp:0 windowNumber:w.windowNumber context:nil eventNumber:1 clickCount:1 pressure:0];
}

static void click(NSButton *button, NSEventModifierFlags flags, SEL expected) {
    FixtureWindow *w = (FixtureWindow *)button.window;
    CHECK(w && button.enabled);
    w.received = NULL;
    FixtureApp *app = (FixtureApp *)NSApp;
    app.clickEvent = mouseUp(w, flags);
    [button performClick:nil];
    app.clickEvent = nil;
    if (w.received != expected) NSLog(@"Expected %@, received %@", NSStringFromSelector(expected), NSStringFromSelector(w.received));
    CHECK(w.received == expected && w.source == button);
}

static void expectForwarded(NSButton *sender, FixtureWindow *target, SEL action, NSEventModifierFlags flags) {
    FixtureApp *app = (FixtureApp *)NSApp;
    app.clickEvent = mouseUp(sender.window, flags);
    target.received = NULL;
    CHECK([NSApp sendAction:action to:target from:sender]);
    app.clickEvent = nil;
    CHECK(target.received == action && target.source == sender);
}

static NSEventModifierFlags heldOption(id receiver, SEL cmd) {
    (void)receiver; (void)cmd;
    return NSEventModifierFlagOption;
}

static void checkClickRouting(FixtureWindow *first, NSButton *green) {
    NSUInteger lookups = first.zoomLookups;
    [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:first];
    CHECK(first.zoomLookups == lookups);

    first.redispatch = YES;
    click(green, 0, @selector(hostClick:));
    CHECK(first.redispatchedFrom == @selector(zoom:));
    first.redispatch = YES;
    click(green, NSEventModifierFlagOption, @selector(hostClick:));
    CHECK(first.redispatchedFrom == @selector(toggleFullScreen:));
    expectForwarded(green, first, @selector(tileWindowLeft:), 0);
    expectForwarded(green, first, @selector(zoom:), NSEventModifierFlagOption);
    expectForwarded(green, first, @selector(performZoom:), 0);
    expectForwarded(green, first, @selector(toggleFullScreen:), 0);

    // Supply live Option only inside this fixture; never post a desktop key event.
    Method modifiers = class_getClassMethod(NSEvent.class, @selector(modifierFlags));
    IMP original = method_setImplementation(modifiers, (IMP)heldOption);
    @try {
        CHECK(!NSApp.currentEvent);
        first.received = NULL;
        [green performClick:nil];
        CHECK(first.received == @selector(toggleFullScreen:) && first.source == green);
        click(green, 0, @selector(zoom:));  // A real event takes precedence over live flags.
    } @finally {
        method_setImplementation(modifiers, original);
    }

    NSPanel *panel = [[NSPanel alloc] initWithContentRect:first.frame styleMask:first.styleMask
        backing:NSBackingStoreBuffered defer:NO];
    panel.releasedWhenClosed = NO;
    NSButton *panelGreen = [panel standardWindowButton:NSWindowZoomButton];
    CHECK(panelGreen.window == panel);
    panelGreen.target = first;
    panelGreen.action = @selector(hostClick:);
    expectForwarded(panelGreen, first, panelGreen.action, 0);
    [panel close];
}

static void checkUnsupportedFullScreen(NSWindowStyleMask style, NSWindowCollectionBehavior behavior) {
    FixtureWindow *window = makeWindow();
    window.styleMask = style;
    window.collectionBehavior = behavior;
    NSButton *button = [window standardWindowButton:NSWindowZoomButton];
    CHECK(button.window == window);
    button.target = window;
    button.action = @selector(hostClick:);
    expectForwarded(button, window, button.action, NSEventModifierFlagOption);
    CHECK(window.collectionBehavior == behavior);
    [window close];
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 2);
        [FixtureApp sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
        FixtureWindow *first = makeWindow();
        NSButton *green = [first standardWindowButton:NSWindowZoomButton];
        green.target = first;
        green.action = @selector(hostClick:);
        NSWindowCollectionBehavior behavior = first.collectionBehavior;
        click(green, 0, @selector(hostClick:));

        void *image = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
#define GET(name) __typeof__(&ew_module_##name##_v1) name = dlsym(image, "ew_module_" #name "_v1"); CHECK(name)
        GET(descriptor); GET(init); GET(enable); GET(configure); GET(disable); GET(unload);
        const ew_module_manifest_v1_t *module = descriptor();
        CHECK(!strcmp(module->module_id, "com.macfoundry.ffs-zoom"));
        ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), NSBundle.mainBundle.bundleIdentifier.UTF8String,
            argv[0], EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC};
        CHECK(init(&ctx) == EW_OK && enable(NULL) == EW_OK);
        click(green, 0, @selector(zoom:));
        click(green, NSEventModifierFlagOption, @selector(toggleFullScreen:));
        CHECK(first.collectionBehavior == behavior && !green.hidden);
        checkClickRouting(first, green);
        checkUnsupportedFullScreen(first.styleMask, NSWindowCollectionBehaviorFullScreenNone);
        checkUnsupportedFullScreen(first.styleMask, NSWindowCollectionBehaviorFullScreenAuxiliary);
        checkUnsupportedFullScreen(first.styleMask & ~NSWindowStyleMaskResizable, behavior);

        FixtureWindow *second = makeWindow();
        NSButton *other = [second standardWindowButton:NSWindowZoomButton];
        id target = other.target;
        SEL action = other.action;
        NSWindowCollectionBehavior otherBehavior = second.collectionBehavior;
        click(other, 0, @selector(zoom:));
        expectForwarded(green, second, green.action, 0);
        NSButton *custom = [NSButton buttonWithTitle:@"Document action" target:first action:@selector(hostClick:)];
        [first.contentView addSubview:custom];
        click(custom, 0, @selector(hostClick:));
        NSMenuItem *menu = [[NSMenuItem alloc] initWithTitle:@"Enter Full Screen" action:@selector(toggleFullScreen:) keyEquivalent:@""];
        CHECK([NSApp sendAction:menu.action to:first from:menu]);
        CHECK(first.received == menu.action && first.source == menu);

        CHECK(configure("{\"optionClickEntersFullscreen\":false}") == EW_OK);
        click(green, NSEventModifierFlagOption, @selector(zoom:));
        CHECK(configure("{\"zoomOnGreenButton\":0}") == EW_ERR_INVALID_ARG);
        click(green, 0, @selector(zoom:));
        CHECK(configure("{\"zoomOnGreenButton\":false}") == EW_OK);
        CHECK(green.target == first && green.action == @selector(hostClick:) && first.collectionBehavior == behavior);
        CHECK(other.target == target && other.action == action && second.collectionBehavior == otherBehavior);
        click(green, 0, @selector(hostClick:));
        CHECK(configure("{\"zoomOnGreenButton\":true}") == EW_OK);
        click(other, NSEventModifierFlagOption, @selector(zoom:));
        CHECK(disable() == EW_OK);
        click(green, 0, @selector(hostClick:));
        CHECK(enable("{}") == EW_OK);
        click(green, 0, @selector(zoom:));
        CHECK(unload() == EW_OK && dlclose(image) == 0);
        CHECK(dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD) == NULL);
        CHECK(green.target == first && green.action == @selector(hostClick:) && first.collectionBehavior == behavior);
        CHECK(other.target == target && other.action == action && second.collectionBehavior == otherBehavior);
        click(green, 0, @selector(hostClick:));
        [second close];
        [first close];
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
