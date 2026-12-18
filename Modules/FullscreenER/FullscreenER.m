/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <float.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>

#define MODULE_ID "com.macfoundry.fullscreen-er"
#define MF_HOOK_CAPACITY 64
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"
#include "../MEMiniMe/BooleanSetters.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "Unlock resizing, native full screen and the standard green button without changing click actions.")

// NSSize is a pair of floating-point arguments, not a word-sized scalar. Keep
// both host requests together: changing either end can lock or unlock one axis.
typedef struct { NSSize minimum, maximum; } MFSizeRange;
typedef struct { MFSizeRange requested; BOOL writing; } MFWindowState;
static NSMapTable<NSWindow *, NSMutableData *> *states;
static NSMapTable<NSWindow *, NSButton *> *greenButtons;
static NSMutableArray *observers;
static NSDictionary *configuration;
static BOOL enabled;
static int lastError;
static IMP previousOrder;
static struct { IMP previous, replacement; } setters[MF_HOOK_CAPACITY];
static size_t setterCount;

static int onMain(int (^operation)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return operation(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = operation(); } });
    return result;
}

static MFSizeRange effectiveRange(MFSizeRange range) {
    if ([configuration[@"relaxSizeLimits"] boolValue]) {
        // Test each original pair before lifting its ceiling. A finite range
        // still has a meaningful minimum; only a fixed axis loses both ends.
        if (range.minimum.width == range.maximum.width) range.minimum.width = 0;
        if (range.minimum.height == range.maximum.height) range.minimum.height = 0;
        if (range.maximum.width < FLT_MAX) range.maximum.width = FLT_MAX;
        if (range.maximum.height < FLT_MAX) range.maximum.height = FLT_MAX;
    }
    return range;
}

static void applyRange(NSWindow *window, MFSizeRange range) {
    if (!NSEqualSizes(window.minSize, range.minimum)) window.minSize = range.minimum;
    if (!NSEqualSizes(window.maxSize, range.maximum)) window.maxSize = range.maximum;
}

// Changing style can synchronously cause AppKit to validate the green button.
// Nest that validation under the existing request rather than recording it as
// a new host preference. FFS alone owns green-button click dispatch.
static void writeWindow(NSWindow *window, MFWindowState *state, void (^operation)(void)) {
    NSButton *button = [greenButtons objectForKey:window];
    SEL getter = @selector(isEnabled);
    if (button) {
        NSDictionary *scalar = objc_getAssociatedObject(button, mfScalarKey(getter));
        mfBeginRequest(button, getter, [scalar[MF_FIELD("requested")] boolValue]);
    }
    state->writing = YES;
    @try { operation(); }
    @finally {
        state->writing = NO;
        if (button) mfEndRequest(button, getter);
    }
}

static void releaseWindow(NSWindow *window) {
    MFWindowState *state = [states objectForKey:window].mutableBytes;
    if (!state || state->writing) return;
    writeWindow(window, state, ^{
        mfReleaseProperty(window, @selector(styleMask));
        mfReleaseProperty(window, @selector(collectionBehavior));
        applyRange(window, state->requested);
    });
    NSButton *button = [greenButtons objectForKey:window];
    if (button) mfReleaseProperty(button, @selector(isEnabled));
    [greenButtons removeObjectForKey:window];
    [states removeObjectForKey:window];
}

static void refresh(NSWindow *window);

static void requestSize(NSWindow *window, SEL setter, NSSize value, IMP previous) {
    void (*original)(NSWindow *, SEL, NSSize) = (void *)previous;
    MFWindowState *state = pthread_main_np() ? [states objectForKey:window].mutableBytes : NULL;
    if (!state || state->writing) { original(window, setter, value); return; }
    BOOL minimum = setter == @selector(setMinSize:);
    if (minimum) state->requested.minimum = value;
    else state->requested.maximum = value;
    MFSizeRange range = effectiveRange(state->requested);
    writeWindow(window, state, ^{
        original(window, setter, minimum ? range.minimum : range.maximum);
        // The opposite end may still have the previous relaxed limit.
        applyRange(window, range);
    });
}

static void requestMask(NSWindow *window, SEL getter, SEL setter, NSUInteger value, IMP previous) {
    void (*original)(NSWindow *, SEL, NSUInteger) = (void *)previous;
    MFWindowState *state = pthread_main_np() ? [states objectForKey:window].mutableBytes : NULL;
    BOOL outer = state && !state->writing;
    NSUInteger effective = mfBeginRequest(window, getter, value);
    @try {
        if (outer) {
            writeWindow(window, state, ^{
                original(window, setter, effective);
                applyRange(window, effectiveRange(state->requested));
            });
        } else original(window, setter, effective);
    } @finally { mfEndRequest(window, getter); }
    if (outer && getter == @selector(styleMask)) refresh(window);
}

