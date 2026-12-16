/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

/* Pure-C arm64e DockZeroSlot module refactored onto public EW Module SDK v1
 * (ew_module_sdk.h + ew_hooks.h + ew_crash_guard.c; zero ObjC class sections
 * so dlclose() returns 0 and RTLD_NOLOAD == NULL).
 *
 * All DockBar tile mutations run synchronously on DockAnimationThread via
 * [dockBar accessingLockedEventQueue:] -> [queue addBlock:] + [animationThread wakeup].
 * Preserves legacy ew_dzs_*_v1 RPC exports alongside full SDK v1 lifecycle symbols.
 */
#include <ew_module_sdk.h>
#include <ew_hooks.h>
#include "PinnedAppLifecycle.h"
#include <CoreFoundation/CoreFoundation.h>

#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <errno.h>
#include <inttypes.h>
#include <libproc.h>
#include <mach-o/dyld.h>
#include <objc/message.h>
#include <objc/runtime.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/proc.h>
#include <unistd.h>

extern id objc_retain(id obj);
extern void objc_release(id obj);
extern void *objc_autoreleasePoolPush(void);
extern void objc_autoreleasePoolPop(void *pool);
extern void *_Block_copy(const void *block);
extern void _Block_release(const void *block);

EW_DEFINE_MODULE_V1(
    "com.macfoundry.dock-zero-slot",
    "1.0.0",
    "MacFoundry",
    "MPL-2.0",
    "com.apple.dock",
    EW_CAP_OBSERVE | EW_CAP_HOOK_READONLY | EW_CAP_HOOK_LAYOUT | EW_CAP_CONFIG_IPC,
    "MacFoundry Dock Zero-Slot collapse module built on SDK v1"
)

#define DOCK_PATH "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock"
/* Verified on Apple Dock 2571.1.32.402 (arm64e); always runtime-validated by class name "DockBar". */
#define DOCK_BAR_GLOBAL_OFFSET ((uintptr_t)0x329ba8)
#define MAX_STASHED_TILES 64

typedef struct {
    uint32_t hi;
    uint32_t lo;
} EwPSN;

typedef int32_t (*GetProcessPIDFn)(const EwPSN *, pid_t *);
typedef void (*SetNeedUpdateImp)(id, SEL, BOOL);

typedef struct {
    bool in_use;
    bool pinned;
    id tile;
    char bundle_id[256];
    pid_t pid;
    MF_PinnedIdentity app_identity;
    id app_path;
    EwPSN psn;
    bool has_psn;
    long saved_index;
    id saved_layer;
    id saved_layer_super;
    id saved_indicator;
    id saved_indicator_super;
    id saved_progress;
    id saved_progress_super;
} StashedTile;

static pthread_mutex_t g_sdk_lock = PTHREAD_MUTEX_INITIALIZER;
static ew_hook_registry_t g_hooks;
static bool g_hooks_inited = false;
static bool g_sdk_initialized = false;
static bool g_sdk_enabled = false;
static ew_hook_handle_t g_layout_hook = EW_HOOK_HANDLE_INVALID;
static SetNeedUpdateImp g_orig_set_need_update = NULL;
static uint64_t g_layout_pass_hits = 0;
static uint64_t g_configure_count = 0;
static char g_config_json[1024] = "{\"policyMode\":\"all-non-pinned\",\"hideDebounceMs\":250}";
static bool g_include_pinned = false;

static StashedTile g_stash[MAX_STASHED_TILES];
static int g_hide_ops = 0;
static int g_restore_ops = 0;
static int g_drop_ops = 0;

typedef struct {
    const char *stage;
    uint64_t generation;
    unsigned long candidates;
    bool path_known;
    bool bundle_matched;
    bool executable_matched;
    pid_t pid;
    uint32_t uid;
    uint64_t start_us;
    int bsd_result;
} PinIdentityDiagnostic;
static PinIdentityDiagnostic g_pin_identity = { .stage = "not-sampled" };

static inline id msg_id_0(id obj, const char *sel) {
    return ((id (*)(id, SEL))objc_msgSend)(obj, sel_registerName(sel));
}
static inline BOOL msg_bool_0(id obj, const char *sel) {
    return ((BOOL (*)(id, SEL))objc_msgSend)(obj, sel_registerName(sel));
}
static inline unsigned long msg_ulong_0(id obj, const char *sel) {
    return ((unsigned long (*)(id, SEL))objc_msgSend)(obj, sel_registerName(sel));
}
static inline float msg_float_0(id obj, const char *sel) {
    return ((float (*)(id, SEL))objc_msgSend)(obj, sel_registerName(sel));
}
static inline void msg_void_0(id obj, const char *sel) {
    ((void (*)(id, SEL))objc_msgSend)(obj, sel_registerName(sel));
}
static inline void msg_void_bool(id obj, const char *sel, BOOL v) {
    ((void (*)(id, SEL, BOOL))objc_msgSend)(obj, sel_registerName(sel), v);
}
static inline void msg_void_id(id obj, const char *sel, id a) {
    ((void (*)(id, SEL, id))objc_msgSend)(obj, sel_registerName(sel), a);
}
static inline id msg_id_ulong(id obj, const char *sel, unsigned long idx) {
    return ((id (*)(id, SEL, unsigned long))objc_msgSend)(obj, sel_registerName(sel), idx);
}
static inline unsigned long msg_ulong_id(id obj, const char *sel, id a) {
    return ((unsigned long (*)(id, SEL, id))objc_msgSend)(obj, sel_registerName(sel), a);
}
static inline void msg_void_id_id(id obj, const char *sel, id a, id b) {
    ((void (*)(id, SEL, id, id))objc_msgSend)(obj, sel_registerName(sel), a, b);
}
static inline void msg_void_id_long_id(id obj, const char *sel, id a, long idx, id b) {
    ((void (*)(id, SEL, id, long, id))objc_msgSend)(obj, sel_registerName(sel), a, idx, b);
}

static id make_nsstring(const char *utf8) {
    Class cls = objc_getClass("NSString");
    if (!cls || !utf8) return nil;
    return ((id (*)(id, SEL, const char *))objc_msgSend)((id)cls, sel_registerName("stringWithUTF8String:"), utf8);
}

static const char *nsstring_utf8(id str) {
    if (!str) return NULL;
    return ((const char *(*)(id, SEL))objc_msgSend)(str, sel_registerName("UTF8String"));
}

static ptrdiff_t get_tile_ivar_offset(const char *ivar_name) {
    Class tile_cls = objc_getClass("Tile");
    if (!tile_cls) return -1;
    Ivar iv = class_getInstanceVariable(tile_cls, ivar_name);
    if (!iv) return -1;
    return ivar_getOffset(iv);
}

static id read_ivar_id(id obj, ptrdiff_t offset) {
    if (!obj || offset < 0) return nil;
    return *(id *)((const char *)obj + offset);
}

static uintptr_t find_dock_image_base(void) {
    uint32_t count = _dyld_image_count();
    for (uint32_t i = 0; i < count; ++i) {
        const char *name = _dyld_get_image_name(i);
        if (name && strcmp(name, DOCK_PATH) == 0) {
            return (uintptr_t)_dyld_get_image_header(i);
        }
    }
    return 0;
}

static id find_live_dock_bar(uintptr_t *out_base) {
    uintptr_t base = find_dock_image_base();
    if (out_base) *out_base = base;
    if (!base) return nil;
    id candidate = *(id *)(base + DOCK_BAR_GLOBAL_OFFSET);
    if (!candidate) return nil;
    const char *cname = object_getClassName(candidate);
    if (!cname || strcmp(cname, "DockBar") != 0) return nil;
    return candidate;
}

static void ew_dock_set_need_update_swizzle(id self, SEL _cmd, BOOL flag) {
    __atomic_fetch_add(&g_layout_pass_hits, 1ULL, __ATOMIC_RELAXED);
    SetNeedUpdateImp orig = __atomic_load_n(&g_orig_set_need_update, __ATOMIC_ACQUIRE);
    if (orig) {
        orig(self, _cmd, flag);
    }
}

