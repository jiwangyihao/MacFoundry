/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#import <CoreImage/CoreImage.h>
#import <QuartzCore/QuartzCore.h>
#include <dlfcn.h>
#include <math.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>
#include <ew_module_sdk.h>

#define MODULE_ID "com.macfoundry.window-blur"
#define TARGET_ID "com.apple.Terminal"
#define FIXTURE_ID "com.macfoundry.ecosystem.batch2-fixture"
#define MF_HOOK_CAPACITY 64
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"
#include "../MEMiniMe/BooleanSetters.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", TARGET_ID,
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC, "Filter Terminal window content with Core Image")

static NSDictionary *configuration;
static BOOL enabled, applying, dirty, appActive;
static int lastError;
static IMP previousOrder;
static struct { IMP previous, replacement; } filterSetters[MF_HOOK_CAPACITY];
static size_t filterSetterCount;
static NSMutableArray *observers;
static __weak NSWindow *wbKeyWindow, *wbMainWindow;
static NSHashTable<NSWindow *> *closing;
// Keep the exact view/layer pair even if the host replaces its content view.
// A layer entry also records whether the host requested nil or an empty list.
static NSMapTable<NSWindow *, NSArray *> *targets;
static NSMapTable<CALayer *, NSNumber *> *hostArrays;
static NSString *blurName, *colorName;

static int onMain(int (^operation)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return operation(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = operation(); } });
    return result;
}

static BOOL named(id filter, NSString *name) {
    return [filter isKindOfClass:CIFilter.class] && [[filter name] isEqualToString:name];
}

// Core Animation can copy filters. Match our per-install names, never a CI class
// or a saved index: the host may reorder, replace or extend the live chain.
static NSArray *hostFilters(NSArray *live, BOOL keepArray) {
    NSMutableArray *remaining = nil;
    for (NSUInteger i = live.count; i > 0; --i) {
        id filter = live[i - 1];
        if (!named(filter, blurName) && !named(filter, colorName)) continue;
        if (!remaining) remaining = [live mutableCopy];
        [remaining removeObjectAtIndex:i - 1];
    }
    if (!remaining) return live;
    return remaining.count || keepArray ? remaining : nil;
}

static BOOL currentEffects(NSArray *live) {
    NSUInteger end = live.count;
    NSNumber *saturation = configuration[@"saturation"], *radius = configuration[@"radius"];
    if (saturation.doubleValue != 1) {
        if (!end || !named(live[--end], colorName) ||
            [[live[end] valueForKey:kCIInputSaturationKey] floatValue] != saturation.floatValue) return NO;
    }
    if (radius.doubleValue > 0) {
        if (!end || !named(live[--end], blurName) ||
            [[live[end] valueForKey:kCIInputRadiusKey] floatValue] != radius.floatValue) return NO;
    }
    for (NSUInteger i = 0; i < end; ++i)
        if (named(live[i], blurName) || named(live[i], colorName)) return NO;
    return YES;
}

static NSArray *withEffects(NSArray *host) {
    NSMutableArray *result = [host mutableCopy] ?: [NSMutableArray array];
    NSNumber *radius = configuration[@"radius"], *saturation = configuration[@"saturation"];
    if (radius.doubleValue > 0) {
        CIFilter *blur = [CIFilter filterWithName:@"CIGaussianBlur"];
        blur.name = blurName;
        [blur setValue:radius forKey:kCIInputRadiusKey];
        [result addObject:blur];
    }
    if (saturation.doubleValue != 1) {
        CIFilter *color = [CIFilter filterWithName:@"CIColorControls"];
        color.name = colorName;
        [color setValue:saturation forKey:kCIInputSaturationKey];
        [result addObject:color];
    }
    return result;
}

// Intercept the setter the backing layer actually dispatches to. An override
// need not call super, and an inherited implementation must only be hooked once.
static int ensureFiltersSetter(CALayer *layer) {
    SEL setter = @selector(setFilters:);
    Class owner = object_getClass(layer);
    Method method = class_getInstanceMethod(owner, setter);
    while (owner != CALayer.class && method == class_getInstanceMethod(class_getSuperclass(owner), setter))
        owner = class_getSuperclass(owner);
    for (size_t i = 0; i < hookCount; ++i)
        if (hooks[i].cls == owner && hooks[i].selector == setter) return EW_OK;
    if (hookCount == MF_HOOK_CAPACITY) return EW_ERR_NOT_SUPPORTED;
    IMP *previous = &filterSetters[filterSetterCount].previous;
    IMP replacement = imp_implementationWithBlock(^(CALayer *receiver, NSArray *filters) {
        if (pthread_main_np() && enabled && [hostArrays objectForKey:receiver] && !currentEffects(filters)) {
            NSArray *host = hostFilters(filters, YES);
            [hostArrays setObject:[NSNumber numberWithBool:host != nil] forKey:receiver];
            filters = withEffects(host);
        }
        ((void (*)(CALayer *, SEL, NSArray *))*previous)(receiver, setter, filters);
    });
    int rc = hookClass(owner, setter, replacement, previous);
    if (rc == EW_OK) filterSetters[filterSetterCount++].replacement = replacement;
    else imp_removeBlock(replacement);
    return rc;
}

