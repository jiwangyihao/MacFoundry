# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""StickerColorPicker admission and an offscreen, nonactivating AppKit consumer."""
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Runtime"), str(ROOT / "Tests")]
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config
from test_sdk_v1_hooks import _can_execute_arm64e

MODULE = ROOT / "Modules/StickerColorPicker"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
PRESETS = ("none", "black", "orange", "slate", "custom")
DEFAULTS = {"preset": "black", "backgroundHex": "#1E1E22", "textHex": "#F5F5F7",
            "applyToNewWindows": True, "addColorMenu": True}


class StickerColorPickerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.module["configSchema"]

    def test_admission(self):
        self.assertEqual(self.module["id"], "com.macfoundry.sticker-color-picker")
        self.assertEqual(self.module["entryDylib"], "libStickerColorPicker.dylib")
        self.assertEqual(self.module["abiVersion"], 1)
        self.assertEqual(self.module["license"], "MPL-2.0")
        self.assertEqual(self.module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(self.module["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertCountEqual(self.module["targets"], [{"bundleId": target, "minOsVersion": "14.0"}
                                                      for target in ("com.apple.Stickies", HOST)])

    def test_presets_and_incremental_changes(self):
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, self.schema), DEFAULTS)
        self.assertIs(self.schema["additionalProperties"], False)
        self.assertEqual(set(self.schema["properties"]), set(DEFAULTS))
        self.assertCountEqual(self.schema["properties"]["preset"]["enum"], PRESETS)
        current = validate_config({"backgroundHex": "#Ab00fF", "applyToNewWindows": False}, self.schema)
        current = validate_config({"textHex": "#00BBDD", "addColorMenu": False}, self.schema, current)
        for preset in PRESETS:
            with self.subTest(preset=preset):
                current = validate_config({"preset": preset}, self.schema, current)
                self.assertEqual(current, {"preset": preset, "backgroundHex": "#Ab00fF", "textHex": "#00BBDD",
                                           "applyToNewWindows": False, "addColorMenu": False})

    def test_reject_non_objects_unknown_keys_and_wrong_types(self):
        for bad in (None, [], 0, True, "{}", {"preset": "none", "enabled": True}, {"preset": "BLACK"},
                    {"preset": "charcoal"}, {"preset": ""}, {"textColor": "#ABCDEF"}):
            with self.subTest(bad=bad), self.assertRaises(ManifestValidationError):
                validate_config(bad, self.schema)
        for key in DEFAULTS:
            for bad in (None, [], {}, 0, 1, 0.5, "true" if isinstance(DEFAULTS[key], bool) else False):
                with self.subTest(key=key, bad=bad), self.assertRaises(ManifestValidationError):
                    validate_config({"preset": "orange", key: bad}, self.schema)

    def test_six_digit_hex_contract(self):
        # The v1 normalizer enforces string lengths, but does not retain pattern.
        # Check the published patterns here and the actual parser in the host.
        properties = json.loads((MODULE / "module.json").read_text())["configSchema"]["properties"]
        for key in ("backgroundHex", "textHex"):
            pattern = re.compile(properties[key]["pattern"])
            for good in ("#000000", "#FFFFFF", "#f90AcE", DEFAULTS[key]):
                with self.subTest(key=key, good=good):
                    self.assertIsNotNone(pattern.fullmatch(good))
                    self.assertEqual(validate_config({key: good}, self.schema)[key], good)
            for bad in ("", "ABCDEF", "#fff", "#12345", "#1234567", "#00000000", "#123456\n",
                        "#G00000", "#00 00f", " 123456", "#１２３４５６", "#00000\x00"):
                with self.subTest(key=key, bad=bad):
                    self.assertIsNone(pattern.fullmatch(bad))
                    if len(bad) != 7:
                        with self.assertRaises(ManifestValidationError):
                            validate_config({key: bad}, self.schema)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_signed_slices_and_offscreen_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["make", "-C", MODULE, f"OUT_DIR={root}"], check=True)
            image = root / self.module["entryDylib"]
            arches = ("arm64", "arm64e")
            self.assertCountEqual(subprocess.check_output(["lipo", "-archs", image], text=True).split(), arches)
            subprocess.run(["codesign", "--verify", "--strict", "--all-architectures", image], check=True)
            source = root / "Host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in arches:
                with self.subTest(arch=arch):
                    thin = root / f"StickerColorPicker-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    self.assertEqual(subprocess.check_output(["lipo", "-archs", thin], text=True).split(), [arch])
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    app = root / f"StickerHost-{arch}.app"
                    exe = app / "Contents/MacOS/StickerHost"
                    exe.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": exe.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                                    "-fobjc-arc", "-fblocks", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include",
                                    "-I", ROOT / "Modules/NoShadows", source, "-framework", "AppKit", "-o", exe],
                                   check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", app], check=True)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("arm64e built and signed; host policy disallows arm64e execution")
                    run = subprocess.run([exe, thin, arch], env={**os.environ, "MF_NO_ACTIVATE": "1"},
                                         capture_output=True, text=True, timeout=30)
                    self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
                    receipt = json.loads(run.stdout)
                    self.assertEqual(receipt["architecture"], arch)
                    self.assertIs(receipt["stillResident"], False)
                    print(run.stdout.strip())


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <ew_module_sdk.h>
#include "CooperativeHooks.h"

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Host.m:%d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)

