/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import "window.h"
#include <CommonCrypto/CommonDigest.h>
#include <dlfcn.h>
#include <mach-o/dyld.h>
#include <poll.h>
#include <signal.h>
#include <sys/stat.h>
#include <unistd.h>

#define ENTRIES(F) F(descriptor) F(init) F(enable) F(configure) F(status) F(probe) F(disable) F(unload) F(shutdown)
#define FIELD(name) __typeof__(&ew_module_##name##_v1) name;
typedef struct { ENTRIES(FIELD) } Plugin;

static BOOL resolve(void *handle, Plugin *plugin) {
#define ENTRY(name) if (!(plugin->name = dlsym(handle, "ew_module_" #name "_v1"))) return NO;
    ENTRIES(ENTRY)
    const ew_module_manifest_v1_t *d = plugin->descriptor();
    return d && d->abi_version == EW_MODULE_SDK_ABI_VERSION && d->struct_size == sizeof(*d) &&
           !strcmp(d->module_id, RW_MODULE) && !strcmp(d->target_bundle_id, RW_HOST) && d->capabilities == RW_CAPS;
}

// No search path or plugin argument. Pin the one build product before any of
// its code can run, not merely its self-reported descriptor after dlopen.
static BOOL pinned(NSString *path) {
    struct stat info;
    if (lstat(path.fileSystemRepresentation, &info) || !S_ISREG(info.st_mode) ||
        info.st_size <= 0 || info.st_size > UINT32_MAX) return NO;
    NSData *bytes = [NSData dataWithContentsOfFile:path options:NSDataReadingMappedIfSafe error:nil];
    if (!bytes || bytes.length != (NSUInteger)info.st_size) return NO;
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(bytes.bytes, (CC_LONG)bytes.length, hash);
    char hex[2 * CC_SHA256_DIGEST_LENGTH + 1];
    for (size_t i = 0; i < sizeof(hash); i++) snprintf(hex + i * 2, 3, "%02x", hash[i]);
    return !strcmp(hex, RW_SHA256);
}

static NSNumber *parseDecimal(NSString *text) {
    const char *p = text.UTF8String;
    if (!p || !*p || strspn(p, "0123456789") != strlen(p)) return nil;
    return @(text.longLongValue);
}

static NSDictionary *selection(NSArray<NSString *> *args, BOOL guard) {
    if (args.count != 4 || ![args[2] hasPrefix:@"/"] || [args[2] hasSuffix:@"/"]) return nil;
    NSNumber *pid = parseDecimal(args[1]), *width = parseDecimal(args[3]);
    if (!pid || !width) return nil;
    // The parent already resolved the user's path. Never follow a changed alias in the guard.
    NSString *path = guard ? args[2] : args[2].stringByResolvingSymlinksInPath;
    NSDictionary *s = @{@"app":args[0], @"pid":pid, @"path":path, @"width":width};
    return RWValidSelection(s) ? s : nil;
}

// A second copy of this executable holds the original AX reference and width
// in memory. EOF without the clean-disable byte also covers SIGKILL/crash.
static int guardWindow(NSDictionary *s) {
    NSArray *baseline;
    id window = RWSelect(s, &baseline);
    if (!window) {
        fputs("Expected one resizable standard window for that system app, PID and AXDocument.\n", stderr);
        return 1;
    }
    NSMutableDictionary *config = s.mutableCopy;
    config[@"baseline"] = baseline;
    NSData *data = [NSJSONSerialization dataWithJSONObject:config options:0 error:nil];
    if (!data || fwrite(data.bytes, 1, data.length, stdout) != data.length || fclose(stdout)) return 1;
    char ack;
    ssize_t n;
    do { n = read(STDIN_FILENO, &ack, 1); } while (n < 0 && errno == EINTR);
    if (n == 1 && ack == 'D') return 0;
    BOOL restored = RWResize(window, config, [baseline[3] doubleValue]);
    fprintf(stderr, "guard pid=%d restored=%d width=%.0f\n", getpid(), restored, [baseline[3] doubleValue]);
    return restored ? 0 : 1;
}

static volatile sig_atomic_t stop;
static void interrupt(int sig) { stop = sig; }

static int show(Plugin *p) {
    char status[1024];
    int rc = p->status(status, sizeof(status));
    if (rc == EW_OK) puts(status);
    return rc;
}

