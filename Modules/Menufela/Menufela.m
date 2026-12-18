/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>

#define MODULE_ID "com.macfoundry.menufela"
#define MF_HOOK_CAPACITY 1
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "Control menu bar and Dock visibility in the approved AppKit application")

typedef NSApplicationPresentationOptions Options;
typedef void (*PresentationSetter)(NSApplication *, SEL, Options);
static const Options menuMask = NSApplicationPresentationAutoHideMenuBar | NSApplicationPresentationHideMenuBar;
static const Options dockMask = NSApplicationPresentationAutoHideDock | NSApplicationPresentationHideDock;
static IMP previousSetter;
static NSDictionary *configuration;
static NSArray *observers;
static BOOL appActive, applying;
static NSUInteger setterDepth;

static int onMain(int (^work)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return work(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = work(); } });
    return result;
}

// Only visibility bits can change. A host's full-screen toolbar requires an
// auto-hiding menu even when the configured preference is to hide it entirely.
static Options legalOptions(Options value) {
    if (value & NSApplicationPresentationAutoHideToolbar)
        value = (value & ~menuMask) | NSApplicationPresentationAutoHideMenuBar;
    if (value & NSApplicationPresentationHideMenuBar)
        value = (value & ~NSApplicationPresentationAutoHideMenuBar) | NSApplicationPresentationHideDock;
    if (value & NSApplicationPresentationHideDock)
        value &= ~NSApplicationPresentationAutoHideDock;
    else if (value & (NSApplicationPresentationAutoHideMenuBar | NSApplicationPresentationDisableProcessSwitching |
                      NSApplicationPresentationDisableForceQuit | NSApplicationPresentationDisableSessionTermination |
                      NSApplicationPresentationDisableMenuBarTransparency))
        value |= NSApplicationPresentationAutoHideDock;
    return value;
}

static Options modeBits(NSString *mode, Options automatic, Options hidden) {
    if ([mode isEqualToString:@"hide"]) return hidden;
    if ([mode isEqualToString:@"autoHide"]) return automatic;
    return 0; // default: leave this axis to the host
}

static void applyVisibility(void) {
    Options menu = modeBits(configuration[@"menuBarMode"], NSApplicationPresentationAutoHideMenuBar,
                            NSApplicationPresentationHideMenuBar);
    Options dock = modeBits(configuration[@"dockMode"], NSApplicationPresentationAutoHideDock,
                            NSApplicationPresentationHideDock);
    if (menu == NSApplicationPresentationHideMenuBar) dock = NSApplicationPresentationHideDock;
    Options mask = (menu ? menuMask : 0) | (dock ? dockMask : 0);
    if (!mask || (!appActive && [configuration[@"onlyWhenActive"] boolValue])) {
        mfReleaseClaims();
        return;
    }
    mfClaimBits(NSApp, @selector(presentationOptions), @selector(setPresentationOptions:), mask, menu | dock);
}

// A concrete setter may post an activation change synchronously. Finish the
// scalar write before releasing or reacquiring its record; never queue work.
static void reconcile(void) {
    if (applying || setterDepth) return;
    applying = YES;
    @try {
        BOOL active;
        do {
            active = appActive;
            applyVisibility();
        } while (active != appActive);
    } @finally { applying = NO; }
}

static void presentationSetter(NSApplication *app, SEL cmd, Options requested) {
    PresentationSetter forward = (PresentationSetter)previousSetter;
    if (!pthread_main_np() || app != NSApp) {
        forward(app, cmd, requested);
        return;
    }
    BOOL owned = mfProperties != nil && !mfReleasing;
    if (owned) {
        // No visibility-only correction can supply a missing FullScreen bit.
        if ((requested & NSApplicationPresentationAutoHideToolbar) && !(requested & NSApplicationPresentationFullScreen))
            return;
        requested = legalOptions(requested);
    }
    BOOL active = appActive;
    SEL getter = @selector(presentationOptions);
    Options effective = mfBeginRequest(app, getter, requested);
    ++setterDepth;
    NSMutableDictionary *owners = nil;
    NSArray *savedRule = nil;
    @try {
        Options legal = owned ? legalOptions(effective) : effective;
        if (legal != effective) {
            // A lower cooperative setter recomputes the union at nested depth.
            // Scope the correction to our own rule for this call, never the
            // recorded host request or a peer's rule.
            NSDictionary *state = objc_getAssociatedObject(app, mfScalarKey(getter));
            owners = state[MF_FIELD("owners")];
            savedRule = owners[MF_OWNER];
            owners[MF_OWNER] = @[@(menuMask | dockMask), @(legal & (menuMask | dockMask))];
            if (owners.count > 1 && mfEffective(state) != legal) {
                // A peer insists on a contrary bit. Yield rather than forwarding
                // two mutually exclusive flags to AppKit.
                owners[MF_OWNER] = @[@0, @0];
                legal = mfEffective(state);
                if (legalOptions(legal) != legal) return;
            }
        }
        forward(app, cmd, legal);
    } @finally {
        if (savedRule) owners[MF_OWNER] = savedRule;
        --setterDepth;
        mfEndRequest(app, getter);
    }
    if (active != appActive) reconcile();
}