// Hook the defining class, including a subclass that drops same-value writes
// before calling super. Each cooperative predecessor slot lives until unlink.
static int ensureSetter(NSWindow *window, SEL getter, SEL setter) {
    Class owner = object_getClass(window);
    Method method = class_getInstanceMethod(owner, setter);
    while (owner != NSWindow.class && method == class_getInstanceMethod(class_getSuperclass(owner), setter))
        owner = class_getSuperclass(owner);
    for (size_t i = 0; i < hookCount; ++i)
        if (hooks[i].cls == owner && hooks[i].selector == setter) return EW_OK;
    if (hookCount == MF_HOOK_CAPACITY) return EW_ERR_NOT_SUPPORTED;
    IMP *previous = &setters[setterCount].previous;
    IMP replacement;
    if (getter == @selector(minSize) || getter == @selector(maxSize)) {
        replacement = imp_implementationWithBlock(^(NSWindow *receiver, NSSize value) {
            requestSize(receiver, setter, value, *previous);
        });
    } else {
        replacement = imp_implementationWithBlock(^(NSWindow *receiver, NSUInteger value) {
            requestMask(receiver, getter, setter, value, *previous);
        });
    }
    int rc = hookClass(owner, setter, replacement, previous);
    if (rc == EW_OK) setters[setterCount++].replacement = replacement;
    else imp_removeBlock(replacement);
    return rc;
}

static BOOL eligible(NSWindow *window) {
    if (!window.visible || window.isSheet || window.sheetParent) return NO;
    NSWindowStyleMask style = window.styleMask;
    if (!(style & NSWindowStyleMaskTitled) || (style & NSWindowStyleMaskDocModalWindow)) return NO;
    if ([window isKindOfClass:NSPanel.class]) return [configuration[@"includePanels"] boolValue];
    return window.level == NSNormalWindowLevel;
}

static int trackButton(NSWindow *window, NSButton *button) {
    NSButton *old = [greenButtons objectForKey:window];
    if (old == button) return EW_OK;
    if (button) {
        int rc = mfEnsureBooleanSetter(button, @selector(isEnabled), @selector(setEnabled:));
        if (rc != EW_OK) return rc;
    }
    if (old) mfReleaseProperty(old, @selector(isEnabled));
    if (button) {
        [greenButtons setObject:button forKey:window];
        mfClaimBits(button, @selector(isEnabled), @selector(setEnabled:), 0, 1);
    } else [greenButtons removeObjectForKey:window];
    return EW_OK;
}

static int applyWindow(NSWindow *window, BOOL reconfigure) {
    MFWindowState *state = [states objectForKey:window].mutableBytes;
    if (state && state->writing) return EW_OK;
    BOOL resize = [configuration[@"allowResize"] boolValue];
    BOOL primary = [configuration[@"enableFullscreen"] boolValue];
    if (!eligible(window) || (!resize && !primary && ![configuration[@"relaxSizeLimits"] boolValue])) {
        if (state) releaseWindow(window);
        return EW_OK;
    }
    if (state && !reconfigure) {
        if (!resize && !primary) return EW_OK;
        NSButton *cached = [greenButtons objectForKey:window];
        if (cached.window == window) return EW_OK;
        return trackButton(window, [window standardWindowButton:NSWindowZoomButton]);
    }
    if (!state) {
        int rc = ensureSetter(window, @selector(styleMask), @selector(setStyleMask:));
        if (!rc) rc = ensureSetter(window, @selector(collectionBehavior), @selector(setCollectionBehavior:));
        if (!rc) rc = ensureSetter(window, @selector(minSize), @selector(setMinSize:));
        if (!rc) rc = ensureSetter(window, @selector(maxSize), @selector(setMaxSize:));
        if (rc) return rc;
        NSMutableData *data = [NSMutableData dataWithLength:sizeof(MFWindowState)];
        state = data.mutableBytes;
        state->requested = (MFSizeRange){window.minSize, window.maxSize};
        [states setObject:data forKey:window];
    }
    // Claim the existing control before AppKit recomputes enabled from the style.
    if (resize || primary) {
        int rc = trackButton(window, [window standardWindowButton:NSWindowZoomButton]);
        if (rc) return rc;
    }
    writeWindow(window, state, ^{
        if (primary) {
            mfClaimBits(window, @selector(collectionBehavior), @selector(setCollectionBehavior:),
                NSWindowCollectionBehaviorFullScreenNone | NSWindowCollectionBehaviorFullScreenAuxiliary,
                NSWindowCollectionBehaviorFullScreenPrimary);
        } else mfReleaseProperty(window, @selector(collectionBehavior));
        if (resize) mfClaimBits(window, @selector(styleMask), @selector(setStyleMask:), 0, NSWindowStyleMaskResizable);
        else mfReleaseProperty(window, @selector(styleMask));
        applyRange(window, effectiveRange(state->requested));
    });
    return trackButton(window, (resize || primary) ? [window standardWindowButton:NSWindowZoomButton] : nil);
}

