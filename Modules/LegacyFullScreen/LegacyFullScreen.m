/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>

#define MODULE_ID "com.macfoundry.legacy-fullscreen"
#define MF_HOOK_CAPACITY 64
#include "../NoShadows/CooperativeHooks.h"
#include "../NoShadows/ScalarOwnership.h"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.TextEdit",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "Toggle borderless full screen in the current Space from the Window menu")

// The checkmark belongs to the document, not the application. Only the last
// focused document on each display may cover it. Suspension keeps the choice
// but returns every property to the host, including writes made while covered.
typedef struct {
    BOOL selected, front, applied, native, closing;
    NSRect requestedFrame;
} WindowState;
static NSMapTable<NSWindow *, NSMutableData *> *windows;
static __weak NSWindow *focused, *resigned;
static NSMenuItem *command;
static NSButton *router;
static NSDictionary *configuration;
static NSMutableArray *observers;
static BOOL appActive, changing, pending;
static NSUInteger setterDepth;
static int lastError;
static IMP previousClick, previousMenu, previousFrame, previousAnimated, previousOrigin, previousTopLeft;
static struct { IMP previous, replacement; } scalarHooks[MF_HOOK_CAPACITY];
static size_t scalarCount;

static int refresh(void);

static WindowState *stateFor(NSWindow *window) {
    return window ? [windows objectForKey:window].mutableBytes : NULL;
}

static BOOL eligible(NSWindow *window) {
    if (!window || [window isKindOfClass:NSPanel.class] || window.isSheet || window.sheetParent ||
        window.parentWindow || window.miniaturized) return NO;
    WindowState *state = stateFor(window);
    NSWindowStyleMask style = window.styleMask;
    return !(style & (NSWindowStyleMaskFullScreen | NSWindowStyleMaskUtilityWindow |
                      NSWindowStyleMaskNonactivatingPanel | NSWindowStyleMaskHUDWindow |
                      NSWindowStyleMaskDocModalWindow)) && !(state && state->native) &&
           ((style & NSWindowStyleMaskTitled) || (state && state->applied));
}

static void focusWindow(NSWindow *window) {
    focused = window;
    resigned = nil;
    if (!eligible(window)) return;
    WindowState *state = stateFor(window);
    if (!state) {
        NSMutableData *data = [NSMutableData dataWithLength:sizeof(WindowState)];
        [windows setObject:data forKey:window];
        state = data.mutableBytes;
        state->selected = [configuration[@"activeByDefault"] boolValue];
    }
    state->front = YES;
}

static NSRect coverage(NSScreen *screen) {
    return [configuration[@"coverMenuBar"] boolValue] ? screen.frame : screen.visibleFrame;
}

// Unlike a scalar, the requested frame lives only in this image. Keep the
// exact global coordinates, even for a display to the left of the primary.
static BOOL redirectFrame(NSWindow *window, NSRect *frame) {
    if (!pthread_main_np() || changing || setterDepth) return NO;
    WindowState *state = stateFor(window);
    if (!state || !state->applied) return NO;
    state->requestedFrame = *frame;
    NSScreen *screen = window.screen;
    if (!NSContainsRect(screen.frame, *frame)) {
        CGFloat largest = 0;
        for (NSScreen *candidate in NSScreen.screens) {
            NSRect overlap = NSIntersectionRect(candidate.frame, *frame);
            CGFloat area = overlap.size.width * overlap.size.height;
            if (area > largest) { largest = area; screen = candidate; }
        }
    }
    if (screen) *frame = coverage(screen);
    return YES;
}

static void frameSetter(NSWindow *window, SEL cmd, NSRect frame, BOOL display) {
    BOOL redirected = redirectFrame(window, &frame);
    if (redirected) ++setterDepth;
    @try { ((void (*)(id, SEL, NSRect, BOOL))previousFrame)(window, cmd, frame, display); }
    @finally { if (redirected) --setterDepth; }
    if (redirected && pending) refresh();
}

