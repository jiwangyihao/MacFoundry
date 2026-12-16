/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <unistd.h>
#include "CooperativeHooks.h"

#define FIXTURE_ID "com.macfoundry.ecosystem.batch3-fixture"
EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EFFECT_CAP | EW_CAP_CONFIG_IPC, MODULE_NAME)

// One private lifecycle per image. No asynchronous work may outlive stop().
static BOOL initialized, enabled;
static NSDictionary *config;
static NSMutableArray *observers;
static NSDictionary *defaults(void);
static int start(void);
static void applyConfig(NSDictionary *previous);
static void stop(void);
static NSDictionary *metrics(void);

static void observe(NSString *name, id sender, void (^callback)(NSNotification *)) {
    id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:sender queue:nil
        usingBlock:^(NSNotification *note) {
            if (pthread_main_np() && enabled) callback(note);
        }];
    [observers addObject:token];
}

static int mainSync(int (^operation)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return operation(); } }
    __block int rc;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { rc = operation(); } });
    return rc;
}

static int writeJSON(NSDictionary *object, char *out, size_t cap) {
    if (!out || !cap) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:object options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = 0;
    return EW_OK;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & required) != required ||
        (strcmp(target, "com.apple.TextEdit") && strcmp(target, "com.apple.Preview") && strcmp(target, FIXTURE_ID)))
        return EW_ERR_CAPABILITY_DENIED;
    return mainSync(^int{
        if (initialized) return EW_ERR_ALREADY_INITIALIZED;
        if (!NSApp || ![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_NOT_SUPPORTED;
        initialized = YES;
        config = defaults();
        return EW_OK;
    });
}

static int disable(void) {
    if (!enabled) return EW_OK;
    int rc = canRevertHooks();
    if (rc != EW_OK) return rc;
    enabled = NO;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    revertHooks();
    stop();
    return EW_OK;
}

static int configure(const char *json, BOOL activate) {
    if (!initialized) return EW_ERR_NOT_INITIALIZED;
    if (activate && enabled) return EW_ERR_ALREADY_ENABLED;
    if (!activate && (!json || !*json)) return EW_ERR_INVALID_ARG;
    NSDictionary *previous = config;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *changes = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![changes isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in changes) {
            NSNumber *value = changes[key];
            if (!config[key] || ![value isKindOfClass:NSNumber.class]) return EW_ERR_INVALID_ARG;
            BOOL boolean = CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID();
            if ([key isEqualToString:@"opacity"]) {
                double x = value.doubleValue;
                if (boolean || !isfinite(x) || x < 0.2 || x > 1) return EW_ERR_INVALID_ARG;
            } else if ([key isEqualToString:@"windowNumber"]) {
                if (boolean || CFNumberIsFloatType((__bridge CFNumberRef)value) ||
                    value.doubleValue < 0 || value.doubleValue > INT32_MAX) return EW_ERR_INVALID_ARG;
            } else if (!boolean) return EW_ERR_INVALID_ARG;
        }
        NSMutableDictionary *merged = [previous mutableCopy];
        [merged addEntriesFromDictionary:changes];
        config = merged;
    }
    if (activate) {
        observers = [NSMutableArray array];
        enabled = YES;
        int rc = start();
        if (rc != EW_OK) {
            int undo = disable();
            config = previous;
            return undo == EW_OK ? rc : undo;
        }
    } else if (enabled) applyConfig(previous);
    return EW_OK;
}

int ew_module_enable_v1(const char *json) { return mainSync(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return mainSync(^int{ return configure(json, NO); }); }
int ew_module_disable_v1(void) { return mainSync(^int{ return disable(); }); }
int ew_module_unload_v1(void) {
    return mainSync(^int{
        int rc = disable();
        if (rc == EW_OK) { initialized = NO; config = nil; }
        return rc;
    });
}
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

int ew_module_status_v1(char *out, size_t cap) {
    return mainSync(^int{
        NSString *state = !initialized ? @"uninitialized" : enabled ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"activeHooks":@(hookCount), @"faultCount":@0,
                           @"metrics":enabled ? metrics() : @{}}, out, cap);
    });
}

int ew_module_probe_v1(const char *challenge, char *out, size_t cap) {
    @autoreleasepool {
        if (!challenge || !*challenge) return EW_ERR_INVALID_ARG;
        NSString *nonce = @(challenge);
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
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, cap);
    }
}