static void refresh(NSWindow *window) {
    if (!pthread_main_np() || !enabled) return;
    int rc = applyWindow(window, NO);
    if (rc != EW_OK) { releaseWindow(window); lastError = rc; }
}

static void ordered(NSWindow *window, SEL cmd, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))previousOrder)(window, cmd, mode, relative);
    refresh(window);
}

static int startModule(void) {
    int rc = hookClass(NSWindow.class, @selector(orderWindow:relativeTo:), (IMP)ordered, &previousOrder);
    if (rc) return rc;
    states = [NSMapTable weakToStrongObjectsMapTable];
    greenButtons = [NSMapTable weakToWeakObjectsMapTable];
    observers = [NSMutableArray array];
    for (NSString *name in @[NSWindowDidUpdateNotification, NSWindowDidBecomeKeyNotification,
                             NSWindowDidChangeOcclusionStateNotification, NSWindowWillCloseNotification]) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) {
                if (!pthread_main_np() || !enabled) return;
                if ([note.name isEqual:NSWindowWillCloseNotification]) releaseWindow(note.object);
                else refresh(note.object);
            }];
        [observers addObject:token];
    }
    enabled = YES;
    return EW_OK;
}

static int stopModule(void) {
    enabled = NO;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    for (NSWindow *window in states.keyEnumerator.allObjects) releaseWindow(window);
    states = nil;
    greenButtons = nil;
    mfReleaseClaims();
    // A foreign replacement can still call our predecessor chain. Leave its
    // trampolines alive but inert until a later disable/unload can unlink it.
    lastError = canRevertHooks();
    if (lastError != EW_OK) return lastError;
    revertHooks();
    while (setterCount) imp_removeBlock(setters[--setterCount].replacement);
    mfDisposeBooleanSetters();
    return EW_OK;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & required) != required ||
        (strcmp(target, "com.apple.TextEdit") && strcmp(target, "com.apple.Preview") &&
         strcmp(target, "com.apple.Terminal") && strcmp(target, "com.macfoundry.ecosystem.batch2-fixture")))
        return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = @{@"allowResize":@YES, @"enableFullscreen":@YES, @"includePanels":@NO, @"relaxSizeLimits":@YES};
        return EW_OK;
    });
}

static int applyWindows(void) {
    for (NSWindow *window in NSApp.windows) {
        int rc = applyWindow(window, YES);
        if (rc) return rc;
    }
    return EW_OK;
}

static int configure(const char *json, BOOL activate) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (activate && enabled) return EW_ERR_ALREADY_ENABLED;
    if (!enabled && lastError != EW_OK) return lastError; // Finish unlinking before reinstalling.
    NSDictionary *previous = configuration;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *changes = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![changes isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in changes) {
            if (!previous[key] || CFGetTypeID((__bridge CFTypeRef)changes[key]) != CFBooleanGetTypeID())
                return EW_ERR_INVALID_ARG;
        }
        NSMutableDictionary *next = [previous mutableCopy];
        [next addEntriesFromDictionary:changes];
        configuration = next;
    } else if (!activate) return EW_ERR_INVALID_ARG;
    if (!activate && !enabled) return EW_OK;
    int rc = activate ? startModule() : canRevertHooks();
    if (rc) { configuration = previous; return rc; }
    rc = applyWindows();
    if (rc) {
        configuration = previous;
        lastError = activate ? stopModule() : applyWindows();
        if (lastError) return lastError;
    } else lastError = EW_OK;
    return rc;
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return configure(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stopModule(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stopModule();
        if (!rc) configuration = nil;
        return rc;
    });
}
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

static int writeJSON(NSDictionary *payload, char *out, size_t capacity) {
    if (!out || !capacity) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= capacity) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = 0;
    return EW_OK;
}

int ew_module_status_v1(char *out, size_t capacity) {
    return onMain(^int{
        NSString *state = !configuration ? @"uninitialized" : lastError ? @"error" : enabled ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@(hookCount),
            @"lastError":@(lastError), @"faultCount":@0, @"metrics":@{@"trackedWindows":@(states.count),
            @"greenButtons":@(greenButtons.count)}}, out, capacity);
    });
}

int ew_module_probe_v1(const char *challenge, char *out, size_t capacity) {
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
            @"architecture":arch, @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"challenge":nonce,
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, capacity);
    }
}