static int interact(Plugin *p) {
    puts("Enter a new width in points, or press Return to restore and quit.");
    int width = 0;
    BOOL digits = NO;
    struct pollfd input = {STDIN_FILENO, POLLIN, 0};
    while (!stop) {
        int available = poll(&input, 1, 250);
        if (!available || (available < 0 && errno == EINTR)) continue;
        if (available < 0) return EW_ERR_RUNTIME;
        char chars[64];
        ssize_t n = read(STDIN_FILENO, chars, sizeof(chars));
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) return EW_ERR_RUNTIME;
        if (n == 0) break;
        for (ssize_t i = 0; i < n && !stop; i++) {
            if (chars[i] == '\n') {
                if (!digits) return EW_OK;
                char update[32];
                snprintf(update, sizeof(update), "{\"width\":%d}", width);
                int rc = p->configure(update);
                if (rc != EW_OK) return rc;
                if (show(p) != EW_OK) return EW_ERR_RUNTIME;
                width = 0;
                digits = NO;
            } else {
                if (chars[i] < '0' || chars[i] > '9') return EW_ERR_INVALID_ARG;
                digits = YES;
                width = width * 10 + chars[i] - '0';
                if (width > 4096) return EW_ERR_INVALID_ARG;
            }
        }
    }
    return EW_OK;
}

static int session(Plugin *p, NSString *exe, NSArray *args) {
    if (!AXIsProcessTrusted()) {
        fputs("Accessibility access is required; no request was made.\n", stderr);
        return EW_ERR_CAPABILITY_DENIED;
    }
    NSTask *guard = [NSTask new];
    NSPipe *ready = [NSPipe pipe], *life = [NSPipe pipe];
    guard.executableURL = [NSURL fileURLWithPath:exe];
    guard.arguments = [@[@"--guard"] arrayByAddingObjectsFromArray:args];
    guard.standardOutput = ready;
    guard.standardInput = life;
    if (![guard launchAndReturnError:nil]) return EW_ERR_RUNTIME;
    NSData *config = [ready.fileHandleForReading readDataToEndOfFile];
    NSString *text = [[NSString alloc] initWithData:config encoding:NSUTF8StringEncoding];
    int rc = EW_ERR_NOT_FOUND;
    if (text.length && !stop) {
        rc = p->enable(text.UTF8String);
        if (rc == EW_OK) rc = show(p);
        if (rc == EW_OK) rc = interact(p);
    }
    int disabled = p->disable();
    printf("session=%d disable=%d\n", rc, disabled);
    if (disabled == EW_OK) {
        (void)write(life.fileHandleForWriting.fileDescriptor, "D", 1);
        if (show(p) != EW_OK) rc = EW_ERR_RUNTIME;
    }
    [life.fileHandleForWriting closeFile];
    [guard waitUntilExit];
    return disabled == EW_OK && !guard.terminationStatus ? rc : EW_ERR_RUNTIME;
}

static BOOL checkState(Plugin *p, const char *phase, BOOL initialized) {
    char out[1024];
    if (p->status(out, sizeof(out)) != EW_OK) return NO;
    printf("host=%d %s %s\n", getpid(), phase, out);
    NSData *data = [NSData dataWithBytes:out length:strlen(out)];
    NSDictionary *state = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    return [state isKindOfClass:NSDictionary.class] &&
           [state[@"sdkAbiVersion"] isEqual:@(EW_MODULE_SDK_ABI_VERSION)] &&
           [state[@"moduleId"] isEqual:@RW_MODULE] && [state[@"modulePid"] isEqual:@(getpid())] &&
           [state[@"initialized"] isEqual:@(initialized)] && [state[@"enabled"] isEqual:@NO] &&
           [state[@"app"] isEqual:@""] && [state[@"pid"] isEqual:@0] &&
           [state[@"originalWidth"] isEqual:@0] && [state[@"width"] isEqual:@0];
}

static BOOL expect(const char *operation, int actual, int expected) {
    printf("host=%d %s=%d expected=%d\n", getpid(), operation, actual, expected);
    return actual == expected;
}

static BOOL checkRejections(Plugin *p, ew_host_context_v1_t context) {
    if (!checkState(p, "before-init", NO) ||
        !expect("enable-before-init", p->enable("{}"), EW_ERR_NOT_INITIALIZED)) return NO;
    ew_host_context_v1_t bad = context;
    bad.abi_version++;
    if (!expect("wrong-abi", p->init(&bad), EW_ERR_ABI_MISMATCH)) return NO;
    bad = context;
    bad.struct_size--;
    if (!expect("short-context", p->init(&bad), EW_ERR_ABI_MISMATCH)) return NO;
    bad = context;
    bad.host_pid = 0;
    if (!expect("wrong-pid", p->init(&bad), EW_ERR_INVALID_ARG)) return NO;
    bad = context;
    bad.host_uid ^= 1;
    if (!expect("wrong-uid", p->init(&bad), EW_ERR_INVALID_ARG)) return NO;
    bad = context;
    bad.target_bundle_id = "invalid.host";
    if (!expect("wrong-host", p->init(&bad), EW_ERR_INVALID_ARG)) return NO;
    bad = context;
    bad.granted_capabilities = EW_CAP_OBSERVE;
    return expect("missing-capability", p->init(&bad), EW_ERR_CAPABILITY_DENIED) &&
           checkState(p, "after-rejections", NO);
}

