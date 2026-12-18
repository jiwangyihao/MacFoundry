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
static int lastError;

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
    else if (value & (NSApplicationPresentationAutoHideMenuBar | NSApplicationPresentationDisableAppleMenu |
                      NSApplicationPresentationDisableProcessSwitching | NSApplicationPresentationDisableForceQuit |
                      NSApplicationPresentationDisableSessionTermination | NSApplicationPresentationDisableHideApplication))
        value |= NSApplicationPresentationAutoHideDock;
    return value;
}

// Let AppKit decide whether to accept a questionable host request. Apple's
// PresentationOptions reference also lists transparency as Dock-dependent;
// never add a Dock bit just because the host set that flag.
static BOOL needsHostValidation(Options value) {
    return ((value & NSApplicationPresentationAutoHideToolbar) && !(value & NSApplicationPresentationFullScreen)) ||
           ((value & NSApplicationPresentationDisableMenuBarTransparency) && !(value & dockMask)) ||
           legalOptions(value) != value;
}

static Options modeBits(NSString *mode, Options automatic, Options hidden) {
    if ([mode isEqualToString:@"hide"]) return hidden;
    if ([mode isEqualToString:@"autoHide"]) return automatic;
    return 0; // default: leave this axis to the host
}

// ScalarOwnership increments depth before dispatch and removes the owner
// before restoring. Repair both if a setter unwinds through those operations.
static int writeClaim(Options mask, Options flags) {
    SEL getter = @selector(presentationOptions);
    NSMutableDictionary *state = objc_getAssociatedObject(NSApp, mfScalarKey(getter));
    NSNumber *depth = state[MF_FIELD("depth")];
    NSArray *removed = !mask && mfProperties ? state[MF_FIELD("owners")][MF_OWNER] : nil;
    @try {
        if (mask) mfClaimBits(NSApp, getter, @selector(setPresentationOptions:), mask, flags);
        else mfReleaseClaims();
        return EW_OK;
    } @catch (NSException *exception) {
        mfReleasing = NO;
        state = objc_getAssociatedObject(NSApp, mfScalarKey(getter));
        state[MF_FIELD("depth")] = depth ?: [NSNumber numberWithUnsignedInteger:0];
        if (removed) state[MF_FIELD("owners")][MF_OWNER] = removed;
        return EW_ERR_RUNTIME;
    }
}

// A concrete setter may post an activation change synchronously. Finish the
// scalar write before releasing or reacquiring its record; never queue work.
static int reconcile(NSDictionary *next) {
    if (applying || setterDepth) return EW_OK;
    if (canRevertHooks() != EW_OK) return lastError = EW_ERR_RUNTIME;
    Options menu = modeBits(next[@"menuBarMode"], NSApplicationPresentationAutoHideMenuBar,
                            NSApplicationPresentationHideMenuBar);
    Options dock = modeBits(next[@"dockMode"], NSApplicationPresentationAutoHideDock,
                            NSApplicationPresentationHideDock);
    if (menu == NSApplicationPresentationHideMenuBar) dock = NSApplicationPresentationHideDock;
    Options mask = (menu ? menuMask : 0) | (dock ? dockMask : 0);
    NSDictionary *state = objc_getAssociatedObject(NSApp, mfScalarKey(@selector(presentationOptions)));
    NSArray *prior = mfProperties ? state[MF_FIELD("owners")][MF_OWNER] : nil;
    applying = YES;
    @try {
        BOOL active;
        do {
            active = appActive;
            BOOL claim = mask && (active || ![next[@"onlyWhenActive"] boolValue]);
            if (!claim && !mfProperties) continue;
            int rc = writeClaim(claim ? mask : 0, menu | dock);
            if (rc != EW_OK) {
                // Reapply the previous rule even if the host threw after writing.
                // A failed restoration keeps the chain attached for safe retry.
                writeClaim([prior[0] unsignedIntegerValue], [prior[1] unsignedIntegerValue]);
                return lastError = rc;
            }
        } while (active != appActive);
        return lastError = EW_OK;
    } @finally { applying = NO; }
}

