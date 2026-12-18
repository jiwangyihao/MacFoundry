/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>

#define MODULE_ID "com.macfoundry.light-win"
#define TARGET_ID "com.apple.Terminal"
#define FIXTURE_ID "com.macfoundry.ecosystem.batch2-fixture"
#define MF_HOOK_CAPACITY 64
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"
#include "../MEMiniMe/BooleanSetters.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", TARGET_ID,
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "Full-size, shadowless Terminal windows with background dragging and native tabs")

static BOOL initialized, enabled, applying;
static int lastError;
static NSDictionary *configuration;
static NSMutableArray *observers;
static NSHashTable<NSWindow *> *enteringFullScreen;
static NSMapTable<NSWindow *, NSHashTable<NSButton *> *> *windowButtons;
// A live scalar record survives the proxy view being discarded, without retaining the view.
static NSMapTable<NSWindow *, NSDictionary *> *proxyRequests;
static IMP originalOrder;
static struct { IMP previous, replacement; } wordSetters[MF_HOOK_CAPACITY];
static size_t wordSetterCount;

static int onMain(int (^operation)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return operation(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = operation(); } });
    return result;
}

static void updateWindow(NSWindow *window, NSNotificationName event);

static void hideTitle(NSWindow *window) {
    mfClaimBits(window, @selector(titleVisibility), @selector(setTitleVisibility:), NSUIntegerMax, NSWindowTitleHidden);
}

static void finishHiddenTitlebar(NSWindow *window) {
    [window layoutIfNeeded];
    if (!window.representedURL || ![window standardWindowButton:NSWindowDocumentIconButton]) return;

    // On Sequoia a restored proxy can survive layout until the zoom button checks
    // full-screen eligibility. Validate now so AppKit detaches it before the
    // vibrancy pass enumerates the titlebar's subviews, without changing Spaces.
    NSMenuItem *toggle = [[NSMenuItem alloc] initWithTitle:@"" action:@selector(toggleFullScreen:) keyEquivalent:@""];
    [window validateUserInterfaceItem:toggle];
}

static NSButton *restoreDocumentProxy(NSWindow *window) {
    NSURL *url = window.representedURL;
    if (!url || window.titleVisibility != NSWindowTitleVisible || !(window.styleMask & NSWindowStyleMaskTitled))
        return nil;
    [window layoutIfNeeded];
    NSButton *proxy = [window standardWindowButton:NSWindowDocumentIconButton];
    if (proxy) return proxy;

    // Sequoia may discard the proxy and leave it missing after layout. Rebind the URL
    // without letting a derived filename replace Terminal's title.
    NSString *title = [window.title copy];
    @try { window.representedURL = nil; }
    @finally {
        window.representedURL = url;
        if (![window.title isEqualToString:title]) window.title = title;
    }
    [window layoutIfNeeded];
    return [window standardWindowButton:NSWindowDocumentIconButton];
}

// Hook the actual implementation, including overrides that short-circuit same-value requests.
static int ensureWordSetter(NSWindow *window, SEL getter, SEL setter) {
    Class owner = object_getClass(window);
    Method method = class_getInstanceMethod(owner, setter);
    while (owner != NSWindow.class && method == class_getInstanceMethod(class_getSuperclass(owner), setter))
        owner = class_getSuperclass(owner);
    for (size_t i = 0; i < hookCount; ++i)
        if (hooks[i].cls == owner && hooks[i].selector == setter) return EW_OK;
    if (hookCount == MF_HOOK_CAPACITY) return EW_ERR_NOT_SUPPORTED;
    IMP *previous = &wordSetters[wordSetterCount].previous;
    IMP replacement = imp_implementationWithBlock(^(NSWindow *receiver, NSUInteger requested) {
        NSUInteger effective = mfBeginRequest(receiver, getter, requested);
        // AppKit needs a visible title when the host puts Titled back to rebuild a URL proxy.
        BOOL rebuilding = getter == @selector(styleMask) && pthread_main_np() && !applying &&
            (effective & NSWindowStyleMaskTitled) && !(receiver.styleMask & NSWindowStyleMaskTitled) &&
            [windowButtons objectForKey:receiver] && receiver.representedURL;
        @try {
            if (rebuilding) {
                applying = YES;
                mfReleaseProperty(receiver, @selector(titleVisibility));
            }
            ((void (*)(NSWindow *, SEL, NSUInteger))*previous)(receiver, setter, effective);
            if (rebuilding) {
                restoreDocumentProxy(receiver);
                if (![windowButtons objectForKey:receiver]) return;
                // Hiding the rebuilt title invalidates the visible-title layout above.
                // Keep synchronous layout notifications under the same applying guard.
                hideTitle(receiver);
                finishHiddenTitlebar(receiver);
            }
        } @finally {
            mfEndRequest(receiver, getter);
            if (rebuilding) applying = NO;
        }
        if (rebuilding) updateWindow(receiver, nil);
    });
    int rc = hookClass(owner, setter, replacement, previous);
    if (rc == EW_OK) wordSetters[wordSetterCount++].replacement = replacement;
    else imp_removeBlock(replacement);
    return rc;
}

