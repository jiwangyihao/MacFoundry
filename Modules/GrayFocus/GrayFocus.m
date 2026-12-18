/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#import <CoreImage/CoreImage.h>
#include <math.h>

static int validateGrayFocus(NSDictionary *config);
#define MODULE_ID "com.macfoundry.gray-focus"
#define MODULE_DESCRIPTION "Desaturate unfocused AppKit windows with Core Image"
#define MODULE_VALIDATE validateGrayFocus
#include "../MEMiniMe/Batch2Module.h"

// Keep the exact view even if a host replaces its content view. Non-owned
// filters are always read live; only the original nil/empty distinction is saved.
static NSMapTable<NSWindow *, NSArray *> *filtered;
static NSString *filterName;
static NSMutableArray *observers;
static BOOL appActive;
static __weak NSWindow *focusKeyWindow, *focusMainWindow;

static NSDictionary *moduleDefaults(void) {
    return @{@"desaturateUnfocused":@YES, @"saturation":@0.0, @"includeTitlebar":@YES};
}

static int validateGrayFocus(NSDictionary *config) {
    double saturation = [config[@"saturation"] doubleValue];
    return isfinite(saturation) && saturation >= 0 && saturation <= 1 ? EW_OK : EW_ERR_INVALID_ARG;
}

static NSUInteger filterIndex(NSArray<CIFilter *> *filters) {
    NSUInteger index = 0;
    for (CIFilter *filter in filters) {
        if ([filter.name isEqualToString:filterName]) return index;
        ++index;
    }
    return NSNotFound;
}

static void restoreWindow(NSWindow *window) {
    NSArray *record = [filtered objectForKey:window];
    if (!record) return;
    NSView *view = record[0];
    NSArray *live = view.contentFilters;
    NSUInteger index = filterIndex(live);
    if (index != NSNotFound) {
        NSMutableArray *remaining = [live mutableCopy];
        [remaining removeObjectAtIndex:index];
        NSArray *restored = remaining.count || [record[1] boolValue] ? remaining : nil;
        view.contentFilters = restored;
    }
    mfReleaseProperty(view, @selector(wantsLayer));
    [filtered removeObjectForKey:window];
}

static int moduleApply(NSWindow *window) {
    NSView *view = nil;
    if ([configuration[@"desaturateUnfocused"] boolValue] && window.visible &&
        ![window isKindOfClass:NSPanel.class] && !(appActive && (window == focusKeyWindow || window == focusMainWindow))) {
        view = window.contentView;
        if ([configuration[@"includeTitlebar"] boolValue]) view = view.superview ?: view;
    }
    NSView *previous = [filtered objectForKey:window].firstObject;
    if (previous && previous != view) restoreWindow(window);
    if (!view) return EW_OK;

    // Batch2 releases scalar claims before a live configuration update.
    if (previous != view || ![mfProperties objectForKey:view].count) {
        int rc = mfEnsureBooleanSetter(view, @selector(wantsLayer), @selector(setWantsLayer:));
        if (rc != EW_OK) return rc;
        if (previous != view) [filtered setObject:@[view, @(view.contentFilters != nil)] forKey:window];
        mfClaimBits(view, @selector(wantsLayer), @selector(setWantsLayer:), 0, 1);
    }

    NSArray<CIFilter *> *live = view.contentFilters;
    NSUInteger index = filterIndex(live);
    NSNumber *saturation = configuration[@"saturation"];
    if (index != NSNotFound && [[live[index] valueForKey:kCIInputSaturationKey] isEqual:saturation])
        return EW_OK;

    CIFilter *filter = [CIFilter filterWithName:@"CIColorControls"];
    if (!filter) return EW_ERR_NOT_SUPPORTED;
    [filter setDefaults];
    filter.name = filterName;
    [filter setValue:saturation forKey:kCIInputSaturationKey];
    NSMutableArray *next = [live mutableCopy] ?: [NSMutableArray array];
    if (index == NSNotFound) [next addObject:filter];
    else next[index] = filter;
    view.contentFilters = next;
    return EW_OK;
}

static void focusChanged(NSNotification *note) {
    if (!pthread_main_np() || !moduleEnabled || applying) return;
    if (note.object == NSApp) {
        appActive = [note.name isEqualToString:NSApplicationDidBecomeActiveNotification];
        applyWindows();
        return;
    }
    NSWindow *window = note.object;
    BOOL closing = [note.name isEqualToString:NSWindowWillCloseNotification];
    if ([note.name isEqualToString:NSWindowDidBecomeMainNotification]) focusMainWindow = window;
    if ([note.name isEqualToString:NSWindowDidBecomeKeyNotification]) focusKeyWindow = window;
    if (focusMainWindow == window && (closing || [note.name isEqualToString:NSWindowDidResignMainNotification]))
        focusMainWindow = nil;
    if (focusKeyWindow == window && (closing || [note.name isEqualToString:NSWindowDidResignKeyNotification]))
        focusKeyWindow = nil;
    applying = YES;
    if (closing) restoreWindow(window);
    else runtimeError = moduleApply(window);
    applying = NO;
}

static int moduleInstall(void) {
    filtered = [NSMapTable weakToStrongObjectsMapTable];
    filterName = [NSString stringWithFormat:@MODULE_ID ".%@", NSUUID.UUID.UUIDString];
    appActive = NSApp.isActive;
    // Seed existing focus once, then consume each transition directly. The
    // key and main windows can differ, and either may survive deactivation.
    focusKeyWindow = NSApp.keyWindow;
    focusMainWindow = NSApp.mainWindow;
    observers = [NSMutableArray array];
    for (NSString *name in @[NSWindowDidBecomeMainNotification, NSWindowDidResignMainNotification,
             NSWindowDidBecomeKeyNotification, NSWindowDidResignKeyNotification,
             NSWindowWillCloseNotification, NSApplicationDidBecomeActiveNotification,
             NSApplicationDidResignActiveNotification]) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) { focusChanged(note); }];
        [observers addObject:token];
    }
    return EW_OK;
}

static void moduleRestore(void) {
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    for (NSWindow *window in filtered.keyEnumerator.allObjects) restoreWindow(window);
    focusKeyWindow = nil;
    focusMainWindow = nil;
    filtered = nil;
    filterName = nil;
}
