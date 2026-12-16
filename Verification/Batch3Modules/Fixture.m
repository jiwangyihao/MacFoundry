/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <objc/runtime.h>
#include <unistd.h>

#define CHECK(test) do { if (!(test)) { fprintf(stderr, "FAIL %s:%d %s\n", __func__, __LINE__, #test); exit(1); } } while (0)
#define HOST @"com.macfoundry.ecosystem.batch3-fixture"
static NSString *root;
static NSMutableArray *trace;
static NSTextView *editor;
static NSUInteger actions;
static id lastSender;
static NSString *output;
static BOOL offscreen;
static NSUInteger activations, keyChanges, spaceChanges, panelRequests, unmaps;
static __weak NSPanel *offscreenPanel;

// This is a presentation policy in this test executable only. Leave the real
// panel unordered; do not fake visibility, key status or user input.
static void layoutOffscreen(NSPanel *panel, SEL selector, id sender) {
    (void)selector; (void)sender;
    CHECK([panel.identifier isEqual:@"com.macfoundry.menu-finder.panel"]);
    CHECK(!panel.visible && !panel.keyWindow && !NSApp.active);
    offscreenPanel = panel;
    ++panelRequests;
    [panel.contentView layoutSubtreeIfNeeded];
}

static void requireBackground(void) {
    CHECK(!NSApp.active && !NSApp.keyWindow && !activations && !keyChanges);
    for (NSWindow *w in NSApp.windows) CHECK(!w.visible);
}

// Test consumer only. The four plugin images must not register classes.
@interface DocumentActions : NSObject
@end
@implementation DocumentActions
- (void)mark:(id)sender {
    lastSender = sender;
    editor.string = [NSString stringWithFormat:@"Local edit %lu", (unsigned long)++actions];
}
@end
static DocumentActions *handler;

