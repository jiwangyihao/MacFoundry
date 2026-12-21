/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define _GNU_SOURCE
#include "observer.h"
#include <dlfcn.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif

#define REQUIRE(expr) do { if (!(expr)) { fprintf(stderr, "Failed: %s\n", #expr); return 1; } } while (0)
#define LOAD(name) __typeof__(&ew_module_##name##_v1) name = dlsym(handle, "ew_module_" #name "_v1"); REQUIRE(name)

static int observe(void *handle, const char *exe, const char *config) {
    LOAD(descriptor);
    LOAD(init);
    LOAD(enable);
    LOAD(configure);
    LOAD(status);
    LOAD(probe);
    LOAD(disable);
    LOAD(unload);
    LOAD(shutdown);
    const ew_module_manifest_v1_t *m = descriptor();
    REQUIRE(ew_module_manifest_is_compatible_v1(m) && m->capabilities == EW_CAP_OBSERVE &&
            m->module_id && !strcmp(m->module_id, MODULE_ID) &&
            m->target_bundle_id && !strcmp(m->target_bundle_id, HOST_ID));
    ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
                                HOST_ID, exe, EW_CAP_OBSERVE};
    REQUIRE(init(&ctx) == EW_OK);
    REQUIRE(enable(config) == EW_OK);
    char buf[4096];
    REQUIRE(status(buf, sizeof(buf)) == EW_OK && strstr(buf, "\"enabled\":true") && strstr(buf, config));
    puts(buf);
    int rc = probe("snapshot", buf, sizeof(buf));
#ifdef __APPLE__
    if (rc == EW_ERR_CAPABILITY_DENIED) {
        REQUIRE(!buf[0]);
        puts("Dock observation unavailable: AX not trusted (no prompt)");
    } else {
        REQUIRE(rc == EW_OK && buf[0]);
        puts(buf);
    }
#else
    REQUIRE(rc == EW_ERR_NOT_SUPPORTED && !buf[0]);
    puts("Dock observation unavailable: AX not supported on this platform");
#endif
    REQUIRE(disable() == EW_OK);
    REQUIRE(status(buf, sizeof(buf)) == EW_OK && strstr(buf, "\"enabled\":false"));
    REQUIRE(probe("snapshot", buf, sizeof(buf)) == EW_ERR_NOT_INITIALIZED && !buf[0]);
    REQUIRE(unload() == EW_OK);
    REQUIRE(status(buf, sizeof(buf)) == EW_OK && strstr(buf, "\"initialized\":false"));
    puts("Disabled and unloaded ABI v1 module");
    return 0;
}

int main(int argc, char **argv) {
    const char *config = NULL;
    if (argc == 2) {
        if (!strcmp(argv[1], "A")) config = SELECT_A;
        if (!strcmp(argv[1], "B")) config = SELECT_B;
        if (!strcmp(argv[1], "AB")) config = SELECT_AB;
    }
    if (!config) {
        fprintf(stderr, "Usage: dock-observer A|B|AB\n");
        return 2;
    }
    char exe[PATH_MAX];
#ifdef __APPLE__
    char path[PATH_MAX];
    uint32_t size = sizeof(path);
    REQUIRE(_NSGetExecutablePath(path, &size) == 0 && realpath(path, exe));
#else
    REQUIRE(realpath("/proc/self/exe", exe));
#endif
    char plugin[PATH_MAX];
    int n = snprintf(plugin, sizeof(plugin), "%.*s/DockObserver.bundle", (int)(strrchr(exe, '/') - exe), exe);
    REQUIRE(n > 0 && (size_t)n < sizeof(plugin));
    void *handle = dlopen(plugin, RTLD_NOW | RTLD_LOCAL);
    if (!handle) {
        fprintf(stderr, "%s\n", dlerror());
        return 1;
    }
    int result = observe(handle, exe, config);
    REQUIRE(dlclose(handle) == 0);
    REQUIRE(!dlopen(plugin, RTLD_NOLOAD | RTLD_NOW));
    puts("Verified image unloaded (RTLD_NOLOAD)");
    return result;
}