static int installSetter(void) {
    SEL setter = @selector(setPresentationOptions:);
    Class cls = object_getClass(NSApp);
    Method method = class_getInstanceMethod(cls, setter);
    if (!method) return EW_ERR_NOT_SUPPORTED;
    while (class_getSuperclass(cls) && class_getInstanceMethod(class_getSuperclass(cls), setter) == method)
        cls = class_getSuperclass(cls);
    char type[8];
    method_getArgumentType(method, 2, type, sizeof(type));
    if (type[0] != @encode(NSUInteger)[0]) return EW_ERR_NOT_SUPPORTED;
    return hookClass(cls, setter, (IMP)presentationSetter, &previousSetter);
}

static void observeActivation(void) {
    appActive = NSApp.isActive;
    NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
    void (^changed)(NSNotification *) = ^(NSNotification *note) {
        if (!pthread_main_np()) return;
        appActive = [note.name isEqualToString:NSApplicationDidBecomeActiveNotification];
        if (canRevertHooks() == EW_OK) reconcile();
    };
    observers = @[[center addObserverForName:NSApplicationDidBecomeActiveNotification object:NSApp queue:nil usingBlock:changed],
                  [center addObserverForName:NSApplicationDidResignActiveNotification object:NSApp queue:nil usingBlock:changed]];
}

static NSDictionary *mergeConfig(const char *json) {
    NSData *data = [NSData dataWithBytes:json length:strlen(json)];
    NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (![patch isKindOfClass:NSDictionary.class]) return nil;
    if (!patch.count) return configuration;
    for (NSString *key in patch) {
        id value = patch[key];
        if ([key isEqualToString:@"onlyWhenActive"]) {
            if (![value isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID())
                return nil;
        } else if ([key isEqualToString:@"menuBarMode"] || [key isEqualToString:@"dockMode"]) {
            if (![value isKindOfClass:NSString.class] || !([value isEqualToString:@"default"] ||
                [value isEqualToString:@"autoHide"] || [value isEqualToString:@"hide"])) return nil;
        } else return nil;
    }
    NSMutableDictionary *next = [configuration mutableCopy];
    [next addEntriesFromDictionary:patch];
    return next;
}

static int update(const char *json, BOOL enabling) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (enabling && hookCount) return EW_ERR_ALREADY_ENABLED;
    if (applying || setterDepth || canRevertHooks() != EW_OK) return EW_ERR_RUNTIME;
    if (!enabling && (!json || !*json)) return EW_ERR_INVALID_ARG;
    NSDictionary *next = json && *json ? mergeConfig(json) : configuration;
    if (!next) return EW_ERR_INVALID_ARG;
    if (enabling) {
        int rc = installSetter();
        if (rc != EW_OK) return rc;
        observeActivation();
    }
    configuration = next;
    if (hookCount) reconcile();
    return EW_OK;
}

static int stop(BOOL unloading) {
    // Preflight before changing any state: an unknown replacement must be
    // removed by its owner before a retry can safely unlink this image.
    if (applying || setterDepth || canRevertHooks() != EW_OK) return EW_ERR_RUNTIME;
    for (id observer in observers) [NSNotificationCenter.defaultCenter removeObserver:observer];
    observers = nil;
    mfReleaseClaims();
    revertHooks();
    previousSetter = NULL;
    if (unloading) configuration = nil;
    return EW_OK;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, "com.apple.TextEdit") && strcmp(target, "com.apple.Preview") &&
        strcmp(target, "com.macfoundry.ecosystem.batch2-fixture")) return EW_ERR_CAPABILITY_DENIED;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & required) != required) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = @{@"menuBarMode":@"autoHide", @"dockMode":@"autoHide", @"onlyWhenActive":@YES};
        return EW_OK;
    });
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return update(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return update(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stop(NO); }); }
int ew_module_unload_v1(void) { return onMain(^int{ return stop(YES); }); }
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

static int writeJSON(NSDictionary *payload, char *out, size_t cap) {
    if (!out || !cap) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = 0;
    return EW_OK;
}

int ew_module_status_v1(char *out, size_t cap) {
    return onMain(^int{
        NSString *state = !configuration ? @"uninitialized" : hookCount ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@(hookCount),
            @"faultCount":@0, @"metrics":@{@"appActive":@(hookCount ? appActive : NSApp.isActive),
            @"applied":@(mfProperties != nil), @"presentationOptions":@(NSApp.presentationOptions)}}, out, cap);
    });
}

int ew_module_probe_v1(const char *challenge, char *out, size_t cap) {
    @autoreleasepool {
        if (!challenge || !*challenge) return EW_ERR_INVALID_ARG;
        NSString *nonce = [NSString stringWithUTF8String:challenge];
        if (!nonce) return EW_ERR_INVALID_ARG;
        Dl_info info;
        if (!dladdr((void *)&ew_module_probe_v1, &info)) return EW_ERR_RUNTIME;
#if defined(__arm64e__)
        NSString *arch = @"arm64e";
#else
        NSString *arch = @"arm64";
#endif
        return writeJSON(@{@"protocolVersion":@1, @"sdkAbiVersion":@(EW_MODULE_SDK_ABI_VERSION), @"moduleId":@MODULE_ID,
            @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"architecture":arch, @"challenge":nonce,
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, cap);
    }
}
