/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

// Included only by title/icon modules. Association keys are process-lifetime SELs.
// Foundation objects carry shared ownership, never function pointers to unloaded images.
static NSHashTable<NSButton *> *proxyButtons;
static IMP originalHidden;
static IMP originalButton;
static const void *proxyKey(void) { return sel_registerName("com.macfoundry.classic.proxy.v1"); }
// Shared records can outlive the first owner image. Never put its constant-string
// objects or constant NSNumber objects into another image's live ownership record.
#define PROXY_FIELD(text) [NSString stringWithUTF8String:text]
#define PROXY_OWNER [NSString stringWithUTF8String:MODULE_ID]

typedef void (*HiddenSetter)(NSView *, SEL, BOOL);
typedef NSButton *(*ButtonGetter)(NSWindow *, SEL, NSWindowButton);

static void hiddenSetter(NSView *view, SEL selector, BOOL hidden) {
    NSMutableDictionary *state = objc_getAssociatedObject(view, proxyKey());
    if (pthread_main_np() && state) {
        NSUInteger depth = [state[PROXY_FIELD("depth")] unsignedIntegerValue];
        if (!depth) state[PROXY_FIELD("requested")] = @(hidden);
        state[PROXY_FIELD("depth")] = @(depth + 1);
        ((HiddenSetter)originalHidden)(view, selector, YES);
        state[PROXY_FIELD("depth")] = @(depth);
    } else ((HiddenSetter)originalHidden)(view, selector, hidden);
}

static void claimProxy(NSButton *button) {
    if (!button) return;
    NSMutableDictionary *state = objc_getAssociatedObject(button, proxyKey());
    if (!state) {
        state = [NSMutableDictionary dictionary];
        state[PROXY_FIELD("requested")] = @(button.hidden);
        state[PROXY_FIELD("owners")] = [NSMutableSet set];
        state[PROXY_FIELD("depth")] = [NSNumber numberWithUnsignedInteger:0];
        objc_setAssociatedObject(button, proxyKey(), state, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
    [state[PROXY_FIELD("owners")] addObject:PROXY_OWNER];
    [proxyButtons addObject:button];
    if (!button.hidden) {
        NSUInteger depth = [state[PROXY_FIELD("depth")] unsignedIntegerValue];
        state[PROXY_FIELD("depth")] = @(depth + 1);
        button.hidden = YES;
        state[PROXY_FIELD("depth")] = @(depth);
    }
}

static NSButton *documentButton(NSWindow *window, SEL selector, NSWindowButton which) {
    NSButton *button = ((ButtonGetter)originalButton)(window, selector, which);
    if (pthread_main_np() && saved && which == NSWindowDocumentIconButton) claimProxy(button);
    return button;
}

static int installProxy(void) {
    proxyButtons = [NSHashTable weakObjectsHashTable];
    int rc = hookClass(NSView.class, @selector(setHidden:), (IMP)hiddenSetter, &originalHidden);
    if (rc == EW_OK) rc = hookWindow(@selector(standardWindowButton:), (IMP)documentButton, &originalButton);
    return rc;
}

static void applyProxy(NSWindow *window) {
    claimProxy([window standardWindowButton:NSWindowDocumentIconButton]);
}

static void releaseProxies(void) {
    for (NSButton *button in proxyButtons) {
        NSMutableDictionary *state = objc_getAssociatedObject(button, proxyKey());
        NSMutableSet *owners = state[PROXY_FIELD("owners")];
        [owners removeObject:PROXY_OWNER];
        if (!owners.count) {
            BOOL requested = [state[PROXY_FIELD("requested")] boolValue];
            objc_setAssociatedObject(button, proxyKey(), nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
            button.hidden = requested;
        }
    }
    proxyButtons = nil;
}
