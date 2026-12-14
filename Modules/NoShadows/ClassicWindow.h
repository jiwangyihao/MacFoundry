/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

// Included once per dylib. All lifecycle state and AppKit mutations live on the main queue.
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
                    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC, MODULE_DESCRIPTION)

#include "CooperativeHooks.h"
static BOOL initialized;
static BOOL enabled;
static BOOL hide = YES;
// Neither closed windows nor replaced proxy buttons should be kept alive by a module.
static NSMapTable<id, NSNumber *> *saved;
static NSMutableArray *observers;
static int installEffect(void);
static void applyEffect(NSWindow *window);
static void restoreEffect(id item, NSNumber *value);
static void finishRestore(void);
static IMP originalOrder;

static void orderWindow(NSWindow *window, SEL selector, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))originalOrder)(window, selector, mode, relative);
    if (pthread_main_np() && saved) applyEffect(window);
}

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

static int stopEffect(void) {
    if (!saved) return EW_OK;
    int rc = canRevertHooks();
    if (rc != EW_OK) return rc;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    revertHooks();
    NSMapTable *snapshot = saved;
    saved = nil;
    for (id item in snapshot) restoreEffect(item, [snapshot objectForKey:item]);
    finishRestore();
    return rc;
}

static int startEffect(void) {
    if (saved) return EW_OK;
    if (!NSApp) return EW_ERR_NOT_SUPPORTED;
    saved = [NSMapTable mapTableWithKeyOptions:NSPointerFunctionsWeakMemory |
                                              NSPointerFunctionsObjectPointerPersonality
                                 valueOptions:NSPointerFunctionsStrongMemory];
    int rc = installEffect();
    if (rc == EW_OK) rc = hookWindow(@selector(orderWindow:relativeTo:), (IMP)orderWindow, &originalOrder);
    if (rc != EW_OK) {
        stopEffect();
        return rc;
    }
    // AppKit can create the proxy lazily, or rebuild the titlebar after ordering.
    observers = [NSMutableArray array];
    for (NSString *name in @[NSWindowDidUpdateNotification, NSWindowDidBecomeKeyNotification,
                             NSWindowDidChangeOcclusionStateNotification]) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) {
                if (pthread_main_np() && saved && [note.object isKindOfClass:NSWindow.class])
                    applyEffect(note.object);
            }];
        [observers addObject:token];
    }
    for (NSWindow *window in NSApp.windows) applyEffect(window);
    return EW_OK;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx))
        return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, "com.apple.TextEdit") && strcmp(target, "com.apple.Preview") &&
        strcmp(target, "com.macfoundry.ecosystem.fixture") &&
        strcmp(target, "com.macfoundry.ecosystem.batch2-fixture")) return EW_ERR_CAPABILITY_DENIED;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & required) != required) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (initialized) return EW_ERR_ALREADY_INITIALIZED;
        hide = YES;
        initialized = YES;
        return EW_OK;
    });
}

static int configure(const char *json, BOOL activating) {
    if (!initialized) return EW_ERR_NOT_INITIALIZED;
    if (activating && enabled) return EW_ERR_ALREADY_ENABLED;
    BOOL next = hide;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *config = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![config isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        if (config.count) {
            id flag = config[CONFIG_KEY];
            if (config.count != 1 || !flag || CFGetTypeID((__bridge CFTypeRef)flag) != CFBooleanGetTypeID())
                return EW_ERR_INVALID_ARG;
            next = [flag boolValue];
        }
    } else if (!activating) return EW_ERR_INVALID_ARG;
    if (activating || enabled) {
        int rc = next ? startEffect() : stopEffect();
        if (rc != EW_OK) return rc;
        enabled = YES;
    }
    hide = next;
    return EW_OK;
}

int ew_module_enable_v1(const char *config) {
    return onMain(^int{ return configure(config, YES); });
}

int ew_module_configure_v1(const char *config) {
    return onMain(^int{ return configure(config, NO); });
}

int ew_module_disable_v1(void) {
    return onMain(^int{
        int rc = stopEffect();
        if (rc == EW_OK) enabled = NO;
        return rc;
    });
}

int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = ew_module_disable_v1();
        if (rc == EW_OK) initialized = NO;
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
        NSArray<NSWindow *> *windows = NSApp.windows;
        NSMutableArray *observations = [NSMutableArray arrayWithCapacity:windows.count];
        for (NSWindow *window in windows) {
            NSButton *proxy = [window standardWindowButton:NSWindowDocumentIconButton];
            BOOL present = proxy != nil;
            [observations addObject:@{ @"windowNumber":@(window.windowNumber),
                @"hasShadow":@(window.hasShadow), @"titleVisibility":@(window.titleVisibility),
                @"proxyPresent":@(present), @"proxyHidden":proxy ? @(proxy.hidden) : NSNull.null }];
        }
        NSString *state = !initialized ? @"uninitialized" : enabled ? @"enabled" : @"disabled";
        return writeJSON(@{ @"state":state, @"activeHooks":@(hookCount),
                            @"faultCount":@0, @"metrics":@{ @"trackedWindows":@(saved.count),
                                                            CONFIG_KEY:@(hide), @"windows":observations } }, out, cap);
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
        return writeJSON(@{ @"protocolVersion":@1, @"sdkAbiVersion":@1, @"moduleId":@MODULE_ID,
                            @"architecture":arch, @"modulePid":@(getpid()), @"moduleUid":@(getuid()),
                            @"challenge":nonce, @"dliFname":@(info.dli_fname),
                            @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase] }, out, cap);
    }
}