static NSString *const menuTitle = @"Sticker Color Picker";
static NSRect desktop;

// Do not let AppKit pull titled notes onto a display. Exercise the minimized
// state without creating a visible Dock tile or changing Spaces.
@interface NoteWindow : NSWindow
@property BOOL minimizedForTest;
@end
@implementation NoteWindow
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
- (BOOL)isMiniaturized { return self.minimizedForTest || [super isMiniaturized]; }
@end
@interface ModalStyleNote : NoteWindow
@property BOOL modalStyle;
@end
@implementation ModalStyleNote
- (NSWindowStyleMask)styleMask {
    return [super styleMask] | (self.modalStyle ? NSWindowStyleMaskDocModalWindow : 0);
}
@end
@interface NotePanel : NSPanel
@end
@implementation NotePanel
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

@interface NoteSurface : NSView
@property(nonatomic, strong) NSColor *backgroundColor;
@property NSUInteger subviewReads, backgroundWrites, redrawRequests;
@property BOOL drawsBackground;
@property(strong) NSScrollView *scroller;
@property(strong) NSTextView *editor;
@property(copy) NSArray *original;
@end
@implementation NoteSurface
- (NSArray<__kindof NSView *> *)subviews {
    ++_subviewReads;
    return [super subviews];
}
- (void)setBackgroundColor:(NSColor *)color {
    ++_backgroundWrites;
    _backgroundColor = color;
}
- (void)setNeedsDisplay:(BOOL)flag {
    if (flag) ++_redrawRequests;
    [super setNeedsDisplay:flag];
}
@end

static NSColor *color(unsigned rgb) {
    return [NSColor colorWithSRGBRed:(rgb >> 16) / 255.0 green:((rgb >> 8) & 255) / 255.0
                                blue:(rgb & 255) / 255.0 alpha:1.0];
}

static void checkRGB(NSColor *value, unsigned expected) {
    NSColor *rgb = [value colorUsingColorSpace:NSColorSpace.sRGBColorSpace];
    CHECK(rgb && rgb.alphaComponent == 1.0);
    CHECK(lround(rgb.redComponent * 255) == (long)(expected >> 16));
    CHECK(lround(rgb.greenComponent * 255) == (long)((expected >> 8) & 255));
    CHECK(lround(rgb.blueComponent * 255) == (long)(expected & 255));
}

