# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""SwapOptCmd configuration and signed, nonactivating AppKit dispatch tests."""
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

MODULE = ROOT / "Modules/SwapOptCmd"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
ARCHES = ("arm64", "arm64e")
DEFAULTS = {"swapKeyEvents": True, "swapFlagsChanged": True,
            "preserveSystemShortcuts": True, "bypassWhenIMEComposing": True}


class SwapOptCmdTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.package["configSchema"]

    def test_package_contract(self):
        self.assertEqual(self.package["id"], "com.macfoundry.swap-opt-cmd")
        self.assertEqual(self.package["entryDylib"], "libSwapOptCmd.dylib")
        self.assertEqual(self.package["abiVersion"], 1)
        self.assertEqual(self.package["license"], "MPL-2.0")
        self.assertEqual(self.package["author"], "MacFoundry")
        self.assertEqual(self.package["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(self.package["capabilities"], ["observe", "hook_window", "config_ipc"])

    def test_only_terminal_and_owned_fixture(self):
        self.assertCountEqual(self.package["targets"], [{"bundleId": name, "minOsVersion": "14.0"}
                                                       for name in ("com.apple.Terminal", HOST)])

    def test_boolean_defaults_and_incremental_updates(self):
        self.assertEqual(set(self.schema["properties"]), set(DEFAULTS))
        self.assertIs(self.schema["additionalProperties"], False)
        self.assertEqual(self.package["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, self.schema), DEFAULTS)
        current = DEFAULTS
        for key in DEFAULTS:
            updated = validate_config({key: False}, self.schema, current)
            self.assertEqual(updated, {**current, key: False})
            current = updated
        self.assertEqual(validate_config({"swapKeyEvents": True}, self.schema, current),
                         {**current, "swapKeyEvents": True})

    def test_reject_non_booleans_and_unknown_keys(self):
        for key in DEFAULTS:
            for wrong in (0, 1, 0.5, "true", None, [], {}):
                with self.subTest(key=key, wrong=wrong), self.assertRaises(ManifestValidationError):
                    validate_config({key: wrong}, self.schema, DEFAULTS)
        for patch in ([True], "", {"swapKeyEvents": False, "unknown": True}):
            with self.subTest(patch=patch), self.assertRaises(ManifestValidationError):
                validate_config(patch, self.schema, DEFAULTS)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_signed_event_dispatch_and_unload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["make", "-C", MODULE, f"OUT_DIR={root}"], check=True)
            image = root / self.package["entryDylib"]
            self.assertCountEqual(subprocess.check_output(["lipo", "-archs", image], text=True).split(), ARCHES)
            subprocess.run(["codesign", "--verify", "--strict", "--all-architectures", image], check=True)
            for arch in ARCHES:
                with self.subTest(arch=arch):
                    thin = root / f"swap-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    app = root / f"SwapFixture-{arch}.app"
                    binary = app / "Contents/MacOS/SwapFixture"
                    binary.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": binary.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                                    "-fobjc-arc", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include",
                                    "-I", ROOT / "Modules/NoShadows", "-x", "objective-c", "-",
                                    "-framework", "AppKit", "-o", binary], input=APPKIT_HOST, text=True, check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", app], check=True)
                    subprocess.run([binary, thin, arch], check=True, timeout=20,
                                   env={**os.environ, "MF_NO_ACTIVATE": "1"})


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#include <IOKit/hidsystem/ev_keymap.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <string.h>
#include <unistd.h>
#include "CooperativeHooks.h"

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)

static NSEvent *received;
static NSUInteger deliveries;

// Give the fixture a local input focus without ordering a window or taking focus from the user.
@interface SwapFixtureApplication : NSApplication
@property(nonatomic, weak) NSWindow *inputWindow;
@end
@implementation SwapFixtureApplication
- (NSWindow *)keyWindow { return _inputWindow ?: [super keyWindow]; }
// Consume shortcuts here without calling super, as a Terminal subclass can do.
- (void)sendEvent:(NSEvent *)event {
    ++deliveries;
    received = event;
}
@end

// The cooperative chain belongs to the defining class, not this inheriting leaf.
@interface SwapFixtureLeaf : SwapFixtureApplication @end
@implementation SwapFixtureLeaf @end

static IMP appOriginal, peerPrevious, foreignPrevious;
typedef void (*EventSender)(NSApplication *, SEL, NSEvent *);
static __typeof__(&ew_module_unload_v1) unloadDuringDispatch;

static void predecessorEvent(NSApplication *app, SEL selector, NSEvent *event) {
    CHECK(app == NSApp && selector == @selector(sendEvent:));
    if (unloadDuringDispatch) {
        CHECK(unloadDuringDispatch() == EW_ERR_RUNTIME);
        unloadDuringDispatch = NULL;
    }
    ((EventSender)appOriginal)(app, selector, event);
}

static void foreignEvent(NSApplication *app, SEL selector, NSEvent *event) {
    ((EventSender)foreignPrevious)(app, selector, event);
}
static void peerEvent(NSApplication *app, SEL selector, NSEvent *event) {
    ((EventSender)peerPrevious)(app, selector, event);
}

static const NSEventModifierFlags opt = NSEventModifierFlagOption, cmd = NSEventModifierFlagCommand;
static const NSEventType down = NSEventTypeKeyDown, up = NSEventTypeKeyUp, change = NSEventTypeFlagsChanged;

static NSEvent *keyInWindow(NSWindow *window, NSEventType type, NSEventModifierFlags flags,
                            unsigned short code, NSString *text, NSString *plain) {
    NSEvent *event = [NSEvent keyEventWithType:type location:NSMakePoint(23, 17) modifierFlags:flags
        timestamp:1234.5 windowNumber:window.windowNumber context:nil
        characters:text charactersIgnoringModifiers:plain isARepeat:type == down keyCode:code];
    CHECK(event && event.modifierFlags == flags);
    return event;
}

static NSEvent *key(NSEventType type, NSEventModifierFlags flags, unsigned short code, NSString *text) {
    return keyInWindow(NSApp.keyWindow, type, flags, code, text, text);
}

#define EXPECT(event, flags) expectEvent(__LINE__, event, flags, nil)
#define EXPECT_TEXT(event, flags, text) expectEvent(__LINE__, event, flags, text)
static void expectEvent(int line, NSEvent *event, NSEventModifierFlags expected, NSString *expectedText) {
    NSEventModifierFlags before = event.modifierFlags;
    deliveries = 0;
    received = nil;
    [NSApp sendEvent:event];
    CHECK(deliveries == 1 && received && event.modifierFlags == before);
    if (received.modifierFlags != expected) {
        fprintf(stderr, "line %d: event %lu flags %#lx -> %#lx, expected %#lx\n", line,
            (unsigned long)event.type, (unsigned long)before, (unsigned long)received.modifierFlags,
            (unsigned long)expected);
        exit(1);
    }
    CHECK((received == event) == (before == expected));
    CHECK(received.type == event.type && received.timestamp == event.timestamp);
    CHECK(received.windowNumber == event.windowNumber && received.window == event.window);
    CHECK(NSEqualPoints(received.locationInWindow, event.locationInWindow));
    if (event.type == down || event.type == up || event.type == change) CHECK(received.keyCode == event.keyCode);
    if (event.type == down || event.type == up) {
        CHECK(received.isARepeat == event.isARepeat);
        CHECK([received.characters isEqual:expectedText ?: event.characters]);
        CHECK([received.charactersIgnoringModifiers isEqual:event.charactersIgnoringModifiers]);
    }
}

static NSDictionary *decode(const char *buffer) {
    return [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buffer length:strlen(buffer)]
        options:0 error:NULL];
}

