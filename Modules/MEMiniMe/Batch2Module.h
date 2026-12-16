/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>
#include <ew_module_sdk.h>
#define MF_HOOK_CAPACITY 64
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"
#include "BooleanSetters.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC, MODULE_DESCRIPTION)

static NSDictionary *configuration;
static NSDictionary *moduleDefaults(void);
static int moduleInstall(void);
static int moduleApply(NSWindow *window);
static void moduleRestore(void);
static BOOL initialized, moduleEnabled, applying;
static NSMutableArray *notifications;
static IMP originalOrder;
static int runtimeError;
#ifndef MODULE_VALIDATE
#define MODULE_VALIDATE(config) EW_OK
#endif

static int hookWindow(SEL selector, IMP replacement, IMP *previous) {
    return hookClass(NSWindow.class, selector, replacement, previous);
}

static int onMain(int (^operation)(void)) {
    @autoreleasepool {
        if (pthread_main_np()) return operation();
        __block int result;
        dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = operation(); } });
        return result;
    }
}

static int applyWindows(void) {
    applying = YES;
    int rc = EW_OK;
    for (NSWindow *window in NSApp.windows) {
        rc = moduleApply(window);
        if (rc == EW_OK) rc = runtimeError;
        if (rc != EW_OK) break;
    }
    if (rc != EW_OK) runtimeError = rc;
    applying = NO;
    return rc;
}

static void orderWindow(NSWindow *window, SEL selector, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))originalOrder)(window, selector, mode, relative);
    if (pthread_main_np() && moduleEnabled && !applying) {
        applying = YES;
        runtimeError = moduleApply(window);
        applying = NO;
    }
}

static int stopModule(void) {
    int rc = canRevertHooks();
    if (rc != EW_OK) return rc;
    for (id token in notifications) [NSNotificationCenter.defaultCenter removeObserver:token];
    notifications = nil;
    applying = YES;
    moduleRestore();
    mfReleaseClaims();
    revertHooks();
    mfDisposeBooleanSetters();
    moduleEnabled = NO;
    applying = NO;
    return EW_OK;
}

