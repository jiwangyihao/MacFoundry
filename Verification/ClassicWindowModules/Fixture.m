/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <objc/runtime.h>
#include <stdatomic.h>
#include <stdio.h>
#include <unistd.h>

static unsigned assertions;
#define REQUIRE(test) do { ++assertions; if (!(test)) { \
    fprintf(stderr, "FAIL %s:%d: %s\n", __func__, __LINE__, #test); exit(1); } } while (0)

typedef struct {
    void *image;
    int (*initialize)(const ew_host_context_v1_t *);
    int (*enable)(const char *);
    int (*configure)(const char *);
    int (*disable)(void);
    int (*unload)(void);
    int (*status)(char *, size_t);
    int (*probe)(const char *, char *, size_t);
} Module;
static Module mods[3];
static const char *names[] = {"NoShadows", "WindowTitleHider", "WindowIconHider"};
static const char *keys[] = {"hideShadow", "hideTitle", "hideIcon"};
static NSString *root;
static NSString *artifactRoot;
static NSURL *document;
static NSMutableArray *scenarios;
static NSMutableArray *traces;
static NSMutableArray *diagnosticReceipts;
static NSString *step = @"basic";
static SEL selectors[6];
static IMP baselineIMPs[6];

static void captureIMPs(BOOL verify) {
    selectors[0] = @selector(setHasShadow:);
    selectors[1] = @selector(setTitleVisibility:);
    selectors[2] = @selector(standardWindowButton:);
    selectors[3] = @selector(orderWindow:relativeTo:);
    selectors[4] = @selector(setHidden:);
    selectors[5] = @selector(setStyleMask:);
    for (size_t i = 0; i < sizeof(selectors) / sizeof(selectors[0]); ++i) {
        Class cls = i == 4 ? NSView.class : NSWindow.class;
        IMP current = method_getImplementation(class_getInstanceMethod(cls, selectors[i]));
        if (verify) REQUIRE(current == baselineIMPs[i]);
        else baselineIMPs[i] = current;
    }
}

static NSString *imagePath(int i) {
    return [root stringByAppendingPathComponent:[NSString stringWithFormat:@"%s/lib%s.dylib", names[i], names[i]]];
}

static void loadModule(int i) {
    Module *m = &mods[i];
    m->image = dlopen(imagePath(i).fileSystemRepresentation, RTLD_NOW | RTLD_LOCAL);
    if (!m->image) fprintf(stderr, "dlopen: %s\n", dlerror());
    REQUIRE(m->image);
#define RESOLVE(field, symbol) m->field = dlsym(m->image, symbol); REQUIRE(m->field)
    RESOLVE(initialize, "ew_module_init_v1");
    RESOLVE(enable, "ew_module_enable_v1");
    RESOLVE(configure, "ew_module_configure_v1");
    RESOLVE(disable, "ew_module_disable_v1");
    RESOLVE(unload, "ew_module_unload_v1");
    RESOLVE(status, "ew_module_status_v1");
    RESOLVE(probe, "ew_module_probe_v1");
    char probeBuffer[4096];
    REQUIRE(m->probe("classic-exact-slice", probeBuffer, sizeof(probeBuffer)) == EW_OK);
    NSData *probeData = [NSData dataWithBytes:probeBuffer length:strlen(probeBuffer)];
    NSDictionary *probe = [NSJSONSerialization JSONObjectWithData:probeData options:0 error:NULL];
#if defined(__arm64e__)
    REQUIRE([probe[@"architecture"] isEqualToString:@"arm64e"]);
#else
    REQUIRE([probe[@"architecture"] isEqualToString:@"arm64"]);
#endif
    REQUIRE([probe[@"dliFname"] isEqualToString:imagePath(i)]);
#undef RESOLVE
}

static ew_host_context_v1_t context(void) {
    return (ew_host_context_v1_t){1, sizeof(ew_host_context_v1_t), getpid(), getuid(),
        "com.macfoundry.ecosystem.fixture", "EcosystemWindowFixture",
        EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC};
}

static NSDictionary *status(int i) {
    char buf[2048];
    REQUIRE(mods[i].status(buf, sizeof(buf)) == EW_OK);
    NSData *data = [NSData dataWithBytes:buf length:strlen(buf)];
    NSDictionary *value = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    REQUIRE([value isKindOfClass:NSDictionary.class]);
    return value;
}

static void checkWindowDiagnostics(void) {
    REQUIRE(NSThread.isMainThread);
    NSSet *keys = [NSSet setWithArray:@[@"windowNumber", @"hasShadow", @"titleVisibility", @"proxyPresent", @"proxyHidden"]];
    for (int i = 0; i < 3; ++i) {
        NSDictionary *payload = status(i);
        NSArray *rows = payload[@"metrics"][@"windows"];
        REQUIRE([rows isKindOfClass:NSArray.class]);
        REQUIRE(rows.count == NSApp.windows.count);
        for (NSDictionary *row in rows) REQUIRE([[NSSet setWithArray:row.allKeys] isEqual:keys]);
        for (NSWindow *window in NSApp.windows) {
            NSDictionary *row = nil;
            for (NSDictionary *candidate in rows)
                if ([candidate[@"windowNumber"] integerValue] == window.windowNumber) { row = candidate; break; }
            REQUIRE(row);
            NSButton *proxy = [window standardWindowButton:NSWindowDocumentIconButton];
            REQUIRE([row[@"hasShadow"] boolValue] == window.hasShadow);
            REQUIRE([row[@"titleVisibility"] integerValue] == window.titleVisibility);
            REQUIRE([row[@"proxyPresent"] boolValue] == (proxy != nil));
            if (proxy) REQUIRE([row[@"proxyHidden"] boolValue] == proxy.hidden);
            else REQUIRE(row[@"proxyHidden"] == NSNull.null);
        }
        [diagnosticReceipts addObject:@{@"module":@(names[i]), @"state":payload[@"state"], @"windows":rows}];
    }
}

static void initModule(int i) {
    ew_host_context_v1_t ctx = context();
    REQUIRE(mods[i].initialize(&ctx) == EW_OK);
}

static void configure(int i, BOOL hide) {
    char json[80];
    snprintf(json, sizeof(json), "{\"%s\":%s}", keys[i], hide ? "true" : "false");
    REQUIRE(mods[i].configure(json) == EW_OK);
}

static NSWindow *window(BOOL shadow, BOOL hiddenTitle, BOOL hiddenIcon) {
    NSWindow *w = [[NSWindow alloc] initWithContentRect:NSMakeRect(70, 100, 640, 340)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable
        backing:NSBackingStoreBuffered defer:NO];
    w.releasedWhenClosed = NO;
    w.title = @"MacFoundry reversible window — 临时文档";
    w.representedURL = document;
    w.hasShadow = shadow;
    w.titleVisibility = hiddenTitle ? NSWindowTitleHidden : NSWindowTitleVisible;
    [w standardWindowButton:NSWindowDocumentIconButton].hidden = hiddenIcon;
    [w orderFront:nil];
    [w display];
    return w;
}

static void metadata(NSWindow *w) {
    REQUIRE([w.title isEqualToString:@"MacFoundry reversible window — 临时文档"]);
    REQUIRE([w.representedURL isEqual:document]);
    REQUIRE([w.representedFilename isEqualToString:document.path]);
    REQUIRE([w.accessibilityTitle containsString:@"临时文档"]);
}

static void checkpoint(NSWindow *w, NSString *label, BOOL shadow, NSWindowTitleVisibility visibility, BOOL iconHidden) {
    NSArray *actual = @[@(w.hasShadow), @(w.titleVisibility), @([w standardWindowButton:NSWindowDocumentIconButton].hidden)];
    NSArray *expected = @[@(shadow), @(visibility), @(iconHidden)];
    REQUIRE([actual isEqual:expected]);
    metadata(w);
    [traces addObject:@{@"step":label, @"windowNumber":@(w.windowNumber), @"actual":actual, @"expected":expected,
        @"title":w.title, @"accessibilityTitle":w.accessibilityTitle, @"document":w.representedURL.lastPathComponent}];
}

static void effective(NSWindow *w, BOOL shadowActive, BOOL titleActive, BOOL iconActive) {
    checkpoint(w, step, !shadowActive, titleActive ? NSWindowTitleHidden : NSWindowTitleVisible, titleActive || iconActive);
}

static void snapshot(NSWindow *w, NSString *name) {
    [w display];
    NSView *frame = w.contentView.superview;
    NSBitmapImageRep *rep = [frame bitmapImageRepForCachingDisplayInRect:frame.bounds];
    [frame cacheDisplayInRect:frame.bounds toBitmapImageRep:rep];
    NSData *png = [rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
    REQUIRE(png.length > 0);
#if defined(__arm64e__)
    NSString *arch = @"arm64e-";
#else
    NSString *arch = @"arm64-";
#endif
    NSString *path = [artifactRoot stringByAppendingPathComponent:[arch stringByAppendingString:name]];
    REQUIRE([png writeToFile:path atomically:YES]);
}

static void basicAndConfig(void) {
    NSWindow *old = window(YES, NO, NO);
    checkpoint(old, @"baseline", YES, NSWindowTitleVisible, NO);
    snapshot(old, @"before.png");
    for (int i = 0; i < 3; ++i) {
        REQUIRE(mods[i].enable("{}") == EW_ERR_NOT_INITIALIZED);
        ew_host_context_v1_t ctx = context();
        ctx.target_bundle_id = "com.example.unapproved";
        REQUIRE(mods[i].initialize(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx = context(); ctx.target_bundle_id = "com.extensionworkbench.ZeroSlotFixture";
        REQUIRE(mods[i].initialize(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx = context(); ctx.granted_capabilities = 0;
        REQUIRE(mods[i].initialize(&ctx) == EW_ERR_CAPABILITY_DENIED);
        initModule(i);
        REQUIRE(mods[i].initialize(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx = context();
        REQUIRE(mods[i].initialize(&ctx) == EW_ERR_ALREADY_INITIALIZED);
        REQUIRE(mods[i].enable("{broken}") == EW_ERR_INVALID_ARG);
        REQUIRE(mods[i].enable("{}") == EW_OK);
        REQUIRE(mods[i].enable("{}") == EW_ERR_ALREADY_ENABLED);
        REQUIRE([status(i)[@"state"] isEqualToString:@"enabled"]);
    }
    NSWindow *noProxy = [[NSWindow alloc] initWithContentRect:NSMakeRect(90, 120, 180, 100)
        styleMask:NSWindowStyleMaskBorderless backing:NSBackingStoreBuffered defer:NO];
    noProxy.releasedWhenClosed = NO;
    [noProxy orderFront:nil];
    REQUIRE([noProxy standardWindowButton:NSWindowDocumentIconButton] == nil);
    checkWindowDiagnostics();
    [noProxy close]; noProxy = nil;
    step = @"existing-window-enabled";
    effective(old, YES, YES, YES);
    snapshot(old, @"enabled.png");
    NSWindow *fresh = window(YES, NO, NO);
    step = @"new-window-enabled";
    effective(fresh, YES, YES, YES);
    [fresh close]; fresh = nil;
    metadata(old);
    // A hidden title at construction time can leave the new titlebar without a document proxy.
    old.styleMask &= ~NSWindowStyleMaskTitled;
    old.styleMask |= NSWindowStyleMaskTitled;
    REQUIRE([old standardWindowButton:NSWindowDocumentIconButton] != nil);
    checkpoint(old, @"rebuilt-titlebar", NO, NSWindowTitleHidden, YES);
    for (int i = 0; i < 3; ++i) {
        REQUIRE(mods[i].configure("{\"unknown\":true}") == EW_ERR_INVALID_ARG);
        char numeric[80]; snprintf(numeric, sizeof(numeric), "{\"%s\":1}", keys[i]);
        REQUIRE(mods[i].configure(numeric) == EW_ERR_INVALID_ARG);
        REQUIRE(mods[i].configure("[]") == EW_ERR_INVALID_ARG);
        configure(i, NO);
    }
    step = @"all-hot-config-false";
    REQUIRE([old standardWindowButton:NSWindowDocumentIconButton] != nil);
    effective(old, NO, NO, NO);
    for (int i = 0; i < 3; ++i) configure(i, YES);
    step = @"all-hot-config-true";
    effective(old, YES, YES, YES);
    for (int i = 0; i < 3; ++i) {
        REQUIRE(mods[i].disable() == EW_OK);
        REQUIRE(mods[i].disable() == EW_OK);
        REQUIRE([status(i)[@"activeHooks"] unsignedIntegerValue] == 0);
        checkWindowDiagnostics();
    }
    step = @"all-disabled-restored";
    effective(old, NO, NO, NO);
    snapshot(old, @"restored.png");
    [old close];
    [scenarios addObject:@"existing-new-closed-windows-and-hot-config"];
}

static const int permutations[6][3] = {{0,1,2},{0,2,1},{1,0,2},{1,2,0},{2,0,1},{2,1,0}};
static void allOrders(void) {
    for (int a = 0; a < 6; ++a) for (int b = 0; b < 6; ++b) @autoreleasepool {
        NSWindow *w = window(YES, NO, NO);
        BOOL active[3] = {NO, NO, NO};
        for (int k = 0; k < 3; ++k) {
            int i = permutations[a][k];
            REQUIRE(mods[i].enable(NULL) == EW_OK); active[i] = YES;
            step = [NSString stringWithFormat:@"orders/%d/%d/enable/%d", a, b, i];
            effective(w, active[0], active[1], active[2]);
        }
        for (int k = 0; k < 3; ++k) {
            int i = permutations[b][k];
            REQUIRE(mods[i].disable() == EW_OK); active[i] = NO;
            step = [NSString stringWithFormat:@"orders/%d/%d/disable/%d", a, b, i];
            effective(w, active[0], active[1], active[2]);
        }
        [w close];
    }
    [scenarios addObject:@"36-enable-disable-orderings"];
}

static void hostRequestsAndHiddenBaseline(void) {
    for (int order = 0; order < 2; ++order) for (int requested = 0; requested < 2; ++requested) {
        NSWindow *w = window(NO, YES, YES);
        for (int i = 0; i < 3; ++i) REQUIRE(mods[i].enable(NULL) == EW_OK);
        w.hasShadow = requested;
        w.titleVisibility = requested ? NSWindowTitleHidden : NSWindowTitleVisible;
        NSButton *proxy = [w standardWindowButton:NSWindowDocumentIconButton];
        proxy.hidden = requested;
        NSString *label = [NSString stringWithFormat:@"host-request/order-%d/value-%d", order, requested];
        checkpoint(w, label, NO, NSWindowTitleHidden, YES);
        REQUIRE(proxy.hidden);
        REQUIRE(!w.hasShadow);
        REQUIRE(w.titleVisibility == NSWindowTitleHidden);
        int first = order ? 1 : 2, last = order ? 2 : 1;
        REQUIRE(mods[first].disable() == EW_OK);
        REQUIRE(proxy.hidden);
        checkpoint(w, [label stringByAppendingString:@"/one-owner-left"], NO,
                   first == 1 ? (requested ? NSWindowTitleHidden : NSWindowTitleVisible) : NSWindowTitleHidden, YES);
        REQUIRE(mods[last].disable() == EW_OK);
        REQUIRE(proxy.hidden == requested);
        REQUIRE(mods[0].disable() == EW_OK);
        REQUIRE(w.hasShadow == requested);
        REQUIRE(w.titleVisibility == (requested ? NSWindowTitleHidden : NSWindowTitleVisible));
        metadata(w);
        checkpoint(w, [label stringByAppendingString:@"/restored"], requested,
                   requested ? NSWindowTitleHidden : NSWindowTitleVisible, requested);
        [w close];
    }
    NSWindow *w = window(NO, YES, YES);
    for (int i = 0; i < 3; ++i) REQUIRE(mods[i].enable(NULL) == EW_OK);
    for (int i = 0; i < 3; ++i) REQUIRE(mods[i].disable() == EW_OK);
    REQUIRE(!w.hasShadow && w.titleVisibility == NSWindowTitleHidden);
    REQUIRE([w standardWindowButton:NSWindowDocumentIconButton].hidden);
    checkpoint(w, @"pre-hidden-state-restored", NO, NSWindowTitleHidden, YES);
    [w close];
    [scenarios addObject:@"original-hidden-and-latest-host-requests"];
}

static void realUnload(void) {
    // Unmap the first owner while the later owner is still active, then reverse it.
    for (int first = 1; first <= 2; ++first) {
        NSWindow *w = window(YES, NO, NO);
        for (int i = 0; i < 3; ++i) REQUIRE(mods[i].enable(NULL) == EW_OK);
        REQUIRE(mods[first].unload() == EW_OK);
        REQUIRE(dlclose(mods[first].image) == 0);
        mods[first].image = NULL;
        void *residual = dlopen(imagePath(first).fileSystemRepresentation, RTLD_NOW | RTLD_NOLOAD);
        REQUIRE(residual == NULL);
        [w standardWindowButton:NSWindowDocumentIconButton].hidden = NO;
        REQUIRE([w standardWindowButton:NSWindowDocumentIconButton].hidden);
        w.titleVisibility = NSWindowTitleVisible;
        REQUIRE(mods[3-first].disable() == EW_OK);
        REQUIRE(![w standardWindowButton:NSWindowDocumentIconButton].hidden);
        REQUIRE(w.titleVisibility == NSWindowTitleVisible);
        REQUIRE(mods[0].disable() == EW_OK);
        REQUIRE(w.hasShadow);
        [w close];
        loadModule(first); initModule(first);
    }
    for (int i = 0; i < 3; ++i) {
        REQUIRE(mods[i].unload() == EW_OK);
        REQUIRE(dlclose(mods[i].image) == 0);
        mods[i].image = NULL;
        REQUIRE(dlopen(imagePath(i).fileSystemRepresentation, RTLD_NOW | RTLD_NOLOAD) == NULL);
    }
    NSWindow *w = window(YES, NO, NO);
    step = @"post-dlclose-new-window";
    effective(w, NO, NO, NO);
    [w close];
    captureIMPs(YES);
    [scenarios addObject:@"mid-chain-dlclose-and-all-images-unmapped"];
}

static void backgroundLifecycle(void) {
    NSWindow *w = window(YES, NO, NO);
    _Atomic(bool) done = false;
    _Atomic(bool) *flag = &done;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        for (int i = 0; i < 3; ++i) REQUIRE(mods[i].enable(NULL) == EW_OK);
        for (int i = 0; i < 3; ++i) {
            configure(i, NO); configure(i, YES);
            REQUIRE([status(i)[@"state"] isEqualToString:@"enabled"]);
            REQUIRE(mods[i].disable() == EW_OK);
        }
        atomic_store(flag, true);
    });
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:5];
    while (!atomic_load(flag) && deadline.timeIntervalSinceNow > 0)
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.005]];
    REQUIRE(atomic_load(flag));
    step = @"background-lifecycle-restored";
    effective(w, NO, NO, NO);
    [w close];
    [scenarios addObject:@"background-lifecycle-main-queue-handoff"];
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        REQUIRE(argc == 3);
        root = @(argv[1]);
        artifactRoot = @(argv[2]);
        REQUIRE([NSBundle.mainBundle.bundleIdentifier isEqualToString:@"com.macfoundry.ecosystem.fixture"]);
        document = [NSURL fileURLWithPath:[artifactRoot stringByAppendingPathComponent:@"ecosystem-fixture-document.txt"]];
        REQUIRE([@"MacFoundry isolated document\n" writeToURL:document atomically:YES encoding:NSUTF8StringEncoding error:NULL]);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [NSApp finishLaunching];
        scenarios = [NSMutableArray array];
        traces = [NSMutableArray array];
        diagnosticReceipts = [NSMutableArray array];
        captureIMPs(NO);
        for (int i = 0; i < 3; ++i) loadModule(i);
        basicAndConfig(); allOrders(); hostRequestsAndHiddenBaseline(); backgroundLifecycle(); realUnload();
#if defined(__arm64e__)
        NSString *arch = @"arm64e";
#else
        NSString *arch = @"arm64";
#endif
        NSDictionary *result = @{@"ok":@YES, @"architecture":arch, @"assertions":@(assertions),
            @"scenarios":scenarios, @"windowStateFields":@[@"hasShadow", @"titleVisibility", @"proxyHidden"],
            @"windowStates":traces, @"hostBundleId":NSBundle.mainBundle.bundleIdentifier,
            @"sdkWindowDiagnostics":diagnosticReceipts,
            @"TextEdit":@"unverified", @"Preview":@"unverified"};
        NSData *json = [NSJSONSerialization dataWithJSONObject:result options:NSJSONWritingPrettyPrinted error:NULL];
        NSString *resultPath = [artifactRoot stringByAppendingPathComponent:[NSString stringWithFormat:@"result-%@.json", arch]];
        REQUIRE([json writeToFile:resultPath atomically:YES]);
        fwrite(json.bytes, 1, json.length, stdout); puts("");
        [NSFileManager.defaultManager removeItemAtURL:document error:NULL];
    }
}
