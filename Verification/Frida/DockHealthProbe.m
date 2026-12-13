// Read-only, bounded AX request. Never requests TCC, activates, or changes Dock.
// The controller verifies the live Apple signature and process lifetime first.
#import <Foundation/Foundation.h>
#import <ApplicationServices/ApplicationServices.h>
#import <errno.h>
#import <limits.h>
#import <stdlib.h>
#import <string.h>
#import <libproc.h>

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc != 2) return 2;
        char *end = NULL;
        errno = 0;
        long pid = strtol(argv[1], &end, 10);
        if (errno || end == argv[1] || *end || pid <= 0 || pid > INT_MAX) return 2;
        char path[PROC_PIDPATHINFO_MAXSIZE] = {0};
        if (proc_pidpath((pid_t)pid, path, sizeof(path)) <= 0 ||
            strcmp(path, "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock") != 0) return 2;
        BOOL trusted = AXIsProcessTrusted();
        AXError error = kAXErrorAPIDisabled;
        if (trusted) {
            AXUIElementRef dock = AXUIElementCreateApplication((pid_t)pid);
            error = AXUIElementSetMessagingTimeout(dock, 2.0f);
            if (error == kAXErrorSuccess) {
                CFTypeRef children = NULL;
                error = AXUIElementCopyAttributeValue(dock, kAXChildrenAttribute, &children);
                if (children) CFRelease(children);
            }
            CFRelease(dock);
        }
        NSDictionary *result = @{
            @"pid": @(pid),
            @"axTrusted": trusted ? @YES : @NO,
            @"axError": @(error),
            @"responsive": (trusted && error == kAXErrorSuccess) ? @YES : @NO
        };
        NSData *data = [NSJSONSerialization dataWithJSONObject:result
            options:NSJSONWritingSortedKeys error:nil];
        [NSFileHandle.fileHandleWithStandardOutput writeData:data];
        puts("");
        return 0;
    }
}
