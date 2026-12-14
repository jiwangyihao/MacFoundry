/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.window-title-hider"
#define CONFIG_KEY @"hideTitle"
#define MODULE_DESCRIPTION "Hide standard window titles and document proxy icons"
#include "ClassicWindow.h"
#include "ProxyOwnership.h"

typedef void (*TitleSetter)(NSWindow *, SEL, NSWindowTitleVisibility);
static IMP originalTitle;

static void setVisibility(NSWindow *window, SEL selector, NSWindowTitleVisibility requested) {
    if (pthread_main_np() && saved) {
        [saved setObject:@(requested) forKey:window];
        requested = NSWindowTitleHidden;
    }
    ((TitleSetter)originalTitle)(window, selector, requested);
}

static int installEffect(void) {
    int rc = hookWindow(@selector(setTitleVisibility:), (IMP)setVisibility, &originalTitle);
    return rc == EW_OK ? installProxy() : rc;
}

static void applyEffect(NSWindow *window) {
    if (![saved objectForKey:window]) [saved setObject:@(window.titleVisibility) forKey:window];
    if (window.titleVisibility != NSWindowTitleHidden)
        ((TitleSetter)originalTitle)(window, @selector(setTitleVisibility:), NSWindowTitleHidden);
    applyProxy(window);
}

static void restoreEffect(id item, NSNumber *value) {
    [(NSWindow *)item setTitleVisibility:value.integerValue];
}

static void finishRestore(void) { releaseProxies(); }
