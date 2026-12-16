/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.finder-sidebar"
#define TARGET_ID "com.apple.finder"
#define CONFIG_KEY @"colorIcons"
#define DESCRIPTION "Color standard Finder sidebar locations with system symbols."
#define HOST_WINDOW_SELECTION
#include "HostModule.h"

// A weak key never keeps a recycled row alive. Remember both images so that a later
// Finder-provided replacement wins over our rollback.
static NSMapTable<NSImageView *, NSArray *> *changes;
static NSDictionary<NSString *, NSArray *> *locations;
static NSMutableArray *observers;
static BOOL updating;

static void addLocation(NSMutableDictionary *map, NSSearchPathDirectory directory,
                        NSSearchPathDomainMask domain, NSString *symbol, NSColor *color) {
    for (NSURL *url in [NSFileManager.defaultManager URLsForDirectory:directory inDomains:domain])
        map[url.path.stringByStandardizingPath] = @[symbol, color];
}

static NSDictionary *standardLocations(void) {
    NSMutableDictionary *map = [NSMutableDictionary dictionary];
    addLocation(map, NSDesktopDirectory, NSUserDomainMask, @"desktopcomputer", NSColor.systemBlueColor);
    addLocation(map, NSDocumentDirectory, NSUserDomainMask, @"doc.fill", NSColor.systemOrangeColor);
    addLocation(map, NSDownloadsDirectory, NSUserDomainMask, @"arrow.down.circle.fill", NSColor.systemGreenColor);
    addLocation(map, NSApplicationDirectory, NSLocalDomainMask, @"app.fill", NSColor.systemIndigoColor);
    addLocation(map, NSMusicDirectory, NSUserDomainMask, @"music.note", NSColor.systemPinkColor);
    addLocation(map, NSMoviesDirectory, NSUserDomainMask, @"film.fill", NSColor.systemPurpleColor);
    addLocation(map, NSPicturesDirectory, NSUserDomainMask, @"photo.fill", NSColor.systemTealColor);
    map[NSHomeDirectory()] = @[@"house.fill", NSColor.systemYellowColor];
    return map;
}

static void colorRow(NSOutlineView *outline, NSInteger row, NSTableCellView *cell) {
    NSImageView *icon = cell.imageView;
    if (!icon || ![icon isDescendantOf:cell]) return;
    id item = [outline itemAtRow:row];
    NSURL *url = [item isKindOfClass:NSURL.class] ? item : cell.accessibilityURL;
    if (!url && [cell.objectValue isKindOfClass:NSURL.class]) url = cell.objectValue;
    NSString *path = url.isFileURL ? url.path.stringByStandardizingPath : nil;
    NSArray *role = path ? locations[path] : nil;
    NSArray *record = [changes objectForKey:icon];
    if (record) {
        if ([record[2] isEqual:path]) return; // Do not overwrite subsequent host changes.
        if (icon.image == record[1]) icon.image = record[0];
        [changes removeObjectForKey:icon];
    }
    NSImage *original = icon.image;
    if (!role || !original.isTemplate) return;
    // AppKit can retain the symbol name beyond dlclose; never lend it an image literal.
    NSString *name = [NSString stringWithUTF8String:[role[0] UTF8String]];
    NSImage *symbol = [NSImage imageWithSystemSymbolName:name accessibilityDescription:original.accessibilityDescription];
    NSImageSymbolConfiguration *palette = [NSImageSymbolConfiguration configurationWithPaletteColors:@[role[1]]];
    NSImage *replacement = [[symbol imageWithSymbolConfiguration:palette] copy];
    if (!replacement) { outcome = @"symbol-unavailable"; return; }
    replacement.template = NO;
    replacement.size = original.size;
    [changes setObject:@[original, replacement, path] forKey:icon];
    icon.image = replacement;
    ++effects;
    outcome = @"colored-standard-location";
}

static void sourceLists(NSView *root) {
    if ([root isKindOfClass:NSOutlineView.class]) {
        NSOutlineView *outline = (NSOutlineView *)root;
        if (outline.effectiveStyle != NSTableViewStyleSourceList || !outline.outlineTableColumn) return;
        NSInteger column = [outline.tableColumns indexOfObjectIdenticalTo:outline.outlineTableColumn];
        if (column == NSNotFound) return;
        [outline enumerateAvailableRowViewsUsingBlock:^(NSTableRowView *rowView, NSInteger row) {
            if (row < 0 || row >= outline.numberOfRows || rowView.isGroupRowStyle) return;
            NSView *cell = [outline viewAtColumn:column row:row makeIfNecessary:NO];
            if ([cell isKindOfClass:NSTableCellView.class]) colorRow(outline, row, (NSTableCellView *)cell);
        }];
        return;
    }
    for (NSView *child in root.subviews) sourceLists(child);
}

static void inspectControllers(NSViewController *controller) {
    if ([controller isKindOfClass:NSSplitViewController.class]) {
        for (NSSplitViewItem *item in [(NSSplitViewController *)controller splitViewItems]) {
            if (item.behavior == NSSplitViewItemBehaviorSidebar && !item.collapsed && item.viewController.isViewLoaded)
                sourceLists(item.viewController.view);
        }
    }
    for (NSViewController *child in controller.childViewControllers) inspectControllers(child);
}

static void refresh(NSWindow *window) {
    if (selectedWindowNumber && window.windowNumber != selectedWindowNumber) return;
    if (updating || !window.visible || [window isKindOfClass:NSPanel.class]) return;
    updating = YES;
    inspectControllers(window.contentViewController);
    updating = NO;
}

static int startAdapter(void) {
    changes = [NSMapTable weakToStrongObjectsMapTable];
    locations = standardLocations();
    observers = [NSMutableArray array];
    for (NSString *name in @[NSWindowDidBecomeKeyNotification, NSWindowDidUpdateNotification,
                             NSWindowDidChangeOcclusionStateNotification]) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) {
                if (pthread_main_np() && [note.object isKindOfClass:NSWindow.class]) refresh(note.object);
            }];
        [observers addObject:token];
    }
    for (NSWindow *window in NSApp.windows) refresh(window);
    return EW_OK;
}

static int stopAdapter(void) {
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    for (NSImageView *icon in changes) {
        NSArray *record = [changes objectForKey:icon];
        if (icon.image == record[1]) icon.image = record[0];
    }
    changes = nil;
    locations = nil;
    return EW_OK;
}
static NSUInteger activeHooks(void) { return observers.count; }