static bool is_eligible_running_tile(id tile, bool *out_is_pinned) {
    if (out_is_pinned) *out_is_pinned = false;
    if (!tile) return false;
    const char *cname = object_getClassName(tile);
    if (!cname) return false;
    if (strcmp(cname, "DOCKProcessTile") == 0) return true;
    if (strcmp(cname, "DOCKFileTile") == 0) {
        BOOL is_recent = msg_bool_0(tile, "isRecent");
        BOOL acting = msg_bool_0(tile, "actingAsProcess");
        if (!is_recent) {
            if (out_is_pinned) *out_is_pinned = true;
            return __atomic_load_n(&g_include_pinned, __ATOMIC_ACQUIRE);
        }
        return acting ? true : false;
    }
    if (strcmp(cname, "DOCKDesktopTile") == 0 || strcmp(cname, "DOCKFolderTile") == 0 ||
        strcmp(cname, "DOCKTrashTile") == 0 || strcmp(cname, "DOCKSeparatorTile") == 0 ||
        strcmp(cname, "DOCKContinuityTile") == 0) {
        if (out_is_pinned) *out_is_pinned = true;
    }
    return false;
}

static int run_on_dock_animation_thread(id dock_bar, void (^work)(void)) {
    if (!dock_bar || !work) return -1;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    if (!sem) return -1;
    void (^queued_stack)(void) = ^{
        void *pool = objc_autoreleasePoolPush();
        work();
        objc_autoreleasePoolPop(pool);
        dispatch_semaphore_signal(sem);
    };
    void *queued_heap = _Block_copy((const void *)queued_stack);
    if (!queued_heap) {
        dispatch_release(sem);
        return -1;
    }
    void (^enqueue_block)(id) = ^(id queue) {
        if (queue) {
            msg_void_id(queue, "addBlock:", (id)queued_heap);
        }
    };
    msg_void_id(dock_bar, "accessingLockedEventQueue:", (id)enqueue_block);
    _Block_release(queued_heap);
    id anim_thread = msg_id_0(dock_bar, "animationThread");
    if (anim_thread) {
        msg_void_0(anim_thread, "wakeup");
    }
    long waited = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(3 * NSEC_PER_SEC)));
    dispatch_release(sem);
    return waited == 0 ? 0 : -4;
}

static void release_stash_entry(StashedTile *entry) {
    if (!entry || !entry->in_use) return;
    if (entry->saved_layer) { objc_release(entry->saved_layer); entry->saved_layer = nil; }
    if (entry->saved_layer_super) { objc_release(entry->saved_layer_super); entry->saved_layer_super = nil; }
    if (entry->saved_indicator) { objc_release(entry->saved_indicator); entry->saved_indicator = nil; }
    if (entry->saved_indicator_super) { objc_release(entry->saved_indicator_super); entry->saved_indicator_super = nil; }
    if (entry->saved_progress) { objc_release(entry->saved_progress); entry->saved_progress = nil; }
    if (entry->saved_progress_super) { objc_release(entry->saved_progress_super); entry->saved_progress_super = nil; }
    if (entry->app_path) { objc_release(entry->app_path); entry->app_path = nil; }
    if (entry->tile) { objc_release(entry->tile); entry->tile = nil; }
    entry->bundle_id[0] = '\0';
    entry->pid = 0;
    entry->app_identity = mf_pin_unknown((uint32_t)geteuid());
    entry->psn.hi = 0;
    entry->psn.lo = 0;
    entry->has_psn = false;
    entry->pinned = false;
    entry->saved_index = 0;
    entry->in_use = false;
}

static GetProcessPIDFn resolve_get_process_pid(void) {
    static GetProcessPIDFn fn = NULL;
    static bool resolved = false;
    if (!resolved) {
        fn = (GetProcessPIDFn)dlsym(RTLD_DEFAULT, "GetProcessPID");
        resolved = true;
    }
    return fn;
}

static void resolve_tile_pid_psn(id tile, pid_t *out_pid, EwPSN *out_psn, bool *out_has_psn) {
    if (out_pid) *out_pid = 0;
    if (out_psn) { out_psn->hi = 0; out_psn->lo = 0; }
    if (out_has_psn) *out_has_psn = false;
    if (!tile) return;
    Class cls = object_getClass(tile);
    EwPSN psn = {0, 0};
    bool has_psn = false;
    Ivar psn_iv = class_getInstanceVariable(cls, "_psn");
    if (psn_iv) {
        const char *enc = ivar_getTypeEncoding(psn_iv);
        if (enc && strstr(enc, "CPSProcessSerNum") != NULL) {
            memcpy(&psn, (const char *)tile + ivar_getOffset(psn_iv), sizeof(psn));
            if (psn.hi != 0 || psn.lo != 0) has_psn = true;
        }
    }
    if (!has_psn) {
        SEL psn_sel = sel_registerName("psn");
        Method m = class_getInstanceMethod(cls, psn_sel);
        if (m) {
            char *ret = method_copyReturnType(m);
            if (ret) {
                if (strncmp(ret, "^{CPSProcessSerNum", 18) == 0) {
                    const EwPSN *ptr = ((const EwPSN *(*)(id, SEL))objc_msgSend)(tile, psn_sel);
                    if (ptr && (ptr->hi != 0 || ptr->lo != 0)) {
                        psn = *ptr;
                        has_psn = true;
                    }
                }
                free(ret);
            }
        }
    }
    pid_t pid = 0;
    if (has_psn) {
        GetProcessPIDFn get_pid = resolve_get_process_pid();
        if (get_pid) {
            pid_t resolved_pid = 0;
            if (get_pid(&psn, &resolved_pid) == 0 && resolved_pid > 0) pid = resolved_pid;
        }
    }
    if (pid <= 0) {
        SEL pid_sel = sel_registerName("processIdentifier");
        Method m = class_getInstanceMethod(cls, pid_sel);
        if (m) {
            char *ret = method_copyReturnType(m);
            if (ret) {
                if (ret[0] == 'i' || ret[0] == 'I') {
                    int v = ((int (*)(id, SEL))objc_msgSend)(tile, pid_sel);
                    if (v > 0) pid = (pid_t)v;
                }
                free(ret);
            }
        }
    }
    if (out_pid) *out_pid = pid;
    if (out_psn && has_psn) *out_psn = psn;
    if (out_has_psn) *out_has_psn = has_psn;
}

static bool is_stashed_entry_dead(const StashedTile *entry) {
    if (!entry || !entry->in_use || !entry->tile) return true;
    if (entry->pid > 0) {
        errno = 0;
        if (kill(entry->pid, 0) != 0 && errno == ESRCH) return true;
        struct proc_bsdinfo bsd;
        memset(&bsd, 0, sizeof(bsd));
        int rc = proc_pidinfo(entry->pid, PROC_PIDTBSDINFO, 0, &bsd, (int)sizeof(bsd));
        if (rc <= 0) return true;
#ifdef SZOMB
        if (bsd.pbi_status == SZOMB) return true;
#endif
    }
    if (entry->has_psn) {
        GetProcessPIDFn get_pid = resolve_get_process_pid();
        if (get_pid) {
            pid_t cur_pid = 0;
            if (get_pid(&entry->psn, &cur_pid) != 0 || cur_pid <= 0) return true;
            if (entry->pid > 0 && cur_pid != entry->pid) return true;
        }
    }
    const char *cname = object_getClassName(entry->tile);
    if (cname && strcmp(cname, "DOCKFileTile") == 0) {
        if (!msg_bool_0(entry->tile, "actingAsProcess")) return true;
    }
    return false;
}

static int prune_dead_stashed_locked(void) {
    int dropped = 0;
    for (int s = 0; s < MAX_STASHED_TILES; ++s) {
        if (g_stash[s].in_use && is_stashed_entry_dead(&g_stash[s])) {
            if (g_stash[s].pinned) continue;
            release_stash_entry(&g_stash[s]);
            g_drop_ops += 1;
            dropped += 1;
        }
    }
    return dropped;
}

