/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#ifndef EW_MODULE_SDK_H
#define EW_MODULE_SDK_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define EW_MODULE_SDK_ABI_VERSION 1u

/* Capability bitflags declared in ew_module_manifest_v1_t.capabilities. */
#define EW_CAP_NONE          (0ULL)
#define EW_CAP_OBSERVE       (1ULL << 0)
#define EW_CAP_HOOK_READONLY (1ULL << 1)
#define EW_CAP_HOOK_LAYOUT   (1ULL << 2)
#define EW_CAP_HOOK_WINDOW   (1ULL << 3)
#define EW_CAP_CONFIG_IPC    (1ULL << 4)

/* Standard status codes returned by SDK v1 entry points. */
#define EW_OK                       0
#define EW_ERR_INVALID_ARG         -1
#define EW_ERR_BUFFER_TOO_SMALL    -2
#define EW_ERR_RUNTIME             -3
#define EW_ERR_ABI_MISMATCH        -4
#define EW_ERR_ALREADY_INITIALIZED -5
#define EW_ERR_NOT_INITIALIZED     -6
#define EW_ERR_CAPABILITY_DENIED   -7
#define EW_ERR_NOT_FOUND           -8
#define EW_ERR_ALREADY_ENABLED     -9
#define EW_ERR_FAULT_ISOLATED      -10
#define EW_ERR_NOT_SUPPORTED       -11
#if defined(__GNUC__) || defined(__clang__)
#define EW_SDK_EXPORT __attribute__((visibility("default")))
#else
#define EW_SDK_EXPORT
#endif

typedef struct ew_module_manifest_v1 {
    uint32_t abi_version;
    uint32_t struct_size;
    const char *module_id;
    const char *module_version;
    const char *author;
    const char *license_spdx;
    const char *target_bundle_id;
    uint64_t capabilities;
    const char *description;
} ew_module_manifest_v1_t;

/* A v1 producer may append fields. Check the fixed header before reading
 * any metadata; consumers only require the original prefix through description. */
static inline int ew_module_manifest_is_compatible_v1(const ew_module_manifest_v1_t *manifest) {
    return manifest && manifest->abi_version == EW_MODULE_SDK_ABI_VERSION &&
           manifest->struct_size >= offsetof(ew_module_manifest_v1_t, description) +
                                    sizeof(manifest->description);
}

typedef struct ew_host_context_v1 {
    uint32_t abi_version;
    uint32_t struct_size;
    int32_t host_pid;
    uint32_t host_uid;
    const char *target_bundle_id;
    const char *host_executable_path;
    uint64_t granted_capabilities;
} ew_host_context_v1_t;

/* Exported C ABI v1 lifecycle contract for ExtensionWorkbench modules.
 * Modules must avoid ObjC @interface/@implementation class definitions so
 * dlclose() unmaps cleanly (RTLD_NOLOAD == NULL).
 */
EW_SDK_EXPORT const ew_module_manifest_v1_t *ew_module_descriptor_v1(void);
EW_SDK_EXPORT int ew_module_init_v1(const ew_host_context_v1_t *ctx);
EW_SDK_EXPORT int ew_module_enable_v1(const char *config_json);
EW_SDK_EXPORT int ew_module_disable_v1(void);
EW_SDK_EXPORT int ew_module_configure_v1(const char *config_json);
EW_SDK_EXPORT int ew_module_status_v1(char *out_buf, size_t out_cap);
EW_SDK_EXPORT int ew_module_probe_v1(const char *challenge, char *out_buf, size_t out_cap);
EW_SDK_EXPORT int ew_module_unload_v1(void);
EW_SDK_EXPORT int ew_module_shutdown_v1(void);

/* Thread-local crash isolation primitive (SDK/src/ew_crash_guard.c).
 * Catches SIGSEGV/SIGBUS/SIGILL/SIGTRAP during guarded module callbacks and
 * returns EW_ERR_FAULT_ISOLATED without terminating the host process.
 */
typedef int (*ew_guarded_fn_t)(void *user_ctx);
int ew_crash_guard_run_v1(ew_guarded_fn_t fn, void *user_ctx, int *out_fault_sig);
uint64_t ew_crash_guard_fault_count_v1(void);
void ew_crash_guard_reset_fault_count_v1(void);
#define EW_DEFINE_MODULE_V1(MODULE_ID, MODULE_VERSION, AUTHOR, LICENSE_SPDX, TARGET_BUNDLE_ID, CAPABILITIES, DESCRIPTION) \
    static const ew_module_manifest_v1_t ew_module_manifest_v1_instance_ = { \
        EW_MODULE_SDK_ABI_VERSION, \
        (uint32_t)sizeof(ew_module_manifest_v1_t), \
        (MODULE_ID), \
        (MODULE_VERSION), \
        (AUTHOR), \
        (LICENSE_SPDX), \
        (TARGET_BUNDLE_ID), \
        (uint64_t)(CAPABILITIES), \
        (DESCRIPTION) \
    }; \
    EW_SDK_EXPORT const ew_module_manifest_v1_t *ew_module_descriptor_v1(void) { \
        return &ew_module_manifest_v1_instance_; \
    }

#ifdef __cplusplus
}
#endif

#endif /* EW_MODULE_SDK_H */
