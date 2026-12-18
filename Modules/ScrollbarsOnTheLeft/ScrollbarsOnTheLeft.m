/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>

static int prepareConfiguration(NSDictionary *next);
#define MODULE_ID "com.macfoundry.scrollbars-on-the-left"
#define MODULE_DESCRIPTION "Place vertical scroll bars on the left without changing document direction"
#define MODULE_VALIDATE prepareConfiguration
#include "../MEMiniMe/Batch2Module.h"

static IMP originalTile, originalSetStyle;
static BOOL tiling;
// Weak keys never keep documents alive; the value identifies the last layout
// pass. Batch2's scalar claims track each host's latest requested style.
static NSMapTable<NSScrollView *, NSDictionary *> *managed;

static NSDictionary *moduleDefaults(void) {
    return @{@"enabled": @YES, @"forceLegacyScrollerStyle": @NO, @"skipRightToLeft": @YES};
}

static BOOL documentWindow(NSWindow *window) {
    return (window.styleMask & NSWindowStyleMaskTitled) && ![window isKindOfClass:NSPanel.class] &&
           !window.isSheet && window.level == NSNormalWindowLevel;
}

static BOOL eligible(NSScrollView *scroll) {
    if (!documentWindow(scroll.window) || !scroll.hasVerticalScroller || scroll.hiddenOrHasHiddenAncestor)
        return NO;
    if ([configuration[@"skipRightToLeft"] boolValue] &&
        scroll.userInterfaceLayoutDirection == NSUserInterfaceLayoutDirectionRightToLeft) return NO;
    NSScroller *bar = scroll.verticalScroller;
    return bar && !bar.hidden && bar.superview == scroll && scroll.contentView.superview == scroll;
}

static void setStyle(NSScrollView *scroll, SEL cmd, NSScrollerStyle requested) {
    NSScrollerStyle effective = (NSScrollerStyle)mfBeginRequest(scroll, @selector(scrollerStyle), requested);
    @try {
        ((void (*)(NSScrollView *, SEL, NSScrollerStyle))originalSetStyle)(scroll, cmd, effective);
    } @finally {
        mfEndRequest(scroll, @selector(scrollerStyle));
    }
}

static void shift(NSScrollView *scroll, NSView *view, CGFloat dx, CGFloat right) {
    if (view.superview != scroll || view.hidden) return;
    NSRect frame = NSOffsetRect(view.frame, dx, 0);
    // A horizontal ruler can run all the way to the original right border.
    frame.size.width = MIN(NSWidth(frame), MAX(0, right - NSMinX(frame)));
    view.frame = frame;
}

static void placeOnLeft(NSScrollView *scroll) {
    NSScroller *bar = scroll.verticalScroller;
    NSClipView *clip = scroll.contentView;
    NSRect vertical = bar.frame, content = clip.frame;
    if (NSIsEmptyRect(vertical) || NSIsEmptyRect(content) || NSMaxX(vertical) <= NSMinX(content)) return;

    CGFloat left = NSMinX(content);
    // AppKit can extend the clip under the bar even in legacy mode when
    // rulers are visible. Reuse only the gutter it actually left vacant.
    BOOL overlay = scroll.scrollerStyle == NSScrollerStyleOverlay;
    CGFloat gutter = overlay ? 0 : MAX(0, NSMaxX(vertical) - NSMaxX(content));
    CGFloat dx = MAX(NSWidth(vertical), gutter);
    CGFloat reserve = dx - gutter;
    if (NSWidth(content) <= reserve) return;
    if (scroll.rulersVisible) {
        NSRulerView *ruler = scroll.hasVerticalRuler ? scroll.verticalRulerView : nil;
        if (ruler.superview == scroll && !ruler.hidden) left = MIN(left, NSMinX(ruler.frame));
        shift(scroll, ruler, dx, NSMaxX(scroll.bounds));
        if (scroll.hasHorizontalRuler) shift(scroll, scroll.horizontalRulerView, dx, NSMaxX(scroll.bounds));
    }
    if (scroll.hasHorizontalScroller) shift(scroll, scroll.horizontalScroller, dx, NSMaxX(content) + gutter);
    content.origin.x += dx;
    content.size.width -= reserve;
    [bar setFrameOrigin:NSMakePoint(left, NSMinY(vertical))];
    clip.frame = content;
}

