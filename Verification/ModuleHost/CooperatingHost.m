// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
// Opt-in SDK host inside our own fixture executable. No external process loading.
#import <Cocoa/Cocoa.h>
#import <CommonCrypto/CommonDigest.h>
#import <Security/Security.h>
#include <dlfcn.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <errno.h>
#include <sys/stat.h>
#include <stdlib.h>
#include <libproc.h>
#include "../../SDK/include/ew_module_sdk.h"
#define main MFZeroSlotMain
#include "FixtureSource.m"
#undef main

#ifndef MF_HOST_BUNDLE_ID
#define MF_HOST_BUNDLE_ID "com.macfoundry.ecosystem.fixture"
#endif
static NSString *const HostBundle = @MF_HOST_BUNDLE_ID;
static NSString *HostProcessStart;
static NSWindow *verificationWindow;
static NSDictionary *readObject(NSString *path) {
    NSData *data = [NSData dataWithContentsOfFile:path];
    id obj = data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL] : nil;
    return [obj isKindOfClass:NSDictionary.class] ? obj : nil;
}
static NSString *hashFile(NSString *path) {
    NSInputStream *stream = [NSInputStream inputStreamWithFileAtPath:path];
    [stream open]; CC_SHA256_CTX ctx; CC_SHA256_Init(&ctx);
    uint8_t buf[65536]; NSInteger count;
    while ((count = [stream read:buf maxLength:sizeof(buf)]) > 0)
        CC_SHA256_Update(&ctx, buf, (CC_LONG)count);
    [stream close];
    if (count < 0) return nil;
    uint8_t digest[CC_SHA256_DIGEST_LENGTH]; CC_SHA256_Final(digest, &ctx);
    NSMutableString *hex = [NSMutableString string];
    for (size_t i = 0; i < sizeof(digest); ++i) [hex appendFormat:@"%02x", digest[i]];
    return hex;
}

typedef int (*NoArgs)(void);
typedef int (*ConfigArg)(const char *);
@interface MFResidentModule : NSObject
@property NSString *moduleId, *directory, *storePath, *socketPath, *digest, *configJSON, *reason, *loadedPath;
@property NSDictionary *status;
@property NSNumber *appliedConfigVersion;
@property void *image;
@property NoArgs disableFn, unloadFn;
@property ConfigArg enableFn, configureFn;
@property int (*statusFn)(char *, size_t);
@property int socketFD;
@property dispatch_source_t source;
@property BOOL reconciling;
@property BOOL unmapFailed;
@property BOOL targetApproved;
- (BOOL)readSDKStatus;
- (BOOL)reconcile;
- (NSDictionary *)receipt;
- (void)stop;
@end
@implementation MFResidentModule
- (instancetype)init {
    if ((self = [super init])) { _socketFD = -1; _status = @{}; }
    return self;
}
- (BOOL)unload {
    if (self.unmapFailed) { self.reason = @"Plugin image remains mapped; host restart required"; return NO; }
    if (!self.image) return YES;
    int rc = self.disableFn();
    if (rc != EW_OK) { self.reason = [NSString stringWithFormat:@"SDK disable returned %d; image retained", rc]; return NO; }
    rc = self.unloadFn();
    if (rc != EW_OK) { self.reason = [NSString stringWithFormat:@"SDK unload returned %d; image retained", rc]; return NO; }
    if (dlclose(self.image) != 0) { self.reason = @"dlclose failed"; return NO; }
    self.image = NULL; self.configJSON = nil; self.status = @{}; self.appliedConfigVersion = nil;
    void *mapped = dlopen(self.loadedPath.fileSystemRepresentation, RTLD_NOW | RTLD_NOLOAD);
    if (mapped) {
        dlclose(mapped); self.unmapFailed = YES;
        self.reason = @"Plugin image remains mapped after SDK unload and dlclose"; return NO;
    }
    return YES;
}
- (BOOL)reconcile {
    if (self.reconciling) return YES;
    self.reconciling = YES;
    @try { return [self applyIntent]; }
    @finally { self.reconciling = NO; }
}
- (BOOL)readSDKStatus {
    char buffer[16384]; int rc = self.statusFn(buffer, sizeof(buffer));
    if (rc != EW_OK) { self.reason = [NSString stringWithFormat:@"SDK status returned %d", rc]; return NO; }
    size_t len = strnlen(buffer, sizeof(buffer));
    id status = len < sizeof(buffer) ? [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buffer length:len] options:0 error:NULL] : nil;
    if (![status isKindOfClass:NSDictionary.class]) { self.reason = @"SDK status is not a JSON object"; return NO; }
    self.status = status;
    return YES;
}

