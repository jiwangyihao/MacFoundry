/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define EFFECT_CAP EW_CAP_HOOK_LAYOUT
#include "Batch3.h"

// AppKit caches labels after controls are removed. Constant NSString objects in
// an unloadable Mach-O image are not valid storage for those caches.
static NSString *uiText(const char *s) { return [NSString stringWithUTF8String:s]; }

// Route only controls targeting this private button. No ObjC class registration,
// global key monitor, or private selectors. AppKit always supplies the sender.
static NSButton *router;
static IMP previousClick, previousMainMenu;
static BOOL syncing;
static void performCommand(id sender);
static void reconcileMenu(void);
static const void *collapsedKey(void) { return sel_registerName("com.macfoundry.more-menu.collapsed.v1"); }

static void performClick(id receiver, SEL cmd, id sender) {
    if (pthread_main_np() && enabled && receiver == router) performCommand(sender);
    else ((void (*)(id, SEL, id))previousClick)(receiver, cmd, sender);
}

static void syncMenu(void) {
    if (syncing || !enabled) return;
    syncing = YES;
    reconcileMenu();
    syncing = NO;
}

static void changedMenu(NSApplication *app, SEL cmd, NSMenu *menu) {
    ((void (*)(NSApplication *, SEL, NSMenu *))previousMainMenu)(app, cmd, menu);
    if (pthread_main_np()) syncMenu();
}

static int installMenu(void) {
    router = [NSButton new];
    SEL click = @selector(performClick:);
    Class cls = NSButton.class;
    while (class_getInstanceMethod(class_getSuperclass(cls), click) == class_getInstanceMethod(cls, click))
        cls = class_getSuperclass(cls);
    int rc = hookClass(cls, click, (IMP)performClick, &previousClick);
    if (!rc) rc = hookClass(NSApplication.class, @selector(setMainMenu:), (IMP)changedMenu, &previousMainMenu);
    if (rc) return rc;
    for (NSString *name in @[NSMenuDidAddItemNotification, NSMenuDidRemoveItemNotification,
                             NSMenuDidChangeItemNotification]) {
        observe(name, nil, ^(NSNotification *n) {
            NSMenu *root = NSApp.mainMenu;
            if (n.object == root || n.object == root.itemArray.firstObject.submenu) syncMenu();
        });
    }
    return EW_OK;
}

static NSMenuItem *commandItem(NSString *label, NSString *identifier) {
    NSMenuItem *item = [[NSMenuItem alloc] initWithTitle:label action:@selector(performClick:) keyEquivalent:uiText("")];
    item.identifier = identifier;
    item.target = router;
    return item;
}

static void removeCommand(NSMenuItem *item) {
    item.target = nil;
    item.action = NULL;
    [item.menu removeItem:item];
    router = nil;
}
