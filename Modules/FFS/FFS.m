/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>

// Unlike the other Batch 2 modules, FFS owns no scalar properties.
static void mfClaimBits(id, SEL, SEL, NSUInteger, NSUInteger) __attribute__((unused));

#define MODULE_ID "com.macfoundry.ffs-zoom"
#define MODULE_DESCRIPTION "Zoom the window in place on a green-button click and keep Option-click for full screen."
#include "../MEMiniMe/Batch2Module.h"

typedef BOOL (*SendAction)(NSApplication *, SEL, SEL, id, id);
static IMP previousSendAction;
static NSMapTable<NSWindow *, NSButton *> *zoomButtons;
static BOOL dispatching;

static NSDictionary *moduleDefaults(void) {
    return @{@"zoomOnGreenButton": @YES, @"optionClickEntersFullscreen": @YES};
}

// Track the control, not a copy of its action. AppKit remains free to change
// the target, action or collection behavior while the module is enabled.
static NSButton *trackButton(NSWindow *window) {
    if (!window || [window isKindOfClass:NSPanel.class]) return nil;
    NSButton *cached = [zoomButtons objectForKey:window];
    if (cached.window == window) return cached;

    NSButton *button = [window standardWindowButton:NSWindowZoomButton];
    if (button) [zoomButtons setObject:button forKey:window];
    else if (cached) [zoomButtons removeObjectForKey:window];
    return button;
}

static int moduleApply(NSWindow *window) {
    if ([configuration[@"zoomOnGreenButton"] boolValue]) trackButton(window);
    return EW_OK;
}

static BOOL handleClick(NSApplication *app, NSButton *sender) {
    NSWindow *window = sender.window;
    if (sender != trackButton(window)) return NO;
    NSWindowStyleMask style = window.styleMask;
    if (style & NSWindowStyleMaskFullScreen) return NO;

    NSEvent *event = app.currentEvent;
    NSEventModifierFlags flags = event ? event.modifierFlags : NSEvent.modifierFlags;
    BOOL fullScreen = (flags & NSEventModifierFlagOption) && [configuration[@"optionClickEntersFullscreen"] boolValue];
    if (fullScreen) {
        NSWindowCollectionBehavior behavior = window.collectionBehavior;
        if (!(style & NSWindowStyleMaskResizable) || (behavior & NSWindowCollectionBehaviorFullScreenNone) ||
            !(behavior & NSWindowCollectionBehaviorFullScreenPrimary)) return NO;
    }

    // A host override may send the very same button action back through NSApp.
    dispatching = YES;
    @try {
        if (fullScreen) [window toggleFullScreen:sender];
        else [window zoom:sender];
    } @finally {
        dispatching = NO;
    }
    return YES;
}

static BOOL sendAction(NSApplication *app, SEL cmd, SEL action, id target, id sender) {
    // Tiling commands and explicit menu actions can share the green sender.
    if (pthread_main_np() && moduleEnabled && !dispatching && [sender isKindOfClass:NSButton.class] &&
        action && action == ((NSButton *)sender).action && target == ((NSButton *)sender).target &&
        [configuration[@"zoomOnGreenButton"] boolValue] && handleClick(app, sender)) return YES;
    return ((SendAction)previousSendAction)(app, cmd, action, target, sender);
}

static int moduleInstall(void) {
    zoomButtons = [NSMapTable weakToWeakObjectsMapTable];
    return hookClass(NSApplication.class, @selector(sendAction:to:from:), (IMP)sendAction, &previousSendAction);
}

static void moduleRestore(void) {
    zoomButtons = nil;
}
