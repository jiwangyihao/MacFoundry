/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.stop-stoplight-light"
#define MODULE_DESCRIPTION "Hide the standard close, minimize and zoom buttons together."
#include "../MEMiniMe/Batch2Module.h"

typedef NSButton *(*ButtonGetter)(NSWindow *, SEL, NSWindowButton);
static IMP originalButton;

static NSDictionary *moduleDefaults(void) {
    return @{ @"hideButtons": @YES };
}


static BOOL shouldHide(NSWindowButton which) {
    return (which == NSWindowCloseButton || which == NSWindowMiniaturizeButton ||
            which == NSWindowZoomButton) && [configuration[@"hideButtons"] boolValue];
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
    return hookWindow(@selector(standardWindowButton:), (IMP)standardButton, &originalButton);
}

static int moduleApply(NSWindow *window) {
    // Use the same getter chain for existing and lazily created buttons.
    if ([configuration[@"hideButtons"] boolValue]) {
        [window standardWindowButton:NSWindowCloseButton];
        [window standardWindowButton:NSWindowMiniaturizeButton];
        [window standardWindowButton:NSWindowZoomButton];
    }
    return runtimeError;
}

static void moduleRestore(void) {
    // The shared lifecycle releases the hidden-state claims; no other state is owned.
}