static void releaseView(NSView *view) {
    mfReleaseProperty(view, @selector(layerUsesCoreImageFilters));
    mfReleaseProperty(view, @selector(wantsLayer));
}

static void restoreWindow(NSWindow *window) {
    NSArray *pair = [targets objectForKey:window];
    if (!pair) return;
    CALayer *layer = pair[1];
    BOOL keepArray = [[hostArrays objectForKey:layer] boolValue];
    [hostArrays removeObjectForKey:layer];
    [targets removeObjectForKey:window];
    NSArray *live = layer.filters;
    NSArray *host = hostFilters(live, keepArray);
    if (host != live) layer.filters = host;
    releaseView(pair[0]);
}

static BOOL eligible(NSWindow *window) {
    NSWindowStyleMask style = window.styleMask;
    return window.visible && window.level == NSNormalWindowLevel && (style & NSWindowStyleMaskTitled) &&
        !(style & NSWindowStyleMaskDocModalWindow) && !window.isSheet && !window.sheetParent &&
        ![window isKindOfClass:NSPanel.class] && ![closing containsObject:window];
}

static int updateWindow(NSWindow *window, BOOL resync) {
    BOOL focused = appActive && (window == wbKeyWindow || window == wbMainWindow);
    BOOL neutral = [configuration[@"radius"] doubleValue] == 0 && [configuration[@"saturation"] doubleValue] == 1;
    NSView *view = !neutral && eligible(window) && !(focused && [configuration[@"onlyWhenUnfocused"] boolValue])
        ? window.contentView : nil;
    NSArray *pair = [targets objectForKey:window];
    if (pair && (view != pair[0] || view.layer != pair[1])) {
        restoreWindow(window);
        pair = nil;
    }
    // Stable window updates (including cursor blinks) need no filter reads:
    // the concrete setter maintains the chain between configuration/focus changes.
    if (!view || (pair && !resync)) return EW_OK;
    CALayer *layer = pair[1];
    if (!pair) {
        int rc = mfEnsureBooleanSetter(view, @selector(wantsLayer), @selector(setWantsLayer:));
        if (rc != EW_OK) return rc;
        rc = mfEnsureBooleanSetter(view, @selector(layerUsesCoreImageFilters), @selector(setLayerUsesCoreImageFilters:));
        if (rc != EW_OK) return rc;
        mfClaimBits(view, @selector(wantsLayer), @selector(setWantsLayer:), 0, 1);
        mfClaimBits(view, @selector(layerUsesCoreImageFilters), @selector(setLayerUsesCoreImageFilters:), 0, 1);
        layer = view.layer;
        rc = layer ? ensureFiltersSetter(layer) : EW_ERR_NOT_SUPPORTED;
        if (rc != EW_OK) { releaseView(view); return rc; }
    }
    NSArray *live = layer.filters;
    if (!pair) {
        [targets setObject:@[view, layer] forKey:window];
        [hostArrays setObject:[NSNumber numberWithBool:live != nil] forKey:layer];
    }
    if (!currentEffects(live)) layer.filters = withEffects(hostFilters(live, YES));
    return EW_OK;
}

// A setter can post focus notifications or close another window synchronously.
// Finish it first; closed windows may already be absent from NSApp.windows.
static int refresh(NSWindow *changed) {
    if (applying) { dirty = YES; return EW_OK; }
    applying = YES;
    dirty = !changed;
    int rc = changed ? updateWindow(changed, NO) : EW_OK;
    while (dirty) {
        dirty = NO;
        for (NSWindow *window in closing.allObjects) restoreWindow(window);
        for (NSWindow *window in NSApp.windows) {
            if (dirty) break;
            int result = updateWindow(window, YES);
            if (result != EW_OK) rc = result;
        }
    }
    applying = NO;
    lastError = rc;
    return rc;
}

static void orderWindow(NSWindow *window, SEL cmd, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))previousOrder)(window, cmd, mode, relative);
    if (!pthread_main_np() || !enabled) return;
    if (mode != NSWindowOut) [closing removeObject:window];
    refresh(window);
}

