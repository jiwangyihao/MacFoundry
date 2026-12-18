/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#import <CoreImage/CoreImage.h>
#include <dlfcn.h>
#include <math.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>
#include <ew_module_sdk.h>

#define MODULE_ID "com.macfoundry.blur-focus"
#define MF_HOOK_CAPACITY 64
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"
#include "../MEMiniMe/BooleanSetters.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC, "Blur unfocused AppKit windows with Core Image")

static NSDictionary *configuration;
static BOOL moduleEnabled, applying;
static int runtimeError;
static IMP originalOrder;

static NSString *filterName;
// Keep the exact view and nil/empty distinction. Both layer flags are owned
// cooperatively; never save an old filter list or overwrite later host requests.
static NSMapTable<NSWindow *, NSArray *> *targets;
static __weak NSWindow *focusKeyWindow, *focusMainWindow;
static BOOL appActive, focusDirty;
static NSMutableSet<NSWindow *> *closing;
static NSMutableArray *focusObservers;

static NSDictionary *moduleDefaults(void) {
    return @{@"blurUnfocused":@YES, @"blurRadius":@4.0, @"includeTitlebar":@YES};
}

static int onMain(int (^operation)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return operation(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = operation(); } });
    return result;
}

static NSUInteger blurIndex(NSArray<CIFilter *> *filters) {
    for (NSUInteger i = 0; i < filters.count; ++i) {
        if ([filters[i].name isEqualToString:filterName]) return i;
    }
    return NSNotFound;
}

static void unblur(NSWindow *window) {
    NSArray *snapshot = [targets objectForKey:window];
    if (!snapshot) return;
    NSView *view = snapshot[0];
    NSArray *live = view.contentFilters;
    NSUInteger index = blurIndex(live);
    if (index != NSNotFound) {
        if (live.count == 1) {
            view.contentFilters = [snapshot[1] boolValue] ? @[] : nil;
        } else {
            NSMutableArray *remaining = [live mutableCopy];
            [remaining removeObjectAtIndex:index];
            view.contentFilters = remaining;
        }
    }
    mfReleaseProperty(view, @selector(layerUsesCoreImageFilters));
    mfReleaseProperty(view, @selector(wantsLayer));
    [targets removeObjectForKey:window];
}

static BOOL isDocument(NSWindow *window) {
    return window.visible && (window.styleMask & NSWindowStyleMaskTitled) &&
        ![window isKindOfClass:NSPanel.class] && !window.isSheet && window.level == NSNormalWindowLevel;
}

static NSView *blurTarget(NSWindow *window) {
    if (![configuration[@"blurUnfocused"] boolValue] || [configuration[@"blurRadius"] doubleValue] == 0 ||
        !isDocument(window) ||
        (appActive && (window == focusKeyWindow || window == focusMainWindow))) return nil;
    NSView *content = window.contentView;
    if ([configuration[@"includeTitlebar"] boolValue]) return content.superview ?: content;
    return content;
}

static int updateWindow(NSWindow *window) {
    NSView *view = blurTarget(window);
    NSView *previous = [targets objectForKey:window].firstObject;
    if (previous && previous != view) unblur(window);
    if (!view) return EW_OK;

    if (previous != view) {
        int rc = mfEnsureBooleanSetter(view, @selector(wantsLayer), @selector(setWantsLayer:));
        if (rc != EW_OK) return rc;
        rc = mfEnsureBooleanSetter(view, @selector(layerUsesCoreImageFilters), @selector(setLayerUsesCoreImageFilters:));
        if (rc != EW_OK) return rc;
        [targets setObject:@[view, @(view.contentFilters != nil)] forKey:window];
        mfClaimBits(view, @selector(wantsLayer), @selector(setWantsLayer:), 0, 1);
        mfClaimBits(view, @selector(layerUsesCoreImageFilters), @selector(setLayerUsesCoreImageFilters:), 0, 1);
    }

    NSArray<CIFilter *> *live = view.contentFilters;
    NSUInteger index = blurIndex(live);
    NSNumber *radius = configuration[@"blurRadius"];
    if (index != NSNotFound && [[live[index] valueForKey:kCIInputRadiusKey] isEqual:radius]) return EW_OK;

    CIFilter *blur = [CIFilter filterWithName:@"CIGaussianBlur"];
    if (!blur) return EW_ERR_NOT_SUPPORTED;
    blur.name = filterName;
    [blur setValue:radius forKey:kCIInputRadiusKey];
    NSMutableArray *next = [live mutableCopy] ?: [NSMutableArray array];
    if (index == NSNotFound) [next addObject:blur];
    else next[index] = blur;
    view.contentFilters = next;
    return EW_OK;
}