static void detach_tile_layer(id tile, ptrdiff_t offset, id *out_layer, id *out_super) {
    id layer = read_ivar_id(tile, offset);
    if (!layer) return;
    id sup = msg_id_0(layer, "superlayer");
    id next_layer = objc_retain(layer);
    id next_super = sup ? objc_retain(sup) : (*out_super ? objc_retain(*out_super) : nil);
    if (*out_layer) objc_release(*out_layer);
    if (*out_super) objc_release(*out_super);
    *out_layer = next_layer;
    *out_super = next_super;
    if (sup) msg_void_0(layer, "removeFromSuperlayer");
}

static void reattach_tile_layer(id dock_bar, id layer, id saved_super) {
    if (!layer) return;
    if (msg_id_0(layer, "superlayer") != nil) return;
    id target_super = saved_super;
    if (!target_super) {
        id win = msg_id_0(dock_bar, "window");
        if (win) target_super = msg_id_0(win, "layer");
    }
    if (target_super) msg_void_id(target_super, "addSublayer:", layer);
}

static long compute_safe_restore_index(id dock_bar, long preferred_index) {
    id tiles = msg_id_0(dock_bar, "tiles");
    unsigned long count = tiles ? msg_ulong_0(tiles, "count") : 0;
    unsigned long upper = count;
    id cont = msg_id_0(dock_bar, "continuityTile");
    if (cont && tiles) {
        unsigned long idx = msg_ulong_id(tiles, "indexOfObjectIdenticalTo:", cont);
        if (idx < upper) upper = idx;
    }
    id sep = msg_id_0(dock_bar, "separatorTile");
    if (sep && tiles) {
        unsigned long idx = msg_ulong_id(tiles, "indexOfObjectIdenticalTo:", sep);
        if (idx < upper) upper = idx;
    }
    long idx = preferred_index;
    if (idx < 0) idx = 0;
    if ((unsigned long)idx > upper) idx = (long)upper;
    return idx;
}

static id pin_value(id object, const char *key) {
    if (!object || CFGetTypeID((CFTypeRef)object) != CFDictionaryGetTypeID()) return nil;
    return ((id (*)(id, SEL, id))objc_msgSend)(object, sel_registerName("objectForKey:"), make_nsstring(key));
}

static id canonical_app_path(id url) {
    if (!url || !msg_bool_0(url, "isFileURL")) return nil;
    id resolved = msg_id_0(url, "URLByResolvingSymlinksInPath");
    return msg_id_0(msg_id_0(resolved, "path"), "stringByStandardizingPath");
}

static bool app_paths_equal(id a, id b) {
    return a && b && ((BOOL (*)(id, SEL, id))objc_msgSend)(a, sel_registerName("isEqualToString:"), b);
}

static id pinned_app_path(const char *bundle_id) {
    g_pin_identity.stage = "pin-preferences-unavailable";
    CFPropertyListRef preferences = CFPreferencesCopyAppValue(CFSTR("persistent-apps"), CFSTR("com.apple.dock"));
    if (!preferences || CFGetTypeID(preferences) != CFArrayGetTypeID()) {
        if (preferences) CFRelease(preferences);
        return nil;
    }
    g_pin_identity.stage = "pin-bundle-not-found";
    id found = nil;
    bool ambiguous = false;
    unsigned long count = msg_ulong_0((id)preferences, "count");
    for (unsigned long i = 0; i < count; ++i) {
        id data = pin_value(msg_id_ulong((id)preferences, "objectAtIndex:", i), "tile-data");
        id identifier = pin_value(data, "bundle-identifier");
        if (!identifier || CFGetTypeID((CFTypeRef)identifier) != CFStringGetTypeID()) continue;
        const char *bid = nsstring_utf8(identifier);
        if (!bid || strcmp(bid, bundle_id) != 0) continue;
        id text = pin_value(pin_value(data, "file-data"), "_CFURLString");
        if (!text || CFGetTypeID((CFTypeRef)text) != CFStringGetTypeID()) {
            g_pin_identity.stage = "pin-url-invalid";
            ambiguous = true;
            break;
        }
        id url = ((id (*)(id, SEL, id))objc_msgSend)((id)objc_getClass("NSURL"), sel_registerName("URLWithString:"), text);
        id path = canonical_app_path(url);
        if (!path || (found && !app_paths_equal(found, path))) {
            g_pin_identity.stage = path ? "pin-url-ambiguous" : "pin-url-unavailable";
            ambiguous = true;
            break;
        }
        found = path;
        g_pin_identity.stage = "pin-path-known";
    }
    CFRelease(preferences);
    return ambiguous ? nil : found;
}

static MF_PinnedIdentity running_pinned_app(const char *bundle_id, id expected_path, pid_t preferred_pid) {
    uint32_t uid = (uint32_t)geteuid();
    g_pin_identity = (PinIdentityDiagnostic){
        .stage = expected_path ? "app-list" : g_pin_identity.stage,
        .generation = g_pin_identity.generation + 1,
        .path_known = expected_path != nil
    };
    if (!expected_path) return mf_pin_unknown(uid);
    Class app_class = objc_getClass("NSRunningApplication");
    id apps = ((id (*)(id, SEL, id))objc_msgSend)(
        (id)app_class, sel_registerName("runningApplicationsWithBundleIdentifier:"), make_nsstring(bundle_id));
    if (!apps) {
        g_pin_identity.stage = app_class ? "app-list-unavailable" : "appkit-class-unavailable";
        return mf_pin_unknown(uid);
    }
    MF_PinnedIdentity result = mf_pin_inactive(uid);
    bool uncertain = false;
    unsigned long count = msg_ulong_0(apps, "count");
    g_pin_identity.candidates = count;
    for (unsigned long i = 0; i < count; ++i) {
        id app = msg_id_ulong(apps, "objectAtIndex:", i);
        if (msg_bool_0(app, "isTerminated")) continue;
        id path = canonical_app_path(msg_id_0(app, "bundleURL"));
        if (!path) { g_pin_identity.stage = "bundle-url-unavailable"; uncertain = true; continue; }
        if (!app_paths_equal(path, expected_path)) { g_pin_identity.stage = "bundle-url-mismatch"; continue; }
        g_pin_identity.bundle_matched = true;
        pid_t pid = ((pid_t (*)(id, SEL))objc_msgSend)(app, sel_registerName("processIdentifier"));
        g_pin_identity.pid = pid;
        struct proc_bsdinfo bsd;
        int rc = pid > 0 ? proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &bsd, (int)sizeof(bsd)) : 0;
        g_pin_identity.bsd_result = rc;
        if (rc != (int)sizeof(bsd)) { g_pin_identity.stage = "kernel-identity-unavailable"; uncertain = true; continue; }
        g_pin_identity.uid = bsd.pbi_uid;
        g_pin_identity.start_us = (uint64_t)bsd.pbi_start_tvsec * 1000000ULL + bsd.pbi_start_tvusec;
        if (bsd.pbi_uid != uid) { g_pin_identity.stage = "uid-mismatch"; uncertain = true; continue; }
#ifdef SZOMB
        if (bsd.pbi_status == SZOMB) continue;
#endif
        char process_path[PROC_PIDPATHINFO_MAXSIZE];
        if (proc_pidpath(pid, process_path, sizeof(process_path)) <= 0) {
            g_pin_identity.stage = "kernel-executable-unavailable";
            uncertain = true;
            continue;
        }
        id kernel_url = ((id (*)(id, SEL, id))objc_msgSend)(
            (id)objc_getClass("NSURL"), sel_registerName("fileURLWithPath:"), make_nsstring(process_path));
        if (!app_paths_equal(canonical_app_path(kernel_url), canonical_app_path(msg_id_0(app, "executableURL")))) {
            g_pin_identity.stage = "executable-url-mismatch";
            uncertain = true;
            continue;
        }
        g_pin_identity.executable_matched = true;
        uint64_t start = (uint64_t)bsd.pbi_start_tvsec * 1000000ULL + bsd.pbi_start_tvusec;
        MF_PinnedIdentity candidate = mf_pin_running(pid, bsd.pbi_uid, start);
        if (!mf_pin_identity_known(candidate)) { g_pin_identity.stage = "start-unavailable"; uncertain = true; continue; }
        if (pid == preferred_pid) { g_pin_identity.stage = "running"; return candidate; }
        if (result.state == MF_PIN_INACTIVE) result = candidate;
    }
    if (!uncertain) g_pin_identity.stage = result.state == MF_PIN_RUNNING ? "running" : "confirmed-inactive";
    return uncertain ? mf_pin_unknown(uid) : result;
}

