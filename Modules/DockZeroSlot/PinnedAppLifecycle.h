/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
#ifndef MACFOUNDRY_PINNED_APP_LIFECYCLE_H
#define MACFOUNDRY_PINNED_APP_LIFECYCLE_H
#include <stdbool.h>
#include <stdint.h>

typedef enum { MF_PIN_UNKNOWN, MF_PIN_INACTIVE, MF_PIN_RUNNING } MF_PinnedState;
typedef struct {
    MF_PinnedState state;
    int32_t pid;
    uint32_t uid;
    uint64_t start_us;
} MF_PinnedIdentity;
typedef enum { MF_PIN_RESTORE_OWNED, MF_PIN_RELEASE_OWNED } MF_PinnedRestore;

static inline MF_PinnedIdentity mf_pin_unknown(uint32_t uid) {
    return (MF_PinnedIdentity){MF_PIN_UNKNOWN, 0, uid, 0};
}
static inline MF_PinnedIdentity mf_pin_inactive(uint32_t uid) {
    return (MF_PinnedIdentity){MF_PIN_INACTIVE, 0, uid, 0};
}
static inline MF_PinnedIdentity mf_pin_running(int32_t pid, uint32_t uid, uint64_t start_us) {
    if (pid <= 0 || start_us == 0) return mf_pin_unknown(uid);
    return (MF_PinnedIdentity){MF_PIN_RUNNING, pid, uid, start_us};
}
static inline bool mf_pin_identity_known(MF_PinnedIdentity identity) {
    return (identity.state == MF_PIN_INACTIVE && identity.pid == 0 && identity.start_us == 0) ||
           (identity.state == MF_PIN_RUNNING && identity.pid > 0 && identity.start_us > 0);
}
static inline bool mf_pin_can_hide(MF_PinnedIdentity identity, bool bundle_url_known) {
    return bundle_url_known && mf_pin_identity_known(identity);
}
static inline MF_PinnedRestore mf_pin_restore(MF_PinnedIdentity saved,
                                              MF_PinnedIdentity current, bool same_bundle_url) {
    if (!same_bundle_url || !mf_pin_identity_known(saved) || !mf_pin_identity_known(current) ||
            saved.uid != current.uid || current.state != MF_PIN_RUNNING) return MF_PIN_RESTORE_OWNED;
    if (saved.state == MF_PIN_INACTIVE || saved.pid != current.pid ||
            saved.start_us != current.start_us) return MF_PIN_RELEASE_OWNED;
    return MF_PIN_RESTORE_OWNED;
}

static inline bool mf_pin_keep_recovery(MF_PinnedRestore decision, bool module_cleanup) {
    return decision == MF_PIN_RELEASE_OWNED && !module_cleanup;
}

#endif
