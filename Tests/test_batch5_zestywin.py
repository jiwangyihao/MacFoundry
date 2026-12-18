# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""ZestyWin admission and a self-contained, non-activating AppKit consumer."""
import platform
import plistlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Runtime"))
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config

MODULE = ROOT / "Modules/ZestyWin"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"enabled": True, "material": "hudWindow", "blendingMode": "behindWindow",
            "state": "active", "transparentContentBackground": True}
OPTIONS = {"material": ("hudWindow", "sidebar", "underWindowBackground", "popover", "headerView"),
           "blendingMode": ("behindWindow", "withinWindow"),
           "state": ("followsWindowActiveState", "active", "inactive")}


class ZestyWinTests(unittest.TestCase):
    def test_package_contract(self):
        package = load_manifest_file(MODULE / "module.json")
        self.assertEqual(package["id"], "com.macfoundry.zesty-win")
        self.assertEqual(package["entryDylib"], "libZestyWin.dylib")
        self.assertEqual(package["abiVersion"], 1)
        self.assertEqual(package["license"], "MPL-2.0")
        self.assertEqual(package["author"], "MacFoundry")
        self.assertEqual(package["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(package["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual([(t["bundleId"], t["minOsVersion"]) for t in package["targets"]],
                              [(name, "14.0") for name in ("com.apple.TextEdit", "com.apple.Preview", HOST)])
        self.assertEqual(package["defaultConfig"], DEFAULTS)
        schema = package["configSchema"]
        self.assertEqual(validate_config({}, schema), DEFAULTS)
        self.assertEqual(set(schema["properties"]), set(DEFAULTS))
        for name, choices in OPTIONS.items():
            self.assertCountEqual(schema["properties"][name]["enum"], choices)
            for choice in choices:
                self.assertEqual(validate_config({name: choice}, schema), {**DEFAULTS, name: choice})

    def test_reject_invalid_patches(self):
        schema = load_manifest_file(MODULE / "module.json")["configSchema"]
        for key, value in (("material", "menu"), ("blendingMode", "inside"), ("state", "always"),
                           ("material", 13), ("enabled", 1), ("transparentContentBackground", "true"),
                           ("alpha", 0.3)):
            with self.subTest(key=key, value=value), self.assertRaises(ManifestValidationError):
                validate_config({key: value}, schema, DEFAULTS)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "Needs Apple silicon AppKit")
    def test_native_window_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            image = out / "libZestyWin.dylib"
            subprocess.run(["make", "-C", MODULE, f"OUT_DIR={out}"], check=True)
            subprocess.run(["codesign", "--verify", "--strict", "--all-architectures", image], check=True)
            arches = subprocess.check_output(["lipo", "-archs", image], text=True).split()
            self.assertCountEqual(arches, ["arm64", "arm64e"])
            app = out / "ZestyWinFixture.app"
            binary = app / "Contents/MacOS/ZestyWinFixture"
            binary.parent.mkdir(parents=True)
            info = {"CFBundleIdentifier": HOST, "CFBundleExecutable": binary.name,
                    "CFBundlePackageType": "APPL", "LSUIElement": True}
            (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
            subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", "arm64", "-fobjc-arc",
                            "-mmacosx-version-min=14.0", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include",
                            "-x", "objective-c", "-", "-framework", "AppKit", "-o", binary],
                           input=FIXTURE, text=True, check=True)
            subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True)
            subprocess.run([binary, image], check=True, timeout=20)