static bool restore_stashed_entry_locked(id dock_bar, StashedTile *entry, bool module_cleanup) {
    if (!entry || !entry->in_use || !entry->tile) return false;
    MF_PinnedIdentity current = mf_pin_unknown((uint32_t)geteuid());
    if (entry->pinned) current = running_pinned_app(entry->bundle_id, entry->app_path, entry->app_identity.pid);
    const bool dead = entry->pinned ? current.state != MF_PIN_RUNNING : is_stashed_entry_dead(entry);
    if (dead && !entry->pinned) {
        release_stash_entry(entry);
        g_drop_ops += 1;
        return false;
    }
    MF_PinnedRestore pin_decision = entry->pinned
        ? mf_pin_restore(entry->app_identity, current, entry->app_path != nil) : MF_PIN_RESTORE_OWNED;
    if (entry->pinned && mf_pin_keep_recovery(pin_decision, module_cleanup)) {
        /* A successor's live tile does not take ownership of the persistent pin snapshot. */
        return false;
    }
    if (entry->pinned && pin_decision == MF_PIN_RELEASE_OWNED) {
        release_stash_entry(entry);
        g_restore_ops += 1;
        return true;
    }
    id tiles = msg_id_0(dock_bar, "tiles");
    bool comparable_pin = entry->pinned && mf_pin_identity_known(entry->app_identity) &&
        mf_pin_identity_known(current) && entry->app_identity.uid == current.uid;
    id configured_path = comparable_pin ? pinned_app_path(entry->bundle_id) : nil;
    if (comparable_pin && tiles && app_paths_equal(configured_path, entry->app_path)) {
        unsigned long count = msg_ulong_0(tiles, "count");
        for (unsigned long i = 0; i < count; ++i) {
            id other = msg_id_ulong(tiles, "objectAtIndex:", i);
            bool other_pinned = false;
            (void)is_eligible_running_tile(other, &other_pinned);
            const char *bid = nsstring_utf8(msg_id_0(other, "bundleIdentifier"));
            if (other != entry->tile && other_pinned && bid && strcmp(bid, entry->bundle_id) == 0) {
                release_stash_entry(entry);
                g_restore_ops += 1;
                return true;
            }
        }
    }
    unsigned long existing = tiles ? msg_ulong_id(tiles, "indexOfObjectIdenticalTo:", entry->tile) : (unsigned long)-1;
    if (existing == (unsigned long)0x7fffffffffffffffULL || existing >= (tiles ? msg_ulong_0(tiles, "count") : 0)) {
        long insert_idx = compute_safe_restore_index(dock_bar, entry->saved_index);
        id reason = make_nsstring("DockZeroSlot.restore");
        msg_void_id_long_id(dock_bar, "insertTile:atIndex:forReason:", entry->tile, insert_idx, reason);
    }
    reattach_tile_layer(dock_bar, entry->saved_layer, entry->saved_layer_super);
    if (!dead) {
        reattach_tile_layer(dock_bar, entry->saved_indicator, entry->saved_indicator_super);
        reattach_tile_layer(dock_bar, entry->saved_progress, entry->saved_progress_super);
    }
    msg_void_0(entry->tile, "update");
    msg_void_bool(dock_bar, "setNeedUpdate:", YES);
    release_stash_entry(entry);
    g_restore_ops += 1;
    return true;
}

static int append_raw(char **cursor, size_t *remaining, const char *text) {
    size_t len = strlen(text);
    if (len >= *remaining) return -2;
    memcpy(*cursor, text, len);
    *cursor += len;
    *remaining -= len;
    **cursor = '\0';
    return 0;
}

static int append_json_string(char **cursor, size_t *remaining, const char *text) {
    if (append_raw(cursor, remaining, "\"") != 0) return -2;
    const unsigned char *p = (const unsigned char *)(text ? text : "");
    while (*p) {
        unsigned char c = *p++;
        char esc[7];
        if (c == '"') { if (append_raw(cursor, remaining, "\\\"") != 0) return -2; }
        else if (c == '\\') { if (append_raw(cursor, remaining, "\\\\") != 0) return -2; }
        else if (c == '\b') { if (append_raw(cursor, remaining, "\\b") != 0) return -2; }
        else if (c == '\f') { if (append_raw(cursor, remaining, "\\f") != 0) return -2; }
        else if (c == '\n') { if (append_raw(cursor, remaining, "\\n") != 0) return -2; }
        else if (c == '\r') { if (append_raw(cursor, remaining, "\\r") != 0) return -2; }
        else if (c == '\t') { if (append_raw(cursor, remaining, "\\t") != 0) return -2; }
        else if (c < 0x20) {
            snprintf(esc, sizeof(esc), "\\u%04x", (unsigned)c);
            if (append_raw(cursor, remaining, esc) != 0) return -2;
        } else {
            if (*remaining <= 1) return -2;
            **cursor = (char)c;
            *cursor += 1;
            *remaining -= 1;
            **cursor = '\0';
        }
    }
    return append_raw(cursor, remaining, "\"");
}

static int count_stashed(void) {
    int n = 0;
    for (int i = 0; i < MAX_STASHED_TILES; ++i) {
        if (g_stash[i].in_use) n += 1;
    }
    return n;
}

static bool is_protected_bundle_id(const char *bundle_id) {
    if (!bundle_id || bundle_id[0] == '\0') return true;
    if (strncmp(bundle_id, ":no-bundle:", 11) == 0) return true;
    /* Hard safety floor in C: never hide Finder or Dock itself.
     * Daily-app default exclusions (WeChat, Edge, Tern, Terminal, iTerm2,
     * System Settings, etc.) are enforced by configurable ZeroSlotPolicyStore
     * (protect_defaults=true by default) so owners can customize them freely. */
    static const char *const kProtected[] = {
        "com.apple.finder",
        "com.apple.dock",
    };
    for (size_t i = 0; i < sizeof(kProtected) / sizeof(kProtected[0]); ++i) {
        if (strcmp(bundle_id, kProtected[i]) == 0) return true;
    }
    return false;
}

typedef struct {
    unsigned long tile_count;
    float bar_width;
    float dest_width;
    int stashed_n;
    int pruned_dead;
    int hide_ops;
    int restore_ops;
    int drop_ops;
    char stashed_bundles[MAX_STASHED_TILES][256];
    pid_t stashed_pids[MAX_STASHED_TILES];
    int present_n;
    char present_bundles[MAX_STASHED_TILES][128];
    PinIdentityDiagnostic pin_identity;
    bool pin_class_available;
    bool include_pinned;
} StatusSnapshot;

static int capture_status_snapshot(id dock_bar, StatusSnapshot *snap) {
    memset(snap, 0, sizeof(*snap));
    StatusSnapshot *snap_ptr = snap;
    return run_on_dock_animation_thread(dock_bar, ^{
        snap_ptr->pruned_dead = prune_dead_stashed_locked();
        snap_ptr->pin_identity = g_pin_identity;
        snap_ptr->pin_class_available = objc_getClass("NSRunningApplication") != (Class)0;
        snap_ptr->include_pinned = __atomic_load_n(&g_include_pinned, __ATOMIC_ACQUIRE);
        id tiles = msg_id_0(dock_bar, "tiles");
        unsigned long cnt = tiles ? msg_ulong_0(tiles, "count") : 0;
        snap_ptr->tile_count = cnt;
        snap_ptr->bar_width = msg_float_0(dock_bar, "barWidth");
        snap_ptr->dest_width = msg_float_0(dock_bar, "destinationBarWidth");
        snap_ptr->hide_ops = g_hide_ops;
        snap_ptr->restore_ops = g_restore_ops;
        snap_ptr->drop_ops = g_drop_ops;
        for (int i = 0; i < MAX_STASHED_TILES; ++i) {
            if (!g_stash[i].in_use) continue;
            snprintf(snap_ptr->stashed_bundles[snap_ptr->stashed_n], 256, "%s", g_stash[i].bundle_id);
            snap_ptr->stashed_pids[snap_ptr->stashed_n] = g_stash[i].pid;
            snap_ptr->stashed_n += 1;
        }
        for (unsigned long i = 0; i < cnt && snap_ptr->present_n < MAX_STASHED_TILES; ++i) {
            id tile = msg_id_ulong(tiles, "objectAtIndex:", i);
            const char *bid = nsstring_utf8(msg_id_0(tile, "bundleIdentifier"));
            if (bid && bid[0] != '\0') {
                snprintf(snap_ptr->present_bundles[snap_ptr->present_n], 128, "%s", bid);
                snap_ptr->present_n += 1;
            }
        }
    });
}

