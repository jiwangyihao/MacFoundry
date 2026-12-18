/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>
#include <ew_module_sdk.h>
#include "../NoShadows/CooperativeHooks.h"

#define MODULE_ID "com.macfoundry.sticker-color-picker"
#define MENU_ID MODULE_ID ".colors"
#define MENU_TITLE "Sticker Color Picker"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", "com.apple.Stickies",
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC, "Choose reversible colors for Stickies notes");

static NSDictionary *configuration, *palettes;
static NSArray<NSString *> *presetNames;
static BOOL enabled, updating, syncingMenu;
static IMP previousFront, previousKeyFront, previousClick;
static NSMutableArray *observers;
static NSMapTable<NSWindow *, NSString *> *choices;
static NSMapTable<NSWindow *, NSMutableDictionary *> *originals;
static NSHashTable<NSWindow *> *closed, *sheetParents;
static NSMutableSet<NSWindow *> *pending;
static __weak NSWindow *keyNote, *mainNote;
static NSMenuItem *menuRoot;
static NSArray<NSMenuItem *> *commands;
static NSButton *router;

static int onMain(int (^operation)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return operation(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = operation(); } });
    return result;
}

static int parseHex(id value) {
    if (![value isKindOfClass:NSString.class] || [value length] != 7 || [value characterAtIndex:0] != '#') return -1;
    int rgb = 0;
    for (NSUInteger i = 1; i <= 6; ++i) {
        unichar c = [value characterAtIndex:i];
        rgb <<= 4;
        if (c >= '0' && c <= '9') rgb |= c - '0';
        else if (c >= 'A' && c <= 'F') rgb |= c - 'A' + 10;
        else if (c >= 'a' && c <= 'f') rgb |= c - 'a' + 10;
        else return -1;
    }
    return rgb;
}

static NSColor *srgb(int rgb) {
    return [NSColor colorWithSRGBRed:(rgb >> 16) / 255.0 green:((rgb >> 8) & 255) / 255.0
                                blue:(rgb & 255) / 255.0 alpha:1.0];
}

static NSDictionary *validatedPatch(const char *json) {
    NSData *data = [NSData dataWithBytes:json length:strlen(json)];
    NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (![patch isKindOfClass:NSDictionary.class]) return nil;
    for (NSString *key in patch) {
        id value = patch[key];
        if ([key isEqualToString:@"preset"]) {
            if (![presetNames containsObject:value]) return nil;
        } else if ([key isEqualToString:@"backgroundHex"] || [key isEqualToString:@"textHex"]) {
            if (parseHex(value) < 0) return nil;
        } else if ([key isEqualToString:@"applyToNewWindows"] || [key isEqualToString:@"addColorMenu"]) {
            if (CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID()) return nil;
        } else return nil;
    }
    return patch;
}

// Postorder includes each enclosing scroll view once, even with several editors.
// A nil output requests only the eligibility test.
static BOOL collectViews(NSView *view, NSView *root, NSMutableArray *views) {
    if ([view isKindOfClass:NSTextView.class] && [(NSTextView *)view isEditable]) {
        [views addObject:view];
        return YES;
    }
    BOOL found = NO;
    for (NSView *child in view.subviews) {
        if (!collectViews(child, root, views)) continue;
        if (!views) return YES;
        found = YES;
    }
    if (found && (view == root || [view isKindOfClass:NSScrollView.class])) [views addObject:view];
    return found;
}

static BOOL noteWindow(NSWindow *window, NSMutableArray *views) {
    if (!window || [closed containsObject:window] || [sheetParents containsObject:window] ||
        [window isKindOfClass:NSPanel.class] || window.isSheet || window.sheetParent || window.attachedSheet ||
        (window.styleMask & NSWindowStyleMaskDocModalWindow) || window.level != NSNormalWindowLevel ||
        window.miniaturized) return NO;
    Class modal = objc_lookUpClass("DocModalWindow");
    if (modal && [window isKindOfClass:modal]) return NO;
    NSView *content = window.contentView;
    return collectViews(content, content, views);
}

static NSWindow *focusedNote(void) {
    if (noteWindow(keyNote, nil)) return keyNote;
    return noteWindow(mainNote, nil) ? mainNote : nil;
}

