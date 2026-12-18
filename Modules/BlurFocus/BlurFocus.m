/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#import <CoreImage/CoreImage.h>
#include <math.h>

static int validateBlur(NSDictionary *config);
#define MODULE_ID "com.macfoundry.blur-focus"
#define MODULE_DESCRIPTION "Blur unfocused AppKit windows with Core Image"
#define MODULE_VALIDATE validateBlur
#include "../MEMiniMe/Batch2Module.h"

static NSString *filterName;
// The view can change while its window stays open. Snapshot only the view,
// presence of an array and CI mode, never the host's list of filters.
static NSMapTable<NSWindow *, NSArray *> *targets;
static __weak NSWindow *focusKeyWindow, *focusMainWindow;
static BOOL appActive, focusDirty;
static NSMutableSet<NSWindow *> *closing;
static NSMutableArray *focusObservers;

static NSDictionary *moduleDefaults(void) {
    return @{@"blurUnfocused":@YES, @"blurRadius":@4.0, @"includeTitlebar":@YES};
}

static int validateBlur(NSDictionary *config) {
    double radius = [config[@"blurRadius"] doubleValue];
    return isfinite(radius) && radius >= 0 && radius <= 20 ? EW_OK : EW_ERR_INVALID_ARG;
}

static NSUInteger blurIndex(NSArray<CIFilter *> *filters) {
    for (NSUInteger i = 0; i < filters.count; ++i) {
        if ([filters[i].name isEqualToString:filterName]) return i;
    }
    return NSNotFound;
}

static void unblur(NSWindow *window) {
    NSArray *snapshot = [targets objectForKey:window];
    if (!snapshot) return;
    NSView *view = snapshot[0];
    NSArray *live = view.contentFilters;
    NSUInteger index = blurIndex(live);
    if (index != NSNotFound) {
        if (live.count == 1) {
            view.contentFilters = [snapshot[1] boolValue] ? @[] : nil;
        } else {
            NSMutableArray *remaining = [live mutableCopy];
            [remaining removeObjectAtIndex:index];
            view.contentFilters = remaining;
        }
    }
    BOOL originalCI = [snapshot[2] boolValue];
    if (view.layerUsesCoreImageFilters != originalCI) view.layerUsesCoreImageFilters = originalCI;
    mfReleaseProperty(view, @selector(wantsLayer));
    [targets removeObjectForKey:window];
}

static NSView *blurTarget(NSWindow *window) {
    if (![configuration[@"blurUnfocused"] boolValue] || [configuration[@"blurRadius"] doubleValue] == 0 ||
        !window.visible || [window isKindOfClass:NSPanel.class] ||
        (appActive && (window == focusKeyWindow || window == focusMainWindow))) return nil;
    NSView *content = window.contentView;
    if ([configuration[@"includeTitlebar"] boolValue]) return content.superview ?: content;
    return content;
}

static int updateWindow(NSWindow *window) {
    NSView *view = blurTarget(window);
    NSView *previous = [targets objectForKey:window].firstObject;
    if (previous && previous != view) unblur(window);
    if (!view) return EW_OK;

    // Batch2 drops scalar claims on configuration changes, not the CI snapshot.
    if (previous != view || ![mfProperties objectForKey:view].count) {
        int rc = mfEnsureBooleanSetter(view, @selector(wantsLayer), @selector(setWantsLayer:));
        if (rc != EW_OK) return rc;
        if (previous != view) {
            [targets setObject:@[view, @(view.contentFilters != nil), @(view.layerUsesCoreImageFilters)]
                        forKey:window];
        }
        mfClaimBits(view, @selector(wantsLayer), @selector(setWantsLayer:), 0, 1);
    }
    if (!view.layerUsesCoreImageFilters) view.layerUsesCoreImageFilters = YES;

    NSArray<CIFilter *> *live = view.contentFilters;
    NSUInteger index = blurIndex(live);
    NSNumber *radius = configuration[@"blurRadius"];
    if (index != NSNotFound && [[live[index] valueForKey:kCIInputRadiusKey] isEqual:radius]) return EW_OK;

    CIFilter *blur = [CIFilter filterWithName:@"CIGaussianBlur"];
    if (!blur) return EW_ERR_NOT_SUPPORTED;
    blur.name = filterName;
    [blur setValue:radius forKey:kCIInputRadiusKey];
    NSMutableArray *next = [live mutableCopy] ?: [NSMutableArray array];
    if (index == NSNotFound) [next addObject:blur];
    else next[index] = blur;
    view.contentFilters = next;
    return EW_OK;
}