- (BOOL)applyIntent {
    NSAssert(NSThread.isMainThread, @"SDK lifecycle must run on main thread");
    NSString *mfPath = [self.directory stringByAppendingPathComponent:@"module.json"];
    NSDictionary *manifest = readObject(mfPath);
    NSDictionary *intent = readObject([self.directory stringByAppendingPathComponent:@"state.json"]);
    NSDictionary *store = readObject(self.storePath);
    self.reason = nil;
    BOOL wants = [intent[@"enabled"] isEqual:@YES];
    NSString *entry = manifest[@"entryDylib"];
    NSString *path = [entry isKindOfClass:NSString.class] ?
        [[self.directory stringByAppendingPathComponent:entry] stringByResolvingSymlinksInPath] : nil;
    NSString *base = [[self.directory stringByResolvingSymlinksInPath] stringByAppendingString:@"/"];
    BOOL declared = NO;
    for (id target in manifest[@"targets"]) {
        NSString *bid = [target isKindOfClass:NSDictionary.class] ? target[@"bundleId"] : target;
        if ([bid isEqual:HostBundle]) declared = YES;
    }
    NSString *sha = path && [path hasPrefix:base] ? hashFile(path) : nil;
    BOOL approved = NO;
    id approvals = store[@"approvals"];
    if ([approvals isKindOfClass:NSDictionary.class] && sha) {
        for (id record in [approvals allValues]) {
            if (![record isKindOfClass:NSDictionary.class]) continue;
            if ([record[@"module_id"] isEqual:self.moduleId] &&
                [record[@"target_bundle_id"] isEqual:HostBundle] &&
                [record[@"code_sha256"] isEqual:sha] && [record[@"status"] isEqual:@"approved"])
                approved = YES;
        }
    }
    self.targetApproved = declared && approved;
    BOOL allowed = declared && approved && [manifest[@"id"] isEqual:self.moduleId] &&
        [manifest[@"abiVersion"] isEqual:@1] && [store[@"env_opt_in"] isEqual:@YES];
    if (!wants || !allowed) {
        if (![self unload]) return NO;
        if (wants) self.reason = @"Host admission denied: require env opt-in, declared host and current SHA approval";
        return !wants;
    }
    if (self.image && ![self.digest isEqual:sha] && ![self unload]) return NO;
    NSDictionary *config = readObject([self.directory stringByAppendingPathComponent:@"config.json"]);
    NSData *encoded = config ? [NSJSONSerialization dataWithJSONObject:config options:NSJSONWritingSortedKeys error:NULL] : nil;
    if (!encoded) { self.reason = @"Invalid config.json"; [self unload]; return NO; }
    NSString *json = [[NSString alloc] initWithData:encoded encoding:NSUTF8StringEncoding];
    if (!self.image) {
        SecStaticCodeRef code = NULL;
        OSStatus signature = SecStaticCodeCreateWithPath((__bridge CFURLRef)[NSURL fileURLWithPath:path], kSecCSDefaultFlags, &code);
        if (signature == errSecSuccess) signature = SecStaticCodeCheckValidity(code, kSecCSStrictValidate, NULL);
        if (code) CFRelease(code);
        if (signature != errSecSuccess) { self.reason = @"Code signature verification failed"; return NO; }
        self.image = dlopen(path.fileSystemRepresentation, RTLD_NOW | RTLD_LOCAL);
        if (!self.image) { self.reason = [NSString stringWithUTF8String:dlerror()]; return NO; }
        self.loadedPath = path;
        const ew_module_manifest_v1_t *(*descriptor)(void) = dlsym(self.image, "ew_module_descriptor_v1");
        int (*initialize)(const ew_host_context_v1_t *) = dlsym(self.image, "ew_module_init_v1");
        self.enableFn = dlsym(self.image, "ew_module_enable_v1");
        self.disableFn = dlsym(self.image, "ew_module_disable_v1");
        self.configureFn = dlsym(self.image, "ew_module_configure_v1");
        self.statusFn = dlsym(self.image, "ew_module_status_v1");
        self.unloadFn = dlsym(self.image, "ew_module_unload_v1");
        const ew_module_manifest_v1_t *desc = descriptor ? descriptor() : NULL;
        BOOL valid = desc && desc->abi_version == 1 && desc->struct_size >= sizeof(*desc) &&
            desc->module_id && !strcmp(desc->module_id, self.moduleId.UTF8String) && initialize &&
            self.enableFn && self.disableFn && self.configureFn && self.statusFn && self.unloadFn;
        if (!valid || ![sha isEqual:hashFile(path)]) {
            dlclose(self.image); self.image = NULL; self.reason = @"SDK ABI, identity or digest mismatch"; return NO;
        }
        ew_host_context_v1_t context = {1, sizeof(context), getpid(), getuid(), HostBundle.UTF8String,
            NSBundle.mainBundle.executablePath.UTF8String, desc->capabilities};
        int rc = initialize(&context);
        if (rc == EW_OK) rc = self.enableFn(json.UTF8String);
        if (rc != EW_OK) {
            self.reason = [NSString stringWithFormat:@"SDK init/enable returned %d", rc];
            [self unload]; return NO;
        }
        self.digest = sha; self.configJSON = json;
    } else if (![self.configJSON isEqual:json]) {
        int rc = self.configureFn(json.UTF8String);
        if (rc != EW_OK) { self.reason = [NSString stringWithFormat:@"SDK configure returned %d", rc]; return NO; }
        self.configJSON = json;
    }
    if (![self readSDKStatus]) return NO;
    self.appliedConfigVersion = intent[@"configVersion"] ?: @1;
    return YES;
}
- (NSDictionary *)receipt {
    if (self.image && self.reason) {
        NSString *failure = self.reason;
        [self readSDKStatus];
        self.reason = failure;
    }
    NSMutableDictionary *result = [self.status mutableCopy];
    BOOL active = self.image && !self.reason &&
        ([self.status[@"state"] isEqual:@"enabled"] || [self.status[@"state"] isEqual:@"active"]);
    result[@"ok"] = self.reason ? @NO : @YES; result[@"moduleId"] = self.moduleId;
    result[@"targetBundleId"] = HostBundle; result[@"hostPid"] = @(getpid());
    result[@"state"] = self.reason ? @"error" : (active ? @"active" : @"disabled");
    result[@"enabled"] = @(active); result[@"dylibSha256"] = self.digest ?: @"";
    result[@"imageMapped"] = self.image || self.unmapFailed ? @YES : @NO;
    result[@"configVersion"] = self.appliedConfigVersion ?: (id)NSNull.null;
    NSMutableArray *windows = [NSMutableArray array];
    for (NSWindow *window in NSApp.windows) {
        NSButton *icon = [window standardWindowButton:NSWindowDocumentIconButton];
        [windows addObject:@{@"title": window.title ?: @"", @"titleHidden": @(window.titleVisibility == NSWindowTitleHidden),
            @"iconHidden": @(icon ? icon.hidden : NO), @"hasShadow": @(window.hasShadow),
            @"representedURL": window.representedURL.absoluteString ?: @""}];
    }
    result[@"windows"] = windows;
    if (self.reason) { result[@"reason"] = self.reason; result[@"error"] = self.reason; }
    if (!self.image) result[@"activeHooks"] = @0;
    result[@"instances"] = @[@{@"bundleId": HostBundle, @"pid": @(getpid()),
        @"processStart": HostProcessStart, @"approved": @(self.targetApproved), @"state": result[@"state"],
        @"activeHooks": result[@"activeHooks"] ?: @0, @"configVersion": result[@"configVersion"],
        @"lastError": self.reason ?: (id)NSNull.null}];
    return result;
}
- (void)startIPC {
    // Same short-path convention as ModuleRegistry.default_ipc_socket_path.
    NSString *candidate = [self.directory stringByAppendingPathComponent:@"ipc.sock"];
    if (strlen(candidate.fileSystemRepresentation) > 96) {
        NSString *material = [NSString stringWithFormat:@"%@::%@", self.directory, self.moduleId];
        unsigned char bytes[CC_SHA256_DIGEST_LENGTH]; NSData *raw = [material dataUsingEncoding:NSUTF8StringEncoding];
        CC_SHA256(raw.bytes, (CC_LONG)raw.length, bytes);
        NSMutableString *hex = [NSMutableString string];
        for (size_t i=0; i<8; ++i) [hex appendFormat:@"%02x", bytes[i]];
        candidate = [NSString stringWithFormat:@"/tmp/ew-mod-%@.sock", hex];
    }
    self.socketPath = candidate;
    struct sockaddr_un addr = {0}; addr.sun_family = AF_UNIX;
    if (strlen(candidate.fileSystemRepresentation) >= sizeof(addr.sun_path)) { self.reason = @"Socket path too long"; return; }
    strlcpy(addr.sun_path, candidate.fileSystemRepresentation, sizeof(addr.sun_path));
    self.socketFD = socket(AF_UNIX, SOCK_STREAM, 0);
    if (bind(self.socketFD, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(self.socketFD, 8) != 0) {
        self.reason = [NSString stringWithFormat:@"IPC bind/listen failed: %s", strerror(errno)];
        fprintf(stderr, "%s: %s (%s)\n", self.moduleId.UTF8String, self.reason.UTF8String, candidate.UTF8String);
        close(self.socketFD); self.socketFD = -1; return;
    }
    chmod(candidate.fileSystemRepresentation, 0600);
    dispatch_queue_t queue = dispatch_queue_create("com.macfoundry.modulehost.ipc", DISPATCH_QUEUE_SERIAL);
    self.source = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, self.socketFD, 0, queue);
    __weak MFResidentModule *weakSelf = self;
    dispatch_source_set_event_handler(self.source, ^{
        MFResidentModule *module = weakSelf; if (!module) return;
        int fd = accept(module.socketFD, NULL, NULL); if (fd < 0) return;
        struct timeval timeout = {1, 0}; setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
        int yes = 1; setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof(yes));
        NSMutableData *data = [NSMutableData data]; char buf[4096]; ssize_t count;
        while (data.length < 65536 && (count = recv(fd, buf, sizeof(buf), 0)) > 0) {
            [data appendBytes:buf length:(NSUInteger)count]; if (memchr(buf, '\n', (size_t)count)) break;
        }
        id req = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        __block NSDictionary *reply;
        dispatch_sync(dispatch_get_main_queue(), ^{
            NSString *op = [req isKindOfClass:NSDictionary.class] ? req[@"op"] : nil;
            if (![@[@"status", @"toggle", @"configure"] containsObject:op ?: @""]) {
                reply = @{@"ok": @NO, @"error": @"Unsupported operation"}; return;
            }
            // Commands reconcile durable intent+admission; IPC cannot bypass it.
            [module reconcile]; reply = [module receipt];
        });
        NSData *output = [NSJSONSerialization dataWithJSONObject:reply options:0 error:NULL];
        NSMutableData *line = [output mutableCopy]; [line appendBytes:"\n" length:1];
        const uint8_t *p = line.bytes; NSUInteger remaining = line.length;
        while (remaining) { ssize_t sent = send(fd, p, remaining, 0); if (sent <= 0) break; p += sent; remaining -= (NSUInteger)sent; }
        close(fd);
    });
    dispatch_resume(self.source);
    fprintf(stderr, "%s listening %s\n", self.moduleId.UTF8String, candidate.UTF8String);
}
- (void)stop {
    [self unload];
    if (self.source) { dispatch_source_cancel(self.source); self.source = nil; }
    if (self.socketFD >= 0) { close(self.socketFD); unlink(self.socketPath.fileSystemRepresentation); self.socketFD = -1; }
}
@end

