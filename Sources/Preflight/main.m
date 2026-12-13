#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <Security/Security.h>
#import <libproc.h>
#import <sys/sysctl.h>
#import <sys/utsname.h>
#import <unistd.h>
#import "PolicyState.h"

static NSString *systemString(const char *key, NSMutableArray *errors) {
    size_t length = 0;
    if (sysctlbyname(key, NULL, &length, NULL, 0) != 0 || length == 0) {
        [errors addObject:[NSString stringWithFormat:@"Cannot read %s", key]];
        return nil;
    }
    NSMutableData *data = [NSMutableData dataWithLength:length];
    if (sysctlbyname(key, data.mutableBytes, &length, NULL, 0) != 0) {
        [errors addObject:[NSString stringWithFormat:@"Cannot read %s", key]];
        return nil;
    }
    return [[NSString alloc] initWithBytes:data.bytes length:length - 1 encoding:NSUTF8StringEncoding];
}

static NSDictionary *policyObservation(BOOL authenticatedRoot) {
    NSTask *task = [NSTask new];
    task.executableURL = [NSURL fileURLWithPath:@"/usr/bin/csrutil"];
    task.arguments = authenticatedRoot ? @[@"authenticated-root", @"status"] : @[@"status"];
    NSPipe *pipe = [NSPipe pipe];
    task.standardOutput = pipe;
    task.standardError = pipe;
    task.standardInput = NSFileHandle.fileHandleWithNullDevice;
    NSError *error = nil;
    if (![task launchAndReturnError:&error]) {
        return @{@"state": @"unknown", @"exitStatus": NSNull.null,
                 @"output": error.localizedDescription ?: @"csrutil could not start"};
    }
    NSData *data = [pipe.fileHandleForReading readDataToEndOfFile];
    [task waitUntilExit];
    NSString *output = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    int status = task.terminationReason == NSTaskTerminationReasonExit ? task.terminationStatus : -1;
    return @{@"state": EWPolicyState(output, status, authenticatedRoot),
             @"exitStatus": @(status), @"output": output ?: @"Non-UTF-8 csrutil output"};
}

static NSString *hexData(NSData *data) {
    if (!data) return nil;
    static const char hex[] = "0123456789abcdef";
    NSMutableData *text = [NSMutableData dataWithLength:data.length * 2];
    const uint8_t *bytes = data.bytes;
    char *out = text.mutableBytes;
    for (NSUInteger i = 0; i < data.length; ++i) {
        out[i * 2] = hex[bytes[i] >> 4];
        out[i * 2 + 1] = hex[bytes[i] & 15];
    }
    return [[NSString alloc] initWithData:text encoding:NSASCIIStringEncoding];
}

static BOOL processInfo(pid_t pid, struct proc_bsdinfo *info) {
    return proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, info, sizeof(*info)) == sizeof(*info);
}

