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

static NSDictionary *moduleDefaults(void) {
    return @{@"zoomOnGreenButton": @YES, @"optionClickEntersFullscreen": @YES};
}

// Track the control, not a copy of its action. AppKit remains free to change
// the target, action or collection behavior while the module is enabled.
static NSButton *trackButton(NSWindow *window) {
    NSButton *button = [window standardWindowButton:NSWindowZoomButton];
    if (button != [zoomButtons objectForKey:window]) {
        if (button) [zoomButtons setObject:button forKey:window];
        else [zoomButtons removeObjectForKey:window];
    }
    return button;
}

static int moduleApply(NSWindow *window) {
    if ([configuration[@"zoomOnGreenButton"] boolValue]) trackButton(window);
    return EW_OK;
}

static BOOL sendAction(NSApplication *app, SEL cmd, SEL action, id target, id sender) {
    if (pthread_main_np() && moduleEnabled && [sender isKindOfClass:NSButton.class] &&
        [configuration[@"zoomOnGreenButton"] boolValue]) {
        NSWindow *window = ((NSButton *)sender).window;
        if (window && !(window.styleMask & NSWindowStyleMaskFullScreen)) {
            // A new window can receive performClick: before its first order or update.
            NSButton *green = [zoomButtons objectForKey:window] ?: trackButton(window);
            if (sender == green) {
                if ((app.currentEvent.modifierFlags & NSEventModifierFlagOption) &&
                    [configuration[@"optionClickEntersFullscreen"] boolValue])
                    [window toggleFullScreen:sender];
                else
                    [window zoom:sender];
                return YES;
            }
        }
    }
    return ((SendAction)previousSendAction)(app, cmd, action, target, sender);
}

static int moduleInstall(void) {
    zoomButtons = [NSMapTable weakToWeakObjectsMapTable];
    return hookClass(NSApplication.class, @selector(sendAction:to:from:), (IMP)sendAction, &previousSendAction);
}

static void moduleRestore(void) {
    zoomButtons = nil;
}