static int claimFlag(id object, SEL getter, SEL setter, BOOL value) {
    int rc = mfEnsureBooleanSetter(object, getter, setter);
    if (rc == EW_OK) mfClaimBits(object, getter, setter, !value, value);
    return rc;
}

static int hideButtons(NSWindow *window, NSHashTable<NSButton *> *buttons) {
    static const NSWindowButton kinds[] = {NSWindowCloseButton, NSWindowMiniaturizeButton,
                                           NSWindowZoomButton, NSWindowDocumentIconButton};
    for (size_t i = 0; i < sizeof(kinds) / sizeof(kinds[0]); ++i) {
        NSButton *button = [window standardWindowButton:kinds[i]];
        if (!button || (button.hidden && [buttons containsObject:button])) continue;
        int rc = claimFlag(button, @selector(isHidden), @selector(setHidden:), YES);
        if (rc != EW_OK) return rc;
        [buttons addObject:button];
        if (kinds[i] == NSWindowDocumentIconButton) {
            NSDictionary *prior = [proxyRequests objectForKey:window];
            NSDictionary *state = objc_getAssociatedObject(button, mfScalarKey(@selector(isHidden)));
            // Transfer the last host preference, not the replacement view's initial hidden value.
            if (prior && prior != state) button.hidden = [prior[MF_FIELD("requested")] boolValue];
            [proxyRequests setObject:state forKey:window];
        }
    }
    return EW_OK;
}

static int hideChrome(NSWindow *window) {
    NSHashTable *buttons = [windowButtons objectForKey:window];
    if (!buttons) {
        buttons = [NSHashTable weakObjectsHashTable];
        [windowButtons setObject:buttons forKey:window];
        int rc = ensureWordSetter(window, @selector(styleMask), @selector(setStyleMask:));
        if (rc == EW_OK) rc = ensureWordSetter(window, @selector(titleVisibility), @selector(setTitleVisibility:));
        if (rc == EW_OK) rc = hideButtons(window, buttons);
        if (rc != EW_OK) return rc;
        // Add only FullSizeContentView: native resizing, key-window behavior and tabs need Titled.
        mfClaimBits(window, @selector(styleMask), @selector(setStyleMask:), 0, NSWindowStyleMaskFullSizeContentView);
        hideTitle(window);
        rc = claimFlag(window, @selector(titlebarAppearsTransparent), @selector(setTitlebarAppearsTransparent:), YES);
        if (rc != EW_OK) return rc;
        finishHiddenTitlebar(window);
    }
    return hideButtons(window, buttons);
}

static void releaseChrome(NSWindow *window) {
    NSHashTable *buttons = [windowButtons objectForKey:window];
    if (!buttons) return;
    NSNumber *hidden = [proxyRequests objectForKey:window][MF_FIELD("requested")];
    [proxyRequests removeObjectForKey:window];
    [windowButtons removeObjectForKey:window];
    // Restore visibility before the style change creates the new titlebar.
    mfReleaseProperty(window, @selector(titleVisibility));
    mfReleaseProperty(window, @selector(titlebarAppearsTransparent));
    mfReleaseProperty(window, @selector(styleMask));
    for (NSButton *button in buttons.allObjects) mfReleaseProperty(button, @selector(isHidden));
    NSButton *proxy = restoreDocumentProxy(window);
    if (proxy && hidden && ![buttons containsObject:proxy] && proxy.hidden != hidden.boolValue)
        proxy.hidden = hidden.boolValue;
}

