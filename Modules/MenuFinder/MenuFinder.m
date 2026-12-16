/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.menu-finder"
#define MODULE_NAME "MacFoundry Menu Finder"
#include "MenuSupport.h"

static NSMenuItem *launcher;
static NSPanel *panel;
static NSSearchField *query;
static NSStackView *results;
static NSTextField *summary;
static __weak NSWindow *document;
static NSUInteger executions;
static BOOL searching;

static NSDictionary *defaults(void) { return @{@"shortcutEnabled":@YES}; }

static BOOL visible(NSMenuItem *item) {
    return !item.hidden || objc_getAssociatedObject(item, collapsedKey()) != nil;
}

static BOOL recentMenu(NSMenuItem *parent) {
    if ([parent.identifier localizedCaseInsensitiveContainsString:@"recent"]) return YES;
    for (NSMenuItem *child in parent.submenu.itemArray)
        if (child.action == @selector(clearRecentDocuments:)) return YES;
    return NO;
}

static BOOL actionable(NSMenuItem *item) {
    return item != launcher && !item.submenu && item.action && !item.separatorItem &&
           item.enabled && visible(item) && item.title.length &&
           [NSApp targetForAction:item.action to:item.target from:item] != nil;
}

// Keep only live items in memory, never menu titles, paths or searches in telemetry.
static void collect(NSMenu *menu, NSString *prefix, NSString *needle, NSMutableArray *matches) {
    [menu update];
    for (NSMenuItem *item in menu.itemArray) {
        if (!visible(item) || !item.enabled || item.separatorItem || item == launcher) continue;
        if (item.submenu && recentMenu(item)) continue;
        NSString *path = prefix.length ? [NSString stringWithFormat:@"%@ › %@", prefix, item.title] : item.title;
        if (item.submenu) collect(item.submenu, path, needle, matches);
        else if (actionable(item) && (!needle.length || [path localizedStandardContainsString:needle])) {
            NSButton *button = [NSButton buttonWithTitle:path target:router action:@selector(performClick:)];
            button.identifier = uiText("com.macfoundry.menu-finder.result");
            button.bordered = NO;
            button.alignment = NSTextAlignmentLeft;
            button.lineBreakMode = NSLineBreakByTruncatingMiddle;
            button.keyEquivalent = matches.count ? uiText("") : uiText("\r");
            button.keyEquivalentModifierMask = 0;
            button.cell.representedObject = @[item, NSStringFromSelector(item.action)];
            [matches addObject:button];
        }
    }
}

static void resetResults(void) {
    for (NSButton *button in results.arrangedSubviews) {
        button.target = nil;
        button.action = NULL;
        button.cell.representedObject = nil;
        [button removeFromSuperview];
    }
}

static void search(void) {
    if (searching) return;
    searching = YES;
    resetResults();
    NSMutableArray *matches = [NSMutableArray array];
    collect(NSApp.mainMenu, @"", [query.stringValue stringByTrimmingCharactersInSet:
        NSCharacterSet.whitespaceAndNewlineCharacterSet], matches);
    for (NSButton *button in matches) {
        [results addArrangedSubview:button];
        [button.widthAnchor constraintEqualToAnchor:results.widthAnchor].active = YES;
        [button.heightAnchor constraintEqualToConstant:29].active = YES;
    }
    if (matches.count == 0) summary.stringValue = uiText("No available commands");
    else if (matches.count == 1) summary.stringValue = uiText("1 available command");
    else summary.stringValue = [NSString stringWithFormat:@"%lu available commands", (unsigned long)matches.count];
    // The standard AppKit document view is not flipped. Keep short lists at the
    // top and reveal the first result again after a long list was scrolled.
    NSSize size = results.enclosingScrollView.contentSize;
    size.height = MAX(size.height, results.fittingSize.height);
    [results.superview setFrameSize:size];
    [results.superview layoutSubtreeIfNeeded];
    NSView *first = matches.firstObject;
    [first scrollRectToVisible:first.bounds];
    searching = NO;
}