static void windowEvent(NSNotification *note) {
    if (!pthread_main_np() || !enabled) return;
    NSString *name = note.name;
    if ([name isEqual:NSWindowDidUpdateNotification]) { refresh(note.object); return; }
    if ([name isEqual:NSApplicationDidBecomeActiveNotification]) appActive = YES;
    else if ([name isEqual:NSApplicationDidResignActiveNotification]) appActive = NO;
    else {
        NSWindow *window = note.object;
        BOOL closed = [name isEqual:NSWindowWillCloseNotification];
        if ([name isEqual:NSWindowDidBecomeKeyNotification]) wbKeyWindow = window;
        if ([name isEqual:NSWindowDidBecomeMainNotification]) wbMainWindow = window;
        if (window == wbKeyWindow && (closed || [name isEqual:NSWindowDidResignKeyNotification])) wbKeyWindow = nil;
        if (window == wbMainWindow && (closed || [name isEqual:NSWindowDidResignMainNotification])) wbMainWindow = nil;
        if (closed) {
            [closing addObject:window];
            refresh(window);
            return;
        }
    }
    if ([configuration[@"onlyWhenUnfocused"] boolValue]) refresh(nil);
}

static int install(void) {
    int rc = hookClass(NSWindow.class, @selector(orderWindow:relativeTo:), (IMP)orderWindow, &previousOrder);
    if (rc != EW_OK) return rc;
    targets = [NSMapTable weakToStrongObjectsMapTable];
    hostArrays = [NSMapTable weakToStrongObjectsMapTable];
    closing = [NSHashTable weakObjectsHashTable];
    NSString *token = NSUUID.UUID.UUIDString;
    blurName = [NSString stringWithFormat:@MODULE_ID ".%@.blur", token];
    colorName = [NSString stringWithFormat:@MODULE_ID ".%@.color", token];
    appActive = NSApp.isActive;
    wbKeyWindow = NSApp.keyWindow;
    wbMainWindow = NSApp.mainWindow;
    observers = [NSMutableArray array];
    for (NSNotificationName name in @[NSApplicationDidBecomeActiveNotification, NSApplicationDidResignActiveNotification,
            NSWindowDidBecomeKeyNotification, NSWindowDidResignKeyNotification,
            NSWindowDidBecomeMainNotification, NSWindowDidResignMainNotification,
            NSWindowWillCloseNotification, NSWindowDidUpdateNotification]) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) { windowEvent(note); }];
        [observers addObject:token];
    }
    enabled = YES;
    return EW_OK;
}

static int stopModule(void) {
    if (applying) return EW_ERR_RUNTIME;
    applying = YES;
    enabled = NO;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    for (NSWindow *window in targets.keyEnumerator.allObjects) restoreWindow(window);
    mfReleaseClaims();
    targets = nil;
    hostArrays = nil;
    closing = nil;
    wbKeyWindow = nil;
    wbMainWindow = nil;
    blurName = nil;
    colorName = nil;
    // A foreign IMP may still call us. Leave only inert forwarding hooks until
    // the owner restores the chain and the loader retries disable or unload.
    lastError = canRevertHooks();
    if (lastError == EW_OK) {
        revertHooks();
        while (filterSetterCount) imp_removeBlock(filterSetters[--filterSetterCount].replacement);
        mfDisposeBooleanSetters();
    }
    applying = NO;
    return lastError;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    uint64_t caps = ew_module_descriptor_v1()->capabilities;
    if ((strcmp(target, TARGET_ID) && strcmp(target, FIXTURE_ID)) ||
        (ctx->granted_capabilities & caps) != caps) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = @{@"radius":[NSNumber numberWithDouble:6], @"saturation":[NSNumber numberWithDouble:1],
                          @"onlyWhenUnfocused":[NSNumber numberWithBool:NO]};
        return EW_OK;
    });
}

static int updateConfiguration(const char *json, BOOL activate) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (applying || (!enabled && hookCount)) return EW_ERR_RUNTIME;
    if (activate && enabled) return EW_ERR_ALREADY_ENABLED;
    NSDictionary *previous = configuration;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![patch isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in patch) {
            NSNumber *value = patch[key];
            if (!previous[key] || ![value isKindOfClass:NSNumber.class]) return EW_ERR_INVALID_ARG;
            BOOL boolean = CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID();
            if ([key isEqual:@"onlyWhenUnfocused"]) {
                if (!boolean) return EW_ERR_INVALID_ARG;
            } else {
                double number = value.doubleValue;
                double limit = [key isEqual:@"radius"] ? 24 : 2;
                if (boolean || !isfinite(number) || number < 0 || number > limit) return EW_ERR_INVALID_ARG;
            }
        }
        NSMutableDictionary *next = [previous mutableCopy];
        [next addEntriesFromDictionary:patch];
        configuration = next;
    } else if (!activate) return EW_ERR_INVALID_ARG;
    int rc = activate ? install() : EW_OK;
    if (rc == EW_OK && enabled) rc = refresh(nil);
    if (rc != EW_OK) {
        configuration = previous;
        int rollback = activate ? stopModule() : refresh(nil);
        if (rollback != EW_OK) return rollback;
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
        NSString *state = !configuration ? @"uninitialized" : lastError != EW_OK ? @"error" :
            enabled ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@(hookCount),
            @"lastError":@(lastError), @"faultCount":@0, @"metrics":@{@"filteredWindowCount":@(targets.count),
            @"appActive":@(enabled ? appActive : NSApp.isActive)}}, out, cap);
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