static void releaseWindow(NSWindow *window) {
    releaseChrome(window);
    mfReleaseProperty(window, @selector(tabbingMode));
    mfReleaseProperty(window, @selector(isMovableByWindowBackground));
    mfReleaseProperty(window, @selector(hasShadow));
}

static BOOL eligible(NSWindow *window) {
    NSWindowStyleMask mask = window.styleMask;
    return ![window isKindOfClass:NSPanel.class] && !window.isSheet && window.level == NSNormalWindowLevel &&
        (mask & NSWindowStyleMaskTitled) && !(mask & NSWindowStyleMaskFullScreen) &&
        ![enteringFullScreen containsObject:window];
}

static int applyWindow(NSWindow *window, BOOL reconfigure) {
    NSSet *owned = [mfProperties objectForKey:window];
    if (!eligible(window)) {
        if (owned.count) releaseWindow(window);
        return EW_OK;
    }
    // Opting out of native tabbing must not dismantle an existing group or change its selection.
    BOOL disallowTabs = ![configuration[@"preserveTabs"] boolValue] && window.tabbedWindows.count < 2;
    if (!reconfigure && owned.count && disallowTabs == [owned containsObject:@"tabbingMode"]) {
        // On a routine display update only the titlebar views may have been replaced.
        NSHashTable *buttons = [windowButtons objectForKey:window];
        return buttons ? hideButtons(window, buttons) : EW_OK;
    }
    int rc = EW_OK;
    if ([configuration[@"borderless"] boolValue]) rc = hideChrome(window);
    else releaseChrome(window);
    if (rc != EW_OK) return rc;
    if (disallowTabs) {
        rc = ensureWordSetter(window, @selector(tabbingMode), @selector(setTabbingMode:));
        if (rc != EW_OK) return rc;
        mfClaimBits(window, @selector(tabbingMode), @selector(setTabbingMode:), NSUIntegerMax, NSWindowTabbingModeDisallowed);
    } else mfReleaseProperty(window, @selector(tabbingMode));
    if ([configuration[@"movableByBackground"] boolValue])
        rc = claimFlag(window, @selector(isMovableByWindowBackground), @selector(setMovableByWindowBackground:), YES);
    else mfReleaseProperty(window, @selector(isMovableByWindowBackground));
    if (rc != EW_OK) return rc;
    if ([configuration[@"shadowless"] boolValue])
        return claimFlag(window, @selector(hasShadow), @selector(setHasShadow:), NO);
    mfReleaseProperty(window, @selector(hasShadow));
    return EW_OK;
}

static void updateWindow(NSWindow *window, NSNotificationName event) {
    if (!pthread_main_np() || !enabled || applying || ![window isKindOfClass:NSWindow.class]) return;
    applying = YES;
    if ([event isEqual:NSWindowWillCloseNotification] || [event isEqual:NSWindowWillEnterFullScreenNotification]) {
        if ([event isEqual:NSWindowWillEnterFullScreenNotification]) [enteringFullScreen addObject:window];
        else [enteringFullScreen removeObject:window];
        releaseWindow(window);
    } else {
        if ([event isEqual:NSWindowDidEnterFullScreenNotification] || [event isEqual:NSWindowDidExitFullScreenNotification])
            [enteringFullScreen removeObject:window];
        int rc = applyWindow(window, NO);
        if (rc != EW_OK) { releaseWindow(window); lastError = rc; }
    }
    applying = NO;
}

static void orderWindow(NSWindow *window, SEL cmd, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))originalOrder)(window, cmd, mode, relative);
    if (mode != NSWindowOut) updateWindow(window, nil);
}

