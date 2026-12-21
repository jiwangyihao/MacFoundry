/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

/* Owned, in-process consumer. Link only the platform libraries, not the plugin. */
#include <ew_module_sdk.h>
#include <dlfcn.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define CHECK(expr) do { \
    if (!(expr)) { fprintf(stderr, "line %d: %s failed\n", __LINE__, #expr); exit(1); } \
} while (0)
#define EXPECT(call, expected) do { \
    int rc = (call); \
    if (rc != (expected)) { \
        fprintf(stderr, "line %d: %s returned %d, expected %d\n", __LINE__, #call, rc, (expected)); \
        exit(1); \
    } \
} while (0)
#define RESOLVE(name) \
    __typeof__(&ew_module_##name##_v1) name = dlsym(image, "ew_module_" #name "_v1"); \
    if (!name) { fprintf(stderr, "missing required symbol: ew_module_" #name "_v1\n"); exit(1); }

static void record(const char *step, __typeof__(&ew_module_status_v1) status,
                   __typeof__(&ew_module_probe_v1) probe, const char *challenge) {
    char state[1024], receipt[4096];
    EXPECT(status(state, sizeof(state)), EW_OK);
    EXPECT(probe(challenge, receipt, sizeof(receipt)), EW_OK);
    printf(",\"%s\":{\"status\":%s,\"probe\":%s}", step, state, receipt);
}

static void check_buffers(__typeof__(&ew_module_status_v1) status,
                          __typeof__(&ew_module_probe_v1) probe, const char *challenge) {
    char full[4096], buf[sizeof(full) + 1];
    EXPECT(status(NULL, sizeof(buf)), EW_ERR_INVALID_ARG);
    EXPECT(probe(NULL, buf, sizeof(buf)), EW_ERR_INVALID_ARG);
    EXPECT(probe("", buf, sizeof(buf)), EW_ERR_INVALID_ARG);
    EXPECT(probe(challenge, NULL, sizeof(buf)), EW_ERR_INVALID_ARG);
    /* Every short capacity, plus an exact fit including the terminator. */
    for (int receipt = 0; receipt <= 1; ++receipt) {
        EXPECT(receipt ? probe(challenge, full, sizeof(full)) : status(full, sizeof(full)), EW_OK);
        size_t needed = strnlen(full, sizeof(full)) + 1;
        CHECK(needed <= sizeof(full));
        for (size_t cap = 0; cap <= needed; ++cap) {
            buf[0] = buf[cap] = '!';
            int expected = !cap ? EW_ERR_INVALID_ARG : cap < needed ? EW_ERR_BUFFER_TOO_SMALL : EW_OK;
            EXPECT(receipt ? probe(challenge, buf, cap) : status(buf, cap), expected);
            CHECK(buf[cap] == '!');
            if (cap && cap < needed) CHECK(buf[0] == '\0');
            if (cap == needed) CHECK(memcmp(buf, full, needed) == 0);
        }
    }
}

struct enable_call {
    __typeof__(&ew_module_enable_v1) enable;
    int result;
};

static void *try_enable(void *arg) {
    struct enable_call *call = arg;
    call->result = call->enable("{}");
    return NULL;
}

static void check_manifest_compatibility(void) {
    struct {
        ew_module_manifest_v1_t manifest;
        uint64_t extension;
    } extended = { .manifest = { .abi_version = EW_MODULE_SDK_ABI_VERSION } };
    ew_module_manifest_v1_t *d = &extended.manifest;
    CHECK(!ew_module_manifest_is_compatible_v1(NULL));
    for (d->struct_size = 0; d->struct_size < sizeof(*d); ++d->struct_size)
        CHECK(!ew_module_manifest_is_compatible_v1(d));
    CHECK(ew_module_manifest_is_compatible_v1(d));
    d->struct_size = sizeof(extended);
    CHECK(ew_module_manifest_is_compatible_v1(d));
    d->abi_version = 0;
    CHECK(!ew_module_manifest_is_compatible_v1(d));
    d->abi_version = EW_MODULE_SDK_ABI_VERSION + 1;
    CHECK(!ew_module_manifest_is_compatible_v1(d));
}

static void cycle(const char *path, const char *challenge, const char *executable, int round) {
    void *image = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (!image) { fprintf(stderr, "dlopen: %s\n", dlerror()); exit(1); }
    RESOLVE(descriptor);
    RESOLVE(init);
    RESOLVE(enable);
    RESOLVE(configure);
    RESOLVE(status);
    RESOLVE(probe);
    RESOLVE(disable);
    RESOLVE(unload);
    RESOLVE(shutdown);

    const ew_module_manifest_v1_t *d = descriptor();
    CHECK(ew_module_manifest_is_compatible_v1(d));
    CHECK(d->module_id && d->module_version && d->author && d->license_spdx && d->target_bundle_id);
    CHECK(d->capabilities == EW_CAP_OBSERVE);
    printf("{\"harnessPid\":%d,\"harnessUid\":%u,\"descriptor\":{\"id\":\"%s\",\"version\":\"%s\","
           "\"author\":\"%s\",\"license\":\"%s\",\"target\":\"%s\",\"capabilities\":%llu,\"abiVersion\":%u}",
           (int)getpid(), (unsigned)getuid(), d->module_id, d->module_version, d->author,
           d->license_spdx, d->target_bundle_id, (unsigned long long)d->capabilities, d->abi_version);
    record("cold", status, probe, challenge);
    EXPECT(enable("{}"), EW_ERR_NOT_INITIALIZED);
    EXPECT(configure("{}"), EW_ERR_NOT_INITIALIZED);
    EXPECT(disable(), EW_OK);
    EXPECT(init(NULL), EW_ERR_INVALID_ARG);
    /* The declared bundle ID is just a context string; PID and UID are our own. */
    ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
                                d->target_bundle_id, executable, EW_CAP_OBSERVE};
#define REJECT(field, value, error) do { \
    ew_host_context_v1_t bad = ctx; bad.field = (value); EXPECT(init(&bad), error); \
} while (0)
    REJECT(abi_version, 99, EW_ERR_ABI_MISMATCH);
    REJECT(struct_size, sizeof(ctx) - 1, EW_ERR_ABI_MISMATCH);
    REJECT(host_pid, 0, EW_ERR_INVALID_ARG);
    REJECT(host_pid, getpid() + 1, EW_ERR_INVALID_ARG);
    REJECT(host_uid, getuid() ^ 1u, EW_ERR_INVALID_ARG);
    REJECT(target_bundle_id, NULL, EW_ERR_INVALID_ARG);
    REJECT(target_bundle_id, "", EW_ERR_INVALID_ARG);
    REJECT(target_bundle_id, "*", EW_ERR_INVALID_ARG);
    REJECT(target_bundle_id, "org.example.other", EW_ERR_INVALID_ARG);
    REJECT(granted_capabilities, EW_CAP_NONE, EW_ERR_CAPABILITY_DENIED);
#undef REJECT
    EXPECT(shutdown(), EW_OK);
    EXPECT(init(&ctx), EW_OK);
    EXPECT(init(&ctx), EW_ERR_ALREADY_INITIALIZED);
    record("bound", status, probe, challenge);
    if (round) EXPECT(enable(NULL), EW_OK);
    EXPECT(shutdown(), EW_OK);
    EXPECT(shutdown(), EW_OK);
    record("shutdown", status, probe, challenge);

    EXPECT(init(&ctx), EW_OK);
    EXPECT(configure(NULL), EW_ERR_INVALID_ARG);
    const char *bad_configs[] = {"", "{", "[]", "{}x", "{} {}", "{\"enabled\":true}"};
    for (size_t i = 0; i < sizeof(bad_configs) / sizeof(*bad_configs); ++i) {
        EXPECT(enable(bad_configs[i]), EW_ERR_INVALID_ARG);
        EXPECT(configure(bad_configs[i]), EW_ERR_INVALID_ARG);
    }
    EXPECT(configure(" \t{ \n }\r"), EW_OK);
    record("ready", status, probe, challenge);
    struct enable_call other = {enable, 0};
    pthread_t thread;
    EXPECT(pthread_create(&thread, NULL, try_enable, &other), 0);
    int first = enable("{ }");
    EXPECT(pthread_join(thread, NULL), 0);
    CHECK((first == EW_OK && other.result == EW_ERR_ALREADY_ENABLED) ||
          (other.result == EW_OK && first == EW_ERR_ALREADY_ENABLED));
    EXPECT(enable(NULL), EW_ERR_ALREADY_ENABLED);
    EXPECT(init(&ctx), EW_ERR_ALREADY_INITIALIZED);
    EXPECT(configure("{}"), EW_OK);
    EXPECT(configure("{\"enabled\":false}"), EW_ERR_INVALID_ARG);
    check_buffers(status, probe, challenge);
    record("enabled", status, probe, challenge);
    EXPECT(disable(), EW_OK);
    EXPECT(disable(), EW_OK);
    record("disabled", status, probe, challenge);
    EXPECT(enable(NULL), EW_OK);
    record("reenabled", status, probe, challenge);
    if (!round) EXPECT(disable(), EW_OK);
    EXPECT(unload(), EW_OK);
    EXPECT(unload(), EW_OK);
    EXPECT(shutdown(), EW_OK);
    EXPECT(configure("{}"), EW_ERR_NOT_INITIALIZED);
    EXPECT(enable(NULL), EW_ERR_NOT_INITIALIZED);
    record("unloaded", status, probe, challenge);

    void *live = dlopen(path, RTLD_NOW | RTLD_NOLOAD);
    CHECK(live);
    EXPECT(dlclose(live), 0);
    int closed = dlclose(image);
    void *resident = dlopen(path, RTLD_NOW | RTLD_NOLOAD);
    printf(",\"dlcloseReturn\":%d,\"stillResident\":%s}\n", closed, resident ? "true" : "false");
    if (resident) dlclose(resident);
    CHECK(closed == 0 && !resident);
}

int main(int argc, char **argv) {
    CHECK(argc == 3);
    check_manifest_compatibility();
    for (int round = 0; round < 2; ++round) cycle(argv[1], argv[2], argv[0], round);
    return 0;
}