FIXTURE = r'''
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <unistd.h>
#include <ew_module_sdk.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); return 1; } } while (0)
#define LOAD(name) __typeof__(&ew_module_##name##_v1) name = dlsym(image, "ew_module_" #name "_v1"); CHECK(name)

// NSWindow normally resolves a nil reset to a default color. Exercise a host that exposes nil.
@interface NullableBackgroundWindow : NSWindow {
    BOOL _resetColor;
}
@end
@implementation NullableBackgroundWindow
- (NSColor *)backgroundColor { return _resetColor ? nil : [super backgroundColor]; }
- (void)setBackgroundColor:(NSColor *)color {
    [super setBackgroundColor:color];
    _resetColor = color == nil;
}
@end

static NSWindow *document(Class windowClass, BOOL opaque, NSColor *color) {
    NSWindow *w = [[windowClass alloc] initWithContentRect:NSMakeRect(-8192, -8192, 380, 240)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskResizable backing:NSBackingStoreBuffered defer:NO];
    w.releasedWhenClosed = NO;
    w.backgroundColor = color;
    w.opaque = opaque;
    [w orderBack:nil];
    return w;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        CHECK(argc == 2);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        NSWindow *w = document(NSWindow.class, YES, NSColor.whiteColor);
        NSView *content = w.contentView;
        NSVisualEffectView *existing = [[NSVisualEffectView alloc] initWithFrame:NSMakeRect(0, 0, 40, 20)];
        [content addSubview:existing];
        NSScrollView *scroll = [[NSScrollView alloc] initWithFrame:content.bounds];
        NSTextView *text = [[NSTextView alloc] initWithFrame:scroll.bounds];
        scroll.documentView = text;
        [content addSubview:scroll];
        scroll.backgroundColor = NSColor.yellowColor;
        scroll.drawsBackground = YES;
        text.backgroundColor = NSColor.greenColor;
        text.drawsBackground = NO;
        NSArray *initial = content.subviews;
        NSWindow *second = document(NSWindow.class, NO, NSColor.blueColor);
        NSWindow *reset = document(NullableBackgroundWindow.class, NO, NSColor.whiteColor);
        reset.backgroundColor = nil;
        CHECK(reset.visible && !reset.backgroundColor && !reset.opaque);
        NSTextView *other = [[NSTextView alloc] initWithFrame:second.contentView.bounds];
        [second.contentView addSubview:other];
        other.backgroundColor = NSColor.orangeColor;
        other.drawsBackground = YES;
        CHECK(w.visible && second.visible && scroll.drawsBackground && !text.drawsBackground);
#define BACKGROUNDS (scroll.drawsBackground && !text.drawsBackground && \
    [scroll.backgroundColor isEqual:NSColor.yellowColor] && [text.backgroundColor isEqual:NSColor.greenColor])
#define RESTORED (w.opaque && [w.backgroundColor isEqual:NSColor.whiteColor] && \
    [content.subviews isEqual:initial] && BACKGROUNDS)
        CHECK(RESTORED);
        void *image = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        @autoreleasepool {
            LOAD(descriptor); LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable); LOAD(unload);
            const ew_module_manifest_v1_t *desc = descriptor();
            CHECK(desc->abi_version == 1 && !strcmp(desc->module_id, "com.macfoundry.zesty-win"));
            CHECK(!strcmp(desc->author, "MacFoundry"));
            ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), NSBundle.mainBundle.bundleIdentifier.UTF8String,
                NSBundle.mainBundle.executablePath.fileSystemRepresentation, desc->capabilities};
            CHECK(init(&ctx) == EW_OK);
            CHECK(enable("{\"material\":\"menu\"}") == EW_ERR_INVALID_ARG && RESTORED);
            CHECK(enable("{}") == EW_OK);
            NSVisualEffectView *effect = (NSVisualEffectView *)content.subviews.firstObject;
            CHECK([effect isKindOfClass:NSVisualEffectView.class] && effect != existing);
            CHECK(effect.material == NSVisualEffectMaterialHUDWindow && effect.state == NSVisualEffectStateActive);
            CHECK(effect.blendingMode == NSVisualEffectBlendingModeBehindWindow && NSEqualRects(effect.frame, content.bounds));
            CHECK(!w.opaque && [w.backgroundColor isEqual:NSColor.clearColor]);
            CHECK([reset.backgroundColor isEqual:NSColor.clearColor]);
            reset.opaque = YES;
            CHECK(!reset.opaque);
            CHECK(!scroll.drawsBackground && !text.drawsBackground && !other.drawsBackground);
            CHECK([scroll.backgroundColor isEqual:NSColor.clearColor] && [text.backgroundColor isEqual:NSColor.clearColor]);
            [w setContentSize:NSMakeSize(510, 310)];
            CHECK(NSEqualRects(effect.frame, content.bounds));
            CHECK(configure("{\"material\":\"sidebar\",\"blendingMode\":\"withinWindow\",\"state\":\"inactive\"}") == EW_OK);
            CHECK(effect.material == NSVisualEffectMaterialSidebar && effect.state == NSVisualEffectStateInactive);
            CHECK(effect.blendingMode == NSVisualEffectBlendingModeWithinWindow && content.subviews.firstObject == effect);
            CHECK(configure("{\"material\":\"bad\"}") == EW_ERR_INVALID_ARG);
            CHECK(configure("{\"enabled\":false,\"blendingMode\":\"bad\"}") == EW_ERR_INVALID_ARG);
            CHECK(configure("{\"material\":\"popover\",\"blendingMode\":\"behindWindow\",\"state\":\"bad\"}") == EW_ERR_INVALID_ARG);
            CHECK(configure("{\"enabled\":0}") == EW_ERR_INVALID_ARG);
            [w orderBack:nil];
            CHECK(effect.material == NSVisualEffectMaterialSidebar && effect.state == NSVisualEffectStateInactive);
            CHECK(effect.blendingMode == NSVisualEffectBlendingModeWithinWindow && !reset.opaque);
            CHECK(configure("{\"transparentContentBackground\":false}") == EW_OK && BACKGROUNDS);
            CHECK(effect.material == NSVisualEffectMaterialSidebar && effect.superview == content && !w.opaque);
            CHECK(other.drawsBackground && [other.backgroundColor isEqual:NSColor.orangeColor]);
            CHECK(configure("{\"transparentContentBackground\":true}") == EW_OK && !other.drawsBackground);
            [second close];
            CHECK(!second.opaque && [second.backgroundColor isEqual:NSColor.blueColor]);
            CHECK(other.drawsBackground && [other.backgroundColor isEqual:NSColor.orangeColor]);
            CHECK(second.contentView.subviews.count == 1 && second.contentView.subviews.firstObject == other);
            CHECK(configure("{\"enabled\":false}") == EW_OK && RESTORED && !effect.superview);
            CHECK(reset.opaque && !reset.backgroundColor);
            CHECK(configure("{\"enabled\":true,\"material\":\"popover\"}") == EW_OK && !scroll.drawsBackground);
            CHECK([(NSVisualEffectView *)content.subviews.firstObject material] == NSVisualEffectMaterialPopover);
            CHECK(!reset.opaque);
            reset.opaque = NO; // Same as the forced value, but supersedes the previous YES request.
            CHECK(disable() == EW_OK && RESTORED);
            CHECK(!reset.opaque && !reset.backgroundColor);
            CHECK(enable("{\"material\":\"headerView\",\"state\":\"followsWindowActiveState\"}") == EW_OK);
            effect = (NSVisualEffectView *)content.subviews.firstObject;
            CHECK(effect.material == NSVisualEffectMaterialHeaderView && effect.state == NSVisualEffectStateFollowsWindowActiveState);
            CHECK(configure("{\"material\":\"underWindowBackground\"}") == EW_OK);
            CHECK(effect.material == NSVisualEffectMaterialUnderWindowBackground);
            reset.opaque = YES;
            CHECK(!reset.opaque);
            CHECK(unload() == EW_OK && RESTORED);
            CHECK(reset.opaque && !reset.backgroundColor);
        }
        CHECK(dlclose(image) == 0);
        CHECK(dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD) == NULL);
        reset.opaque = NO;
        CHECK(!reset.opaque && !reset.backgroundColor);
        [reset close];
        [w orderBack:nil];
        CHECK(RESTORED);
        [w close];
        puts("ZestyWin: restored windows and views; stillResident=false");
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
