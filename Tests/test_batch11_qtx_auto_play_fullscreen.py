# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""QTX Auto Play Fullscreen admission, incremental settings and offscreen AVKit lifecycle."""
from itertools import product
import json
import os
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
from Verification.Batch2Modules.run import ARCHES, build_package, run

HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {
    "playOnEnterFullscreen": True,
    "pauseOnExitFullscreen": False,
    "onlyIfPaused": True,
    "onlyPauseIfAutoStarted": True,
}


class QTXAutoPlayFullscreen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(ROOT / "Modules/QTXAutoPlayFullscreen/module.json")

    def test_host_allowlist_and_notification_only_permissions(self):
        module = self.module
        self.assertEqual(module["id"], "com.macfoundry.qtx-auto-play-fullscreen")
        self.assertEqual(module["entryDylib"], "libQTXAutoPlayFullscreen.dylib")
        self.assertEqual(module["license"], "MPL-2.0")
        self.assertEqual(module["abiVersion"], 1)
        self.assertEqual(module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(module["capabilities"], ["observe", "config_ipc"])
        self.assertCountEqual(module["targets"], [{"bundleId": target, "minOsVersion": "14.0"}
                                                  for target in ("com.apple.QuickTimePlayerX", HOST)])

    def test_defaults_and_independent_updates(self):
        schema = self.module["configSchema"]
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(set(schema["properties"]), set(DEFAULTS))
        self.assertEqual(validate_config({}, schema), DEFAULTS)
        for values in product((False, True), repeat=len(DEFAULTS)):
            current = dict(zip(DEFAULTS, values))
            self.assertEqual(validate_config({}, schema, current), current)
            for key in DEFAULTS:
                with self.subTest(current=current, key=key):
                    patch = {key: not current[key]}
                    self.assertEqual(validate_config(patch, schema, current), {**current, **patch})

    def test_invalid_patches_are_atomic(self):
        schema = self.module["configSchema"]
        self.assertIs(schema["additionalProperties"], False)
        current = {key: not value for key, value in DEFAULTS.items()}
        invalid = [[], None, True, 0, "", {"onlyIfPaused": True, "unknown": False}]
        for key in DEFAULTS:
            other = "onlyIfPaused" if key != "onlyIfPaused" else "playOnEnterFullscreen"
            invalid.extend({other: True, key: value} for value in (0, 1, 1.0, "true", None, [], {}))
        for patch in invalid:
            with self.subTest(patch=patch):
                before = current.copy()
                with self.assertRaises(ManifestValidationError):
                    validate_config(patch, schema, current)
                self.assertEqual(current, before)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "Requires Apple silicon AppKit")
    def test_signed_slices_and_offscreen_playback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "QTXAutoPlayFullscreen"
            build_package(package)
            source = root / "Host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in ARCHES:
                with self.subTest(arch=arch):
                    image = root / f"QTXAutoPlayFullscreen-{arch}.dylib"
                    run("lipo", package / self.module["entryDylib"], "-thin", arch, "-output", image)
                    self.assertEqual(run("lipo", "-archs", image).split(), [arch])
                    run("codesign", "--verify", "--strict", image)
                    app = root / f"QTXFixture-{arch}.app"
                    binary = app / "Contents/MacOS/QTXFixture"
                    binary.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": binary.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    run("xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-fobjc-arc", "-fblocks",
                        "-Wall", "-Wextra", "-Werror", "-mmacosx-version-min=14.0", "-I", ROOT / "SDK/include",
                        source, "-framework", "AppKit", "-framework", "AVKit", "-framework", "AVFoundation",
                        "-o", binary)
                    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
                    run("codesign", "--verify", "--strict", app)
                    self.assertEqual(run("lipo", "-archs", binary).split(), [arch])
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("arm64e built and verified; host disallows arm64e execution")
                    result = subprocess.run([binary, image], env={**os.environ, "MF_NO_ACTIVATE": "1"},
                                            text=True, capture_output=True, timeout=25)
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    receipt = json.loads(result.stdout)
                    self.assertEqual(receipt["architecture"], arch)
                    self.assertIs(receipt["stillResident"], False)
                    print(result.stdout.strip())