static void animatedSetter(NSWindow *window, SEL cmd, NSRect frame, BOOL display, BOOL animate) {
    BOOL redirected = redirectFrame(window, &frame);
    if (redirected) ++setterDepth;
    @try { ((void (*)(id, SEL, NSRect, BOOL, BOOL))previousAnimated)(window, cmd, frame, display, !redirected && animate); }
    @finally { if (redirected) --setterDepth; }
    if (redirected && pending) refresh();
}

static void positionSetter(NSWindow *window, SEL cmd, NSPoint point) {
    BOOL top = cmd == @selector(setFrameTopLeftPoint:);
    WindowState *state = pthread_main_np() && !changing && !setterDepth ? stateFor(window) : NULL;
    if (state && state->applied) {
        NSRect frame = state->requestedFrame;
        frame.origin = point;
        if (top) frame.origin.y -= frame.size.height;
        [window setFrame:frame display:YES];
        return;
    }
    ((void (*)(id, SEL, NSPoint))(top ? previousTopLeft : previousOrigin))(window, cmd, point);
}

static const NSUInteger menuBits = NSApplicationPresentationHideMenuBar | NSApplicationPresentationAutoHideMenuBar;
static const NSUInteger dockBits = NSApplicationPresentationHideDock | NSApplicationPresentationAutoHideDock;

// AutoHideToolbar requires AutoHideMenuBar. A cooperative peer may also set
// an auto-hide bit. Yield incompatible hide bits for this dispatch, including
// nested hooks which recompute the union. Never change another owner's rule.
static NSUInteger presentationValue(NSMutableDictionary *owners, NSArray *rule, NSUInteger value) {
    NSUInteger flags = [rule[1] unsignedIntegerValue];
    NSUInteger mask = [rule[0] unsignedIntegerValue];
    if ((value & menuBits) == menuBits || (value & NSApplicationPresentationAutoHideToolbar)) {
        mask &= ~menuBits;
        flags &= ~menuBits;
    }
    if ((value & dockBits) == dockBits) mask = flags = 0;
    if (mask == [rule[0] unsignedIntegerValue]) return value;
    // Peers can retain allValues in an autorelease pool beyond dlclose.
    owners[MF_OWNER] = @[[NSNumber numberWithUnsignedInteger:mask], [NSNumber numberWithUnsignedInteger:flags]];
    return mfEffective(objc_getAssociatedObject(NSApp, mfScalarKey(@selector(presentationOptions))));
}

static void forwardScalar(id object, SEL setter, SEL getter, NSUInteger requested, IMP previous) {
    void (*forward)(id, SEL, NSUInteger) = (void *)previous;
    NSMutableDictionary *record = pthread_main_np() ? objc_getAssociatedObject(object, mfScalarKey(getter)) : nil;
    if (!record) { forward(object, setter, requested); return; }
    BOOL nested = [record[MF_FIELD("depth")] unsignedIntegerValue] != 0;
    NSNumber *prior = nested ? nil : record[MF_FIELD("requested")];
    NSMutableDictionary *owners = record[MF_FIELD("owners")];
    NSArray *rule = owners[MF_OWNER];
    // Rebuilding chrome can synchronously ask for new geometry and levels.
    // Those are side effects of our write, not new host preferences.
    if (rule && !nested && changing && object != NSApp) return;
    ++setterDepth;
    NSUInteger value = mfBeginRequest(object, getter, requested);
    @try {
        if (rule && getter == @selector(presentationOptions)) value = presentationValue(owners, rule, value);
        forward(object, setter, value);
    } @catch (NSException *exception) {
        if (prior) record[MF_FIELD("requested")] = prior;
        @throw;
    } @finally {
        if (rule && owners[MF_OWNER] != rule) owners[MF_OWNER] = rule;
        mfEndRequest(object, getter);
        --setterDepth;
    }
    if (pending && !setterDepth && !changing) refresh();
}

static Class implementationClass(id object, SEL setter) {
    Class cls = object_getClass(object);
    Method method = class_getInstanceMethod(cls, setter);
    while (class_getSuperclass(cls) && class_getInstanceMethod(class_getSuperclass(cls), setter) == method)
        cls = class_getSuperclass(cls);
    return cls;
}