static NSDictionary *snapshotView(id view) {
    NSMutableDictionary *saved = [NSMutableDictionary dictionary];
    // Plain NSView has neither property, but a host's content view can have both.
    if ([view respondsToSelector:@selector(backgroundColor)] && [view respondsToSelector:@selector(setBackgroundColor:)])
        saved[@"background"] = [view backgroundColor] ?: (id)NSNull.null;
    if ([view respondsToSelector:@selector(drawsBackground)] && [view respondsToSelector:@selector(setDrawsBackground:)])
        saved[@"draws"] = @([view drawsBackground]);
    if ([view isKindOfClass:NSTextView.class]) {
        NSTextView *text = view;
        NSColor *color = text.textColor;
        saved[@"text"] = color ?: (id)NSNull.null;
        saved[@"caret"] = text.insertionPointColor;
        saved[@"typing"] = text.typingAttributes[NSForegroundColorAttributeName] ?: NSNull.null;
        // setTextColor: also changes existing rich text. Keep only foreground
        // exceptions, never a copy of the note that might overwrite later edits.
        NSTextStorage *storage = text.textStorage;
        if (text.richText && storage.length) {
            [storage enumerateAttribute:NSForegroundColorAttributeName inRange:NSMakeRange(0, storage.length)
                options:0 usingBlock:^(id value, NSRange range, BOOL *stop) {
                    (void)stop;
                    if (value == color || [value isEqual:color]) return;
                    if (!saved[@"runs"]) saved[@"runs"] = [NSMutableArray array];
                    [saved[@"runs"] addObject:@[[NSValue valueWithRange:range], value ?: NSNull.null]];
                }];
            if (saved[@"runs"]) saved[@"length"] = @(storage.length);
        }
    }
    return saved;
}

static id nullableColor(id color) {
    return color == NSNull.null ? nil : color;
}

static void restoreText(NSTextView *text, NSDictionary *saved) {
    text.textColor = nullableColor(saved[@"text"]);
    NSTextStorage *storage = text.textStorage;
    if (saved[@"runs"] && storage.length == [saved[@"length"] unsignedIntegerValue]) {
        [storage beginEditing];
        for (NSArray *run in saved[@"runs"]) {
            NSRange range = [run[0] rangeValue];
            if (run[1] == NSNull.null) [storage removeAttribute:NSForegroundColorAttributeName range:range];
            else [storage addAttribute:NSForegroundColorAttributeName value:run[1] range:range];
        }
        [storage endEditing];
    }
    NSMutableDictionary *typing = [text.typingAttributes mutableCopy];
    typing[NSForegroundColorAttributeName] = nullableColor(saved[@"typing"]);
    text.typingAttributes = typing;
    text.insertionPointColor = saved[@"caret"];
}

// Snapshot every surface before changing any of them. Outer setters can
// propagate to the document view, so write inside surfaces last on both paths.
static void paint(NSWindow *window, NSDictionary *record, NSArray<NSColor *> *colors) {
    window.backgroundColor = colors ? colors[0] : nullableColor(record[@"background"]);
    NSArray *views = record[@"views"], *states = record[@"states"];
    for (NSUInteger i = views.count; i > 0; --i) {
        id view = views[i - 1];
        NSDictionary *saved = states[i - 1];
        if (saved[@"background"]) [view setBackgroundColor:colors ? colors[0] : nullableColor(saved[@"background"])];
        if (saved[@"draws"]) [view setDrawsBackground:colors ? YES : [saved[@"draws"] boolValue]];
        if (!saved[@"text"]) continue;
        if (colors) {
            NSTextView *text = view;
            text.textColor = colors[1];
            text.insertionPointColor = colors[1];
        } else restoreText(view, saved);
    }
}

static void restoreWindow(NSWindow *window) {
    NSDictionary *record = [originals objectForKey:window];
    if (!record) return;
    [originals removeObjectForKey:window];
    paint(window, record, nil);
}

