/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <math.h>
#include <objc/runtime.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

// A host can look up a control synchronously from a visibility change callback.
@interface ButtonLookupObserver : NSObject
@property(nonatomic, weak) NSWindow *window;
@property(nonatomic) BOOL queried;
@property(nonatomic) BOOL foundVisibleButton;
@end

@implementation ButtonLookupObserver
- (void)observeValueForKeyPath:(NSString *)path ofObject:(id)object
                       change:(NSDictionary *)change context:(void *)context {
    (void)path; (void)context;
    if (_queried || [change[NSKeyValueChangeNewKey] boolValue]) return;
    _queried = YES;
    NSButton *current = [_window standardWindowButton:NSWindowCloseButton];
    _foundVisibleButton = current == object && !current.hidden;
}
@end

static NSString *const toolbarCommand = @"com.macfoundry.ecosystem.batch2-fixture.command";
@interface Batch2ToolbarDelegate : NSObject <NSToolbarDelegate>
@end
@implementation Batch2ToolbarDelegate
- (NSArray<NSToolbarItemIdentifier> *)toolbarAllowedItemIdentifiers:(NSToolbar *)bar {
    (void)bar; return @[toolbarCommand];
}
- (NSArray<NSToolbarItemIdentifier> *)toolbarDefaultItemIdentifiers:(NSToolbar *)bar {
    (void)bar; return @[toolbarCommand];
}
- (NSToolbarItem *)toolbar:(NSToolbar *)bar itemForItemIdentifier:(NSToolbarItemIdentifier)identifier
 willBeInsertedIntoToolbar:(BOOL)inserted {
    (void)bar; (void)inserted;
    if (![identifier isEqualToString:toolbarCommand]) return nil;
    NSToolbarItem *item = [[NSToolbarItem alloc] initWithItemIdentifier:identifier];
    item.label = @"Fixture Command";
    item.target = NSApp; item.action = @selector(orderFrontStandardAboutPanel:);
    return item;
}
@end

#if defined(__arm64e__)
static NSString *const architecture = @"arm64e";
#elif defined(__arm64__)
static NSString *const architecture = @"arm64";
#else
#error The batch 2 acceptance host requires an Apple silicon slice.
#endif

static NSString *const fixtureID = @"com.macfoundry.ecosystem.batch2-fixture";
static NSString *const title = @"MacFoundry — batch2-document.txt";
static NSString *const menuTitle = @"MacFoundry WinBuddy";
static NSString *root, *evidence, *stage;
static NSURL *document;
static NSMutableArray *scenarios, *windowStates;
static unsigned assertions;
static NSDictionary *nativeLayout;
static const uint64_t capabilities = EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC;

#define REQUIRE(test) do { ++assertions; if (!(test)) \
    [NSException raise:@"Batch2AcceptanceFailure" format:@"%@ (%s:%d): %s", stage, __func__, __LINE__, #test]; \
} while (0)

static void check(NSWindow *window, NSString *label, NSDictionary *actual, NSDictionary *expected) {
    stage = label;
    [windowStates addObject:@{@"step":label, @"windowNumber":@(window.windowNumber),
                              @"actual":actual, @"expected":expected}];
    REQUIRE([actual isEqualToDictionary:expected]);
}

// Pump real AppKit events and the main dispatch queue, including activation changes.
static void awaitState(NSString *label, BOOL (^ready)(void)) {
    stage = label;
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:5];
    while (!ready() && deadline.timeIntervalSinceNow > 0) @autoreleasepool {
        NSEvent *event = [NSApp nextEventMatchingMask:NSEventMaskAny
            untilDate:[NSDate dateWithTimeIntervalSinceNow:0.01] inMode:NSDefaultRunLoopMode dequeue:YES];
        if (event) [NSApp sendEvent:event];
        [NSApp updateWindows];
    }
    REQUIRE(ready());
}

typedef enum { Mini, Stop, Less, Buddy, Shadow, Title, Icon, Count } ModuleID;
static const char *const names[] = {"MEMiniMe", "StopStoplightLight", "LessWidgets", "WinBuddy",
                                    "NoShadows", "WindowTitleHider", "WindowIconHider"};
static const char *const ids[] = {"com.macfoundry.memini-me", "com.macfoundry.stop-stoplight-light",
    "com.macfoundry.less-widgets", "com.macfoundry.win-buddy", "com.macfoundry.no-shadows",
    "com.macfoundry.window-title-hider", "com.macfoundry.window-icon-hider"};
static const char *const keys[] = {"compact", "hideButtons", "hideMinimize", "hideShadow",
                                  "hideShadow", "hideTitle", "hideIcon"};
static const char *const buddyDefaults = "{\"hideShadow\":true,\"hideTitleBar\":false,\"border\":false,"
    "\"borderWidth\":2,\"activeBorderColor\":\"#3B82F6\",\"inactiveBorderColor\":\"#808080\","
    "\"hideMenuBarWhenActive\":false,\"hideDockWhenActive\":false}";
static const char *const lessDefaults = "{\"hideClose\":false,\"hideMinimize\":true,\"hideZoom\":true}";

typedef struct {
    void *image;
    const ew_module_manifest_v1_t *(*descriptor)(void);
    int (*initialize)(const ew_host_context_v1_t *);
    int (*enable)(const char *);
    int (*configure)(const char *);
    int (*disable)(void);
    int (*status)(char *, size_t);
    int (*probe)(const char *, char *, size_t);
    int (*unload)(void);
} Module;
static Module modules[Count];

static NSString *imagePath(ModuleID i) {
    NSString *dir = i < Shadow ? root : [root stringByAppendingPathComponent:@"compat"];
    return [dir stringByAppendingPathComponent:[NSString stringWithFormat:@"%s/lib%s.dylib", names[i], names[i]]];
}

static NSDictionary *jsonObject(const char *bytes) {
    NSData *data = [NSData dataWithBytes:bytes length:strlen(bytes)];
    NSDictionary *object = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    REQUIRE([object isKindOfClass:NSDictionary.class]);
    return object;
}

static NSDictionary *status(ModuleID i) {
    char buf[4096];
    REQUIRE(modules[i].status(buf, sizeof(buf)) == EW_OK);
    return jsonObject(buf);
}