int main(int argc, const char **argv) {
    @autoreleasepool {
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        // Foundation may drop /private on Darwin. Match Path.resolve() before hashing long socket paths.
        NSString *modulesDir = env[@"MF_MODULES_DIR"];
        if (!modulesDir.isAbsolutePath) return 2;
        char *canonical = realpath(modulesDir.fileSystemRepresentation, NULL);
        if (!canonical) { perror("MF_MODULES_DIR"); return 2; }
        NSString *root = [NSFileManager.defaultManager stringWithFileSystemRepresentation:canonical length:strlen(canonical)];
        free(canonical);
        NSString *store = env[@"MF_STATE_PATH"];
        NSArray *ids = [env[@"MF_HOST_MODULE_IDS"] componentsSeparatedByString:@","];
        if (![NSBundle.mainBundle.bundleIdentifier isEqual:HostBundle] ||
            ![store hasPrefix:@"/"] || !ids.count) {
            fputs("Require own fixture bundle and explicit MF_MODULES_DIR, MF_STATE_PATH, MF_HOST_MODULE_IDS\n", stderr); return 2;
        }
        NSString *expectedSocket = [[store stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"fixture.sock"];
        NSUInteger socketArguments = 0;
        for (int i = 1; i < argc; ++i) {
            if (!strcmp(argv[i], "--socket")) {
                if (++i >= argc || ![[NSString stringWithUTF8String:argv[i]] isEqual:expectedSocket]) return 2;
                ++socketArguments;
            }
        }
        if (socketArguments != 1) {
            fputs("Require --socket <isolated admission directory>/fixture.sock\n", stderr); return 2;
        }
        struct proc_bsdinfo identity = {0};
        if (proc_pidinfo(getpid(), PROC_PIDTBSDINFO, 0, &identity, sizeof(identity)) != sizeof(identity) || !identity.pbi_start_tvsec) {
            fputs("Could not establish this owned host's PID/start identity\n", stderr); return 2;
        }
        HostProcessStart = [NSString stringWithFormat:@"%llu.%06llu", (unsigned long long)identity.pbi_start_tvsec,
                            (unsigned long long)identity.pbi_start_tvusec];
        NSMutableArray<MFResidentModule *> *modules = [NSMutableArray array];
        for (NSString *mid in ids) {
            if (!mid.length || [mid containsString:@"/"] || [mid containsString:@".."] || [ids indexOfObject:mid] != modules.count) return 2;
            MFResidentModule *module = [MFResidentModule new]; module.moduleId = mid;
            module.directory = [root stringByAppendingPathComponent:mid]; module.storePath = store;
            [modules addObject:module];
        }
        dispatch_async(dispatch_get_main_queue(), ^{
            NSString *document = env[@"MF_HOST_DOCUMENT"];
            if (document) {
                verificationWindow = [[NSWindow alloc] initWithContentRect:NSMakeRect(180, 180, 480, 220)
                    styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable
                    backing:NSBackingStoreBuffered defer:NO];
                verificationWindow.releasedWhenClosed = NO;
                verificationWindow.representedURL = [NSURL fileURLWithPath:document];
                verificationWindow.title = @"MacFoundry Verification Document";
                verificationWindow.titleVisibility = NSWindowTitleVisible;
                verificationWindow.hasShadow = YES;
                [verificationWindow orderFront:nil];
            }
            for (MFResidentModule *module in modules) { [module startIPC]; [module reconcile]; }
            [NSTimer scheduledTimerWithTimeInterval:0.5 repeats:YES block:^(NSTimer *timer) {
                for (MFResidentModule *module in modules) [module reconcile];
            }];
        });
        id observer = [NSNotificationCenter.defaultCenter addObserverForName:NSApplicationWillTerminateNotification
            object:nil queue:nil usingBlock:^(NSNotification *note) { for (MFResidentModule *module in modules) [module stop]; }];
        int rc = MFZeroSlotMain(argc, argv);
        [NSNotificationCenter.defaultCenter removeObserver:observer];
        return rc;
    }
}
