/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.preview-no-sidebar"
#define TARGET_ID "com.apple.Preview"
#define CONFIG_KEY @"hideOnOpen"
#define DESCRIPTION "Collapse the sidebar once for a newly opened PDF or image."
#define HOST_WINDOW_DIAGNOSTICS
#include "HostModule.h"
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>

static NSHashTable<NSWindow *> *seen;
static NSHashTable<NSSplitViewItem *> *owned;
static NSMutableArray *observers;
static IMP originalCollapse;
static NSHashTable<NSWindow *> *documentWindows;
static __weak NSWindow *lastUnmatched;

// Only type names, structural relationships and split state leave the main queue.
// Never ask a controller to load a view or serialize a view's description.
enum { MaxWindows = 6, MaxControllers = 32, MaxViews = 512, MaxDepth = 16,
       MaxSplits = 8, MaxPanes = 12 };

typedef struct {
    NSUInteger controllers, views;
    BOOL truncated;
} Scan;

static id className(id object) {
    return object ? NSStringFromClass([object class]) : NSNull.null;
}

static NSArray *controllerChildren(NSViewController *root, NSMapTable *owners, Scan *scan, NSUInteger depth) {
    if (root.isViewLoaded) [owners setObject:root forKey:root.view];
    NSMutableArray *children = [NSMutableArray array];
    for (NSViewController *child in root.childViewControllers) {
        if (depth == MaxDepth || scan->controllers == MaxControllers) {
            scan->truncated = YES;
            break;
        }
        ++scan->controllers;
        [children addObject:@{@"class":className(child),
                              @"children":controllerChildren(child, owners, scan, depth + 1)}];
    }
    return children;
}

static NSDictionary *splitStructure(NSSplitView *split, NSArray *path, NSMapTable *owners, Scan *scan) {
    id delegate = split.delegate;
    BOOL managed = [delegate isKindOfClass:NSSplitViewController.class];
    NSViewController *controller = [owners objectForKey:split];
    if (!controller && managed) controller = delegate;
    BOOL splitController = [controller isKindOfClass:NSSplitViewController.class];
    NSArray *panes = split.arrangedSubviews;
    NSMutableArray *views = [NSMutableArray array];
    for (NSView *pane in panes) {
        if (views.count == MaxPanes) { scan->truncated = YES; break; }
        [views addObject:@{@"class":className(pane), @"hidden":@(pane.hidden),
                           @"isSubviewCollapsed":@([split isSubviewCollapsed:pane])}];
    }
    NSMutableArray *items = [NSMutableArray array];
    NSSplitViewController *owner = managed ? delegate : (splitController ? (NSSplitViewController *)controller : nil);
    if (owner.isViewLoaded) {
        for (NSSplitViewItem *item in owner.splitViewItems) {
            if (items.count == MaxPanes) { scan->truncated = YES; break; }
            [items addObject:@{@"controller":className(item.viewController), @"behavior":@(item.behavior),
                               @"sidebar":@(item.behavior == NSSplitViewItemBehaviorSidebar),
                               @"canCollapse":@(item.canCollapse), @"collapsed":@(item.collapsed)}];
        }
    }
    return @{@"class":className(split), @"path":[path copy], @"vertical":@(split.vertical),
             @"arrangedSubviewCount":@(panes.count), @"panes":views, @"delegate":className(delegate),
             @"delegateIsSplitController":@(managed), @"controller":className(controller),
             @"controllerIsSplitController":@(splitController), @"items":items};
}

static void collectSplits(NSView *view, NSMutableArray *path, NSMutableArray *splits,
                          NSMapTable *owners, Scan *scan) {
    if (!view) return;
    ++scan->views;
    [path addObject:className(view)];
    if ([view isKindOfClass:NSSplitView.class])
        [splits addObject:splitStructure((NSSplitView *)view, path, owners, scan)];
    for (NSView *child in view.subviews) {
        if (path.count == MaxDepth || scan->views == MaxViews || splits.count == MaxSplits) {
            scan->truncated = YES;
            break;
        }
        collectSplits(child, path, splits, owners, scan);
    }
    [path removeLastObject];
}

static NSDictionary *windowStructure(NSWindow *window) {
    Scan scan = {0};
    NSViewController *root = window.contentViewController;
    NSView *content = window.contentView;
    NSMapTable *owners = [NSMapTable strongToStrongObjectsMapTable];
    NSArray *children = controllerChildren(root, owners, &scan, 0);
    NSMutableArray *splits = [NSMutableArray array];
    collectSplits(content, [NSMutableArray array], splits, owners, &scan);
    return @{@"windowNumber":@(window.windowNumber), @"contentViewController":className(root),
             @"children":children, @"contentView":className(content),
             @"splitViews":splits, @"truncated":@(scan.truncated)};
}

static BOOL isDocumentType(UTType *type) {
    return [type conformsToType:UTTypePDF] || [type conformsToType:UTTypeImage];
}

