/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#import <PDFKit/PDFKit.h>
#include <dlfcn.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>
#include <ew_module_sdk.h>
#include "../NoShadows/CooperativeHooks.h"

#define MODULE_ID "com.macfoundry.pdf-excerpt"
#define TARGET_ID "com.apple.Preview"
#define FIXTURE_ID "com.macfoundry.ecosystem.batch2-fixture"
#define MENU_ID MODULE_ID ".copy"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", TARGET_ID,
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC, "Copy PDF selections with page and source")

static NSDictionary *configuration;
static BOOL enabled, busy;
static NSUInteger lastExcerptPage, lastExcerptLength;
static __weak NSWindow *keyDocument, *mainDocument;
static NSMenuItem *command;
static NSButton *router;
static NSMutableArray *observers;
static IMP originalClick, originalWindowsMenu;

static int onMain(int (^work)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return work(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = work(); } });
    return result;
}

static PDFView *findPDFView(NSView *root) {
    if (root.hidden) return nil;
    if ([root isKindOfClass:PDFView.class]) return (PDFView *)root;
    PDFView *first = nil;
    for (NSView *child in root.subviews) {
        PDFView *view = findPDFView(child);
        if (view.currentSelection.pages.count) return view;
        if (!first) first = view;
    }
    return first;
}

static PDFView *documentView(NSWindow *window) {
    if (!window || window.isSheet || window.sheetParent || (window.styleMask & NSWindowStyleMaskDocModalWindow) ||
        [window isKindOfClass:NSPanel.class]) return nil;
    NSResponder *responder = window.firstResponder;
    if ([responder isKindOfClass:NSView.class] && ![(NSView *)responder isHiddenOrHasHiddenAncestor]) {
        for (NSView *view = (NSView *)responder; view; view = view.superview) {
            if ([view isKindOfClass:PDFView.class]) return (PDFView *)view;
        }
    }
    return findPDFView(window.contentView);
}

static PDFView *activeView(void) {
    // An empty selection in the key PDF must not expose a background selection.
    PDFView *view = documentView(keyDocument);
    return view || keyDocument == mainDocument ? view : documentView(mainDocument);
}

static NSString *selectionText(PDFView *view, PDFPage **firstPage, NSUInteger *pageNumber) {
    PDFDocument *document = view.document;
    PDFSelection *selection = view.currentSelection;
    PDFPage *page = selection.pages.firstObject;
    if (!page || page.document != document || !document.allowsCopying) return nil;
    NSUInteger index = [document indexForPage:page];
    if (index >= document.pageCount) return nil;
    NSString *text = selection.string;
    if (!text.length) return nil;
    NSCharacterSet *content = NSCharacterSet.whitespaceAndNewlineCharacterSet.invertedSet;
    if ([text rangeOfCharacterFromSet:content].location == NSNotFound) return nil;
    if (firstPage) *firstPage = page;
    if (pageNumber) *pageNumber = index + 1;
    return text;
}

static NSString *markdownTitle(NSString *title) {
    title = [title stringByReplacingOccurrencesOfString:@"\\" withString:@"\\\\"];
    title = [title stringByReplacingOccurrencesOfString:@"[" withString:@"\\["];
    return [title stringByReplacingOccurrencesOfString:@"]" withString:@"\\]"];
}

