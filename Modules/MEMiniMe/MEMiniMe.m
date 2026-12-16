/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.memini-me"
#define MODULE_DESCRIPTION "Use the unified compact style for system-drawn AppKit toolbars"
#include "../MEMiniMe/Batch2Module.h"

typedef void (*ToolbarStyleSetter)(NSWindow *, SEL, NSWindowToolbarStyle);
static IMP originalToolbarStyle;

static NSDictionary *moduleDefaults(void) {
    return @{ @"compact": @YES };
}

static void setToolbarStyle(NSWindow *window, SEL selector, NSWindowToolbarStyle requested) {
    ToolbarStyleSetter previous = (ToolbarStyleSetter)originalToolbarStyle;
    if (!pthread_main_np()) {
        previous(window, selector, requested);
        return;
    }

    NSUInteger effective = mfBeginRequest(window, @selector(toolbarStyle), (NSUInteger)requested);
    @try {
        previous(window, selector, (NSWindowToolbarStyle)effective);
    } @finally {
        mfEndRequest(window, @selector(toolbarStyle));
    }
}

static int moduleInstall(void) {
    return hookWindow(@selector(setToolbarStyle:), (IMP)setToolbarStyle, &originalToolbarStyle);
}

static int moduleApply(NSWindow *window) {
    if ([configuration[@"compact"] boolValue]) {
        mfClaimBits(window, @selector(toolbarStyle), @selector(setToolbarStyle:),
                    ~(NSUInteger)0, NSWindowToolbarStyleUnifiedCompact);
    }
    return EW_OK;
}

static void moduleRestore(void) {
    // The shared lifecycle releases the style claim; the host still owns its toolbar.
}
