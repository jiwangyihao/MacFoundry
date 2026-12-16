/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#define EFFECT_CAP EW_CAP_HOOK_WINDOW
#include "Batch3.h"

// Host-owned data contains no pointers into either loadable image. AfloatX is
// slot 1; boolean requests compose, and its explicit opacity wins a tie.
typedef struct {
    BOOL active, floating, passThrough, spaces;
    NSInteger number;
    CGFloat opacity;
} Policy;

typedef struct {
    NSWindowLevel level;
    CGFloat alpha;
    BOOL ignores;
    NSWindowCollectionBehavior behavior;
} Appearance;

typedef struct {
    Appearance requested;
    unsigned writing;
    BOOL fullscreen;
} Snapshot;

static NSMutableData *policies;
static NSMapTable<NSWindow *, NSMutableData *> *snapshots;
static IMP previousLevel, previousAlpha, previousIgnores, previousBehavior, previousOrder;
static const void *policyKey(void) { return sel_registerName("com.macfoundry.afloat.policies.v1"); }
static const void *stateKey(void) { return sel_registerName("com.macfoundry.afloat.windows.v1"); }

static NSDictionary *defaults(void) {
    return @{@"windowNumber":@0, @"alwaysOnTop":@YES, @"opacity":@1, @"clickThrough":@NO, @"allSpaces":@NO};
}

static BOOL eligible(NSWindow *w) {
    return (w.styleMask & NSWindowStyleMaskTitled) && ![w isKindOfClass:NSPanel.class] && !w.sheetParent;
}

static BOOL matches(Policy p, NSWindow *w) {
    return p.active && (!p.number || p.number == w.windowNumber);
}

static Appearance effective(NSWindow *w, Snapshot *s) {
    Appearance out = s->requested;
    const Policy *owners = policies.bytes;
    BOOL fullscreen = s->fullscreen || (w.styleMask & NSWindowStyleMaskFullScreen);
    for (int i = 0; i < 2; ++i) {
        Policy p = owners[i];
        if (!matches(p, w)) continue;
        if (!fullscreen && p.floating) out.level = MAX(out.level, NSFloatingWindowLevel);
        if (p.opacity < 1) out.alpha = p.opacity;
        if (p.passThrough) out.ignores = YES;
        if (!fullscreen && p.spaces) {
            out.behavior &= ~NSWindowCollectionBehaviorMoveToActiveSpace;
            out.behavior |= NSWindowCollectionBehaviorCanJoinAllSpaces;
        }
    }
    return out;
}

static void refresh(NSWindow *w, BOOL closing) {
    NSMutableData *data = [snapshots objectForKey:w];
    Snapshot *s = data.mutableBytes;
    if (s && s->writing) return;
    const Policy *owners = policies.bytes;
    BOOL selected = !closing && eligible(w) && (matches(owners[0], w) || matches(owners[1], w));
    if (!s) {
        if (!selected) return;
        data = [NSMutableData dataWithLength:sizeof(Snapshot)];
        s = data.mutableBytes;
        s->requested = (Appearance){w.level, w.alphaValue, w.ignoresMouseEvents, w.collectionBehavior};
        [snapshots setObject:data forKey:w];
    }
    Appearance out = selected ? effective(w, s) : s->requested;
    ++s->writing;
    if (w.level != out.level) w.level = out.level;
    if (w.alphaValue != out.alpha) w.alphaValue = out.alpha;
    if (w.ignoresMouseEvents != out.ignores) w.ignoresMouseEvents = out.ignores;
    if (w.collectionBehavior != out.behavior) w.collectionBehavior = out.behavior;
    --s->writing;
    if (!selected) [snapshots removeObjectForKey:w];
}

// The outer owner records the host request exactly once. The other image sees
// writing != 0, so it cannot mistake our effective value for a host change.
#define SETTER(NAME, TYPE, FIELD, PREVIOUS) \
static void NAME(NSWindow *window, SEL cmd, TYPE value) { \
    void (*original)(NSWindow *, SEL, TYPE) = (void *)PREVIOUS; \
    Snapshot *s = pthread_main_np() ? [snapshots objectForKey:window].mutableBytes : NULL; \
    if (!s || s->writing) { original(window, cmd, value); return; } \
    s->requested.FIELD = value; \
    ++s->writing; \
    original(window, cmd, effective(window, s).FIELD); \
    --s->writing; \
}
SETTER(setLevel, NSWindowLevel, level, previousLevel)
SETTER(setAlpha, CGFloat, alpha, previousAlpha)
SETTER(setIgnores, BOOL, ignores, previousIgnores)
SETTER(setBehavior, NSWindowCollectionBehavior, behavior, previousBehavior)
#undef SETTER

