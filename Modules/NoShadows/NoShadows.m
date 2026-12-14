/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.no-shadows"
#define CONFIG_KEY @"hideShadow"
#define MODULE_DESCRIPTION "Hide AppKit window shadows"
#include "ClassicWindow.h"
#include "ScalarOwnership.h"

typedef void (*ShadowSetter)(NSWindow *, SEL, BOOL);
static IMP original;

static void setShadow(NSWindow *window, SEL selector, BOOL requested) {
    BOOL effective = mfBeginRequest(window, @selector(hasShadow), requested) != 0;
    ((ShadowSetter)original)(window, selector, effective);
    mfEndRequest(window, @selector(hasShadow));
}

static int installEffect(void) {
    return hookWindow(@selector(setHasShadow:), (IMP)setShadow, &original);
}

static void applyEffect(NSWindow *window) {
    if (![saved objectForKey:window]) [saved setObject:@(window.hasShadow) forKey:window];
    mfClaimBits(window, @selector(hasShadow), @selector(setHasShadow:), 1, 0);
}

static void restoreEffect(id item, NSNumber *value) { (void)item; (void)value; }
static void finishRestore(void) { mfReleaseClaims(); }
