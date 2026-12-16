/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <objc/runtime.h>
#include <unistd.h>

#define HOST "com.macfoundry.ecosystem.hosts-fixture"
#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "failed: %s:%d %s\n", __func__, __LINE__, #expr); exit(1); } } while (0)
static NSString *directory, *artifacts, *moduleID;
static int (*enable)(const char *), (*configure)(const char *), (*disable)(void);
static int (*status)(char *, size_t);
static NSMutableDictionary *records;

static NSDictionary *jsonFile(NSString *name) {
    NSData *data = [NSData dataWithContentsOfFile:[directory stringByAppendingPathComponent:name]];
    CHECK(data);
    NSDictionary *value = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CHECK([value isKindOfClass:NSDictionary.class]);
    return value;
}

static NSDictionary *readStatus(void) {
    char buf[65536];
    CHECK(status(buf, sizeof(buf)) == EW_OK);
    NSData *data = [NSData dataWithBytes:buf length:strlen(buf)];
    return [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
}

static void start(void) {
    CHECK([jsonFile(@"state.json")[@"enabled"] boolValue]);
    NSData *data = [NSJSONSerialization dataWithJSONObject:jsonFile(@"config.json") options:0 error:NULL];
    NSString *json = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    CHECK(enable(json.UTF8String) == EW_OK);
    CHECK(enable(json.UTF8String) == EW_ERR_ALREADY_ENABLED);
    CHECK(configure("{\"invalid\":true}") == EW_ERR_INVALID_ARG);
    CHECK([readStatus()[@"activeHooks"] integerValue] > 0);
}

static void stop(void) {
    records[@"beforeDisable"] = readStatus();
    CHECK([records[@"beforeDisable"][@"metrics"][@"effectCount"] integerValue] > 0);
    NSTask *cli = [NSTask new];
    cli.executableURL = [NSURL fileURLWithPath:NSProcessInfo.processInfo.environment[@"HOSTS_CLI"]];
    cli.arguments = @[@"toggle-module", moduleID, @"--off", @"--json"];
    cli.standardOutput = NSFileHandle.fileHandleWithNullDevice;
    CHECK([cli launchAndReturnError:NULL]);
    [cli waitUntilExit];
    CHECK(cli.terminationStatus == 0 && ![jsonFile(@"state.json")[@"enabled"] boolValue]);
    CHECK(disable() == EW_OK && disable() == EW_OK);
    records[@"afterDisable"] = readStatus();
    CHECK([records[@"afterDisable"][@"activeHooks"] integerValue] == 0);
}

static NSWindow *makeWindow(void) {
    NSWindow *w = [[NSWindow alloc] initWithContentRect:NSMakeRect(90, 120, 640, 320)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskResizable backing:NSBackingStoreBuffered defer:NO];
    w.releasedWhenClosed = NO;
    w.title = @"MacFoundry Host Adapter Verification";
    return w;
}

static void present(NSWindow *window) {
    [window orderBack:nil];
    [window display];
    [window update];
    [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.025]];
}

