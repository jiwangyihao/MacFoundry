/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define MODULE_ID "com.macfoundry.terminal-copy-on-select"
#define TARGET_ID "com.apple.Terminal"
#define CONFIG_KEY @"copyOnSelect"
#define DESCRIPTION "Copy a completed terminal mouse selection to the local pasteboard."
#include "HostModule.h"

typedef void (*WindowEvent)(NSWindow *, SEL, NSEvent *);
static IMP previous;
static __weak NSView *selectionView;
static NSRange before;
static NSInteger pasteboardVersion;
static NSUInteger dispatchDepth;
static NSPasteboard *board;

// Only inspect the view under this mouse gesture, never the window's text/history.
static BOOL isTerminalArea(NSView *view) {
    if ([view.accessibilitySubrole isEqual:NSAccessibilitySecureTextFieldSubrole]) return NO;
    if ([view isKindOfClass:NSTextView.class]) {
        NSTextView *text = (NSTextView *)view;
        if (text.isFieldEditor || !text.isSelectable || text.isEditable) return NO;
    } else if (![view.accessibilityRole isEqual:NSAccessibilityTextAreaRole]) return NO;
    for (NSView *parent = view; parent; parent = parent.superview)
        if ([parent isKindOfClass:NSTextField.class]) return NO;
    return YES;
}

static NSRange selectedRange(NSView *view) {
    return [view isKindOfClass:NSTextView.class] ? [(NSTextView *)view selectedRange]
                                                 : view.accessibilitySelectedTextRange;
}

static void beginSelection(NSWindow *window, NSEvent *event) {
    selectionView = nil;
    if (event.modifierFlags & (NSEventModifierFlagControl | NSEventModifierFlagCommand)) return;
    NSView *root = window.contentView;
    NSPoint point = [root.superview convertPoint:event.locationInWindow fromView:nil];
    for (NSView *v = [root hitTest:point]; v; v = v.superview) {
        if (!isTerminalArea(v)) continue;
        selectionView = v;
        before = selectedRange(v);
        pasteboardVersion = board.changeCount;
        return;
    }
}

static void finishSelection(NSWindow *window) {
    NSView *v = selectionView;
    selectionView = nil;
    if (!v || v.window != window || !isTerminalArea(v)) return;
    NSRange range = selectedRange(v);
    if (!range.length || range.location == NSNotFound || NSEqualRanges(before, range)) {
        outcome = @"no-new-selection";
        return;
    }
    if (board.changeCount != pasteboardVersion) { outcome = @"clipboard-changed"; return; }
    NSString *selection = [v isKindOfClass:NSTextView.class]
        ? [[(NSTextView *)v textStorage] attributedSubstringFromRange:range].string
        : v.accessibilitySelectedText;
    if (!selection.length) { outcome = @"selection-unavailable"; return; }
    [board prepareForNewContentsWithOptions:NSPasteboardContentsCurrentHostOnly];
    if ([board setString:selection forType:NSPasteboardTypeString]) {
        ++effects;
        outcome = @"copied";
    } else outcome = @"pasteboard-write-failed";
}

static void sendEvent(NSWindow *window, SEL selector, NSEvent *event) {
    WindowEvent original = (WindowEvent)previous;
    if (!pthread_main_np() || (event.type != NSEventTypeLeftMouseDown && event.type != NSEventTypeLeftMouseUp)) {
        original(window, selector, event);
        return;
    }
    ++dispatchDepth;
    @try {
        if (event.type == NSEventTypeLeftMouseDown) beginSelection(window, event);
        original(window, selector, event);
        // Text views may consume mouseUp inside their own tracking loop.
        if (event.type == NSEventTypeLeftMouseUp || !(NSEvent.pressedMouseButtons & 1)) finishSelection(window);
    } @finally { --dispatchDepth; }
}

static int startAdapter(void) {
    Method method = class_getInstanceMethod(NSWindow.class, @selector(sendEvent:));
    if (!method) return EW_ERR_NOT_SUPPORTED;
    board = NSPasteboard.generalPasteboard;
    if (!board) return EW_ERR_RUNTIME;
    previous = method_setImplementation(method, (IMP)sendEvent);
    return EW_OK;
}

static int stopAdapter(void) {
    Method method = class_getInstanceMethod(NSWindow.class, @selector(sendEvent:));
    if (dispatchDepth || method_getImplementation(method) != (IMP)sendEvent) {
        outcome = @"event-dispatch-or-hook-busy";
        return EW_ERR_RUNTIME;
    }
    method_setImplementation(method, previous);
    previous = NULL;
    selectionView = nil;
    board = nil;
    return EW_OK;
}
static NSUInteger activeHooks(void) { return previous != NULL; }