static NSDictionary *inspectHost(NSString *identifier, NSMutableArray *errors) {
    NSArray<NSRunningApplication *> *matches =
        [NSRunningApplication runningApplicationsWithBundleIdentifier:identifier];
    if (matches.count != 1) {
        [errors addObject:[NSString stringWithFormat:@"Expected one running %@ host, found %lu",
                           identifier, (unsigned long)matches.count]];
        return @{@"requestedBundleIdentifier": identifier, @"matchingProcesses": @(matches.count),
                 @"identityVerified": @NO};
    }
    NSRunningApplication *app = matches.firstObject;
    pid_t pid = app.processIdentifier;
    struct proc_bsdinfo before = {0}, after = {0};
    BOOL haveStart = processInfo(pid, &before);
    if (!haveStart) [errors addObject:@"Cannot establish host process start time"];

    SecCodeRef code = NULL;
    NSDictionary *attributes = @{(__bridge NSString *)kSecGuestAttributePid: @(pid)};
    OSStatus lookup = SecCodeCopyGuestWithAttributes(NULL, (__bridge CFDictionaryRef)attributes,
                                                    kSecCSDefaultFlags, &code);
    NSDictionary *signing = nil;
    OSStatus signatureStatus = lookup;
    OSStatus anchorStatus = lookup;
    if (lookup == errSecSuccess) {
        CFDictionaryRef result = NULL;
        OSStatus readStatus = SecCodeCopySigningInformation(code,
            kSecCSSigningInformation | kSecCSDynamicInformation, &result);
        if (readStatus == errSecSuccess) signing = CFBridgingRelease(result);
        else [errors addObject:[NSString stringWithFormat:@"Cannot read live host signing information: %d", (int)readStatus]];
        signatureStatus = SecCodeCheckValidity(code, kSecCSDefaultFlags, NULL);
        SecRequirementRef apple = NULL;
        anchorStatus = SecRequirementCreateWithString(CFSTR("anchor apple"), kSecCSDefaultFlags, &apple);
        if (anchorStatus == errSecSuccess) {
            anchorStatus = SecCodeCheckValidity(code, kSecCSDefaultFlags, apple);
            CFRelease(apple);
        }
        CFRelease(code);
    } else {
        [errors addObject:[NSString stringWithFormat:@"Cannot identify live host code: %d", (int)lookup]];
    }
    NSString *signingID = signing[(__bridge NSString *)kSecCodeInfoIdentifier];
    NSNumber *flags = signing[(__bridge NSString *)kSecCodeInfoFlags];
    NSNumber *dynamicStatus = signing[(__bridge NSString *)kSecCodeInfoStatus];
    NSData *cdhash = signing[(__bridge NSString *)kSecCodeInfoUnique];
    NSURL *signedExecutable = signing[(__bridge NSString *)kSecCodeInfoMainExecutable];
    NSURL *executable = app.executableURL.URLByResolvingSymlinksInPath;
    NSString *bundlePath = app.bundleURL.URLByResolvingSymlinksInPath.path;
    NSBundle *bundle = app.bundleURL ? [NSBundle bundleWithURL:app.bundleURL] : nil;
    BOOL stable = haveStart && processInfo(pid, &after) && before.pbi_pid == after.pbi_pid &&
                  before.pbi_start_tvsec == after.pbi_start_tvsec &&
                  before.pbi_start_tvusec == after.pbi_start_tvusec;
    BOOL identity = stable && signatureStatus == errSecSuccess && cdhash.length > 0 &&
                    [signingID isEqual:identifier] &&
                    [executable isEqual:signedExecutable.URLByResolvingSymlinksInPath];
    BOOL isDock = [identifier isEqual:@"com.apple.dock"];
    BOOL originalDock = isDock && identity && anchorStatus == errSecSuccess &&
                        [bundlePath isEqual:@"/System/Library/CoreServices/Dock.app"];
    if (!stable) [errors addObject:@"Host exited, restarted, or could not be observed consistently"];
    if (!identity) [errors addObject:@"Live host identity was not verified; names and paths alone are insufficient"];
    if (isDock && !originalDock) [errors addObject:@"Requested host was not verified as the Apple-signed system Dock"];
    uint32_t rawFlags = flags.unsignedIntValue;
    uint32_t rawDynamic = dynamicStatus.unsignedIntValue;
    return @{
        @"requestedBundleIdentifier": identifier,
        @"matchingProcesses": @1,
        @"pid": @(pid),
        @"uid": haveStart ? @(before.pbi_uid) : NSNull.null,
        @"startSeconds": haveStart ? @(before.pbi_start_tvsec) : NSNull.null,
        @"startMicroseconds": haveStart ? @(before.pbi_start_tvusec) : NSNull.null,
        @"identityStableDuringObservation": @(stable),
        @"identityVerified": @(identity),
        @"originalSystemDockVerified": isDock ? @(originalDock) : NSNull.null,
        @"bundlePath": bundlePath ?: (id)NSNull.null,
        @"bundleVersion": [bundle objectForInfoDictionaryKey:@"CFBundleVersion"] ?: NSNull.null,
        @"executablePath": executable.path ?: (id)NSNull.null,
        @"signingIdentifier": signingID ?: (id)NSNull.null,
        @"cdhash": hexData(cdhash) ?: (id)NSNull.null,
        @"codeValidityOSStatus": @(signatureStatus),
        @"appleAnchorSatisfied": lookup == errSecSuccess ? (anchorStatus == errSecSuccess ? @YES : @NO) : NSNull.null,
        @"signatureFlags": flags ?: (id)NSNull.null,
        @"dynamicCodeStatus": dynamicStatus ?: (id)NSNull.null,
        // A missing flag is NOT evidence that a system process permits injection.
        @"signatureLibraryValidationFlag": flags ? ((rawFlags & kSecCodeSignatureLibraryValidation) ? @YES : @NO) : NSNull.null,
        @"dynamicLibraryValidationFlag": dynamicStatus ? ((rawDynamic & kSecCodeSignatureLibraryValidation) ? @YES : @NO) : NSNull.null,
        @"hardenedRuntimeFlag": flags ? ((rawFlags & kSecCodeSignatureRuntime) ? @YES : @NO) : NSNull.null,
        @"restrictedDyldFlag": flags ? ((rawFlags & kSecCodeSignatureRestrict) ? @YES : @NO) : NSNull.null
    };
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc == 2 && strcmp(argv[1], "--help") == 0) {
            puts("Usage: ew-preflight [bundle-identifier]\n"
                 "Reads system policy and one running host identity (default: com.apple.dock).\n"
                 "Does not authorize, attach to, load into, or change any process.\n"
                 "Exit 0: observations obtained; NOT permission to load. Exit 1: incomplete report. Exit 2: usage error.");
            return 0;
        }
        NSString *identifier = argc == 2 ? [NSString stringWithUTF8String:argv[1]] : @"com.apple.dock";
        if (argc > 2 || identifier.length == 0 || [identifier hasPrefix:@"-"] || [identifier containsString:@"*"]) {
            fputs("ew-preflight: expected one exact bundle identifier, no wildcards or options\n", stderr);
            return 2;
        }
        NSMutableArray *errors = [NSMutableArray array];
        NSDictionary *sip = policyObservation(NO), *authenticatedRoot = policyObservation(YES);
        if ([sip[@"state"] isEqual:@"unknown"]) [errors addObject:@"SIP state is unknown"];
        if ([authenticatedRoot[@"state"] isEqual:@"unknown"]) [errors addObject:@"Authenticated Root state is unknown"];
        NSDictionary *host = inspectHost(identifier, errors);
        struct utsname machine = {0};
        BOOL haveMachine = uname(&machine) == 0;
        if (!haveMachine) [errors addObject:@"Cannot read process architecture"];
        NSString *build = systemString("kern.osversion", errors);
        NSString *release = systemString("kern.osrelease", errors);
        NSOperatingSystemVersion os = NSProcessInfo.processInfo.operatingSystemVersion;
        NSDictionary *report = @{
            @"schemaVersion": @1,
            @"kind": @"read-only-preflight",
            @"timestamp": [[NSISO8601DateFormatter new] stringFromDate:NSDate.date],
            @"system": @{
                @"productVersion": [NSString stringWithFormat:@"%ld.%ld.%ld", (long)os.majorVersion, (long)os.minorVersion, (long)os.patchVersion],
                @"buildVersion": build ?: (id)NSNull.null,
                @"darwinRelease": release ?: (id)NSNull.null,
                @"processArchitecture": haveMachine ? @(machine.machine) : NSNull.null,
                @"euid": @(geteuid())
            },
            @"observations": @{
                @"sip": sip, @"authenticatedRoot": authenticatedRoot,
                @"accessibilityTrusted": AXIsProcessTrusted() ? @YES : @NO,
                @"libraryValidationEnforcement": @"notEstablishedBySignatureFlags"
            },
            @"host": host,
            @"admission": @{
                @"assessed": @NO,
                @"reason": @"Observation only. Neither an environment enablement nor a module/target approval."
            },
            @"executionEvidence": @"none",
            @"errors": errors
        };
        NSError *error = nil;
        NSData *json = [NSJSONSerialization dataWithJSONObject:report options:NSJSONWritingPrettyPrinted | NSJSONWritingSortedKeys error:&error];
        if (!json) {
            fprintf(stderr, "ew-preflight: %s\n", error.localizedDescription.UTF8String);
            return 1;
        }
        [NSFileHandle.fileHandleWithStandardOutput writeData:json];
        [NSFileHandle.fileHandleWithStandardOutput writeData:[@"\n" dataUsingEncoding:NSUTF8StringEncoding]];
        return errors.count == 0 ? 0 : 1;
    }
}
