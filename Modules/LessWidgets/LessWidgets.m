/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.less-widgets"
#define MODULE_DESCRIPTION "Hide the standard close, minimize and zoom buttons independently."
#include "../MEMiniMe/Batch2Module.h"

typedef NSButton *(*ButtonGetter)(NSWindow *, SEL, NSWindowButton);
static IMP originalButton;
static NSMapTable<NSButton *, NSNumber *> *originalOrigins;

static NSDictionary *moduleDefaults(void) {
    return @{ @"hideClose": @NO, @"hideMinimize": @YES, @"hideZoom": @YES };
}


static BOOL shouldHide(NSWindowButton which) {
    switch (which) {
        case NSWindowCloseButton: return [configuration[@"hideClose"] boolValue];
        case NSWindowMiniaturizeButton: return [configuration[@"hideMinimize"] boolValue];
        case NSWindowZoomButton: return [configuration[@"hideZoom"] boolValue];
        default: return NO;
    }
}

static NSButton *standardButton(NSWindow *window, SEL selector, NSWindowButton which) {
    NSButton *button = ((ButtonGetter)originalButton)(window, selector, which);
    if (button && pthread_main_np() && shouldHide(which)) {
        int rc = mfEnsureBooleanSetter(button, @selector(isHidden), @selector(setHidden:));
        if (rc == EW_OK) mfClaimBits(button, @selector(isHidden), @selector(setHidden:), 0, 1);
        else runtimeError = rc;
    }
    return button;
}

static int moduleInstall(void) {
    originalOrigins = [NSMapTable weakToStrongObjectsMapTable];
    return hookWindow(@selector(standardWindowButton:), (IMP)standardButton, &originalButton);
}

static int moduleApply(NSWindow *window) {
    static const NSWindowButton kinds[] = {
        NSWindowCloseButton, NSWindowMiniaturizeButton, NSWindowZoomButton
    };
    NSButton *buttons[3];
    CGFloat slots[3];
    NSUInteger available = 0;
    for (NSUInteger i = 0; i < 3; ++i) {
        NSButton *button = [window standardWindowButton:kinds[i]];
        buttons[i] = button;
        if (!button) continue;
        NSNumber *origin = [originalOrigins objectForKey:button];
        if (!origin) {
            origin = @(button.frame.origin.x);
            [originalOrigins setObject:origin forKey:button];
        }
        slots[available++] = origin.doubleValue;
    }
    // AppKit places the document title after the visible-button count, not its gaps.
    NSUInteger visible = 0;
    for (NSUInteger i = 0; i < 3; ++i) {
        NSButton *button = buttons[i];
        if (!button || button.hidden) continue;
        NSPoint origin = button.frame.origin;
        CGFloat wanted = slots[visible++];
        if (origin.x != wanted) { origin.x = wanted; [button setFrameOrigin:origin]; }
    }
    return runtimeError;
}

static void moduleRestore(void) {
    for (NSButton *button in originalOrigins) {
        NSPoint origin = button.frame.origin;
        origin.x = [[originalOrigins objectForKey:button] doubleValue];
        [button setFrameOrigin:origin];
    }
    originalOrigins = nil;
}
