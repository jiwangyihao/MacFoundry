/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.window-icon-hider"
#define CONFIG_KEY @"hideIcon"
#define MODULE_DESCRIPTION "Hide document proxy icons without changing document URLs"
#include "ClassicWindow.h"
#include "ProxyOwnership.h"

static int installEffect(void) { return installProxy(); }

static void applyEffect(NSWindow *window) {
    if (![saved objectForKey:window]) [saved setObject:@YES forKey:window];
    applyProxy(window);
}

static void restoreEffect(id item, NSNumber *value) { (void)item; (void)value; }
static void finishRestore(void) { releaseProxies(); }
