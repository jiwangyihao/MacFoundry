/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#include <ew_module_sdk.h>

/* Frozen v0.7.0 LP64 layout. Compile as both C11 and C++11, without linking. */
#ifdef __cplusplus
#include <type_traits>
#define SAME(expr, type) (std::is_same<decltype(expr), type>::value)
#define CHECK static_assert
#define ALIGNMENT alignof
#else
#define SAME(expr, type) _Generic(&(expr), type *: 1, default: 0)
#define CHECK _Static_assert
#define ALIGNMENT _Alignof
#endif

#define RECORD(T, bytes, alignment) \
    CHECK(sizeof(T) == (bytes), #T " size"); \
    CHECK(ALIGNMENT(T) == (alignment), #T " alignment")
#define FIELD(T, member, offset, bytes, type) \
    CHECK(offsetof(T, member) == (offset), #T "." #member " offset"); \
    CHECK(sizeof(((T *)0)->member) == (bytes), #T "." #member " width"); \
    CHECK(SAME(((T *)0)->member, type), #T "." #member " type")

RECORD(ew_module_manifest_v1_t, 64, 8);
FIELD(ew_module_manifest_v1_t, abi_version, 0, 4, uint32_t);
FIELD(ew_module_manifest_v1_t, struct_size, 4, 4, uint32_t);
FIELD(ew_module_manifest_v1_t, module_id, 8, 8, const char *);
FIELD(ew_module_manifest_v1_t, module_version, 16, 8, const char *);
FIELD(ew_module_manifest_v1_t, author, 24, 8, const char *);
FIELD(ew_module_manifest_v1_t, license_spdx, 32, 8, const char *);
FIELD(ew_module_manifest_v1_t, target_bundle_id, 40, 8, const char *);
FIELD(ew_module_manifest_v1_t, capabilities, 48, 8, uint64_t);
FIELD(ew_module_manifest_v1_t, description, 56, 8, const char *);

RECORD(ew_host_context_v1_t, 40, 8);
FIELD(ew_host_context_v1_t, abi_version, 0, 4, uint32_t);
FIELD(ew_host_context_v1_t, struct_size, 4, 4, uint32_t);
FIELD(ew_host_context_v1_t, host_pid, 8, 4, int32_t);
FIELD(ew_host_context_v1_t, host_uid, 12, 4, uint32_t);
FIELD(ew_host_context_v1_t, target_bundle_id, 16, 8, const char *);
FIELD(ew_host_context_v1_t, host_executable_path, 24, 8, const char *);
FIELD(ew_host_context_v1_t, granted_capabilities, 32, 8, uint64_t);

RECORD(ew_guarded_fn_t, 8, 8);
typedef int (*guard_signature_t)(void *);
struct guard_type { ew_guarded_fn_t fn; };
CHECK(SAME(((struct guard_type *)0)->fn, guard_signature_t), "ew_guarded_fn_t signature");

#ifdef __APPLE__
#include <ew_hooks.h>

/* Darwin LP64: the registry embeds a 64-byte pthread_mutex_t. */
RECORD(ew_hook_handle_t, 8, 8);
RECORD(ew_hook_kind_t, 4, 4);
RECORD(ew_hook_registry_t, 104, 8);
FIELD(ew_hook_registry_t, lock, 0, 64, pthread_mutex_t);
FIELD(ew_hook_registry_t, entries, 64, 8, struct ew_hook_entry *);
FIELD(ew_hook_registry_t, count, 72, 8, size_t);
FIELD(ew_hook_registry_t, capacity, 80, 8, size_t);
FIELD(ew_hook_registry_t, next_handle, 88, 8, ew_hook_handle_t);
FIELD(ew_hook_registry_t, initialized, 96, 1, bool);
#endif