static NSArray *surfaces(NSWindow *window) {
    NoteSurface *surface = (NoteSurface *)window.contentView;
    NSScrollView *scroll = surface.scroller;
    NSTextView *text = surface.editor;
    return @[window.backgroundColor, surface.backgroundColor, @(surface.drawsBackground),
             scroll.backgroundColor, @(scroll.drawsBackground), text.backgroundColor, @(text.drawsBackground),
             text.textColor ?: (id)NSNull.null, text.insertionPointColor,
             [text.textStorage attribute:NSForegroundColorAttributeName atIndex:6 effectiveRange:NULL] ?: NSNull.null,
             text.typingAttributes[NSForegroundColorAttributeName] ?: NSNull.null];
}

static void restored(NSWindow *window) {
    NoteSurface *surface = (NoteSurface *)window.contentView;
    NSArray *live = surfaces(window);
    if (![live isEqual:surface.original]) NSLog(@"%@ expected %@; actual %@", window, surface.original, live);
    CHECK([live isEqual:surface.original]);
}

static void styled(NSWindow *window, unsigned background, unsigned foreground) {
    NoteSurface *surface = (NoteSurface *)window.contentView;
    CHECK(surface.drawsBackground && surface.scroller.drawsBackground && surface.editor.drawsBackground);
    checkRGB(window.backgroundColor, background);
    checkRGB(surface.backgroundColor, background);
    checkRGB(surface.scroller.backgroundColor, background);
    checkRGB(surface.editor.backgroundColor, background);
    checkRGB(surface.editor.textColor, foreground);
    checkRGB(surface.editor.insertionPointColor, foreground);
    checkRGB([surface.editor.textStorage attribute:NSForegroundColorAttributeName atIndex:6 effectiveRange:NULL], foreground);
}

static NSWindow *note(Class cls, NSWindowStyleMask style, unsigned seed) {
    NSRect rect = NSMakeRect(NSMaxX(desktop) + 2048, NSMinY(desktop) + 100, 380, 200);
    NSWindow *window = [[cls alloc] initWithContentRect:rect styleMask:style backing:NSBackingStoreBuffered defer:NO];
    window.alphaValue = 0;
    window.ignoresMouseEvents = YES;
    window.releasedWhenClosed = NO;
    window.animationBehavior = NSWindowAnimationBehaviorNone;
    window.hidesOnDeactivate = NO;
    window.level = NSNormalWindowLevel;
    NoteSurface *surface = [[NoteSurface alloc] initWithFrame:window.contentView.bounds];
    window.contentView = surface;
    NSScrollView *scroll = [[NSScrollView alloc] initWithFrame:surface.bounds];
    [surface addSubview:scroll];
    NSTextView *text = [[NSTextView alloc] initWithFrame:scroll.contentView.bounds];
    scroll.documentView = text;
    surface.scroller = scroll;
    surface.editor = text;
    text.editable = YES;
    text.richText = YES;
    text.string = @"Note contents";
    window.backgroundColor = color(0xF6E100 + seed);
    surface.backgroundColor = color(0xDCCD00 + seed);
    surface.drawsBackground = (seed & 1) != 0;
    scroll.backgroundColor = color(0xDDE100 + seed);
    scroll.drawsBackground = (seed & 1) == 0;
    text.backgroundColor = color(0xEEF100 + seed);
    text.drawsBackground = NO;
    text.textColor = color(0x012300 + seed);
    text.insertionPointColor = color(0xA20C00 + seed);
    if (seed == 2) [text.textStorage addAttribute:NSForegroundColorAttributeName value:color(0x1567AB)
                                            range:NSMakeRange(5, 4)];
    surface.original = surfaces(window);
    return window;
}

static void placeOffscreen(NSWindow *window) {
    NSWindow *parent = window.sheetParent ?: window;
    NSRect frame = parent.frame;
    frame.origin = NSMakePoint(NSMaxX(desktop) + (window.isSheet ? 4096 : 2048), NSMinY(desktop) + 100);
    [parent setFrame:frame display:NO];
    CHECK(window.visible && window.alphaValue == 0 && window.ignoresMouseEvents);
    CHECK(!NSIntersectsRect(window.frame, desktop) && !NSIntersectsRect(parent.frame, desktop));
    CHECK(!NSApp.isActive);
}

