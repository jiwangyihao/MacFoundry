/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#ifndef EW_SWIFT_BRIDGE_H
#define EW_SWIFT_BRIDGE_H

#include <ew_module_sdk.h>

#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#ifdef __cplusplus
extern "C" {
#endif

static inline int32_t ew_swift_host_pid_v1(void) {
    return (int32_t)getpid();
}

static inline uint32_t ew_swift_host_uid_v1(void) {
    return (uint32_t)getuid();
}

static inline int ew_swift_write_cstr_v1(const char *src, char *dst, size_t cap) {
    if (!src || !dst || cap == 0) return EW_ERR_INVALID_ARG;
    size_t len = strlen(src);
    if (len >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(dst, src, len + 1);
    return EW_OK;
}

static inline int ew_swift_image_info_v1(
    const void *symbol_addr,
    uint64_t *out_fbase,
    char *out_fname,
    size_t fname_cap
) {
    if (!symbol_addr || !out_fbase || !out_fname || fname_cap == 0) return EW_ERR_INVALID_ARG;
    Dl_info info;
    memset(&info, 0, sizeof(info));
    if (dladdr(symbol_addr, &info) == 0) return EW_ERR_RUNTIME;
    *out_fbase = (uint64_t)(uintptr_t)info.dli_fbase;
    const char *fname = info.dli_fname ? info.dli_fname : "";
    return ew_swift_write_cstr_v1(fname, out_fname, fname_cap);
}

#ifdef __cplusplus
}
#endif

#endif /* EW_SWIFT_BRIDGE_H */
