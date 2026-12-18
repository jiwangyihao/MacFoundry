/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>
#include "../NoShadows/CooperativeHooks.h"

#define MODULE_ID "com.macfoundry.terminal-sel-tab-on-bell"
#define TARGET_ID "com.apple.Terminal"
#define FIXTURE_ID "com.macfoundry.ecosystem.batch2-fixture"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", TARGET_ID,
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "Select the ringing tab in its native Terminal tab group.")

static BOOL initialized, enabled, handlingBell;
static int lastError;
static NSDictionary<NSString *, NSNumber *> *configuration;
static Class terminalViewClass;
static IMP previousBell;
static id closeObserver;
static NSWindow *pendingWindow;
static NSUInteger selections, suppressedBeeps;

static int onMain(int (^operation)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return operation(); } }
    __block int rc;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { rc = operation(); } });
    return rc;
}

static BOOL eligible(NSWindow *window) {
    // A background tab need not be visible or key.
    if (!window || [window isKindOfClass:NSPanel.class] || window.isSheet || window.sheetParent ||
        window.attachedSheet || window.miniaturized || window.level != NSNormalWindowLevel) return NO;
    NSWindowStyleMask style = window.styleMask;
    return (style & NSWindowStyleMaskTitled) && !(style & NSWindowStyleMaskDocModalWindow);
}

static void didBeep(NSView *view, SEL selector, id event) {
    void (*original)(NSView *, SEL, id) = (void (*)(NSView *, SEL, id))previousBell;
    if (!pthread_main_np() || handlingBell || !enabled || ![view isKindOfClass:terminalViewClass]) {
        original(view, selector, event);
        return;
    }
    handlingBell = YES;
    @try {
        NSWindow *window = view.window;
        NSWindowTabGroup *group = window.tabGroup;
        NSWindow *selected = group.selectedWindow;
        // A standalone window may have no group or a one-window group. It
        // can be raised by explicit request, but never counts as background.
        BOOL background = group.windows.count > 1 && window != selected;
        if (!eligible(window) || (background && !eligible(selected)) ||
            (!background && configuration[@"onlyWhenBackgroundTab"].boolValue)) {
            original(view, selector, event);
            return;
        }

        // Decide suppression before changing selection. Terminal may synchronously
        // close the window, move the view or choose another tab during the bell.
        pendingWindow = window;
        if (background && configuration[@"suppressBeepOnBackgroundTab"].boolValue) ++suppressedBeeps;
        else original(view, selector, event);
        if (!pendingWindow || !configuration[@"selectTabOnBell"].boolValue || view.window != window ||
            window.tabGroup != group || group.selectedWindow != selected || !eligible(window) ||
            (background && !eligible(selected)))
            return;
        if (background) {
            group.selectedWindow = window;
            if (!pendingWindow || group.selectedWindow != window || !eligible(window)) return;
            ++selections;
        }
        if (configuration[@"bringWindowToFront"].boolValue) [window orderFront:nil];
    } @finally {
        pendingWindow = nil;
        handlingBell = NO;
    }
}

static Class implementationClass(Class cls, SEL selector) {
    Method method = class_getInstanceMethod(cls, selector);
    if (!method) return Nil;
    while (class_getSuperclass(cls) && class_getInstanceMethod(class_getSuperclass(cls), selector) == method)
        cls = class_getSuperclass(cls);
    return cls;
}

typedef struct {
    const char *className;
    const char *selectorName;
} BellCandidate;

// Ordered by preference. Only list known callbacks with the didBeep ABI.
static const BellCandidate bellCandidates[] = {
    {"TTView", "emulatorDidBeep:"},
};

static BOOL matchesBellSignature(Method method) {
    const char *types = method_getTypeEncoding(method);
    if (!types) return NO;
    NSMethodSignature *signature = [NSMethodSignature signatureWithObjCTypes:types];
    return signature.numberOfArguments == 3 && !strcmp(signature.methodReturnType, @encode(void)) &&
        !strcmp([signature getArgumentTypeAtIndex:0], @encode(id)) &&
        !strcmp([signature getArgumentTypeAtIndex:1], @encode(SEL)) &&
        !strcmp([signature getArgumentTypeAtIndex:2], @encode(id));
}