static NSDictionary *snapshot(__typeof__(&ew_module_status_v1) status, NSString *state, NSUInteger count) {
    char buffer[4096];
    CHECK(status(buffer, sizeof(buffer)) == EW_OK);
    NSDictionary *record = decode(buffer);
    CHECK([record[@"state"] isEqual:state] && [record[@"activeHooks"] isEqual:@(count)]);
    CHECK([record[@"lastError"] intValue] == ([state isEqual:@"error"] ? EW_ERR_RUNTIME : EW_OK));
    return record[@"configuration"];
}

static void testEvents(void) {
    NSEventModifierFlags rest = NSEventModifierFlagShift | NSEventModifierFlagControl | NSEventModifierFlagCapsLock |
        NSEventModifierFlagFunction | NSEventModifierFlagNumericPad | NX_DEVICELSHIFTKEYMASK;
    NSEventType types[] = {down, up, change};
    for (size_t i = 0; i < 3; ++i) {
        NSEventType type = types[i];
        unsigned short code = type == change ? 58 : 0;
        NSString *text = type == change ? @"" : @"A";
        EXPECT(key(type, opt | rest, code, text), cmd | rest);
        EXPECT(key(type, cmd | rest, type == change ? 55 : code, text), opt | rest);
        EXPECT(key(type, cmd | opt | rest, code, text), cmd | opt | rest);
        EXPECT(key(type, rest, code, text), rest);
        EXPECT(key(type, opt | NX_DEVICELALTKEYMASK | rest, code, text), cmd | NX_DEVICELCMDKEYMASK | rest);
        EXPECT(key(type, cmd | NX_DEVICELCMDKEYMASK, type == change ? 55 : code, text), opt | NX_DEVICELALTKEYMASK);
        EXPECT(key(type, opt | NX_DEVICERALTKEYMASK, type == change ? 61 : code, text), cmd | NX_DEVICERCMDKEYMASK);
        EXPECT(key(type, cmd | NX_DEVICERCMDKEYMASK | rest, type == change ? 54 : code, text),
               opt | NX_DEVICERALTKEYMASK | rest);
        NSEventModifierFlags both = cmd | opt | NX_DEVICELALTKEYMASK | NX_DEVICERCMDKEYMASK;
        EXPECT(key(type, both, code, text), both);
    }
    EXPECT([NSEvent otherEventWithType:NSEventTypeApplicationDefined location:NSZeroPoint modifierFlags:cmd
        timestamp:567.25 windowNumber:NSApp.keyWindow.windowNumber context:nil subtype:0 data1:0 data2:0], cmd);
    for (size_t i = 0; i < 2; ++i) {
        EXPECT(key(types[i], cmd, 12, @"q"), cmd);
        EXPECT(key(types[i], cmd, 4, @"h"), cmd);
        EXPECT(key(types[i], cmd, 46, @"m"), cmd);
        EXPECT(key(types[i], cmd, 48, @"\t"), cmd);
        EXPECT(key(types[i], opt, 12, @"q"), cmd);
        NSEvent *optionF = keyInWindow(NSApp.keyWindow, types[i], opt, 3, @"ƒ", @"f");
        EXPECT_TEXT(optionF, cmd, @"f");
        CHECK([optionF.characters isEqual:@"ƒ"]);
        EXPECT_TEXT(keyInWindow(NSApp.keyWindow, types[i], opt, 14, @"", @"e"), cmd, @"e");
        EXPECT(keyInWindow(NSApp.keyWindow, types[i], opt, 3, @"ƒ", @""), cmd);
        EXPECT(keyInWindow(NSApp.keyWindow, types[i], cmd, 3, @"ƒ", @"f"), opt);
    }
    EXPECT(key(down, cmd, 12, @""), cmd);
    EXPECT(key(down, cmd, 0, @"q"), cmd);
    EXPECT(key(down, cmd, 12, @"a"), opt);
}