static NSString *formatExcerpt(PDFView *view, NSString *text, PDFPage *page, NSUInteger number) {
    PDFDocument *document = view.document;
    NSURL *source = view.window.representedURL ?: document.documentURL;
    NSString *title = document.documentAttributes[PDFDocumentTitleAttribute];
    if (![title isKindOfClass:NSString.class] || !title.length) title = view.window.title;
    if (!title.length) title = source.lastPathComponent ?: @"PDF";
    NSString *url = [configuration[@"includeSourcePath"] boolValue] ? source.absoluteString : nil;
    BOOL markdown = [configuration[@"format"] isEqual:@"markdown"];
    NSMutableString *result = [NSMutableString string];
    if (markdown) {
        text = [text stringByReplacingOccurrencesOfString:@"\r\n" withString:@"\n"];
        text = [text stringByReplacingOccurrencesOfString:@"\r" withString:@"\n"];
        [result appendFormat:@"> %@\n\n— ", [text stringByReplacingOccurrencesOfString:@"\n" withString:@"\n> "]];
        title = markdownTitle(title);
        if (url.length) {
            url = [url stringByReplacingOccurrencesOfString:@">" withString:@"%3E"];
            [result appendFormat:@"[%@](<%@>)", title, url];
        } else [result appendString:title];
    } else {
        [result appendFormat:@"%@\n\n— %@", text, title];
    }
    if ([configuration[@"includePageNumber"] boolValue]) {
        NSString *pageIndex = [NSString stringWithFormat:@"%lu", (unsigned long)number];
        [result appendFormat:@", p. %@", pageIndex];
        NSString *label = page.label;
        if (label.length && ![label isEqualToString:pageIndex]) [result appendFormat:@" (label: %@)", label];
    }
    if (!markdown && url.length) [result appendFormat:@"\n%@", url];
    return result;
}

static NSPasteboard *destination(void) {
    if ([NSBundle.mainBundle.bundleIdentifier isEqualToString:@TARGET_ID]) return NSPasteboard.generalPasteboard;
    // The fixture owns its unique board. Missing injection never falls back to the user's board.
    NSPasteboard *board = objc_getAssociatedObject(NSApp, sel_registerName(MODULE_ID ".pasteboard"));
    if (![board isKindOfClass:NSPasteboard.class] || [board.name isEqualToString:NSPasteboardNameGeneral]) return nil;
    return board;
}

static void copyExcerpt(void) {
    PDFView *view = activeView();
    PDFPage *page = nil;
    NSUInteger number = 0;
    NSString *text = selectionText(view, &page, &number);
    if (!text) return;
    NSPasteboard *board = destination();
    if (!board) return;
    NSString *excerpt = formatExcerpt(view, text, page, number);
    if ([board.name isEqualToString:NSPasteboardNameGeneral]) [board clearContents];
    else [board prepareForNewContentsWithOptions:NSPasteboardContentsCurrentHostOnly];
    if ([board setString:excerpt forType:NSPasteboardTypeString]) {
        lastExcerptPage = number;
        lastExcerptLength = text.length;
    }
}

static void removeCommand(void) {
    command.action = NULL;
    command.target = nil;
    [command.menu removeItem:command];
    command = nil;
}

static void syncMenu(void) {
    if (!enabled || busy) return;
    busy = YES;
    NSMenu *menu = NSApp.windowsMenu;
    NSString *title = configuration[@"menuTitle"];
    for (NSMenuItem *item in menu.itemArray) {
        if (item != command && ([item.identifier isEqualToString:@MENU_ID] || [item.title isEqualToString:title])) {
            menu = nil; // Host commands always win, even after a live rename.
            break;
        }
    }
    if (command && (!menu || command.menu != menu)) removeCommand();
    if (menu && !command) {
        // AppKit may cache all three strings after the bundle is unmapped.
        command = [[NSMenuItem alloc] initWithTitle:title action:NULL keyEquivalent:[NSString stringWithUTF8String:""]];
        command.identifier = [NSString stringWithUTF8String:MENU_ID];
        command.target = router;
        [menu addItem:command];
    }
    if (command) {
        if (![command.title isEqualToString:title]) command.title = title;
        BOOL available = selectionText(activeView(), NULL, NULL) != nil;
        // Automatic validation would re-enable a target responding to performClick:.
        SEL action = available ? @selector(performClick:) : NULL;
        if (command.action != action) command.action = action;
        if (command.enabled != available) command.enabled = available;
    }
    busy = NO;
}