static void present(void) {
    if (!panel) {
        panel = [[NSPanel alloc] initWithContentRect:NSMakeRect(0, 0, 540, 380)
            styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskUtilityWindow
            backing:NSBackingStoreBuffered defer:NO];
        panel.title = uiText("Find Menu Command");
        panel.identifier = uiText("com.macfoundry.menu-finder.panel");
        panel.releasedWhenClosed = NO;
        panel.floatingPanel = YES;
        panel.hidesOnDeactivate = YES;
        query = [[NSSearchField alloc] initWithFrame:NSMakeRect(16, 330, 508, 30)];
        query.placeholderString = uiText("Search this application’s menus");
        query.sendsSearchStringImmediately = YES;
        query.target = router;
        query.action = @selector(performClick:);
        [panel.contentView addSubview:query];
        summary = [NSTextField labelWithString:uiText("")];
        summary.frame = NSMakeRect(20, 303, 500, 19);
        summary.textColor = NSColor.secondaryLabelColor;
        summary.font = [NSFont systemFontOfSize:12];
        [panel.contentView addSubview:summary];
        NSScrollView *scroll = [[NSScrollView alloc] initWithFrame:NSMakeRect(16, 12, 508, 282)];
        scroll.hasVerticalScroller = YES;
        scroll.drawsBackground = NO;
        results = [[NSStackView alloc] initWithFrame:scroll.bounds];
        results.orientation = NSUserInterfaceLayoutOrientationVertical;
        results.alignment = NSLayoutAttributeLeading;
        results.spacing = 3;
        results.translatesAutoresizingMaskIntoConstraints = NO;
        NSView *canvas = [[NSView alloc] initWithFrame:scroll.contentView.bounds];
        scroll.documentView = canvas;
        [canvas addSubview:results];
        [NSLayoutConstraint activateConstraints:@[
            [results.leadingAnchor constraintEqualToAnchor:canvas.leadingAnchor],
            [results.topAnchor constraintEqualToAnchor:canvas.topAnchor],
            [results.widthAnchor constraintEqualToAnchor:canvas.widthAnchor]
        ]];
        [panel.contentView addSubview:scroll];
        [panel center];
        observe(NSControlTextDidChangeNotification, query, ^(NSNotification *note) { (void)note; search(); });
        observe(NSWindowWillCloseNotification, panel, ^(NSNotification *note) {
            (void)note;
            resetResults();
            query.stringValue = uiText("");
        });
    }
    if (NSApp.keyWindow != panel) document = NSApp.keyWindow;
    query.stringValue = uiText("");
    search();
    [panel makeKeyAndOrderFront:nil];
    [panel makeFirstResponder:query];
}

static BOOL stillAttached(NSMenuItem *item) {
    NSMenu *menu = item.menu;
    while (menu && menu != NSApp.mainMenu) {
        NSMenu *parent = menu.supermenu;
        NSInteger idx = [parent indexOfItemWithSubmenu:menu];
        if (!parent || idx < 0) return NO;
        NSMenuItem *ancestor = [parent itemAtIndex:idx];
        if (!visible(ancestor) || !ancestor.enabled || recentMenu(ancestor)) return NO;
        menu = parent;
    }
    return menu && menu == NSApp.mainMenu;
}

static void performCommand(id sender) {
    if (sender == launcher) { present(); return; }
    if (sender == query) {
        if (NSApp.currentEvent.type != NSEventTypeKeyDown || NSApp.currentEvent.keyCode != 36) return;
        sender = results.arrangedSubviews.firstObject;
    }
    if (!sender || ![results.arrangedSubviews containsObject:sender]) return;
    NSArray *record = [(NSButton *)sender cell].representedObject;
    NSMenuItem *item = record.firstObject;
    [panel orderOut:nil];
    [document makeKeyWindow];
    [item.menu update];
    NSMenu *menu = item.menu;
    NSInteger index = [menu indexOfItem:item];
    if (index < 0 || !stillAttached(item) || !actionable(item) || ![record.lastObject isEqual:NSStringFromSelector(item.action)]) {
        search();
        [panel makeKeyAndOrderFront:nil];
        return;
    }
    resetResults();
    query.stringValue = uiText("");
    ++executions;
    [menu performActionForItemAtIndex:index];
}

static void reconcileMenu(void) {
    NSMenu *app = NSApp.mainMenu.itemArray.firstObject.submenu;
    if (launcher.menu == app) return;
    [launcher.menu removeItem:launcher];
    if (app) [app insertItem:launcher atIndex:0];
    if (panel.visible) search();
}

static void applyConfig(NSDictionary *previous) {
    (void)previous;
    launcher.keyEquivalentModifierMask = NSEventModifierFlagCommand | NSEventModifierFlagOption;
    launcher.keyEquivalent = [config[@"shortcutEnabled"] boolValue] ? uiText("k") : uiText("");
}

static int start(void) {
    executions = 0;
    int rc = installMenu();
    if (rc) return rc;
    launcher = commandItem(uiText("Find Menu Command…"), uiText("com.macfoundry.menu-finder.launch"));
    applyConfig(nil);
    syncMenu();
    return EW_OK;
}

static void stop(void) {
    [panel orderOut:nil];
    resetResults();
    query.target = nil;
    query.action = NULL;
    [panel close];
    removeCommand(launcher);
    panel = nil;
    query = nil;
    results = nil;
    summary = nil;
    launcher = nil;
    document = nil;
}

static NSDictionary *metrics(void) {
    return @{@"installed":@(launcher.menu != nil), @"panelVisible":@(panel.visible),
             @"resultCount":@(results.arrangedSubviews.count), @"executions":@(executions)};
}