// A setter can post several notifications, even closing another window that
// has already disappeared from NSApp.windows. Finish the setter before draining
// and exclude closing windows until all nested focus changes have settled.
static int refresh(NSWindow *changed) {
    if (applying) {
        focusDirty = YES;
        return EW_OK;
    }
    applying = YES;
    focusDirty = !changed;
    int rc = changed ? updateWindow(changed) : EW_OK;
    while (focusDirty && rc == EW_OK) {
        focusDirty = NO;
        for (NSWindow *window in closing.allObjects) unblur(window);
        for (NSWindow *window in NSApp.windows) {
            if ([closing containsObject:window]) continue;
            rc = updateWindow(window);
            if (focusDirty || rc != EW_OK) break;
        }
    }
    closing = nil;
    applying = NO;
    runtimeError = rc;
    return rc;
}

static void orderWindow(NSWindow *window, SEL selector, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))originalOrder)(window, selector, mode, relative);
    if (pthread_main_np() && moduleEnabled) refresh(window);
}

static void focusChanged(NSNotification *note) {
    if (!pthread_main_np() || !moduleEnabled) return;
    NSString *name = note.name;
    if ([name isEqualToString:NSWindowDidUpdateNotification]) {
        refresh(note.object);
        return;
    }
    if ([name isEqualToString:NSApplicationDidBecomeActiveNotification]) appActive = YES;
    else if ([name isEqualToString:NSApplicationDidResignActiveNotification]) appActive = NO;
    else {
        NSWindow *window = note.object;
        BOOL close = [name isEqualToString:NSWindowWillCloseNotification];
        if (close) {
            if (!closing) closing = [NSMutableSet set];
            [closing addObject:window];
        }
        if ([name isEqualToString:NSWindowDidBecomeKeyNotification]) focusKeyWindow = window;
        if ([name isEqualToString:NSWindowDidBecomeMainNotification]) focusMainWindow = window;
        if (window == focusKeyWindow && (close || [name isEqualToString:NSWindowDidResignKeyNotification]))
            focusKeyWindow = nil;
        if (window == focusMainWindow && (close || [name isEqualToString:NSWindowDidResignMainNotification]))
            focusMainWindow = nil;
    }
    refresh(nil);
}

static int moduleInstall(void) {
    int rc = hookClass(NSWindow.class, @selector(orderWindow:relativeTo:), (IMP)orderWindow, &originalOrder);
    if (rc != EW_OK) return rc;
    targets = [NSMapTable weakToStrongObjectsMapTable];
    filterName = [NSString stringWithFormat:@MODULE_ID ".%@", NSUUID.UUID.UUIDString];
    appActive = NSApp.isActive;
    focusKeyWindow = NSApp.keyWindow;
    focusMainWindow = NSApp.mainWindow;
    focusObservers = [NSMutableArray array];
    for (NSString *name in @[NSApplicationDidBecomeActiveNotification, NSApplicationDidResignActiveNotification,
            NSWindowDidBecomeKeyNotification, NSWindowDidResignKeyNotification,
            NSWindowDidBecomeMainNotification, NSWindowDidResignMainNotification,
            NSWindowWillCloseNotification, NSWindowDidUpdateNotification]) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) { focusChanged(note); }];
        [focusObservers addObject:token];
    }
    moduleEnabled = YES;
    return EW_OK;
}

