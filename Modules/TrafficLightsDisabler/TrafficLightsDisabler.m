/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>

#define MODULE_ID "com.macfoundry.traffic-lights-disabler"
#define MF_HOOK_CAPACITY 64
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"
#include "../MEMiniMe/BooleanSetters.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "Disable the standard close, minimize and zoom buttons without hiding them.")

static const NSWindowButton kinds[] = {NSWindowCloseButton, NSWindowMiniaturizeButton, NSWindowZoomButton};
static NSString *const keys[] = {@"disableClose", @"disableMinimize", @"disableZoom"};
enum { LightCount = sizeof(kinds) / sizeof(kinds[0]) };

typedef NSMapTable<NSWindow *, NSButton *> ButtonMap;
// A nil map means this button is under host control. Neither endpoint is retained.
static ButtonMap *claimed[LightCount];
static NSDictionary *configuration;
static NSMutableArray *observers;
static NSMapTable<NSWindow *, NSNumber *> *pending;
static NSHashTable<NSWindow *> *enteringFullScreen;
static IMP previousOrder, previousLevel, previousStyle;
static BOOL enabled, applying;
static int lastError;

static int onMain(int (^work)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return work(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = work(); } });
    return result;
}

static BOOL eligible(NSWindow *window) {
    if (!window.visible || window.miniaturized || [window isKindOfClass:NSPanel.class] ||
        window.isSheet || window.level != NSNormalWindowLevel || [enteringFullScreen containsObject:window]) return NO;
    NSWindowStyleMask style = window.styleMask;
    return (style & NSWindowStyleMaskTitled) && !(style & NSWindowStyleMaskFullScreen);
}

static int prepareButton(NSButton *button) {
    return mfEnsureBooleanSetter(button, @selector(isEnabled), @selector(setEnabled:));
}

static void claimButton(NSButton *button) {
    mfClaimBits(button, @selector(isEnabled), @selector(setEnabled:), 1, 0);
}

static void releaseButton(NSButton *button) {
    mfReleaseProperty(button, @selector(isEnabled));
    [mfProperties removeObjectForKey:button];
}

// The common update path touches only the event's window. An attached, disabled
// button needs neither another standardWindowButton: lookup nor a setter call.
static void updateWindow(NSWindow *window, BOOL closing) {
    BOOL use = !closing && eligible(window);
    for (NSUInteger i = 0; i < LightCount; ++i) {
        ButtonMap *map = claimed[i];
        if (!map) continue;
        NSButton *old = [map objectForKey:window];
        if (use && old.window == window) {
            if (old.enabled) claimButton(old);
            continue;
        }
        NSButton *button = use ? [window standardWindowButton:kinds[i]] : nil;
        if (old == button) continue;
        if (old) {
            [map removeObjectForKey:window];
            releaseButton(old);
        }
        if (!button) continue;
        int rc = prepareButton(button);
        if (rc != EW_OK) { lastError = rc; continue; }
        [map setObject:button forKey:window];
        claimButton(button);
    }
}

// A host setter can order out another document while its controls are still
// in a configuration pass. Coalesce by window and drain before returning to
// the caller; no asynchronous callback may outlive this image.
static void finishUpdates(void) {
    while (pending) {
        NSMapTable *batch = pending;
        pending = nil;
        for (NSWindow *window in batch.keyEnumerator.allObjects)
            updateWindow(window, [[batch objectForKey:window] boolValue]);
    }
    applying = NO;
}

static void refresh(NSWindow *window, BOOL closing) {
    if (!pthread_main_np() || !enabled) return;
    if (applying) {
        if (!pending) pending = [NSMapTable strongToStrongObjectsMapTable];
        // A closing window may still be visible when later occlusion changes arrive.
        BOOL mustRelease = closing || [[pending objectForKey:window] boolValue];
        [pending setObject:@(mustRelease) forKey:window];
        return;
    }
    applying = YES;
    updateWindow(window, closing);
    finishUpdates();
}

