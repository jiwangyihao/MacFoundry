/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.more-menu"
#define MODULE_NAME "MacFoundry More Menu"
#include "MenuSupport.h"

static NSMapTable<NSMenuItem *, NSNumber *> *folded;
static NSMenuItem *control, *toggle;
static BOOL collapsed;
static IMP previousHidden;
static NSUserDefaults *preferences;

static NSDictionary *defaults(void) { return @{@"collapsed":@YES}; }

// Only items that were visible are ours to restore. An explicit host hide
// during collapse releases our claim even if the item was already hidden.
static void releaseItem(NSMenuItem *item, BOOL show) {
    NSNumber *keys = [folded objectForKey:item];
    if (!keys) return;
    [folded removeObjectForKey:item];
    objc_setAssociatedObject(item, collapsedKey(), nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    item.allowsKeyEquivalentWhenHidden = keys.boolValue;
    if (show) item.hidden = NO;
}

static void hidden(NSMenuItem *item, SEL cmd, BOOL value) {
    if (pthread_main_np() && !syncing && [folded objectForKey:item]) {
        if (!value) return;
        syncing = YES;
        releaseItem(item, NO);
        syncing = NO;
    }
    ((void (*)(NSMenuItem *, SEL, BOOL))previousHidden)(item, cmd, value);
}

static void reconcileMenu(void) {
    NSMenu *root = NSApp.mainMenu;
    NSMenuItem *app = root.itemArray.firstObject;
    if (control.menu != root) [control.menu removeItem:control];
    for (NSMenuItem *item in folded.keyEnumerator.allObjects)
        if (!collapsed || item.menu != root || item == app) releaseItem(item, YES);
    if (!app || app == control) return;
    if (!control.menu) [root addItem:control];
    toggle.title = collapsed ? uiText("Expand Menus") : uiText("Collapse Menus");
    if (!collapsed) return;
    for (NSMenuItem *item in root.itemArray) {
        if (item == app || item == control || item.hidden || item.isSeparatorItem) continue;
        [folded setObject:@(item.allowsKeyEquivalentWhenHidden) forKey:item];
        objc_setAssociatedObject(item, collapsedKey(), @YES, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        item.allowsKeyEquivalentWhenHidden = YES;
        item.hidden = YES;
    }
}

static void performCommand(id sender) {
    if (sender != toggle) return;
    collapsed = !collapsed;
    [preferences setBool:collapsed forKey:NSBundle.mainBundle.bundleIdentifier];
    syncMenu();
}

static void applyConfig(NSDictionary *previous) {
    (void)previous;
    collapsed = [config[@"collapsed"] boolValue];
    [preferences setBool:collapsed forKey:NSBundle.mainBundle.bundleIdentifier];
    syncMenu();
}

static int start(void) {
    folded = [NSMapTable weakToStrongObjectsMapTable];
    preferences = [[NSUserDefaults alloc] initWithSuiteName:uiText(MODULE_ID)];
    NSNumber *remembered = [preferences objectForKey:NSBundle.mainBundle.bundleIdentifier];
    collapsed = remembered ? remembered.boolValue : [config[@"collapsed"] boolValue];
    int rc = installMenu();
    if (rc) return rc;
    rc = hookClass(NSMenuItem.class, @selector(setHidden:), (IMP)hidden, &previousHidden);
    if (rc) return rc;
    control = [[NSMenuItem alloc] initWithTitle:uiText("More") action:NULL keyEquivalent:uiText("")];
    control.identifier = uiText("com.macfoundry.more-menu.control");
    control.submenu = [[NSMenu alloc] initWithTitle:uiText("More")];
    toggle = commandItem(uiText("Expand Menus"), uiText("com.macfoundry.more-menu.toggle"));
    [control.submenu addItem:toggle];
    syncMenu();
    return EW_OK;
}

static void stop(void) {
    [control.menu removeItem:control];
    removeCommand(toggle);
    for (NSMenuItem *item in folded.keyEnumerator.allObjects) releaseItem(item, YES);
    folded = nil;
    toggle = control = nil;
    preferences = nil;
}

static NSDictionary *metrics(void) {
    return @{@"collapsed":@(collapsed), @"foldedCount":@(folded.count), @"installed":@(control.menu != nil)};
}