// A setter can post several notifications, even closing another window that
// has already disappeared from NSApp.windows. Drain before returning to Batch2;
// keep all closing windows excluded until the last nested pass has settled.
static int drainFocus(void) {
    int rc = EW_OK;
    while (focusDirty && rc == EW_OK) {
        focusDirty = NO;
        for (NSWindow *window in closing.allObjects) unblur(window);
        for (NSWindow *window in NSApp.windows) {
            if ([closing containsObject:window]) continue;
            rc = updateWindow(window);
            if (focusDirty || rc != EW_OK) break;
        }
    }
    closing = nil;
    return rc;
}

static int moduleApply(NSWindow *window) {
    int rc = focusDirty ? EW_OK : updateWindow(window);
    return rc == EW_OK && focusDirty ? drainFocus() : rc;
}

static void focusChanged(NSNotification *note) {
    if (!pthread_main_np() || !moduleEnabled) return;
    NSString *name = note.name;
    if ([name isEqualToString:NSApplicationDidBecomeActiveNotification]) appActive = YES;
    else if ([name isEqualToString:NSApplicationDidResignActiveNotification]) appActive = NO;
    else {
        NSWindow *window = note.object;
        BOOL close = [name isEqualToString:NSWindowWillCloseNotification];
        if (close) {
            if (!closing) closing = [NSMutableSet set];
            [closing addObject:window];
        }
        if ([name isEqualToString:NSWindowDidBecomeKeyNotification]) focusKeyWindow = window;
        if ([name isEqualToString:NSWindowDidBecomeMainNotification]) focusMainWindow = window;
        if (window == focusKeyWindow && (close || [name isEqualToString:NSWindowDidResignKeyNotification]))
            focusKeyWindow = nil;
        if (window == focusMainWindow && (close || [name isEqualToString:NSWindowDidResignMainNotification]))
            focusMainWindow = nil;
    }
    focusDirty = YES;
    if (applying) return;
    applying = YES;
    runtimeError = drainFocus();
    applying = NO;
}

static int moduleInstall(void) {
    targets = [NSMapTable weakToStrongObjectsMapTable];
    filterName = [NSString stringWithFormat:@MODULE_ID ".%@", NSUUID.UUID.UUIDString];
    appActive = NSApp.isActive;
    focusKeyWindow = NSApp.keyWindow;
    focusMainWindow = NSApp.mainWindow;
    focusObservers = [NSMutableArray array];
    for (NSString *name in @[NSApplicationDidBecomeActiveNotification, NSApplicationDidResignActiveNotification,
            NSWindowDidBecomeKeyNotification, NSWindowDidResignKeyNotification,
            NSWindowDidBecomeMainNotification, NSWindowDidResignMainNotification, NSWindowWillCloseNotification]) {
        id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:nil
            usingBlock:^(NSNotification *note) { focusChanged(note); }];
        [focusObservers addObject:token];
    }
    return EW_OK;
}

static void moduleRestore(void) {
    for (id token in focusObservers) [NSNotificationCenter.defaultCenter removeObserver:token];
    focusObservers = nil;
    for (NSWindow *window in targets.keyEnumerator.allObjects) unblur(window);
    targets = nil;
    filterName = nil;
    closing = nil;
    focusDirty = NO;
    focusKeyWindow = nil;
    focusMainWindow = nil;
}