static void updateWindow(NSWindow *window, BOOL selectDefault) {
    NSString *preset = [choices objectForKey:window];
    if (!preset && !selectDefault && ![configuration[@"applyToNewWindows"] boolValue]) {
        // Closing a manually styled note clears its choice, not its snapshot.
        restoreWindow(window);
        return;
    }
    NSMutableArray *views = [NSMutableArray array];
    if (!noteWindow(window, views)) {
        restoreWindow(window);
        return;
    }
    if (selectDefault || !preset) {
        preset = configuration[@"preset"];
        [choices setObject:preset forKey:window];
    }
    NSArray *colors = palettes[preset];
    NSMutableDictionary *record = [originals objectForKey:window];
    if (record && (!colors || ![record[@"views"] isEqual:views])) {
        restoreWindow(window);
        record = nil;
    }
    if (!colors || [record[@"colors"] isEqual:colors]) return;
    if (!record) {
        NSMutableArray *states = [NSMutableArray arrayWithCapacity:views.count];
        for (NSView *view in views) [states addObject:snapshotView(view)];
        record = [@{@"background":window.backgroundColor ?: (id)NSNull.null, @"views":views, @"states":states} mutableCopy];
        [originals setObject:record forKey:window];
    }
    record[@"colors"] = colors;
    paint(window, record, colors);
}

static void removeMenu(void) {
    for (NSMenuItem *item in commands) {
        item.action = NULL;
        item.target = nil;
        [item.menu removeItem:item];
    }
    commands = nil;
    menuRoot.submenu = nil;
    menuRoot.action = NULL;
    menuRoot.target = nil;
    [menuRoot.menu removeItem:menuRoot];
    menuRoot = nil;
}

static NSMenu *destination(void) {
    if (![configuration[@"addColorMenu"] boolValue]) return nil;
    NSMenu *main = NSApp.mainMenu;
    NSMenu *menu = [main itemWithTitle:@"Color"].submenu ?: NSApp.windowsMenu ?: [main itemWithTitle:@"Window"].submenu;
    for (NSMenuItem *item in menu.itemArray) {
        if (item != menuRoot && ([item.identifier isEqualToString:@(MENU_ID)] || [item.title isEqualToString:@(MENU_TITLE)]))
            return nil;
    }
    return menu;
}

static void installMenu(NSMenu *menu) {
    // The host can retain even a removed item past dlclose. Give AppKit heap
    // strings, never constant NSStrings backed by the unloadable image.
    const char *titles[] = {"Black", "Orange", "Slate", "Custom", "Restore Default"};
    NSString *empty = [NSString stringWithUTF8String:""];
    NSString *title = [NSString stringWithUTF8String:MENU_TITLE];
    NSMenu *submenu = [[NSMenu alloc] initWithTitle:title];
    submenu.autoenablesItems = NO;
    for (NSUInteger i = 0; i < presetNames.count; ++i) {
        NSMenuItem *item = [submenu addItemWithTitle:[NSString stringWithUTF8String:titles[i]]
                                             action:@selector(performClick:) keyEquivalent:empty];
        item.target = router;
    }
    commands = submenu.itemArray;
    menuRoot = [[NSMenuItem alloc] initWithTitle:title action:NULL keyEquivalent:empty];
    menuRoot.identifier = [NSString stringWithUTF8String:MENU_ID];
    menuRoot.submenu = submenu;
    [menu addItem:menuRoot];
}

static void syncMenu(void) {
    if (!enabled || syncingMenu) return;
    syncingMenu = YES;
    NSMenu *menu = destination();
    if (menuRoot && (!menu || menuRoot.menu != menu)) removeMenu();
    if (menu && !menuRoot) installMenu(menu);
    if (menuRoot) {
        NSWindow *window = focusedNote();
        NSString *preset = window ? [choices objectForKey:window] ?: @"none" : nil;
        for (NSUInteger i = 0; i < commands.count; ++i) {
            NSMenuItem *item = commands[i];
            NSControlStateValue state = [presetNames[i] isEqual:preset] ? NSControlStateValueOn : NSControlStateValueOff;
            if (item.state != state) item.state = state;
            if (item.enabled != (window != nil)) item.enabled = window != nil;
        }
    }
    syncingMenu = NO;
}

// AppKit setters may synchronously order or close another note. Never lose a
// close just because its window has already disappeared from NSApp.windows.
static void refresh(NSWindow *changed, BOOL selectDefault) {
    if (!enabled) return;
    if (updating) {
        if (changed) {
            if (!pending) pending = [NSMutableSet set];
            [pending addObject:changed];
        }
        return;
    }
    @autoreleasepool {
        updating = YES;
        if (changed) updateWindow(changed, NO);
        else for (NSWindow *window in NSApp.windows) updateWindow(window, selectDefault);
        do {
            while (pending.count) {
                NSWindow *window = pending.anyObject;
                [pending removeObject:window];
                updateWindow(window, NO);
            }
            syncMenu();
        } while (pending.count);
        updating = NO;
    }
}

