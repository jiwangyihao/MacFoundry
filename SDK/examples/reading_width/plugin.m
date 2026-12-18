/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import "window.h"
#include <unistd.h>

EW_DEFINE_MODULE_V1(RW_MODULE, "1.0.0", "MacFoundry", "MPL-2.0", RW_HOST, RW_CAPS,
                    "Temporary AX reading width for one explicitly selected TextEdit or Preview document")

// Serialized by the example host on its main thread. No ObjC classes or callbacks
// survive in the host after the bundle is unloaded.
static BOOL initialized;
static NSDictionary *selection;
static id window;
static CGFloat original;

static NSDictionary *json(const char *text) {
    if (!text || !*text) return nil;
    NSData *data = [NSData dataWithBytes:text length:strlen(text)];
    id value = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    return [value isKindOfClass:NSDictionary.class] ? value : nil;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    if (ctx->host_pid != getpid() || ctx->host_uid != getuid() || !ctx->target_bundle_id ||
        strcmp(ctx->target_bundle_id, RW_HOST) != 0) return EW_ERR_INVALID_ARG;
    if ((ctx->granted_capabilities & RW_CAPS) != RW_CAPS) return EW_ERR_CAPABILITY_DENIED;
    if (initialized) return EW_ERR_ALREADY_INITIALIZED;
    initialized = YES;
    return EW_OK;
}

int ew_module_enable_v1(const char *config_json) {
    if (!initialized) return EW_ERR_NOT_INITIALIZED;
    if (window) return EW_ERR_ALREADY_ENABLED;
    NSDictionary *s = json(config_json);
    if (s.count != 5 || !RWValidSelection(s) || ![s[@"baseline"] isKindOfClass:NSArray.class]) return EW_ERR_INVALID_ARG;
    if (!AXIsProcessTrusted()) return EW_ERR_CAPABILITY_DENIED;
    NSArray *baseline;
    id selected = RWSelect(s, &baseline);
    // The independent restorer must have observed the same launch and frame.
    if (!selected || ![baseline isEqual:s[@"baseline"]]) return EW_ERR_NOT_FOUND;
    window = selected;
    selection = s;
    original = [baseline[3] doubleValue];
    if (RWResize(window, selection, [s[@"width"] doubleValue])) return EW_OK;
    // Even a failed AX write can have changed the frame (e.g. AppKit clamping).
    ew_module_disable_v1();
    return EW_ERR_RUNTIME;
}

int ew_module_configure_v1(const char *config_json) {
    if (!initialized || !window) return EW_ERR_NOT_INITIALIZED;
    NSDictionary *update = json(config_json);
    if (update.count != 1 || !RWInteger(update[@"width"], 480, 4096)) return EW_ERR_INVALID_ARG;
    if (RWResize(window, selection, [update[@"width"] doubleValue])) return EW_OK;
    ew_module_disable_v1();
    return EW_ERR_RUNTIME;
}

static int report(NSString *challenge, char *out, size_t cap) {
    if (!out || !cap) return EW_ERR_INVALID_ARG;
    CGRect frame = CGRectZero;
    if (window && !RWFrame(window, &frame)) return EW_ERR_RUNTIME;
    NSMutableDictionary *state = [@{@"sdkAbiVersion": @(EW_MODULE_SDK_ABI_VERSION),
        @"moduleId": @RW_MODULE, @"modulePid": @(getpid()), @"initialized": @(initialized),
        @"enabled": @(window != nil), @"app": selection[@"app"] ?: @"", @"pid": selection[@"pid"] ?: @0,
        @"originalWidth": @(original), @"width": @(frame.size.width)} mutableCopy];
    if (challenge) state[@"challenge"] = challenge;
    NSData *data = [NSJSONSerialization dataWithJSONObject:state options:0 error:nil];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = '\0';
    return EW_OK;
}

int ew_module_status_v1(char *out, size_t cap) { return report(nil, out, cap); }

int ew_module_probe_v1(const char *challenge, char *out, size_t cap) {
    NSString *value = challenge ? [NSString stringWithUTF8String:challenge] : nil;
    return value.length ? report(value, out, cap) : EW_ERR_INVALID_ARG;
}

int ew_module_disable_v1(void) {
    if (!window) return EW_OK;
    if (!RWResize(window, selection, original)) return EW_ERR_RUNTIME;
    window = nil;
    selection = nil;
    original = 0;
    return EW_OK;
}

int ew_module_unload_v1(void) {
    int rc = ew_module_disable_v1();
    if (rc == EW_OK) initialized = NO;
    return rc;
}

int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }
