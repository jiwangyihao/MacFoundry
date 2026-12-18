# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Portable PDFExcerpt contracts and a nonactivating, isolated PDFKit host."""
from pathlib import Path
import platform
import plistlib
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Runtime"), str(ROOT / "Tests")]
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config
from test_sdk_v1_hooks import _can_execute_arm64e

MODULE = ROOT / "Modules/PDFExcerpt"
HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {
    "format": "markdown",
    "includePageNumber": True,
    "includeSourcePath": True,
    "menuTitle": "Copy PDF Excerpt",
}


class PDFExcerptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(MODULE / "module.json")
        cls.schema = cls.module["configSchema"]

    def test_package_and_target_allowlist(self):
        self.assertEqual(self.module["id"], "com.macfoundry.pdf-excerpt")
        self.assertEqual(self.module["entryDylib"], "libPDFExcerpt.dylib")
        self.assertEqual(self.module["license"], "MPL-2.0")
        self.assertEqual(self.module["abiVersion"], 1)
        self.assertEqual(self.module["conflictPolicy"], "allow_coexist")
        self.assertCountEqual(self.module["targets"], [{"bundleId": name, "minOsVersion": "14.0"}
                                                     for name in ("com.apple.Preview", HOST)])
        self.assertCountEqual(self.module["capabilities"], ["observe", "hook_window", "config_ipc"])

    def test_closed_schema_and_defaults(self):
        self.assertEqual(self.schema["type"], "object")
        self.assertIs(self.schema["additionalProperties"], False)
        self.assertEqual(set(self.schema["properties"]), set(DEFAULTS))
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, self.schema), DEFAULTS)
        self.assertCountEqual(self.schema["properties"]["format"]["enum"], ["markdown", "plain"])

    def test_incremental_edits_preserve_unmentioned_settings(self):
        first = validate_config({"format": "plain", "includeSourcePath": False}, self.schema)
        second = validate_config({"includePageNumber": False, "menuTitle": "摘录"}, self.schema, first)
        self.assertEqual(second, {"format": "plain", "includePageNumber": False,
                                  "includeSourcePath": False, "menuTitle": "摘录"})
        self.assertEqual(validate_config({"format": "markdown"}, self.schema, second),
                         {**second, "format": "markdown"})
        self.assertEqual(first, {**DEFAULTS, "format": "plain", "includeSourcePath": False})

    def test_format_requires_an_exact_string(self):
        for bad in ("", "text", "Markdown", "plain ", True, 0, None, [], {}):
            with self.subTest(value=bad), self.assertRaises(ManifestValidationError):
                validate_config({"format": bad}, self.schema)

    def test_inclusion_flags_require_json_booleans(self):
        for key in ("includePageNumber", "includeSourcePath"):
            for bad in (0, 1, 0.5, "true", "false", None, [], {}):
                with self.subTest(key=key, value=bad), self.assertRaises(ManifestValidationError):
                    validate_config({key: bad}, self.schema)

    def test_title_type_and_unicode_boundaries(self):
        for title in ("A", "摘" * 80, "\U00020000" * 80):
            with self.subTest(title=title):
                self.assertEqual(validate_config({"menuTitle": title}, self.schema)["menuTitle"], title)
        for bad in ("", "a" * 81, "\U00020000" * 81, 1, False, None, [], {}):
            with self.subTest(value=bad), self.assertRaises(ManifestValidationError):
                validate_config({"menuTitle": bad}, self.schema)

    def test_reject_non_objects_and_unknown_keys_atomically(self):
        previous = validate_config({"format": "plain"}, self.schema)
        for patch in (None, [], False, "plain", {"enabled": True}, {"format": "markdown", "pasteboard": "general"},
                      {"menuTitle": "New title", "includePageNumbers": True}):
            with self.subTest(patch=patch), self.assertRaises(ManifestValidationError):
                validate_config(patch, self.schema, previous)
        self.assertEqual(previous, {**DEFAULTS, "format": "plain"})

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64",
                         "requires Apple silicon AppKit and PDFKit")
    def test_offscreen_pdfkit_menu_and_unload(self):
        with tempfile.TemporaryDirectory(prefix="pdf-excerpt-") as tmp:
            root = Path(tmp)
            subprocess.run(["make", "-C", MODULE, f"OUT_DIR={root}", "all"], check=True)
            image = root / self.module["entryDylib"]
            arches = ("arm64", "arm64e")
            self.assertCountEqual(subprocess.check_output(["lipo", "-archs", image], text=True).split(), arches)
            subprocess.run(["codesign", "--verify", "--strict", "--all-architectures", image], check=True)
            source = root / "host.m"
            source.write_text(APPKIT_HOST, encoding="utf-8")
            for arch in arches:
                with self.subTest(arch=arch):
                    thin = root / f"PDFExcerpt-{arch}.dylib"
                    subprocess.run(["lipo", image, "-thin", arch, "-output", thin], check=True)
                    self.assertEqual(subprocess.check_output(["lipo", "-archs", thin], text=True).split(), [arch])
                    subprocess.run(["codesign", "--verify", "--strict", thin], check=True)
                    contents = root / f"PDFExcerptHost-{arch}.app/Contents"
                    exe = contents / "MacOS/PDFExcerptHost"
                    exe.parent.mkdir(parents=True)
                    (contents / "Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": exe.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    subprocess.run(["xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-mmacosx-version-min=14.0",
                                    "-fobjc-arc", "-fblocks", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "SDK/include",
                                    source, "-framework", "AppKit", "-framework", "PDFKit", "-framework", "CoreGraphics",
                                    "-framework", "CoreText", "-o", exe], check=True)
                    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", contents.parent], check=True)
                    subprocess.run(["codesign", "--verify", "--strict", contents.parent], check=True)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        self.skipTest("signed arm64e slice verified; host does not permit arm64e execution")
                    subprocess.run([exe, thin, arch], check=True, timeout=30)


APPKIT_HOST = r"""
#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreText/CoreText.h>
#import <PDFKit/PDFKit.h>
#import <objc/runtime.h>
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <ew_module_sdk.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); exit(1); } } while (0)
#define LOAD(fn) __typeof__(&ew_module_##fn##_v1) fn = dlsym(image, "ew_module_" #fn "_v1"); CHECK(fn)
static NSString *const defaultTitle = @"Copy PDF Excerpt";
static NSString *const selectedText = @"Second page excerpt";
static NSString *const menuID = @"com.macfoundry.pdf-excerpt.copy";

// Core Text emits selectable glyphs in the actual PDF content stream.
static PDFDocument *makeDocument(void) {
    NSMutableData *bytes = [NSMutableData data];
    CGDataConsumerRef consumer = CGDataConsumerCreateWithCFData((__bridge CFMutableDataRef)bytes);
    CHECK(consumer);
    CGRect box = CGRectMake(0, 0, 420, 560);
    NSDictionary *info = @{(__bridge NSString *)kCGPDFContextTitle:@"Research [Notes]"};
    CGContextRef pdf = CGPDFContextCreate(consumer, &box, (__bridge CFDictionaryRef)info);
    CGDataConsumerRelease(consumer);
    CHECK(pdf);
    CTFontRef font = CTFontCreateWithName(CFSTR("Helvetica"), 18, NULL);
    CHECK(font);
    NSDictionary *attributes = @{(__bridge NSString *)kCTFontAttributeName:(__bridge id)font};
    CFRelease(font);
    for (NSString *text in @[@"First page only", selectedText]) {
        CGPDFContextBeginPage(pdf, NULL);
        CGContextSetTextMatrix(pdf, CGAffineTransformIdentity);
        CGContextSetTextPosition(pdf, 36, 460);
        NSAttributedString *string = [[NSAttributedString alloc] initWithString:text attributes:attributes];
        CTLineRef line = CTLineCreateWithAttributedString((__bridge CFAttributedStringRef)string);
        CHECK(line);
        CTLineDraw(line, pdf);
        CFRelease(line);
        CGPDFContextEndPage(pdf);
    }
    CGPDFContextClose(pdf);
    CGContextRelease(pdf);
    PDFDocument *document = [[PDFDocument alloc] initWithData:bytes];
    CHECK(document.pageCount == 2 && document.allowsCopying);
    CHECK([document.documentAttributes[PDFDocumentTitleAttribute] isEqual:@"Research [Notes]"]);
    CHECK([[document pageAtIndex:0].string containsString:@"First page only"]);
    return document;
}

// CGPDFContext has no page-label option. Use a small ASCII PDF with an explicit
// decimal and Roman number tree to exercise PDFKit's real PDFPage.label values.
static PDFDocument *numberedDocument(void) {
    NSString *stream = @"BT /F 18 Tf 36 460 Td (Passage) Tj ET\n";
    NSArray *objects = @[
        @"<< /Type /Catalog /Pages 2 0 R /PageLabels << /Nums [0 << /S /D >> 1 << /S /r /St 2 >>] >> >>",
        (@"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 /MediaBox [0 0 420 560] "
          @"/Resources << /Font << /F << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> >>"),
        @"<< /Type /Page /Parent 2 0 R /Contents 5 0 R >>",
        @"<< /Type /Page /Parent 2 0 R /Contents 5 0 R >>",
        [NSString stringWithFormat:@"<< /Length %lu >>\nstream\n%@endstream", (unsigned long)stream.length, stream]
    ];
    NSMutableString *pdf = [NSMutableString stringWithString:@"%PDF-1.7\n"];
    unsigned long size = objects.count + 1;
    NSMutableString *xref = [NSMutableString stringWithFormat:@"xref\n0 %lu\n0000000000 65535 f \n", size];
    unsigned long index = 1;
    for (NSString *object in objects) {
        [xref appendFormat:@"%010lu 00000 n \n", (unsigned long)pdf.length];
        [pdf appendFormat:@"%lu 0 obj\n%@\nendobj\n", index++, object];
    }
    [pdf appendFormat:@"%@trailer\n<< /Root 1 0 R /Size %lu >>\nstartxref\n%lu\n%%%%EOF\n",
        xref, size, (unsigned long)pdf.length];
    return [[PDFDocument alloc] initWithData:[pdf dataUsingEncoding:NSASCIIStringEncoding]];
}

@interface OffscreenWindow : NSWindow
@end
@implementation OffscreenWindow
- (NSRect)constrainFrameRect:(NSRect)rect toScreen:(NSScreen *)screen { (void)screen; return rect; }
@end

static NSWindow *makeWindow(NSWindowStyleMask style) {
    NSWindow *window = [[OffscreenWindow alloc] initWithContentRect:NSMakeRect(-30000, -30000, 480, 640)
        styleMask:style backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    window.animationBehavior = NSWindowAnimationBehaviorNone;
    window.alphaValue = 0;
    if (!(style & NSWindowStyleMaskDocModalWindow)) [window orderBack:nil];
    [window setFrameOrigin:NSMakePoint(-30000, -30000)];
    for (NSScreen *screen in NSScreen.screens) CHECK(!NSIntersectsRect(window.frame, screen.frame));
    CHECK(!NSApp.isActive);
    return window;
}

static PDFView *addPDFView(NSWindow *window) {
    NSView *container = [[NSView alloc] initWithFrame:window.contentView.bounds];
    [window.contentView addSubview:container];
    PDFView *view = [[PDFView alloc] initWithFrame:container.bounds];
    [container addSubview:view];
    return view;
}

static NSDictionary *snapshot(__typeof__(&ew_module_status_v1) status) {
    char buffer[8192];
    CHECK(status(buffer, sizeof(buffer)) == EW_OK);
    CHECK(!strstr(buffer, "Second page excerpt") && !strstr(buffer, "file:"));
    NSData *data = [NSData dataWithBytes:buffer length:strlen(buffer)];
    return [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
}

static NSMenuItem *commandIn(NSMenu *menu, NSString *title, BOOL enabled) {
    [menu update];
    NSMenuItem *command = nil;
    for (NSMenuItem *item in menu.itemArray) {
        if (![item.identifier isEqual:menuID]) continue;
        CHECK(!command);
        command = item;
    }
    CHECK(command.target && [command.title isEqual:title] && command.enabled == enabled);
    CHECK(command.action == (enabled ? @selector(performClick:) : NULL));
    return command;
}

static NSString *copyFromMenu(NSMenu *menu, NSString *title, NSPasteboard *board) {
    NSMenuItem *item = commandIn(menu, title, YES);
    NSInteger before = board.changeCount;
    [menu performActionForItemAtIndex:[menu indexOfItem:item]];
    CHECK(board.changeCount != before);
    return [board stringForType:NSPasteboardTypeString];
}

static void checkRemoved(NSMenuItem *item) {
    CHECK(item && !item.menu && !item.target && !item.action);
}

static IMP displacedClick;
static void foreignClick(id receiver, SEL selector, id sender) {
    ((void (*)(id, SEL, id))displacedClick)(receiver, selector, sender);
}

static NSMenuItem *exercise(void *image, const char **argv, NSMenuItem *windowRoot, PDFView *view,
                             PDFView *otherView, NSPasteboard *board) {
    LOAD(descriptor); LOAD(probe); LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable); LOAD(unload); LOAD(status);
    CHECK(!strcmp(descriptor()->module_id, "com.macfoundry.pdf-excerpt"));
    CHECK(!strcmp(descriptor()->target_bundle_id, "com.apple.Preview"));
    char buffer[4096];
    CHECK(probe("pdf-check", buffer, sizeof(buffer)) == EW_OK);
    NSData *data = [NSData dataWithBytes:buffer length:strlen(buffer)];
    NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CHECK([identity[@"architecture"] isEqual:@(argv[2])] && [identity[@"challenge"] isEqual:@"pdf-check"]);
    CHECK([identity[@"moduleId"] isEqual:@"com.macfoundry.pdf-excerpt"]);
    CHECK(enable(NULL) == EW_ERR_NOT_INITIALIZED);
    ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(),
        NSBundle.mainBundle.bundleIdentifier.UTF8String, argv[0], EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW};
    CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
    ctx.granted_capabilities |= EW_CAP_CONFIG_IPC;
    ctx.target_bundle_id = "com.apple.TextEdit";
    CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
    ctx.target_bundle_id = "com.apple.Preview";
    CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
    ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
    --ctx.abi_version;
    CHECK(init(&ctx) == EW_ERR_ABI_MISMATCH);
    ++ctx.abi_version;
    CHECK(init(&ctx) == EW_OK && init(&ctx) == EW_ERR_ALREADY_INITIALIZED);
    CHECK(status(buffer, 1) == EW_ERR_BUFFER_TOO_SMALL);
    CHECK(configure(NULL) == EW_ERR_INVALID_ARG && enable("{\"format\":\"html\"}") == EW_ERR_INVALID_ARG);
    NSDictionary *defaults = @{@"format":@"markdown", @"includePageNumber":@YES,
                               @"includeSourcePath":@YES, @"menuTitle":defaultTitle};
    CHECK([snapshot(status)[@"configuration"] isEqual:defaults]);
    NSMenu *menu = windowRoot.submenu;
    NSButton *hostTarget = [NSButton new];
    NSMenuItem *collision = [menu addItemWithTitle:defaultTitle action:@selector(performClick:) keyEquivalent:@""];
    collision.target = hostTarget;
    Method click = class_getInstanceMethod(NSButton.class, @selector(performClick:));
    Method setter = class_getInstanceMethod(object_getClass(NSApp), @selector(setWindowsMenu:));
    IMP originalClick = method_getImplementation(click), originalSetter = method_getImplementation(setter);
    CHECK(enable("") == EW_OK && enable(NULL) == EW_ERR_ALREADY_ENABLED);
    CHECK([snapshot(status)[@"configuration"] isEqual:defaults]);
    CHECK([menu itemWithTitle:defaultTitle] == collision && collision.target == hostTarget);
    CHECK([snapshot(status)[@"metrics"][@"menuItemInstalled"] isEqual:@NO]);
    [menu removeItem:collision];
    NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
    // Drive document focus without ever activating the fixture application.
    [center postNotificationName:NSWindowDidBecomeMainNotification object:view.window];
    [center postNotificationName:NSWindowDidBecomeKeyNotification object:view.window];
    NSMenuItem *item = commandIn(menu, defaultTitle, NO);
    CHECK([snapshot(status)[@"metrics"][@"lastExcerptPage"] isEqual:@0]);
    CHECK([snapshot(status)[@"metrics"][@"lastExcerptLength"] isEqual:@0]);
    CHECK([[board stringForType:NSPasteboardTypeString] isEqual:@"untouched"]);

    PDFPage *page = [view.document pageAtIndex:1];
    NSRange range = [page.string rangeOfString:selectedText];
    CHECK(range.location != NSNotFound);
    PDFSelection *selection = [page selectionForRange:range];
    CHECK([selection.string isEqual:selectedText] && selection.pages.firstObject == page);
    [view setCurrentSelection:selection animate:NO];
    CHECK([view.currentSelection.string isEqual:selectedText]);
    NSString *url = @"file:///tmp/PDF%20%3E%20Excerpt.pdf";
    NSString *markdown = [NSString stringWithFormat:@"> Second page excerpt\n\n— [Research \\[Notes\\]](<%@>), p. 2", url];
    CHECK([copyFromMenu(menu, defaultTitle, board) isEqual:markdown]);
    NSDictionary *metrics = snapshot(status)[@"metrics"];
    CHECK([metrics[@"lastExcerptPage"] isEqual:@2] && [metrics[@"lastExcerptLength"] isEqual:@(selectedText.length)]);
    CHECK([metrics[@"menuItemInstalled"] isEqual:@YES]);

    // An empty key PDF suppresses the main document, even for a delayed action.
    NSInteger before = board.changeCount;
    [center postNotificationName:NSWindowDidBecomeKeyNotification object:otherView.window];
    CHECK(commandIn(menu, defaultTitle, NO) == item);
    [(NSButton *)item.target performClick:item];
    CHECK(board.changeCount == before);
    [center postNotificationName:NSWindowDidResignKeyNotification object:otherView.window];
    CHECK(commandIn(menu, defaultTitle, YES) == item);
    NSRange space = [page.string rangeOfString:@" "];
    CHECK(space.location != NSNotFound);
    [view setCurrentSelection:[page selectionForRange:space] animate:NO];
    CHECK([view.currentSelection.string isEqual:@" "] && commandIn(menu, defaultTitle, NO) == item);
    [(NSButton *)item.target performClick:item];
    CHECK(board.changeCount == before && [snapshot(status)[@"metrics"] isEqual:metrics]);
    [view setCurrentSelection:selection animate:NO];
    [view clearSelection];
    CHECK(commandIn(menu, defaultTitle, NO) == item && board.changeCount == before);
    CHECK([snapshot(status)[@"metrics"] isEqual:metrics]);
    [view setCurrentSelection:selection animate:NO];

    // An empty PDF inside a modal window or sheet must not shadow the main PDF.
    NSWindow *modal = makeWindow(NSWindowStyleMaskTitled | NSWindowStyleMaskDocModalWindow);
    addPDFView(modal);
    CHECK(modal.styleMask & NSWindowStyleMaskDocModalWindow);
    [center postNotificationName:NSWindowDidBecomeKeyNotification object:modal];
    CHECK(commandIn(menu, defaultTitle, YES) == item);
    [view.window beginSheet:modal completionHandler:nil];
    CHECK(modal.sheetParent == view.window);
    [center postNotificationName:NSWindowDidBecomeKeyNotification object:modal];
    CHECK(commandIn(menu, defaultTitle, YES) == item);
    [view.window endSheet:modal];
    [modal close];
    [center postNotificationName:NSWindowDidBecomeKeyNotification object:view.window];

    for (NSString *bad in @[@"", @"{", @"[]", @"null", @"{\"format\":true}", @"{\"format\":\"PLAIN\"}",
            @"{\"menuTitle\":\"\"}", @"{\"menuTitle\":4}", @"{\"includeSourcePath\":1}",
            @"{\"includePageNumber\":0}", @"{\"includeSourcePath\":null}", @"{\"includePageNumber\":\"true\"}",
            @"{\"menuTitle\":\"Bad edit\",\"unknown\":true}", @"{\"format\":\"plain\",\"includeSourcePath\":{}}"] ) {
        CHECK(configure(bad.UTF8String) == EW_ERR_INVALID_ARG);
    }
    CHECK([snapshot(status)[@"configuration"] isEqual:defaults] && commandIn(menu, defaultTitle, YES) == item);
    NSString *limit = [@"" stringByPaddingToLength:160 withString:@"\U00020000" startingAtIndex:0];
    NSString *json = [NSString stringWithFormat:@"{\"menuTitle\":\"%@\"}", limit];
    CHECK(configure(json.UTF8String) == EW_OK);
    json = [NSString stringWithFormat:@"{\"menuTitle\":\"%@Z\"}", limit];
    CHECK(configure(json.UTF8String) == EW_ERR_INVALID_ARG && commandIn(menu, limit, YES) == item);
    CHECK(configure("{\"menuTitle\":\"Quote Page\",\"format\":\"plain\"}") == EW_OK);
    NSString *title = @"Quote Page";
    CHECK(commandIn(menu, title, YES) == item && ![menu itemWithTitle:defaultTitle]);
    NSString *plain = @"Second page excerpt\n\n— Research [Notes], p. 2";
    NSString *withURL = [plain stringByAppendingFormat:@"\n%@", url];
    CHECK([copyFromMenu(menu, title, board) isEqual:withURL]);
    CHECK(configure("{\"includeSourcePath\":false}") == EW_OK);
    CHECK([copyFromMenu(menu, title, board) isEqual:plain]);
    [center postNotificationName:NSWindowDidBecomeKeyNotification object:otherView.window];
    NSArray *labels = @[@"1", @"ii"];
    NSArray *citations = @[@"Passage\n\n— Numbered, p. 1", @"Passage\n\n— Numbered, p. 2 (label: ii)"];
    for (NSUInteger i = 0; i < labels.count; ++i) {
        PDFPage *numbered = [otherView.document pageAtIndex:i];
        CHECK([numbered.label isEqual:labels[i]]);
        NSRange passage = [numbered.string rangeOfString:@"Passage"];
        CHECK(passage.location != NSNotFound);
        [otherView setCurrentSelection:[numbered selectionForRange:passage] animate:NO];
        CHECK([copyFromMenu(menu, title, board) isEqual:citations[i]]);
    }
    [center postNotificationName:NSWindowDidBecomeKeyNotification object:view.window];
    CHECK(configure("{\"includePageNumber\":false}") == EW_OK);
    CHECK([copyFromMenu(menu, title, board) isEqual:@"Second page excerpt\n\n— Research [Notes]"]);
    CHECK([snapshot(status)[@"metrics"] isEqual:metrics]);

    NSMenu *replacement = [[NSMenu alloc] initWithTitle:@"Window"];
    collision.title = @"Host only";
    collision.identifier = item.identifier;
    [replacement addItem:collision];
    windowRoot.submenu = replacement;
    NSApp.windowsMenu = replacement;
    checkRemoved(item);
    CHECK(![replacement itemWithTitle:title] && collision.target == hostTarget);
    [replacement removeItem:collision];
    item = commandIn(replacement, title, YES);
    CHECK(disable() == EW_OK);
    checkRemoved(item);
    CHECK(![replacement itemWithTitle:title] && [snapshot(status)[@"state"] isEqual:@"disabled"]);
    CHECK([snapshot(status)[@"activeHooks"] isEqual:@0] && method_getImplementation(click) == originalClick);
    CHECK(method_getImplementation(setter) == originalSetter);

    CHECK(enable("") == EW_OK);
    [center postNotificationName:NSWindowDidBecomeKeyNotification object:view.window];
    item = commandIn(replacement, title, YES);
    displacedClick = method_setImplementation(click, (IMP)foreignClick);
    CHECK(unload() == EW_ERR_RUNTIME && method_getImplementation(click) == (IMP)foreignClick);
    checkRemoved(item);
    NSDictionary *blocked = snapshot(status);
    CHECK([blocked[@"state"] isEqual:@"error"] && [blocked[@"activeHooks"] unsignedIntegerValue] > 0);
    CHECK([blocked[@"metrics"][@"menuItemInstalled"] isEqual:@NO]);
    [center postNotificationName:NSWindowDidBecomeKeyNotification object:view.window];
    [replacement addItem:collision];
    [replacement removeItem:collision];
    CHECK(![replacement itemWithTitle:title] && enable(NULL) == EW_ERR_RUNTIME);
    CHECK(method_setImplementation(click, displacedClick) == (IMP)foreignClick);
    CHECK(unload() == EW_OK && method_getImplementation(click) == originalClick);
    CHECK(method_getImplementation(setter) == originalSetter);

    // Also unload directly with a live selection and a retained menu item.
    CHECK(init(&ctx) == EW_OK && enable(NULL) == EW_OK);
    [center postNotificationName:NSWindowDidBecomeMainNotification object:view.window];
    item = commandIn(replacement, defaultTitle, YES);
    CHECK([copyFromMenu(replacement, defaultTitle, board) isEqual:markdown]);
    CHECK(unload() == EW_OK);
    checkRemoved(item);
    CHECK([snapshot(status)[@"state"] isEqual:@"uninitialized"] && [snapshot(status)[@"activeHooks"] isEqual:@0]);
    CHECK(method_getImplementation(click) == originalClick && method_getImplementation(setter) == originalSetter);
    return item;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 3);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        CHECK([NSBundle.mainBundle.bundleIdentifier isEqual:@"com.macfoundry.ecosystem.batch2-fixture"]);
        NSMenu *root = [[NSMenu alloc] initWithTitle:@"PDFExcerptHost"];
        [root addItemWithTitle:@"Host" action:NULL keyEquivalent:@""].submenu = [[NSMenu alloc] initWithTitle:@"Host"];
        NSMenuItem *windowRoot = [root addItemWithTitle:@"Window" action:NULL keyEquivalent:@""];
        windowRoot.submenu = [[NSMenu alloc] initWithTitle:@"Window"];
        NSApp.mainMenu = root;
        NSApp.windowsMenu = windowRoot.submenu;
        NSWindow *window = makeWindow(NSWindowStyleMaskTitled);
        NSWindow *otherWindow = makeWindow(NSWindowStyleMaskTitled);
        window.title = @"Window title";
        window.representedURL = [NSURL fileURLWithPath:@"/tmp/PDF > Excerpt.pdf"];
        PDFView *view = addPDFView(window);
        view.document = makeDocument();
        PDFView *otherView = addPDFView(otherWindow);
        otherView.document = numberedDocument();
        otherWindow.title = @"Numbered";
        NSPasteboard *board = [NSPasteboard pasteboardWithUniqueName];
        CHECK(board && ![board.name isEqual:NSPasteboardNameGeneral]);
        [board clearContents];
        CHECK([board setString:@"untouched" forType:NSPasteboardTypeString]);
        const void *key = sel_registerName("com.macfoundry.pdf-excerpt.pasteboard");
        objc_setAssociatedObject(NSApp, key, board, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        void *image = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!image) fprintf(stderr, "%s\n", dlerror());
        CHECK(image);
        NSMenuItem *retained;
        @autoreleasepool { retained = exercise(image, argv, windowRoot, view, otherView, board); }
        NSInteger before = board.changeCount;
        CHECK(dlclose(image) == 0);
        CHECK(!dlopen(argv[1], RTLD_NOLOAD | RTLD_NOW));
        checkRemoved(retained);
        CHECK([retained.title isEqual:defaultTitle] && [retained.identifier isEqual:menuID]);
        [view clearSelection];
        [NSNotificationCenter.defaultCenter postNotificationName:NSWindowDidBecomeKeyNotification object:window];
        [NSApp.windowsMenu addItemWithTitle:@"Host action" action:NULL keyEquivalent:@""];
        CHECK(![NSApp.windowsMenu itemWithTitle:defaultTitle] && board.changeCount == before && !NSApp.isActive);
        objc_setAssociatedObject(NSApp, key, nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        [board releaseGlobally];
        [otherWindow close];
        [window close];
        printf("%s: PDFKit page 2, isolated Markdown/plain copy, menu cleanup; stillResident=false\n", argv[2]);
    }
    return 0;
}
"""


if __name__ == "__main__":
    unittest.main()