static NSWindow *offscreenWindow(void) {
    NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(-30000, -30000, 320, 160)
        styleMask:NSWindowStyleMaskBorderless backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    window.alphaValue = 0;
    window.ignoresMouseEvents = YES;
    window.contentView = [[NSTextView alloc] initWithFrame:window.contentView.bounds];
    CHECK(!window.visible && window.alphaValue == 0 && window.ignoresMouseEvents);
    return window;
}

static void testSettings(__typeof__(&ew_module_configure_v1) configure, NSTextView *input) {
    CHECK(configure("{\"swapKeyEvents\":false}") == EW_OK);
    EXPECT(key(down, opt, 0, @"a"), opt);
    EXPECT(key(up, cmd, 0, @"a"), cmd);
    EXPECT(key(change, cmd, 55, @""), opt);
    CHECK(configure("{\"swapFlagsChanged\":false}") == EW_OK);
    EXPECT(key(change, cmd, 55, @""), cmd);
    EXPECT(key(down, opt, 0, @"a"), opt);
    CHECK(configure("{\"swapKeyEvents\":true,\"preserveSystemShortcuts\":false}") == EW_OK);
    EXPECT(key(up, cmd, 12, @"q"), opt);
    EXPECT(key(change, opt, 58, @""), opt);
    CHECK(configure("{\"swapFlagsChanged\":true,\"preserveSystemShortcuts\":true}") == EW_OK);

    CHECK([NSApp.keyWindow makeFirstResponder:input]);
    [input setMarkedText:@"拼" selectedRange:NSMakeRange(1, 0) replacementRange:NSMakeRange(NSNotFound, 0)];
    CHECK(NSApp.keyWindow.firstResponder == input && [input conformsToProtocol:@protocol(NSTextInputClient)]);
    CHECK(input.hasMarkedText);
    NSWindow *other = offscreenWindow();
    NSTextView *otherInput = (NSTextView *)other.contentView;
    CHECK([other makeFirstResponder:otherInput]);
    NSEvent *targeted = keyInWindow(other, down, opt, 3, @"ƒ", @"f");
    NSEvent *windowless = keyInWindow(nil, up, opt, 0, @"a", @"a");
    CHECK(targeted.window == other && other != NSApp.keyWindow && !windowless.window);
    EXPECT_TEXT(targeted, cmd, @"f");
    EXPECT(windowless, opt);
    EXPECT(key(down, cmd, 0, @"a"), cmd);
    EXPECT(key(up, opt, 0, @"a"), opt);
    EXPECT(key(change, opt, 58, @""), opt);
    CHECK(configure("{\"bypassWhenIMEComposing\":false}") == EW_OK);
    EXPECT(key(down, cmd, 0, @"a"), opt);
    EXPECT(key(change, opt, 58, @""), cmd);
    CHECK(configure("{\"bypassWhenIMEComposing\":true}") == EW_OK);
    [input unmarkText];
    CHECK(!input.hasMarkedText);
    EXPECT(key(down, cmd, 0, @"a"), opt);
    [otherInput setMarkedText:@"音" selectedRange:NSMakeRange(1, 0) replacementRange:NSMakeRange(NSNotFound, 0)];
    CHECK(other.firstResponder == otherInput && otherInput.hasMarkedText && !input.hasMarkedText);
    EXPECT(targeted, opt);
    EXPECT(windowless, cmd);
    [otherInput unmarkText];
    EXPECT_TEXT(targeted, cmd, @"f");
    [other close];
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 3 && getenv("MF_NO_ACTIVATE") && !strcmp(getenv("MF_NO_ACTIVATE"), "1"));
        SwapFixtureApplication *app = [SwapFixtureLeaf sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        NSWindow *window = offscreenWindow();
        NSTextView *input = (NSTextView *)window.contentView;
        app.inputWindow = window;
        Class owner = SwapFixtureApplication.class;
        Method method = class_getInstanceMethod(owner, @selector(sendEvent:));
        Method baseMethod = class_getInstanceMethod(NSApplication.class, @selector(sendEvent:));
        IMP baseOriginal = method_getImplementation(baseMethod);
        CHECK(hookClass(owner, @selector(sendEvent:), (IMP)predecessorEvent, &appOriginal) == EW_OK);
        void *image = dlopen(argv[1], RTLD_LOCAL | RTLD_NOW);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        @autoreleasepool {
            LOAD(descriptor); LOAD(init); LOAD(enable); LOAD(configure); LOAD(status);
            LOAD(probe); LOAD(disable); LOAD(unload);
            const ew_module_manifest_v1_t *desc = descriptor();
            CHECK(desc->abi_version == 1 && !strcmp(desc->module_id, "com.macfoundry.swap-opt-cmd"));
            CHECK(!strcmp(desc->target_bundle_id, "com.apple.Terminal") && !strcmp(desc->license_spdx, "MPL-2.0"));
            CHECK(desc->capabilities == (EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC));
            char buffer[4096];
            CHECK(probe("swap", buffer, sizeof(buffer)) == EW_OK);
            NSDictionary *info = decode(buffer);
            CHECK([info[@"architecture"] isEqual:@(argv[2])] && [info[@"challenge"] isEqual:@"swap"]);
            ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), "com.apple.TextEdit",
                NSBundle.mainBundle.executablePath.fileSystemRepresentation, desc->capabilities};
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
            ctx.target_bundle_id = "com.apple.Terminal";
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED); // Allowed name, wrong main bundle.
            ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
            ctx.granted_capabilities &= ~EW_CAP_HOOK_WINDOW;
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
            ctx.granted_capabilities = desc->capabilities;
            CHECK(init(&ctx) == EW_OK);
            CHECK(enable("{\"swapKeyEvents\":1}") == EW_ERR_INVALID_ARG);
            CHECK(method_getImplementation(method) == (IMP)predecessorEvent);
            CHECK(enable(NULL) == EW_OK);
            CHECK(method_getImplementation(baseMethod) == baseOriginal);
            CHECK(enable(NULL) == EW_ERR_ALREADY_ENABLED);
            NSDictionary *defaults = snapshot(status, @"enabled", 1);
            const char *bad[] = {NULL, "", "[]", "{", "{\"swapKeyEvents\":0}", "{\"swapFlagsChanged\":1}",
                "{\"preserveSystemShortcuts\":\"true\"}", "{\"bypassWhenIMEComposing\":null}",
                "{\"swapFlagsChanged\":[]}", "{\"swapKeyEvents\":false,\"unknown\":true}"};
            for (size_t i = 0; i < sizeof(bad) / sizeof(bad[0]); ++i) {
                CHECK(configure(bad[i]) == EW_ERR_INVALID_ARG);
                CHECK([snapshot(status, @"enabled", 1) isEqual:defaults]);
            }
            testEvents();
            testSettings(configure, input);
            CHECK([snapshot(status, @"enabled", 1) isEqual:defaults]);

            // Refuse to unmap code while the original sender is still on our stack.
            unloadDuringDispatch = unload;
            EXPECT(key(down, opt, 0, @"a"), cmd);
            EXPECT(key(down, opt, 0, @"a"), opt);
            CHECK(disable() == EW_OK && method_getImplementation(method) == (IMP)predecessorEvent);
            CHECK(configure("{\"swapFlagsChanged\":false}") == EW_OK);
            CHECK(enable("{\"swapKeyEvents\":true}") == EW_OK);
            EXPECT(key(change, cmd, 55, @""), cmd);
            CHECK(configure("{\"swapFlagsChanged\":true}") == EW_OK);

            // An uncooperative replacement keeps calling our IMP after the failed stop.
            for (int attempt = 0; attempt < 2; ++attempt) {
                int (*stopModule)(void) = attempt ? unload : disable;
                EXPECT(key(down, opt, 0, @"a"), cmd);
                foreignPrevious = method_setImplementation(method, (IMP)foreignEvent);
                CHECK(stopModule() == EW_ERR_RUNTIME);
                snapshot(status, @"error", 1);
                CHECK(enable(NULL) == EW_ERR_RUNTIME && configure("{}") == EW_ERR_RUNTIME);
                EXPECT(key(down, opt, 0, @"a"), opt);
                EXPECT(key(up, cmd, 0, @"a"), cmd);
                EXPECT(key(change, cmd, 55, @""), cmd);
                CHECK(method_setImplementation(method, foreignPrevious) == (IMP)foreignEvent);
                CHECK(stopModule() == EW_OK && method_getImplementation(method) == (IMP)predecessorEvent);
                snapshot(status, attempt ? @"uninitialized" : @"disabled", 0);
                if (attempt) CHECK(init(&ctx) == EW_OK);
                CHECK(enable(NULL) == EW_OK);
            }
            // A cooperating successor must be rewired around the disappearing image.
            CHECK(hookClass(owner, @selector(sendEvent:), (IMP)peerEvent, &peerPrevious) == EW_OK);
            EXPECT(key(down, opt, 0, @"a"), cmd);
            CHECK(unload() == EW_OK && peerPrevious == (IMP)predecessorEvent);
        }
        CHECK(dlclose(image) == 0);
        CHECK(dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD) == NULL);
        CHECK([received.characters isEqual:@"a"] && received.modifierFlags == cmd);
        EXPECT(key(down, opt, 0, @"a"), opt);
        CHECK(canRevertHooks() == EW_OK);
        revertHooks();
        CHECK(method_getImplementation(method) == appOriginal);
        CHECK(!window.visible);
        app.inputWindow = nil;
        [window close];
        printf("SwapOptCmd %s: subclass sendEvent:, keyDown/keyUp/flagsChanged, left/right masks, both/neither, "
               "Option glyphs/dead keys, Cmd+Q/H/M/Tab, targeted and windowless IME, config, "
               "blocked disable/unload retry and cooperative removal passed; stillResident=false\n", argv[2]);
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