static void loadModule(ModuleID i) {
    stage = [NSString stringWithFormat:@"load/%s", names[i]];
    Module *m = &modules[i];
    m->image = dlopen(imagePath(i).fileSystemRepresentation, RTLD_NOW | RTLD_LOCAL);
    if (!m->image) fprintf(stderr, "dlopen %s: %s\n", names[i], dlerror());
    REQUIRE(m->image);
#define RESOLVE(field, symbol) m->field = dlsym(m->image, symbol); REQUIRE(m->field)
    RESOLVE(descriptor, "ew_module_descriptor_v1");
    RESOLVE(initialize, "ew_module_init_v1");
    RESOLVE(enable, "ew_module_enable_v1");
    RESOLVE(configure, "ew_module_configure_v1");
    RESOLVE(disable, "ew_module_disable_v1");
    RESOLVE(status, "ew_module_status_v1");
    RESOLVE(probe, "ew_module_probe_v1");
    RESOLVE(unload, "ew_module_unload_v1");
#undef RESOLVE
    const ew_module_manifest_v1_t *info = m->descriptor();
    REQUIRE(info && info->abi_version == EW_MODULE_SDK_ABI_VERSION && info->struct_size == sizeof(*info));
    REQUIRE(!strcmp(info->module_id, ids[i]) && info->capabilities == capabilities);
    REQUIRE(m->enable("{}") == EW_ERR_NOT_INITIALIZED);
    ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
        NSBundle.mainBundle.bundleIdentifier.UTF8String, NSBundle.mainBundle.executablePath.fileSystemRepresentation,
        capabilities};
    if (i < Shadow) {
        // Allowed by the manifest but not the bundle actually running this fixture.
        ew_host_context_v1_t mismatched = ctx;
        mismatched.target_bundle_id = "com.apple.TextEdit";
        REQUIRE(m->initialize(&mismatched) == EW_ERR_CAPABILITY_DENIED);
        REQUIRE(m->enable("{}") == EW_ERR_NOT_INITIALIZED);
    }
    REQUIRE(m->initialize(&ctx) == EW_OK);
    char response[4096];
    REQUIRE(m->probe("batch2-host", response, sizeof(response)) == EW_OK);
    NSDictionary *probe = jsonObject(response);
    REQUIRE([probe[@"moduleId"] isEqualToString:@(ids[i])]);
    REQUIRE([probe[@"architecture"] isEqualToString:architecture]);
    REQUIRE([probe[@"challenge"] isEqualToString:@"batch2-host"]);
    REQUIRE([probe[@"modulePid"] intValue] == getpid() && [probe[@"moduleUid"] unsignedIntValue] == getuid());
    REQUIRE(m->enable("{broken}") == EW_ERR_INVALID_ARG);
    REQUIRE([status(i)[@"state"] isEqualToString:@"disabled"]);
}

static void enable(ModuleID i, const char *config) {
    stage = [NSString stringWithFormat:@"enable/%s", names[i]];
    REQUIRE(modules[i].enable(config) == EW_OK);
    REQUIRE([status(i)[@"state"] isEqualToString:@"enabled"]);
}

static void configure(ModuleID i, const char *config) {
    stage = [NSString stringWithFormat:@"configure/%s/%s", names[i], config];
    REQUIRE(modules[i].configure(config) == EW_OK);
}

static void disable(ModuleID i) {
    stage = [NSString stringWithFormat:@"disable/%s", names[i]];
    REQUIRE(modules[i].disable() == EW_OK);
    NSDictionary *state = status(i);
    REQUIRE([state[@"state"] isEqualToString:@"disabled"] && [state[@"activeHooks"] integerValue] == 0);
}

static void invalidConfigs(ModuleID i) {
    stage = [NSString stringWithFormat:@"reject-invalid/%s", names[i]];
    Module *m = &modules[i];
    NSDictionary *before = status(i);
    REQUIRE(m->enable("{}") == EW_ERR_ALREADY_ENABLED);
    REQUIRE(m->configure("[]") == EW_ERR_INVALID_ARG);
    REQUIRE(m->configure("{\"unknown\":true}") == EW_ERR_INVALID_ARG);
    char numeric[80];
    snprintf(numeric, sizeof(numeric), "{\"%s\":1}", keys[i]);
    REQUIRE(m->configure(numeric) == EW_ERR_INVALID_ARG);
    if (i == Buddy) {
        REQUIRE(m->configure("{\"borderWidth\":0}") == EW_ERR_INVALID_ARG);
        REQUIRE(m->configure("{\"borderWidth\":9}") == EW_ERR_INVALID_ARG);
        REQUIRE(m->configure("{\"borderWidth\":true}") == EW_ERR_INVALID_ARG);
        REQUIRE(m->configure("{\"activeBorderColor\":\"#G01234\"}") == EW_ERR_INVALID_ARG);
        REQUIRE(m->configure("{\"inactiveBorderColor\":\"#fff\"}") == EW_ERR_INVALID_ARG);
    }
    NSDictionary *after = status(i);
    REQUIRE([before[@"state"] isEqual:after[@"state"]]);
    REQUIRE([before[@"activeHooks"] isEqual:after[@"activeHooks"]]);
    if (i < Shadow) REQUIRE([before[@"configuration"] isEqual:after[@"configuration"]]);
}

static void hookSnapshot(BOOL verify) {
    const struct { Class cls; SEL selector; } methods[] = {
        {NSWindow.class, @selector(setHasShadow:)}, {NSWindow.class, @selector(setTitleVisibility:)},
        {NSWindow.class, @selector(standardWindowButton:)}, {NSWindow.class, @selector(orderWindow:relativeTo:)},
        {NSWindow.class, @selector(setToolbarStyle:)}, {NSWindow.class, @selector(setStyleMask:)},
        {NSView.class, @selector(setHidden:)}, {NSView.class, @selector(setWantsLayer:)},
        {NSApplication.class, @selector(setPresentationOptions:)}
    };
    static IMP original[sizeof(methods) / sizeof(methods[0])];
    for (size_t i = 0; i < sizeof(methods) / sizeof(methods[0]); ++i) {
        stage = [NSString stringWithFormat:@"IMP/%@/%@", NSStringFromClass(methods[i].cls),
                 NSStringFromSelector(methods[i].selector)];
        Method method = class_getInstanceMethod(methods[i].cls, methods[i].selector);
        REQUIRE(method);
        IMP current = method_getImplementation(method);
        if (verify) check(nil, stage, @{@"restored":@(original[i] == current)}, @{@"restored":@YES});
        else original[i] = current;
    }
}

static const NSWindowStyleMask windowStyle = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
    NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable;
static const NSWindowButton lightTypes[] = {NSWindowCloseButton, NSWindowMiniaturizeButton, NSWindowZoomButton};
enum { CloseLight = 1, MinLight = 2, ZoomLight = 4, AllLights = 7, LessLights = MinLight | ZoomLight };

static NSButton *button(NSWindow *window, NSWindowButton which) {
    NSButton *control = [window standardWindowButton:which];
    ++assertions;
    if (!control) [NSException raise:@"Batch2AcceptanceFailure"
        format:@"%@ missing standardWindowButton(%ld), style=%lu titleVisibility=%ld", stage,
        (long)which, (unsigned long)window.styleMask, (long)window.titleVisibility];
    return control;
}

static void requestLights(NSWindow *window, unsigned hidden) {
    for (unsigned i = 0; i < 3; ++i) button(window, lightTypes[i]).hidden = (hidden & (1u << i)) != 0;
}

static NSToolbar *toolbar(void) {
    static Batch2ToolbarDelegate *delegate;
    if (!delegate) delegate = [Batch2ToolbarDelegate new];
    NSToolbar *bar = [[NSToolbar alloc] initWithIdentifier:NSUUID.UUID.UUIDString];
    bar.autosavesConfiguration = NO;
    bar.delegate = delegate;
    return bar;
}

