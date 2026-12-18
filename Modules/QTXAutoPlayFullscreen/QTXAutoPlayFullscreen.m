/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#import <AVFoundation/AVPlayer.h>
#import <AVKit/AVPlayerView.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <math.h>
#include <objc/message.h>
#include <objc/runtime.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>

#define MODULE_ID "com.macfoundry.qtx-auto-play-fullscreen"
#define TARGET_ID "com.apple.QuickTimePlayerX"
#define FIXTURE_ID "com.macfoundry.ecosystem.batch2-fixture"
EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", TARGET_ID,
    EW_CAP_OBSERVE | EW_CAP_CONFIG_IPC,
    "Play a QuickTime movie on entering full screen and optionally pause it on exit.");

static NSMutableDictionary *configuration;
static NSMutableArray *observers;
static NSMapTable<NSWindow *, AVPlayer *> *autoStarted;
static NSUInteger autoPlayedCount, autoPausedCount, eventDepth;

// Keep all state and observer teardown on AppKit's thread. Nothing queued may outlive dlclose.
static int onMain(int (^work)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return work(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = work(); } });
    return result;
}

static BOOL eligible(NSWindow *window) {
    NSWindowStyleMask style = window.styleMask;
    return (style & NSWindowStyleMaskTitled) && !(style & NSWindowStyleMaskDocModalWindow) &&
           ![window isKindOfClass:NSPanel.class] && !window.isSheet && !window.sheetParent &&
           !window.attachedSheet && window.level == NSNormalWindowLevel && !window.miniaturized;
}

static AVPlayer *findAVPlayer(NSView *view, Class playerViewClass, BOOL *foundView) {
    if (view.hidden) return nil;
    if ([view isKindOfClass:playerViewClass]) {
        *foundView = YES;
        AVPlayer *player = [(AVPlayerView *)view player];
        if (player) return player;
    }
    for (NSView *child in view.subviews) {
        AVPlayer *player = findAVPlayer(child, playerViewClass, foundView);
        if (player) return player;
    }
    return nil;
}

static char resultType(Class cls, SEL selector) {
    Method method = class_getInstanceMethod(cls, selector);
    return method && method_getNumberOfArguments(method) == 2 ? method_getTypeEncoding(method)[0] : 0;
}

// Accept a view as the playback object only if all three method signatures agree.
// In particular, never guess a player property on an arbitrary host view.
static AVPlayer *findMediaView(NSView *view, double *rate) {
    if (view.hidden) return nil;
    Class cls = view.class;
    char type = resultType(cls, @selector(rate));
    if ((type == 'f' || type == 'd') && resultType(cls, @selector(play)) == 'v' &&
        resultType(cls, @selector(pause)) == 'v') {
        *rate = type == 'd' ? ((double (*)(id, SEL))objc_msgSend)(view, @selector(rate)) : [(AVPlayer *)view rate];
        return (AVPlayer *)view;
    }
    for (NSView *child in view.subviews) {
        AVPlayer *player = findMediaView(child, rate);
        if (player) return player;
    }
    return nil;
}

static AVPlayer *playerForWindow(NSWindow *window, BOOL *active) {
    NSView *root = window.contentView;
    if (!root) return nil;
    Class playerViewClass = NSClassFromString(@"AVPlayerView");
    BOOL foundView = NO;
    AVPlayer *player = playerViewClass ? findAVPlayer(root, playerViewClass, &foundView) : nil;
    double rate;
    // An empty AVPlayerView is not permission to play another control.
    if (foundView) rate = player.rate;
    else player = findMediaView(root, &rate);
    if (!player || isnan(rate)) return nil;

    // Reverse playback is active. AVPlayer can also be waiting for data at rate zero.
    *active = rate != 0 || ([player respondsToSelector:@selector(timeControlStatus)] &&
                            player.timeControlStatus != AVPlayerTimeControlStatusPaused);
    return player;
}

