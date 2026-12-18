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
static IMP previousOrder, previousLevel;
static struct { IMP previous, replacement; } behaviorSetters[MF_HOOK_CAPACITY];
static size_t behaviorCount;
static BOOL enabled, applying;
static int lastError;

static int onMain(int (^work)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return work(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = work(); } });
    return result;
}

// A subclass can discard a same-value request before calling super. Intercept
// its defining method, with a stable predecessor slot for cooperative unlinking.
static int ensureBehaviorSetter(NSWindow *window) {
    SEL setter = @selector(setCollectionBehavior:);
    Class owner = object_getClass(window);
    Method method = class_getInstanceMethod(owner, setter);
    while (owner != NSWindow.class && method == class_getInstanceMethod(class_getSuperclass(owner), setter))
        owner = class_getSuperclass(owner);
    for (size_t i = 0; i < hookCount; ++i)
        if (hooks[i].cls == owner && hooks[i].selector == setter) return EW_OK;
    if (hookCount == MF_HOOK_CAPACITY) return EW_ERR_NOT_SUPPORTED;
    IMP *previous = &behaviorSetters[behaviorCount].previous;
    IMP replacement = imp_implementationWithBlock(^(NSWindow *receiver, NSWindowCollectionBehavior requested) {
        SEL getter = @selector(collectionBehavior);
        NSWindowCollectionBehavior value = mfBeginRequest(receiver, getter, requested);
        @try {
            ((void (*)(NSWindow *, SEL, NSWindowCollectionBehavior))*previous)(receiver, setter, value);
        } @finally {
            mfEndRequest(receiver, getter);
        }
    });
    int rc = hookClass(owner, setter, replacement, previous);
    if (rc == EW_OK) behaviorSetters[behaviorCount++].replacement = replacement;
    else imp_removeBlock(replacement);
    return rc;
}

static BOOL eligible(NSWindow *window, NSDictionary *settings) {
    if (!window.visible || window.isSheet || window.sheetParent || [enteringFullScreen containsObject:window]) return NO;
    NSWindowStyleMask style = window.styleMask;
    if (!(style & NSWindowStyleMaskTitled) || (style & (NSWindowStyleMaskDocModalWindow | NSWindowStyleMaskFullScreen)))
        return NO;
    if ([window isKindOfClass:NSPanel.class]) return [settings[@"includePanels"] boolValue];
    return window.level == NSNormalWindowLevel;
}

static NSButton *zoomButton(NSWindow *window) {
    NSButton *old = [hiddenButtons objectForKey:window];
    return old.window == window ? old : [window standardWindowButton:NSWindowZoomButton];
}

static int prepareSetters(NSWindow *window, BOOL suppress, NSButton *green) {
    if (suppress && ![mfProperties objectForKey:window]) {
        int rc = ensureBehaviorSetter(window);
        if (rc != EW_OK) return rc;
    }
    if (green && green != [hiddenButtons objectForKey:window])
        return mfEnsureBooleanSetter(green, @selector(isHidden), @selector(setHidden:));
    return EW_OK;
}

// Preparation runs on the main thread with all window/control lookups already
// complete. Only the newly appended setter nodes can be at these chain tops.
static void undoPreparedSetters(size_t checkpoint) {
    while (hookCount > checkpoint) {
        MFHook *node = &hooks[--hookCount];
        method_setImplementation(class_getInstanceMethod(node->cls, node->selector), *node->previous);
        [hookChain(node->cls, node->selector) removeLastObject];
        imp_removeBlock(node->replacement);
        if (node->selector == @selector(setCollectionBehavior:)) {
            --behaviorCount;
        } else {
            free(booleanSetters.lastObject.pointerValue);
            [booleanSetters removeLastObject];
        }
    }
}

// Each object has at most one property owned by this image. Drop empty tracking
// entries as soon as a window or a replaced title-bar control stops qualifying.
static void releaseProperty(id object, SEL getter) {
    mfReleaseProperty(object, getter);
    [mfProperties removeObjectForKey:object];
}