static int run(Plugin *p, NSString *exe, NSArray *args) {
    const ew_host_context_v1_t context = {EW_MODULE_SDK_ABI_VERSION, sizeof(context), getpid(), getuid(),
                                         RW_HOST, exe.fileSystemRepresentation, RW_CAPS};
    if (!args && !checkRejections(p, context)) return EW_ERR_RUNTIME;
    int rc = p->init(&context);
    char probe[1024];
    if (rc == EW_OK) rc = p->probe("reading-width", probe, sizeof(probe));
    if (rc == EW_OK) {
        puts(probe);
        if (args) return session(p, exe, args);
        // An empty dictionary fails the five-field check before any AX call.
        if (!expect("duplicate-init", p->init(&context), EW_ERR_ALREADY_INITIALIZED) ||
            !expect("empty-enable", p->enable("{}"), EW_ERR_INVALID_ARG) ||
            !expect("inactive-configure", p->configure("{}"), EW_ERR_NOT_INITIALIZED) ||
            !checkState(p, "after-invalid-input", YES)) return EW_ERR_RUNTIME;
    }
    return rc;
}

static int host(NSArray *args) {
    char path[PATH_MAX], resolved[PATH_MAX];
    uint32_t size = sizeof(path);
    if (_NSGetExecutablePath(path, &size) || !realpath(path, resolved)) return 1;
    NSString *exe = [NSString stringWithUTF8String:resolved];
    NSString *image = [exe.stringByDeletingLastPathComponent stringByAppendingPathComponent:@"ReadingWidth.bundle"];
    if (!pinned(image)) {
        fputs("Missing or modified ReadingWidth.bundle; rebuild the example.\n", stderr);
        return 1;
    }
    const char *file = image.fileSystemRepresentation;
    void *handle = dlopen(file, RTLD_NOW | RTLD_LOCAL | RTLD_FIRST);
    if (!handle) { fprintf(stderr, "dlopen: %s\n", dlerror()); return 1; }
    Plugin plugin;
    void *present = dlopen(file, RTLD_NOW | RTLD_NOLOAD);
    if (!present || !resolve(handle, &plugin)) return 1;
    dlclose(present);
    int rc, unloaded, shutdown;
    @autoreleasepool {
        rc = run(&plugin, exe, args);
        unloaded = plugin.unload();
        if (!args && unloaded == EW_OK &&
            (!checkState(&plugin, "after-unload", NO) ||
             !expect("enable-after-unload", plugin.enable("{}"), EW_ERR_NOT_INITIALIZED))) rc = EW_ERR_RUNTIME;
        shutdown = plugin.shutdown();
    }
    printf("host=%d result=%d unload=%d shutdown=%d\n", getpid(), rc, unloaded, shutdown);
    if (unloaded != EW_OK || shutdown != EW_OK) return 1;
    int closed = dlclose(handle);
    void *remaining = dlopen(file, RTLD_NOW | RTLD_NOLOAD);
    printf("host=%d dlclose=%d RTLD_NOLOAD=present->%s\n", getpid(), closed, remaining ? "present" : "NULL");
    if (remaining) dlclose(remaining);
    return rc == EW_OK && !closed && !remaining ? 0 : 1;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        setvbuf(stdout, NULL, _IONBF, 0);
        signal(SIGPIPE, SIG_IGN);
        if (argc == 2 && !strcmp(argv[1], "--check")) {
            for (int cycle = 1; cycle <= 2; cycle++) {
                printf("host=%d cycle=%d\n", getpid(), cycle);
                if (host(nil)) return 1;
            }
            return 0;
        }
        BOOL checkSelection = argc > 1 && !strcmp(argv[1], "--check-selection");
        BOOL guard = argc == 6 && !strcmp(argv[1], "--guard");
        NSArray *all = NSProcessInfo.processInfo.arguments;
        NSUInteger offset = (guard || checkSelection) ? 2 : 1;
        NSArray *args = [all subarrayWithRange:NSMakeRange(offset, all.count - offset)];
        NSDictionary *s = selection(args, guard);
        if (!s) {
            fputs("Usage: reading-width [--check-selection] TextEdit|Preview PID /absolute/document WIDTH_PT (480-4096)\n"
                  "Expected .txt for TextEdit or .pdf for Preview.\n", stderr);
            return 2;
        }
        if (checkSelection) {
            puts("Valid selection");
            return 0;
        }
        struct sigaction action = {.sa_handler = guard ? SIG_IGN : interrupt};
        sigemptyset(&action.sa_mask);
        sigaction(SIGINT, &action, NULL);
        sigaction(SIGTERM, &action, NULL);
        sigaction(SIGHUP, &action, NULL);
        return guard ? guardWindow(s) : host(@[args[0], args[1], s[@"path"], args[3]]);
    }
}
