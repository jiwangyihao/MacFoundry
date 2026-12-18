/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#import <CoreImage/CoreImage.h>
#include <dlfcn.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>
#include <ew_module_sdk.h>

#define MODULE_ID "com.macfoundry.window-inverter"
#define MENU_ID MODULE_ID ".toggle"
#define MENU_TITLE "Invert Window Colors"
#define MF_HOOK_CAPACITY 64
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"
#include "../MEMiniMe/BooleanSetters.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC, "Invert document window colors with Core Image")

static NSDictionary *configuration;
static BOOL moduleEnabled, applying, dirty, syncingMenu;
static int runtimeError;
static IMP originalOrder, originalWindowsMenu, originalClick;
static NSMutableArray *observers;
static __weak NSWindow *focusKeyWindow, *focusMainWindow;
static NSMenuItem *command;
static NSButton *router;
static NSString *filterName;
// Keep only the installed view and the distinction between nil and an empty
// filter list. The host can change the filters and both layer requests live.
static NSMapTable<NSWindow *, NSArray *> *targets;
static NSHashTable<NSWindow *> *exceptions;
static NSMutableSet<NSWindow *> *closing;

static int onMain(int (^operation)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return operation(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = operation(); } });
    return result;
}

static BOOL isDocument(NSWindow *window) {
    return window.visible && (window.styleMask & NSWindowStyleMaskTitled) &&
        ![window isKindOfClass:NSPanel.class] && !window.isSheet && window.level == NSNormalWindowLevel;
}

static NSUInteger filterIndex(NSArray<CIFilter *> *filters) {
    for (NSUInteger i = 0; i < filters.count; ++i) {
        if ([filters[i].name isEqualToString:filterName]) return i;
    }
    return NSNotFound;
}

static void restoreWindow(NSWindow *window) {
    NSArray *record = [targets objectForKey:window];
    if (!record) return;
    NSView *view = record[0];
    NSArray *live = view.contentFilters;
    NSUInteger index = filterIndex(live);
    if (index != NSNotFound) {
        if (live.count == 1) {
            view.contentFilters = [record[1] boolValue] ? @[] : nil;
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

static NSView *inversionTarget(NSWindow *window) {
    if (![configuration[@"enabled"] boolValue] || !isDocument(window) ||
        [configuration[@"invertAllWindows"] boolValue] == [exceptions containsObject:window]) return nil;
    NSView *content = window.contentView;
    if ([configuration[@"includeTitlebar"] boolValue]) return content.superview ?: content;
    return content;
}

static int updateWindow(NSWindow *window) {
    NSView *view = inversionTarget(window);
    NSView *previous = [targets objectForKey:window].firstObject;
    if (previous && previous != view) restoreWindow(window);
    if (!view) return EW_OK;

    // Never relinquish an unchanged target, even for a full configuration pass.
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
    if (filterIndex(live) != NSNotFound) return EW_OK;
    CIFilter *invert = [CIFilter filterWithName:@"CIColorInvert"];
    if (!invert) {
        restoreWindow(window);
        return EW_ERR_NOT_SUPPORTED;
    }
    invert.name = filterName;
    view.contentFilters = live.count ? [live arrayByAddingObject:invert] : @[invert];
    return EW_OK;
}

static NSWindow *currentDocument(void) {
    if (isDocument(focusKeyWindow)) return focusKeyWindow;
    return isDocument(focusMainWindow) ? focusMainWindow : nil;
}

static void removeCommand(void) {
    command.action = NULL;
    command.target = nil;
    [command.menu removeItem:command];
    command = nil;
}

static void syncMenu(BOOL reconcileItems) {
    if (syncingMenu || !moduleEnabled) return;
    syncingMenu = YES;
    if (reconcileItems) {
        NSMenu *menu = [configuration[@"enabled"] boolValue] && [configuration[@"addMenuItem"] boolValue]
            ? NSApp.windowsMenu : nil;
        for (NSMenuItem *item in menu.itemArray) {
            if (item != command && ([item.title isEqualToString:@MENU_TITLE] || [item.identifier isEqualToString:@MENU_ID])) {
                menu = nil; // A host command wins, including one added after activation.
                break;
            }
        }
        if (command && (!menu || command.menu != menu)) removeCommand();
        if (menu && !command) {
            // AppKit can cache the strings after the module image is unmapped.
            command = [[NSMenuItem alloc] initWithTitle:[NSString stringWithUTF8String:MENU_TITLE]
                action:NULL keyEquivalent:[NSString stringWithUTF8String:""]];
            command.identifier = [NSString stringWithUTF8String:MENU_ID];
            command.target = router;
            [menu addItem:command];
        }
    }
    if (command) {
        NSWindow *window = currentDocument();
        // Automatic menu validation enables any target that responds to its action.
        SEL action = window ? @selector(performClick:) : NULL;
        if (command.action != action) command.action = action;
        NSControlStateValue state = window && [targets objectForKey:window] ? NSControlStateValueOn : NSControlStateValueOff;
        if (command.state != state) command.state = state;
        if (command.enabled != (window != nil)) command.enabled = window != nil;
    }
    syncingMenu = NO;
}

// Setters can order or close other windows synchronously. Drain those events
// before returning, including closes no longer represented in NSApp.windows.
static int refresh(NSWindow *changed) {
    if (applying) {
        dirty = YES;
        return EW_OK;
    }
    applying = YES;
    // A successful update of an unrelated window cannot clear a failed rollback.
    if (runtimeError != EW_OK) changed = nil;
    int rc = EW_OK;
    do {
        dirty = NO;
        if (changed) {
            rc = updateWindow(changed);
        } else {
            for (NSWindow *window in closing.allObjects) restoreWindow(window);
            for (NSWindow *window in NSApp.windows) {
                if ([closing containsObject:window]) continue;
                rc = updateWindow(window);
                if (dirty || rc != EW_OK) break;
            }
        }
        if (!dirty && rc == EW_OK) syncMenu(!changed);
        changed = nil;
    } while (dirty && rc == EW_OK);
    closing = nil;
    applying = NO;
    runtimeError = rc;
    return rc;
}

// Route only our own menu item through a private button. No registered
// Objective-C class, global key monitor or queued action survives teardown.
static void performClick(id receiver, SEL selector, id sender) {
    if (!pthread_main_np() || receiver != router) {
        ((void (*)(id, SEL, id))originalClick)(receiver, selector, sender);
        return;
    }
    if (!moduleEnabled || applying || syncingMenu || sender != command || !command.menu) return;
    NSWindow *window = currentDocument();
    if (!window) return;
    if ([exceptions containsObject:window]) [exceptions removeObject:window];
    else [exceptions addObject:window];
    refresh(window);
}

static void setWindowsMenu(NSApplication *app, SEL selector, NSMenu *menu) {
    ((void (*)(NSApplication *, SEL, NSMenu *))originalWindowsMenu)(app, selector, menu);
    if (pthread_main_np() && app == NSApp) syncMenu(YES);
}

static void orderWindow(NSWindow *window, SEL selector, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))originalOrder)(window, selector, mode, relative);
    if (pthread_main_np() && moduleEnabled) refresh(window);
}