// A private button routes only our commands. No Objective-C class registration
// or block attached to a host menu item may survive unload.
static void performClick(id receiver, SEL selector, id sender) {
    if (!pthread_main_np() || receiver != router) {
        ((void (*)(id, SEL, id))previousClick)(receiver, selector, sender);
        return;
    }
    if (!enabled || updating || syncingMenu || !menuRoot.menu) return;
    NSUInteger index = [commands indexOfObjectIdenticalTo:sender];
    if (index == NSNotFound) return;
    NSWindow *window = focusedNote();
    if (!window) return;
    [choices setObject:presetNames[index] forKey:window];
    refresh(window, NO);
}

static void orderNote(NSWindow *window, SEL selector, id sender) {
    IMP previous = selector == @selector(orderFront:) ? previousFront : previousKeyFront;
    if (pthread_main_np() && enabled) [closed removeObject:window];
    ((void (*)(NSWindow *, SEL, id))previous)(window, selector, sender);
    if (pthread_main_np() && enabled) refresh(window, NO);
}

static void windowChanged(NSNotification *note) {
    if (!pthread_main_np() || !enabled) return;
    NSWindow *window = note.object;
    NSString *name = note.name;
    BOOL closing = [name isEqualToString:NSWindowWillCloseNotification];
    if (closing) {
        [closed addObject:window];
        [sheetParents removeObject:window];
        [choices removeObjectForKey:window];
    }
    if ([name isEqualToString:NSWindowWillBeginSheetNotification]) [sheetParents addObject:window];
    if ([name isEqualToString:NSWindowDidEndSheetNotification]) [sheetParents removeObject:window];
    if ([name isEqualToString:NSWindowDidBecomeKeyNotification]) keyNote = window;
    if ([name isEqualToString:NSWindowDidBecomeMainNotification]) mainNote = window;
    if (keyNote == window && (closing || [name isEqualToString:NSWindowDidResignKeyNotification])) keyNote = nil;
    if (mainNote == window && (closing || [name isEqualToString:NSWindowDidResignMainNotification])) mainNote = nil;
    refresh(window, NO);
}

static int hookOwner(Class cls, SEL selector, IMP replacement, IMP *previous) {
    Method method = class_getInstanceMethod(cls, selector);
    if (!method) return EW_ERR_NOT_SUPPORTED;
    while (class_getSuperclass(cls) && class_getInstanceMethod(class_getSuperclass(cls), selector) == method)
        cls = class_getSuperclass(cls);
    return hookClass(cls, selector, replacement, previous);
}

static int installModule(void) {
    int rc = hookOwner(NSWindow.class, @selector(orderFront:), (IMP)orderNote, &previousFront);
    if (!rc) rc = hookOwner(NSWindow.class, @selector(makeKeyAndOrderFront:), (IMP)orderNote, &previousKeyFront);
    if (!rc) rc = hookOwner(NSButton.class, @selector(performClick:), (IMP)performClick, &previousClick);
    if (rc != EW_OK) return rc;
    router = [NSButton new];
    choices = [NSMapTable weakToStrongObjectsMapTable];
    originals = [NSMapTable weakToStrongObjectsMapTable];
    closed = [NSHashTable weakObjectsHashTable];
    sheetParents = [NSHashTable weakObjectsHashTable];
    keyNote = NSApp.keyWindow;
    mainNote = NSApp.mainWindow;
    observers = [NSMutableArray array];
    NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
    for (NSString *name in @[NSWindowDidBecomeKeyNotification, NSWindowDidResignKeyNotification,
            NSWindowDidBecomeMainNotification, NSWindowDidResignMainNotification, NSWindowWillCloseNotification,
            NSWindowDidMiniaturizeNotification, NSWindowDidDeminiaturizeNotification, NSWindowDidUpdateNotification,
            NSWindowWillBeginSheetNotification, NSWindowDidEndSheetNotification]) {
        [observers addObject:[center addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) { windowChanged(note); }]];
    }
    for (NSString *name in @[NSMenuDidAddItemNotification, NSMenuDidRemoveItemNotification,
            NSMenuDidChangeItemNotification, NSApplicationDidFinishLaunchingNotification]) {
        [observers addObject:[center addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *note) {
            if (pthread_main_np() && (note.object == NSApp || note.object == NSApp.mainMenu ||
                note.object == NSApp.windowsMenu || note.object == menuRoot.menu)) syncMenu();
        }]];
    }
    enabled = YES;
    return EW_OK;
}