// A peer's -allValues can retain this temporary rule in the host's autorelease
// pool beyond dlclose. Don't put image-backed number literals in shared state.
static NSArray *visibilityRule(Options mask, Options value) {
    return @[[NSNumber numberWithUnsignedInteger:mask], [NSNumber numberWithUnsignedInteger:value & mask]];
}

static void presentationSetter(NSApplication *app, SEL cmd, Options requested) {
    PresentationSetter forward = (PresentationSetter)previousSetter;
    if (!pthread_main_np() || app != NSApp) {
        forward(app, cmd, requested);
        return;
    }
    BOOL owned = mfProperties != nil && !mfReleasing;
    SEL getter = @selector(presentationOptions);
    NSMutableDictionary *state = owned ? objc_getAssociatedObject(app, mfScalarKey(getter)) : nil;
    // Nested cooperative calls carry a merged value, not a new host request.
    NSNumber *prior = [state[MF_FIELD("depth")] unsignedIntegerValue] ? nil : state[MF_FIELD("requested")];
    BOOL active = appActive;
    Options effective = mfBeginRequest(app, getter, requested);
    ++setterDepth;
    NSMutableDictionary *owners = nil;
    NSArray *savedRule = nil;
    @try {
        BOOL passthrough = prior && needsHostValidation(requested);
        Options legal = owned && !passthrough ? legalOptions(effective) : effective;
        if (passthrough || legal != effective) {
            // A lower cooperative setter recomputes the union at nested depth.
            // Scope the correction to our own rule for this call, never the
            // recorded host request or a peer's rule.
            owners = state[MF_FIELD("owners")];
            savedRule = owners[MF_OWNER];
            owners[MF_OWNER] = visibilityRule(passthrough ? 0 : menuMask | dockMask, legal);
            if (!passthrough && owners.count > 1 && mfEffective(state) != legal) {
                // A peer insists on a contrary bit. Yield rather than forwarding
                // two mutually exclusive flags to AppKit.
                owners[MF_OWNER] = visibilityRule(0, 0);
                legal = mfEffective(state);
            }
        }
        if (passthrough) forward(app, cmd, requested);
        else forward(app, cmd, legal);
    } @catch (NSException *exception) {
        // A rejected host write must not become the next restoration value.
        if (prior) state[MF_FIELD("requested")] = prior;
        @throw;
    } @finally {
        if (savedRule) owners[MF_OWNER] = savedRule;
        --setterDepth;
        mfEndRequest(app, getter);
    }
    if (active != appActive) reconcile(configuration);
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
        reconcile(configuration);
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

static void detach(void) {
    for (id observer in observers) [NSNotificationCenter.defaultCenter removeObserver:observer];
    observers = nil;
    revertHooks();
    previousSetter = NULL;
}

static int update(const char *json, BOOL enabling) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (enabling && hookCount) return EW_ERR_ALREADY_ENABLED;
    if (applying || setterDepth) return EW_ERR_RUNTIME;
    if (!enabling && (!json || !*json)) return EW_ERR_INVALID_ARG;
    NSDictionary *next = json && *json ? mergeConfig(json) : configuration;
    if (!next) return EW_ERR_INVALID_ARG;
    if (enabling) {
        int rc = installSetter();
        if (rc != EW_OK) return lastError = rc;
        observeActivation();
    }
    if (hookCount && reconcile(next) != EW_OK) {
        if (enabling && !mfProperties && canRevertHooks() == EW_OK) detach();
        return lastError;
    }
    configuration = next;
    return lastError = EW_OK;
}

static int stop(BOOL unloading) {
    // Preflight before changing any state: an unknown replacement must be
    // removed by its owner before a retry can safely unlink this image.
    if (applying || setterDepth) return EW_ERR_RUNTIME;
    if (hookCount && reconcile(nil) != EW_OK) return lastError;
    if (canRevertHooks() != EW_OK) return lastError = EW_ERR_RUNTIME;
    detach();
    if (unloading) configuration = nil;
    return lastError = EW_OK;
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
        NSString *state = !configuration ? @"uninitialized" : lastError != EW_OK ? @"error" :
                          hookCount ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@(hookCount),
            @"lastError":@(lastError), @"faultCount":@0, @"metrics":@{@"appActive":@(hookCount ? appActive : NSApp.isActive),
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
