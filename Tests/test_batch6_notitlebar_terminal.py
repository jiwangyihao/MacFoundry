# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Terminal module admission and an owned, nonactivating AppKit consumer."""
from pathlib import Path
import platform
import plistlib
import signal
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Runtime"))
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config

MODULE = ROOT / "Modules/NoTitleBarTerminal"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"hideTitleBar": True, "movableByBackground": True, "hideShadow": False}
ARCHES = ("arm64", "arm64e")


def can_run_arm64e(root):
    # AMFI on stock Apple silicon can kill even a signed, empty arm64e program.
    # Never treat a signal from the AppKit host or module itself as a skip.
    probe = root / "probe"
    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", "arm64e", "-mmacosx-version-min=14.0",
                    "-x", "c", "-", "-o", probe], input=b"int main(void) { return 0; }\n", check=True)
    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", probe], check=True)
    result = subprocess.run([probe], timeout=10)
    if result.returncode == -signal.SIGKILL:
        return False
    result.check_returncode()
    return True


class NoTitleBarTerminalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.package["configSchema"]

    def test_package_contract(self):
        self.assertEqual(self.package["id"], "com.macfoundry.no-titlebar-terminal")
        self.assertEqual(self.package["entryDylib"], "libNoTitleBarTerminal.dylib")
        self.assertEqual(self.package["abiVersion"], 1)
        self.assertEqual(self.package["author"], "MacFoundry")
        self.assertEqual(self.package["license"], "MPL-2.0")
        self.assertEqual(self.package["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(self.package["capabilities"], ["observe", "hook_window", "config_ipc"])

    def test_only_terminal_and_owned_fixture(self):
        self.assertCountEqual(self.package["targets"], [{"bundleId": name, "minOsVersion": "14.0"}
                                                       for name in ("com.apple.Terminal", HOST)])

    def test_defaults_and_partial_configuration(self):
        self.assertEqual(set(self.schema["properties"]), set(DEFAULTS))
        self.assertEqual(self.package["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, self.schema), DEFAULTS)
        current = DEFAULTS
        for key, default in DEFAULTS.items():
            patch = {key: not default}
            updated = validate_config(patch, self.schema, current)
            self.assertEqual(updated, {**current, **patch})
            current = updated

    def test_reject_invalid_configuration(self):
        for key in DEFAULTS:
            for wrong in (0, 1, 0.5, "true", None, [], {}):
                with self.subTest(key=key, wrong=wrong), self.assertRaises(ManifestValidationError):
                    validate_config({key: wrong}, self.schema, DEFAULTS)
        for patch in ([True], "", {"hideShadow": True, "hideButtons": True}):
            with self.subTest(patch=patch), self.assertRaises(ManifestValidationError):
                validate_config(patch, self.schema, DEFAULTS)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires Apple silicon AppKit")
    def test_signed_window_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["make", "-C", MODULE, f"OUT_DIR={root}"], check=True)
            image = root / self.package["entryDylib"]
            self.assertCountEqual(subprocess.check_output(["lipo", "-archs", image], text=True).split(), ARCHES)
            subprocess.run(["codesign", "--verify", "--strict", "--all-architectures", image], check=True)
            for arch in ARCHES:
                with self.subTest(arch=arch):
                    thin = root / f"terminal-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    self.assertEqual(subprocess.check_output(["lipo", "-archs", thin], text=True).split(), [arch])
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    app = root / f"TerminalFixture-{arch}.app"
                    binary = app / "Contents/MacOS/TerminalFixture"
                    binary.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": binary.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                                    "-fobjc-arc", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include",
                                    "-I", ROOT / "Modules/NoShadows",
                                    "-x", "objective-c", "-", "-framework", "AppKit", "-o", binary],
                                   input=APPKIT_HOST, text=True, check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", app], check=True)
                    if arch == "arm64e" and not can_run_arm64e(root):
                        self.skipTest("signed arm64e probe blocked by host; both slices built and verified")
                    subprocess.run([binary, thin, arch], check=True, timeout=20)


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <string.h>
#include <unistd.h>
#include "CooperativeHooks.h"

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)

// Titled windows normally constrain their frame to a display when ordered.
@interface OffscreenWindow : NSWindow
@end
@implementation OffscreenWindow
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

// Same-value writes never reach NSWindow. They must still survive unload.
@interface FastPathWindow : OffscreenWindow
@property NSUInteger shadowReads;
@end
@implementation FastPathWindow
- (void)setStyleMask:(NSWindowStyleMask)mask {
    if (mask != self.styleMask) [super setStyleMask:mask];
}
- (void)setTitleVisibility:(NSWindowTitleVisibility)value {
    if (value != self.titleVisibility) [super setTitleVisibility:value];
}
- (BOOL)hasShadow { ++_shadowReads; return [super hasShadow]; }
- (void)setHasShadow:(BOOL)value { if (self.hasShadow != value) [super setHasShadow:value]; }
@end

@interface AuxiliaryWindow : OffscreenWindow
@end
@implementation AuxiliaryWindow
- (void)setMovableByWindowBackground:(BOOL)value {
    if (self.movableByWindowBackground != value) [super setMovableByWindowBackground:value];
}
@end

static IMP priorShadow, priorMovement;
static void forwardFlag(NSWindow *window, SEL cmd, BOOL value) {
    IMP prior = cmd == @selector(setHasShadow:) ? priorShadow : priorMovement;
    ((void (*)(NSWindow *, SEL, BOOL))prior)(window, cmd, value);
}

// A third party replacing a cooperating setter breaks the chain. The SDK must
// refuse a new claim on that selector without destroying other active claims.
static Method interruptChain(Class cls, SEL setter, IMP *previous) {
    CHECK(hookClass(cls, setter, (IMP)forwardFlag, previous) == EW_OK);
    Method method = class_getInstanceMethod(cls, setter);
    CHECK(method_setImplementation(method, *previous) == (IMP)forwardFlag);
    return method;
}

static NSDictionary *snapshot(__typeof__(&ew_module_status_v1) status, NSString *state, int error) {
    char buffer[16384];
    CHECK(status(buffer, sizeof(buffer)) == EW_OK);
    NSDictionary *data = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buffer length:strlen(buffer)]
        options:0 error:NULL];
    CHECK([data[@"state"] isEqual:state] && [data[@"lastError"] isEqual:@(error)]);
    return data;
}