static void orderWindow(NSWindow *window, SEL cmd, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))previousOrder)(window, cmd, mode, relative);
    refresh(window, mode == NSWindowOut);
}

static void setLevel(NSWindow *window, SEL cmd, NSWindowLevel level) {
    ((void (*)(NSWindow *, SEL, NSWindowLevel))previousLevel)(window, cmd, level);
    refresh(window, NO);
}

static void setStyle(NSWindow *window, SEL cmd, NSWindowStyleMask style) {
    ((void (*)(NSWindow *, SEL, NSWindowStyleMask))previousStyle)(window, cmd, style);
    refresh(window, NO);
}

static int installWindowHooks(void) {
    int rc = hookClass(NSWindow.class, @selector(orderWindow:relativeTo:), (IMP)orderWindow, &previousOrder);
    if (!rc) rc = hookClass(NSWindow.class, @selector(setLevel:), (IMP)setLevel, &previousLevel);
    if (!rc) rc = hookClass(NSWindow.class, @selector(setStyleMask:), (IMP)setStyle, &previousStyle);
    return rc;
}

static void observeWindows(void) {
    observers = [NSMutableArray array];
    enteringFullScreen = [NSHashTable weakObjectsHashTable];
    NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
    for (NSString *name in @[NSWindowDidUpdateNotification, NSWindowDidBecomeKeyNotification,
            NSWindowDidChangeOcclusionStateNotification, NSWindowDidMiniaturizeNotification,
            NSWindowDidDeminiaturizeNotification, NSWindowWillEnterFullScreenNotification,
            NSWindowDidEnterFullScreenNotification, NSWindowDidExitFullScreenNotification,
            NSWindowWillCloseNotification]) {
        [observers addObject:[center addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *note) {
            if (!pthread_main_np() || !enabled) return;
            NSString *event = note.name;
            if (applying && [event isEqualToString:NSWindowDidUpdateNotification]) return;
            NSWindow *window = note.object;
            BOOL closing = [event isEqualToString:NSWindowWillCloseNotification];
            // AppKit sets the full-screen style bit after the transition starts.
            if ([event isEqualToString:NSWindowWillEnterFullScreenNotification])
                [enteringFullScreen addObject:window];
            else if (closing || [event isEqualToString:NSWindowDidEnterFullScreenNotification] ||
                     [event isEqualToString:NSWindowDidExitFullScreenNotification])
                [enteringFullScreen removeObject:window];
            refresh(window, closing);
        }]];
    }
}

// During preparation only setter nodes can be appended. No host getters or
// setters run between these installs, so each new node is still its chain's top.
// Leave the original hooks (including their order relative to peers) intact.
static void undoNewSetters(NSUInteger checkpoint) {
    while (booleanSetters.count > checkpoint) {
        MFBooleanSetter *record = booleanSetters.lastObject.pointerValue;
        method_setImplementation(class_getInstanceMethod(record->cls, record->setter), record->previous);
        [hookChain(record->cls, record->setter) removeLastObject];
        --hookCount;
        [booleanSetters removeLastObject];
        imp_removeBlock(record->replacement);
        free(record);
    }
}

