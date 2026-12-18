/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
static int validateZestyWin(NSDictionary *config);
#define MODULE_ID "com.macfoundry.zesty-win"
#define MODULE_DESCRIPTION "Reversible vibrancy behind standard AppKit window content"
#define MODULE_VALIDATE validateZestyWin
#include "../MEMiniMe/Batch2Module.h"

static NSMapTable<NSWindow *, NSDictionary *> *windows;
static id closeObserver;
typedef NSMapTable<NSView *, NSArray *> Backgrounds;

static NSDictionary *moduleDefaults(void) {
    return @{@"enabled": @YES, @"material": @"hudWindow", @"blendingMode": @"behindWindow",
             @"state": @"active", @"transparentContentBackground": @YES};
}

static NSInteger materialForName(NSString *name) {
    if ([name isEqualToString:@"hudWindow"]) return NSVisualEffectMaterialHUDWindow;
    if ([name isEqualToString:@"sidebar"]) return NSVisualEffectMaterialSidebar;
    if ([name isEqualToString:@"underWindowBackground"]) return NSVisualEffectMaterialUnderWindowBackground;
    if ([name isEqualToString:@"popover"]) return NSVisualEffectMaterialPopover;
    if ([name isEqualToString:@"headerView"]) return NSVisualEffectMaterialHeaderView;
    return NSNotFound;
}

static NSInteger blendingModeForName(NSString *name) {
    if ([name isEqualToString:@"behindWindow"]) return NSVisualEffectBlendingModeBehindWindow;
    if ([name isEqualToString:@"withinWindow"]) return NSVisualEffectBlendingModeWithinWindow;
    return NSNotFound;
}

static NSInteger stateForName(NSString *name) {
    if ([name isEqualToString:@"active"]) return NSVisualEffectStateActive;
    if ([name isEqualToString:@"inactive"]) return NSVisualEffectStateInactive;
    if ([name isEqualToString:@"followsWindowActiveState"]) return NSVisualEffectStateFollowsWindowActiveState;
    return NSNotFound;
}

static int validateZestyWin(NSDictionary *config) {
    if (materialForName(config[@"material"]) == NSNotFound ||
        blendingModeForName(config[@"blendingMode"]) == NSNotFound ||
        stateForName(config[@"state"]) == NSNotFound) return EW_ERR_INVALID_ARG;
    return EW_OK;
}

static void clearBackgrounds(NSView *view, NSVisualEffectView *effect, Backgrounds *saved) {
    if (view == effect) return;
    if ([view isKindOfClass:NSScrollView.class] ||
        ([view isKindOfClass:NSTextView.class] && ![(NSTextView *)view isFieldEditor])) {
        // NSScrollView forwards these properties to its clip view; don't save the same state twice.
        id surface = view;
        NSColor *color = [surface backgroundColor];
        BOOL draws = [surface drawsBackground];
        if (![saved objectForKey:view])
            [saved setObject:@[color ?: NSNull.null, @(draws)] forKey:view];
        if (color && ![color isEqual:NSColor.clearColor]) [surface setBackgroundColor:NSColor.clearColor];
        if ([surface drawsBackground]) [surface setDrawsBackground:NO];
    }
    for (NSView *child in view.subviews) clearBackgrounds(child, effect, saved);
}

static void restoreBackgrounds(Backgrounds *saved) {
    for (id surface in saved) {
        NSArray *original = [saved objectForKey:surface];
        [surface setBackgroundColor:original[0] == NSNull.null ? nil : original[0]];
        [surface setDrawsBackground:[original[1] boolValue]];
    }
    [saved removeAllObjects];
}

static void restoreWindow(NSWindow *window) {
    NSDictionary *saved = [windows objectForKey:window];
    if (!saved) return;
    [saved[@"effect"] removeFromSuperview];
    restoreBackgrounds(saved[@"backgrounds"]);
    window.backgroundColor = saved[@"color"] == NSNull.null ? nil : saved[@"color"];
    mfReleaseProperty(window, @selector(isOpaque));
    [windows removeObjectForKey:window];
}

static int moduleInstall(void) {
    windows = [NSMapTable weakToStrongObjectsMapTable];
    closeObserver = [NSNotificationCenter.defaultCenter addObserverForName:NSWindowWillCloseNotification
        object:nil queue:nil usingBlock:^(NSNotification *note) {
            if (!pthread_main_np()) return;
            BOOL wasApplying = applying;
            applying = YES;
            restoreWindow(note.object);
            applying = wasApplying;
        }];
    return EW_OK;
}

static int moduleApply(NSWindow *window) {
    NSView *content = window.contentView;
    if (![configuration[@"enabled"] boolValue] || !content || !window.visible || [window isKindOfClass:NSPanel.class]) {
        restoreWindow(window);
        return EW_OK;
    }
    NSDictionary *saved = [windows objectForKey:window];
    NSVisualEffectView *effect = saved[@"effect"];
    if (!saved) {
        effect = [[NSVisualEffectView alloc] initWithFrame:content.bounds];
        effect.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        saved = @{@"effect": effect, @"color": window.backgroundColor ?: NSNull.null,
                  @"backgrounds": [NSMapTable weakToStrongObjectsMapTable]};
        [windows setObject:saved forKey:window];
    }
    if (window.opaque || ![mfProperties objectForKey:window].count) {
        int rc = mfEnsureBooleanSetter(window, @selector(isOpaque), @selector(setOpaque:));
        if (rc != EW_OK) return rc;
        mfClaimBits(window, @selector(isOpaque), @selector(setOpaque:), 1, 0);
    }
    if (![window.backgroundColor isEqual:NSColor.clearColor]) window.backgroundColor = NSColor.clearColor;
    NSVisualEffectMaterial material = materialForName(configuration[@"material"]);
    NSVisualEffectBlendingMode blendingMode = blendingModeForName(configuration[@"blendingMode"]);
    NSVisualEffectState effectState = stateForName(configuration[@"state"]);
    if (effect.material != material) effect.material = material;
    if (effect.blendingMode != blendingMode) effect.blendingMode = blendingMode;
    if (effect.state != effectState) effect.state = effectState;

    Backgrounds *backgrounds = saved[@"backgrounds"];
    if (effect.superview != content) restoreBackgrounds(backgrounds);
    if (content.subviews.firstObject != effect) {
        [effect removeFromSuperview];
        [content addSubview:effect positioned:NSWindowBelow relativeTo:nil];
    }
    if (!NSEqualRects(effect.frame, content.bounds)) effect.frame = content.bounds;
    if ([configuration[@"transparentContentBackground"] boolValue])
        clearBackgrounds(content, effect, backgrounds);
    else if (backgrounds.count) restoreBackgrounds(backgrounds);
    return EW_OK;
}

static void moduleRestore(void) {
    if (closeObserver) [NSNotificationCenter.defaultCenter removeObserver:closeObserver];
    closeObserver = nil;
    for (NSWindow *window in windows.keyEnumerator.allObjects) restoreWindow(window);
    windows = nil;
}