static void nativeTile(NSScrollView *scroll, SEL cmd) {
    ((void (*)(NSScrollView *, SEL))originalTile)(scroll, cmd);
}

static void tile(NSScrollView *scroll, SEL cmd) {
    if (!pthread_main_np() || tiling || mfReleasing || !managed) {
        nativeTile(scroll, cmd);
        return;
    }
    tiling = YES;
    @try {
        nativeTile(scroll, cmd);
        BOOL include = eligible(scroll);
        BOOL force = include && [configuration[@"forceLegacyScrollerStyle"] boolValue];
        NSDictionary *last = [managed objectForKey:scroll];
        NSScrollerStyle style = scroll.scrollerStyle;
        if (force && (last != configuration || style != NSScrollerStyleLegacy)) {
            mfClaimBits(scroll, @selector(scrollerStyle), @selector(setScrollerStyle:),
                        NSUIntegerMax, NSScrollerStyleLegacy);
        } else if (!include && last) {
            mfReleaseProperty(scroll, @selector(scrollerStyle));
            [managed removeObjectForKey:scroll];
        }
        if (include && last != configuration) [managed setObject:configuration forKey:scroll];
        if (style != scroll.scrollerStyle) nativeTile(scroll, cmd);
        if (include) placeOnLeft(scroll);
    } @finally {
        tiling = NO;
    }
}

static void visit(NSView *view) {
    if ([view isKindOfClass:NSScrollView.class]) {
        NSScrollView *scroll = (NSScrollView *)view;
        NSDictionary *last = [managed objectForKey:scroll];
        // Window updates also discover views attached after their initial tile.
        // Don't trigger a new display cycle for an already settled layout.
        if (eligible(scroll) ? last != configuration : last != nil) [scroll tile];
    }
    for (NSView *child in view.subviews) visit(child);
}

static int moduleApply(NSWindow *window) {
    if (managed && !tiling && documentWindow(window)) visit(window.contentView);
    return EW_OK;
}

static int installLayout(BOOL resuming) {
    // Batch2 adds the order hook on initial enable. A live resume may need
    // to reinstall it, or already own it from an initially disabled config.
    int rc = canRevertHooks();
    if (rc != EW_OK) return rc;
    if (resuming && !hookCount)
        rc = hookWindow(@selector(orderWindow:relativeTo:), (IMP)orderWindow, &originalOrder);
    if (rc == EW_OK) rc = hookClass(NSScrollView.class, @selector(tile), (IMP)tile, &originalTile);
    if (rc == EW_OK) rc = hookClass(NSScrollView.class, @selector(setScrollerStyle:),
                                    (IMP)setStyle, &originalSetStyle);
    if (rc != EW_OK) {
        // A rejected live update returns directly from Batch2's validator.
        // No document is managed yet; leave no partial callbacks behind.
        revertHooks();
        return rc;
    }
    managed = [NSMapTable weakToStrongObjectsMapTable];
    return EW_OK;
}

static int moduleInstall(void) {
    return [configuration[@"enabled"] boolValue] ? installLayout(NO) : EW_OK;
}

static void moduleRestore(void) {
    NSArray<NSScrollView *> *views = managed.keyEnumerator.allObjects;
    managed = nil;
    mfReleaseClaims();
    for (NSScrollView *scroll in views) [scroll tile];
}

// Batch2 calls this after validating all keys but before enumerating windows.
// Change the cooperative chain even when the last document has closed.
static int prepareConfiguration(NSDictionary *next) {
    if (!moduleEnabled || [next[@"enabled"] boolValue] == (managed != nil)) return EW_OK;
    if (tiling || applying) return EW_ERR_RUNTIME;
    if (managed) {
        int rc = canRevertHooks();
        if (rc != EW_OK) return rc;
        revertHooks();
        moduleRestore();
        return EW_OK;
    }
    return installLayout(YES);
}