static NSWindow *newWindow(NSToolbar *bar) {
    stage = @"create-and-order-private-document";
    NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(110, 160, 610, 310)
        styleMask:windowStyle backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    window.title = title;
    window.representedURL = document;
    window.titleVisibility = NSWindowTitleVisible;
    window.hasShadow = YES;
    window.toolbarStyle = NSWindowToolbarStyleUnified;
    if (bar) window.toolbar = bar;
    NSTextField *label = [NSTextField labelWithString:@"MacFoundry · Private AppKit document"];
    label.frame = NSMakeRect(24, 130, 530, 28);
    [window.contentView addSubview:label];
    button(window, NSWindowDocumentIconButton).hidden = NO;
    [window orderFront:nil];
    [window display];
    REQUIRE(window.isVisible);
    return window;
}

static void metadata(NSWindow *w, NSString *label) {
    check(w, label, @{@"title":w.title ?: @"", @"accessibilityTitle":w.accessibilityTitle ?: @"",
        @"representedFilename":w.representedFilename ?: @"", @"representedURL":w.representedURL.absoluteString ?: @"",
        @"document":w.representedURL.lastPathComponent ?: @""},
        @{@"title":title, @"accessibilityTitle":title, @"representedFilename":document.path,
          @"representedURL":document.absoluteString, @"document":@"batch2-document.txt"});
}

static void inspectLights(NSWindow *w, NSString *label, unsigned hidden, unsigned disabled, BOOL proxyHidden, BOOL requireProxy) {
    stage = label;
    NSButton *close = button(w, NSWindowCloseButton), *min = button(w, NSWindowMiniaturizeButton);
    NSButton *zoom = button(w, NSWindowZoomButton);
    NSButton *proxy = requireProxy ? button(w, NSWindowDocumentIconButton) : [w standardWindowButton:NSWindowDocumentIconButton];
    check(w, label, @{@"closeHidden":@(close.hidden), @"minimizeHidden":@(min.hidden), @"zoomHidden":@(zoom.hidden),
        @"closeEnabled":@(close.enabled), @"minimizeEnabled":@(min.enabled), @"zoomEnabled":@(zoom.enabled),
        @"proxyVisible":@(proxy != nil && !proxy.hidden)},
        @{@"closeHidden":@((hidden & CloseLight) != 0), @"minimizeHidden":@((hidden & MinLight) != 0),
          @"zoomHidden":@((hidden & ZoomLight) != 0), @"closeEnabled":@(!(disabled & CloseLight)),
          @"minimizeEnabled":@(!(disabled & MinLight)), @"zoomEnabled":@(!(disabled & ZoomLight)),
          @"proxyVisible":@(!proxyHidden)});
}

static void lights(NSWindow *w, NSString *label, unsigned hidden, unsigned disabled, BOOL proxyHidden) {
    inspectLights(w, label, hidden, disabled, proxyHidden, YES);
}

static void toolbarState(NSWindow *w, NSToolbar *bar, NSWindowToolbarStyle style, NSString *label) {
    check(w, label, @{@"sameToolbar":@(w.toolbar == bar), @"toolbarStyle":@(w.toolbarStyle),
        @"toolbarIdentifier":w.toolbar.identifier ?: @"", @"items":[w.toolbar.items valueForKey:@"itemIdentifier"] ?: @[]},
        @{@"sameToolbar":@YES, @"toolbarStyle":@(style), @"toolbarIdentifier":bar.identifier,
          @"items":@[toolbarCommand]});
}