static void ordered(NSWindow *w, SEL cmd, NSWindowOrderingMode mode, NSInteger relative) {
    ((void (*)(NSWindow *, SEL, NSWindowOrderingMode, NSInteger))previousOrder)(w, cmd, mode, relative);
    if (pthread_main_np() && enabled && mode != NSWindowOut) refresh(w, NO);
}

static void updateWindows(void) {
    for (NSWindow *w in snapshots.keyEnumerator.allObjects) refresh(w, NO);
    for (NSWindow *w in NSApp.windows) if (![snapshots objectForKey:w]) refresh(w, NO);
}

static void applyConfig(NSDictionary *previous) {
    (void)previous;
    Policy *owners = policies.mutableBytes;
    owners[OWNER_INDEX] = (Policy){YES, [config[@"alwaysOnTop"] boolValue], [config[@"clickThrough"] boolValue],
        [config[@"allSpaces"] boolValue], [config[@"windowNumber"] integerValue], [config[@"opacity"] doubleValue]};
    updateWindows();
}

static int start(void) {
    policies = objc_getAssociatedObject(NSApp, policyKey());
    snapshots = objc_getAssociatedObject(NSApp, stateKey());
    if (!policies) {
        policies = [NSMutableData dataWithLength:2 * sizeof(Policy)];
        snapshots = [NSMapTable mapTableWithKeyOptions:NSPointerFunctionsWeakMemory | NSPointerFunctionsObjectPointerPersonality
                                           valueOptions:NSPointerFunctionsStrongMemory];
        objc_setAssociatedObject(NSApp, policyKey(), policies, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        objc_setAssociatedObject(NSApp, stateKey(), snapshots, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
    int rc = hookClass(NSWindow.class, @selector(setLevel:), (IMP)setLevel, &previousLevel);
    if (!rc) rc = hookClass(NSWindow.class, @selector(setAlphaValue:), (IMP)setAlpha, &previousAlpha);
    if (!rc) rc = hookClass(NSWindow.class, @selector(setIgnoresMouseEvents:), (IMP)setIgnores, &previousIgnores);
    if (!rc) rc = hookClass(NSWindow.class, @selector(setCollectionBehavior:), (IMP)setBehavior, &previousBehavior);
    if (!rc) rc = hookClass(NSWindow.class, @selector(orderWindow:relativeTo:), (IMP)ordered, &previousOrder);
    if (rc) return rc;
    observe(NSWindowWillCloseNotification, nil, ^(NSNotification *n) { refresh(n.object, YES); });
    observe(NSWindowDidBecomeKeyNotification, nil, ^(NSNotification *n) { refresh(n.object, NO); });
    for (NSString *name in @[NSWindowWillEnterFullScreenNotification, NSWindowDidExitFullScreenNotification]) {
        observe(name, nil, ^(NSNotification *n) {
            Snapshot *s = [snapshots objectForKey:n.object].mutableBytes;
            if (s) s->fullscreen = [n.name isEqual:NSWindowWillEnterFullScreenNotification];
            refresh(n.object, NO);
        });
    }
    applyConfig(nil);
    return EW_OK;
}

static void stop(void) {
    Policy *owners = policies.mutableBytes;
    owners[OWNER_INDEX] = (Policy){0};
    updateWindows();
    if (!owners[0].active && !owners[1].active) {
        objc_setAssociatedObject(NSApp, stateKey(), nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        objc_setAssociatedObject(NSApp, policyKey(), nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
    snapshots = nil;
    policies = nil;
}

static NSDictionary *metrics(void) {
    NSMutableArray *rows = [NSMutableArray array];
    const Policy *owners = policies.bytes;
    for (NSWindow *w in NSApp.windows) {
        if (!eligible(w) || w.windowNumber <= 0) continue;
        [rows addObject:@{@"windowNumber":@(w.windowNumber), @"selected":@(matches(owners[OWNER_INDEX], w)),
            @"level":@(w.level), @"opacity":@(w.alphaValue), @"clickThrough":@(w.ignoresMouseEvents),
            @"allSpaces":@((w.collectionBehavior & NSWindowCollectionBehaviorCanJoinAllSpaces) != 0)}];
    }
    return @{@"windows":rows, @"config":config};
}