static NSDictionary *windowRow(NSDictionary *data, NSWindow *window) {
    for (NSDictionary *row in data[@"metrics"][@"windows"])
        if ([row[@"windowNumber"] isEqual:@(window.windowNumber)]) return row;
    return nil;
}

static NSArray *appearance(NSWindow *w) {
    return @[@(w.styleMask), @(w.titleVisibility), @(w.titlebarAppearsTransparent),
        @(w.movableByWindowBackground), @(w.hasShadow), @([w standardWindowButton:NSWindowCloseButton].hidden),
        @([w standardWindowButton:NSWindowMiniaturizeButton].hidden), @([w standardWindowButton:NSWindowZoomButton].hidden)];
}

static const NSWindowStyleMask documentStyle = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
    NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable;
static const NSWindowStyleMask fullSize = NSWindowStyleMaskFullSizeContentView;

static void pumpAppKit(void) {
    [NSRunLoop.mainRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.01]];
    [NSApp updateWindows];
}

// AppKit may publish a replacement on a later turn. Never repair the button under test.
static NSButton *awaitProxy(NSWindow *w, BOOL requireVisible) {
    NSButton *proxy = [w standardWindowButton:NSWindowDocumentIconButton];
    if (proxy && (!requireVisible || !proxy.hidden)) return proxy;
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:2];
    [w display];
    while ((!proxy || (requireVisible && proxy.hidden)) && deadline.timeIntervalSinceNow > 0) @autoreleasepool {
        pumpAppKit();
        proxy = [w standardWindowButton:NSWindowDocumentIconButton];
    }
    return proxy;
}