static void show(NSWindow *window) {
    [window orderFront:nil];
    placeOffscreen(window);
}

static void focus(NSWindow *window) {
    // Drive the key-note notification without activating the application.
    [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidBecomeKeyNotification object:window];
}

static NSMenuItem *picker(NSMenu *menu) {
    NSMenuItem *item = [menu itemWithTitle:menuTitle];
    CHECK(item && item.submenu && item.submenu.numberOfItems == 5);
    CHECK([item.identifier isEqual:@"com.macfoundry.sticker-color-picker.colors"]);
    return item;
}

static void choose(NSMenu *menu, NSString *title) {
    NSMenu *submenu = picker(menu).submenu;
    NSMenuItem *item = [submenu itemWithTitle:title];
    CHECK(item && item.enabled && item.target && item.action);
    [submenu performActionForItemAtIndex:[submenu indexOfItem:item]];
    CHECK(item.state == NSControlStateValueOn);
    for (NSMenuItem *other in submenu.itemArray) {
        if (other != item) CHECK(other.state == NSControlStateValueOff);
    }
}

static void detached(NSMenuItem *root, NSArray<NSMenuItem *> *items) {
    CHECK(!root.menu && !root.target && !root.action && !root.submenu);
    for (NSMenuItem *item in items) CHECK(!item.menu && !item.target && !item.action);
}

static NSDictionary *decode(const char *buf) {
    NSData *data = [NSData dataWithBytes:buf length:strlen(buf)];
    NSDictionary *result = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CHECK([result isKindOfClass:NSDictionary.class]);
    return result;
}

typedef int (*StatusFn)(char *, size_t);
static NSDictionary *snapshot(StatusFn status) {
    char buf[4096];
    CHECK(status(buf, sizeof(buf)) == EW_OK);
    return decode(buf);
}

static void expect(StatusFn status, NSString *state, NSUInteger count, NSString *preset, BOOL menu) {
    NSDictionary *result = snapshot(status);
    NSDictionary *metrics = result[@"metrics"];
    BOOL blocked = [state isEqual:@"error"];
    CHECK([result[@"state"] isEqual:state]);
    CHECK([result[@"lastError"] intValue] == (blocked ? EW_ERR_RUNTIME : EW_OK));
    CHECK(([result[@"activeHooks"] unsignedIntegerValue] != 0) == (blocked || [state isEqual:@"enabled"]));
    CHECK([metrics[@"styledWindowCount"] isEqual:@(count)]);
    CHECK([metrics[@"activePreset"] isEqual:preset]);
    CHECK([metrics[@"menuInstalled"] isEqual:@(menu)]);
}