static void snapshot(NSWindow *window, NSString *name) {
    stage = [@"render/" stringByAppendingString:name];
    [window display];
    NSView *frame = window.contentView.superview;
    NSBitmapImageRep *image = [frame bitmapImageRepForCachingDisplayInRect:frame.bounds];
    REQUIRE(image && image.pixelsWide > 0 && image.pixelsHigh > 0);
    [frame cacheDisplayInRect:frame.bounds toBitmapImageRep:image];
    NSData *png = [image representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
    NSString *file = [NSString stringWithFormat:@"%@-%@.png", architecture, name];
    REQUIRE(png.length && [png writeToFile:[evidence stringByAppendingPathComponent:file] atomically:YES]);
}

static void nativeToolbarBaseline(void) {
    // Capture AppKit's own proxy layout before any module is loaded. Expanded ->
    // UnifiedCompact may hide the proxy natively on this OS; controls must not add
    // a different effect on top of the same genuine toolbar transition sequence.
    NSWindow *w = newWindow(toolbar());
    w.toolbarStyle = NSWindowToolbarStyleUnifiedCompact;
    w.toolbarStyle = NSWindowToolbarStyleUnifiedCompact;
    w.toolbarStyle = NSWindowToolbarStyleExpanded;
    w.toolbarStyle = NSWindowToolbarStyleUnifiedCompact;
    w.toolbarStyle = NSWindowToolbarStyleUnifiedCompact;
    BOOL compact = button(w, NSWindowDocumentIconButton).hidden;
    w.toolbarStyle = NSWindowToolbarStyleUnified;
    nativeLayout = @{@"compactCycleProxyHidden":@(compact),
                     @"restoredUnifiedProxyHidden":@(button(w, NSWindowDocumentIconButton).hidden)};
    [w close];
}

static void defaultsAndHotConfig(void) {
    NSToolbar *bar = toolbar();
    NSWindow *w = newWindow(bar);
    NSApplicationPresentationOptions originalOptions = NSApp.presentationOptions;
    metadata(w, @"before/metadata");
    lights(w, @"before/controls", 0, 0, NO);
    toolbarState(w, bar, NSWindowToolbarStyleUnified, @"before/toolbar");
    snapshot(w, @"before");
    enable(Mini, NULL);
    toolbarState(w, bar, NSWindowToolbarStyleUnifiedCompact, @"existing/compact");
    NSButton *close = button(w, NSWindowCloseButton), *min = button(w, NSWindowMiniaturizeButton);
    NSButton *zoom = button(w, NSWindowZoomButton);
    enable(Less, NULL);
    REQUIRE(!close.hidden && min.hidden && zoom.hidden); // Observe pre-existing controls before another getter call.
    lights(w, @"existing/less-defaults", LessLights, 0, NO);
    enable(Stop, NULL);
    REQUIRE(close.hidden && min.hidden && zoom.hidden);
    enable(Buddy, NULL);
    check(w, @"win-buddy/defaults", status(Buddy)[@"configuration"], jsonObject(buddyDefaults));
    check(w, @"defaults/appearance", @{@"shadow":@(w.hasShadow), @"style":@(w.styleMask),
        @"presentation":@(NSApp.presentationOptions)},
        @{@"shadow":@NO, @"style":@(windowStyle), @"presentation":@(originalOptions)});
    for (ModuleID i = Mini; i <= Buddy; ++i) invalidConfigs(i);
    lights(w, @"existing/all-buttons", AllLights, 0, NO);
    metadata(w, @"enabled/metadata");
    snapshot(w, @"enabled");
    @autoreleasepool {
        NSToolbar *another = toolbar();
        NSWindow *fresh = newWindow(another);
        toolbarState(fresh, another, NSWindowToolbarStyleUnifiedCompact, @"new/compact");
        lights(fresh, @"new/buttons", AllLights, 0, NO);
        metadata(fresh, @"new/metadata");
        REQUIRE(!fresh.hasShadow);
        [fresh close];
        REQUIRE(!fresh.isVisible);
    }
    w.toolbarStyle = NSWindowToolbarStyleExpanded;
    toolbarState(w, bar, NSWindowToolbarStyleUnifiedCompact, @"toolbar/later-request-forced");
    configure(Mini, "{\"compact\":false}");
    toolbarState(w, bar, NSWindowToolbarStyleExpanded, @"toolbar/later-request-released");
    configure(Stop, "{\"hideButtons\":false}");
    lights(w, @"hot/less-only", LessLights, 0, NO);
    configure(Less, "{\"hideClose\":false,\"hideMinimize\":false,\"hideZoom\":false}");
    configure(Buddy, "{\"hideShadow\":false}");
    lights(w, @"hot/all-false", 0, 0, NO);
    REQUIRE(w.hasShadow);
    configure(Mini, "{\"compact\":true}");
    configure(Stop, "{\"hideButtons\":true}");
    configure(Less, lessDefaults);
    configure(Buddy, buddyDefaults);
    w.toolbarStyle = NSWindowToolbarStyleUnified;
    toolbarState(w, bar, NSWindowToolbarStyleUnifiedCompact, @"hot/compact-again");
    lights(w, @"hot/all-again", AllLights, 0, [nativeLayout[@"compactCycleProxyHidden"] boolValue]);
    for (ModuleID i = Mini; i <= Buddy; ++i) { disable(i); disable(i); }
    toolbarState(w, bar, NSWindowToolbarStyleUnified, @"restored/toolbar");
    lights(w, @"restored/controls", 0, 0, [nativeLayout[@"restoredUnifiedProxyHidden"] boolValue]);
    metadata(w, @"restored/metadata");
    REQUIRE(w.hasShadow && NSApp.presentationOptions == originalOptions);
    snapshot(w, @"restored");
    [w close];
    [scenarios addObject:@"existing-new-closed-documents-toolbar-identity-hot-config-and-validation"];
}

static void independentControls(void) {
    NSWindow *w = newWindow(nil);
    const NSWindowButton kinds[] = {NSWindowCloseButton, NSWindowMiniaturizeButton, NSWindowZoomButton};
    CGFloat originalX[3];
    for (NSUInteger i = 0; i < 3; ++i) originalX[i] = button(w, kinds[i]).frame.origin.x;
    enable(Less, lessDefaults);
    for (unsigned mask = 0; mask <= AllLights; ++mask) {
        char json[128];
        snprintf(json, sizeof(json), "{\"hideClose\":%s,\"hideMinimize\":%s,\"hideZoom\":%s}",
            mask & CloseLight ? "true" : "false", mask & MinLight ? "true" : "false", mask & ZoomLight ? "true" : "false");
        configure(Less, json);
        lights(w, [NSString stringWithFormat:@"independent/%u", mask], mask, 0, NO);
        NSUInteger visible = 0;
        for (NSUInteger i = 0; i < 3; ++i) {
            NSButton *control = button(w, kinds[i]);
            if (!control.hidden) REQUIRE(fabs(control.frame.origin.x - originalX[visible++]) < 0.01);
        }
    }
    disable(Less);
    lights(w, @"independent/released", 0, 0, NO);
    for (NSUInteger i = 0; i < 3; ++i) REQUIRE(fabs(button(w, kinds[i]).frame.origin.x - originalX[i]) < 0.01);
    requestLights(w, CloseLight | MinLight);
    button(w, NSWindowZoomButton).enabled = NO;
    button(w, NSWindowDocumentIconButton).hidden = YES;
    enable(Stop, NULL); enable(Less, lessDefaults);
    lights(w, @"pre-hidden-and-disabled/forced", AllLights, ZoomLight, YES);
    disable(Stop); disable(Less);
    lights(w, @"pre-hidden-and-disabled/released", CloseLight | MinLight, ZoomLight, YES);
    [w close];
    [scenarios addObject:@"eight-independent-button-configs-and-pre-hidden-disabled-controls"];
}

static void reentrantLookup(void) {
    NSWindow *w = newWindow(nil);
    NSButton *close = button(w, NSWindowCloseButton);
    ButtonLookupObserver *observer = [ButtonLookupObserver new];
    observer.window = w;
    [close addObserver:observer forKeyPath:@"hidden" options:NSKeyValueObservingOptionNew context:NULL];
    @try {
        enable(Less, "{\"hideClose\":true,\"hideMinimize\":true,\"hideZoom\":false}");
        REQUIRE(close.hidden);
        configure(Less, "{\"hideMinimize\":false}");
        check(w, @"reentrant/hot-config", @{@"queried":@(observer.queried), @"visibleDuringRelease":@(observer.foundVisibleButton),
              @"hiddenAfterReapply":@(close.hidden)}, @{@"queried":@YES, @"visibleDuringRelease":@YES, @"hiddenAfterReapply":@YES});
        for (ModuleID i = Less; i >= Stop; --i) {
            if (i == Stop) enable(Stop, NULL);
            REQUIRE(close.hidden);
            observer.queried = NO;
            observer.foundVisibleButton = NO;
            disable(i);
            check(w, [NSString stringWithFormat:@"reentrant/disable/%s", names[i]],
                  @{@"queried":@(observer.queried), @"visibleDuringRelease":@(observer.foundVisibleButton),
                    @"hiddenAfterRelease":@(close.hidden)},
                  @{@"queried":@YES, @"visibleDuringRelease":@YES, @"hiddenAfterRelease":@NO});
        }
    } @finally {
        [close removeObserver:observer forKeyPath:@"hidden"];
    }
    [w close];
    [scenarios addObject:@"synchronous-hidden-observer-standard-button-lookup-during-release"];
}

static void makeKey(NSWindow *w, NSString *label);

static void combinedTitlebar(void) {
    NSWindow *w = newWindow(nil);
    makeKey(w, @"combined/activate-private-window");
    NSView *content = w.contentView;
    NSRect frame = w.frame;
    metadata(w, @"combined/before");
    lights(w, @"combined/baseline", 0, 0, NO);
    enable(Title, NULL); enable(Stop, NULL); enable(Icon, NULL);
    enable(Less, lessDefaults); enable(Buddy, buddyDefaults);
    lights(w, @"combined/all-owners", AllLights, 0, YES);
    REQUIRE(w.titleVisibility == NSWindowTitleHidden);
    configure(Buddy, "{\"hideTitleBar\":true}");
    check(w, @"combined/full-titlebar-off", @{@"style":@(w.styleMask), @"sameContent":@(w.contentView == content)},
          @{@"style":@(windowStyle & ~NSWindowStyleMaskTitled), @"sameContent":@YES});
    metadata(w, @"combined/without-titlebar");
    configure(Buddy, "{\"hideTitleBar\":false}");
    REQUIRE(w.styleMask == windowStyle && w.titleVisibility == NSWindowTitleHidden);
    inspectLights(w, @"combined/rebuilt-titlebar-no-visible-proxy", AllLights, 0, YES, NO);
    metadata(w, @"combined/rebuilt-titlebar");
    disable(Title); disable(Stop);
    makeKey(w, @"combined/reactivate-restored-window");
    awaitState(@"combined/native-proxy-rebuilt", ^BOOL{
        return [w standardWindowButton:NSWindowDocumentIconButton] != nil;
    });
    REQUIRE(w.titleVisibility == NSWindowTitleVisible);
    lights(w, @"combined/remaining-icon-and-less", LessLights, 0, YES);
    disable(Icon); disable(Less); disable(Buddy);
    lights(w, @"combined/controls-restored", 0, 0, NO);
    check(w, @"combined/window-restored", @{@"style":@(w.styleMask), @"frame":NSStringFromRect(w.frame),
        @"sameContent":@(w.contentView == content), @"shadow":@(w.hasShadow), @"titleVisibility":@(w.titleVisibility)},
        @{@"style":@(windowStyle), @"frame":NSStringFromRect(frame), @"sameContent":@YES,
          @"shadow":@YES, @"titleVisibility":@(NSWindowTitleVisible)});
    metadata(w, @"combined/restored-document");
    [w close];
    [scenarios addObject:@"combined-full-titlebar-toggle-title-icon-traffic-lights-and-document-restoration"];
}

static void ownershipOrders(void) {
    for (unsigned start = 0; start < 2; ++start) for (unsigned end = 0; end < 2; ++end)
    for (unsigned request = 0; request < 2; ++request) @autoreleasepool {
        NSString *label = [NSString stringWithFormat:@"pair/start-%u/end-%u/latest-%u", start, end, request];
        NSWindow *w = newWindow(nil);
        unsigned latest = request ? AllLights : 0;
        requestLights(w, latest ^ AllLights);
        button(w, NSWindowMiniaturizeButton).enabled = NO;
        enable(start ? Less : Stop, start ? lessDefaults : NULL);
        enable(start ? Stop : Less, start ? NULL : lessDefaults);
        requestLights(w, latest ^ AllLights);
        requestLights(w, latest);
        lights(w, [label stringByAppendingString:@"/both"], AllLights, MinLight, NO);
        disable(end ? Less : Stop);
        lights(w, [label stringByAppendingString:@"/one"], latest | (end ? AllLights : LessLights), MinLight, NO);
        disable(end ? Stop : Less);
        lights(w, [label stringByAppendingString:@"/none"], latest, MinLight, NO);
        w.hasShadow = !request;
        enable(start ? Buddy : Shadow, start ? buddyDefaults : NULL);
        enable(start ? Shadow : Buddy, start ? NULL : buddyDefaults);
        w.hasShadow = !request;
        w.hasShadow = request != 0;
        check(w, [label stringByAppendingString:@"/both-shadows"], @{@"shadow":@(w.hasShadow)}, @{@"shadow":@NO});
        disable(end ? Buddy : Shadow);
        check(w, [label stringByAppendingString:@"/one-shadow"], @{@"shadow":@(w.hasShadow)}, @{@"shadow":@NO});
        disable(end ? Shadow : Buddy);
        check(w, [label stringByAppendingString:@"/latest-shadow"], @{@"shadow":@(w.hasShadow)}, @{@"shadow":@(request != 0)});
        [w close];
    }
    NSWindow *w = newWindow(nil);
    w.hasShadow = NO;
    enable(Shadow, NULL); enable(Buddy, buddyDefaults);
    disable(Shadow); disable(Buddy);
    check(w, @"original-shadow-off", @{@"shadow":@(w.hasShadow)}, @{@"shadow":@NO});
    [w close];
    [scenarios addObject:@"both-enablement-and-release-orders-for-controls-and-shadows-latest-host-yes-no"];
}

static NSString *menuTargetName(void) {
    NSMenuItem *rootItem = [NSApp.windowsMenu itemWithTitle:menuTitle];
    REQUIRE(rootItem && rootItem.submenu.numberOfItems == 5);
    NSMenuItem *item = [rootItem.submenu itemWithTitle:@"Hide Window Shadow"];
    REQUIRE(item && item.action && item.target && [item.target respondsToSelector:item.action]);
    return [NSString stringWithUTF8String:class_getName(object_getClass(item.target))];
}

static void menuAndTitlebar(void) {
    NSWindow *w = newWindow(nil);
    NSRect frame = w.frame;
    NSView *content = w.contentView;
    REQUIRE(![NSApp.windowsMenu itemWithTitle:menuTitle]);
    enable(Buddy, buddyDefaults);
    NSString *className;
    @autoreleasepool {
        className = menuTargetName();
        NSMenuItem *item = [[NSApp.windowsMenu itemWithTitle:menuTitle].submenu itemWithTitle:@"Hide Window Shadow"];
        REQUIRE(item.state == NSControlStateValueOn && !w.hasShadow);
        REQUIRE([NSApp sendAction:item.action to:item.target from:item]);
        check(w, @"window-menu/real-action", @{@"hideShadow":status(Buddy)[@"configuration"][@"hideShadow"],
            @"shadow":@(w.hasShadow), @"menuState":@(item.state)},
            @{@"hideShadow":@NO, @"shadow":@YES, @"menuState":@(NSControlStateValueOff)});
    }
    configure(Buddy, "{\"hideTitleBar\":true}");
    check(w, @"titlebar/full-not-text-only", @{@"mask":@(w.styleMask), @"sameContent":@(w.contentView == content)},
        @{@"mask":@(windowStyle & ~NSWindowStyleMaskTitled), @"sameContent":@YES});
    metadata(w, @"titlebar/hidden-document");
    configure(Buddy, "{\"hideTitleBar\":false}");
    check(w, @"titlebar/restored", @{@"mask":@(w.styleMask), @"frame":NSStringFromRect(w.frame),
        @"sameContent":@(w.contentView == content)}, @{@"mask":@(windowStyle), @"frame":NSStringFromRect(frame), @"sameContent":@YES});
    configure(Buddy, "{\"hideTitleBar\":true}");
    NSWindowStyleMask requested = windowStyle & ~NSWindowStyleMaskMiniaturizable;
    w.styleMask = requested;
    check(w, @"titlebar/host-mask-forced", @{@"mask":@(w.styleMask)}, @{@"mask":@(requested & ~NSWindowStyleMaskTitled)});
    disable(Buddy);
    check(w, @"titlebar/host-mask-restored", @{@"mask":@(w.styleMask), @"frame":NSStringFromRect(w.frame),
        @"sameContent":@(w.contentView == content)}, @{@"mask":@(requested), @"frame":NSStringFromRect(frame), @"sameContent":@YES});
    metadata(w, @"titlebar/restored-document");
    REQUIRE(![NSApp.windowsMenu itemWithTitle:menuTitle] && objc_lookUpClass(className.UTF8String) == Nil);
    [w close];
    [scenarios addObject:@"window-menu-action-class-teardown-and-full-titlebar-host-style-restoration"];
}

static void makeKey(NSWindow *w, NSString *label) {
    BOOL accepted = [NSRunningApplication.currentApplication activateWithOptions:0];
    [w makeKeyAndOrderFront:nil];
    @try { awaitState(label, ^BOOL{ return NSApp.isActive && w.isKeyWindow; }); }
    @catch (NSException *exception) {
        (void)exception;
        [NSException raise:@"Batch2AcceptanceFailure"
            format:@"%@ activationAccepted=%d active=%d key=%d canKey=%d visible=%d policy=%ld ownPid=%d frontPid=%d",
            label, accepted, NSApp.isActive, w.isKeyWindow, w.canBecomeKeyWindow, w.isVisible,
            (long)NSApp.activationPolicy, getpid(), NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier];
    }
}

static CALayer *borderLayer(NSView *frame) {
    CALayer *found = nil;
    for (CALayer *layer in frame.layer.sublayers) {
        if (![layer.name isEqualToString:@"com.macfoundry.win-buddy.focus-border"]) continue;
        REQUIRE(!found);
        found = layer;
    }
    return found;
}

static NSString *hexColor(CGColorRef value) {
    if (!value) return @"none";
    NSColor *color = [[NSColor colorWithCGColor:value] colorUsingColorSpace:NSColorSpace.sRGBColorSpace];
    REQUIRE(color && color.alphaComponent == 1);
    return [NSString stringWithFormat:@"#%02lX%02lX%02lX", (unsigned long)lround(color.redComponent * 255),
            (unsigned long)lround(color.greenComponent * 255), (unsigned long)lround(color.blueComponent * 255)];
}

static void borderState(NSWindow *w, NSString *label, BOOL key, CGFloat width, NSString *color) {
    stage = label;
    NSView *frame = w.contentView.superview;
    CALayer *layer = borderLayer(frame);
    REQUIRE(frame.wantsLayer && layer && layer.superlayer == frame.layer);
    check(w, label, @{@"active":@(NSApp.isActive), @"key":@(w.isKeyWindow), @"color":hexColor(layer.borderColor),
        @"width":@(layer.borderWidth), @"bounds":NSStringFromRect(layer.frame)},
        @{@"active":@YES, @"key":@(key), @"color":color, @"width":@(width), @"bounds":NSStringFromRect(frame.layer.bounds)});
}

static void focusBorders(void) {
    NSWindow *a = newWindow(nil), *b = newWindow(nil);
    [b setFrameOrigin:NSMakePoint(230, 210)];
    makeKey(a, @"focus/activate-private-host-and-first-key-window");
    NSView *frameA = a.contentView.superview, *frameB = b.contentView.superview;
    frameA.wantsLayer = YES;
    frameB.wantsLayer = NO;
    REQUIRE(frameA.wantsLayer && !frameB.wantsLayer);
    enable(Buddy, buddyDefaults);
    REQUIRE(!borderLayer(frameA) && !borderLayer(frameB));
    configure(Buddy, "{\"border\":true}");
    borderState(a, @"focus/first-key", YES, 2, @"#3B82F6");
    borderState(b, @"focus/second-inactive", NO, 2, @"#808080");
    makeKey(b, @"focus/switch-key-window");
    borderState(a, @"focus/first-resigned", NO, 2, @"#808080");
    borderState(b, @"focus/second-key", YES, 2, @"#3B82F6");
    configure(Buddy, "{\"borderWidth\":3.5,\"activeBorderColor\":\"#009955\",\"inactiveBorderColor\":\"#AA5577\"}");
    NSRect resized = b.frame;
    resized.size.width += 80; resized.size.height += 35;
    [b setFrame:resized display:YES];
    REQUIRE(NSEqualRects(b.frame, resized));
    borderState(b, @"focus/resized-custom-active", YES, 3.5, @"#009955");
    borderState(a, @"focus/custom-inactive", NO, 3.5, @"#AA5577");
    configure(Buddy, "{\"border\":false}");
    REQUIRE(!borderLayer(frameA) && !borderLayer(frameB) && frameA.wantsLayer && !frameB.wantsLayer);
    configure(Buddy, "{\"border\":true}");
    frameA.wantsLayer = NO;
    frameB.wantsLayer = YES;
    REQUIRE(frameA.wantsLayer && frameB.wantsLayer);
    CALayer *oldA = borderLayer(frameA), *oldB = borderLayer(frameB);
    REQUIRE(oldA && oldB);
    __weak NSWindow *closedWindow;
    NSView *retainedFrame;
    CALayer *closedBorder;
    @autoreleasepool {
        NSWindow *closing = newWindow(nil);
        closing.animationBehavior = NSWindowAnimationBehaviorNone;
        closedWindow = closing;
        retainedFrame = closing.contentView.superview;
        closedBorder = borderLayer(retainedFrame);
        REQUIRE(closedBorder && closedBorder.superlayer == retainedFrame.layer);
        retainedFrame.wantsLayer = NO;
        REQUIRE(retainedFrame.wantsLayer);
        [closing close];
    }
    awaitState(@"focus/window-released-frame-retained", ^BOOL{ return closedWindow == nil; });
    disable(Buddy);
    check(nil, @"focus/retained-frame-restored", @{@"wantsLayer":@(retainedFrame.wantsLayer),
        @"attached":@(closedBorder.superlayer != nil), @"borderPresent":@(borderLayer(retainedFrame) != nil)},
        @{@"wantsLayer":@NO, @"attached":@NO, @"borderPresent":@NO});
    check(a, @"focus/restored-no-layer", @{@"wantsLayer":@(frameA.wantsLayer), @"attached":@(oldA.superlayer != nil)},
          @{@"wantsLayer":@NO, @"attached":@NO});
    check(b, @"focus/restored-host-layer", @{@"wantsLayer":@(frameB.wantsLayer), @"attached":@(oldB.superlayer != nil)},
          @{@"wantsLayer":@YES, @"attached":@NO});
    REQUIRE(!borderLayer(frameA) && !borderLayer(frameB));
    [a close]; [b close];
    [scenarios addObject:@"real-key-transitions-resize-active-inactive-colors-layer-request-restoration"];
}

static const NSApplicationPresentationOptions visibility = NSApplicationPresentationAutoHideDock |
    NSApplicationPresentationHideDock | NSApplicationPresentationAutoHideMenuBar | NSApplicationPresentationHideMenuBar;

static void presentationState(NSWindow *w, NSString *label, BOOL active, NSApplicationPresentationOptions expected) {
    // System options belong to the foreground application, not this host when inactive.
    awaitState(label, ^BOOL{
        return NSApp.isActive == active && NSApp.presentationOptions == expected &&
            (!active || (NSApp.currentSystemPresentationOptions & visibility) == (expected & visibility));
    });
    check(w, label, @{@"active":@(NSApp.isActive), @"presentationOptions":@(NSApp.presentationOptions)},
        @{@"active":@(active), @"presentationOptions":@(expected)});
    if (active) check(w, [label stringByAppendingString:@"/foreground"],
        @{@"currentSystemVisibility":@(NSApp.currentSystemPresentationOptions & visibility)},
        @{@"currentSystemVisibility":@(expected & visibility)});
}

static void presentation(void) {
    NSWindow *w = newWindow(nil);
    makeKey(w, @"presentation/activate-private-host");
    NSApplicationPresentationOptions baseline = NSApp.presentationOptions;
    REQUIRE(!(baseline & visibility));
    const NSApplicationPresentationOptions dock = NSApplicationPresentationHideDock;
    const NSApplicationPresentationOptions both = dock | NSApplicationPresentationHideMenuBar;
    enable(Buddy, buddyDefaults);
    @try {
        presentationState(w, @"presentation/default-off", YES, baseline);
        configure(Buddy, "{\"hideDockWhenActive\":true}");
        presentationState(w, @"presentation/dock-only", YES, baseline | dock);
        configure(Buddy, "{\"hideDockWhenActive\":false,\"hideMenuBarWhenActive\":true}");
        presentationState(w, @"presentation/menu-requires-dock", YES, baseline | both);
        configure(Buddy, "{\"hideDockWhenActive\":true}");
        presentationState(w, @"presentation/explicit-both", YES, baseline | both);
        // Deactivate alone has no guaranteed successor. Hand focus to our own accessory launcher.
        pid_t pid = [NSProcessInfo.processInfo.environment[@"MF_FIXTURE_LAUNCHER_PID"] intValue];
        NSRunningApplication *launcher = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
        NSString *base = root.stringByDeletingLastPathComponent.stringByDeletingLastPathComponent;
        REQUIRE([launcher.executableURL.path isEqualToString:[base stringByAppendingPathComponent:@"LaunchFixture"]]);
        [NSApp yieldActivationToApplication:launcher];
        REQUIRE([launcher activateFromApplication:NSRunningApplication.currentApplication options:0]);
        presentationState(w, @"presentation/real-deactivation-restored", NO, baseline);
        REQUIRE(launcher.active);
        REQUIRE([NSRunningApplication.currentApplication activateFromApplication:launcher options:0]);
        makeKey(w, @"presentation/real-reactivation");
        presentationState(w, @"presentation/reactivation-reapplied", YES, baseline | both);
        NSApplicationPresentationOptions requested = baseline | NSApplicationPresentationAutoHideDock;
        NSApp.presentationOptions = requested;
        presentationState(w, @"presentation/host-request-forced", YES, baseline | both);
        disable(Buddy);
        presentationState(w, @"presentation/disabled-restored", YES, requested);
        NSApp.presentationOptions = baseline;
        presentationState(w, @"presentation/fixture-reset", YES, baseline);
    } @finally {
        if (NSApp.presentationOptions != baseline) {
            modules[Buddy].disable();
            NSApp.presentationOptions = baseline;
        }
    }
    [w close];
    [scenarios addObject:@"public-presentation-options-real-app-activation-deactivation-and-disable"];
}

static void backgroundLifecycle(void) {
    NSWindow *w = newWindow(nil);
    dispatch_group_t work = dispatch_group_create();
    __block NSArray *results;
    dispatch_group_async(work, dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        @autoreleasepool {
            NSMutableArray *calls = [NSMutableArray array];
            for (ModuleID i = Mini; i < Count; ++i) {
                Module *m = &modules[i];
                char off[80], on[80], buf[4096];
                snprintf(off, sizeof(off), "{\"%s\":false}", keys[i]);
                snprintf(on, sizeof(on), "{\"%s\":true}", keys[i]);
                int start = m->enable(i == Buddy ? buddyDefaults : NULL);
                int clear = m->configure(off);
                int set = m->configure(on);
                int query = m->status(buf, sizeof(buf));
                int stop = m->disable();
                [calls addObject:@{@"enable":@(start), @"off":@(clear), @"on":@(set),
                                   @"status":@(query), @"disable":@(stop)}];
            }
            results = calls;
        }
    });
    awaitState(@"background/main-queue-handoff", ^BOOL{ return dispatch_group_wait(work, DISPATCH_TIME_NOW) == 0; });
    for (ModuleID i = Mini; i < Count; ++i) {
        check(w, [NSString stringWithFormat:@"background/%s", names[i]], results[i],
              @{@"enable":@EW_OK, @"off":@EW_OK, @"on":@EW_OK, @"status":@EW_OK, @"disable":@EW_OK});
    }
    lights(w, @"background/restored", 0, 0, NO);
    REQUIRE(w.hasShadow && w.toolbarStyle == NSWindowToolbarStyleUnified && w.titleVisibility == NSWindowTitleVisible);
    [w close];
    [scenarios addObject:@"seven-background-sdk-lifecycles-on-serviced-main-queue"];
}

