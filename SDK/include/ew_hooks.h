/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#ifndef EW_HOOKS_H
#define EW_HOOKS_H

#include <ew_module_sdk.h>

#include <objc/runtime.h>
#include <pthread.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef uint64_t ew_hook_handle_t;
#define EW_HOOK_HANDLE_INVALID ((ew_hook_handle_t)0)

typedef enum ew_hook_kind {
    EW_HOOK_KIND_OBJC = 1,
    EW_HOOK_KIND_C_REBIND = 2
} ew_hook_kind_t;

struct ew_hook_entry;

typedef struct ew_hook_registry {
    pthread_mutex_t lock;
    struct ew_hook_entry *entries;
    size_t count;
    size_t capacity;
    ew_hook_handle_t next_handle;
    bool initialized;
} ew_hook_registry_t;

/* Initialize / destroy a hook registry. Destroy automatically reverts all active hooks in LIFO order. */
int ew_hook_registry_init(ew_hook_registry_t *reg);
int ew_hook_registry_destroy(ew_hook_registry_t *reg);
size_t ew_hook_registry_active_count(ew_hook_registry_t *reg);

/* Objective-C method swizzle (instance or class method).
 * Uses class_addMethod() when the selector is inherited so superclasses are never mutated.
 * Compatible with arm64 and arm64e PAC via libobjc.
 */
int ew_hook_objc_swizzle(
    ew_hook_registry_t *reg,
    const char *class_name,
    const char *sel_name,
    bool is_class_method,
    IMP replacement_imp,
    IMP *out_orig_imp,
    ew_hook_handle_t *out_handle
);

/* C symbol interpose via Mach-O __DATA/__DATA_CONST/__AUTH/__AUTH_CONST
 * __la_symbol_ptr/__nl_symbol_ptr/__got/__auth_got rebinding with vm_protect restoration
 * and arm64e PAC address-diversified pointer authentication support.
 */
int ew_hook_c_rebind(
    ew_hook_registry_t *reg,
    const char *image_substr_or_null,
    const char *symbol_name,
    void *replacement_fn,
    void **out_orig_fn,
    ew_hook_handle_t *out_handle
);

/* Revert a single tracked hook or revert all tracked hooks in strict LIFO order. */
int ew_hook_revert(ew_hook_registry_t *reg, ew_hook_handle_t handle);
int ew_hooks_revert_all(ew_hook_registry_t *reg);

#ifdef __cplusplus
}
#endif

#endif /* EW_HOOKS_H */