static void windowEvent(NSNotification *note) {
    NSWindow *window = note.object;
    if (![window isKindOfClass:NSWindow.class]) return;
    if ([note.name isEqualToString:NSWindowWillCloseNotification]) {
        [autoStarted removeObjectForKey:window];
        return;
    }

    BOOL active;
    if ([note.name isEqualToString:NSWindowDidEnterFullScreenNotification]) {
        if (![configuration[@"playOnEnterFullscreen"] boolValue] || !eligible(window)) return;
        AVPlayer *player = playerForWindow(window, &active);
        if (!player || (active && [configuration[@"onlyIfPaused"] boolValue])) return;
        // Reissuing play on manual playback does not grant ownership. Record before
        // calling the host so a synchronous close inside play can release the claim.
        if (!active) [autoStarted setObject:player forKey:window];
        ++autoPlayedCount;
        [player play];
        return;
    }

    // Consume the entry even when exit pauses are disabled or a sheet has appeared.
    AVPlayer *started = [autoStarted objectForKey:window];
    [autoStarted removeObjectForKey:window];
    BOOL ownedOnly = [configuration[@"onlyPauseIfAutoStarted"] boolValue];
    if (![configuration[@"pauseOnExitFullscreen"] boolValue] || (ownedOnly && !started) || !eligible(window)) return;
    AVPlayer *player = playerForWindow(window, &active);
    if (!player || !active || (ownedOnly && player != started)) return;
    ++autoPausedCount;
    [player pause];
}

static void startWatching(void) {
    autoStarted = [NSMapTable weakToWeakObjectsMapTable];
    observers = [NSMutableArray array];
    NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
    for (NSString *name in @[NSWindowDidEnterFullScreenNotification, NSWindowWillExitFullScreenNotification,
                             NSWindowWillCloseNotification]) {
        [observers addObject:[center addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *note) {
            if (!pthread_main_np() || !observers) return;
            ++eventDepth;
            @try { windowEvent(note); }
            @finally { --eventDepth; }
        }]];
    }
}

static int stopWatching(void) {
    // A player callback can reenter the host before the observer has returned.
    if (eventDepth) return EW_ERR_RUNTIME;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    autoStarted = nil;
    return EW_OK;
}

static int configure(const char *json, BOOL activating) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (activating && observers) return EW_ERR_ALREADY_ENABLED;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![patch isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in patch) {
            id value = patch[key];
            if (!configuration[key] || ![value isKindOfClass:NSNumber.class] ||
                CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID()) return EW_ERR_INVALID_ARG;
        }
        [configuration addEntriesFromDictionary:patch];
    } else if (!activating) return EW_ERR_INVALID_ARG;
    if (activating) startWatching();
    return EW_OK;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, TARGET_ID) && strcmp(target, FIXTURE_ID)) return EW_ERR_CAPABILITY_DENIED;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & required) != required) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = [@{@"playOnEnterFullscreen":@YES, @"pauseOnExitFullscreen":@NO,
                           @"onlyIfPaused":@YES, @"onlyPauseIfAutoStarted":@YES} mutableCopy];
        autoPlayedCount = autoPausedCount = 0;
        return EW_OK;
    });
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return configure(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stopWatching(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stopWatching();
        if (rc == EW_OK) configuration = nil;
        return rc;
    });
}
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

static int writeJSON(NSDictionary *payload, char *out, size_t cap) {
    if (!out || !cap) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = 0;
    return EW_OK;
}

static NSUInteger trackedWindowCount(void) {
    // Weak values can disappear before their table entries. Prune after enumeration.
    NSUInteger live = 0;
    NSMutableArray *expired = nil;
    for (NSWindow *window in autoStarted.keyEnumerator) {
        if ([autoStarted objectForKey:window]) {
            ++live;
        } else {
            if (!expired) expired = [NSMutableArray array];
            [expired addObject:window];
        }
    }
    for (NSWindow *window in expired) [autoStarted removeObjectForKey:window];
    return live;
}

int ew_module_status_v1(char *out, size_t cap) {
    return onMain(^int{
        NSString *state = !configuration ? @"uninitialized" : observers ? @"enabled" : @"disabled";
        NSDictionary *metrics = @{@"autoPlayedCount":@(autoPlayedCount), @"autoPausedCount":@(autoPausedCount),
                                  @"trackedAutoStartedWindows":@(trackedWindowCount())};
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@0,
                           @"faultCount":@0, @"metrics":metrics}, out, cap);
    });
}

int ew_module_probe_v1(const char *challenge, char *out, size_t cap) {
    @autoreleasepool {
        if (!challenge || !*challenge) return EW_ERR_INVALID_ARG;
        NSString *nonce = [NSString stringWithUTF8String:challenge];
        if (!nonce) return EW_ERR_INVALID_ARG;
        Dl_info info;
        if (!dladdr((void *)&ew_module_probe_v1, &info)) return EW_ERR_RUNTIME;
#if defined(__arm64e__)
        NSString *arch = @"arm64e";
#else
        NSString *arch = @"arm64";
#endif
        return writeJSON(@{@"protocolVersion":@1, @"sdkAbiVersion":@1, @"moduleId":@MODULE_ID,
            @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"architecture":arch, @"challenge":nonce,
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, cap);
    }
}