static void unmap(ModuleID i) {
    stage = [NSString stringWithFormat:@"unload/%s", names[i]];
    Module *m = &modules[i];
    @autoreleasepool {
        REQUIRE(m->unload() == EW_OK);
        NSDictionary *result = status(i);
        REQUIRE([result[@"state"] isEqualToString:@"uninitialized"] && [result[@"activeHooks"] intValue] == 0);
    }
    REQUIRE(dlclose(m->image) == 0);
    *m = (Module){0};
    void *residual = dlopen(imagePath(i).fileSystemRepresentation, RTLD_NOW | RTLD_NOLOAD);
    check(nil, stage, @{@"unmapped":@(residual == NULL)}, @{@"unmapped":@YES});
}

static void chainState(NSWindow *w, NSString *label, const BOOL *active) {
    BOOL proxy = active[Title] || active[Icon];
    unsigned hidden = active[Stop] ? AllLights : (active[Less] ? LessLights : 0);
    lights(w, [label stringByAppendingString:@"/buttons"], hidden, 0, proxy);
    check(w, label, @{@"shadow":@(w.hasShadow), @"titleVisibility":@(w.titleVisibility), @"toolbarStyle":@(w.toolbarStyle)},
        @{@"shadow":@(!active[Shadow] && !active[Buddy]),
          @"titleVisibility":@(active[Title] ? NSWindowTitleHidden : NSWindowTitleVisible),
          @"toolbarStyle":@(active[Mini] ? NSWindowToolbarStyleUnifiedCompact : NSWindowToolbarStyleUnified)});
    metadata(w, [label stringByAppendingString:@"/metadata"]);
}