static int applyConfiguration(NSDictionary *next) {
    ButtonMap *proposed[LightCount] = {nil};
    for (NSUInteger i = 0; i < LightCount; ++i) {
        if ([next[keys[i]] boolValue]) proposed[i] = [NSMapTable weakToWeakObjectsMapTable];
    }
    for (NSWindow *window in NSApp.windows) {
        if (!eligible(window)) continue;
        for (NSUInteger i = 0; i < LightCount; ++i) {
            if (!proposed[i]) continue;
            NSButton *button = [window standardWindowButton:kinds[i]];
            if (button) [proposed[i] setObject:button forKey:window];
        }
    }

    // A foreign override can also displace an already-installed setter. Check
    // the whole chain before changing the first existing claim or preference.
    int rc = enabled ? canRevertHooks() : installWindowHooks();
    if (rc != EW_OK) return rc;
    NSUInteger checkpoint = booleanSetters.count;
    for (NSUInteger i = 0; i < LightCount; ++i) {
        for (NSButton *button in proposed[i].objectEnumerator.allObjects) {
            rc = prepareButton(button);
            if (rc != EW_OK) { undoNewSetters(checkpoint); return rc; }
        }
    }

    configuration = next;
    lastError = EW_OK;
    if (!enabled) {
        observeWindows();
        enabled = YES;
    }
    for (NSUInteger i = 0; i < LightCount; ++i) {
        for (NSWindow *window in claimed[i].keyEnumerator.allObjects) {
            NSButton *old = [claimed[i] objectForKey:window];
            if (old && old != [proposed[i] objectForKey:window]) releaseButton(old);
        }
        for (NSButton *button in proposed[i].objectEnumerator.allObjects) {
            if (![mfProperties objectForKey:button] || button.enabled) claimButton(button);
        }
        claimed[i] = proposed[i];
    }
    return EW_OK;
}

static int configure(const char *json, BOOL activating) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (applying) return EW_ERR_RUNTIME;
    if (activating && enabled) return EW_ERR_ALREADY_ENABLED;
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
    int rc = applyConfiguration(next);
    if (rc != EW_OK && activating) {
        revertHooks();
        mfDisposeBooleanSetters();
    }
    finishUpdates();
    return rc;
}

static int stop(void) {
    if (applying || canRevertHooks() != EW_OK) return EW_ERR_RUNTIME;
    applying = YES;
    enabled = NO;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    pending = nil;
    enteringFullScreen = nil;
    for (NSUInteger i = 0; i < LightCount; ++i) claimed[i] = nil;
    // Restoration calls the host. Snapshot weak keys before any of those calls
    // can destroy a sibling window, then let the shared helper reset its state.
    for (NSButton *button in mfProperties.keyEnumerator.allObjects) releaseButton(button);
    mfReleaseClaims();
    revertHooks();
    mfDisposeBooleanSetters();
    lastError = EW_OK;
    applying = NO;
    return EW_OK;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, "com.apple.TextEdit") && strcmp(target, "com.apple.Preview") &&
        strcmp(target, "com.macfoundry.ecosystem.batch2-fixture")) return EW_ERR_CAPABILITY_DENIED;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & required) != required) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = @{@"disableClose":@YES, @"disableMinimize":@YES, @"disableZoom":@YES};
        return EW_OK;
    });
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return configure(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stop(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stop();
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

static NSDictionary *windowMetrics(void) {
    NSMutableArray *windows = [NSMutableArray array];
    NSUInteger count = 0;
    for (NSWindow *window in NSApp.windows) {
        if (!eligible(window)) continue;
        BOOL disabled[LightCount];
        for (NSUInteger i = 0; i < LightCount; ++i) {
            NSButton *button = [window standardWindowButton:kinds[i]];
            disabled[i] = button && !button.enabled;
            if (disabled[i]) ++count;
        }
        [windows addObject:@{@"windowNumber":@(window.windowNumber), @"closeDisabled":@(disabled[0]),
            @"minimizeDisabled":@(disabled[1]), @"zoomDisabled":@(disabled[2])}];
    }
    return @{@"trackedObjects":@(mfProperties.count), @"disabledButtonCount":@(count), @"windows":windows};
}

int ew_module_status_v1(char *out, size_t cap) {
    return onMain(^int{
        NSString *state = !configuration ? @"uninitialized" : !enabled ? @"disabled" :
                          lastError == EW_OK ? @"enabled" : @"error";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"lastError":@(lastError),
            @"activeHooks":@(hookCount), @"faultCount":@0, @"metrics":windowMetrics()}, out, cap);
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