// Intercept the concrete setter before a subclass can discard a same-value
// request. A block IMP is freed only after its chain has been unlinked.
static int ensureScalar(id object, SEL getter, SEL setter) {
    Class owner = implementationClass(object, setter);
    for (size_t i = 0; i < hookCount; ++i)
        if (hooks[i].cls == owner && hooks[i].selector == setter) return EW_OK;
    if (hookCount == MF_HOOK_CAPACITY) return EW_ERR_NOT_SUPPORTED;
    IMP *previous = &scalarHooks[scalarCount].previous;
    IMP replacement = imp_implementationWithBlock(^(id receiver, NSUInteger requested) {
        forwardScalar(receiver, setter, getter, requested, *previous);
    });
    int rc = hookClass(owner, setter, replacement, previous);
    if (rc == EW_OK) scalarHooks[scalarCount++].replacement = replacement;
    else imp_removeBlock(replacement);
    return rc;
}

// A throwing setter must not strand an incremented shared depth or lose a
// removed rule. A failed stop keeps the chain live for a later retry.
static void setClaim(id object, SEL getter, SEL setter, NSUInteger mask, NSUInteger flags) {
    NSMutableDictionary *record = objc_getAssociatedObject(object, mfScalarKey(getter));
    NSNumber *depth = record[MF_FIELD("depth")];
    NSArray *prior = record[MF_FIELD("owners")][MF_OWNER];
    @try {
        if (mask || flags) mfClaimBits(object, getter, setter, mask, flags);
        else if (prior) mfReleaseProperty(object, getter);
    } @catch (NSException *exception) {
        record = objc_getAssociatedObject(object, mfScalarKey(getter));
        record[MF_FIELD("depth")] = depth ?: [NSNumber numberWithUnsignedInteger:0];
        if (prior) record[MF_FIELD("owners")][MF_OWNER] = prior;
        @throw;
    }
}

static void present(BOOL active) {
    BOOL hideMenu = active && [configuration[@"hideMenuBar"] boolValue];
    // AppKit requires HideDock whenever HideMenuBar is requested.
    BOOL hideDock = hideMenu || (active && [configuration[@"hideDock"] boolValue]);
    setClaim(NSApp, @selector(presentationOptions), @selector(setPresentationOptions:),
             (hideMenu ? menuBits : 0) | (hideDock ? dockBits : 0),
             (hideMenu ? NSApplicationPresentationHideMenuBar : 0) | (hideDock ? NSApplicationPresentationHideDock : 0));
}

static int cover(NSWindow *window, WindowState *state, NSScreen *screen) {
    if (!state->applied) {
        int rc = ensureScalar(window, @selector(styleMask), @selector(setStyleMask:));
        if (!rc) rc = ensureScalar(window, @selector(level), @selector(setLevel:));
        if (!rc) rc = ensureScalar(window, @selector(collectionBehavior), @selector(setCollectionBehavior:));
        if (rc) return rc;
        state->requestedFrame = window.frame;
        state->applied = YES;
    }
    if ([configuration[@"coverMenuBar"] boolValue])
        setClaim(window, @selector(level), @selector(setLevel:), NSUIntegerMax, NSFloatingWindowLevel);
    else setClaim(window, @selector(level), NULL, 0, 0);
    setClaim(window, @selector(collectionBehavior), @selector(setCollectionBehavior:),
             NSWindowCollectionBehaviorFullScreenPrimary | NSWindowCollectionBehaviorFullScreenAuxiliary,
             NSWindowCollectionBehaviorFullScreenNone);
    // Borderless is zero. Keep the resizable bit so a document can remain key.
    setClaim(window, @selector(styleMask), @selector(setStyleMask:),
             NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable,
             NSWindowStyleMaskBorderless | NSWindowStyleMaskFullSizeContentView);
    NSRect frame = coverage(screen);
    if (!NSEqualRects(window.frame, frame)) [window setFrame:frame display:YES];
    return EW_OK;
}

