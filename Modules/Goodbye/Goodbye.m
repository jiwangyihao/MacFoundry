/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>

#define MODULE_ID "com.macfoundry.goodbye"
EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "Request normal AppKit termination after the last visible document window closes")

static NSDictionary *configuration;
static BOOL enabled, requestingTermination;
static NSMutableArray *observers;
static CFRunLoopTimerRef pending;
static NSUInteger requests;

// The host can unload immediately after a successful return. Never queue lifecycle work.
static int onMain(int (^work)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return work(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = work(); } });
    return result;
}

static BOOL standardWindow(NSWindow *window) {
    NSWindowStyleMask style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable;
    return window.visible && !window.miniaturized && (window.styleMask & style) == style &&
           ![window isKindOfClass:NSPanel.class] && window.level == NSNormalWindowLevel &&
           !window.parentWindow && !window.sheetParent;
}

static BOOL blocksQuit(NSWindow *window) {
    if ([configuration[@"ignoreAuxiliaryPanels"] boolValue]) return standardWindow(window);
    return window.visible && !window.miniaturized;
}

// A will-close window can still be in NSApp.windows. At expiry there is no exception.
static BOOL canRequestQuit(NSWindow *closing) {
    BOOL protect = [configuration[@"respectEditedDocuments"] boolValue];
    if (protect && (closing.documentEdited || NSDocumentController.sharedDocumentController.hasEditedDocuments))
        return NO;
    for (NSWindow *window in NSApp.windows) {
        if (window != closing && (blocksQuit(window) || (protect && window.documentEdited))) return NO;
    }
    return YES;
}

static void cancelPending(void) {
    if (!pending) return;
    CFRunLoopTimerInvalidate(pending);
    CFRelease(pending);
    pending = NULL;
}

static void timerFired(CFRunLoopTimerRef timer, void *context) {
    (void)context;
    if (timer != pending) return;
    cancelPending();
    if (!canRequestQuit(nil)) return;
    // AppKit can run a nested event loop and the host can veto this request.
    requestingTermination = YES;
    ++requests;
    @try { [NSApp terminate:nil]; }
    @finally { requestingTermination = NO; }
}

static void windowEvent(NSNotification *notification) {
    if (!pthread_main_np() || !observers || requestingTermination) return;
    NSWindow *window = notification.object;
    if ([notification.name isEqualToString:NSWindowWillCloseNotification]) {
        if (!standardWindow(window)) return;
        cancelPending();
        if (!canRequestQuit(window)) return;
        // Even zero delay must allow -close to finish before inspecting the window list.
        CFTimeInterval delay = [configuration[@"delayMs"] doubleValue] / 1000.0;
        pending = CFRunLoopTimerCreate(NULL, CFAbsoluteTimeGetCurrent() + delay, 0, 0, 0, timerFired, NULL);
        CFRunLoopAddTimer(CFRunLoopGetMain(), pending, kCFRunLoopDefaultMode);
    } else if (pending && blocksQuit(window)) {
        cancelPending();
    }
}

static void stopWatching(void) {
    cancelPending();
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
}

static void startWatching(void) {
    observers = [NSMutableArray array];
    NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
    for (NSString *name in @[NSWindowWillCloseNotification, NSWindowDidBecomeKeyNotification,
                            NSWindowDidBecomeMainNotification, NSWindowDidDeminiaturizeNotification,
                            NSWindowDidChangeOcclusionStateNotification, NSWindowDidUpdateNotification]) {
        [observers addObject:[center addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) { windowEvent(note); }]];
    }
    // Non-key windows may appear without a key/main transition.
    [observers addObject:[center addObserverForName:NSApplicationDidUpdateNotification object:NSApp queue:nil
        usingBlock:^(NSNotification *note) {
            (void)note;
            if (!pthread_main_np() || !pending) return;
            for (NSWindow *window in NSApp.windows) {
                if (blocksQuit(window)) { cancelPending(); break; }
            }
        }]];
}

static int configure(const char *json, BOOL activating) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (activating && enabled) return EW_ERR_ALREADY_ENABLED;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *changes = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![changes isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in changes) {
            NSNumber *value = changes[key];
            if (!configuration[key] || ![value isKindOfClass:NSNumber.class]) return EW_ERR_INVALID_ARG;
            BOOL boolean = CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID();
            if ([key isEqualToString:@"delayMs"]) {
                if (boolean || CFNumberIsFloatType((__bridge CFNumberRef)value) ||
                    value.doubleValue < 0 || value.doubleValue > 5000) return EW_ERR_INVALID_ARG;
            } else if (!boolean) return EW_ERR_INVALID_ARG;
        }
        if (changes.count) {
            NSMutableDictionary *next = [configuration mutableCopy];
            [next addEntriesFromDictionary:changes];
            if (![next isEqualToDictionary:configuration]) cancelPending();
            configuration = next;
        }
    } else if (!activating) return EW_ERR_INVALID_ARG;
    if (activating) enabled = YES;
    BOOL watch = enabled && [configuration[@"enabledOnLastWindowClose"] boolValue];
    if (watch && !observers) startWatching();
    if (!watch && observers) stopWatching();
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
        configuration = @{@"enabledOnLastWindowClose":@YES, @"delayMs":@250,
                          @"respectEditedDocuments":@YES, @"ignoreAuxiliaryPanels":@YES};
        requests = 0;
        return EW_OK;
    });
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return configure(json, NO); }); }
int ew_module_disable_v1(void) {
    return onMain(^int{
        stopWatching();
        enabled = NO;
        return EW_OK;
    });
}
int ew_module_unload_v1(void) {
    return onMain(^int{
        if (requestingTermination) return EW_ERR_RUNTIME;
        ew_module_disable_v1();
        configuration = nil;
        return EW_OK;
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
        NSString *state = !configuration ? @"uninitialized" : enabled ? @"enabled" : @"disabled";
        NSUInteger visible = 0;
        for (NSWindow *window in NSApp.windows) if (standardWindow(window)) ++visible;
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@0,
            @"faultCount":@0, @"metrics":@{@"visibleWindows":@(visible), @"pending":@(pending != NULL),
                @"observerCount":@(observers.count), @"effectCount":@(requests)}}, out, cap);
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
