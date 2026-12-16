#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <unistd.h>

static id get(AXUIElementRef e, CFStringRef key) {
    if (!e) return nil;
    CFTypeRef x = NULL;
    return AXUIElementCopyAttributeValue(e, key, &x) == kAXErrorSuccess ? CFBridgingRelease(x) : nil;
}
static id child(id node, NSString *identifier) {
    for (id obj in get((__bridge AXUIElementRef)node, kAXChildrenAttribute))
        if ([get((__bridge AXUIElementRef)obj, CFSTR("AXIdentifier")) isEqual:identifier]) return obj;
    return nil;
}
static NSArray *actions(AXUIElementRef e) {
    CFArrayRef arr = NULL;
    return AXUIElementCopyActionNames(e, &arr) == kAXErrorSuccess ? CFBridgingRelease(arr) : @[];
}
static void json(id obj) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:obj options:0 error:NULL];
    fwrite(data.bytes, 1, data.length, stdout); puts("");
}
static int perform(AXUIElementRef e, CFStringRef key) {
    if (!e) return 5;
    AXError err = AXUIElementPerformAction(e, key);
    if (err) fprintf(stderr, "UI action returned %d\n", err);
    return err ? 6 : 0;
}
static NSArray *idsOnCurrentDesktop(void) {
    NSArray *list = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID));
    if (!list) return nil;
    NSMutableArray *ids = [NSMutableArray array];
    for (NSDictionary *row in list) if ([row[(id)kCGWindowLayer] integerValue] == 0 && [row[(id)kCGWindowAlpha] floatValue] > 0)
        [ids addObject:@[row[(id)kCGWindowOwnerPID], row[(id)kCGWindowNumber]]];
    return ids; // For safe cleanup only. The driver never logs unrelated window IDs or names.
}
static id containsWindow(CGWindowListOption opt, int pid, int number) {
    NSArray *list = CFBridgingRelease(CGWindowListCopyWindowInfo(opt | kCGWindowListExcludeDesktopElements, kCGNullWindowID));
    if (!list) return NSNull.null;
    for (NSDictionary *row in list) if ([row[(id)kCGWindowOwnerPID] intValue] == pid && [row[(id)kCGWindowNumber] intValue] == number) return @YES;
    return @NO;
}
static BOOL ordinary(id obj) {
    NSString *t = get((__bridge AXUIElementRef)obj, kAXTitleAttribute) ?: @"";
    return [t rangeOfString:@"^(Desktop|桌面)\\s*[0-9]*$" options:NSRegularExpressionSearch].location != NSNotFound;
}
int main(int argc, const char **argv) { @autoreleasepool {
    if (argc < 2 || getuid() == 0 || geteuid() == 0) return 2;
    if (!AXIsProcessTrusted()) { fputs("Live controls lack existing Accessibility trust; no prompt requested.\n", stderr); return 2; }
    NSString *cmd = [NSString stringWithUTF8String:argv[1]];
    if ([cmd isEqual:@"cg"] && argc == 4) {
        int pid = atoi(argv[2]), n = atoi(argv[3]);
        json(@{@"inAll": containsWindow(kCGWindowListOptionAll,pid,n), @"onScreen": containsWindow(kCGWindowListOptionOnScreenOnly,pid,n)});return 0;
    }
    if ([cmd isEqual:@"visibleKeys"]) { NSArray *ids = idsOnCurrentDesktop(); if (!ids) return 4; json(ids); return 0; }
    NSRunningApplication *wm = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.apple.WindowManager"].firstObject;
    if (!wm) return 3;
    id root = CFBridgingRelease(AXUIElementCreateApplication(wm.processIdentifier));
    id spaces = child(child(root,@"mc.display"),@"mc.spaces");
    id list = child(spaces,@"mc.spaces.list"), add = child(spaces,@"mc.spaces.add");
    NSArray *items = get((__bridge AXUIElementRef)list, kAXChildrenAttribute);
    if ([cmd isEqual:@"state"]) {
        BOOL allOrdinary = items.count != 0;
        for (id obj in items) if (!ordinary(obj)) allOrdinary = NO;
        NSRunningApplication *dock = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.apple.dock"].firstObject;
        json(@{@"overview":@(list!=nil), @"count":@(items.count), @"ordinary":@(allOrdinary),
               @"screens":@(NSScreen.screens.count), @"dockPID":@(dock.processIdentifier)});return 0;
    }
    if (!list || NSScreen.screens.count != 1) return 4;
    for (id obj in items) if (!ordinary(obj)) return 4;
#ifdef MF_APPEND_SPACE_TEST
    if ([cmd isEqual:@"add"] && items.count >= 1) return perform((__bridge AXUIElementRef)add,kAXPressAction);
#else
    if ([cmd isEqual:@"add"] && items.count == 1) return perform((__bridge AXUIElementRef)add,kAXPressAction);
#endif
    if (argc != 3) return 4;
    int idx=atoi(argv[2])-1; if (idx<0 || idx >= (int)items.count) return 4;
    AXUIElementRef item=(__bridge AXUIElementRef)items[idx];
    if ([cmd isEqual:@"choose"]) return perform(item,kAXPressAction);
#ifdef MF_APPEND_SPACE_TEST
    if ([cmd isEqual:@"remove"] && items.count>=2 && idx==(int)items.count-1) {
#else
    if ([cmd isEqual:@"remove"] && items.count==2 && idx==1) {
#endif
        for (NSString *act in actions(item)) {
            CFStringRef desc=NULL; AXUIElementCopyActionDescription(item,(__bridge CFStringRef)act,&desc);
            NSString *d=CFBridgingRelease(desc);
            if ([act isEqual:@"AXRemoveDesktop"] || [[act lowercaseString] containsString:@"remove"] ||
                [d hasPrefix:@"移除"] || [d hasPrefix:@"删除"] || [[d lowercaseString] hasPrefix:@"remove"]) return perform(item,(__bridge CFStringRef)act);
        }
        fprintf(stderr,"No native remove action on the second desktop: %s\n",[actions(item) description].UTF8String);
    }
    return 5;
} }