static void restore(NSWindow *window, WindowState *state) {
    if (!state->applied) return;
    setClaim(window, @selector(styleMask), NULL, 0, 0);
    setClaim(window, @selector(collectionBehavior), NULL, 0, 0);
    setClaim(window, @selector(level), NULL, 0, 0);
    // Restoring Titled can resize the frame. Restore global coordinates last.
    if (!NSEqualRects(window.frame, state->requestedFrame)) [window setFrame:state->requestedFrame display:!state->closing];
    state->applied = NO;
}

static void syncMenu(void) {
    NSMenu *menu = NSApp.windowsMenu;
    if (command.menu != menu) {
        [command.menu removeItem:command];
        [menu insertItem:command atIndex:0];
    }
    if (![command.title isEqualToString:configuration[@"menuTitle"]]) command.title = configuration[@"menuTitle"];
    WindowState *state = stateFor(focused);
    BOOL available = state && eligible(focused);
    command.action = available ? @selector(performClick:) : NULL;
    command.enabled = available;
    command.state = available && state->selected ? NSControlStateValueOn : NSControlStateValueOff;
}

static BOOL shouldCover(NSWindow *window, WindowState *state) {
    return !state->closing && appActive && window != resigned && state->front && state->selected &&
           eligible(window) && window.screen;
}

static int reconcile(void) {
    NSWindow *current = focused;
    NSScreen *display = eligible(current) ? current.screen : nil;
    NSArray<NSWindow *> *tracked = windows.keyEnumerator.allObjects;
    BOOL anyCovered = NO;
    for (NSWindow *window in tracked) {
        WindowState *state = stateFor(window);
        if (display && !state->closing && window != current && [window.screen isEqual:display]) state->front = NO;
        if (!anyCovered && shouldCover(window, state)) anyCovered = YES;
    }
    // Presentation belongs to the app, not the key window. Its setter can
    // replace NSScreen objects, change visibleFrame or trigger a close.
    present(anyCovered);
    for (NSWindow *window in tracked) {
        WindowState *state = stateFor(window);
        if (!anyCovered || !shouldCover(window, state)) {
            restore(window, state);
            if (state->closing) [windows removeObjectForKey:window];
        } else {
            int rc = cover(window, state, window.screen);
            if (rc) return rc;
        }
    }
    syncMenu();
    return EW_OK;
}

static int refresh(void) {
    if (changing || setterDepth) { pending = YES; return EW_OK; }
    if (canRevertHooks() != EW_OK) return lastError = EW_ERR_RUNTIME;
    changing = YES;
    @try {
        do {
            pending = NO;
            lastError = reconcile();
        } while (pending && lastError == EW_OK);
    } @catch (NSException *exception) { lastError = EW_ERR_RUNTIME; }
    @finally { changing = NO; }
    return lastError;
}

static void clicked(id receiver, SEL cmd, id sender) {
    if (!pthread_main_np() || receiver != router || sender != command) {
        ((void (*)(id, SEL, id))previousClick)(receiver, cmd, sender);
        return;
    }
    if (changing || setterDepth || !eligible(focused)) return;
    NSWindow *window = focused;
    WindowState *state = stateFor(window);
    if (!state) return;
    state->selected = !state->selected;
    if (refresh() != EW_OK) {
        state = stateFor(window);
        if (state) state->selected = !state->selected;
        refresh();
        lastError = EW_ERR_RUNTIME;
    }
}

static void menuSetter(NSApplication *app, SEL cmd, NSMenu *menu) {
    ((void (*)(id, SEL, NSMenu *))previousMenu)(app, cmd, menu);
    if (pthread_main_np() && app == NSApp && command && !changing) refresh();
}