APPKIT_HOST = r'''
#import <AppKit/AppKit.h>
#import <AVFoundation/AVFoundation.h>
#import <AVKit/AVKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Host.m:%d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(op) __typeof__(&ew_module_##op##_v1) op = dlsym(image, "ew_module_" #op "_v1"); CHECK(op)

// Real AVKit view, deterministic player state. No file, output device or asynchronous item loading.
@interface CountingPlayer : AVPlayer
@property float simulatedRate;
@property BOOL waiting;
@property(copy) dispatch_block_t onPlay;
@property NSUInteger plays, pauses;
@end
@implementation CountingPlayer
- (float)rate { return self.simulatedRate; }
- (AVPlayerTimeControlStatus)timeControlStatus {
    if (self.waiting) return AVPlayerTimeControlStatusWaitingToPlayAtSpecifiedRate;
    return self.simulatedRate != 0 ? AVPlayerTimeControlStatusPlaying : AVPlayerTimeControlStatusPaused;
}
- (void)play {
    self.plays++;
    self.waiting = NO;
    self.simulatedRate = 1;
    if (self.onPlay) self.onPlay();
}
- (void)pause { self.pauses++; self.waiting = NO; self.simulatedRate = 0; }
@end

// Keep the preview mounted while its player goes away, independent of AVKit's internal retains.
@interface PreviewView : AVPlayerView
@property(weak) AVPlayer *borrowedPlayer;
@end
@implementation PreviewView
- (AVPlayer *)player { return self.borrowedPlayer; }
@end

@interface MediaView : NSView
@property double rate;
@property NSUInteger plays, pauses;
@end
@implementation MediaView
- (void)play { self.plays++; self.rate = 1; }
- (void)pause { self.pauses++; self.rate = 0; }
@end

// A control with action names but no playback rate is not a player.
@interface OrdinaryView : NSView
@property NSUInteger actions;
@end
@implementation OrdinaryView
- (void)play { self.actions++; }
- (void)pause { self.actions++; }
@end

@interface Document : NSWindow
@property BOOL pretendMiniaturized;
@end
@implementation Document
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
- (BOOL)isMiniaturized { return self.pretendMiniaturized || [super isMiniaturized]; }
@end

@interface DocModalWindow : Document
@end
@implementation DocModalWindow
- (NSWindowStyleMask)styleMask { return [super styleMask] | NSWindowStyleMaskDocModalWindow; }
@end

@interface Palette : NSPanel
@end
@implementation Palette
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

static void placeOffscreen(NSWindow *window) {
    NSRect desktop = NSZeroRect;
    for (NSScreen *screen in NSScreen.screens) desktop = NSUnionRect(desktop, screen.frame);
    // Move the entire group after attachment; AppKit constrains a separately moved sheet.
    NSWindow *root = window.sheetParent ?: window;
    CGFloat offset = window.isSheet ? NSWidth(desktop) + 2048 : 1024;
    [root setFrameOrigin:NSMakePoint(NSMaxX(desktop) + offset, NSMinY(desktop) + 100)];
    CHECK(window.visible && window.alphaValue == 0 && window.ignoresMouseEvents);
    for (NSScreen *screen in NSScreen.screens) {
        CHECK(!NSIntersectsRect(window.frame, screen.frame) && !NSIntersectsRect(root.frame, screen.frame));
    }
}

static NSWindow *makeWindow(Class cls, NSWindowStyleMask style, BOOL show) {
    NSWindow *window = [[cls alloc] initWithContentRect:NSMakeRect(-30000, -30000, 460, 300)
        styleMask:style backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    window.alphaValue = 0;
    window.ignoresMouseEvents = YES;
    window.animationBehavior = NSWindowAnimationBehaviorNone;
    window.hidesOnDeactivate = NO;
    window.level = NSNormalWindowLevel;
    if (show) {
        [window orderBack:nil];
        placeOffscreen(window);
    }
    return window;
}

static const NSWindowStyleMask titled = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
    NSWindowStyleMaskResizable | NSWindowStyleMaskMiniaturizable;

static void enter(NSWindow *window) {
    [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidEnterFullScreenNotification object:window];
}

static void leave(NSWindow *window) {
    [NSNotificationCenter.defaultCenter postNotificationName:NSWindowWillExitFullScreenNotification object:window];
}

static __typeof__(&ew_module_status_v1) status;
static NSDictionary *snapshot(void) {
    char buf[4096];
    CHECK(status(buf, sizeof(buf)) == EW_OK);
    return [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)] options:0 error:NULL];
}

static void checkMetrics(NSUInteger played, NSUInteger paused, NSUInteger tracked) {
    NSDictionary *state = snapshot();
    CHECK([state[@"activeHooks"] isEqual:@0]);
    NSDictionary *metrics = state[@"metrics"];
    CHECK([metrics[@"autoPlayedCount"] isEqual:@(played)]);
    CHECK([metrics[@"autoPausedCount"] isEqual:@(paused)]);
    CHECK([metrics[@"trackedAutoStartedWindows"] isEqual:@(tracked)]);
}

static MediaView *addMedia(NSWindow *window) {
    MediaView *view = [[MediaView alloc] initWithFrame:window.contentView.bounds];
    [window.contentView addSubview:view];
    return view;
}

// Run with both actions enabled and unrestricted exit pausing. All exclusions must work both ways.
static void checkExclusions(void) {
    NSWindow *plain = makeWindow(Document.class, titled, YES);
    OrdinaryView *control = [[OrdinaryView alloc] initWithFrame:plain.contentView.bounds];
    [plain.contentView addSubview:control];
    enter(plain); leave(plain);
    CHECK(control.actions == 0);
    [plain close];

    NSWindow *parent = makeWindow(Document.class, titled, YES);
    NSWindow *sheet = makeWindow(Document.class, titled, NO);
    [parent beginSheet:sheet completionHandler:nil];
    CHECK(sheet.isSheet && sheet.sheetParent == parent && parent.attachedSheet == sheet);
    placeOffscreen(sheet);
    NSWindow *modal = makeWindow(DocModalWindow.class, titled, YES);
    NSWindow *panel = makeWindow(Palette.class, titled, YES);
    NSWindow *borderless = makeWindow(Document.class, NSWindowStyleMaskBorderless, YES);
    NSWindow *floating = makeWindow(Document.class, titled, YES);
    floating.level = NSFloatingWindowLevel;
    Document *mini = (Document *)makeWindow(Document.class, titled, YES);
    mini.pretendMiniaturized = YES;
    CHECK(!modal.isSheet && (modal.styleMask & NSWindowStyleMaskDocModalWindow));
    CHECK(panel.level == NSNormalWindowLevel && mini.miniaturized);
    NSArray *windows = @[parent, sheet, modal, panel, borderless, floating, mini];
    for (NSWindow *window in windows) {
        MediaView *view = addMedia(window);
        enter(window);
        CHECK(view.plays == 0 && view.rate == 0);
        view.rate = 1.5;
        leave(window);
        CHECK(view.pauses == 0 && view.rate == 1.5);
    }
    mini.pretendMiniaturized = NO;
    [parent endSheet:sheet];
    [sheet orderOut:nil];
    for (NSWindow *window in windows) [window close];
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 2 && getenv("MF_NO_ACTIVATE") && !strcmp(getenv("MF_NO_ACTIVATE"), "1"));
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        NSWindow *movie = makeWindow(Document.class, titled, YES);
        MediaView *decoy = addMedia(movie);
        PreviewView *preview = [[PreviewView alloc] initWithFrame:movie.contentView.bounds];
        preview.hidden = YES;
        CountingPlayer *thumbnail = [CountingPlayer new];
        preview.borrowedPlayer = thumbnail;
        [movie.contentView addSubview:preview];
        NSView *container = [[NSView alloc] initWithFrame:movie.contentView.bounds];
        [movie.contentView addSubview:container];
        AVPlayerView *video = [[AVPlayerView alloc] initWithFrame:container.bounds];
        video.controlsStyle = AVPlayerViewControlsStyleNone;
        [container addSubview:video];
        CountingPlayer *player = [CountingPlayer new];
        video.player = player;

        void *image = dlopen(argv[1], RTLD_LOCAL | RTLD_NOW);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        LOAD(descriptor); LOAD(probe); LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable); LOAD(unload);
        status = dlsym(image, "ew_module_status_v1");
        CHECK(status && !strcmp(descriptor()->module_id, "com.macfoundry.qtx-auto-play-fullscreen"));
        CHECK(!strcmp(descriptor()->target_bundle_id, "com.apple.QuickTimePlayerX"));
        char buf[4096];
        CHECK(probe("qtx-fixture", buf, sizeof(buf)) == EW_OK);
        NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)]
            options:0 error:NULL];
        CHECK([identity[@"challenge"] isEqual:@"qtx-fixture"] && [identity[@"moduleId"] isEqual:@(descriptor()->module_id)]);
        ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), "com.apple.QuickTimePlayerX", argv[0],
            EW_CAP_OBSERVE | EW_CAP_CONFIG_IPC};
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
        CHECK(init(&ctx) == EW_OK);
        CHECK(enable("") == EW_OK);
        NSDictionary *defaults = @{@"playOnEnterFullscreen":@YES, @"pauseOnExitFullscreen":@NO,
                                   @"onlyIfPaused":@YES, @"onlyPauseIfAutoStarted":@YES};
        CHECK([snapshot()[@"configuration"] isEqual:defaults]);
        checkMetrics(0, 0, 0);
        enter(movie); enter(movie);
        CHECK(player.plays == 1 && player.rate == 1 && !decoy.plays);
        CHECK(!thumbnail.plays && !thumbnail.pauses);
        checkMetrics(1, 0, 1);
        leave(movie);
        CHECK(!player.pauses && player.rate == 1);
        checkMetrics(1, 0, 0);

        CHECK(configure("{\"pauseOnExitFullscreen\":true}") == EW_OK);
        player.simulatedRate = 1.5;
        enter(movie); leave(movie);
        CHECK(player.plays == 1 && !player.pauses && player.rate == 1.5);
        player.simulatedRate = 0;
        player.waiting = YES;
        enter(movie);
        checkMetrics(1, 0, 0);
        leave(movie);
        CHECK(player.waiting && player.plays == 1 && !player.pauses);
        player.waiting = NO;
        enter(movie);
        checkMetrics(2, 0, 1);
        NSDictionary *before = snapshot();
        CHECK(configure(NULL) == EW_ERR_INVALID_ARG);
        for (NSString *bad in @[@"", @"{", @"[]", @"1", @"true", @"null", @"\"text\"",
                @"{\"onlyIfPaused\":false,\"unknown\":true}", @"{\"playOnEnterFullscreen\":\"true\"}",
                @"{\"pauseOnExitFullscreen\":false,\"onlyIfPaused\":0}", @"{\"onlyPauseIfAutoStarted\":null}",
                @"{\"onlyIfPaused\":[]}", @"{\"pauseOnExitFullscreen\":{}}", @"{\"onlyIfPaused\":1.0}"]) {
            CHECK(configure(bad.UTF8String) == EW_ERR_INVALID_ARG && [snapshot() isEqual:before]);
        }
        CHECK(configure("{}") == EW_OK && [snapshot() isEqual:before]);
        enter(movie); leave(movie); leave(movie);
        CHECK(player.plays == 2 && player.pauses == 1 && player.rate == 0);
        checkMetrics(2, 1, 0);

        CHECK(configure("{\"playOnEnterFullscreen\":false}") == EW_OK);
        enter(movie);
        CHECK(player.plays == 2 && player.rate == 0);
        player.simulatedRate = 2;
        CHECK(configure("{\"onlyPauseIfAutoStarted\":false}") == EW_OK);
        leave(movie);
        CHECK(player.pauses == 2 && player.rate == 0);
        checkMetrics(2, 2, 0);
        CHECK(configure("{\"playOnEnterFullscreen\":true,\"onlyIfPaused\":false,\"onlyPauseIfAutoStarted\":true}") == EW_OK);
        player.simulatedRate = 1.5;
        enter(movie); leave(movie);
        CHECK(player.plays == 3 && player.pauses == 2 && player.rate == 1);
        checkMetrics(3, 2, 0);

        // Two independent claims. The direct media view is eligible only in the second document.
        CHECK(configure("{\"onlyIfPaused\":true}") == EW_OK);
        NSWindow *other = makeWindow(Document.class, titled, YES);
        MediaView *hiddenMedia = addMedia(other);
        hiddenMedia.hidden = YES;
        MediaView *media = addMedia(other);
        player.simulatedRate = 0;
        enter(movie); enter(other); enter(other);
        CHECK(player.plays == 4 && media.plays == 1 && media.rate == 1 && !decoy.plays);
        checkMetrics(5, 2, 2);
        leave(other);
        CHECK(media.pauses == 1 && media.rate == 0 && player.rate == 1);
        CHECK(!hiddenMedia.plays && !hiddenMedia.pauses);
        enter(other);
        checkMetrics(6, 3, 2);
        [other close];
        CHECK(media.pauses == 1);
        checkMetrics(6, 3, 1);
        CountingPlayer *replacement = [CountingPlayer new];
        video.player = replacement;
        replacement.simulatedRate = 1.5;
        leave(movie);
        CHECK(!replacement.pauses && replacement.rate == 1.5);
        checkMetrics(6, 3, 0);

        CHECK(configure("{\"onlyPauseIfAutoStarted\":false}") == EW_OK);
        video.player = nil;
        enter(movie);
        decoy.rate = 1;
        leave(movie);
        CHECK(!decoy.plays && !decoy.pauses);
        checkExclusions();
        checkMetrics(6, 3, 0);

        preview.hidden = NO;
        __weak CountingPlayer *releasedPlayer;
        @autoreleasepool {
            CountingPlayer *temporary = [CountingPlayer new];
            releasedPlayer = temporary;
            preview.borrowedPlayer = temporary;
            temporary.simulatedRate = -2;
            enter(movie);
            CHECK(!temporary.plays && temporary.rate == -2);
            leave(movie);
            CHECK(temporary.pauses == 1 && temporary.rate == 0);
            temporary.waiting = YES;
            enter(movie);
            CHECK(!temporary.plays && temporary.waiting);
            leave(movie);
            CHECK(temporary.pauses == 2 && !temporary.waiting);
            checkMetrics(6, 5, 0);
            enter(movie);
            checkMetrics(7, 5, 1);
            CHECK(temporary.plays == 1);
        }
        CHECK(movie.visible && !releasedPlayer);
        checkMetrics(7, 5, 0);
        preview.hidden = YES;

        video.player = replacement;
        replacement.simulatedRate = 0;
        enter(movie);
        CHECK(replacement.plays == 1 && replacement.rate == 1);
        checkMetrics(8, 5, 1);
        NSDictionary *saved = snapshot()[@"configuration"];
        CHECK(disable() == EW_OK && [snapshot()[@"state"] isEqual:@"disabled"]);
        leave(movie);
        CHECK(replacement.rate == 1 && !replacement.pauses);
        replacement.simulatedRate = 0;
        enter(movie);
        CHECK(replacement.plays == 1 && replacement.rate == 0);
        checkMetrics(8, 5, 0);
        CHECK(enable("{\"onlyIfPaused\":1}") == EW_ERR_INVALID_ARG);
        CHECK(enable("") == EW_OK && [snapshot()[@"configuration"] isEqual:saved]);
        CHECK(disable() == EW_OK && configure("{\"onlyIfPaused\":false}") == EW_OK);
        saved = snapshot()[@"configuration"];
        CHECK(enable(NULL) == EW_OK && [snapshot()[@"configuration"] isEqual:saved]);
        replacement.simulatedRate = NAN;
        enter(movie); leave(movie);
        CHECK(isnan(replacement.rate) && replacement.plays == 1 && !replacement.pauses);
        checkMetrics(8, 5, 0);
        replacement.simulatedRate = 0;
        __block BOOL reentered = NO;
        replacement.onPlay = ^{
            CHECK(disable() == EW_ERR_RUNTIME);
            CHECK(unload() == EW_ERR_RUNTIME);
            reentered = YES;
        };
        enter(movie);
        replacement.onPlay = nil;
        CHECK(reentered && replacement.plays == 2 && replacement.rate == 1);
        checkMetrics(9, 5, 1);
        CHECK(unload() == EW_OK && [snapshot()[@"state"] isEqual:@"uninitialized"]);
        checkMetrics(9, 5, 0);
        CHECK(dlclose(image) == 0);
        void *resident = dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD);
        if (resident) dlclose(resident);
        leave(movie);
        CHECK(replacement.rate == 1 && !replacement.pauses);
        replacement.simulatedRate = 0;
        enter(movie);
        CHECK(replacement.plays == 2 && replacement.rate == 0);
        [movie close];
        printf("{\"architecture\":\"%s\",\"stillResident\":%s}\n", [identity[@"architecture"] UTF8String],
               resident ? "true" : "false");
    }
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