static int install(void) {
    for (size_t i = 0; i < sizeof(bellCandidates) / sizeof(bellCandidates[0]); ++i) {
        Class cls = objc_lookUpClass(bellCandidates[i].className);
        if (!cls) continue;
        SEL selector = sel_registerName(bellCandidates[i].selectorName);
        Class owner = implementationClass(cls, selector);
        if (![owner isSubclassOfClass:NSView.class] ||
            !matchesBellSignature(class_getInstanceMethod(owner, selector))) continue;

        int rc = hookClass(owner, selector, (IMP)didBeep, &previousBell);
        if (rc != EW_OK) return rc;
        terminalViewClass = cls;
        closeObserver = [NSNotificationCenter.defaultCenter addObserverForName:NSWindowWillCloseNotification
            object:nil queue:nil usingBlock:^(NSNotification *note) {
                if (pthread_main_np() && note.object == pendingWindow) pendingWindow = nil;
            }];
        return EW_OK;
    }
    return EW_ERR_NOT_SUPPORTED;
}

static int stop(void) {
    enabled = NO;
    if (closeObserver) [NSNotificationCenter.defaultCenter removeObserver:closeObserver];
    closeObserver = nil;
    pendingWindow = nil;
    terminalViewClass = Nil;
    selections = suppressedBeeps = 0;
    // A foreign successor can still invoke us. Keep its forwarding path alive
    // until a later disable/unload can unlink, even though enabled is now NO.
    lastError = handlingBell ? EW_ERR_RUNTIME : canRevertHooks();
    if (lastError != EW_OK) return lastError;
    revertHooks();
    previousBell = NULL;
    return EW_OK;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((strcmp(target, TARGET_ID) && strcmp(target, FIXTURE_ID)) ||
        (ctx->granted_capabilities & required) != required) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (initialized) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = @{@"selectTabOnBell":@YES, @"onlyWhenBackgroundTab":@YES,
                          @"bringWindowToFront":@NO, @"suppressBeepOnBackgroundTab":@NO};
        initialized = YES;
        return EW_OK;
    });
}

static int configure(const char *json, BOOL activating) {
    if (!initialized) return EW_ERR_NOT_INITIALIZED;
    if (activating && enabled) return EW_ERR_ALREADY_ENABLED;
    if (lastError != EW_OK) return lastError;
    NSDictionary *patch = nil;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![patch isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in patch) {
            if (!configuration[key] || CFGetTypeID((__bridge CFTypeRef)patch[key]) != CFBooleanGetTypeID())
                return EW_ERR_INVALID_ARG;
        }
    } else if (!activating) return EW_ERR_INVALID_ARG;
    if (activating) {
        int rc = install();
        if (rc != EW_OK) return rc;
    }
    if (patch.count) {
        NSMutableDictionary *next = [configuration mutableCopy];
        [next addEntriesFromDictionary:patch];
        configuration = next;
    }
    if (activating) enabled = YES;
    return EW_OK;
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return configure(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stop(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stop();
        if (rc == EW_OK) { configuration = nil; initialized = NO; }
        return rc;
    });
}
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

static int writeJSON(NSDictionary *payload, char *out, size_t capacity) {
    if (!out || !capacity) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= capacity) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = 0;
    return EW_OK;
}

int ew_module_status_v1(char *out, size_t capacity) {
    return onMain(^int{
        NSString *state = !initialized ? @"uninitialized" : lastError != EW_OK ? @"error" : enabled ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"lastError":@(lastError),
            @"activeHooks":@(hookCount), @"faultCount":@0, @"metrics":@{@"observingClose":@(closeObserver != nil),
            @"selections":@(selections), @"suppressedBeeps":@(suppressedBeeps)}}, out, capacity);
    });
}

int ew_module_probe_v1(const char *challenge, char *out, size_t capacity) {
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
        return writeJSON(@{@"protocolVersion":@1, @"sdkAbiVersion":@1, @"moduleId":@MODULE_ID,
            @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"architecture":arch, @"challenge":nonce,
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, capacity);
    }
}