static int restore_all_stashed_and_barrier(id dock_bar, int *out_restored, int *out_pruned,
                                           int *out_stashed_after, unsigned long *out_tiles_after,
                                           int *out_hide_ops, int *out_restore_ops, int *out_drop_ops,
                                           bool *out_barrier_ok) {
    __block int restored = 0;
    __block int pruned = 0;
    __block int stashed_after = 0;
    __block int hide_ops_after = 0;
    __block int restore_ops_after = 0;
    __block int drop_ops_after = 0;
    __block unsigned long tiles_after = 0;
    int wait_rc = run_on_dock_animation_thread(dock_bar, ^{
        pruned = prune_dead_stashed_locked();
        int order[MAX_STASHED_TILES];
        int order_n = 0;
        for (int s = 0; s < MAX_STASHED_TILES; ++s) {
            if (g_stash[s].in_use) order[order_n++] = s;
        }
        for (int a = 1; a < order_n; ++a) {
            int key = order[a];
            int b = a - 1;
            while (b >= 0 && g_stash[order[b]].saved_index > g_stash[key].saved_index) {
                order[b + 1] = order[b];
                --b;
            }
            order[b + 1] = key;
        }
        for (int k = 0; k < order_n; ++k) {
            if (restore_stashed_entry_locked(dock_bar, &g_stash[order[k]], true)) {
                restored += 1;
            }
        }
        if (restored > 0) msg_void_bool(dock_bar, "setNeedUpdate:", YES);
        id tiles = msg_id_0(dock_bar, "tiles");
        tiles_after = tiles ? msg_ulong_0(tiles, "count") : 0;
        stashed_after = count_stashed();
        hide_ops_after = g_hide_ops;
        restore_ops_after = g_restore_ops;
        drop_ops_after = g_drop_ops;
    });
    if (wait_rc != 0) return wait_rc;
    int barrier_rc = run_on_dock_animation_thread(dock_bar, ^{
        if (restored > 0) msg_void_0(dock_bar, "forceFloorLayout");
    });
    if (out_restored) *out_restored = restored;
    if (out_pruned) *out_pruned = pruned;
    if (out_stashed_after) *out_stashed_after = stashed_after;
    if (out_tiles_after) *out_tiles_after = tiles_after;
    if (out_hide_ops) *out_hide_ops = hide_ops_after;
    if (out_restore_ops) *out_restore_ops = restore_ops_after;
    if (out_drop_ops) *out_drop_ops = drop_ops_after;
    if (out_barrier_ok) *out_barrier_ok = (barrier_rc == 0);
    return barrier_rc;
}

/* ---------------- Public ExtensionWorkbench SDK v1 Lifecycle ---------------- */

EW_SDK_EXPORT int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(ew_host_context_v1_t)) {
        return EW_ERR_ABI_MISMATCH;
    }
    if (ctx->host_pid <= 0 || !ctx->target_bundle_id || strcmp(ctx->target_bundle_id, "com.apple.dock") != 0) {
        return EW_ERR_INVALID_ARG;
    }
    const ew_module_manifest_v1_t *desc = ew_module_descriptor_v1();
    if ((ctx->granted_capabilities & desc->capabilities) != desc->capabilities) {
        return EW_ERR_CAPABILITY_DENIED;
    }
    pthread_mutex_lock(&g_sdk_lock);
    if (g_sdk_initialized) {
        pthread_mutex_unlock(&g_sdk_lock);
        return EW_ERR_ALREADY_INITIALIZED;
    }
    if (!g_hooks_inited) {
        if (ew_hook_registry_init(&g_hooks) != EW_OK) {
            pthread_mutex_unlock(&g_sdk_lock);
            return EW_ERR_RUNTIME;
        }
        g_hooks_inited = true;
    }
    g_sdk_initialized = true;
    g_sdk_enabled = false;
    __atomic_store_n(&g_layout_pass_hits, 0ULL, __ATOMIC_RELAXED);
    g_configure_count = 0;
    ew_crash_guard_reset_fault_count_v1();
    pthread_mutex_unlock(&g_sdk_lock);
    return EW_OK;
}

static int read_pinned_policy(const char *json, bool *include_pinned) {
    if (!json || !json[0]) return EW_OK;
    void *pool = objc_autoreleasePoolPush();
    id text = make_nsstring(json);
    id data = ((id (*)(id, SEL, unsigned long))objc_msgSend)(text, sel_registerName("dataUsingEncoding:"), 4);
    id dict = ((id (*)(id, SEL, id, unsigned long, id *))objc_msgSend)(
        (id)objc_getClass("NSJSONSerialization"), sel_registerName("JSONObjectWithData:options:error:"), data, 0, NULL);
    BOOL valid = dict && ((BOOL (*)(id, SEL, Class))objc_msgSend)(dict, sel_registerName("isKindOfClass:"), objc_getClass("NSDictionary"));
    int rc = valid ? EW_OK : EW_ERR_INVALID_ARG;
    if (valid) {
        id mode = ((id (*)(id, SEL, id))objc_msgSend)(dict, sel_registerName("objectForKey:"), make_nsstring("policyMode"));
        if (mode) {
            if (!((BOOL (*)(id, SEL, Class))objc_msgSend)(mode, sel_registerName("isKindOfClass:"), objc_getClass("NSString"))) rc = EW_ERR_INVALID_ARG;
            else {
                const char *value = nsstring_utf8(mode);
                if (!strcmp(value, "all-non-pinned")) *include_pinned = false;
                else if (!strcmp(value, "all-running") || !strcmp(value, "scoped")) *include_pinned = true;
                else rc = EW_ERR_INVALID_ARG;
            }
        }
    }
    objc_autoreleasePoolPop(pool);
    return rc;
}