static void capture(NSWindow *w, NSString *label) {
    [w display];
    NSView *view = w.contentView;
    NSBitmapImageRep *rep = [view bitmapImageRepForCachingDisplayInRect:view.bounds];
    [view cacheDisplayInRect:view.bounds toBitmapImageRep:rep];
    NSData *png = [rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
    CHECK(png.length && [png writeToFile:[artifacts stringByAppendingPathComponent:label] atomically:YES]);
}

// Allow an inactive test window to track clicks without activating the application.
@interface SelectionArea : NSTextView
@property NSInteger lastClickCount;
@end
@implementation SelectionArea
- (BOOL)acceptsFirstMouse:(NSEvent *)event { return YES; }
- (void)mouseDown:(NSEvent *)event {
    self.lastClickCount = event.clickCount;
    [super mouseDown:event];
}
@end

static NSEvent *mouse(NSWindow *window, NSEventType type, NSInteger clicks) {
    NSTextView *text = (NSTextView *)window.contentView;
    NSRect glyph = [text firstRectForCharacterRange:NSMakeRange(1, 1) actualRange:NULL];
    NSPoint location = [window convertPointFromScreen:NSMakePoint(NSMidX(glyph), NSMidY(glyph))];
    CHECK([text hitTest:[text.superview convertPoint:location fromView:nil]] == text);
    return [NSEvent mouseEventWithType:type location:location modifierFlags:0
        timestamp:NSProcessInfo.processInfo.systemUptime windowNumber:window.windowNumber context:nil
        eventNumber:clicks clickCount:clicks pressure:1];
}

static void click(NSWindow *window, NSInteger count) {
    // NSTextView's native tracking loop consumes the matching release.
    [NSApp postEvent:mouse(window, NSEventTypeLeftMouseUp, count) atStart:YES];
    [NSApp postEvent:mouse(window, NSEventTypeLeftMouseDown, count) atStart:YES];
    NSEvent *down = [NSApp nextEventMatchingMask:NSEventMaskLeftMouseDown untilDate:NSDate.distantPast
                                           inMode:NSDefaultRunLoopMode dequeue:YES];
    CHECK(down.window == window);
    [NSApp sendEvent:down];
    CHECK([(SelectionArea *)window.contentView lastClickCount] == count);
}

// This class-method override is local to the disposable test executable. The plugin
// must request the same general pasteboard it uses in a regular host.
static NSPasteboard *privateBoard;
static NSPasteboard *testGeneralPasteboard(id receiver, SEL selector) {
    return privateBoard;
}

static void terminalScenario(void) {
    NSPasteboard *general = NSPasteboard.generalPasteboard;
    NSInteger generalVersion = general.changeCount;
    NSPasteboard *board = [NSPasteboard pasteboardWithUniqueName];
    CHECK(general && board && ![board.name isEqual:general.name]);
    NSWindow *w = makeWindow();
    NSTextView *text = [[SelectionArea alloc] initWithFrame:w.contentView.bounds];
    text.string = @"GeneratedToken generated second word";
    text.editable = NO; text.selectable = YES;
    w.contentView = text;
    present(w);
    [w makeKeyWindow];
    [w makeFirstResponder:text];
    Method getter = class_getClassMethod(NSPasteboard.class, @selector(generalPasteboard));
    CHECK(getter);
    privateBoard = board;
    IMP original = method_setImplementation(getter, (IMP)testGeneralPasteboard);
    CHECK(NSPasteboard.generalPasteboard == board);
    start();
    NSInteger version = board.changeCount;
    text.selectedRange = NSMakeRange(20, 3);
    [w update];
    CHECK(board.changeCount == version);
    click(w, 1);
    CHECK(board.changeCount == version);
    NSRange beforeClick = text.selectedRange;
    click(w, 2);
    CHECK(text.selectedRange.length > 0 && !NSEqualRanges(text.selectedRange, beforeClick));
    if (board.changeCount == version)
        fprintf(stderr, "No selection write: %s\n", [readStatus()[@"metrics"][@"lastOutcome"] UTF8String]);
    CHECK(board.changeCount != version);
    CHECK([[board stringForType:NSPasteboardTypeString] isEqualToString:[text.string substringWithRange:text.selectedRange]]);
    version = board.changeCount;
    CHECK(configure("{\"copyOnSelect\":false}") == EW_OK);
    click(w, 1); click(w, 2);
    CHECK(board.changeCount == version);
    CHECK(configure("{\"copyOnSelect\":true}") == EW_OK);
    stop();
    click(w, 1); click(w, 2);
    NSInteger writesAfterDisable = board.changeCount - version;
    CHECK(writesAfterDisable == 0);
    CHECK(method_setImplementation(getter, original) == (IMP)testGeneralPasteboard);
    privateBoard = nil;
    BOOL restored = method_getImplementation(getter) == original &&
                    [NSPasteboard.generalPasteboard.name isEqual:general.name];
    BOOL untouched = general.changeCount == generalVersion;
    CHECK(restored && untouched);
    [board releaseGlobally];
    records[@"selection"] = @{@"nativeDoubleClickCopied":@YES, @"generalBoardUntouched":@(untouched),
                              @"generalGetterRestored":@(restored), @"ordinaryClickWrites":@0,
                              @"writesAfterDisable":@(writesAfterDisable)};
    [w close];
}

static NSSplitViewController *split(NSView *side, NSView *content) {
    NSViewController *leading = [NSViewController new], *body = [NSViewController new];
    leading.view = side; body.view = content;
    NSSplitViewController *controller = [NSSplitViewController new];
    controller.splitView.vertical = YES;
    NSSplitViewItem *sidebar = [NSSplitViewItem sidebarWithViewController:leading];
    sidebar.minimumThickness = 150; sidebar.maximumThickness = 250;
    [controller addSplitViewItem:sidebar];
    [controller addSplitViewItem:[NSSplitViewItem splitViewItemWithViewController:body]];
    return controller;
}

static NSWindow *openDocument(NSString *name, BOOL initiallyHidden) {
    NSWindow *w = makeWindow();
    NSURL *url = [NSURL fileURLWithPath:[artifacts stringByAppendingPathComponent:name]];
    NSImageView *body = [[NSImageView alloc] initWithFrame:NSMakeRect(0, 0, 400, 320)];
    if (![url.pathExtension isEqual:@"txt"]) {
        body.image = [[NSImage alloc] initWithContentsOfURL:url];
        CHECK(body.image != nil);
    }
    NSView *side = [NSTextField labelWithString:@"Thumbnails"];
    NSSplitViewController *controller = split(side, body);
    w.contentViewController = controller;
    [w setContentSize:NSMakeSize(640, 320)];
    controller.splitViewItems.firstObject.collapsed = initiallyHidden;
    w.representedURL = url;
    present(w);
    return w;
}

static NSSplitViewItem *sidebar(NSWindow *w) {
    return [(NSSplitViewController *)w.contentViewController splitViewItems].firstObject;
}

static NSDictionary *structureFor(NSDictionary *metrics, NSWindow *window) {
    for (NSDictionary *entry in metrics[@"windowStructures"])
        if ([entry[@"windowNumber"] integerValue] == window.windowNumber) return entry;
    return nil;
}

static void previewDiagnostics(void) {
    NSWindow *plain = makeWindow();
    plain.title = @"PRIVATE_WINDOW_SENTINEL";
    plain.representedURL = [NSURL fileURLWithPath:[artifacts stringByAppendingPathComponent:@"sample.png"]];
    present(plain);
    NSWindow *nested = makeWindow();
    NSViewController *root = [NSViewController new], *lazy = [NSViewController new];
    root.view = [[NSView alloc] initWithFrame:nested.contentView.bounds];
    NSSplitViewController *controller = [NSSplitViewController new];
    controller.splitView.vertical = YES;
    for (int i = 0; i < 2; ++i) {
        NSViewController *part = [NSViewController new];
        part.view = [NSTextField labelWithString:@"PRIVATE_PANE_SENTINEL"];
        [controller addSplitViewItem:[NSSplitViewItem splitViewItemWithViewController:part]];
    }
    [root addChildViewController:controller];
    [root addChildViewController:lazy];
    controller.view.frame = root.view.bounds;
    [root.view addSubview:controller.view];
    nested.contentViewController = root;
    nested.representedURL = [NSURL fileURLWithPath:[artifacts stringByAppendingPathComponent:@"sample.pdf"]];
    present(nested);
    CHECK(!lazy.isViewLoaded && !controller.splitViewItems.firstObject.collapsed);
    NSRect originalFrame = controller.view.frame;
    NSDictionary *metrics = readStatus()[@"metrics"];
    CHECK([metrics[@"lastOutcome"] isEqual:@"no-standard-sidebar"]);
    CHECK([metrics[@"effectCount"] integerValue] == 0);
    CHECK(structureFor(metrics, plain)[@"contentViewController"] == NSNull.null);
    NSDictionary *entry = structureFor(metrics, nested);
    CHECK([entry[@"children"] count] == 2 && [entry[@"splitViews"] count] == 1);
    NSDictionary *splitInfo = [entry[@"splitViews"] firstObject];
    CHECK([splitInfo[@"vertical"] boolValue] && [splitInfo[@"arrangedSubviewCount"] integerValue] == 2);
    CHECK([splitInfo[@"controllerIsSplitController"] boolValue] && [splitInfo[@"delegateIsSplitController"] boolValue]);
    CHECK([splitInfo[@"items"] count] == 2 && [splitInfo[@"panes"] count] == 2);
    CHECK(![metrics[@"structuresTruncated"] boolValue]);
    records[@"unmatched"] = metrics;
    char small[512];
    CHECK(status(small, sizeof(small)) == EW_OK);
    NSData *data = [NSData dataWithBytes:small length:strlen(small)];
    NSDictionary *limited = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CHECK([limited[@"metrics"][@"structuresTruncated"] boolValue]);
    CHECK([limited[@"metrics"][@"lastOutcome"] isEqual:@"no-standard-sidebar"]);
    CHECK(!lazy.isViewLoaded && NSEqualRects(originalFrame, controller.view.frame));
    for (NSSplitViewItem *part in controller.splitViewItems) CHECK(!part.collapsed);
    [nested close];
    [plain close];
}

static NSDictionary *delegateSidebarCase(BOOL hasRoot, BOOL initiallyCollapsed, BOOL canCollapse) {
    NSInteger before = [readStatus()[@"metrics"][@"effectCount"] integerValue];
    NSWindow *window = makeWindow();
    if (hasRoot) {
        NSViewController *root = [NSViewController new];
        root.view = [[NSView alloc] initWithFrame:window.contentView.bounds];
        window.contentViewController = root;
    }
    NSView *wrapper = [[NSView alloc] initWithFrame:window.contentView.bounds];
    [window.contentView addSubview:wrapper];
    NSSplitViewController *controller = split([NSView new], [NSView new]);
    NSViewController *details = [NSViewController new];
    details.view = [NSView new];
    NSSplitViewItem *inspector = [NSSplitViewItem inspectorWithViewController:details];
    [controller addSplitViewItem:inspector];
    controller.view.frame = wrapper.bounds;
    [wrapper addSubview:controller.view];
    NSSplitViewItem *side = controller.splitViewItems.firstObject;
    NSSplitViewItem *body = controller.splitViewItems[1];
    inspector.collapsed = YES;
    side.collapsed = initiallyCollapsed;
    side.canCollapse = canCollapse;
    CHECK(side.collapsed == initiallyCollapsed && !body.collapsed && inspector.collapsed);
    window.representedURL = [NSURL fileURLWithPath:[artifacts stringByAppendingPathComponent:@"sample.pdf"]];
    present(window);
    CHECK((window.contentViewController != nil) == hasRoot);
    CHECK(controller.splitView.delegate == controller);
    NSDictionary *metrics = readStatus()[@"metrics"];
    NSDictionary *structure = structureFor(metrics, window);
    CHECK(structure && (structure[@"contentViewController"] != NSNull.null) == hasRoot);
    NSDictionary *info = [structure[@"splitViews"] firstObject];
    CHECK([info[@"delegateIsSplitController"] boolValue] && [info[@"items"] count] == 3);
    CHECK([info[@"path"] count] >= 3 && [info[@"vertical"] boolValue]);
    CHECK(!body.collapsed && inspector.collapsed);
    BOOL during = side.collapsed;
    NSInteger delta = [metrics[@"effectCount"] integerValue] - before;
    CHECK(configure("{\"hideOnOpen\":false}") == EW_OK);
    CHECK(side.collapsed == initiallyCollapsed && !body.collapsed && inspector.collapsed);
    CHECK(side.canCollapse == canCollapse);
    NSDictionary *result = @{@"outcome":metrics[@"lastOutcome"], @"effectDelta":@(delta),
                             @"during":@(during), @"restored":@(side.collapsed), @"structure":structure};
    [window close];
    CHECK(configure("{\"hideOnOpen\":true}") == EW_OK);
    return result;
}

static void previewScenario(void) {
    NSTextField *page = [NSTextField labelWithString:@"MacFoundry · Generated page"];
    page.frame = NSMakeRect(0, 0, 280, 100);
    NSData *pdfData = [page dataWithPDFInsideRect:page.bounds];
    CHECK([pdfData writeToFile:[artifacts stringByAppendingPathComponent:@"sample.pdf"] atomically:YES]);
    NSBitmapImageRep *bitmap = [page bitmapImageRepForCachingDisplayInRect:page.bounds];
    [page cacheDisplayInRect:page.bounds toBitmapImageRep:bitmap];
    NSData *pngData = [bitmap representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
    CHECK([pngData writeToFile:[artifacts stringByAppendingPathComponent:@"sample.png"] atomically:YES]);
    CHECK([@"Control" writeToFile:[artifacts stringByAppendingPathComponent:@"control.txt"]
                       atomically:YES encoding:NSUTF8StringEncoding error:NULL]);
    NSWindow *existing = openDocument(@"sample.pdf", NO);
    start();
    CHECK(!sidebar(existing).collapsed);
    previewDiagnostics();
    records[@"delegateSidebar"] = @{
        @"visible":delegateSidebarCase(NO, NO, YES),
        @"alreadyHidden":delegateSidebarCase(NO, YES, NO),
        @"programmaticOnly":delegateSidebarCase(NO, NO, NO),
        @"unrelated":delegateSidebarCase(YES, NO, YES)
    };
    NSWindow *pdf = openDocument(@"sample.pdf", NO), *image = openDocument(@"sample.png", NO);
    NSWindow *other = openDocument(@"control.txt", NO), *hidden = openDocument(@"sample.png", YES);
    CHECK(sidebar(pdf).collapsed && sidebar(image).collapsed && !sidebar(other).collapsed);
    NSDictionary *current = readStatus()[@"metrics"];
    CHECK(!structureFor(current, other));
    NSDictionary *standard = structureFor(current, pdf);
    NSDictionary *firstItem = [[standard[@"splitViews"] firstObject][@"items"] firstObject];
    CHECK([firstItem[@"sidebar"] boolValue] && [firstItem[@"collapsed"] boolValue]);
    records[@"standardWindow"] = standard;
    capture(pdf, @"preview-hidden.png");
    sidebar(image).collapsed = NO;
    [image update];
    CHECK(!sidebar(image).collapsed);
    sidebar(image).collapsed = YES;
    CHECK(configure("{\"hideOnOpen\":false}") == EW_OK);
    CHECK(!sidebar(pdf).collapsed && sidebar(image).collapsed && sidebar(hidden).collapsed);
    capture(pdf, @"preview-restored.png");
    CHECK(configure("{\"hideOnOpen\":true}") == EW_OK);
    NSWindow *fresh = openDocument(@"sample.png", NO);
    CHECK(sidebar(fresh).collapsed);
    stop();
    CHECK(!sidebar(fresh).collapsed && sidebar(image).collapsed && sidebar(hidden).collapsed);
    records[@"sidebar"] = @{@"newPDFCollapsed":@YES, @"newImageCollapsed":@YES,
                             @"originalHiddenPreserved":@(sidebar(hidden).collapsed),
                             @"userChoicePreserved":@(sidebar(image).collapsed),
                             @"restoredVisible":@(!sidebar(fresh).collapsed)};
    for (NSWindow *w in @[existing, pdf, image, other, hidden, fresh]) [w close];
}

// The data source lives only in the executable. No plugin declares an Objective-C class.
@interface Locations : NSObject <NSOutlineViewDataSource, NSOutlineViewDelegate>
@property(nonatomic, strong) NSArray<NSURL *> *items;
@end
@implementation Locations
- (NSInteger)outlineView:(NSOutlineView *)v numberOfChildrenOfItem:(id)item {
    return item ? 0 : self.items.count;
}
- (id)outlineView:(NSOutlineView *)v child:(NSInteger)index ofItem:(id)item { return self.items[index]; }
- (BOOL)outlineView:(NSOutlineView *)v isItemExpandable:(id)item { return NO; }
- (NSView *)outlineView:(NSOutlineView *)v viewForTableColumn:(NSTableColumn *)column item:(id)item {
    NSTableCellView *cell = [[NSTableCellView alloc] initWithFrame:NSMakeRect(0, 0, 170, 26)];
    NSImageView *icon = [[NSImageView alloc] initWithFrame:NSMakeRect(0, 2, 20, 20)];
    NSImage *base = [[NSImage imageWithSystemSymbolName:@"folder" accessibilityDescription:@"Folder"] copy];
    base.template = YES;
    icon.image = base;
    [cell addSubview:icon]; cell.imageView = icon;
    NSTextField *label = [NSTextField labelWithString:[item lastPathComponent]];
    label.frame = NSMakeRect(25, 2, 135, 20);
    [cell addSubview:label]; cell.textField = label;
    return cell;
}
@end

static NSOutlineView *makeList(Locations *source) {
    NSOutlineView *list = [[NSOutlineView alloc] initWithFrame:NSMakeRect(0,0,200,320)];
    list.style = NSTableViewStyleSourceList;
    list.headerView = nil;
    NSTableColumn *column = [[NSTableColumn alloc] initWithIdentifier:@"Location"];
    column.width = 180;
    [list addTableColumn:column]; list.outlineTableColumn = column;
    list.rowHeight = 26;
    list.dataSource = source; list.delegate = source;
    [list reloadData];
    return list;
}

static NSImageView *rowIcon(NSOutlineView *list, NSInteger index) {
    NSTableCellView *cell = [list viewAtColumn:0 row:index makeIfNecessary:YES];
    CHECK(cell.imageView.image != nil);
    return cell.imageView;
}

static void finderScenario(void) {
    __attribute__((objc_precise_lifetime)) Locations *source = [Locations new];
    source.items = @[[NSFileManager.defaultManager URLsForDirectory:NSDownloadsDirectory inDomains:NSUserDomainMask].firstObject,
                     [NSFileManager.defaultManager URLsForDirectory:NSDocumentDirectory inDomains:NSUserDomainMask].firstObject,
                     [NSURL fileURLWithPath:[artifacts stringByAppendingPathComponent:@"Downloads"]]];
    NSWindow *w = makeWindow();
    NSOutlineView *left = makeList(source), *right = makeList(source);
    w.contentViewController = split(left, right);
    [w setContentSize:NSMakeSize(640, 320)];
    present(w);
    NSImageView *a = rowIcon(left, 0), *b = rowIcon(left, 1), *unknown = rowIcon(left, 2), *body = rowIcon(right, 0);
    NSImage *a0 = a.image, *b0 = b.image, *other = unknown.image, *outside = body.image;
    capture(w, @"finder-before.png");
    start();
    CHECK(a.image != a0 && b.image != b0 && !a.image.isTemplate && !b.image.isTemplate);
    CHECK(unknown.image == other && body.image == outside);
    capture(w, @"finder-colored.png");
    CHECK(configure("{\"colorIcons\":false}") == EW_OK);
    CHECK(a.image == a0 && b.image == b0);
    CHECK(configure("{\"colorIcons\":true}") == EW_OK);
    CHECK(a.image != a0 && b.image != b0);
    CHECK(configure("{\"windowNumber\":2147483647}") == EW_OK);
    CHECK(a.image == a0 && b.image == b0 && unknown.image == other && body.image == outside);
    NSString *selection = [NSString stringWithFormat:@"{\"windowNumber\":%ld}", (long)w.windowNumber];
    CHECK(configure(selection.UTF8String) == EW_OK);
    CHECK(a.image != a0 && b.image != b0 && unknown.image == other && body.image == outside);
    NSImage *selectedIcon = a.image;
    CHECK(configure("{\"colorIcons\":false,\"windowNumber\":0.0}") == EW_ERR_INVALID_ARG);
    CHECK(configure("{\"windowNumber\":1.0}") == EW_ERR_INVALID_ARG);
    CHECK([readStatus()[@"metrics"][@"windowNumber"] integerValue] == w.windowNumber);
    CHECK(a.image == selectedIcon && unknown.image == other && body.image == outside);
    NSImage *custom = [[NSImage alloc] initWithSize:NSMakeSize(16, 16)];
    b.image = custom;
    [w update];
    stop();
    CHECK(a.image == a0 && b.image == custom && unknown.image == other && body.image == outside);
    records[@"locations"] = @{@"standardRolesChanged":@2, @"unknownUnchanged":@(unknown.image == other),
                               @"contentUnchanged":@(body.image == outside), @"hostChangePreserved":@(b.image == custom),
                               @"restored":@(a.image == a0)};
    [w close];
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 4);
        CHECK([NSBundle.mainBundle.bundleIdentifier isEqualToString:@HOST]);
        directory = @(argv[1]); artifacts = @(argv[2]);
        NSString *scenario = @(argv[3]);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [NSApp finishLaunching];
        NSDictionary *manifest = jsonFile(@"module.json");
        moduleID = manifest[@"id"];
        records = [NSMutableDictionary dictionary];
        records[@"hostBundleId"] = NSBundle.mainBundle.bundleIdentifier;
        records[@"moduleId"] = moduleID;
        NSString *path = [directory stringByAppendingPathComponent:manifest[@"entryDylib"]];
        void *image = dlopen(path.fileSystemRepresentation, RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "dlopen error: %s\n", dlerror());
        CHECK(image);
        const ew_module_manifest_v1_t *(*descriptor)(void) = dlsym(image, "ew_module_descriptor_v1");
        int (*initialize)(const ew_host_context_v1_t *) = dlsym(image, "ew_module_init_v1");
        int (*unload)(void) = dlsym(image, "ew_module_unload_v1");
        int (*probe)(const char *, char *, size_t) = dlsym(image, "ew_module_probe_v1");
        enable = dlsym(image, "ew_module_enable_v1");
        disable = dlsym(image, "ew_module_disable_v1");
        configure = dlsym(image, "ew_module_configure_v1");
        status = dlsym(image, "ew_module_status_v1");
        CHECK(descriptor && initialize && unload && probe && enable && disable && configure && status);
        CHECK(!strcmp(descriptor()->module_id, moduleID.UTF8String));
        CHECK(!strcmp(descriptor()->target_bundle_id, [manifest[@"targets"][0][@"bundleId"] UTF8String]));
        char buf[4096];
        CHECK(probe("hosts-fixture", buf, sizeof(buf)) == EW_OK);
        NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)] options:0 error:NULL];
        CHECK([identity[@"challenge"] isEqual:@"hosts-fixture"] && [identity[@"modulePid"] intValue] == getpid());
        records[@"architecture"] = identity[@"architecture"];
        ew_host_context_v1_t ctx = {1, sizeof(ctx), getpid(), getuid(), "com.example.wrong-target",
            NSBundle.mainBundle.executablePath.UTF8String, descriptor()->capabilities};
        CHECK(initialize(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.target_bundle_id = HOST;
        ctx.granted_capabilities = EW_CAP_OBSERVE;
        CHECK(initialize(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.granted_capabilities = descriptor()->capabilities;
        CHECK(initialize(&ctx) == EW_OK);
        CHECK(initialize(&ctx) == EW_ERR_ALREADY_INITIALIZED);
        if ([scenario isEqual:@"TerminalCopyOnSelect"]) terminalScenario();
        else if ([scenario isEqual:@"PreviewNoSidebar"]) previewScenario();
        else if ([scenario isEqual:@"FinderSidebar"]) finderScenario();
        else return 2;
        CHECK(unload() == EW_OK);
        CHECK(dlclose(image) == 0);
        CHECK(!dlopen(path.fileSystemRepresentation, RTLD_NOW | RTLD_NOLOAD));
        records[@"unmapped"] = @YES;
        NSData *json = [NSJSONSerialization dataWithJSONObject:records options:0 error:NULL];
        fwrite(json.bytes, 1, json.length, stdout);
        puts("");
    }
    return 0;
}
