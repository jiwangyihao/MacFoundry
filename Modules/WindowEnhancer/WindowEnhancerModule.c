/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

/* Pure-C non-Dock reference plugin built strictly on SDK v1 (zero ObjC class sections).
 * Demonstrates:
 *   1. ObjC method swizzle via ew_hook_objc_swizzle on -[NSWindow setTitle:] with
 *      hot-reconfigurable titlePrefix and 100% original title + IMP restoration.
 *   2. C symbol interpose via ew_hook_c_rebind on getpid (read-only hit counter)
 *      with bit-for-bit GOT slot restoration on disable/unload.
 *   3. Crash isolation via ew_crash_guard_run_v1 catching a controlled SIGSEGV
 *      without crashing the host Cocoa application.
 */
#include <ew_module_sdk.h>
#include <ew_hooks.h>

#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <inttypes.h>
#include <objc/message.h>
#include <objc/runtime.h>
#include <pthread.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

extern void *objc_autoreleasePoolPush(void);
extern void objc_autoreleasePoolPop(void *pool);

EW_DEFINE_MODULE_V1(
    "com.macfoundry.window-enhancer",
    "1.0.0",
    "MacFoundry",
    "MPL-2.0",
    "com.extensionworkbench.ZeroSlotFixture",
    EW_CAP_OBSERVE | EW_CAP_HOOK_READONLY | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "MacFoundry Window Enhancer reference non-Dock Cocoa module on SDK v1"
)

#define MAX_TRACKED_WINDOWS 64
#define MAX_TITLE_BYTES 512
#define MAX_PREFIX_BYTES 64

typedef struct {
    bool in_use;
    uintptr_t win_key;
    char orig_title[MAX_TITLE_BYTES];
} TrackedWindow;

typedef void (*SetTitleImp)(id, SEL, id);
typedef pid_t (*GetPidFn)(void);

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static ew_hook_registry_t g_hooks;
static bool g_hooks_inited = false;
static bool g_initialized = false;
static bool g_enabled = false;
static int32_t g_bound_pid = 0;
static uint32_t g_bound_uid = 0;
static char g_bound_target[256];
static char g_title_prefix[MAX_PREFIX_BYTES] = "[MF] ";
static bool g_enable_c_rebind = true;

static ew_hook_handle_t g_title_hook = EW_HOOK_HANDLE_INVALID;
static ew_hook_handle_t g_c_rebind_hook = EW_HOOK_HANDLE_INVALID;
static SetTitleImp g_orig_set_title = NULL;
static GetPidFn g_orig_getpid = NULL;

static TrackedWindow g_windows[MAX_TRACKED_WINDOWS];
static uint64_t g_title_hook_hits = 0;
static uint64_t g_c_interpose_hits = 0;
static uint64_t g_configure_count = 0;
static uintptr_t g_title_apply_tid = 0;

static inline bool in_title_apply_on_this_thread(void) {
    return __atomic_load_n(&g_title_apply_tid, __ATOMIC_ACQUIRE) == (uintptr_t)pthread_self();
}

static inline void set_title_apply_on_this_thread(bool active) {
    __atomic_store_n(&g_title_apply_tid, active ? (uintptr_t)pthread_self() : (uintptr_t)0, __ATOMIC_RELEASE);
}

static inline id msg_id_0(id obj, const char *sel) {
    return ((id (*)(id, SEL))objc_msgSend)(obj, sel_registerName(sel));
}

static inline unsigned long msg_ulong_0(id obj, const char *sel) {
    return ((unsigned long (*)(id, SEL))objc_msgSend)(obj, sel_registerName(sel));
}

static inline id msg_id_ulong(id obj, const char *sel, unsigned long idx) {
    return ((id (*)(id, SEL, unsigned long))objc_msgSend)(obj, sel_registerName(sel), idx);
}

static inline void msg_void_id(id obj, const char *sel, id arg) {
    ((void (*)(id, SEL, id))objc_msgSend)(obj, sel_registerName(sel), arg);
}