static int stopModule(void) {
    if (applying) return EW_ERR_RUNTIME;
    int rc = canRevertHooks();
    if (rc != EW_OK) return rc;
    moduleEnabled = NO;
    applying = YES;
    for (id token in focusObservers) [NSNotificationCenter.defaultCenter removeObserver:token];
    focusObservers = nil;
    for (NSWindow *window in targets.keyEnumerator.allObjects) unblur(window);
    mfReleaseClaims();
    revertHooks();
    mfDisposeBooleanSetters();
    targets = nil;
    filterName = nil;
    closing = nil;
    focusDirty = NO;
    focusKeyWindow = nil;
    focusMainWindow = nil;
    applying = NO;
    runtimeError = EW_OK;
    return EW_OK;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, "com.apple.TextEdit") && strcmp(target, "com.apple.Preview") &&
        strcmp(target, "com.macfoundry.ecosystem.batch2-fixture")) return EW_ERR_CAPABILITY_DENIED;
    uint64_t caps = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & caps) != caps) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = moduleDefaults();
        return EW_OK;
    });
}

static int updateConfiguration(const char *json, BOOL activating) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (applying) return EW_ERR_RUNTIME;
    if (activating && moduleEnabled) return EW_ERR_ALREADY_ENABLED;
    NSDictionary *next = configuration;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![patch isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in patch) {
            NSNumber *value = patch[key];
            if (!configuration[key] || ![value isKindOfClass:NSNumber.class]) return EW_ERR_INVALID_ARG;
            BOOL boolean = CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID();
            if ([key isEqualToString:@"blurRadius"]) {
                double radius = value.doubleValue;
                if (boolean || !isfinite(radius) || radius < 0 || radius > 20) return EW_ERR_INVALID_ARG;
            } else if (!boolean) return EW_ERR_INVALID_ARG;
        }
        NSMutableDictionary *merged = [configuration mutableCopy];
        [merged addEntriesFromDictionary:patch];
        next = merged;
    } else if (!activating) return EW_ERR_INVALID_ARG;

    if (activating) {
        int rc = moduleInstall();
        if (rc != EW_OK) return rc;
    }
    NSDictionary *previous = configuration;
    configuration = next;
    // A radius change replaces just our filter. Only a target change releases claims.
    int rc = moduleEnabled ? refresh(nil) : EW_OK;
    if (rc != EW_OK) {
        configuration = previous;
        int cleanup = stopModule();
        if (cleanup != EW_OK) return cleanup;
    }
    return rc;
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return updateConfiguration(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return updateConfiguration(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stopModule(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stopModule();
        if (rc == EW_OK) configuration = nil;
        return rc;
    });
}
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

static int writeJSON(NSDictionary *object, char *out, size_t cap) {
    if (!out || !cap) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:object options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = 0;
    return EW_OK;
}

int ew_module_status_v1(char *out, size_t cap) {
    return onMain(^int{
        NSString *state = !configuration ? @"uninitialized" : !moduleEnabled ? @"disabled" :
            runtimeError == EW_OK ? @"enabled" : @"error";
        NSMutableArray *windows = [NSMutableArray array];
        NSUInteger count = 0;
        for (NSWindow *window in NSApp.windows) {
            if (!isDocument(window)) continue;
            NSView *view = [targets objectForKey:window].firstObject;
            NSArray *filters = view.contentFilters;
            NSUInteger index = blurIndex(filters);
            BOOL blurred = index != NSNotFound;
            if (blurred) ++count;
            [windows addObject:@{@"windowNumber":@(window.windowNumber), @"blurred":@(blurred),
                @"blurRadius":blurred ? [filters[index] valueForKey:kCIInputRadiusKey] : @0}];
        }
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@(hookCount),
            @"lastError":@(runtimeError), @"faultCount":@0, @"metrics":@{@"blurredWindowCount":@(count),
            @"windows":windows, @"appActive":@(moduleEnabled ? appActive : NSApp.isActive)}}, out, cap);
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
        return writeJSON(@{@"protocolVersion":@1, @"sdkAbiVersion":@EW_MODULE_SDK_ABI_VERSION, @"moduleId":@MODULE_ID,
            @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"architecture":arch, @"challenge":nonce,
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, cap);
    }
}
