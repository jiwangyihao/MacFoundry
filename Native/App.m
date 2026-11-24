#import "EmbeddedAction.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static NSTextField *label(NSView *view, NSRect frame, NSString *text, NSFont *font, NSColor *color) {
    NSTextField *field = [NSTextField labelWithString:text];
    field.frame = frame;
    field.font = font;
    field.textColor = color;
    [view addSubview:field];
    return field;
}

// Paint the window material's base color when the view is captured without its window.
@interface EWContentView : NSView
@end
@implementation EWContentView
- (void)drawRect:(NSRect)dirtyRect {
    [NSColor.windowBackgroundColor setFill];
    NSRectFill(dirtyRect);
}
@end

@interface EWApp : NSObject <NSApplicationDelegate>
@property BOOL smoke;
@property NSUInteger optInMask;
@property(copy) NSString *snapshot;
@end

@implementation EWApp {
    NSWindow *_window;
    EWEmbeddedAction *_extensions[EWModuleCount];
    NSButton *_enable[EWModuleCount], *_toggles[EWModuleCount];
    NSTextField *_status[EWModuleCount], *_readout;
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    NSMenu *bar = [NSMenu new];
    NSMenuItem *appItem = [NSMenuItem new];
    [bar addItem:appItem];
    NSMenu *appMenu = [[NSMenu alloc] initWithTitle:@"Extension Workbench"];
    [appMenu addItemWithTitle:@"Quit Extension Workbench" action:@selector(terminate:) keyEquivalent:@"q"];
    appItem.submenu = appMenu;
    NSApp.mainMenu = bar;

    _window = [[NSWindow alloc] initWithContentRect:NSMakeRect(0, 0, 620, 394)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable
        backing:NSBackingStoreBuffered defer:NO];
    _window.releasedWhenClosed = NO;
    _window.title = @"Extension Workbench";
    [_window center];
    NSView *view = [[EWContentView alloc] initWithFrame:_window.contentView.bounds];
    _window.contentView = view;
    label(view, NSMakeRect(28, 352, 550, 19), @"EXTENSION WORKBENCH   /   NATIVE EXAMPLES",
          [NSFont systemFontOfSize:11 weight:NSFontWeightSemibold], NSColor.secondaryLabelColor);
    label(view, NSMakeRect(26, 303, 550, 43), @"Window actions",
          [NSFont systemFontOfSize:32 weight:NSFontWeightSemibold], NSColor.labelColor);
    label(view, NSMakeRect(28, 272, 565, 23), @"Enable an embedded module, then try its action on this window.",
          [NSFont systemFontOfSize:15], NSColor.secondaryLabelColor);

    NSArray *titles = @[@"Window Float", @"Window Title"];
    NSArray *actions = @[@"Keep this window above ordinary windows", @"Hide this window’s title"];
    for (EWExampleModule i = 0; i < EWModuleCount; ++i) {
        CGFloat y = 168 - 102 * i;
        _extensions[i] = [[EWEmbeddedAction alloc] initWithModule:i];
        label(view, NSMakeRect(28, y + 49, 390, 25), titles[i],
              [NSFont systemFontOfSize:18 weight:NSFontWeightSemibold], NSColor.labelColor);
        _enable[i] = [NSButton buttonWithTitle:@"Enable module" target:self action:@selector(enableExtension:)];
        _enable[i].tag = i;
        _enable[i].frame = NSMakeRect(451, y + 39, 141, 36);
        [view addSubview:_enable[i]];
        _toggles[i] = [NSButton checkboxWithTitle:actions[i] target:self action:@selector(toggleAction:)];
        _toggles[i].tag = i;
        _toggles[i].frame = NSMakeRect(28, y + 20, 555, 27);
        _toggles[i].enabled = NO;
        [view addSubview:_toggles[i]];
        _status[i] = label(view, NSMakeRect(28, y, 565, 20), @"", [NSFont systemFontOfSize:13], NSColor.secondaryLabelColor);
        [_extensions[i] admitEnabled:NO hostAPI:EW_WINDOW_ACTION_API targetID:NSBundle.mainBundle.bundleIdentifier];
    }
    _readout = label(view, NSMakeRect(28, 19, 565, 23), @"", [NSFont monospacedSystemFontOfSize:12 weight:NSFontWeightRegular], NSColor.labelColor);
    [self refresh];
    if (self.smoke) {
        [_window orderFront:nil];
        [_window displayIfNeeded];
        dispatch_async(dispatch_get_main_queue(), ^{ exit([self runSmoke] ? EXIT_SUCCESS : EXIT_FAILURE); });
    } else {
        for (EWExampleModule i = 0; i < EWModuleCount; ++i)
            if (self.optInMask & (1u << i)) [_enable[i] performClick:nil];
        [_window makeKeyAndOrderFront:nil];
        [NSApp activate];
    }
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender { return YES; }

- (void)enableExtension:(NSButton *)sender {
    NSInteger i = sender.tag;
    EWAdmission state = [_extensions[i] admitEnabled:YES hostAPI:EW_WINDOW_ACTION_API targetID:NSBundle.mainBundle.bundleIdentifier];
    _toggles[i].enabled = state == EWSupported;
    sender.enabled = state != EWSupported;
    [self refresh];
}

- (void)toggleAction:(NSButton *)sender {
    [_extensions[sender.tag].action setActive:(sender.state == NSControlStateValueOn) forWorkbenchWindow:_window];
    [self refresh];
}

- (void)refresh {
    for (EWExampleModule i = 0; i < EWModuleCount; ++i) _status[i].stringValue = _extensions[i].status;
    _readout.stringValue = [NSString stringWithFormat:@"NSWindow.level: %ld     titleVisibility: %@",
                            (long)_window.level, _window.titleVisibility == NSWindowTitleHidden ? @"hidden" : @"visible"];
}

- (BOOL)saveOwnView {
    NSView *view = _window.contentView;
    [view layoutSubtreeIfNeeded];
    NSBitmapImageRep *image = [view bitmapImageRepForCachingDisplayInRect:view.bounds];
    if (image) [view cacheDisplayInRect:view.bounds toBitmapImageRep:image];
    NSData *png = [image representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
    NSError *error = nil;
    if (!png || ![png writeToFile:self.snapshot options:NSDataWritingAtomic error:&error]) {
        fprintf(stderr, "Could not render own view: %s\n", error.localizedDescription.UTF8String ?: "no image");
        return NO;
    }
    return YES;
}

- (BOOL)expectFloating:(BOOL)floating hiddenTitle:(BOOL)hidden {
    printf("NSWindow.level=%ld titleVisibility=%s\n", (long)_window.level,
           _window.titleVisibility == NSWindowTitleHidden ? "hidden" : "visible");
    return _window.level == (floating ? NSFloatingWindowLevel : NSNormalWindowLevel)
        && _window.titleVisibility == (hidden ? NSWindowTitleHidden : NSWindowTitleVisible)
        && _toggles[EWFloat].state == (floating ? NSControlStateValueOn : NSControlStateValueOff)
        && _toggles[EWTitle].state == (hidden ? NSControlStateValueOn : NSControlStateValueOff);
}

- (BOOL)runSmoke {
    NSString *host = NSBundle.mainBundle.bundleIdentifier;
    if (![self expectFloating:NO hiddenTitle:NO]) return NO;
    // Exercise the pre-load gates against the actual signed manifests before
    // loading either module. No path, class name or API override is exposed by CLI.
    for (EWExampleModule i = 0; i < EWModuleCount; ++i) {
        EWEmbeddedAction *ext = _extensions[i];
        if ([ext admitEnabled:NO hostAPI:EW_WINDOW_ACTION_API targetID:host] != EWDisabled || _toggles[i].enabled ||
            [ext admitEnabled:YES hostAPI:2 targetID:host] != EWIncompatibleAPI ||
            [ext admitEnabled:YES hostAPI:EW_WINDOW_ACTION_API targetID:@"org.extensionworkbench.OtherFixture"] != EWWrongTarget ||
            ext.loadAttempts || ext.action) {
            fprintf(stderr, "%s admission failed: %s\n", ext.name.UTF8String, ext.status.UTF8String); return NO;
        }
        printf("%s: disabled, incompatible API, wrong target; load attempts=0\n", ext.name.UTF8String);
    }
    for (EWExampleModule i = 0; i < EWModuleCount; ++i) {
        [_enable[i] performClick:nil];
        EWEmbeddedAction *ext = _extensions[i];
        if (!_toggles[i].enabled || !ext.action || ext.loadAttempts != 1) {
            fprintf(stderr, "%s enable failed: %s\n", ext.name.UTF8String, ext.status.UTF8String); return NO;
        }
        printf("%s: supported API 1; load attempts=1\n", ext.name.UTF8String);
    }
    [_toggles[EWFloat] performClick:nil];
    if (![self expectFloating:YES hiddenTitle:NO]) return NO;
    [_toggles[EWTitle] performClick:nil];
    if (![self expectFloating:YES hiddenTitle:YES]) return NO;
    if (self.snapshot && ![self saveOwnView]) return NO;
    [_toggles[EWFloat] performClick:nil];
    if (![self expectFloating:NO hiddenTitle:YES]) return NO;
    [_toggles[EWTitle] performClick:nil];
    return [self expectFloating:NO hiddenTitle:NO];
}
@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        EWApp *delegate = [EWApp new];
        for (int i = 1; i < argc; i++) {
            if (strcmp(argv[i], "--enable-floating") == 0) delegate.optInMask |= 1u << EWFloat;
            else if (strcmp(argv[i], "--enable-title") == 0) delegate.optInMask |= 1u << EWTitle;
            else if (strcmp(argv[i], "--smoke") == 0) delegate.smoke = YES;
            else if (strcmp(argv[i], "--snapshot") == 0 && i + 1 < argc) delegate.snapshot = @(argv[++i]);
            else { fprintf(stderr, "Unknown or incomplete option: %s\n", argv[i]); return 2; }
        }
        if ((delegate.smoke && delegate.optInMask) || (delegate.snapshot && !delegate.smoke)) {
            fprintf(stderr, "Usage: ExtensionWorkbench [--enable-floating] [--enable-title] | --smoke [--snapshot FILE]\n"); return 2;
        }
        NSApplication *app = NSApplication.sharedApplication;
        [app setActivationPolicy:delegate.smoke ? NSApplicationActivationPolicyAccessory : NSApplicationActivationPolicyRegular];
        app.delegate = delegate;
        // NSApplication does not retain its delegate.
        __attribute__((objc_precise_lifetime)) EWApp *keepAlive = delegate;
        [app run];
        (void)keepAlive;
    }
    return 0;
}
