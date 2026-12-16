/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

// Private to each batch-four image; only the SDK v1 C entry points cross the boundary.
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <objc/runtime.h>
#include <pthread.h>
#include <unistd.h>

#define FIXTURE_ID "com.macfoundry.ecosystem.hosts-fixture"
EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", TARGET_ID,
                    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC, DESCRIPTION)

static BOOL initialized, enabled, configured = YES;
static NSUInteger effects;
static NSString *outcome;
#ifdef HOST_WINDOW_SELECTION
static NSInteger selectedWindowNumber;
#endif
static int startAdapter(void);
static int stopAdapter(void);
static NSUInteger activeHooks(void);

// A UI callback must never be queued behind dlclose. Keep mutations and teardown synchronous.
static int onMain(int (^work)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return work(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = work(); } });
    return result;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_uid != getuid() || ctx->host_pid != getpid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, TARGET_ID) && strcmp(target, FIXTURE_ID)) return EW_ERR_CAPABILITY_DENIED;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & required) != required) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (initialized) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        initialized = YES;
        configured = YES;
#ifdef HOST_WINDOW_SELECTION
        selectedWindowNumber = 0;
#endif
        effects = 0;
        outcome = @"disabled";
        return EW_OK;
    });
}

static int configure(const char *json, BOOL activating) {
    if (!initialized) return EW_ERR_NOT_INITIALIZED;
    if (activating && enabled) return EW_ERR_ALREADY_ENABLED;
    BOOL next = configured;
#ifdef HOST_WINDOW_SELECTION
    NSInteger nextWindowNumber = selectedWindowNumber;
#endif
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *obj = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![obj isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        if (obj.count) {
            id flag = obj[CONFIG_KEY];
#ifdef HOST_WINDOW_SELECTION
            id number = obj[@"windowNumber"];
            if (obj.count != (NSUInteger)(flag != nil) + (NSUInteger)(number != nil)) return EW_ERR_INVALID_ARG;
            if (number) {
                if (![number isKindOfClass:NSNumber.class] ||
                    CFGetTypeID((__bridge CFTypeRef)number) == CFBooleanGetTypeID() ||
                    CFNumberIsFloatType((__bridge CFNumberRef)number) ||
                    [number doubleValue] < 0 || [number doubleValue] > INT32_MAX) return EW_ERR_INVALID_ARG;
                nextWindowNumber = [number integerValue];
            }
            if (flag && CFGetTypeID((__bridge CFTypeRef)flag) != CFBooleanGetTypeID()) return EW_ERR_INVALID_ARG;
            if (flag) next = [flag boolValue];
#else
            if (obj.count != 1 || !flag || CFGetTypeID((__bridge CFTypeRef)flag) != CFBooleanGetTypeID())
                return EW_ERR_INVALID_ARG;
            next = [flag boolValue];
#endif
        }
    } else if (!activating) return EW_ERR_INVALID_ARG;
    if (activating || enabled) {
        BOOL running = enabled && configured;
#ifdef HOST_WINDOW_SELECTION
        if (running && nextWindowNumber != selectedWindowNumber) {
            int rc = stopAdapter();
            if (rc != EW_OK) return rc;
            running = NO;
        }
        selectedWindowNumber = nextWindowNumber;
#endif
        if (next != running) {
            if (next) outcome = @"waiting-for-match";
            int rc = next ? startAdapter() : stopAdapter();
            if (rc != EW_OK) return rc;
        }
        if (!next) outcome = @"paused";
        enabled = YES;
    }
#ifdef HOST_WINDOW_SELECTION
    selectedWindowNumber = nextWindowNumber;
#endif
    configured = next;
    return EW_OK;
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return configure(json, NO); }); }

int ew_module_disable_v1(void) {
    return onMain(^int{
        if (enabled && configured) {
            int rc = stopAdapter();
            if (rc != EW_OK) return rc;
        }
        enabled = NO;
        outcome = @"disabled";
        return EW_OK;
    });
}

int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = ew_module_disable_v1();
        if (rc == EW_OK) { initialized = NO; outcome = nil; }
        return rc;
    });
}
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

static int writeJSON(NSDictionary *obj, char *out, size_t cap) {
    if (!out || !cap) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:obj options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = 0;
    return EW_OK;
}

#ifdef HOST_WINDOW_DIAGNOSTICS
static NSDictionary *windowDiagnostics(NSDictionary *base, size_t capacity);
#endif

int ew_module_status_v1(char *out, size_t cap) {
    return onMain(^int{
        NSString *state = !initialized ? @"uninitialized" : enabled ? @"enabled" : @"disabled";
        NSDictionary *metrics = @{CONFIG_KEY:@(configured), @"effectCount":@(effects),
                                  @"lastOutcome":outcome ?: @"uninitialized",
#ifdef HOST_WINDOW_SELECTION
                                  @"windowNumber":@(selectedWindowNumber),
#endif
        };
#ifdef HOST_WINDOW_DIAGNOSTICS
        if (enabled && configured) metrics = windowDiagnostics(metrics, cap);
#endif
        return writeJSON(@{@"state":state, @"activeHooks":@(activeHooks()), @"faultCount":@0,
                           @"metrics":metrics}, out, cap);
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
                           @"architecture":arch, @"modulePid":@(getpid()), @"moduleUid":@(getuid()),
                           @"challenge":nonce, @"dliFname":@(info.dli_fname),
                           @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, cap);
    }
}