static void applyWindow(NSWindow *window, BOOL suppress, NSButton *green) {
    BOOL claimed = [mfProperties objectForKey:window] != nil;
    if (suppress) {
        if (!claimed) {
            mfClaimBits(window, @selector(collectionBehavior), @selector(setCollectionBehavior:),
                NSWindowCollectionBehaviorFullScreenPrimary | NSWindowCollectionBehaviorFullScreenAuxiliary,
                NSWindowCollectionBehaviorFullScreenNone);
        }
    } else if (claimed) {
        releaseProperty(window, @selector(collectionBehavior));
    }

    NSButton *old = [hiddenButtons objectForKey:window];
    if (old == green) return;
    if (old) {
        [hiddenButtons removeObjectForKey:window];
        releaseProperty(old, @selector(isHidden));
    }
    if (green) {
        if (!hiddenButtons) hiddenButtons = [NSMapTable weakToWeakObjectsMapTable];
        [hiddenButtons setObject:green forKey:window];
        mfClaimBits(green, @selector(isHidden), @selector(setHidden:), 0, 1);
    }
}

static void refresh(NSWindow *window, BOOL closing) {
    if (!pthread_main_np() || !enabled || applying) return;
    applying = YES;
    BOOL use = !closing && eligible(window, configuration);
    BOOL suppress = use && [configuration[@"disableNativeFullscreen"] boolValue];
    NSButton *green = use && [configuration[@"hideGreenButton"] boolValue] ? zoomButton(window) : nil;
    size_t checkpoint = hookCount;
    int rc = prepareSetters(window, suppress, green);
    if (rc == EW_OK) {
        applyWindow(window, suppress, green);
    } else {
        undoPreparedSetters(checkpoint);
        applyWindow(window, NO, nil);
        lastError = rc;
    }
    applying = NO;
}

static void orderWindow(NSWindow *window, SEL cmd, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))previousOrder)(window, cmd, mode, relative);
    refresh(window, mode == NSWindowOut);
}

static void setLevel(NSWindow *window, SEL cmd, NSWindowLevel level) {
    ((void (*)(NSWindow *, SEL, NSWindowLevel))previousLevel)(window, cmd, level);
    refresh(window, NO);
}

static int startModule(void) {
    int rc = hookClass(NSWindow.class, @selector(orderWindow:relativeTo:), (IMP)orderWindow, &previousOrder);
    if (rc == EW_OK) rc = hookClass(NSWindow.class, @selector(setLevel:), (IMP)setLevel, &previousLevel);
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
        while (behaviorCount) imp_removeBlock(behaviorSetters[--behaviorCount].replacement);
        mfDisposeBooleanSetters();
    }
    applying = NO;
    return lastError;
}

// Discover controls before installing hooks. No claim or preference changes
// until every setter is ready, so a rejected patch leaves the old state intact.
static int applyConfiguration(NSDictionary *next) {
    NSArray<NSWindow *> *windows = NSApp.windows;
    NSHashTable *suppressed = [next[@"disableNativeFullscreen"] boolValue] ? [NSHashTable weakObjectsHashTable] : nil;
    NSMapTable *buttons = [next[@"hideGreenButton"] boolValue] ? [NSMapTable strongToStrongObjectsMapTable] : nil;
    for (NSWindow *window in windows) {
        if (!eligible(window, next)) continue;
        [suppressed addObject:window];
        if (buttons) {
            NSButton *green = zoomButton(window);
            if (green) [buttons setObject:green forKey:window];
        }
    }
    size_t checkpoint = hookCount;
    for (NSWindow *window in windows) {
        int rc = prepareSetters(window, [suppressed containsObject:window], [buttons objectForKey:window]);
        if (rc != EW_OK) { undoPreparedSetters(checkpoint); return rc; }
    }
    configuration = next;
    for (NSWindow *window in windows)
        applyWindow(window, [suppressed containsObject:window], [buttons objectForKey:window]);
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
    int rc = activating ? startModule() : EW_OK;
    if (rc == EW_OK) rc = applyConfiguration(next);
    // A rejected transaction returns its error to the caller. lastError is
    // reserved for live faults or teardown that could not finish.
    if (rc == EW_OK) lastError = EW_OK;
    applying = NO;
    if (rc != EW_OK && activating) {
        int cleanup = stopModule();
        if (cleanup != EW_OK) return cleanup;
    }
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