static void receivedEvent(NSNotification *note) {
    if (!pthread_main_np() || !observers) return;
    NSNotificationName name = note.name;
    if ([name isEqual:NSApplicationDidBecomeActiveNotification]) {
        appActive = YES;
        if (!focused) focusWindow(NSApp.keyWindow ?: NSApp.mainWindow);
    } else if ([name isEqual:NSApplicationDidResignActiveNotification]) {
        appActive = NO;
    } else if ([name isEqual:NSMenuDidRemoveItemNotification]) {
        if (changing || note.object != NSApp.windowsMenu || command.menu) return;
    } else if ([note.object isKindOfClass:NSWindow.class]) {
        NSWindow *window = note.object;
        WindowState *state = stateFor(window);
        if ([name isEqual:NSWindowDidBecomeKeyNotification]) {
            focusWindow(window);
        } else if ([name isEqual:NSWindowDidResignKeyNotification]) {
            if (focused != window) return;
            focused = nil;
            // Only the outgoing key window is suspended during a key handoff.
            // Other displays keep their front documents and presentation.
            resigned = window;
        } else if ([name isEqual:NSWindowWillCloseNotification]) {
            if (focused == window) focused = nil;
            if (resigned == window) resigned = nil;
            if (state) state->closing = YES;
        } else if (!state) return;
        else if ([name isEqual:NSWindowWillEnterFullScreenNotification]) state->native = YES;
        else if ([name isEqual:NSWindowDidExitFullScreenNotification]) state->native = NO;
        else if ([name isEqual:NSWindowDidMiniaturizeNotification]) state->front = NO;
    }
    refresh();
}

static void observe(NSArray<NSNotificationName> *names, id sender) {
    for (NSNotificationName name in names) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:sender queue:nil
            usingBlock:^(NSNotification *note) { @autoreleasepool { receivedEvent(note); } }];
        [observers addObject:token];
    }
}

static int install(void) {
    windows = [NSMapTable weakToStrongObjectsMapTable];
    router = [NSButton new];
    SEL click = @selector(performClick:);
    SEL setMenu = @selector(setWindowsMenu:);
    int rc = hookClass(implementationClass(router, click), click, (IMP)clicked, &previousClick);
    if (!rc) rc = hookClass(implementationClass(NSApp, setMenu), setMenu, (IMP)menuSetter, &previousMenu);
    if (!rc) rc = hookClass(NSWindow.class, @selector(setFrame:display:), (IMP)frameSetter, &previousFrame);
    if (!rc) rc = hookClass(NSWindow.class, @selector(setFrame:display:animate:), (IMP)animatedSetter, &previousAnimated);
    if (!rc) rc = hookClass(NSWindow.class, @selector(setFrameOrigin:), (IMP)positionSetter, &previousOrigin);
    if (!rc) rc = hookClass(NSWindow.class, @selector(setFrameTopLeftPoint:), (IMP)positionSetter, &previousTopLeft);
    if (!rc) rc = ensureScalar(NSApp, @selector(presentationOptions), @selector(setPresentationOptions:));
    if (rc) return rc;
    command = [[NSMenuItem alloc] initWithTitle:configuration[@"menuTitle"] action:click keyEquivalent:MF_FIELD("")];
    command.identifier = MF_FIELD(MODULE_ID);
    command.target = router;
    observers = [NSMutableArray array];
    observe(@[NSApplicationDidBecomeActiveNotification, NSApplicationDidResignActiveNotification,
              NSApplicationDidChangeScreenParametersNotification], NSApp);
    observe(@[NSWindowDidBecomeKeyNotification, NSWindowDidResignKeyNotification, NSWindowDidChangeScreenNotification,
              NSWindowWillCloseNotification, NSWindowWillEnterFullScreenNotification, NSWindowDidExitFullScreenNotification,
              NSWindowDidMiniaturizeNotification, NSMenuDidRemoveItemNotification], nil);
    appActive = NSApp.isActive;
    focusWindow(NSApp.keyWindow ?: NSApp.mainWindow);
    return refresh();
}

static int stop(void) {
    if (changing || setterDepth || canRevertHooks() != EW_OK) return lastError = EW_ERR_RUNTIME;
    changing = YES;
    @try {
        present(NO);
        for (NSWindow *window in windows.keyEnumerator.allObjects) restore(window, stateFor(window));
        mfReleaseClaims();
        for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
        observers = nil;
        command.action = NULL;
        command.target = nil;
        [command.menu removeItem:command];
        command = nil;
        router = nil;
        focused = nil;
        resigned = nil;
        windows = nil;
        pending = NO;
        revertHooks();
        while (scalarCount) imp_removeBlock(scalarHooks[--scalarCount].replacement);
    } @catch (NSException *exception) { return lastError = EW_ERR_RUNTIME; }
    @finally { changing = NO; }
    return lastError = EW_OK;
}