static int install(void) {
    int rc = hookClass(NSWindow.class, @selector(orderWindow:relativeTo:), (IMP)orderWindow, &originalOrder);
    if (rc != EW_OK) return rc;
    observers = [NSMutableArray array];
    enteringFullScreen = [NSHashTable weakObjectsHashTable];
    windowButtons = [NSMapTable weakToStrongObjectsMapTable];
    proxyRequests = [NSMapTable weakToStrongObjectsMapTable];
    for (NSNotificationName name in @[NSWindowDidUpdateNotification, NSWindowDidBecomeKeyNotification,
            NSWindowWillCloseNotification, NSWindowWillEnterFullScreenNotification,
            NSWindowDidEnterFullScreenNotification, NSWindowDidExitFullScreenNotification]) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) { updateWindow(note.object, note.name); }];
        [observers addObject:token];
    }
    enabled = YES;
    return EW_OK;
}

static int stop(void) {
    enabled = NO;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    enteringFullScreen = nil;
    for (NSWindow *window in windowButtons.keyEnumerator.allObjects) releaseChrome(window);
    windowButtons = nil;
    proxyRequests = nil;
    mfReleaseClaims();
    // Refuse dlclose if a foreign replacement still depends on our predecessor chain.
    lastError = canRevertHooks();
    if (lastError != EW_OK) return lastError;
    revertHooks();
    while (wordSetterCount) imp_removeBlock(wordSetters[--wordSetterCount].replacement);
    mfDisposeBooleanSetters();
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
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:[NSString stringWithUTF8String:target]])
            return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        NSNumber *on = [NSNumber numberWithBool:YES];
        configuration = @{@"borderless":on, @"shadowless":on, @"movableByBackground":on, @"preserveTabs":on};
        initialized = YES;
        return EW_OK;
    });
}

static int applyWindows(BOOL rollingBack) {
    int error = EW_OK;
    for (NSWindow *window in NSApp.windows) {
        int rc = applyWindow(window, YES);
        if (rc == EW_OK) continue;
        releaseWindow(window);
        if (!rollingBack) return rc;
        error = rc;
    }
    return error;
}

static int configure(const char *json, BOOL activate) {
    if (!initialized) return EW_ERR_NOT_INITIALIZED;
    if (activate && enabled) return EW_ERR_ALREADY_ENABLED;
    if (!enabled && lastError != EW_OK) return lastError;
    NSDictionary *previous = configuration;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![patch isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in patch) {
            if (!previous[key] || CFGetTypeID((__bridge CFTypeRef)patch[key]) != CFBooleanGetTypeID())
                return EW_ERR_INVALID_ARG;
        }
        if (patch.count) {
            NSMutableDictionary *next = [previous mutableCopy];
            [next addEntriesFromDictionary:patch];
            configuration = next;
        }
    } else if (!activate) return EW_ERR_INVALID_ARG;
    if (!activate && !enabled) return EW_OK;
    applying = YES;
    int rc = activate ? install() : EW_OK;
    if (rc == EW_OK) rc = applyWindows(NO);
    if (rc != EW_OK) {
        configuration = previous;
        lastError = activate ? stop() : applyWindows(YES);
        if (lastError != EW_OK) rc = lastError;
    } else lastError = EW_OK;
    applying = NO;
    return rc;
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
        NSMutableArray *windows = [NSMutableArray array];
        for (NSWindow *window in NSApp.windows) {
            if (!window.visible || !eligible(window)) continue;
            NSUInteger hidden = 0;
            for (NSWindowButton kind = NSWindowCloseButton; kind <= NSWindowZoomButton; ++kind)
                hidden += [window standardWindowButton:kind].hidden;
            NSButton *icon = [window standardWindowButton:NSWindowDocumentIconButton];
            [windows addObject:@{@"windowNumber":@(window.windowNumber), @"styleMask":@(window.styleMask),
                @"titleVisibility":@(window.titleVisibility), @"titlebarAppearsTransparent":@(window.titlebarAppearsTransparent),
                @"movableByWindowBackground":@(window.movableByWindowBackground), @"hasShadow":@(window.hasShadow),
                @"tabbingMode":@(window.tabbingMode), @"hiddenButtons":@(hidden), @"documentIconHidden":@(!icon || icon.hidden)}];
        }
        NSString *state = !initialized ? @"uninitialized" : lastError != EW_OK ? @"error" : enabled ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"lastError":@(lastError),
            @"activeHooks":@(hookCount), @"faultCount":@0, @"metrics":@{@"windows":windows}}, out, capacity);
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