typedef struct {
    void *image;
    int (*enable)(const char *);
    int (*configure)(const char *);
    int (*disable)(void);
    int (*unload)(void);
    int (*status)(char *, size_t);
} Module;
static Module mods[4];
static const char *names[] = {"Afloat", "AfloatX", "MoreMenu", "MenuFinder"};
static NSString *path(int i) {
    return [root stringByAppendingPathComponent:[NSString stringWithFormat:@"%s/lib%s.dylib", names[i], names[i]]];
}
static NSDictionary *status(int i) {
    char buf[16384];
    CHECK(mods[i].status(buf, sizeof(buf)) == EW_OK);
    NSDictionary *json = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)] options:0 error:NULL];
    CHECK([json isKindOfClass:NSDictionary.class]);
    return json;
}
static void load(int i) {
    Module *m = &mods[i];
    m->image = dlopen(path(i).fileSystemRepresentation, RTLD_NOW | RTLD_LOCAL);
    if (!m->image) fprintf(stderr, "%s\n", dlerror());
    CHECK(m->image);
    const ew_module_manifest_v1_t *(*descriptor)(void) = dlsym(m->image, "ew_module_descriptor_v1");
    int (*initialize)(const ew_host_context_v1_t *) = dlsym(m->image, "ew_module_init_v1");
    int (*probe)(const char *, char *, size_t) = dlsym(m->image, "ew_module_probe_v1");
    CHECK(initialize && descriptor && probe && dlsym(m->image, "ew_module_shutdown_v1"));
    m->enable = dlsym(m->image, "ew_module_enable_v1");
    m->configure = dlsym(m->image, "ew_module_configure_v1");
    m->status = dlsym(m->image, "ew_module_status_v1");
    m->disable = dlsym(m->image, "ew_module_disable_v1");
    m->unload = dlsym(m->image, "ew_module_unload_v1");
    CHECK(m->enable && m->configure && m->status && m->disable && m->unload);
    CHECK(m->enable("{}") == EW_ERR_NOT_INITIALIZED);
    ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), "com.example.not-approved",
        NSBundle.mainBundle.executablePath.UTF8String, descriptor()->capabilities};
    CHECK(initialize(&ctx) == EW_ERR_CAPABILITY_DENIED);
    ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
    CHECK(initialize(&ctx) == EW_OK);
    CHECK(initialize(&ctx) == EW_ERR_ALREADY_INITIALIZED);
    char out[2048];
    CHECK(probe("batch3-proof", out, sizeof(out)) == EW_OK);
    NSDictionary *reply = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:out length:strlen(out)] options:0 error:NULL];
    CHECK([reply[@"challenge"] isEqual:@"batch3-proof"] && [reply[@"modulePid"] intValue] == getpid());
    CHECK([reply[@"moduleId"] isEqual:@(descriptor()->module_id)]);
    CHECK(m->enable("{\"unexpected\":true}") == EW_ERR_INVALID_ARG);
}
static void enable(int i, NSDictionary *values) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:values options:0 error:NULL];
    NSString *json = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    CHECK(mods[i].enable(json.UTF8String) == EW_OK);
    CHECK(mods[i].enable("{}") == EW_ERR_ALREADY_ENABLED);
    CHECK([status(i)[@"state"] isEqual:@"enabled"] && [status(i)[@"activeHooks"] integerValue] > 0);
}
static void unload(int i) {
    CHECK(mods[i].unload() == EW_OK);
    CHECK([status(i)[@"activeHooks"] integerValue] == 0);
    CHECK(dlclose(mods[i].image) == 0);
    mods[i] = (Module){0};
    CHECK(!dlopen(path(i).fileSystemRepresentation, RTLD_NOLOAD | RTLD_NOW));
    ++unmaps;
}
static NSWindow *newWindow(NSString *name, CGFloat x) {
    NSWindow *w = [[NSWindow alloc] initWithContentRect:NSMakeRect(x, 230, 480, 260)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable
        backing:NSBackingStoreBuffered defer:NO];
    w.releasedWhenClosed = NO;
    w.title = name;
    w.collectionBehavior = NSWindowCollectionBehaviorMoveToActiveSpace | NSWindowCollectionBehaviorFullScreenPrimary;
    if (!offscreen) [w orderFront:nil];
    return w;
}
static void checkWindow(NSWindow *w, NSString *step, NSInteger level, CGFloat opacity, BOOL pass,
                        NSWindowCollectionBehavior spaces) {
    NSDictionary *row = @{@"step":step, @"windowNumber":@(w.windowNumber), @"level":@(w.level),
        @"alpha":@(w.alphaValue), @"clickThrough":@(w.ignoresMouseEvents), @"behavior":@(w.collectionBehavior)};
    [trace addObject:row];
    if (w.level != level || fabs(w.alphaValue - opacity) > 0.005 || w.ignoresMouseEvents != pass || w.collectionBehavior != spaces)
        NSLog(@"%@ expected %ld %.2f %d %lu", row, (long)level, opacity, pass, (unsigned long)spaces);
    CHECK(w.level == level && fabs(w.alphaValue - opacity) <= 0.005 && w.ignoresMouseEvents == pass && w.collectionBehavior == spaces);
}
static void windowOrder(NSWindow *a, NSWindow *b, int first) {
    NSWindowCollectionBehavior base = NSWindowCollectionBehaviorMoveToActiveSpace | NSWindowCollectionBehaviorFullScreenPrimary;
    NSWindowCollectionBehavior joined = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenPrimary;
    a.collectionBehavior = base;
    a.level = NSNormalWindowLevel;
    a.alphaValue = 0.93;
    a.ignoresMouseEvents = NO;
    checkWindow(a, @"baseline", 0, 0.93, NO, base);
    NSDictionary *low = @{@"windowNumber":@(a.windowNumber), @"opacity":@0.62, @"allSpaces":@YES, @"clickThrough":@YES};
    NSDictionary *high = @{@"windowNumber":@(a.windowNumber), @"opacity":@0.35, @"alwaysOnTop":@NO};
    enable(0, low);
    checkWindow(a, @"one-window", NSFloatingWindowLevel, 0.62, YES, joined);
    checkWindow(b, @"not-selected", 0, 1, NO, base);
    CHECK(mods[0].configure("{\"clickThrough\":false}") == EW_OK);
    CHECK(!a.ignoresMouseEvents);
    if (offscreen) checkWindow(a, @"pass-through-released", NSFloatingWindowLevel, 0.62, NO, joined);
    CHECK(mods[0].configure("{\"opacity\":0.19}") == EW_ERR_INVALID_ARG);
    CHECK(mods[0].configure("{\"opacity\":1.01}") == EW_ERR_INVALID_ARG);
    CHECK(mods[0].configure("{\"windowNumber\":true}") == EW_ERR_INVALID_ARG);
    CHECK(mods[0].configure("{\"clickThrough\":true,\"windowNumber\":0}") == EW_OK);
    NSWindow *fresh = newWindow(@"New document", 200);
    // An unordered window has no order-on-screen event. Reconcile the new
    // document via a real configuration update instead of simulating one.
    if (offscreen) CHECK(mods[0].configure("{\"allSpaces\":true}") == EW_OK);
    checkWindow(fresh, offscreen ? @"new-unordered-reconciled" : @"new-window", NSFloatingWindowLevel, 0.62, YES, joined);
    [fresh close];
    CHECK(!fresh.ignoresMouseEvents && fresh.level == 0);
    NSString *select = [NSString stringWithFormat:@"{\"windowNumber\":%ld}", (long)a.windowNumber];
    CHECK(mods[0].configure(select.UTF8String) == EW_OK);
    checkWindow(b, @"deselected", 0, 1, NO, base);
    if (first == 1) CHECK(mods[0].disable() == EW_OK);
    enable(1, high);
    if (first == 1) enable(0, low);
    checkWindow(a, @"both", NSFloatingWindowLevel, 0.35, YES, joined);
    a.alphaValue = 0.81;
    a.level = -1;
    a.ignoresMouseEvents = NO;
    a.collectionBehavior = NSWindowCollectionBehaviorMoveToActiveSpace;
    checkWindow(a, @"latest-request-deferred", NSFloatingWindowLevel, 0.35, YES, NSWindowCollectionBehaviorCanJoinAllSpaces);
    unload(first);
    if (first == 0) checkWindow(a, @"only-X", -1, 0.35, NO, NSWindowCollectionBehaviorMoveToActiveSpace);
    else checkWindow(a, @"only-A", NSFloatingWindowLevel, 0.62, YES, NSWindowCollectionBehaviorCanJoinAllSpaces);
    a.alphaValue = 0.75;
    unload(1-first);
    checkWindow(a, @"last-owner-gone", -1, 0.75, NO, NSWindowCollectionBehaviorMoveToActiveSpace);
    a.level = NSNormalWindowLevel;
    a.collectionBehavior = base;
    a.alphaValue = 1;
    load(0); load(1);
}

