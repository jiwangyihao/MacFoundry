/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>

#define MODULE_ID "com.macfoundry.global-no-fullscreen-button"
#define MF_HOOK_CAPACITY 64
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"
#include "../MEMiniMe/BooleanSetters.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "Prevent native full screen while keeping the green Zoom button available by default.")

static NSDictionary *configuration;
static NSMutableArray *observers;
static NSMapTable<NSWindow *, NSButton *> *hiddenButtons;
static NSHashTable<NSWindow *> *enteringFullScreen;
static IMP previousBehavior, previousOrder;
static BOOL enabled, applying;
static int lastError;

static int onMain(int (^work)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return work(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = work(); } });
    return result;
}

// Capture the host's request, not the effective value sent down the setter chain.
static void setBehavior(NSWindow *window, SEL cmd, NSWindowCollectionBehavior requested) {
    SEL getter = @selector(collectionBehavior);
    NSWindowCollectionBehavior value = mfBeginRequest(window, getter, requested);
    @try {
        ((void (*)(NSWindow *, SEL, NSWindowCollectionBehavior))previousBehavior)(window, cmd, value);
    } @finally {
        mfEndRequest(window, getter);
    }
}

static BOOL eligible(NSWindow *window) {
    if (!window.visible || window.isSheet || [enteringFullScreen containsObject:window]) return NO;
    if ([window isKindOfClass:NSPanel.class] && ![configuration[@"includePanels"] boolValue]) return NO;
    NSWindowStyleMask style = window.styleMask;
    return (style & NSWindowStyleMaskTitled) && !(style & NSWindowStyleMaskFullScreen);
}

// Each object has at most one property owned by this image. Drop empty tracking
// entries as soon as a window or a replaced title-bar control stops qualifying.
static void releaseProperty(id object, SEL getter) {
    mfReleaseProperty(object, getter);
    [mfProperties removeObjectForKey:object];
}

static int applyWindow(NSWindow *window, BOOL closing) {
    BOOL use = !closing && eligible(window);
    BOOL claimed = [mfProperties objectForKey:window] != nil;
    if (use && [configuration[@"disableNativeFullscreen"] boolValue]) {
        if (!claimed) {
            mfClaimBits(window, @selector(collectionBehavior), @selector(setCollectionBehavior:),
                NSWindowCollectionBehaviorFullScreenPrimary | NSWindowCollectionBehaviorFullScreenAuxiliary,
                NSWindowCollectionBehaviorFullScreenNone);
        }
    } else if (claimed) {
        releaseProperty(window, @selector(collectionBehavior));
    }

    NSButton *old = [hiddenButtons objectForKey:window];
    NSButton *green = nil;
    if (use && [configuration[@"hideGreenButton"] boolValue]) {
        if (old.window == window) return EW_OK;
        green = [window standardWindowButton:NSWindowZoomButton];
    }
    if (old == green) return EW_OK;
    if (old) {
        [hiddenButtons removeObjectForKey:window];
        releaseProperty(old, @selector(isHidden));
    }
    if (green) {
        int rc = mfEnsureBooleanSetter(green, @selector(isHidden), @selector(setHidden:));
        if (rc != EW_OK) return rc;
        if (!hiddenButtons) hiddenButtons = [NSMapTable weakToWeakObjectsMapTable];
        [hiddenButtons setObject:green forKey:window];
        mfClaimBits(green, @selector(isHidden), @selector(setHidden:), 0, 1);
    }
    return EW_OK;
}

static void refresh(NSWindow *window, BOOL closing) {
    if (!pthread_main_np() || !enabled || applying) return;
    applying = YES;
    int rc = applyWindow(window, closing);
    if (rc != EW_OK) lastError = rc;
    applying = NO;
}

static void orderWindow(NSWindow *window, SEL cmd, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))previousOrder)(window, cmd, mode, relative);
    refresh(window, mode == NSWindowOut);
}

