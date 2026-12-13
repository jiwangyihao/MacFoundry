#import <AppKit/AppKit.h>
#import <unistd.h>

// One-byte test protocol on pipes owned by the parent. Commands operate on these two windows only.
@interface RulesFixture : NSObject <NSApplicationDelegate>
@end
@implementation RulesFixture {
    NSMutableDictionary<NSString *, NSWindow *> *_wins;
    dispatch_source_t _commands;
}
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)app { return NO; }
- (void)openWindow:(NSString *)key {
    if (_wins[key]) abort();
    NSWindow *w = [[NSWindow alloc] initWithContentRect:NSMakeRect(85 + 45 * key.integerValue, 95, 240, 70)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable
        backing:NSBackingStoreBuffered defer:NO];
    w.releasedWhenClosed = NO;
    w.title = @"Identical";
    w.collectionBehavior = NSWindowCollectionBehaviorDefault;
    _wins[key] = w; [w orderBack:nil];
}
- (void)applicationDidFinishLaunching:(NSNotification *)note {
    if (NSApp.activationPolicy != NSApplicationActivationPolicyRegular) exit(3);
    _wins = [NSMutableDictionary new];
    _commands = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, STDIN_FILENO, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(_commands, ^{
        char op;
        if (read(STDIN_FILENO, &op, 1) != 1) { [NSApp terminate:nil]; return; }
        NSString *key = (op=='2' || op=='b' || op=='n' || op=='s') ? @"2" : @"1";
        NSWindow *w = self->_wins[key];
        if (op != '?' && op != '1' && op != '2' && !w) abort();
        switch (op) {
            case '1': case '2': [self openWindow:key]; break;
            case 'a': case 'b': [w close]; [self->_wins removeObjectForKey:key]; break;
            case 'm': case 'n': [w miniaturize:nil]; break;
            case 's': [w deminiaturize:nil]; break;
            case '?': break;
            default: abort();
        }
        NSMutableDictionary *windows = [NSMutableDictionary dictionaryWithCapacity:self->_wins.count];
        for (NSString *k in self->_wins) {
            NSWindow *win = self->_wins[k];
            windows[k] = @{@"id":@(win.windowNumber),@"onActive":@(win.isOnActiveSpace),
                           @"minimized":@(win.miniaturized),@"collectionBehavior":@(win.collectionBehavior)};
        }
        NSDictionary *state = @{@"pid":@(getpid()), @"bundle":NSBundle.mainBundle.bundleIdentifier,
                                @"windows":windows};
        NSData *json = [NSJSONSerialization dataWithJSONObject:state options:0 error:NULL];
        fwrite(json.bytes, 1, json.length, stdout); puts(""); fflush(stdout);
    });
    dispatch_resume(_commands); puts("READY"); fflush(stdout);
}
@end
int main(void) { @autoreleasepool {
    if (!getuid() || !geteuid()) return 2;
    NSApplication *app = [NSApplication sharedApplication];
    __attribute__((objc_precise_lifetime)) RulesFixture *delegate = [RulesFixture new];
    app.delegate = delegate; [app run]; return 0;
} }
