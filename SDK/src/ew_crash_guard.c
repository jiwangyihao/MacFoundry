/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#include <ew_module_sdk.h>

#include <pthread.h>
#include <setjmp.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

static const int kGuardedSignals[] = { SIGSEGV, SIGBUS, SIGILL, SIGTRAP };
#define EW_NUM_GUARDED_SIGNALS ((int)(sizeof(kGuardedSignals) / sizeof(kGuardedSignals[0])))

typedef struct ew_guard_frame {
    sigjmp_buf env;
    volatile sig_atomic_t active;
    volatile sig_atomic_t caught_sig;
    struct ew_guard_frame *prev;
} ew_guard_frame_t;
#define EW_MAX_GUARD_THREADS 32

typedef struct ew_tls_slot {
    uintptr_t tid;
    ew_guard_frame_t *top;
} ew_tls_slot_t;

/* Lock-free per-thread slot table (zero _Thread_local / __DATA,__thread_vars so dyld unmaps on dlclose). */
static ew_tls_slot_t g_tls_slots[EW_MAX_GUARD_THREADS];
static pthread_mutex_t g_guard_lock = PTHREAD_MUTEX_INITIALIZER;
static int g_active_guard_count = 0;
static struct sigaction g_prev_actions[EW_NUM_GUARDED_SIGNALS];
static uint64_t g_fault_count = 0;

static uintptr_t current_tid_key(void) {
    return (uintptr_t)pthread_self();
}

static ew_guard_frame_t *load_current_frame(void) {
    uintptr_t self_id = current_tid_key();
    for (int i = 0; i < EW_MAX_GUARD_THREADS; ++i) {
        if (__atomic_load_n(&g_tls_slots[i].tid, __ATOMIC_ACQUIRE) == self_id) {
            return __atomic_load_n(&g_tls_slots[i].top, __ATOMIC_ACQUIRE);
        }
    }
    return NULL;
}

static int acquire_tls_slot_locked(uintptr_t self_id) {
    int free_idx = -1;
    for (int i = 0; i < EW_MAX_GUARD_THREADS; ++i) {
        uintptr_t t = __atomic_load_n(&g_tls_slots[i].tid, __ATOMIC_ACQUIRE);
        if (t == self_id) return i;
        if (t == 0 && free_idx < 0) free_idx = i;
    }
    if (free_idx >= 0) {
        __atomic_store_n(&g_tls_slots[free_idx].top, NULL, __ATOMIC_RELEASE);
        __atomic_store_n(&g_tls_slots[free_idx].tid, self_id, __ATOMIC_RELEASE);
    }
    return free_idx;
}

static int signal_slot_index(int sig) {
    for (int i = 0; i < EW_NUM_GUARDED_SIGNALS; ++i) {
        if (kGuardedSignals[i] == sig) return i;
    }
    return -1;
}

static void ew_guard_signal_handler(int sig, siginfo_t *info, void *uap) {
    ew_guard_frame_t *frame = load_current_frame();
    if (frame != NULL && frame->active) {
        frame->active = 0;
        frame->caught_sig = sig;
        siglongjmp(frame->env, 1);
    }
    int idx = signal_slot_index(sig);
    if (idx >= 0) {
        struct sigaction prev = g_prev_actions[idx];
        if ((prev.sa_flags & SA_SIGINFO) && prev.sa_sigaction != NULL) {
            prev.sa_sigaction(sig, info, uap);
            return;
        }
        if (prev.sa_handler == SIG_IGN) {
            return;
        }
        if (prev.sa_handler != SIG_DFL && prev.sa_handler != NULL) {
            prev.sa_handler(sig);
            return;
        }
    }
    struct sigaction dfl;
    memset(&dfl, 0, sizeof(dfl));
    dfl.sa_handler = SIG_DFL;
    sigemptyset(&dfl.sa_mask);
    sigaction(sig, &dfl, NULL);
    raise(sig);
}

static void acquire_signal_handlers(void) {
    pthread_mutex_lock(&g_guard_lock);
    if (g_active_guard_count == 0) {
        struct sigaction sa;
        memset(&sa, 0, sizeof(sa));
        sa.sa_sigaction = ew_guard_signal_handler;
        sa.sa_flags = SA_SIGINFO | SA_NODEFER;
        sigemptyset(&sa.sa_mask);
        for (int i = 0; i < EW_NUM_GUARDED_SIGNALS; ++i) {
            memset(&g_prev_actions[i], 0, sizeof(g_prev_actions[i]));
            sigaction(kGuardedSignals[i], &sa, &g_prev_actions[i]);
        }
    }
    g_active_guard_count += 1;
    pthread_mutex_unlock(&g_guard_lock);
}

static void release_signal_handlers(void) {
    pthread_mutex_lock(&g_guard_lock);
    if (g_active_guard_count > 0) {
        g_active_guard_count -= 1;
        if (g_active_guard_count == 0) {
            /* Restore previous handlers before return so dlclose() leaves zero dangling handlers. */
            for (int i = 0; i < EW_NUM_GUARDED_SIGNALS; ++i) {
                sigaction(kGuardedSignals[i], &g_prev_actions[i], NULL);
            }
        }
    }
    pthread_mutex_unlock(&g_guard_lock);
}

int ew_crash_guard_run_v1(ew_guarded_fn_t fn, void *user_ctx, int *out_fault_sig) {
    if (out_fault_sig) *out_fault_sig = 0;
    if (!fn) return EW_ERR_INVALID_ARG;

    uintptr_t self_id = current_tid_key();
    pthread_mutex_lock(&g_guard_lock);
    int slot_idx = acquire_tls_slot_locked(self_id);
    pthread_mutex_unlock(&g_guard_lock);
    if (slot_idx < 0) return EW_ERR_RUNTIME;

    ew_guard_frame_t frame;
    memset(&frame, 0, sizeof(frame));
    frame.prev = __atomic_load_n(&g_tls_slots[slot_idx].top, __ATOMIC_ACQUIRE);
    __atomic_store_n(&g_tls_slots[slot_idx].top, &frame, __ATOMIC_RELEASE);
    acquire_signal_handlers();

    int rc = EW_OK;
    if (sigsetjmp(frame.env, 1) == 0) {
        frame.active = 1;
        rc = fn(user_ctx);
        frame.active = 0;
    } else {
        __atomic_fetch_add(&g_fault_count, 1ULL, __ATOMIC_RELAXED);
        if (out_fault_sig) *out_fault_sig = (int)frame.caught_sig;
        rc = EW_ERR_FAULT_ISOLATED;
    }

    release_signal_handlers();
    __atomic_store_n(&g_tls_slots[slot_idx].top, frame.prev, __ATOMIC_RELEASE);
    if (frame.prev == NULL) {
        pthread_mutex_lock(&g_guard_lock);
        if (__atomic_load_n(&g_tls_slots[slot_idx].top, __ATOMIC_ACQUIRE) == NULL) {
            __atomic_store_n(&g_tls_slots[slot_idx].tid, 0, __ATOMIC_RELEASE);
        }
        pthread_mutex_unlock(&g_guard_lock);
    }
    return rc;
}

uint64_t ew_crash_guard_fault_count_v1(void) {
    return __atomic_load_n(&g_fault_count, __ATOMIC_RELAXED);
}

void ew_crash_guard_reset_fault_count_v1(void) {
    __atomic_store_n(&g_fault_count, 0ULL, __ATOMIC_RELAXED);
}