EW_SDK_EXPORT int ew_module_enable_v1(const char *config_json) {
    bool include_pinned = false;
    int config_rc = read_pinned_policy(config_json, &include_pinned);
    if (config_rc != EW_OK) return config_rc;
    pthread_mutex_lock(&g_sdk_lock);
    if (!g_sdk_initialized) {
        pthread_mutex_unlock(&g_sdk_lock);
        return EW_ERR_NOT_INITIALIZED;
    }
    if (g_sdk_enabled) {
        pthread_mutex_unlock(&g_sdk_lock);
        return EW_ERR_ALREADY_ENABLED;
    }
    if (config_json && config_json[0]) {
        snprintf(g_config_json, sizeof(g_config_json), "%s", config_json);
    }
    __atomic_store_n(&g_include_pinned, include_pinned, __ATOMIC_RELEASE);
    pthread_mutex_unlock(&g_sdk_lock);

    /* Install read-only DockBar layout update counter via SDK v1 ew_hook_objc_swizzle when DockBar exists. */
    if (objc_getClass("DockBar") != Nil) {
        int rc = ew_hook_objc_swizzle(
            &g_hooks, "DockBar", "setNeedUpdate:", false,
            (IMP)ew_dock_set_need_update_swizzle, (IMP *)&g_orig_set_need_update, &g_layout_hook
        );
        if (rc != EW_OK) return rc;
    }
    pthread_mutex_lock(&g_sdk_lock);
    g_sdk_enabled = true;
    pthread_mutex_unlock(&g_sdk_lock);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_configure_v1(const char *config_json) {
    if (!config_json || !config_json[0]) return EW_ERR_INVALID_ARG;
    const bool previous_include_pinned = __atomic_load_n(&g_include_pinned, __ATOMIC_ACQUIRE);
    bool include_pinned = previous_include_pinned;
    int config_rc = read_pinned_policy(config_json, &include_pinned);
    if (config_rc != EW_OK) return config_rc;
    pthread_mutex_lock(&g_sdk_lock);
    if (!g_sdk_initialized) {
        pthread_mutex_unlock(&g_sdk_lock);
        return EW_ERR_NOT_INITIALIZED;
    }
    snprintf(g_config_json, sizeof(g_config_json), "%s", config_json);
    __atomic_store_n(&g_include_pinned, include_pinned, __ATOMIC_RELEASE);
    g_configure_count += 1;
    pthread_mutex_unlock(&g_sdk_lock);
    if (previous_include_pinned && !include_pinned) {
        void *pool = objc_autoreleasePoolPush();
        id dock_bar = find_live_dock_bar(NULL);
        int rc = dock_bar ? run_on_dock_animation_thread(dock_bar, ^{
            for (int s = 0; s < MAX_STASHED_TILES; ++s)
                if (g_stash[s].in_use && g_stash[s].pinned) restore_stashed_entry_locked(dock_bar, &g_stash[s], true);
        }) : -5;
        objc_autoreleasePoolPop(pool);
        if (rc != 0) return EW_ERR_RUNTIME;
    }
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_disable_v1(void) {
    pthread_mutex_lock(&g_sdk_lock);
    g_sdk_enabled = false;
    pthread_mutex_unlock(&g_sdk_lock);

    if (g_hooks_inited) {
        (void)ew_hooks_revert_all(&g_hooks);
    }
    g_layout_hook = EW_HOOK_HANDLE_INVALID;
    __atomic_store_n(&g_orig_set_need_update, NULL, __ATOMIC_RELEASE);

    void *pool = objc_autoreleasePoolPush();
    id dock_bar = find_live_dock_bar(NULL);
    if (dock_bar) {
        (void)restore_all_stashed_and_barrier(dock_bar, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL);
    }
    objc_autoreleasePoolPop(pool);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_status_v1(char *out_buf, size_t out_cap) {
    if (!out_buf || out_cap == 0) return EW_ERR_INVALID_ARG;
    pthread_mutex_lock(&g_sdk_lock);
    const char *st = !g_sdk_initialized ? "uninitialized" : (g_sdk_enabled ? "enabled" : "disabled");
    uint64_t cfg_n = g_configure_count;
    pthread_mutex_unlock(&g_sdk_lock);
    size_t active_hooks = g_hooks_inited ? ew_hook_registry_active_count(&g_hooks) : 0;
    uint64_t faults = ew_crash_guard_fault_count_v1();
    uint64_t layout_hits = __atomic_load_n(&g_layout_pass_hits, __ATOMIC_RELAXED);

    void *pool = objc_autoreleasePoolPush();
    id dock_bar = find_live_dock_bar(NULL);
    StatusSnapshot snap;
    memset(&snap, 0, sizeof(snap));
    bool have_dock = false;
    if (dock_bar && capture_status_snapshot(dock_bar, &snap) == 0) {
        have_dock = true;
    }
    char *cur = out_buf;
    size_t rem = out_cap;
    out_buf[0] = '\0';
    char hdr[1024];
    snprintf(
        hdr, sizeof(hdr),
        "{\"state\":\"%s\",\"activeHooks\":%zu,\"faultCount\":%" PRIu64 ","
        "\"metrics\":{\"dockBarFound\":%s,\"tileCount\":%lu,\"barWidth\":%.2f,"
        "\"stashedCount\":%d,\"hideOps\":%d,\"restoreOps\":%d,\"dropOps\":%d,"
        "\"layoutPassHits\":%" PRIu64 ",\"configureCount\":%" PRIu64 ","
        "\"includePinned\":%s,\"pinIdentityClassAvailable\":%s,\"pinIdentityStage\":\"%s\","
        "\"pinCaptureGeneration\":%" PRIu64 ",\"pinAppCandidates\":%lu,\"pinPathKnown\":%s,"
        "\"pinBundleMatched\":%s,\"pinExecutableMatched\":%s,\"pinObservedPid\":%d,"
        "\"pinObservedUid\":%u,\"pinStartUs\":%" PRIu64 ",\"pinBsdResult\":%d}}",
        st, active_hooks, faults, have_dock ? "true" : "false",
        snap.tile_count, snap.bar_width, snap.stashed_n,
        snap.hide_ops, snap.restore_ops, snap.drop_ops, layout_hits, cfg_n,
        snap.include_pinned ? "true" : "false", snap.pin_class_available ? "true" : "false",
        snap.pin_identity.stage ? snap.pin_identity.stage : "not-sampled",
        snap.pin_identity.generation, snap.pin_identity.candidates, snap.pin_identity.path_known ? "true" : "false",
        snap.pin_identity.bundle_matched ? "true" : "false", snap.pin_identity.executable_matched ? "true" : "false",
        (int)snap.pin_identity.pid, snap.pin_identity.uid, snap.pin_identity.start_us, snap.pin_identity.bsd_result
    );
    int rc = append_raw(&cur, &rem, hdr);
    objc_autoreleasePoolPop(pool);
    return rc == 0 ? EW_OK : EW_ERR_BUFFER_TOO_SMALL;
}

EW_SDK_EXPORT int ew_dzs_probe_v1(const char *challenge, char *out_buf, size_t out_cap);

EW_SDK_EXPORT int ew_module_probe_v1(const char *challenge, char *out_buf, size_t out_cap) {
    if (!challenge || !challenge[0] || !out_buf || out_cap == 0) return EW_ERR_INVALID_ARG;
    return ew_dzs_probe_v1(challenge, out_buf, out_cap);
}

EW_SDK_EXPORT int ew_module_unload_v1(void) {
    (void)ew_module_disable_v1();
    pthread_mutex_lock(&g_sdk_lock);
    if (g_hooks_inited) {
        (void)ew_hook_registry_destroy(&g_hooks);
        g_hooks_inited = false;
    }
    g_sdk_initialized = false;
    pthread_mutex_unlock(&g_sdk_lock);
    usleep(50000);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_shutdown_v1(void) {
    return ew_module_unload_v1();
}

/* ---------------- Backward-Compatible DockZeroSlot RPC Exports ---------------- */

EW_SDK_EXPORT int ew_dzs_probe_v1(const char *challenge, char *out_buf, size_t out_cap) {
    if (!challenge || !out_buf || out_cap == 0) return -1;
    void *pool = objc_autoreleasePoolPush();
    Dl_info info;
    memset(&info, 0, sizeof(info));
    if (dladdr((const void *)&ew_dzs_probe_v1, &info) == 0) {
        objc_autoreleasePoolPop(pool);
        return -3;
    }
    uintptr_t dock_base = 0;
    id dock_bar = find_live_dock_bar(&dock_base);
    unsigned long tile_count = 0;
    float bar_width = 0.0f;
    float dest_width = 0.0f;
    if (dock_bar) {
        id tiles = msg_id_0(dock_bar, "tiles");
        tile_count = tiles ? msg_ulong_0(tiles, "count") : 0;
        bar_width = msg_float_0(dock_bar, "barWidth");
        dest_width = msg_float_0(dock_bar, "destinationBarWidth");
    }
    char hdr[448];
    int n = snprintf(
        hdr, sizeof(hdr),
        "{\"protocolVersion\":1,\"sdkAbiVersion\":1,\"moduleId\":\"com.macfoundry.dock-zero-slot\","
        "\"modulePid\":%d,\"moduleUid\":%u,\"architecture\":\"arm64e\","
        "\"dockBarFound\":%s,\"dockImageBase\":\"0x%" PRIxPTR "\",\"dockBarPtr\":\"0x%" PRIxPTR "\","
        "\"tileCount\":%lu,\"barWidth\":%.2f,\"destinationBarWidth\":%.2f,\"stashedCount\":%d,"
        "\"dliFbase\":\"0x%" PRIxPTR "\",\"challenge\":",
        (int)getpid(), (unsigned)getuid(), dock_bar ? "true" : "false",
        dock_base, (uintptr_t)dock_bar, tile_count, bar_width, dest_width, count_stashed(),
        (uintptr_t)info.dli_fbase);
    if (n < 0 || (size_t)n >= sizeof(hdr)) { objc_autoreleasePoolPop(pool); return -2; }
    char *cur = out_buf;
    size_t rem = out_cap;
    out_buf[0] = '\0';
    int rc = 0;
    if (append_raw(&cur, &rem, hdr) != 0 ||
        append_json_string(&cur, &rem, challenge) != 0 ||
        append_raw(&cur, &rem, ",\"dliFname\":") != 0 ||
        append_json_string(&cur, &rem, info.dli_fname ? info.dli_fname : "") != 0 ||
        append_raw(&cur, &rem, "}") != 0) {
        rc = -2;
    }
    objc_autoreleasePoolPop(pool);
    return rc;
}

EW_SDK_EXPORT int ew_dzs_status_v1(char *out_buf, size_t out_cap) {
    if (!out_buf || out_cap == 0) return -1;
    void *pool = objc_autoreleasePoolPush();
    id dock_bar = find_live_dock_bar(NULL);
    if (!dock_bar) { objc_autoreleasePoolPop(pool); return -5; }
    StatusSnapshot snap;
    int wait_rc = capture_status_snapshot(dock_bar, &snap);
    if (wait_rc != 0) { objc_autoreleasePoolPop(pool); return wait_rc; }
    char *cur = out_buf;
    size_t rem = out_cap;
    out_buf[0] = '\0';
    char hdr[384];
    snprintf(hdr, sizeof(hdr),
             "{\"protocolVersion\":1,\"tileCount\":%lu,\"barWidth\":%.2f,\"destinationBarWidth\":%.2f,"
             "\"stashedCount\":%d,\"prunedDead\":%d,\"hideOps\":%d,\"restoreOps\":%d,\"dropOps\":%d,"
             "\"activeHooks\":%zu,\"faultCount\":%" PRIu64 ",\"stashedBundles\":[",
             snap.tile_count, snap.bar_width, snap.dest_width, snap.stashed_n,
             snap.pruned_dead, snap.hide_ops, snap.restore_ops, snap.drop_ops,
             g_hooks_inited ? ew_hook_registry_active_count(&g_hooks) : 0,
             ew_crash_guard_fault_count_v1());
    int rc = append_raw(&cur, &rem, hdr);
    for (int i = 0; i < snap.stashed_n && rc == 0; ++i) {
        if (i > 0) rc = append_raw(&cur, &rem, ",");
        if (rc == 0) rc = append_json_string(&cur, &rem, snap.stashed_bundles[i]);
    }
    if (rc == 0) rc = append_raw(&cur, &rem, "],\"stashedPids\":[");
    for (int i = 0; i < snap.stashed_n && rc == 0; ++i) {
        char pbuf[32];
        snprintf(pbuf, sizeof(pbuf), "%s%d", i > 0 ? "," : "", (int)snap.stashed_pids[i]);
        rc = append_raw(&cur, &rem, pbuf);
    }
    if (rc == 0) rc = append_raw(&cur, &rem, "],\"presentAppBundles\":[");
    for (int i = 0; i < snap.present_n && rc == 0; ++i) {
        if (i > 0) rc = append_raw(&cur, &rem, ",");
        if (rc == 0) rc = append_json_string(&cur, &rem, snap.present_bundles[i]);
    }
    if (rc == 0) rc = append_raw(&cur, &rem, "]}");
    objc_autoreleasePoolPop(pool);
    return rc;
}

EW_SDK_EXPORT int ew_dzs_apply_decision_v1(const char *bundle_id, const char *decision, const char *target_filter,
                                           char *out_buf, size_t out_cap) {
    if (!bundle_id || !decision || !out_buf || out_cap == 0) return -1;
    void *pool = objc_autoreleasePoolPush();
    id dock_bar = find_live_dock_bar(NULL);
    if (!dock_bar) { objc_autoreleasePoolPop(pool); return -5; }
    if (strcmp(decision, "hide") == 0 && is_protected_bundle_id(bundle_id)) {
        snprintf(out_buf, out_cap,
                 "{\"protocolVersion\":1,\"action\":\"skipped_protected\",\"changed\":false,\"affected\":0,\"skippedProtected\":true}");
        objc_autoreleasePoolPop(pool);
        return 0;
    }
    if (target_filter && target_filter[0] != '\0' && strcmp(bundle_id, target_filter) != 0) {
        snprintf(out_buf, out_cap, "{\"protocolVersion\":1,\"action\":\"skipped_out_of_scope\",\"changed\":false}");
        objc_autoreleasePoolPop(pool);
        return 0;
    }
    const bool want_hide = (strcmp(decision, "hide") == 0);
    const ptrdiff_t layer_off = get_tile_ivar_offset("_layer");
    const ptrdiff_t ind_off = get_tile_ivar_offset("_indicatorLayer");
    const ptrdiff_t prog_off = get_tile_ivar_offset("_progressLayer");

    __block const char *action = "noop";
    __block bool changed = false;
    __block int affected = 0;
    __block bool skipped_pinned = false;
    __block bool identity_unavailable = false;
    __block int pruned_dead = 0;
    __block int stashed_after = 0;
    __block int drop_ops_after = 0;
    __block unsigned long tiles_before = 0;
    __block unsigned long tiles_after = 0;
    __block float width_before = 0.0f;
    __block float width_after = 0.0f;

    int wait_rc = run_on_dock_animation_thread(dock_bar, ^{
        pruned_dead = prune_dead_stashed_locked();
        id tiles = msg_id_0(dock_bar, "tiles");
        tiles_before = tiles ? msg_ulong_0(tiles, "count") : 0;
        width_before = msg_float_0(dock_bar, "barWidth");

        if (want_hide) {
            for (unsigned long i = tiles_before; i > 0; --i) {
                id tile = msg_id_ulong(tiles, "objectAtIndex:", i - 1);
                const char *tbid = nsstring_utf8(msg_id_0(tile, "bundleIdentifier"));
                if (!tbid || strcmp(tbid, bundle_id) != 0) continue;
                bool is_pinned = false;
                if (!is_eligible_running_tile(tile, &is_pinned)) {
                    if (is_pinned) {
                        skipped_pinned = true;
                        g_pin_identity = (PinIdentityDiagnostic){ .stage = "pinned-ineligible",
                            .generation = g_pin_identity.generation + 1 };
                    }
                    continue;
                }
                id app_path = nil;
                MF_PinnedIdentity owner = mf_pin_unknown((uint32_t)geteuid());
                if (is_pinned) {
                    app_path = pinned_app_path(bundle_id);
                    owner = running_pinned_app(bundle_id, app_path, 0);
                    if (!mf_pin_can_hide(owner, app_path != nil)) {
                        identity_unavailable = true;
                        continue;
                    }
                }
                bool dup_tile = false;
                StashedTile *existing_stash = NULL;
                for (int s = 0; s < MAX_STASHED_TILES; ++s) {
                    if (g_stash[s].in_use && g_stash[s].tile == tile) {
                        dup_tile = true;
                        existing_stash = &g_stash[s];
                        break;
                    }
                }
                if (!dup_tile) {
                    int slot = -1;
                    for (int s = 0; s < MAX_STASHED_TILES; ++s) {
                        if (!g_stash[s].in_use) { slot = s; break; }
                    }
                    if (slot < 0) { action = "stash_full"; break; }
                    StashedTile *st = &g_stash[slot];
                    memset(st, 0, sizeof(*st));
                    st->in_use = true;
                    st->pinned = is_pinned;
                    st->tile = objc_retain(tile);
                    snprintf(st->bundle_id, sizeof(st->bundle_id), "%s", bundle_id);
                    if (st->pinned) {
                        st->app_identity = owner;
                        st->app_path = objc_retain(app_path);
                        st->pid = owner.pid;
                    } else {
                        resolve_tile_pid_psn(tile, &st->pid, &st->psn, &st->has_psn);
                    }
                    st->saved_index = (long)(i - 1);
                    detach_tile_layer(tile, layer_off, &st->saved_layer, &st->saved_layer_super);
                    detach_tile_layer(tile, ind_off, &st->saved_indicator, &st->saved_indicator_super);
                    detach_tile_layer(tile, prog_off, &st->saved_progress, &st->saved_progress_super);
                } else {
                    if (is_pinned) {
                        id next_path = objc_retain(app_path);
                        if (existing_stash->app_path) objc_release(existing_stash->app_path);
                        existing_stash->app_path = next_path;
                        existing_stash->app_identity = owner;
                        existing_stash->pid = owner.pid;
                    }
                    existing_stash->saved_index = (long)(i - 1);
                    detach_tile_layer(tile, layer_off, &existing_stash->saved_layer, &existing_stash->saved_layer_super);
                    detach_tile_layer(tile, ind_off, &existing_stash->saved_indicator, &existing_stash->saved_indicator_super);
                    detach_tile_layer(tile, prog_off, &existing_stash->saved_progress, &existing_stash->saved_progress_super);
                }
                id reason = make_nsstring("DockZeroSlot.hide");
                msg_void_id_id(dock_bar, "removeTilesIdenticalTo:forReason:", tile, reason);
                msg_void_bool(dock_bar, "setNeedUpdate:", YES);
                g_hide_ops += 1;
                affected += 1;
                changed = true;
                action = "hidden";
            }
            if (!changed) {
                if (identity_unavailable) {
                    action = "identity_unavailable";
                } else if (skipped_pinned) {
                    action = "skipped_pinned";
                } else {
                    for (int s = 0; s < MAX_STASHED_TILES; ++s) {
                        if (g_stash[s].in_use && strcmp(g_stash[s].bundle_id, bundle_id) == 0) {
                            action = "already_hidden";
                            break;
                        }
                    }
                }
            }
        } else {
            for (int s = 0; s < MAX_STASHED_TILES; ++s) {
                if (g_stash[s].in_use && strcmp(g_stash[s].bundle_id, bundle_id) == 0) {
                    if (restore_stashed_entry_locked(dock_bar, &g_stash[s], false)) {
                        affected += 1;
                        changed = true;
                        action = "restored";
                    }
                }
            }
            if (!changed) {
                action = (strcmp(decision, "show") == 0) ? "already_visible" : "fail_safe_no_hide";
            }
        }

        id post_tiles = msg_id_0(dock_bar, "tiles");
        tiles_after = post_tiles ? msg_ulong_0(post_tiles, "count") : 0;
        width_after = msg_float_0(dock_bar, "barWidth");
        stashed_after = count_stashed();
        drop_ops_after = g_drop_ops;
    });
    if (wait_rc != 0) { objc_autoreleasePoolPop(pool); return wait_rc; }

    id anim = msg_id_0(dock_bar, "animationThread");
    if (anim) msg_void_0(anim, "wakeup");

    char *cur = out_buf;
    size_t rem = out_cap;
    out_buf[0] = '\0';
    char buf[448];
    snprintf(buf, sizeof(buf),
             "{\"protocolVersion\":1,\"action\":\"%s\",\"changed\":%s,\"affected\":%d,"
             "\"skippedPinned\":%s,\"prunedDead\":%d,\"dropOps\":%d,"
             "\"tilesBefore\":%lu,\"tilesAfter\":%lu,"
             "\"barWidthBefore\":%.2f,\"barWidthAfter\":%.2f,\"stashedCount\":%d,\"bundleId\":",
             action, changed ? "true" : "false", affected, skipped_pinned ? "true" : "false",
             pruned_dead, drop_ops_after,
             tiles_before, tiles_after, width_before, width_after, stashed_after);
    int rc = 0;
    if (append_raw(&cur, &rem, buf) != 0 ||
        append_json_string(&cur, &rem, bundle_id) != 0 ||
        append_raw(&cur, &rem, ",\"decision\":") != 0 ||
        append_json_string(&cur, &rem, decision) != 0 ||
        append_raw(&cur, &rem, "}") != 0) {
        rc = -2;
    }
    objc_autoreleasePoolPop(pool);
    return rc;
}

EW_SDK_EXPORT int ew_dzs_drop_dead_v1(const char *bundle_id, char *out_buf, size_t out_cap) {
    if (!bundle_id || !out_buf || out_cap == 0) return -1;
    void *pool = objc_autoreleasePoolPush();
    id dock_bar = find_live_dock_bar(NULL);
    if (!dock_bar) { objc_autoreleasePoolPop(pool); return -5; }
    __block int dropped = 0;
    __block int pruned = 0;
    __block int stashed_after = 0;
    __block int drop_ops_after = 0;
    int wait_rc = run_on_dock_animation_thread(dock_bar, ^{
        pruned = prune_dead_stashed_locked();
        dropped = pruned;
        if (bundle_id[0] != '\0' && strcmp(bundle_id, "*") != 0) {
            for (int s = 0; s < MAX_STASHED_TILES; ++s) {
                if (g_stash[s].in_use && strcmp(g_stash[s].bundle_id, bundle_id) == 0) {
                    if (g_stash[s].pinned) continue;
                    release_stash_entry(&g_stash[s]);
                    g_drop_ops += 1;
                    dropped += 1;
                }
            }
        }
        stashed_after = count_stashed();
        drop_ops_after = g_drop_ops;
    });
    if (wait_rc != 0) { objc_autoreleasePoolPop(pool); return wait_rc; }
    snprintf(out_buf, out_cap,
             "{\"protocolVersion\":1,\"dropped\":%d,\"prunedDead\":%d,\"dropOps\":%d,\"stashedCount\":%d}",
             dropped, pruned, drop_ops_after, stashed_after);
    objc_autoreleasePoolPop(pool);
    return 0;
}

EW_SDK_EXPORT int ew_dzs_uninstall_v1(char *out_buf, size_t out_cap) {
    if (!out_buf || out_cap == 0) return -1;
    void *pool = objc_autoreleasePoolPush();
    id dock_bar = find_live_dock_bar(NULL);
    if (!dock_bar) { objc_autoreleasePoolPop(pool); return -5; }
    /* Revert any active SDK v1 hooks first (LIFO). */
    pthread_mutex_lock(&g_sdk_lock);
    g_sdk_enabled = false;
    pthread_mutex_unlock(&g_sdk_lock);
    if (g_hooks_inited) {
        (void)ew_hooks_revert_all(&g_hooks);
    }
    g_layout_hook = EW_HOOK_HANDLE_INVALID;
    __atomic_store_n(&g_orig_set_need_update, NULL, __ATOMIC_RELEASE);

    int restored = 0, pruned = 0, stashed_after = 0, hide_ops_after = 0, restore_ops_after = 0, drop_ops_after = 0;
    unsigned long tiles_after = 0;
    bool barrier_ok = false;
    int rc = restore_all_stashed_and_barrier(
        dock_bar, &restored, &pruned, &stashed_after, &tiles_after,
        &hide_ops_after, &restore_ops_after, &drop_ops_after, &barrier_ok
    );
    pthread_mutex_lock(&g_sdk_lock);
    if (g_hooks_inited) {
        (void)ew_hook_registry_destroy(&g_hooks);
        g_hooks_inited = false;
    }
    g_sdk_initialized = false;
    pthread_mutex_unlock(&g_sdk_lock);
    usleep(50000);
    snprintf(out_buf, out_cap,
             "{\"protocolVersion\":1,\"restoredCount\":%d,\"prunedDead\":%d,\"stashedRemaining\":%d,"
             "\"tileCountAfter\":%lu,\"barrierOk\":%s,\"hideOps\":%d,\"restoreOps\":%d,\"dropOps\":%d}",
             restored, pruned, stashed_after, tiles_after, barrier_ok ? "true" : "false",
             hide_ops_after, restore_ops_after, drop_ops_after);
    objc_autoreleasePoolPop(pool);
    return rc;
}