static NSWindow *document(Class cls, NSURL *url) {
    NSWindow *w = [[cls alloc] initWithContentRect:NSMakeRect(-30000, -30000, 460, 240)
        styleMask:documentStyle backing:NSBackingStoreBuffered defer:NO];
    w.releasedWhenClosed = NO;
    w.alphaValue = 0;
    w.title = @"Terminal fixture";
    if (url) w.representedURL = url;
    w.hasShadow = YES;
    w.movableByWindowBackground = NO;
    w.titlebarAppearsTransparent = NO;
    w.titleVisibility = NSWindowTitleVisible;
    if (![w isKindOfClass:NSPanel.class]) {
        [w orderBack:nil];
        [w setFrameOrigin:NSMakePoint(-30000, -30000)];
        if (url) {
            [w display];
            NSButton *proxy = awaitProxy(w, NO);
            CHECK(proxy);
            proxy.hidden = NO; // Establish the host preference only at initial creation.
        }
        CHECK(w.visible);
        for (NSScreen *screen in NSScreen.screens) CHECK(!NSIntersectsRect(w.frame, screen.frame));
    }
    return w;
}

#define checkChrome(...) checkChromeAt(__LINE__, __VA_ARGS__)
static void checkChromeAt(int caller, NSWindow *w, BOOL hidden, BOOL drag, BOOL shadow) {
    BOOL documentWindow = [w isKindOfClass:FastPathWindow.class];
    NSButton *proxy = nil;
    if (documentWindow || w.representedURL) {
        proxy = hidden ? [w standardWindowButton:NSWindowDocumentIconButton] : awaitProxy(w, YES);
        fprintf(stderr, "checkChrome caller=%d hidden=%d titleVisibility=%ld representedURL=%d proxy=%p proxy.hidden=%d\n",
            caller, hidden, (long)w.titleVisibility, w.representedURL != nil, proxy, proxy ? proxy.hidden : -1);
        CHECK(w.representedURL);
        // AppKit may remove the proxy entirely when hiding a title, then rebuild it.
        CHECK(hidden ? (!proxy || proxy.hidden) : (proxy && !proxy.hidden));
    }
    CHECK(w.styleMask == (documentStyle | (hidden ? fullSize : 0)));
    CHECK(w.titleVisibility == (hidden ? NSWindowTitleHidden : NSWindowTitleVisible));
    CHECK(w.titlebarAppearsTransparent == hidden);
    CHECK(w.movableByWindowBackground == drag && w.hasShadow == shadow);
    CHECK([w.title isEqualToString:@"Terminal fixture"]);
    for (NSWindowButton kind = NSWindowCloseButton; kind <= NSWindowZoomButton; ++kind) {
        NSButton *button = [w standardWindowButton:kind];
        CHECK(button && button.hidden == hidden);
    }
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 3);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [NSWindow setAllowsAutomaticWindowTabbing:NO];
        NSURL *directory = [NSURL fileURLWithPath:NSHomeDirectory() isDirectory:YES];
        FastPathWindow *w = (FastPathWindow *)document(FastPathWindow.class, directory);
        NSWindow *floating = document(AuxiliaryWindow.class, nil);
        floating.level = NSFloatingWindowLevel;
        NSWindow *parent = document(OffscreenWindow.class, nil);
        NSWindow *sheet = document(OffscreenWindow.class, nil);
        [sheet orderOut:nil];
        sheet.animationBehavior = NSWindowAnimationBehaviorNone;
        [parent beginSheet:sheet completionHandler:nil];
        CHECK(sheet.isSheet && ![sheet isKindOfClass:NSPanel.class]);
        NSArray *sheetBefore = appearance(sheet), *floatingBefore = appearance(floating);
        NSWindow *panel = document(NSPanel.class, nil);
        checkChrome(w, NO, NO, YES);
        NSView *content = w.contentView;
        void *image = dlopen(argv[1], RTLD_LOCAL | RTLD_NOW);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        @autoreleasepool {
            LOAD(descriptor); LOAD(init); LOAD(enable); LOAD(configure); LOAD(status);
            LOAD(probe); LOAD(disable); LOAD(unload);
            const ew_module_manifest_v1_t *desc = descriptor();
            CHECK(desc->abi_version == 1 && !strcmp(desc->module_id, "com.macfoundry.no-titlebar-terminal"));
            CHECK(!strcmp(desc->target_bundle_id, "com.apple.Terminal"));
            CHECK(!strcmp(desc->author, "MacFoundry") && !strcmp(desc->license_spdx, "MPL-2.0"));
            CHECK(desc->capabilities == (EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC));
            char buffer[8192];
            CHECK(probe("terminal", buffer, sizeof(buffer)) == EW_OK);
            NSDictionary *info = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buffer length:strlen(buffer)]
                options:0 error:NULL];
            CHECK([info[@"architecture"] isEqualToString:@(argv[2])]);
            ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), "com.apple.TextEdit",
                NSBundle.mainBundle.executablePath.fileSystemRepresentation, desc->capabilities};
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
            ctx.target_bundle_id = "com.apple.Terminal";  // Allowed name, wrong actual bundle.
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
            ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
            ctx.granted_capabilities &= ~EW_CAP_HOOK_WINDOW;
            CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
            ctx.granted_capabilities = desc->capabilities;
            CHECK(init(&ctx) == EW_OK);
            CHECK(enable("{\"hideTitleBar\":1}") == EW_ERR_INVALID_ARG);
            checkChrome(w, NO, NO, YES);
            Method order = class_getInstanceMethod(NSWindow.class, @selector(orderWindow:relativeTo:));
            IMP beforeOrder = method_getImplementation(order);
            Method shadow = interruptChain(FastPathWindow.class, @selector(setHasShadow:), &priorShadow);
            NSString *titleBeforeRollback = [w.title copy];
            NSURL *urlBeforeRollback = w.representedURL;
            CHECK(enable("{\"hideShadow\":true}") == EW_ERR_RUNTIME);
            CHECK([w.title isEqualToString:titleBeforeRollback]);
            CHECK([w.representedURL isEqual:urlBeforeRollback]);
            CHECK([snapshot(status, @"disabled", EW_OK)[@"activeHooks"] unsignedIntegerValue] == 0);
            checkChrome(w, NO, NO, YES);
            CHECK(enable("{}") == EW_OK);
            NSDictionary *active = snapshot(status, @"enabled", EW_OK);
            const char *change = "{\"hideTitleBar\":false,\"hideShadow\":true}";
            CHECK(configure(change) == EW_ERR_RUNTIME);
            NSDictionary *restored = snapshot(status, @"enabled", EW_OK);
            CHECK([restored[@"configuration"] isEqual:active[@"configuration"]]);
            checkChrome(w, YES, YES, YES);
            CHECK([w.representedURL isEqual:urlBeforeRollback]);
            // A newly eligible window can independently reject the rollback.
            Method motion = interruptChain(AuxiliaryWindow.class, @selector(setMovableByWindowBackground:), &priorMovement);
            floating.level = NSNormalWindowLevel;
            CHECK(configure(change) == EW_ERR_RUNTIME);
            NSDictionary *degraded = snapshot(status, @"error", EW_ERR_RUNTIME);
            CHECK([degraded[@"configuration"] isEqual:active[@"configuration"]]);
            checkChrome(w, YES, YES, YES);
            CHECK([w.representedURL isEqual:urlBeforeRollback]);
            checkChrome(floating, NO, NO, YES);
            method_setImplementation(motion, (IMP)forwardFlag);
            method_setImplementation(shadow, (IMP)forwardFlag);
            CHECK(canRevertHooks() == EW_OK);
            revertHooks();
            CHECK(configure("{}") == EW_OK);
            snapshot(status, @"enabled", EW_OK);
            checkChrome(floating, YES, YES, YES);
            floating.level = NSFloatingWindowLevel;
            [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:floating];
            CHECK([appearance(floating) isEqual:floatingBefore]);
            IMP installedOrder = method_setImplementation(order, beforeOrder);
            CHECK(disable() == EW_ERR_RUNTIME);
            snapshot(status, @"error", EW_ERR_RUNTIME);
            checkChrome(w, NO, NO, YES);
            CHECK(enable(NULL) == EW_ERR_RUNTIME);
            method_setImplementation(order, installedOrder);
            CHECK(disable() == EW_OK);
            snapshot(status, @"disabled", EW_OK);
            CHECK(enable("{}") == EW_OK);
            checkChrome(w, YES, YES, YES);
            NSDictionary *row = windowRow(snapshot(status, @"enabled", EW_OK), w);
            CHECK([row[@"hiddenButtons"] isEqual:@3] && [row[@"documentIconHidden"] isEqual:@YES]);
            CHECK(w.contentView == content);
            [w setContentSize:NSMakeSize(550, 310)];
            CHECK(w.contentView == content && NSWidth(content.bounds) == 550);
            CHECK(configure("{\"hideShadow\":true,\"unknown\":true}") == EW_ERR_INVALID_ARG);
            CHECK(configure("{\"movableByBackground\":\"false\"}") == EW_ERR_INVALID_ARG);
            CHECK(configure("{\"hideShadow\":null}") == EW_ERR_INVALID_ARG);
            CHECK(configure("[]") == EW_ERR_INVALID_ARG);
            checkChrome(w, YES, YES, YES);
            CHECK(configure("{\"movableByBackground\":false,\"hideShadow\":true}") == EW_OK);
            checkChrome(w, YES, NO, NO);
            CHECK(panel.styleMask == documentStyle && panel.hasShadow && panel.titleVisibility == NSWindowTitleVisible);
            CHECK(!panel.titlebarAppearsTransparent && !panel.movableByWindowBackground);
            CHECK(sheet.isSheet && [appearance(sheet) isEqual:sheetBefore]);
            CHECK([appearance(floating) isEqual:floatingBefore]);
            NSDictionary *current = snapshot(status, @"enabled", EW_OK);
            CHECK(!windowRow(current, sheet) && !windowRow(current, floating) && !windowRow(current, panel));
            CHECK(configure("{\"hideTitleBar\":false}") == EW_OK);
            checkChrome(w, NO, NO, NO);
            row = windowRow(snapshot(status, @"enabled", EW_OK), w);
            CHECK([row[@"hiddenButtons"] isEqual:@0] && [row[@"documentIconHidden"] isEqual:@NO]);
            NSUInteger reads = w.shadowReads;
            for (int i = 0; i < 32; ++i)
                [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidUpdateNotification object:w];
            CHECK(w.shadowReads == reads && !w.hasShadow);
            w.hasShadow = YES;
            CHECK(!w.hasShadow);
            CHECK(configure("{\"hideShadow\":false,\"hideTitleBar\":true,\"movableByBackground\":true}") == EW_OK);
            checkChrome(w, YES, YES, YES);
            // Exercise the transition without switching the user's active Space.
            [NSNotificationCenter.defaultCenter postNotificationName:NSWindowWillEnterFullScreenNotification object:w];
            checkChrome(w, NO, NO, YES);
            CHECK(configure("{\"hideShadow\":true}") == EW_OK);
            checkChrome(w, NO, NO, YES);
            [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidExitFullScreenNotification object:w];
            checkChrome(w, YES, YES, NO);
            CHECK(disable() == EW_OK);
            checkChrome(w, NO, NO, YES);
            CHECK([w.representedURL isEqual:directory]);
            [parent endSheet:sheet];
            [sheet close];
            [parent close];
            [floating close];
            // Let AppKit retire the original proxy. Its last host request must follow
            // the document, even when the replacement defaults to the opposite value.
            NSButton *first = [w standardWindowButton:NSWindowDocumentIconButton];
            CHECK(enable(NULL) == EW_OK);
            first.hidden = YES;
            [w display];
            pumpAppKit();
            checkChrome(w, YES, YES, NO);
            CHECK(disable() == EW_OK);
            NSButton *restoredProxy = awaitProxy(w, NO);
            CHECK(first.hidden && restoredProxy && restoredProxy.hidden);
            CHECK(enable(NULL) == EW_OK);
            restoredProxy.hidden = NO;
            CHECK(restoredProxy.hidden);
            w.styleMask = documentStyle & ~NSWindowStyleMaskTitled;
            w.styleMask = documentStyle;
            [w display];
            pumpAppKit();
            checkChrome(w, YES, YES, NO);
            CHECK(disable() == EW_OK);
            checkChrome(w, NO, NO, YES);
            CHECK([w.representedURL isEqual:directory]);
            NSButton *originalProxy = [w standardWindowButton:NSWindowDocumentIconButton];
            CHECK(enable(NULL) == EW_OK);
            NSWindow *other = document(OffscreenWindow.class, nil);
            checkChrome(other, YES, YES, NO);
            NSWindow *tab = document(OffscreenWindow.class, nil);
            [other addTabbedWindow:tab ordered:NSWindowBelow];
            CHECK([other.tabbedWindows containsObject:tab] && [tab.tabbedWindows containsObject:other]);
            CHECK(status(buffer, sizeof(buffer)) == EW_OK);
            w.styleMask = documentStyle & ~NSWindowStyleMaskResizable;
            CHECK(w.styleMask == ((documentStyle & ~NSWindowStyleMaskResizable) | fullSize));
            w.styleMask = documentStyle;
            w.titleVisibility = NSWindowTitleVisible;
            w.titlebarAppearsTransparent = NO;
            w.movableByWindowBackground = NO;
            w.hasShadow = YES;
            for (NSWindowButton kind = NSWindowCloseButton; kind <= NSWindowZoomButton; ++kind)
                [w standardWindowButton:kind].hidden = NO;
            originalProxy.hidden = NO;
            CHECK(originalProxy.hidden);
            checkChrome(w, YES, YES, NO);
            // A request equal to the forced value is still a new host preference.
            w.styleMask = documentStyle | fullSize;
            w.titleVisibility = NSWindowTitleHidden;
            w.titlebarAppearsTransparent = YES;
            w.movableByWindowBackground = YES;
            w.hasShadow = NO;
            [w standardWindowButton:NSWindowCloseButton].hidden = YES;
            [w standardWindowButton:NSWindowZoomButton].hidden = YES;
            CHECK(unload() == EW_OK);
            CHECK(w.styleMask == (documentStyle | fullSize) && w.titleVisibility == NSWindowTitleHidden);
            CHECK(w.titlebarAppearsTransparent && w.movableByWindowBackground && !w.hasShadow);
            CHECK([w standardWindowButton:NSWindowCloseButton].hidden);
            CHECK(![w standardWindowButton:NSWindowMiniaturizeButton].hidden);
            CHECK([w standardWindowButton:NSWindowZoomButton].hidden);
            CHECK([w.representedURL isEqual:directory] && !originalProxy.hidden);
            CHECK([other.tabbedWindows containsObject:tab]);
            checkChrome(other, NO, NO, YES);
            [tab close];
            [other close];
        }
        CHECK(dlclose(image) == 0);
        CHECK(dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD) == NULL);
        w.titleVisibility = NSWindowTitleVisible;
        w.styleMask = documentStyle;
        w.titlebarAppearsTransparent = NO;
        w.movableByWindowBackground = NO;
        w.hasShadow = YES;
        [w standardWindowButton:NSWindowCloseButton].hidden = NO;
        [w standardWindowButton:NSWindowZoomButton].hidden = NO;
        [w orderBack:nil];
        checkChrome(w, NO, NO, YES);
        [w close];
        [panel close];
        printf("NoTitleBarTerminal %s: sheets, levels, rollback, overrides, proxy, shadow, tabs and resize passed; stillResident=false\n", argv[2]);
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