static NSMenuItem *addMenu(NSMenu *rootMenu, NSString *title) {
    NSMenuItem *parent = [[NSMenuItem alloc] initWithTitle:title action:NULL keyEquivalent:@""];
    parent.submenu = [[NSMenu alloc] initWithTitle:title];
    parent.submenu.autoenablesItems = NO;
    [rootMenu addItem:parent];
    return parent;
}
static NSMenu *makeMenus(void) {
    NSMenu *bar = [NSMenu new];
    bar.autoenablesItems = NO;
    addMenu(bar, @"Batch Three");
    NSMenuItem *file = addMenu(bar, @"Document");
    NSMenuItem *mark = [file.submenu addItemWithTitle:@"Mark Local Document" action:@selector(mark:) keyEquivalent:@"m"];
    mark.keyEquivalentModifierMask = NSEventModifierFlagCommand | NSEventModifierFlagOption;
    mark.target = handler;
    if (offscreen)
        [file.submenu addItemWithTitle:@"Select Scratch Text" action:@selector(selectAll:) keyEquivalent:@""].target = editor;
    NSMenuItem *denied = [file.submenu addItemWithTitle:@"Mark Disabled" action:@selector(mark:) keyEquivalent:@""];
    denied.target = handler;
    denied.enabled = NO;
    NSMenuItem *recent = addMenu(file.submenu, @"Open Recent");
    recent.identifier = @"RecentDocuments";
    [recent.submenu addItemWithTitle:@"Mark Recent" action:@selector(mark:) keyEquivalent:@""].target = handler;
    addMenu(bar, @"Already Hidden").hidden = YES;
    return bar;
}
static NSMenuItem *identified(NSMenu *menu, NSString *identifier) {
    for (NSMenuItem *item in menu.itemArray) {
        if ([item.identifier isEqual:identifier]) return item;
        NSMenuItem *nested = identified(item.submenu, identifier);
        if (nested) return nested;
    }
    return nil;
}
static void invoke(NSMenuItem *item) {
    CHECK(item && item.enabled && item.menu);
    [item.menu performActionForItemAtIndex:[item.menu indexOfItem:item]];
}
static NSView *descendant(NSView *parent, Class cls) {
    if ([parent isKindOfClass:cls]) return parent;
    for (NSView *view in parent.subviews) {
        NSView *match = descendant(view, cls);
        if (match) return match;
    }
    return nil;
}
static void screenshot(NSWindow *w, NSString *file) {
    [w display];
    NSView *view = w.contentView.superview;
    NSBitmapImageRep *image = [view bitmapImageRepForCachingDisplayInRect:view.bounds];
    [view cacheDisplayInRect:view.bounds toBitmapImageRep:image];
    NSData *png = [image representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
    CHECK(png.length && [png writeToFile:[output stringByAppendingPathComponent:file] atomically:YES]);
}
static NSButton *findMark(BOOL capture) {
    NSMenuItem *launcher = identified(NSApp.mainMenu, @"com.macfoundry.menu-finder.launch");
    invoke(launcher);
    NSWindow *palette = offscreenPanel;
    if (offscreen) requireBackground();
    else for (NSWindow *w in NSApp.windows)
        if ([w.identifier isEqual:@"com.macfoundry.menu-finder.panel"]) palette = w;
    CHECK(palette && palette.visible == !offscreen && !palette.ignoresMouseEvents);
    NSSearchField *field = (id)descendant(palette.contentView, NSSearchField.class);
    CHECK(field);
    if (offscreen) {
        NSTextView *input = (id)[palette fieldEditor:YES forObject:field];
        if (!field.currentEditor)
            [field.cell selectWithFrame:field.bounds inView:field editor:input delegate:field start:0 length:0];
        CHECK(input && field.currentEditor == input);
        NSNumber *before = status(3)[@"metrics"][@"resultCount"];
        [input insertText:@"no-match-3261" replacementRange:NSMakeRange(0, input.string.length)];
        CHECK([status(3)[@"metrics"][@"resultCount"] integerValue] == 0);
        [input insertText:@"mark" replacementRange:NSMakeRange(0, input.string.length)];
        CHECK([field.stringValue isEqual:@"mark"]);
        NSNumber *after = status(3)[@"metrics"][@"resultCount"];
        CHECK(before.integerValue > 1 && after.integerValue == 1);
        [trace addObject:@{@"step":@"native-field-editor", @"before":before, @"noMatch":@0, @"filtered":after}];
    } else {
        field.stringValue = @"mark";
        [NSNotificationCenter.defaultCenter postNotificationName:NSControlTextDidChangeNotification object:field];
    }
    NSStackView *list = (id)descendant(palette.contentView, NSStackView.class);
    CHECK(list.arrangedSubviews.count == 1);
    NSButton *hit = (id)list.arrangedSubviews.firstObject;
    CHECK([hit.title isEqualToString:@"Document › Mark Local Document"]);
    [palette.contentView layoutSubtreeIfNeeded];
    NSRect row = [hit convertRect:hit.bounds toView:palette.contentView];
    CHECK(row.size.height > 0 && NSMaxY(row) < NSMinY(field.frame) && NSMinY(row) > 220);
    if (capture) screenshot(palette, @"menu-finder.png");
    return hit;
}
static void menus(int first) {
    NSMenu *bar = makeMenus();
    NSApp.mainMenu = bar;
    NSMenuItem *file = [bar itemWithTitle:@"Document"];
    NSMenuItem *mark = file.submenu.itemArray.firstObject;
    enable(2, @{@"collapsed":@YES});
    CHECK(mods[2].configure("{\"collapsed\":true}") == EW_OK);
    CHECK(file.hidden && file.allowsKeyEquivalentWhenHidden);
    if (offscreen) {
        CHECK(mods[2].configure("{\"collapsed\":false}") == EW_OK && !file.hidden);
        CHECK(mods[2].configure("{\"collapsed\":true}") == EW_OK && file.hidden);
        [trace addObject:@{@"step":@"menu-hot-config", @"folded":status(2)[@"metrics"][@"foldedCount"]}];
    }
    NSMenuItem *toggle = identified(bar, @"com.macfoundry.more-menu.toggle");
    invoke(toggle); CHECK(!file.hidden);
    invoke(toggle); CHECK(file.hidden);
    NSMenuItem *dynamic = addMenu(bar, @"Dynamic");
    CHECK(dynamic.hidden);
    [bar removeItem:dynamic];
    CHECK(!dynamic.hidden);
    CHECK([mark.keyEquivalent isEqual:@"m"] && mark.target == handler);
    NSUInteger old = actions;
    NSEvent *key = [NSEvent keyEventWithType:NSEventTypeKeyDown location:NSZeroPoint
        modifierFlags:NSEventModifierFlagCommand | NSEventModifierFlagOption timestamp:0
        windowNumber:0 context:nil characters:@"m" charactersIgnoringModifiers:@"m" isARepeat:NO keyCode:46];
    CHECK([bar performKeyEquivalent:key] && actions == old + 1 && lastSender == mark);
    enable(3, @{});
    CHECK(mods[3].configure("{\"shortcutEnabled\":false}") == EW_OK);
    CHECK(!identified(bar, @"com.macfoundry.menu-finder.launch").keyEquivalent.length);
    CHECK(mods[3].configure("{\"shortcutEnabled\":true}") == EW_OK);
    NSButton *hit = findMark(YES);
    [hit performClick:nil];
    CHECK(actions == old + 2 && lastSender == mark && [editor.string hasPrefix:@"Local edit"]);
    if (offscreen) {
        requireBackground();
        CHECK([status(3)[@"metrics"][@"executions"] unsignedIntegerValue] == 1);
        NSString *snapshot = [editor.string copy];
        NSString *expected = [NSString stringWithFormat:@"Local edit %lu", (unsigned long)actions];
        CHECK([snapshot isEqual:expected]);
        [trace addObject:@{@"step":@"menu-action", @"command":[mark.title copy], @"documentText":snapshot}];
    }
    hit = findMark(NO);
    mark.enabled = NO;
    [hit performClick:nil];
    CHECK(actions == old + 2);
    mark.enabled = YES;
    hit = findMark(NO);
    NSMenu *rebuilt = makeMenus();
    NSArray *order = rebuilt.itemArray;
    NSApp.mainMenu = rebuilt;
    [hit performClick:nil];
    CHECK(actions == old + 2 && !file.hidden && !file.allowsKeyEquivalentWhenHidden);
    CHECK([rebuilt itemWithTitle:@"Document"].hidden);
    CHECK(identified(rebuilt, @"com.macfoundry.menu-finder.launch"));
    unload(first);
    if (offscreen) [trace addObject:@{@"step":@"rejected-disabled-and-stale", @"actions":@(actions)}];
    if (first == 2) {
        CHECK(![rebuilt itemWithTitle:@"Document"].hidden);
        [findMark(NO) performClick:nil];
        CHECK(actions == old + 3);
    } else {
        CHECK(!identified(rebuilt, @"com.macfoundry.menu-finder.launch"));
        invoke(identified(rebuilt, @"com.macfoundry.more-menu.toggle"));
        CHECK(![rebuilt itemWithTitle:@"Document"].hidden);
    }
    unload(5-first);
    CHECK([rebuilt.itemArray isEqual:order]);
    CHECK([rebuilt itemWithTitle:@"Already Hidden"].hidden);
    CHECK(![rebuilt itemWithTitle:@"Document"].hidden);
    [trace addObject:@{@"menuFirstUnload":@(names[first]), @"actions":@(actions), @"restoredOrder":@YES}];
    load(2); load(3);
    enable(2, @{@"collapsed":@YES});
    CHECK([rebuilt itemWithTitle:@"Document"].hidden == (first == 2));
    CHECK(mods[2].disable() == EW_OK);
}

static void fullscreen(NSWindow *w) {
    NSWindowCollectionBehavior initial = w.collectionBehavior;
    enable(0, @{@"windowNumber":@(w.windowNumber), @"allSpaces":@YES});
    CHECK(w.collectionBehavior & NSWindowCollectionBehaviorCanJoinAllSpaces);
    for (int entering = 1; entering >= 0; --entering) {
        __block BOOL arrived = NO;
        NSString *event = entering ? NSWindowDidEnterFullScreenNotification : NSWindowDidExitFullScreenNotification;
        id token = [NSNotificationCenter.defaultCenter addObserverForName:event object:w queue:nil
            usingBlock:^(NSNotification *note) { (void)note; arrived = YES; }];
        [w toggleFullScreen:nil];
        NSDate *limit = [NSDate dateWithTimeIntervalSinceNow:6];
        while (!arrived && limit.timeIntervalSinceNow > 0) {
            NSEvent *e = [NSApp nextEventMatchingMask:NSEventMaskAny untilDate:[NSDate dateWithTimeIntervalSinceNow:0.02]
                inMode:NSDefaultRunLoopMode dequeue:YES];
            if (e) [NSApp sendEvent:e];
            [NSApp updateWindows];
        }
        [NSNotificationCenter.defaultCenter removeObserver:token];
        CHECK(arrived && !!(w.styleMask & NSWindowStyleMaskFullScreen) == entering);
    }
    CHECK(w.collectionBehavior & NSWindowCollectionBehaviorCanJoinAllSpaces);
    CHECK(mods[0].disable() == EW_OK && w.collectionBehavior == initial);
    CHECK(w.level == NSNormalWindowLevel);
    [trace addObject:@{@"fullScreenRoundTrip":@YES, @"restoredBehavior":@(w.collectionBehavior),
                       @"displayCount":@(NSScreen.screens.count)}];
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        offscreen = argc == 4 && !strcmp(argv[1], "--offscreen");
        CHECK((argc == 2 || offscreen) && [NSBundle.mainBundle.bundleIdentifier isEqual:HOST]);
        root = @(argv[offscreen ? 2 : 1]);
        output = offscreen ? @(argv[3]) : root;
        NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
        NSNotificationCenter *workspace = NSWorkspace.sharedWorkspace.notificationCenter;
        id active = nil, key = nil, space = nil;
        Method presentation = NULL;
        IMP previous = NULL;
        if (offscreen) {
            active = [center addObserverForName:NSApplicationDidBecomeActiveNotification object:nil queue:nil
                usingBlock:^(NSNotification *n) { (void)n; ++activations; }];
            key = [center addObserverForName:NSWindowDidBecomeKeyNotification object:nil queue:nil
                usingBlock:^(NSNotification *n) { (void)n; ++keyChanges; }];
            space = [workspace addObserverForName:NSWorkspaceActiveSpaceDidChangeNotification object:nil queue:nil
                usingBlock:^(NSNotification *n) { (void)n; ++spaceChanges; }];
            presentation = class_getInstanceMethod(NSPanel.class, @selector(makeKeyAndOrderFront:));
            CHECK(presentation);
            previous = method_setImplementation(presentation, (IMP)layoutOffscreen);
        }
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [NSApp finishLaunching];
        if (offscreen) requireBackground();
        trace = [NSMutableArray array];
        handler = [DocumentActions new];
        NSWindow *a = newWindow(@"Batch Three · Local document", 80);
        NSWindow *b = newWindow(@"Batch Three · Second window", 580);
        editor = [[NSTextView alloc] initWithFrame:a.contentView.bounds];
        [a.contentView addSubview:editor];
        NSURL *doc = [NSURL fileURLWithPath:[output stringByAppendingPathComponent:@"batch3-scratch.txt"]];
        CHECK([@"Disposable document" writeToURL:doc atomically:YES encoding:NSUTF8StringEncoding error:NULL]);
        a.representedURL = doc;
        editor.string = [NSString stringWithContentsOfURL:doc encoding:NSUTF8StringEncoding error:NULL];
        NSUserDefaults *prefs = [[NSUserDefaults alloc] initWithSuiteName:@"com.macfoundry.more-menu"];
        id priorChoice = [prefs objectForKey:HOST];
        [prefs removeObjectForKey:HOST];
        for (int i = 0; i < 4; ++i) load(i);
        windowOrder(a,b,0); windowOrder(a,b,1);
        enable(0, @{@"opacity":@0.8}); enable(1, @{@"alwaysOnTop":@NO});
        menus(2); menus(3);
        CHECK(mods[0].disable() == EW_OK && mods[1].disable() == EW_OK);
        screenshot(a, @"command-result.png");
        [b close];
        if (!offscreen) fullscreen(a);
        else {
            requireBackground();
            CHECK([[@"Disposable document" dataUsingEncoding:NSUTF8StringEncoding] isEqual:[NSData dataWithContentsOfURL:doc]]);
            CHECK(actions == 5 && panelRequests > 0);
        }
        for (int i = 0; i < 4; ++i) unload(i);
        [a close];
        if (priorChoice) [prefs setObject:priorChoice forKey:HOST];
        else [prefs removeObjectForKey:HOST];
        if (offscreen) {
            [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
            requireBackground();
            CHECK(method_setImplementation(presentation, previous) == (IMP)layoutOffscreen);
            [center removeObserver:active];
            [center removeObserver:key];
            [workspace removeObserver:space];
            [trace addObject:@{@"step":@"offscreen-policy", @"activations":@(activations),
                @"keyWindowChanges":@(keyChanges), @"spaceNotifications":@(spaceChanges),
                @"panelRequestsKeptOffscreen":@(panelRequests), @"unmappedImages":@(unmaps),
                @"documentBytesUnchanged":@YES, @"fullScreenTested":@NO, @"multiSpaceVisibilityTested":@NO}];
        }
        CHECK([NSFileManager.defaultManager removeItemAtURL:doc error:NULL]);
#if defined(__arm64e__)
        NSString *arch = @"arm64e";
#else
        NSString *arch = @"arm64";
#endif
        NSDictionary *report = @{@"hostBundleId":NSBundle.mainBundle.bundleIdentifier, @"architecture":arch,
            @"trace":trace, @"actions":@(actions), @"externalTargetsTested":@[], @"imagesUnmapped":@YES};
        NSData *data = [NSJSONSerialization dataWithJSONObject:report options:0 error:NULL];
        fwrite(data.bytes, 1, data.length, stdout);
    }
}