static void windowChanged(NSNotification *note) {
    if (!pthread_main_np() || !moduleEnabled) return;
    NSWindow *window = note.object;
    NSString *name = note.name;
    BOOL close = [name isEqualToString:NSWindowWillCloseNotification];
    if ([name isEqualToString:NSWindowDidBecomeKeyNotification]) focusKeyWindow = window;
    if ([name isEqualToString:NSWindowDidBecomeMainNotification]) focusMainWindow = window;
    if (focusKeyWindow == window && (close || [name isEqualToString:NSWindowDidResignKeyNotification])) focusKeyWindow = nil;
    if (focusMainWindow == window && (close || [name isEqualToString:NSWindowDidResignMainNotification])) focusMainWindow = nil;
    if (close) {
        [exceptions removeObject:window];
        if (!closing) closing = [NSMutableSet set];
        [closing addObject:window];
    }
    refresh(close ? nil : window);
}

static int hookImplementation(Class cls, SEL selector, IMP replacement, IMP *previous) {
    Method method = class_getInstanceMethod(cls, selector);
    if (!method) return EW_ERR_NOT_SUPPORTED;
    while (class_getSuperclass(cls) && class_getInstanceMethod(class_getSuperclass(cls), selector) == method)
        cls = class_getSuperclass(cls);
    return hookClass(cls, selector, replacement, previous);
}

