/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#include "observer.h"
#include <stdio.h>
#include <string.h>
#include <unistd.h>

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", HOST_ID, EW_CAP_OBSERVE,
                    "Read-only Dock slots for explicitly selected sibling fixtures")

// Serialized by the example host. Only probe takes a fresh snapshot.
static int initialized;
static const char *selection;

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx))
        return EW_ERR_ABI_MISMATCH;
    if (ctx->host_pid != getpid() || ctx->host_uid != getuid() || !ctx->target_bundle_id ||
        strcmp(ctx->target_bundle_id, HOST_ID)) return EW_ERR_INVALID_ARG;
    if (!(ctx->granted_capabilities & EW_CAP_OBSERVE)) return EW_ERR_CAPABILITY_DENIED;
    if (initialized) return EW_ERR_ALREADY_INITIALIZED;
    initialized = 1;
    return EW_OK;
}

int ew_module_enable_v1(const char *config) {
    if (!initialized) return EW_ERR_NOT_INITIALIZED;
    if (selection) return EW_ERR_ALREADY_ENABLED;
    if (!config) return EW_ERR_INVALID_ARG;
    if (!strcmp(config, SELECT_A)) selection = SELECT_A;
    else if (!strcmp(config, SELECT_B)) selection = SELECT_B;
    else if (!strcmp(config, SELECT_AB)) selection = SELECT_AB;
    else return EW_ERR_INVALID_ARG;
    return EW_OK;
}

int ew_module_configure_v1(const char *config) {
    (void)config;
    return selection ? EW_ERR_NOT_SUPPORTED : EW_ERR_NOT_INITIALIZED;
}

int ew_module_status_v1(char *out, size_t cap) {
    if (!out || !cap) return EW_ERR_INVALID_ARG;
    int n = snprintf(out, cap, "{\"initialized\":%s,\"enabled\":%s,\"bundleIds\":%s}",
                     initialized ? "true" : "false", selection ? "true" : "false",
                     selection ? selection : "[]");
    if (n < 0) return EW_ERR_RUNTIME;
    return (size_t)n < cap ? EW_OK : EW_ERR_BUFFER_TOO_SMALL;
}

int ew_module_probe_v1(const char *challenge, char *out, size_t cap) {
    if (!out || !cap || !challenge || strcmp(challenge, "snapshot")) return EW_ERR_INVALID_ARG;
    out[0] = '\0';
    if (!selection) return EW_ERR_NOT_INITIALIZED;
#ifdef __APPLE__
    return dock_snapshot(selection, out, cap);
#else
    return EW_ERR_NOT_SUPPORTED;
#endif
}

int ew_module_disable_v1(void) {
    selection = NULL;
    return EW_OK;
}

int ew_module_unload_v1(void) {
    initialized = 0;
    return ew_module_disable_v1();
}

int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }
