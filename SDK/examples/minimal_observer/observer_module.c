/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#include <ew_module_sdk.h>

#include <dlfcn.h>
#include <inttypes.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

EW_DEFINE_MODULE_V1(
    "org.extensionworkbench.example.minimal_observer",
    "1.0.0",
    "ExtensionWorkbench",
    "MPL-2.0",
    "com.apple.dock",
    EW_CAP_OBSERVE,
    "Minimal standalone read-only arm64e observer module using EW Module SDK v1"
)

static pthread_mutex_t g_state_lock = PTHREAD_MUTEX_INITIALIZER;
static int g_initialized = 0;
static uint64_t g_init_count = 0;
static uint64_t g_shutdown_count = 0;
static int32_t g_bound_pid = 0;
static uint32_t g_bound_uid = 0;
static char g_bound_target[256];

static int append_raw(char **cursor, size_t *remaining, const char *text) {
    size_t len = strlen(text);
    if (len >= *remaining) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(*cursor, text, len);
    *cursor += len;
    *remaining -= len;
    **cursor = 0;
    return EW_OK;
}

static int append_json_string(char **cursor, size_t *remaining, const char *text) {
    static const char q[2] = {0x22, 0};
    static const char esc_q[3] = {0x5c, 0x22, 0};
    static const char esc_bs[3] = {0x5c, 0x5c, 0};
    static const char esc_b[3] = {0x5c, 0x62, 0};
    static const char esc_f[3] = {0x5c, 0x66, 0};
    static const char esc_n[3] = {0x5c, 0x6e, 0};
    static const char esc_r[3] = {0x5c, 0x72, 0};
    static const char esc_t[3] = {0x5c, 0x74, 0};
    if (append_raw(cursor, remaining, q) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    const unsigned char *p = (const unsigned char *)(text ? text : "");
    while (*p) {
        unsigned char c = *p++;
        char esc[8];
        if (c == 0x22) {
            if (append_raw(cursor, remaining, esc_q) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
        } else if (c == 0x5c) {
            if (append_raw(cursor, remaining, esc_bs) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
        } else if (c == 0x08) {
            if (append_raw(cursor, remaining, esc_b) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
        } else if (c == 0x0c) {
            if (append_raw(cursor, remaining, esc_f) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
        } else if (c == 0x0a) {
            if (append_raw(cursor, remaining, esc_n) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
        } else if (c == 0x0d) {
            if (append_raw(cursor, remaining, esc_r) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
        } else if (c == 0x09) {
            if (append_raw(cursor, remaining, esc_t) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
        } else if (c < 0x20) {
            snprintf(esc, sizeof(esc), "%cu%04x", 0x5c, (unsigned)c);
            if (append_raw(cursor, remaining, esc) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
        } else {
            if (*remaining <= 1) return EW_ERR_BUFFER_TOO_SMALL;
            **cursor = (char)c;
            *cursor += 1;
            *remaining -= 1;
            **cursor = 0;
        }
    }
    return append_raw(cursor, remaining, q);
}

static int append_kv_prefix(char **cursor, size_t *remaining, const char *key, int first) {
    if (!first && append_raw(cursor, remaining, ",") != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_json_string(cursor, remaining, key) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    return append_raw(cursor, remaining, ":");
}

static int append_kv_str(char **cursor, size_t *remaining, const char *key, const char *val, int first) {
    if (append_kv_prefix(cursor, remaining, key, first) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    return append_json_string(cursor, remaining, val);
}

static int append_kv_i64(char **cursor, size_t *remaining, const char *key, int64_t val, int first) {
    char num[32];
    snprintf(num, sizeof(num), "%" PRId64, val);
    if (append_kv_prefix(cursor, remaining, key, first) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    return append_raw(cursor, remaining, num);
}

static int append_kv_u64(char **cursor, size_t *remaining, const char *key, uint64_t val, int first) {
    char num[32];
    snprintf(num, sizeof(num), "%" PRIu64, val);
    if (append_kv_prefix(cursor, remaining, key, first) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    return append_raw(cursor, remaining, num);
}

static int append_kv_bool(char **cursor, size_t *remaining, const char *key, int val, int first) {
    if (append_kv_prefix(cursor, remaining, key, first) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    return append_raw(cursor, remaining, val ? "true" : "false");
}

EW_SDK_EXPORT int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(ew_host_context_v1_t)) {
        return EW_ERR_ABI_MISMATCH;
    }
    if (ctx->host_pid <= 0 || !ctx->target_bundle_id || ctx->target_bundle_id[0] == 0) {
        return EW_ERR_INVALID_ARG;
    }
    if (strchr(ctx->target_bundle_id, 0x2a) != NULL) {
        return EW_ERR_INVALID_ARG;
    }
    const ew_module_manifest_v1_t *desc = ew_module_descriptor_v1();
    if ((ctx->granted_capabilities & desc->capabilities) != desc->capabilities) {
        return EW_ERR_CAPABILITY_DENIED;
    }
    pthread_mutex_lock(&g_state_lock);
    if (g_initialized) {
        pthread_mutex_unlock(&g_state_lock);
        return EW_ERR_ALREADY_INITIALIZED;
    }
    g_initialized = 1;
    g_init_count += 1;
    g_bound_pid = ctx->host_pid;
    g_bound_uid = ctx->host_uid;
    snprintf(g_bound_target, sizeof(g_bound_target), "%s", ctx->target_bundle_id);
    pthread_mutex_unlock(&g_state_lock);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_probe_v1(const char *challenge, char *out_buf, size_t out_cap) {
    if (!challenge || challenge[0] == 0 || !out_buf || out_cap == 0) return EW_ERR_INVALID_ARG;
    Dl_info info;
    memset(&info, 0, sizeof(info));
    if (dladdr((const void *)&ew_module_probe_v1, &info) == 0) return EW_ERR_RUNTIME;

#if defined(__arm64e__)
    const char *arch = "arm64e";
#elif defined(__aarch64__)
    const char *arch = "arm64";
#else
    const char *arch = "unknown";
#endif

    const ew_module_manifest_v1_t *desc = ew_module_descriptor_v1();
    pthread_mutex_lock(&g_state_lock);
    int is_init = g_initialized;
    uint64_t inits = g_init_count;
    uint64_t shutdowns = g_shutdown_count;
    int32_t bound_pid = g_bound_pid;
    char bound_target[256];
    memcpy(bound_target, g_bound_target, sizeof(bound_target));
    pthread_mutex_unlock(&g_state_lock);

    char fbase[32];
    snprintf(fbase, sizeof(fbase), "0x%" PRIxPTR, (uintptr_t)info.dli_fbase);

    char *cursor = out_buf;
    size_t remaining = out_cap;
    out_buf[0] = 0;

    if (append_raw(&cursor, &remaining, "{") != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_i64(&cursor, &remaining, "protocolVersion", 1, 1) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_u64(&cursor, &remaining, "sdkAbiVersion", desc->abi_version, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_u64(&cursor, &remaining, "capabilities", desc->capabilities, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_bool(&cursor, &remaining, "initialized", is_init, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_u64(&cursor, &remaining, "initCount", inits, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_u64(&cursor, &remaining, "shutdownCount", shutdowns, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_i64(&cursor, &remaining, "boundPid", bound_pid, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_i64(&cursor, &remaining, "modulePid", (int64_t)getpid(), 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_u64(&cursor, &remaining, "moduleUid", (uint64_t)getuid(), 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_str(&cursor, &remaining, "architecture", arch, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_str(&cursor, &remaining, "dliFbase", fbase, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_str(&cursor, &remaining, "moduleId", desc->module_id, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_str(&cursor, &remaining, "moduleVersion", desc->module_version, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_str(&cursor, &remaining, "boundTarget", bound_target, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_str(&cursor, &remaining, "challenge", challenge, 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_str(&cursor, &remaining, "dliFname", info.dli_fname ? info.dli_fname : "", 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_kv_str(&cursor, &remaining, "dliSname", info.dli_sname ? info.dli_sname : "", 0) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    if (append_raw(&cursor, &remaining, "}") != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_shutdown_v1(void) {
    pthread_mutex_lock(&g_state_lock);
    if (g_initialized) {
        g_initialized = 0;
        g_shutdown_count += 1;
        g_bound_pid = 0;
        g_bound_uid = 0;
        g_bound_target[0] = 0;
    }
    pthread_mutex_unlock(&g_state_lock);
    return EW_OK;
}