static int installModule(void) {
    int rc = canRevertHooks();
    if (rc != EW_OK) return rc;
    rc = hookClass(NSWindow.class, @selector(orderWindow:relativeTo:), (IMP)orderWindow, &originalOrder);
    if (!rc) rc = hookImplementation(object_getClass(NSApp), @selector(setWindowsMenu:),
                                     (IMP)setWindowsMenu, &originalWindowsMenu);
    if (!rc) rc = hookImplementation(NSButton.class, @selector(performClick:), (IMP)performClick, &originalClick);
    if (rc != EW_OK) return rc;
    router = [NSButton new];
    filterName = [NSString stringWithFormat:@MODULE_ID ".%@", NSUUID.UUID.UUIDString];
    targets = [NSMapTable weakToStrongObjectsMapTable];
    exceptions = [NSHashTable weakObjectsHashTable];
    focusKeyWindow = NSApp.keyWindow;
    focusMainWindow = NSApp.mainWindow;
    observers = [NSMutableArray array];
    NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
    for (NSString *name in @[NSWindowDidBecomeKeyNotification, NSWindowDidResignKeyNotification,
            NSWindowDidBecomeMainNotification, NSWindowDidResignMainNotification,
            NSWindowWillCloseNotification, NSWindowDidUpdateNotification]) {
        [observers addObject:[center addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) { windowChanged(note); }]];
    }
    for (NSString *name in @[NSMenuDidAddItemNotification, NSMenuDidRemoveItemNotification, NSMenuDidChangeItemNotification]) {
        [observers addObject:[center addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *note) {
            if (pthread_main_np() && note.object == NSApp.windowsMenu) syncMenu(YES);
        }]];
    }
    moduleEnabled = YES;
    return EW_OK;
}

static int stopModule(void) {
    if (applying || syncingMenu) return EW_ERR_RUNTIME;
    int rc = canRevertHooks();
    if (rc != EW_OK) return rc;
    moduleEnabled = NO;
    applying = YES;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    removeCommand();
    router = nil;
    for (NSWindow *window in targets.keyEnumerator.allObjects) restoreWindow(window);
    mfReleaseClaims();
    revertHooks();
    mfDisposeBooleanSetters();
    targets = nil;
    exceptions = nil;
    closing = nil;
    focusKeyWindow = nil;
    focusMainWindow = nil;
    filterName = nil;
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
        configuration = @{@"enabled":@YES, @"includeTitlebar":@YES, @"invertAllWindows":@YES, @"addMenuItem":@YES};
        return EW_OK;
    });
}

static int updateConfiguration(const char *json, BOOL activating) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (applying || syncingMenu) return EW_ERR_RUNTIME;
    if (activating && moduleEnabled) return EW_ERR_ALREADY_ENABLED;
    if (!activating && canRevertHooks() != EW_OK) return EW_ERR_RUNTIME;
    NSDictionary *next = configuration;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![patch isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in patch) {
            id value = patch[key];
            if (!configuration[key] || CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID())
                return EW_ERR_INVALID_ARG;
        }
        NSMutableDictionary *merged = [configuration mutableCopy];
        [merged addEntriesFromDictionary:patch];
        next = merged;
    } else if (!activating) return EW_ERR_INVALID_ARG;

    // Keep the old weak table intact until the entire mode change succeeds.
    NSHashTable<NSWindow *> *previousExceptions = exceptions;
    NSDictionary *previous = configuration;
    int rc = activating ? installModule() : EW_OK;
    if (rc == EW_OK) {
        if (previousExceptions && ![next[@"invertAllWindows"] isEqual:previous[@"invertAllWindows"]])
            exceptions = [NSHashTable weakObjectsHashTable];
        configuration = next;
        if (moduleEnabled) rc = refresh(nil);
    }
    if (rc == EW_OK) return EW_OK;

    configuration = previous;
    if (!activating) exceptions = previousExceptions;
    // Only a failed activation owns a new installation. A live update must
    // restore the old selection without tearing down the running module.
    int rollback = activating ? stopModule() : refresh(nil);
    if (rollback != EW_OK) {
        runtimeError = rollback;
        return rollback;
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
        NSString *state = !configuration ? @"uninitialized" : runtimeError != EW_OK ? @"error" :
            moduleEnabled ? @"enabled" : @"disabled";
        NSMutableArray *windows = [NSMutableArray array];
        NSUInteger count = 0;
        for (NSWindow *window in NSApp.windows) {
            if (!isDocument(window)) continue;
            NSView *view = [targets objectForKey:window].firstObject;
            BOOL inverted = filterIndex(view.contentFilters) != NSNotFound;
            if (inverted) ++count;
            [windows addObject:@{@"windowNumber":@(window.windowNumber), @"inverted":@(inverted)}];
        }
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@(hookCount),
            @"lastError":@(runtimeError), @"faultCount":@0, @"metrics":@{@"invertedWindowCount":@(count),
            @"windows":windows, @"menuItemInstalled":@(command.menu != nil)}}, out, cap);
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