static void unloadChain(void) {
    const ModuleID start[] = {Stop, Title, Shadow, Buddy, Icon, Less, Mini};
    const ModuleID stop[] = {Stop, Title, Shadow, Icon, Buddy, Less, Mini};
    BOOL active[Count] = {NO};
    NSWindow *w = newWindow(nil);
    NSString *targetName;
    // Drain transient objects while their defining image is still mapped.
    @autoreleasepool {
        for (unsigned k = 0; k < Count; ++k) {
            ModuleID i = start[k];
            enable(i, i == Buddy ? buddyDefaults : (i == Less ? lessDefaults : NULL));
            active[i] = YES;
            if (i >= Shadow) invalidConfigs(i);
        }
        targetName = menuTargetName();
        chainState(w, @"cross-batch/all-seven", active);
    }
    for (unsigned k = 0; k < Count; ++k) @autoreleasepool {
        ModuleID i = stop[k];
        unmap(i);
        active[i] = NO;
        if (i == Buddy) {
            REQUIRE(![NSApp.windowsMenu itemWithTitle:menuTitle]);
            REQUIRE(objc_lookUpClass(targetName.UTF8String) == Nil);
        }
        NSString *label = [NSString stringWithFormat:@"after-unmapping/%s", names[i]];
        requestLights(w, 0);
        button(w, NSWindowDocumentIconButton).hidden = NO;
        w.titleVisibility = NSWindowTitleVisible;
        w.hasShadow = YES;
        w.toolbarStyle = NSWindowToolbarStyleUnified;
        [w orderFront:nil];
        chainState(w, label, active);
        NSWindow *fresh = newWindow(nil);
        chainState(fresh, [label stringByAppendingString:@"/new-window"], active);
        [fresh close];
    }
    [w close];
    hookSnapshot(YES);
    NSWindow *post = newWindow(nil);
    NSButton *control = button(post, NSWindowCloseButton);
    control.hidden = YES;
    ButtonLookupObserver *observer = [ButtonLookupObserver new];
    observer.window = post;
    [control addObserver:observer forKeyPath:@"hidden" options:NSKeyValueObservingOptionNew context:NULL];
    @try {
        control.hidden = NO;
        REQUIRE(observer.queried && observer.foundVisibleButton);
    } @finally { [control removeObserver:observer forKeyPath:@"hidden"]; }
    [post close];
    [scenarios addObject:@"cross-batch-lower-owner-unloads-all-seven-unmapped-and-original-imps-restored"];
}