static int startModule(void) {
    int rc = hookClass(NSWindow.class, @selector(setCollectionBehavior:), (IMP)setBehavior, &previousBehavior);
    if (rc == EW_OK)
        rc = hookClass(NSWindow.class, @selector(orderWindow:relativeTo:), (IMP)orderWindow, &previousOrder);
    if (rc != EW_OK) return rc;
    observers = [NSMutableArray array];
    enteringFullScreen = [NSHashTable weakObjectsHashTable];
    NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
    for (NSString *name in @[NSWindowDidUpdateNotification, NSWindowDidBecomeKeyNotification,
            NSWindowDidChangeOcclusionStateNotification, NSWindowWillCloseNotification,
            NSWindowWillEnterFullScreenNotification, NSWindowDidEnterFullScreenNotification,
            NSWindowDidExitFullScreenNotification]) {
        [observers addObject:[center addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *note) {
            if (!pthread_main_np() || !enabled) return;
            NSWindow *window = note.object;
            BOOL closing = [note.name isEqualToString:NSWindowWillCloseNotification];
            // The style bit is not yet set when a transition begins.
            if ([note.name isEqualToString:NSWindowWillEnterFullScreenNotification])
                [enteringFullScreen addObject:window];
            else if (closing || [note.name isEqualToString:NSWindowDidEnterFullScreenNotification] ||
                     [note.name isEqualToString:NSWindowDidExitFullScreenNotification])
                [enteringFullScreen removeObject:window];
            refresh(window, closing);
        }]];
    }
    enabled = YES;
    return EW_OK;
}

static int stopModule(void) {
    if (applying) return EW_ERR_RUNTIME;
    applying = YES;
    enabled = NO;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    enteringFullScreen = nil;
    hiddenButtons = nil;
    // A restoring setter may close another window. Keep the weak keys alive
    // during the walk, even if a foreign hook prevents unlinking afterwards.
    __attribute__((objc_precise_lifetime, unused)) NSArray *objects = mfProperties.keyEnumerator.allObjects;
    mfReleaseClaims();
    lastError = canRevertHooks();
    if (lastError == EW_OK) {
        revertHooks();
        mfDisposeBooleanSetters();
    }
    applying = NO;
    return lastError;
}

static int applyWindows(void) {
    for (NSWindow *window in NSApp.windows) {
        int rc = applyWindow(window, NO);
        if (rc != EW_OK) return rc;
    }
    return EW_OK;
}

static int configure(const char *json, BOOL activating) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (applying) return EW_ERR_RUNTIME;
    if (activating && enabled) return EW_ERR_ALREADY_ENABLED;
    if (!enabled && hookCount) return EW_ERR_RUNTIME; // A blocked stop must be retried first.
    NSDictionary *next = configuration;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![patch isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in patch) {
            id value = patch[key];
            if (!configuration[key] || ![value isKindOfClass:NSNumber.class] ||
                CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID()) return EW_ERR_INVALID_ARG;
        }
        if (patch.count) {
            NSMutableDictionary *merged = [configuration mutableCopy];
            [merged addEntriesFromDictionary:patch];
            next = merged;
        }
    } else if (!activating) return EW_ERR_INVALID_ARG;

    if (!activating && !enabled) { configuration = next; return EW_OK; }
    applying = YES;
    NSDictionary *previous = configuration;
    configuration = next;
    int rc = activating ? startModule() : EW_OK;
    if (rc == EW_OK) rc = applyWindows();
    if (rc != EW_OK) configuration = previous;
    lastError = rc != EW_OK && !activating ? applyWindows() : rc;
    applying = NO;
    if (rc != EW_OK && activating) stopModule();
    return rc;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, "com.apple.TextEdit") && strcmp(target, "com.apple.Preview") &&
        strcmp(target, "com.apple.Terminal") && strcmp(target, "com.macfoundry.ecosystem.batch2-fixture"))
        return EW_ERR_CAPABILITY_DENIED;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & required) != required) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = @{@"disableNativeFullscreen":@YES, @"hideGreenButton":@NO, @"includePanels":@NO};
        return EW_OK;
    });
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return configure(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stopModule(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stopModule();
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

int ew_module_status_v1(char *out, size_t cap) {
    return onMain(^int{
        NSString *state = !configuration ? @"uninitialized" : lastError != EW_OK ? @"error" :
                          enabled ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"lastError":@(lastError),
            @"activeHooks":@(hookCount), @"faultCount":@0, @"metrics":@{@"trackedObjects":@(mfProperties.count),
            @"observers":@(observers.count), @"hiddenButtons":@(hiddenButtons.count)}}, out, cap);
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
