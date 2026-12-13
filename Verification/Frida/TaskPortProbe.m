#import <Foundation/Foundation.h>
#import <Security/Security.h>
#import <mach/mach.h>
#import <libproc.h>
#import <unistd.h>
#import <errno.h>
#import <limits.h>
#import <stdlib.h>
#import <string.h>

// A capability query only: no remote memory read/write, thread operation,
// Frida session, code injection, or target state change occurs in this tool.
int main(int argc, const char **argv) {
    @autoreleasepool {
        NSMutableDictionary *result = [@{@"kind": @"task-port-query-only",
            @"taskPortRequests": @0, @"dockLoadAttempts": @0} mutableCopy];
        if (argc != 2) {
            fputs("Usage: TaskPortProbe <original-Dock-pid>\n", stderr);
            return 2;
        }
        char *end = NULL;
        errno = 0;
        long number = strtol(argv[1], &end, 10);
        if (errno || end == argv[1] || *end || number <= 0 || number > INT_MAX) return 2;
        pid_t pid = (pid_t)number;
        char path[PROC_PIDPATHINFO_MAXSIZE] = {0};
        if (proc_pidpath(pid, path, sizeof(path)) <= 0 ||
            strcmp(path, "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock") != 0) return 2;
        struct proc_bsdinfo before = {0}, after = {0};
        if (proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &before, sizeof(before)) != sizeof(before)) return 2;
        SecCodeRef code = NULL;
        SecRequirementRef requirement = NULL;
        NSDictionary *guest = @{(__bridge NSString *)kSecGuestAttributePid: @(pid)};
        OSStatus status = SecCodeCopyGuestWithAttributes(NULL, (__bridge CFDictionaryRef)guest, 0, &code);
        if (status == errSecSuccess) status = SecRequirementCreateWithString(
            CFSTR("anchor apple and identifier \"com.apple.dock\""), 0, &requirement);
        if (status == errSecSuccess) status = SecCodeCheckValidity(code, 0, requirement);
        if (requirement) CFRelease(requirement);
        if (code) CFRelease(code);
        if (status != errSecSuccess) {
            fprintf(stderr, "Original Dock identity could not be verified: %d\n", (int)status);
            return 2;
        }
        mach_port_t port = MACH_PORT_NULL;
        kern_return_t kr = task_for_pid(mach_task_self(), pid, &port);
        result[@"taskPortRequests"] = @1;
        result[@"pid"] = @(pid);
        result[@"callerEuid"] = @(geteuid());
        result[@"machResult"] = @(kr);
        result[@"machMessage"] = @(mach_error_string(kr));
        result[@"taskPortAcquired"] = kr == KERN_SUCCESS ? @YES : @NO;
        if (kr == KERN_SUCCESS) {
            kern_return_t release = mach_port_deallocate(mach_task_self(), port);
            result[@"portReleaseResult"] = @(release);
        }
        BOOL stable = proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &after, sizeof(after)) == sizeof(after) &&
                      before.pbi_start_tvsec == after.pbi_start_tvsec &&
                      before.pbi_start_tvusec == after.pbi_start_tvusec;
        result[@"sameDockProcessAfterQuery"] = @(stable);
        NSData *json = [NSJSONSerialization dataWithJSONObject:result options:NSJSONWritingPrettyPrinted | NSJSONWritingSortedKeys error:nil];
        [NSFileHandle.fileHandleWithStandardOutput writeData:json];
        puts("");
        return stable ? 0 : 2;
    }
}