static int onMain(int (^work)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return work(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = work(); } });
    return result;
}

static NSDictionary *mergeConfig(const char *json) {
    NSData *data = [NSData dataWithBytes:json length:strlen(json)];
    NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (![patch isKindOfClass:NSDictionary.class]) return nil;
    if (!patch.count) return configuration;
    for (NSString *key in patch) {
        id value = patch[key];
        if (!configuration[key]) return nil;
        if ([key isEqualToString:@"menuTitle"]) {
            if (![value isKindOfClass:NSString.class] || ![value length] ||
                [value lengthOfBytesUsingEncoding:NSUTF32LittleEndianStringEncoding] > 80 * sizeof(uint32_t)) return nil;
        } else if (![value isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID()) {
            return nil;
        }
    }
    NSMutableDictionary *next = [configuration mutableCopy];
    [next addEntriesFromDictionary:patch];
    return next;
}

static int update(const char *json, BOOL enabling) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (enabling && hookCount) return EW_ERR_ALREADY_ENABLED;
    if (!enabling && (!json || !*json)) return EW_ERR_INVALID_ARG;
    if (changing || setterDepth || canRevertHooks() != EW_OK) return lastError = EW_ERR_RUNTIME;
    NSDictionary *next = json && *json ? mergeConfig(json) : configuration;
    if (!next) return EW_ERR_INVALID_ARG;
    NSDictionary *previous = configuration;
    configuration = next;
    if (enabling) {
        int rc = install();
        if (rc != EW_OK) {
            configuration = previous;
            int cleanup = stop();
            return lastError = cleanup != EW_OK ? cleanup : rc;
        }
        return EW_OK;
    }
    if (!hookCount) return lastError = EW_OK;
    NSMutableArray *changed = nil;
    if ([previous[@"activeByDefault"] boolValue] != [next[@"activeByDefault"] boolValue]) {
        changed = [NSMutableArray array];
        for (NSWindow *window in windows) {
            WindowState *state = stateFor(window);
            if (state->selected == [next[@"activeByDefault"] boolValue]) continue;
            state->selected = !state->selected;
            [changed addObject:window];
        }
    }
    int rc = refresh();
    if (rc != EW_OK) {
        configuration = previous;
        for (NSWindow *window in changed) {
            WindowState *state = stateFor(window);
            if (state) state->selected = !state->selected;
        }
        refresh();
    }
    return lastError = rc;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, "com.apple.TextEdit") && strcmp(target, "com.apple.Preview") &&
        strcmp(target, "com.apple.Terminal") && strcmp(target, "com.macfoundry.ecosystem.batch2-fixture"))
        return EW_ERR_CAPABILITY_DENIED;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & required) != required) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:[NSString stringWithUTF8String:target]])
            return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = @{@"activeByDefault":[NSNumber numberWithBool:NO], @"coverMenuBar":[NSNumber numberWithBool:YES],
                          @"hideMenuBar":[NSNumber numberWithBool:YES], @"hideDock":[NSNumber numberWithBool:YES],
                          @"menuTitle":MF_FIELD("Legacy Full Screen")};
        return lastError = EW_OK;
    });
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return update(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return update(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stop(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stop();
        if (rc == EW_OK) configuration = nil;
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
        NSString *state = !configuration ? @"uninitialized" : lastError != EW_OK ? @"error" : hookCount ? @"enabled" : @"disabled";
        NSUInteger covered = 0;
        for (NSWindow *window in windows) if (stateFor(window)->applied) ++covered;
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@(hookCount),
            @"lastError":@(lastError), @"faultCount":[NSNumber numberWithUnsignedInteger:0],
            @"metrics":@{@"coveredWindows":@(covered), @"menuInstalled":@(command.menu != nil),
                         @"presentationOptions":@(NSApp.presentationOptions)}}, out, capacity);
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
        return writeJSON(@{@"protocolVersion":@1, @"sdkAbiVersion":@(EW_MODULE_SDK_ABI_VERSION), @"moduleId":@MODULE_ID,
            @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"architecture":arch, @"challenge":nonce,
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, capacity);
    }
}