static void performClick(id receiver, SEL selector, id sender) {
    if (!pthread_main_np() || receiver != router) {
        ((void (*)(id, SEL, id))originalClick)(receiver, selector, sender);
        return;
    }
    if (!enabled || busy || sender != command || !command.menu) return;
    busy = YES;
    @autoreleasepool { copyExcerpt(); }
    busy = NO;
}

static void setWindowsMenu(NSApplication *app, SEL selector, NSMenu *menu) {
    ((void (*)(NSApplication *, SEL, NSMenu *))originalWindowsMenu)(app, selector, menu);
    if (pthread_main_np() && app == NSApp) syncMenu();
}

static void observed(NSNotification *note) {
    if (!pthread_main_np() || !enabled || busy) return;
    NSString *name = note.name;
    if ([note.object isKindOfClass:NSWindow.class]) {
        NSWindow *window = note.object;
        BOOL closed = [name isEqualToString:NSWindowWillCloseNotification];
        if ([name isEqualToString:NSWindowDidBecomeKeyNotification]) keyDocument = window;
        if ([name isEqualToString:NSWindowDidBecomeMainNotification]) mainDocument = window;
        if (keyDocument == window && (closed || [name isEqualToString:NSWindowDidResignKeyNotification])) keyDocument = nil;
        if (mainDocument == window && (closed || [name isEqualToString:NSWindowDidResignMainNotification])) mainDocument = nil;
    } else if ([note.object isKindOfClass:NSMenu.class] && note.object != NSApp.windowsMenu &&
               ![name isEqualToString:NSMenuDidBeginTrackingNotification]) {
        return;
    }
    syncMenu();
}

static int hookOwner(Class cls, SEL selector, IMP replacement, IMP *previous) {
    Method method = class_getInstanceMethod(cls, selector);
    if (!method) return EW_ERR_NOT_SUPPORTED;
    while (class_getSuperclass(cls) && class_getInstanceMethod(class_getSuperclass(cls), selector) == method)
        cls = class_getSuperclass(cls);
    return hookClass(cls, selector, replacement, previous);
}

static int stopModule(void) {
    if (busy) return EW_ERR_RUNTIME;
    busy = YES;
    enabled = NO;
    for (id token in observers) [NSNotificationCenter.defaultCenter removeObserver:token];
    observers = nil;
    removeCommand();
    router = nil;
    keyDocument = nil;
    mainDocument = nil;
    // A foreign replacement can keep the image resident, never the menu or observers.
    int rc = canRevertHooks();
    if (rc == EW_OK) revertHooks();
    busy = NO;
    return rc;
}

static int installModule(void) {
    int rc = hookOwner(NSButton.class, @selector(performClick:), (IMP)performClick, &originalClick);
    if (!rc) rc = hookOwner(object_getClass(NSApp), @selector(setWindowsMenu:), (IMP)setWindowsMenu, &originalWindowsMenu);
    if (rc != EW_OK) {
        int rollback = stopModule();
        return rollback == EW_OK ? rc : rollback;
    }
    router = [NSButton new];
    keyDocument = NSApp.keyWindow;
    mainDocument = NSApp.mainWindow;
    observers = [NSMutableArray array];
    NSNotificationCenter *center = NSNotificationCenter.defaultCenter;
    for (NSString *name in @[NSWindowDidBecomeKeyNotification, NSWindowDidResignKeyNotification,
            NSWindowDidBecomeMainNotification, NSWindowDidResignMainNotification, NSWindowWillCloseNotification,
            PDFViewSelectionChangedNotification, PDFViewDocumentChangedNotification, NSMenuDidBeginTrackingNotification,
            NSMenuDidAddItemNotification, NSMenuDidRemoveItemNotification, NSMenuDidChangeItemNotification]) {
        [observers addObject:[center addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *note) {
            observed(note);
        }]];
    }
    enabled = YES;
    return EW_OK;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_uid != getuid() || ctx->host_pid != getpid()) return EW_ERR_INVALID_ARG;
    if (strcmp(target, TARGET_ID) && strcmp(target, FIXTURE_ID)) return EW_ERR_CAPABILITY_DENIED;
    uint64_t caps = ew_module_descriptor_v1()->capabilities;
    if ((ctx->granted_capabilities & caps) != caps) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        configuration = @{@"format":@"markdown", @"includePageNumber":@YES, @"includeSourcePath":@YES,
                          @"menuTitle":[NSString stringWithUTF8String:"Copy PDF Excerpt"]};
        return EW_OK;
    });
}