static int stopModule(void) {
    if (updating || syncingMenu) return EW_ERR_RUNTIME;
    enabled = NO;
    updating = YES;
    removeMenu();
    router = nil;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    for (NSWindow *window in originals.keyEnumerator.allObjects) restoreWindow(window);
    originals = nil;
    choices = nil;
    closed = nil;
    sheetParents = nil;
    pending = nil;
    keyNote = nil;
    mainNote = nil;
    palettes = nil;
    // A foreign replacement may still call through us. Leave passive forwarders
    // and their predecessor pointers intact until a later successful retry.
    int rc = canRevertHooks();
    if (rc == EW_OK) revertHooks();
    updating = NO;
    return rc;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, "com.apple.Stickies") && strcmp(target, "com.macfoundry.ecosystem.batch2-fixture"))
        return EW_ERR_CAPABILITY_DENIED;
    uint64_t caps = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & caps) != caps) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        presetNames = @[@"black", @"orange", @"slate", @"custom", @"none"];
        configuration = @{@"preset":@"black", @"backgroundHex":@"#1E1E22", @"textHex":@"#F5F5F7",
                          @"applyToNewWindows":@YES, @"addColorMenu":@YES};
        return EW_OK;
    });
}

static int updateConfiguration(const char *json, BOOL activating) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (updating || syncingMenu || (!enabled && hookCount)) return EW_ERR_RUNTIME;
    if (activating && enabled) return EW_ERR_ALREADY_ENABLED;
    NSDictionary *patch = nil;
    if (json && *json) {
        patch = validatedPatch(json);
        if (!patch) return EW_ERR_INVALID_ARG;
    } else if (!activating) return EW_ERR_INVALID_ARG;
    if (activating) {
        int rc = installModule();
        if (rc != EW_OK) {
            int rollback = stopModule();
            return rollback == EW_OK ? rc : rollback;
        }
    } else if (canRevertHooks() != EW_OK) return EW_ERR_RUNTIME;
    if (patch.count) {
        NSMutableDictionary *next = [configuration mutableCopy];
        [next addEntriesFromDictionary:patch];
        configuration = next;
    }
    if (!enabled) return EW_OK;
    if (activating || patch[@"backgroundHex"] || patch[@"textHex"]) {
        NSColor *black = srgb(0), *white = srgb(0xFFFFFF);
        palettes = @{@"black":@[black, white], @"orange":@[srgb(0xFF9500), black], @"slate":@[srgb(0x374151), white],
                     @"custom":@[srgb(parseHex(configuration[@"backgroundHex"])), srgb(parseHex(configuration[@"textHex"]))]};
    }
    BOOL selectDefault = activating || patch[@"preset"] != nil;
    if (selectDefault) [choices removeAllObjects];
    refresh(nil, selectDefault);
    return EW_OK;
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return updateConfiguration(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return updateConfiguration(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stopModule(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stopModule();
        if (rc == EW_OK) {
            configuration = nil;
            presetNames = nil;
        }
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
        BOOL blocked = !enabled && hookCount;
        NSString *state = !configuration ? @"uninitialized" : blocked ? @"error" : enabled ? @"enabled" : @"disabled";
        NSWindow *window = focusedNote();
        NSString *preset = window ? [choices objectForKey:window] : configuration[@"preset"];
        NSDictionary *metrics = @{@"styledWindowCount":@(originals.count), @"activePreset":enabled && preset ? preset : @"none",
                                  @"menuInstalled":@(menuRoot.menu != nil)};
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@(hookCount),
                           @"lastError":@(blocked ? EW_ERR_RUNTIME : EW_OK), @"faultCount":@0, @"metrics":metrics}, out, cap);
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
        return writeJSON(@{@"protocolVersion":@1, @"sdkAbiVersion":@(EW_MODULE_SDK_ABI_VERSION), @"moduleId":@(MODULE_ID),
                           @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"architecture":arch, @"challenge":nonce,
                           @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, cap);
    }
}