static int updateConfiguration(const char *json, BOOL activating) {
    if (!initialized) return EW_ERR_NOT_INITIALIZED;
    if (activating && moduleEnabled) return EW_ERR_ALREADY_ENABLED;
    NSDictionary *defaults = moduleDefaults();
    NSMutableDictionary *next = [configuration mutableCopy];
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *changes = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![changes isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in changes) {
            id expected = defaults[key], value = changes[key];
            if (!expected) return EW_ERR_INVALID_ARG;
            if ([expected isKindOfClass:NSNumber.class]) {
                if (![value isKindOfClass:NSNumber.class]) return EW_ERR_INVALID_ARG;
                BOOL expectedBool = CFGetTypeID((__bridge CFTypeRef)expected) == CFBooleanGetTypeID();
                BOOL actualBool = CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID();
                if (expectedBool != actualBool) return EW_ERR_INVALID_ARG;
            } else if (![value isKindOfClass:NSString.class]) return EW_ERR_INVALID_ARG;
            next[key] = value;
        }
    } else if (!activating) return EW_ERR_INVALID_ARG;
    int rc = MODULE_VALIDATE(next);
    if (rc != EW_OK) return rc;
    NSDictionary *previous = configuration;
    configuration = next;
    runtimeError = EW_OK;
    if (!activating && !moduleEnabled) return EW_OK;
    if (activating) {
        applying = YES;
        rc = moduleInstall();
        if (rc == EW_OK) rc = hookWindow(@selector(orderWindow:relativeTo:), (IMP)orderWindow, &originalOrder);
        applying = NO;
        if (rc != EW_OK) { stopModule(); configuration = previous; return rc; }
        moduleEnabled = YES;
        notifications = [NSMutableArray array];
        for (NSString *name in @[NSWindowDidUpdateNotification, NSWindowDidBecomeKeyNotification,
                NSWindowDidResignKeyNotification, NSApplicationDidBecomeActiveNotification,
                NSApplicationDidResignActiveNotification]) {
            id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
                usingBlock:^(NSNotification *note) {
                    (void)note;
                    if (pthread_main_np() && moduleEnabled && !applying) applyWindows();
                }];
            [notifications addObject:token];
        }
    } else {
        applying = YES;
        mfReleaseClaims();
        applying = NO;
    }
    rc = applyWindows();
    if (rc != EW_OK) {
        stopModule();
        configuration = previous;
    }
    return rc;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != 1 || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    if (ctx->host_pid != getpid() || ctx->host_uid != getuid() || !ctx->target_bundle_id) return EW_ERR_INVALID_ARG;
    if (strcmp(ctx->target_bundle_id, "com.apple.TextEdit") && strcmp(ctx->target_bundle_id, "com.apple.Preview") &&
        strcmp(ctx->target_bundle_id, "com.macfoundry.ecosystem.batch2-fixture")) return EW_ERR_CAPABILITY_DENIED;
    uint64_t caps = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & caps) != caps) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (initialized) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(ctx->target_bundle_id)])
            return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        initialized = YES;
        configuration = moduleDefaults();
        return EW_OK;
    });
}
int ew_module_enable_v1(const char *json) { return onMain(^int{ return updateConfiguration(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return updateConfiguration(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stopModule(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stopModule();
        if (rc == EW_OK) { initialized = NO; configuration = nil; }
        return rc;
    });
}
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

static int writeJSON(NSDictionary *payload, char *out, size_t cap) {
    if (!out || !cap) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length); out[data.length] = 0;
    return EW_OK;
}
int ew_module_status_v1(char *out, size_t cap) {
    return onMain(^int{
        NSMutableArray *windows = [NSMutableArray array];
        for (NSWindow *window in NSApp.windows) {
            if (!window.visible || [window isKindOfClass:NSPanel.class]) continue;
            NSMutableArray *buttons = [NSMutableArray array];
            for (NSWindowButton kind = NSWindowCloseButton; kind <= NSWindowZoomButton; ++kind) {
                NSButton *button = [window standardWindowButton:kind];
                if (!button) continue;
                NSRect rect = [button convertRect:button.bounds toView:nil];
                [buttons addObject:@{@"kind":@(kind), @"hidden":@(button.hidden),
                    @"rect":@[@(rect.origin.x), @(rect.origin.y), @(rect.size.width), @(rect.size.height)]}];
            }
            NSButton *proxy = [window standardWindowButton:NSWindowDocumentIconButton];
            NSRect proxyRect = proxy ? [proxy convertRect:proxy.bounds toView:nil] : NSZeroRect;
            [windows addObject:@{@"windowNumber":@(window.windowNumber),
                @"toolbarPresent":@(window.toolbar != nil), @"toolbarVisible":@(window.toolbar.visible),
                @"toolbarStyle":@(window.toolbarStyle), @"styleMask":@(window.styleMask),
                @"hasShadow":@(window.hasShadow), @"buttons":buttons,
                @"proxyVisible":@(proxy && !proxy.hidden),
                @"proxyRect":@[@(proxyRect.origin.x), @(proxyRect.origin.y), @(proxyRect.size.width), @(proxyRect.size.height)]}];
        }
        return writeJSON(@{@"state":!initialized ? @"uninitialized" : moduleEnabled ?
            (runtimeError == EW_OK ? @"enabled" : @"error") : @"disabled", @"lastError":@(runtimeError),
            @"activeHooks":@(hookCount), @"configuration":configuration ?: @{}, @"faultCount":@0,
            @"metrics":@{@"trackedObjects":@(mfProperties.count), @"windows":windows,
                @"appActive":@(NSApp.isActive), @"presentationOptions":@(NSApp.presentationOptions)}}, out, cap);
    });
}
int ew_module_probe_v1(const char *challenge, char *out, size_t cap) {
    @autoreleasepool {
        if (!challenge || !*challenge) return EW_ERR_INVALID_ARG;
        NSString *nonce = [NSString stringWithUTF8String:challenge];
        Dl_info info;
        if (!nonce || !dladdr((void *)&ew_module_probe_v1, &info)) return EW_ERR_INVALID_ARG;
#if defined(__arm64e__)
        NSString *arch = @"arm64e";
#else
        NSString *arch = @"arm64";
#endif
        return writeJSON(@{@"protocolVersion":@1, @"sdkAbiVersion":@1, @"moduleId":@MODULE_ID,
            @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"architecture":arch, @"challenge":nonce,
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p",info.dli_fbase]},out,cap);
    }
}