static NSDictionary *windowDiagnostics(NSDictionary *base, size_t capacity) {
    NSMutableArray *windows = [NSMutableArray array];
    NSWindow *priority = lastUnmatched;
    if (priority.visible) [windows addObject:priority];
    BOOL truncated = NO;
    for (NSWindow *window in NSApp.windows) {
        if (window == priority || !window.visible) continue;
        if (![documentWindows containsObject:window]) {
            // Windows already open at enable are not processed by openedWindow.
            NSDocument *doc = window.windowController.document;
            NSString *uti = [doc isKindOfClass:NSDocument.class] ? doc.fileType : nil;
            if (!uti.length || !isDocumentType([UTType typeWithIdentifier:uti])) continue;
        }
        if (windows.count == MaxWindows) { truncated = YES; break; }
        [windows addObject:window];
    }
    NSMutableDictionary *metrics = [base mutableCopy];
    NSMutableArray *structures = [NSMutableArray array];
    // Leave room for the mandatory SDK fields and never cut a JSON object in half.
    size_t remaining = capacity > 384 ? MIN(capacity - 384, 48 * 1024) : 0;
    for (NSWindow *window in windows) {
        NSDictionary *structure = windowStructure(window);
        NSUInteger bytes = [NSJSONSerialization dataWithJSONObject:structure options:0 error:NULL].length + 1;
        if (bytes > remaining) { truncated = YES; break; }
        [structures addObject:structure];
        remaining -= bytes;
    }
    metrics[@"windowStructures"] = structures;
    metrics[@"structuresTruncated"] = @(truncated);
    return metrics;
}

static NSSplitViewItem *sidebarItem(NSSplitViewController *controller) {
    for (NSSplitViewItem *item in controller.splitViewItems)
        if (item.behavior == NSSplitViewItemBehaviorSidebar) return item;
    return nil;
}

static NSSplitViewItem *sidebar(NSViewController *controller) {
    if ([controller isKindOfClass:NSSplitViewController.class]) {
        NSSplitViewItem *item = sidebarItem((NSSplitViewController *)controller);
        if (item) return item;
    }
    for (NSViewController *child in controller.childViewControllers) {
        NSSplitViewItem *found = sidebar(child);
        if (found) return found;
    }
    return nil;
}

// Some document windows embed a managed split without a root view controller.
static NSSplitViewItem *sidebarInLoadedViews(NSView *view) {
    if ([view isKindOfClass:NSSplitView.class]) {
        id delegate = [(NSSplitView *)view delegate];
        if ([delegate isKindOfClass:NSSplitViewController.class] && [delegate isViewLoaded]) {
            NSSplitViewItem *item = sidebarItem(delegate);
            if (item) return item;
        }
    }
    for (NSView *child in view.subviews) {
        NSSplitViewItem *item = sidebarInLoadedViews(child);
        if (item) return item;
    }
    return nil;
}

typedef void (*CollapseSetter)(NSSplitViewItem *, SEL, BOOL);
static void userCollapse(NSSplitViewItem *item, SEL selector, BOOL value) {
    // The first later host request transfers ownership, even if the final value is YES again.
    if (pthread_main_np()) [owned removeObject:item];
    ((CollapseSetter)originalCollapse)(item, selector, value);
}

static void openedWindow(NSWindow *window) {
    if (window.isVisible == NO || [seen containsObject:window]) return;
    NSDocument *doc = window.windowController.document;
    NSURL *url = [doc isKindOfClass:NSDocument.class] ? doc.fileURL : nil;
    if (!url) url = window.representedURL;
    if (!url.isFileURL) return;
    UTType *type = [UTType typeWithFilenameExtension:url.pathExtension];
    if (!isDocumentType(type)) return;
    [documentWindows addObject:window];
    NSViewController *root = window.contentViewController;
    NSSplitViewItem *item = root ? sidebar(root) : sidebarInLoadedViews(window.contentView);
    if (!item) { lastUnmatched = window; outcome = @"no-standard-sidebar"; return; }
    [seen addObject:window];
    if (item.collapsed) { outcome = @"already-collapsed"; return; }
    // canCollapse governs divider gestures, not the standard programmatic collapsed setter.
    ((CollapseSetter)originalCollapse)(item, @selector(setCollapsed:), YES);
    if (!item.collapsed) { outcome = @"collapse-declined"; return; }
    [owned addObject:item];
    ++effects;
    outcome = @"collapsed";
}

static int startAdapter(void) {
    Method setter = class_getInstanceMethod(NSSplitViewItem.class, @selector(setCollapsed:));
    if (!setter) return EW_ERR_NOT_SUPPORTED;
    seen = [NSHashTable weakObjectsHashTable];
    owned = [NSHashTable weakObjectsHashTable];
    documentWindows = [NSHashTable weakObjectsHashTable];
    for (NSWindow *window in NSApp.windows) [seen addObject:window];
    originalCollapse = method_setImplementation(setter, (IMP)userCollapse);
    observers = [NSMutableArray array];
    for (NSString *name in @[NSWindowDidBecomeKeyNotification, NSWindowDidChangeOcclusionStateNotification,
                             NSWindowDidUpdateNotification]) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) {
                if (pthread_main_np() && [note.object isKindOfClass:NSWindow.class]) openedWindow(note.object);
            }];
        [observers addObject:token];
    }
    return EW_OK;
}

static int stopAdapter(void) {
    Method setter = class_getInstanceMethod(NSSplitViewItem.class, @selector(setCollapsed:));
    if (method_getImplementation(setter) != (IMP)userCollapse) {
        outcome = @"sidebar-hook-busy";
        return EW_ERR_RUNTIME;
    }
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    method_setImplementation(setter, originalCollapse);
    originalCollapse = NULL;
    for (NSSplitViewItem *item in owned) if (item.collapsed) item.collapsed = NO;
    owned = nil;
    seen = nil;
    documentWindows = nil;
    lastUnmatched = nil;
    return EW_OK;
}
static NSUInteger activeHooks(void) { return observers.count + (originalCollapse != NULL); }