static IMP previousPeer, displaced;
static void peerOrder(NSWindow *window, SEL cmd, id sender) {
    ((void (*)(NSWindow *, SEL, id))previousPeer)(window, cmd, sender);
}
static void externalOrder(NSWindow *window, SEL cmd, id sender) {
    ((void (*)(NSWindow *, SEL, id))displaced)(window, cmd, sender);
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 3 && getenv("MF_NO_ACTIVATE") && !strcmp(getenv("MF_NO_ACTIVATE"), "1"));
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        CHECK(!NSApp.isActive && [NSBundle.mainBundle.bundleIdentifier isEqual:@"com.macfoundry.ecosystem.batch2-fixture"]);
        CHECK([[NSBundle.mainBundle objectForInfoDictionaryKey:@"LSUIElement"] boolValue]);
        for (NSScreen *screen in NSScreen.screens) desktop = NSUnionRect(desktop, screen.frame);
        CHECK(!NSIsEmptyRect(desktop));
        NSMenu *root = [[NSMenu alloc] initWithTitle:@"StickerHost"];
        [root addItemWithTitle:@"Host" action:NULL keyEquivalent:@""].submenu = [[NSMenu alloc] initWithTitle:@"Host"];
        NSMenu *colors = [[NSMenu alloc] initWithTitle:@"Color"];
        NSMenuItem *colorRoot = [root addItemWithTitle:@"Color" action:NULL keyEquivalent:@""];
        colorRoot.submenu = colors;
        NSMenu *windows = [[NSMenu alloc] initWithTitle:@"Window"];
        [root addItemWithTitle:@"Window" action:NULL keyEquivalent:@""].submenu = windows;
        NSApp.mainMenu = root;
        NSApp.windowsMenu = windows;
        NSButton *hostTarget = [NSButton new];
        NSMenuItem *hostItem = [colors addItemWithTitle:@"Yellow" action:@selector(performClick:) keyEquivalent:@""];
        hostItem.target = hostTarget;

        NSWindowStyleMask titled = NSWindowStyleMaskTitled;
        NSWindow *first = note(NoteWindow.class, NSWindowStyleMaskBorderless, 1);
        NSWindow *second = note(NoteWindow.class, titled, 2);
        NSWindow *panel = note(NotePanel.class, titled, 3);
        ModalStyleNote *mask = (ModalStyleNote *)note(ModalStyleNote.class, titled, 5);
        NSWindow *floating = note(NoteWindow.class, titled, 6);
        floating.level = NSFloatingWindowLevel;
        NSWindow *readOnly = note(NoteWindow.class, titled, 7);
        NoteSurface *locked = (NoteSurface *)readOnly.contentView;
        locked.editor.editable = NO;
        locked.original = surfaces(readOnly);
        NSWindow *parent = note(NoteWindow.class, titled, 8);
        NSWindow *sheet = note(NoteWindow.class, titled, 9);
        for (NSWindow *window in @[first, second, panel, mask, floating, readOnly, parent]) show(window);
        mask.modalStyle = YES;
        [parent beginSheet:sheet completionHandler:nil];
        placeOffscreen(sheet);
        CHECK(sheet.isSheet && sheet.sheetParent == parent && parent.attachedSheet == sheet);
        CHECK(panel.level == NSNormalWindowLevel && mask.level == NSNormalWindowLevel);
        CHECK(mask.styleMask & NSWindowStyleMaskDocModalWindow);
        CHECK(!(first.styleMask & NSWindowStyleMaskTitled));
        NSArray *excluded = @[panel, mask, floating, readOnly, parent, sheet];
        for (NSWindow *window in excluded) restored(window);

        void *image = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        LOAD(init); LOAD(enable); LOAD(disable); LOAD(configure); LOAD(status); LOAD(probe); LOAD(unload);
        char buf[4096];
        CHECK(probe("note-colors", buf, sizeof(buf)) == EW_OK);
        NSDictionary *identity = decode(buf);
        CHECK([identity[@"moduleId"] isEqual:@"com.macfoundry.sticker-color-picker"]);
        CHECK([identity[@"architecture"] isEqual:@(argv[2])] && [identity[@"challenge"] isEqual:@"note-colors"]);
        CHECK(enable(NULL) == EW_ERR_NOT_INITIALIZED);
        ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
            NSBundle.mainBundle.bundleIdentifier.UTF8String, argv[0], EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW};
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.granted_capabilities |= EW_CAP_CONFIG_IPC;
        ctx.target_bundle_id = "com.apple.TextEdit";
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
        CHECK(init(&ctx) == EW_OK && init(&ctx) == EW_ERR_ALREADY_INITIALIZED);
        CHECK(status(buf, 1) == EW_ERR_BUFFER_TOO_SMALL);
        NSDictionary *defaults = snapshot(status)[@"configuration"];
        CHECK([defaults[@"preset"] isEqual:@"black"] && [defaults[@"backgroundHex"] isEqual:@"#1E1E22"]);
        CHECK([defaults[@"textHex"] isEqual:@"#F5F5F7"] && [defaults[@"addColorMenu"] isEqual:@YES]);
        CHECK([defaults[@"applyToNewWindows"] isEqual:@YES]);
        CHECK(configure(NULL) == EW_ERR_INVALID_ARG && configure("") == EW_ERR_INVALID_ARG);
        CHECK(enable("{\"preset\":\"orange\",\"textHex\":\"#00000g\"}") == EW_ERR_INVALID_ARG);
        expect(status, @"disabled", 0, @"none", NO);

        SEL front = @selector(orderFront:), keyFront = @selector(makeKeyAndOrderFront:);
        Method order = class_getInstanceMethod(NSWindow.class, front);
        Method keyOrder = class_getInstanceMethod(NSWindow.class, keyFront);
        Method click = class_getInstanceMethod(NSButton.class, @selector(performClick:));
        IMP original = method_getImplementation(order), originalKey = method_getImplementation(keyOrder);
        IMP originalClick = method_getImplementation(click);
        // Refuse an incompatible second hook without leaking the first hook or patch.
        CHECK(hookClass(NSWindow.class, keyFront, (IMP)peerOrder, &previousPeer) == EW_OK);
        displaced = method_setImplementation(keyOrder, (IMP)externalOrder);
        CHECK(enable("{\"preset\":\"orange\"}") == EW_ERR_RUNTIME);
        CHECK(method_getImplementation(order) == original && [snapshot(status)[@"configuration"] isEqual:defaults]);
        CHECK(method_setImplementation(keyOrder, displaced) == (IMP)externalOrder);
        CHECK(canRevertHooks() == EW_OK);
        revertHooks();
        CHECK(enable(NULL) == EW_OK && enable(NULL) == EW_ERR_ALREADY_ENABLED);
        focus(first);
        expect(status, @"enabled", 2, @"black", YES);
        CHECK(![windows itemWithTitle:menuTitle]);
        styled(first, 0, 0xFFFFFF);
        styled(second, 0, 0xFFFFFF);
        for (NSWindow *window in excluded) restored(window);

        // Repeated display updates (including caret blinks) must be passive.
        NoteSurface *steady = (NoteSurface *)first.contentView;
        NSUInteger reads = steady.subviewReads, writes = steady.backgroundWrites, redraws = steady.redrawRequests;
        CHECK(reads && writes);
        for (NSUInteger i = 0; i < 32; ++i)
            [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:first];
        CHECK(steady.subviewReads == reads && steady.backgroundWrites == writes && steady.redrawRequests == redraws);
        styled(first, 0, 0xFFFFFF);

        CHECK(configure("{\"preset\":\"orange\"}") == EW_OK);
        styled(first, 0xFF9500, 0);
        styled(second, 0xFF9500, 0);
        CHECK(configure("{\"preset\":\"custom\",\"backgroundHex\":\"#05aBf0\"}") == EW_OK);
        styled(first, 0x05ABF0, 0xF5F5F7);
        CHECK(configure("{\"textHex\":\"#bCD012\"}") == EW_OK);
        styled(first, 0x05ABF0, 0xBCD012);
        styled(second, 0x05ABF0, 0xBCD012);
        expect(status, @"enabled", 2, @"custom", YES);

        NSDictionary *before = snapshot(status);
        NSMenuItem *retained = picker(colors);
        for (NSString *bad in @[@"", @" ", @"{", @"null", @"42", @"[]", @"true", @"\"object\"",
                @"{\"preset\":\"none\",\"unknown\":true}", @"{\"preset\":\"charcoal\"}", @"{\"preset\":false}",
                @"{\"addColorMenu\":0}", @"{\"applyToNewWindows\":1}", @"{\"addColorMenu\":\"true\"}",
                @"{\"applyToNewWindows\":null}", @"{\"backgroundHex\":1234567}", @"{\"textHex\":[]}"]) {
            CHECK(configure(bad.UTF8String) == EW_ERR_INVALID_ARG);
            CHECK([snapshot(status) isEqual:before]);
        }
        for (NSString *key in @[@"backgroundHex", @"textHex"]) {
            for (NSString *bad in @[@"#123", @"123456", @"#12345678", @"#gg0000", @"#00 000", @"#１２３４５６",
                                    @" 123456", @"#abcde\\u0000", @"#abcdef\\n"]) {
                NSString *patch = [NSString stringWithFormat:@"{\"addColorMenu\":false,\"preset\":\"none\",\"%@\":\"%@\"}", key, bad];
                CHECK(configure(patch.UTF8String) == EW_ERR_INVALID_ARG);
                CHECK([snapshot(status) isEqual:before] && picker(colors) == retained);
                styled(first, 0x05ABF0, 0xBCD012);
            }
        }

        choose(colors, @"Orange");
        styled(first, 0xFF9500, 0);
        styled(second, 0x05ABF0, 0xBCD012);
        expect(status, @"enabled", 2, @"orange", YES);
        choose(colors, @"Black");
        styled(first, 0, 0xFFFFFF);
        choose(colors, @"Slate");
        styled(first, 0x374151, 0xFFFFFF);
        choose(colors, @"Custom");
        styled(first, 0x05ABF0, 0xBCD012);
        choose(colors, @"Restore Default");
        show(first);
        restored(first);
        styled(second, 0x05ABF0, 0xBCD012);
        expect(status, @"enabled", 1, @"none", YES);
        NSArray *items = retained.submenu.itemArray;
        CHECK(configure("{\"addColorMenu\":false}") == EW_OK);
        detached(retained, items);
        expect(status, @"enabled", 1, @"none", NO);
        [root removeItem:colorRoot];
        CHECK(configure("{\"addColorMenu\":true}") == EW_OK);
        CHECK(![colors itemWithTitle:menuTitle]);
        choose(windows, @"Slate");
        styled(first, 0x374151, 0xFFFFFF);
        retained = picker(windows);
        items = retained.submenu.itemArray;
        [root insertItem:colorRoot atIndex:1];
        CHECK(configure("{\"preset\":\"none\"}") == EW_OK);
        detached(retained, items);
        restored(first);
        restored(second);
        expect(status, @"enabled", 0, @"none", YES);
        CHECK(configure("{\"preset\":\"slate\"}") == EW_OK);
        styled(first, 0x374151, 0xFFFFFF);
        styled(second, 0x374151, 0xFFFFFF);
        NoteWindow *normal = (NoteWindow *)first;
        normal.minimizedForTest = YES;
        [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidMiniaturizeNotification object:first];
        restored(first);
        normal.minimizedForTest = NO;
        [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidDeminiaturizeNotification object:first];
        styled(first, 0x374151, 0xFFFFFF);
        CHECK(configure("{\"preset\":\"custom\"}") == EW_OK);
        NSDictionary *custom = snapshot(status)[@"configuration"];
        retained = picker(colors);
        items = retained.submenu.itemArray;
        CHECK(disable() == EW_OK);
        detached(retained, items);
        restored(first);
        restored(second);
        expect(status, @"disabled", 0, @"none", NO);
        CHECK(enable("") == EW_OK && [snapshot(status)[@"configuration"] isEqual:custom]);
        styled(first, 0x05ABF0, 0xBCD012);
        styled(second, 0x05ABF0, 0xBCD012);

        // Changing the palette never needs to unlink hooks. Exercise both a
        // cooperative successor and a forwarding replacement outside the chain.
        CHECK(hookClass(NSWindow.class, front, (IMP)peerOrder, &previousPeer) == EW_OK);
        CHECK(configure("{\"preset\":\"orange\"}") == EW_OK);
        styled(first, 0xFF9500, 0);
        styled(second, 0xFF9500, 0);
        displaced = method_setImplementation(order, (IMP)externalOrder);
        CHECK(displaced == (IMP)peerOrder);
        CHECK(configure("{\"preset\":\"custom\"}") == EW_OK);
        styled(first, 0x05ABF0, 0xBCD012);
        styled(second, 0x05ABF0, 0xBCD012);
        CHECK(method_getImplementation(order) == (IMP)externalOrder);
        // Disable still has to release the entire UI before reporting blockage.
        retained = picker(colors);
        items = retained.submenu.itemArray;
        CHECK(disable() == EW_ERR_RUNTIME);
        detached(retained, items);
        restored(first);
        restored(second);
        expect(status, @"error", 0, @"none", NO);
        CHECK(method_getImplementation(order) == (IMP)externalOrder && enable(NULL) == EW_ERR_RUNTIME);
        show(first);
        focus(first);
        restored(first);
        CHECK(![colors itemWithTitle:menuTitle]);
        CHECK(method_setImplementation(order, displaced) == (IMP)externalOrder);
        CHECK(disable() == EW_OK && previousPeer == original && canRevertHooks() == EW_OK);
        revertHooks();
        CHECK(method_getImplementation(order) == original && method_getImplementation(keyOrder) == originalKey);
        CHECK(method_getImplementation(click) == originalClick);
        CHECK(enable(NULL) == EW_OK && [snapshot(status)[@"configuration"] isEqual:custom]);
        focus(first);
        styled(first, 0x05ABF0, 0xBCD012);
        expect(status, @"enabled", 2, @"custom", YES);

        NSWindow *late = note(NoteWindow.class, NSWindowStyleMaskBorderless, 10);
        show(late);
        styled(late, 0x05ABF0, 0xBCD012);
        expect(status, @"enabled", 3, @"custom", YES);
        CHECK(configure("{\"applyToNewWindows\":false}") == EW_OK);
        NSWindow *manual = note(NoteWindow.class, titled, 11);
        show(manual);
        focus(manual);
        restored(manual);
        expect(status, @"enabled", 3, @"none", YES);
        choose(colors, @"Orange");
        styled(manual, 0xFF9500, 0);
        [manual close];
        restored(manual);
        [late close];
        restored(late);
        focus(second);
        choose(colors, @"Black");
        styled(first, 0x05ABF0, 0xBCD012);
        styled(second, 0, 0xFFFFFF);
        expect(status, @"enabled", 2, @"black", YES);
        for (NSWindow *window in excluded) restored(window);

        retained = picker(colors);
        items = retained.submenu.itemArray;
        displaced = method_setImplementation(order, (IMP)externalOrder);
        CHECK(unload() == EW_ERR_RUNTIME);
        detached(retained, items);
        restored(first);
        restored(second);
        expect(status, @"error", 0, @"none", NO);
        CHECK(method_getImplementation(order) == (IMP)externalOrder);
        CHECK(method_setImplementation(order, displaced) == (IMP)externalOrder);
        CHECK(unload() == EW_OK);
        expect(status, @"uninitialized", 0, @"none", NO);
        CHECK(method_getImplementation(order) == original && method_getImplementation(keyOrder) == originalKey);
        CHECK(method_getImplementation(click) == originalClick);
        CHECK(dlclose(image) == 0);
        void *resident = dlopen(argv[1], RTLD_NOLOAD | RTLD_NOW);
        CHECK(!resident);
        [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:first];
        show(second);
        restored(first);
        restored(second);
        detached(retained, items);
        CHECK([retained.title isEqual:menuTitle] && ![colors itemWithTitle:menuTitle] && ![windows itemWithTitle:menuTitle]);
        CHECK(hostItem.menu == colors && hostItem.target == hostTarget && hostItem.action == @selector(performClick:));
        [parent endSheet:sheet];
        mask.modalStyle = NO;
        for (NSWindow *window in excluded) [window close];
        [second close];
        [first close];
        CHECK(!NSApp.isActive);
        printf("{\"architecture\":\"%s\",\"stillResident\":%s}\n", argv[2], resident ? "true" : "false");
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