static BOOL validSetting(NSString *key, id value) {
    if ([key isEqualToString:@"includePageNumber"] || [key isEqualToString:@"includeSourcePath"])
        return CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID();
    if (![value isKindOfClass:NSString.class]) return NO;
    if ([key isEqualToString:@"format"]) return [value isEqual:@"markdown"] || [value isEqual:@"plain"];
    if (![key isEqualToString:@"menuTitle"]) return NO;
    // Match the manifest validator's Unicode code point count, not UTF-16 units.
    NSUInteger length = [value lengthOfBytesUsingEncoding:NSUTF32LittleEndianStringEncoding] / sizeof(uint32_t);
    return length >= 1 && length <= 80;
}

static int configure(const char *json, BOOL activating) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (busy || (!enabled && hookCount) || canRevertHooks() != EW_OK) return EW_ERR_RUNTIME;
    if (activating && enabled) return EW_ERR_ALREADY_ENABLED;
    NSDictionary *next = configuration;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![patch isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in patch) if (!validSetting(key, patch[key])) return EW_ERR_INVALID_ARG;
        NSMutableDictionary *merged = [configuration mutableCopy];
        [merged addEntriesFromDictionary:patch];
        next = merged;
    } else if (!activating) return EW_ERR_INVALID_ARG;
    if (activating) {
        int rc = installModule();
        if (rc != EW_OK) return rc;
    }
    configuration = next;
    syncMenu();
    return EW_OK;
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return configure(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stopModule(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stopModule();
        if (rc == EW_OK) {
            configuration = nil;
            lastExcerptPage = lastExcerptLength = 0;
        }
        return rc;
    });
}
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

static int writeJSON(NSDictionary *object, char *out, size_t cap) {
    if (!out || !cap) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:object options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = 0;
    return EW_OK;
}

int ew_module_status_v1(char *out, size_t cap) {
    return onMain(^int{
        BOOL blocked = !enabled && hookCount != 0;
        NSString *state = !configuration ? @"uninitialized" : blocked ? @"error" : enabled ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"activeHooks":@(hookCount),
            @"lastError":@(blocked ? EW_ERR_RUNTIME : EW_OK), @"faultCount":@0,
            @"metrics":@{@"menuItemInstalled":@(command.menu != nil), @"lastExcerptPage":@(lastExcerptPage),
                         @"lastExcerptLength":@(lastExcerptLength)}}, out, cap);
    });
}

int ew_module_probe_v1(const char *challenge, char *out, size_t cap) {
    @autoreleasepool {
        if (!challenge || !*challenge) return EW_ERR_INVALID_ARG;
        NSString *nonce = [NSString stringWithUTF8String:challenge];
        if (!nonce) return EW_ERR_INVALID_ARG;
        Dl_info info;
        if (!dladdr((void *)&ew_module_probe_v1, &info)) return EW_ERR_RUNTIME;
#if defined(__arm64e__)
        NSString *arch = @"arm64e";
#else
        NSString *arch = @"arm64";
#endif
        return writeJSON(@{@"protocolVersion":@1, @"sdkAbiVersion":@EW_MODULE_SDK_ABI_VERSION, @"moduleId":@MODULE_ID,
            @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"architecture":arch, @"challenge":nonce,
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]}, out, cap);
    }
}