static void setupApplication(void) {
    [NSApplication sharedApplication];
    if (NSApp.activationPolicy != NSApplicationActivationPolicyRegular)
        REQUIRE([NSApp setActivationPolicy:NSApplicationActivationPolicyRegular]);
    NSMenu *main = [[NSMenu alloc] initWithTitle:@"Batch 2"];
    NSMenuItem *app = [main addItemWithTitle:@"Fixture" action:NULL keyEquivalent:@""];
    app.submenu = [[NSMenu alloc] initWithTitle:@"Fixture"];
    NSMenuItem *windows = [main addItemWithTitle:@"Window" action:NULL keyEquivalent:@""];
    windows.submenu = [[NSMenu alloc] initWithTitle:@"Window"];
    NSApp.mainMenu = main;
    NSApp.windowsMenu = windows.submenu;
    [NSApp finishLaunching];
    REQUIRE(NSApp.windowsMenu == windows.submenu);
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc != 4) { fprintf(stderr, "usage: Fixture <module-root> <evidence-directory> <run-id>\n"); return 2; }
        root = @(argv[1]);
        evidence = @(argv[2]);
        scenarios = [NSMutableArray array];
        windowStates = [NSMutableArray array];
        __block NSString *failure = nil;
        BOOL created = NO;
        @try {
            stage = @"isolated-fixture-host";
            REQUIRE([NSBundle.mainBundle.bundleIdentifier isEqualToString:fixtureID]);
            REQUIRE([NSFileManager.defaultManager createDirectoryAtPath:evidence withIntermediateDirectories:YES
                attributes:nil error:NULL]);
            document = [NSURL fileURLWithPath:[evidence stringByAppendingPathComponent:@"batch2-document.txt"]];
            NSData *text = [@"MacFoundry private batch 2 document\n" dataUsingEncoding:NSUTF8StringEncoding];
            created = [text writeToURL:document options:NSDataWritingWithoutOverwriting error:NULL];
            REQUIRE(created);
            setupApplication();
            [NSTimer scheduledTimerWithTimeInterval:0.01 repeats:NO block:^(NSTimer *timer) {
                (void)timer;
                @autoreleasepool {
                    @try {
                        REQUIRE(NSApp.running);
                        nativeToolbarBaseline();
                        hookSnapshot(NO);
                        for (ModuleID i = Mini; i < Count; ++i) @autoreleasepool { loadModule(i); }
                        @autoreleasepool { defaultsAndHotConfig(); }
                        @autoreleasepool { independentControls(); }
                        @autoreleasepool { reentrantLookup(); }
                        @autoreleasepool { ownershipOrders(); }
                        @autoreleasepool { menuAndTitlebar(); }
                        @autoreleasepool { combinedTitlebar(); }
                        @autoreleasepool { focusBorders(); }
                        @autoreleasepool { presentation(); }
                        @autoreleasepool { backgroundLifecycle(); }
                        @autoreleasepool { unloadChain(); }
                    } @catch (NSException *exception) {
                        failure = [NSString stringWithFormat:@"%@: %@: %@", stage, exception.name, exception.reason];
                    } @finally {
                        [NSApp stop:nil];
                        NSEvent *wake = [NSEvent otherEventWithType:NSEventTypeApplicationDefined location:NSZeroPoint
                            modifierFlags:0 timestamp:0 windowNumber:0 context:nil subtype:0 data1:0 data2:0];
                        [NSApp postEvent:wake atStart:NO];
                    }
                }
            }];
            [NSApp run];
        } @catch (NSException *exception) {
            failure = [NSString stringWithFormat:@"%@: %@: %@", stage, exception.name, exception.reason];
        } @finally {
            if (created && ![NSFileManager.defaultManager removeItemAtURL:document error:NULL])
                failure = [NSString stringWithFormat:@"%@; failed to remove private document", failure ?: @"cleanup"];
        }
        NSMutableDictionary *result = [@{@"ok":failure ? @NO : @YES, @"hostBundleId":NSBundle.mainBundle.bundleIdentifier ?: @"",
            @"architecture":architecture, @"assertions":@(assertions), @"scenarios":scenarios,
            @"windowStates":windowStates, @"nativeToolbarLayout":nativeLayout ?: @{},
            @"hostPid":@(getpid()), @"runID":@(argv[3]),
            @"stockHosts":@{@"TextEdit":@"unverified", @"Preview":@"unverified"}} mutableCopy];
        if (failure) {
            result[@"failure"] = failure;
            fprintf(stderr, "FAIL %s\n", failure.UTF8String);
        }
        NSData *json = [NSJSONSerialization dataWithJSONObject:result options:NSJSONWritingPrettyPrinted error:NULL];
        NSString *path = [evidence stringByAppendingPathComponent:[NSString stringWithFormat:@"result-%@.json", architecture]];
        if (!json || ![json writeToFile:path atomically:YES]) { fprintf(stderr, "Cannot write result JSON\n"); return 1; }
        fwrite(json.bytes, 1, json.length, stdout);
        puts("");
        return failure ? 1 : 0;
    }
}