static id make_nsstring(const char *utf8) {
    Class cls = objc_getClass("NSString");
    if (!cls || !utf8) return nil;
    return ((id (*)(id, SEL, const char *))objc_msgSend)((id)cls, sel_registerName("stringWithUTF8String:"), utf8);
}

static const char *nsstring_utf8(id s) {
    if (!s) return "";
    const char *p = ((const char *(*)(id, SEL))objc_msgSend)(s, sel_registerName("UTF8String"));
    return p ? p : "";
}

static void run_on_main_sync(void (^work)(void)) {
    if (pthread_main_np() != 0) {
        void *pool = objc_autoreleasePoolPush();
        work();
        objc_autoreleasePoolPop(pool);
    } else {
        dispatch_sync(dispatch_get_main_queue(), ^{
            void *pool = objc_autoreleasePoolPush();
            work();
            objc_autoreleasePoolPop(pool);
        });
    }
}

static int append_raw(char **cursor, size_t *rem, const char *text) {
    size_t len = strlen(text);
    if (len >= *rem) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(*cursor, text, len);
    *cursor += len;
    *rem -= len;
    **cursor = '\0';
    return EW_OK;
}

static int append_json_str(char **cursor, size_t *rem, const char *text) {
    if (append_raw(cursor, rem, "\"") != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
    const unsigned char *p = (const unsigned char *)(text ? text : "");
    while (*p) {
        unsigned char c = *p++;
        char esc[8];
        if (c == '"') { if (append_raw(cursor, rem, "\\\"") != EW_OK) return EW_ERR_BUFFER_TOO_SMALL; }
        else if (c == '\\') { if (append_raw(cursor, rem, "\\\\") != EW_OK) return EW_ERR_BUFFER_TOO_SMALL; }
        else if (c == '\n') { if (append_raw(cursor, rem, "\\n") != EW_OK) return EW_ERR_BUFFER_TOO_SMALL; }
        else if (c == '\r') { if (append_raw(cursor, rem, "\\r") != EW_OK) return EW_ERR_BUFFER_TOO_SMALL; }
        else if (c == '\t') { if (append_raw(cursor, rem, "\\t") != EW_OK) return EW_ERR_BUFFER_TOO_SMALL; }
        else if (c < 0x20) {
            snprintf(esc, sizeof(esc), "\\u%04x", (unsigned)c);
            if (append_raw(cursor, rem, esc) != EW_OK) return EW_ERR_BUFFER_TOO_SMALL;
        } else {
            if (*rem <= 1) return EW_ERR_BUFFER_TOO_SMALL;
            **cursor = (char)c;
            *cursor += 1;
            *rem -= 1;
            **cursor = '\0';
        }
    }
    return append_raw(cursor, rem, "\"");
}

/* Minimal pure-C JSON string extractor for "titlePrefix". */
static bool extract_json_string_field(const char *json, const char *key, char *out, size_t out_cap) {
    if (!json || !key || !out || out_cap == 0) return false;
    char pattern[96];
    snprintf(pattern, sizeof(pattern), "\"%s\"", key);
    const char *p = strstr(json, pattern);
    if (!p) return false;
    p += strlen(pattern);
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') ++p;
    if (*p != ':') return false;
    ++p;
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') ++p;
    if (*p != '"') return false;
    ++p;
    size_t n = 0;
    while (*p && *p != '"') {
        char ch = *p++;
        if (ch == '\\' && *p) {
            char e = *p++;
            if (e == 'n') ch = '\n';
            else if (e == 'r') ch = '\r';
            else if (e == 't') ch = '\t';
            else ch = e;
        }
        if (n + 1 < out_cap) out[n++] = ch;
    }
    if (*p != '"') return false;
    out[n] = '\0';
    return true;
}

static bool extract_json_bool_field(const char *json, const char *key, bool *out_val) {
    if (!json || !key || !out_val) return false;
    char pattern[96];
    snprintf(pattern, sizeof(pattern), "\"%s\"", key);
    const char *p = strstr(json, pattern);
    if (!p) return false;
    p += strlen(pattern);
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') ++p;
    if (*p != ':') return false;
    ++p;
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') ++p;
    if (strncmp(p, "true", 4) == 0) { *out_val = true; return true; }
    if (strncmp(p, "false", 5) == 0) { *out_val = false; return true; }
    return false;
}

static TrackedWindow *find_tracked_locked(uintptr_t key, bool create_if_missing) {
    int free_idx = -1;
    for (int i = 0; i < MAX_TRACKED_WINDOWS; ++i) {
        if (g_windows[i].in_use && g_windows[i].win_key == key) {
            return &g_windows[i];
        }
        if (!g_windows[i].in_use && free_idx < 0) free_idx = i;
    }
    if (create_if_missing && free_idx >= 0) {
        g_windows[free_idx].in_use = true;
        g_windows[free_idx].win_key = key;
        g_windows[free_idx].orig_title[0] = '\0';
        return &g_windows[free_idx];
    }
    return NULL;
}

static void strip_prefix(const char *src, const char *prefix, char *out, size_t cap) {
    size_t plen = prefix ? strlen(prefix) : 0;
    if (plen > 0 && strncmp(src, prefix, plen) == 0) {
        snprintf(out, cap, "%s", src + plen);
    } else {
        snprintf(out, cap, "%s", src ? src : "");
    }
}

static void ew_nswindow_set_title_swizzle(id self, SEL _cmd, id title_ns) {
    SetTitleImp orig = __atomic_load_n(&g_orig_set_title, __ATOMIC_ACQUIRE);
    if (!orig) return;
    if (in_title_apply_on_this_thread() || !self) {
        orig(self, _cmd, title_ns);
        return;
    }

    char prefix[MAX_PREFIX_BYTES];
    char orig_base[MAX_TITLE_BYTES];
    bool active = false;
    const char *incoming = nsstring_utf8(title_ns);

    pthread_mutex_lock(&g_lock);
    active = g_enabled;
    snprintf(prefix, sizeof(prefix), "%s", g_title_prefix);
    if (active) {
        strip_prefix(incoming, prefix, orig_base, sizeof(orig_base));
        TrackedWindow *tw = find_tracked_locked((uintptr_t)self, true);
        if (tw) {
            snprintf(tw->orig_title, sizeof(tw->orig_title), "%s", orig_base);
        }
    }
    pthread_mutex_unlock(&g_lock);

    if (!active || prefix[0] == '\0') {
        orig(self, _cmd, title_ns);
        return;
    }

    __atomic_fetch_add(&g_title_hook_hits, 1ULL, __ATOMIC_RELAXED);
    char combined[MAX_TITLE_BYTES + MAX_PREFIX_BYTES];
    snprintf(combined, sizeof(combined), "%s%s", prefix, orig_base);
    id prefixed_ns = make_nsstring(combined);
    set_title_apply_on_this_thread(true);
    orig(self, _cmd, prefixed_ns ? prefixed_ns : title_ns);
    set_title_apply_on_this_thread(false);
}

static pid_t ew_interposed_getpid(void) {
    __atomic_fetch_add(&g_c_interpose_hits, 1ULL, __ATOMIC_RELAXED);
    GetPidFn orig = __atomic_load_n(&g_orig_getpid, __ATOMIC_ACQUIRE);
    return orig ? orig() : (pid_t)0;
}

static void refresh_all_windows_titles(bool restore_only, const char *old_prefix_opt) {
    run_on_main_sync(^{
        Class app_cls = objc_getClass("NSApplication");
        if (!app_cls) return;
        id app = msg_id_0((id)app_cls, "sharedApplication");
        if (!app) return;
        id wins = msg_id_0(app, "windows");
        if (!wins) return;
        unsigned long count = msg_ulong_0(wins, "count");
        for (unsigned long i = 0; i < count; ++i) {
            id w = msg_id_ulong(wins, "objectAtIndex:", i);
            if (!w) continue;
            const char *cur_utf8 = nsstring_utf8(msg_id_0(w, "title"));
            char target_title[MAX_TITLE_BYTES + MAX_PREFIX_BYTES];
            bool should_set = false;

            pthread_mutex_lock(&g_lock);
            if (restore_only) {
                TrackedWindow *tw = find_tracked_locked((uintptr_t)w, false);
                if (tw) {
                    snprintf(target_title, sizeof(target_title), "%s", tw->orig_title);
                    should_set = true;
                }
            } else if (g_enabled) {
                TrackedWindow *tw = find_tracked_locked((uintptr_t)w, true);
                if (tw) {
                    if (tw->orig_title[0] == '\0') {
                        char base_t[MAX_TITLE_BYTES];
                        if (old_prefix_opt && old_prefix_opt[0]) {
                            strip_prefix(cur_utf8, old_prefix_opt, base_t, sizeof(base_t));
                        } else {
                            strip_prefix(cur_utf8, g_title_prefix, base_t, sizeof(base_t));
                        }
                        snprintf(tw->orig_title, sizeof(tw->orig_title), "%s", base_t);
                    }
                    snprintf(target_title, sizeof(target_title), "%s%s", g_title_prefix, tw->orig_title);
                    should_set = true;
                }
            }
            pthread_mutex_unlock(&g_lock);

            if (should_set) {
                id ns = make_nsstring(target_title);
                if (ns) {
                    set_title_apply_on_this_thread(true);
                    msg_void_id(w, "setTitle:", ns);
                    set_title_apply_on_this_thread(false);
                }
            }
        }
    });
}

__attribute__((noinline, optnone))
static int controlled_fault_callback(void *ctx) {
    volatile int *bad_ptr = (volatile int *)ctx;
    return *bad_ptr;
}

EW_SDK_EXPORT int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(ew_host_context_v1_t)) {
        return EW_ERR_ABI_MISMATCH;
    }
    if (ctx->host_pid <= 0 || !ctx->target_bundle_id || ctx->target_bundle_id[0] == '\0') {
        return EW_ERR_INVALID_ARG;
    }
    if (strchr(ctx->target_bundle_id, '*') != NULL) {
        return EW_ERR_INVALID_ARG;
    }
    const ew_module_manifest_v1_t *desc = ew_module_descriptor_v1();
    if ((ctx->granted_capabilities & desc->capabilities) != desc->capabilities) {
        return EW_ERR_CAPABILITY_DENIED;
    }
    pthread_mutex_lock(&g_lock);
    if (g_initialized) {
        pthread_mutex_unlock(&g_lock);
        return EW_ERR_ALREADY_INITIALIZED;
    }
    if (!g_hooks_inited) {
        if (ew_hook_registry_init(&g_hooks) != EW_OK) {
            pthread_mutex_unlock(&g_lock);
            return EW_ERR_RUNTIME;
        }
        g_hooks_inited = true;
    }
    memset(g_windows, 0, sizeof(g_windows));
    g_initialized = true;
    g_enabled = false;
    g_bound_pid = ctx->host_pid;
    g_bound_uid = ctx->host_uid;
    snprintf(g_bound_target, sizeof(g_bound_target), "%s", ctx->target_bundle_id);
    snprintf(g_title_prefix, sizeof(g_title_prefix), "%s", "[MF] ");
    g_enable_c_rebind = true;
    __atomic_store_n(&g_title_hook_hits, 0ULL, __ATOMIC_RELAXED);
    __atomic_store_n(&g_c_interpose_hits, 0ULL, __ATOMIC_RELAXED);
    g_configure_count = 0;
    ew_crash_guard_reset_fault_count_v1();
    pthread_mutex_unlock(&g_lock);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_enable_v1(const char *config_json) {
    pthread_mutex_lock(&g_lock);
    if (!g_initialized) {
        pthread_mutex_unlock(&g_lock);
        return EW_ERR_NOT_INITIALIZED;
    }
    if (g_enabled) {
        pthread_mutex_unlock(&g_lock);
        return EW_ERR_ALREADY_ENABLED;
    }
    if (config_json && config_json[0]) {
        char parsed[MAX_PREFIX_BYTES];
        if (extract_json_string_field(config_json, "titlePrefix", parsed, sizeof(parsed))) {
            snprintf(g_title_prefix, sizeof(g_title_prefix), "%s", parsed);
        }
        bool en_c = true;
        if (extract_json_bool_field(config_json, "enableCRebindCounter", &en_c)) {
            g_enable_c_rebind = en_c;
        }
    }
    bool want_c = g_enable_c_rebind;
    pthread_mutex_unlock(&g_lock);

    int rc = ew_hook_objc_swizzle(
        &g_hooks, "NSWindow", "setTitle:", false,
        (IMP)ew_nswindow_set_title_swizzle, (IMP *)&g_orig_set_title, &g_title_hook
    );
    if (rc != EW_OK) return rc;

    if (want_c) {
        int crc = ew_hook_c_rebind(
            &g_hooks, NULL, "getpid",
            (void *)ew_interposed_getpid, (void **)&g_orig_getpid, &g_c_rebind_hook
        );
        if (crc != EW_OK) {
            (void)ew_hooks_revert_all(&g_hooks);
            return crc;
        }
    }

    pthread_mutex_lock(&g_lock);
    g_enabled = true;
    pthread_mutex_unlock(&g_lock);

    refresh_all_windows_titles(false, NULL);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_configure_v1(const char *config_json) {
    if (!config_json || !config_json[0]) return EW_ERR_INVALID_ARG;
    char old_prefix[MAX_PREFIX_BYTES];
    bool was_enabled = false;
    pthread_mutex_lock(&g_lock);
    if (!g_initialized) {
        pthread_mutex_unlock(&g_lock);
        return EW_ERR_NOT_INITIALIZED;
    }
    snprintf(old_prefix, sizeof(old_prefix), "%s", g_title_prefix);
    char parsed[MAX_PREFIX_BYTES];
    if (extract_json_string_field(config_json, "titlePrefix", parsed, sizeof(parsed))) {
        snprintf(g_title_prefix, sizeof(g_title_prefix), "%s", parsed);
    }
    g_configure_count += 1;
    was_enabled = g_enabled;
    pthread_mutex_unlock(&g_lock);

    if (was_enabled) {
        refresh_all_windows_titles(false, old_prefix);
    }
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_disable_v1(void) {
    pthread_mutex_lock(&g_lock);
    bool was_enabled = g_enabled;
    g_enabled = false;
    pthread_mutex_unlock(&g_lock);

    if (g_hooks_inited) {
        (void)ew_hooks_revert_all(&g_hooks);
    }
    g_title_hook = EW_HOOK_HANDLE_INVALID;
    g_c_rebind_hook = EW_HOOK_HANDLE_INVALID;
    __atomic_store_n(&g_orig_set_title, NULL, __ATOMIC_RELEASE);
    __atomic_store_n(&g_orig_getpid, NULL, __ATOMIC_RELEASE);

    if (was_enabled) {
        refresh_all_windows_titles(true, NULL);
    }
    pthread_mutex_lock(&g_lock);
    memset(g_windows, 0, sizeof(g_windows));
    pthread_mutex_unlock(&g_lock);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_status_v1(char *out_buf, size_t out_cap) {
    if (!out_buf || out_cap == 0) return EW_ERR_INVALID_ARG;
    pthread_mutex_lock(&g_lock);
    const char *st = !g_initialized ? "uninitialized" : (g_enabled ? "enabled" : "disabled");
    char prefix[MAX_PREFIX_BYTES];
    snprintf(prefix, sizeof(prefix), "%s", g_title_prefix);
    uint64_t cfg_n = g_configure_count;
    int tracked_n = 0;
    for (int i = 0; i < MAX_TRACKED_WINDOWS; ++i) {
        if (g_windows[i].in_use) tracked_n += 1;
    }
    pthread_mutex_unlock(&g_lock);

    size_t active_hooks = g_hooks_inited ? ew_hook_registry_active_count(&g_hooks) : 0;
    uint64_t faults = ew_crash_guard_fault_count_v1();
    uint64_t title_hits = __atomic_load_n(&g_title_hook_hits, __ATOMIC_RELAXED);
    uint64_t c_hits = __atomic_load_n(&g_c_interpose_hits, __ATOMIC_RELAXED);

    char *cur = out_buf;
    size_t rem = out_cap;
    out_buf[0] = '\0';
    char hdr[384];
    snprintf(
        hdr, sizeof(hdr),
        "{\"state\":\"%s\",\"activeHooks\":%zu,\"faultCount\":%" PRIu64 ","
        "\"metrics\":{\"titleHookHits\":%" PRIu64 ",\"cInterposeHits\":%" PRIu64 ","
        "\"trackedWindows\":%d,\"configureCount\":%" PRIu64 ",\"titlePrefix\":",
        st, active_hooks, faults, title_hits, c_hits, tracked_n, cfg_n
    );
    if (append_raw(&cur, &rem, hdr) != EW_OK ||
        append_json_str(&cur, &rem, prefix) != EW_OK ||
        append_raw(&cur, &rem, "}}") != EW_OK) {
        return EW_ERR_BUFFER_TOO_SMALL;
    }
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_probe_v1(const char *challenge, char *out_buf, size_t out_cap) {
    if (!challenge || !challenge[0] || !out_buf || out_cap == 0) return EW_ERR_INVALID_ARG;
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
    char *cur = out_buf;
    size_t rem = out_cap;
    out_buf[0] = '\0';
    char hdr[384];
    snprintf(
        hdr, sizeof(hdr),
        "{\"protocolVersion\":1,\"sdkAbiVersion\":1,\"moduleId\":\"com.macfoundry.window-enhancer\","
        "\"architecture\":\"%s\",\"modulePid\":%d,\"moduleUid\":%u,\"dliFbase\":\"0x%" PRIxPTR "\",\"challenge\":",
        arch, (int)getpid(), (unsigned)getuid(), (uintptr_t)info.dli_fbase
    );
    if (append_raw(&cur, &rem, hdr) != EW_OK ||
        append_json_str(&cur, &rem, challenge) != EW_OK ||
        append_raw(&cur, &rem, ",\"dliFname\":") != EW_OK ||
        append_json_str(&cur, &rem, info.dli_fname ? info.dli_fname : "") != EW_OK ||
        append_raw(&cur, &rem, "}") != EW_OK) {
        return EW_ERR_BUFFER_TOO_SMALL;
    }
    return EW_OK;
}

EW_SDK_EXPORT int ew_window_enhancer_fault_selftest_v1(char *out_buf, size_t out_cap) {
    if (!out_buf || out_cap == 0) return EW_ERR_INVALID_ARG;
    __block int fault_sig = 0;
    __block int rc = EW_OK;
    /* Run on the host app main thread (outside Frida's JS NativeFunction GumExceptor try-scope)
     * so Darwin delivers POSIX SIGSEGV directly to ew_crash_guard_run_v1's sigaction handler.
     */
    run_on_main_sync(^{
        rc = ew_crash_guard_run_v1(controlled_fault_callback, NULL, &fault_sig);
    });
    uint64_t faults = ew_crash_guard_fault_count_v1();
    int n = snprintf(
        out_buf, out_cap,
        "{\"isolated\":%s,\"returnCode\":%d,\"faultSignal\":%d,\"faultCount\":%" PRIu64 ",\"hostSurvived\":true}",
        (rc == EW_ERR_FAULT_ISOLATED) ? "true" : "false", rc, fault_sig, faults
    );
    if (n < 0 || (size_t)n >= out_cap) return EW_ERR_BUFFER_TOO_SMALL;
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_unload_v1(void) {
    (void)ew_module_disable_v1();
    pthread_mutex_lock(&g_lock);
    if (g_hooks_inited) {
        (void)ew_hook_registry_destroy(&g_hooks);
        g_hooks_inited = false;
    }
    g_initialized = false;
    g_bound_pid = 0;
    g_bound_uid = 0;
    g_bound_target[0] = '\0';
    pthread_mutex_unlock(&g_lock);
    /* Drain any in-flight call frames before dlclose(). */
    usleep(20000);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_shutdown_v1(void) {
    return ew_module_unload_v1();
}
