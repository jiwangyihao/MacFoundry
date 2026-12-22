/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import "ReadingWidth.h"
#import "window.h"
#import <Security/Security.h>
#include <errno.h>
#include <libproc.h>
#include <sys/stat.h>
#include <poll.h>
#include <signal.h>
#include <unistd.h>

static volatile sig_atomic_t stopping;
static void stopSession(int signo) { stopping = signo; }

static NSNumber *MFReadingWidthDecimal(NSString *text) {
    const char *digits = text.UTF8String;
    if (!digits || !*digits || strspn(digits, "0123456789") != strlen(digits)) return nil;
    return @(text.longLongValue);
}

static BOOL checkState(BOOL initialized, NSDictionary *selection, CGFloat width, const char *challenge) {
    char out[1024];
    int rc = challenge ? ew_module_probe_v1(challenge, out, sizeof(out)) : ew_module_status_v1(out, sizeof(out));
    if (rc != EW_OK) return NO;
    NSData *data = [NSData dataWithBytes:out length:strlen(out)];
    NSDictionary *state = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    NSArray *baseline = selection[@"baseline"];
    if (![state isKindOfClass:NSDictionary.class] ||
        ![state[@"sdkAbiVersion"] isEqual:@(EW_MODULE_SDK_ABI_VERSION)] ||
        ![state[@"moduleId"] isEqual:@RW_MODULE] || ![state[@"modulePid"] isEqual:@(getpid())] ||
        ![state[@"initialized"] isEqual:@(initialized)] || ![state[@"enabled"] isEqual:@(selection != nil)] ||
        ![state[@"app"] isEqual:(selection[@"app"] ?: @"")] || ![state[@"pid"] isEqual:(selection[@"pid"] ?: @0)] ||
        ![state[@"originalWidth"] isEqual:(baseline[3] ?: @0)] || ![state[@"width"] isEqual:@(width)] ||
        (challenge && ![state[@"challenge"] isEqual:[NSString stringWithUTF8String:challenge]])) return NO;
    if (!selection) printf("manager=%d %s %s\n", getpid(), challenge ? "probe" : "status", out);
    return YES;
}

static BOOL startPlugin(void) {
    const ew_module_manifest_v1_t *d = ew_module_descriptor_v1();
    if (!ew_module_manifest_is_compatible_v1(d) || !d->module_id || strcmp(d->module_id, RW_MODULE) ||
        !d->target_bundle_id || strcmp(d->target_bundle_id, RW_HOST) || d->capabilities != RW_CAPS) return NO;
    NSString *exe = NSBundle.mainBundle.executablePath;
    const ew_host_context_v1_t context = {EW_MODULE_SDK_ABI_VERSION, sizeof(context), getpid(), getuid(),
                                         RW_HOST, exe.fileSystemRepresentation, RW_CAPS};
    return exe.length && ew_module_init_v1(&context) == EW_OK;
}

static BOOL stopPlugin(void) {
    int disabled = ew_module_disable_v1();
    BOOL inactive = checkState(YES, nil, 0, NULL);
    int unloaded = ew_module_unload_v1();
    BOOL cleared = checkState(NO, nil, 0, NULL);
    int shutdown = ew_module_shutdown_v1();
    printf("manager=%d disable=%d unload=%d shutdown=%d\n", getpid(), disabled, unloaded, shutdown);
    return disabled == EW_OK && inactive && unloaded == EW_OK && cleared && shutdown == EW_OK;
}

static BOOL confirmWidth(id window, CGFloat width, const char *phase) {
    CGRect frame;
    if (!RWFrame(window, &frame) || frame.size.width != width) {
        fprintf(stderr, "%s width=%g not confirmed\n", phase, width);
        return NO;
    }
    printf("%s width=%g\n", phase, width);
    return YES;
}

static BOOL adjust(id window, NSDictionary *selection) {
    puts("Enter a width (480-4096 pt), or press Return to restore and quit.");
    struct pollfd input = {STDIN_FILENO, POLLIN, 0};
    int width = 0;
    BOOL digits = NO;
    while (!stopping) {
        int ready = poll(&input, 1, 250);
        if (!ready || (ready < 0 && errno == EINTR)) continue;
        if (ready < 0) return NO;
        char ch;
        ssize_t n = read(STDIN_FILENO, &ch, 1);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) return NO;
        if (!n) return !digits;
        if (ch == '\n') {
            if (!digits) return YES;
            char update[32];
            snprintf(update, sizeof(update), "{\"width\":%d}", width);
            if (ew_module_configure_v1(update) != EW_OK || !checkState(YES, selection, width, NULL) ||
                !confirmWidth(window, width, "adjusted")) return NO;
            digits = NO;
            width = 0;
        } else {
            if (ch < '0' || ch > '9') return NO;
            digits = YES;
            width = width * 10 + ch - '0';
            if (width > 4096) return NO;
        }
    }
    return YES;
}

static BOOL signedManager(void) {
    SecCodeRef code = NULL;
    SecStaticCodeRef image = NULL;
    CFDictionaryRef info = NULL;
    if (SecCodeCopySelf(kSecCSDefaultFlags, &code) != errSecSuccess) return NO;
    BOOL valid = SecCodeCheckValidity(code, kSecCSDefaultFlags, NULL) == errSecSuccess &&
        SecCodeCopyStaticCode(code, kSecCSDefaultFlags, &image) == errSecSuccess &&
        SecCodeCopySigningInformation(image, kSecCSSigningInformation, &info) == errSecSuccess;
    if (valid) {
        NSDictionary *signature = CFBridgingRelease(info);
        valid = [signature[(__bridge NSString *)kSecCodeInfoIdentifier] isEqual:@RW_HOST] &&
                [signature[(__bridge NSString *)kSecCodeInfoCertificates] count] > 0;
    }
    if (image) CFRelease(image);
    CFRelease(code);
    return valid;
}

static NSDictionary *processIdentity(pid_t pid, NSString *bundle, NSString *executable) {
    struct proc_bsdinfo info;
    char path[PROC_PIDPATHINFO_MAXSIZE];
    if (!bundle.length || !executable.length ||
        proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, sizeof(info)) != sizeof(info) ||
        info.pbi_pid != (uint32_t)pid || info.pbi_uid != getuid() || !info.pbi_start_tvsec ||
        proc_pidpath(pid, path, sizeof(path)) <= 0) return nil;
    NSString *actual = [NSFileManager.defaultManager stringWithFileSystemRepresentation:path length:strlen(path)];
    if (![actual.stringByResolvingSymlinksInPath isEqual:executable.stringByResolvingSymlinksInPath]) return nil;
    NSString *start = [NSString stringWithFormat:@"%llu.%06llu", (unsigned long long)info.pbi_start_tvsec,
                       (unsigned long long)info.pbi_start_tvusec];
    return @{@"bundleId": bundle, @"pid": @(pid), @"uid": @(info.pbi_uid), @"kernelStart": start,
             @"executablePath": actual};
}

static NSMutableDictionary *documentIdentity(pid_t pid, NSString *input) {
    NSString *path = input.stringByResolvingSymlinksInPath;
    NSString *name = [path.pathExtension.lowercaseString isEqual:@"txt"] ? @"TextEdit" : @"Preview";
    NSString *exe = [NSString stringWithFormat:@"/System/Applications/%@.app/Contents/MacOS/%@", name, name];
    NSRunningApplication *app = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
    struct stat file;
    if (app.terminated || ![app.bundleIdentifier isEqual:[@"com.apple." stringByAppendingString:name]] ||
        ![app.executableURL.URLByResolvingSymlinksInPath.path isEqual:exe.stringByResolvingSymlinksInPath] ||
        ![path.pathExtension.lowercaseString isEqual:input.pathExtension.lowercaseString] ||
        lstat(path.fileSystemRepresentation, &file) || !S_ISREG(file.st_mode)) return nil;
    NSMutableDictionary *identity = [processIdentity(pid, app.bundleIdentifier, exe) mutableCopy];
    identity[@"documentPath"] = path;
    identity[@"documentIdentity"] = [NSString stringWithFormat:@"%lld:%llu", (long long)file.st_dev,
                                      (unsigned long long)file.st_ino];
    return identity;
}

static NSDictionary *boundsForFrame(CGRect frame) {
    return @{@"x": @(frame.origin.x), @"y": @(frame.origin.y),
             @"width": @(frame.size.width), @"height": @(frame.size.height)};
}

static BOOL setInspectionTimeout(AXUIElementRef element) {
    AXError result = AXUIElementSetMessagingTimeout(element, 1.0f);
    if (result == kAXErrorSuccess) return YES;
    fprintf(stderr, "Cannot set document inspection messaging timeout (AXError=%d).\n", result);
    return NO;
}

static NSDictionary *windowObservation(pid_t pid, NSString *path, id *selected) {
    AXUIElementRef app = AXUIElementCreateApplication(pid);
    CFTypeRef value = NULL;
    if (!app) return nil;
    if (!setInspectionTimeout(app)) {
        CFRelease(app);
        return nil;
    }
    AXError result = AXUIElementCopyAttributeValue(app, kAXWindowsAttribute, &value);
    CFRelease(app);
    NSArray *windows = CFBridgingRelease(value);
    if (result != kAXErrorSuccess || ![windows isKindOfClass:NSArray.class]) return nil;
    id found = nil;
    NSString *document = nil;
    for (id window in windows) {
        AXUIElementRef element = (__bridge AXUIElementRef)window;
        if (!setInspectionTimeout(element)) return nil;
        pid_t owner;
        if (AXUIElementGetPid(element, &owner) != kAXErrorSuccess || owner != pid) return nil;
        value = NULL;
        result = AXUIElementCopyAttributeValue(element, kAXDocumentAttribute, &value);
        id raw = CFBridgingRelease(value);
        if (result == kAXErrorNoValue || result == kAXErrorAttributeUnsupported) continue;
        if (result != kAXErrorSuccess) return nil;
        if (!RWDocumentMatches(raw, path)) continue;
        if (found) return nil;
        found = window;
        document = [raw isKindOfClass:NSURL.class] ? [raw absoluteString] : raw;
    }
    CGRect frame;
    if (!found || !RWFrame(found, &frame)) return nil;
    NSArray *list = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListExcludeDesktopElements, kCGNullWindowID));
    NSDictionary *match = nil;
    CGRect cgFrame = CGRectZero;
    for (NSDictionary *item in list) {
        if (![item[(__bridge NSString *)kCGWindowOwnerPID] isEqual:@(pid)]) continue;
        NSNumber *layer = item[(__bridge NSString *)kCGWindowLayer];
        if (!RWInteger(layer, INT_MIN, INT_MAX)) return nil;
        if (layer.intValue != 0) continue;
        NSDictionary *bounds = item[(__bridge NSString *)kCGWindowBounds];
        CGRect rect;
        if (![bounds isKindOfClass:NSDictionary.class] ||
            !CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)bounds, &rect)) return nil;
        if (!(fabs(rect.origin.x - frame.origin.x) < 2 && fabs(rect.origin.y - frame.origin.y) < 2 &&
              fabs(rect.size.width - frame.size.width) < 2 && fabs(rect.size.height - frame.size.height) < 2)) continue;
        if (match) return nil;
        match = item;
        cgFrame = rect;
    }
    NSNumber *number = match[(__bridge NSString *)kCGWindowNumber];
    NSNumber *alpha = match[(__bridge NSString *)kCGWindowAlpha];
    NSNumber *onScreen = match[(__bridge NSString *)kCGWindowIsOnscreen];
    if (!RWInteger(number, 1, INT_MAX) || ![alpha isKindOfClass:NSNumber.class] ||
        CFGetTypeID((__bridge CFTypeRef)alpha) == CFBooleanGetTypeID() ||
        !(alpha.doubleValue >= 0 && alpha.doubleValue <= 1) ||
        !onScreen || CFGetTypeID((__bridge CFTypeRef)onScreen) != CFBooleanGetTypeID()) return nil;
    *selected = found;
    return @{@"axDocument": document, @"bounds": boundsForFrame(frame), @"cgBounds": boundsForFrame(cgFrame),
             @"windowNumber": number, @"layer": match[(__bridge NSString *)kCGWindowLayer],
             @"alpha": alpha, @"onScreen": onScreen};
}

int MFInspectDocumentWindow(void) {
    NSArray<NSString *> *args = NSProcessInfo.processInfo.arguments;
    NSNumber *pid = args.count == 4 ? MFReadingWidthDecimal(args[2]) : nil;
    NSString *path = pid ? args[3] : nil;
    if (!RWInteger(pid, 1, INT_MAX) || ![path hasPrefix:@"/"] || [path hasSuffix:@"/"] ||
        ![@[@"txt", @"pdf"] containsObject:path.pathExtension.lowercaseString]) {
        fputs("Usage: MacFoundry --inspect-document-window PID /absolute/document.txt|pdf\n", stderr);
        return 2;
    }
    NSBundle *manager = NSBundle.mainBundle;
    if (!signedManager() || ![manager.bundleIdentifier isEqual:@RW_HOST] || !getuid() || geteuid() != getuid()) {
        fputs("Document inspection requires a certificate-signed Manager run as the current user.\n", stderr);
        return 1;
    }
    if (!AXIsProcessTrusted()) {
        fputs("Manager lacks Accessibility access; no permission requested.\n", stderr);
        return 1;
    }
    NSDictionary *caller = processIdentity(getpid(), manager.bundleIdentifier, manager.executablePath);
    NSMutableDictionary *identity = documentIdentity(pid.intValue, path);
    if (!caller || !identity) {
        fputs("Cannot verify Manager, TextEdit/Preview process or document identity.\n", stderr);
        return 1;
    }
    id first = nil, second = nil;
    NSDictionary *one = windowObservation(pid.intValue, identity[@"documentPath"], &first);
    NSDictionary *two = one ? windowObservation(pid.intValue, identity[@"documentPath"], &second) : nil;
    if (![identity isEqual:documentIdentity(pid.intValue, path)]) {
        fputs("Process or document identity changed during inspection.\n", stderr);
        return 1;
    }
    if (!first || !second || ![one isEqual:two] || !CFEqual((__bridge CFTypeRef)first, (__bridge CFTypeRef)second)) {
        fputs("Expected one stable AXDocument and matching CG window with measured alpha and onScreen.\n", stderr);
        return 1;
    }
    [identity addEntriesFromDictionary:one];
    identity[@"manager"] = caller;
    NSData *json = [NSJSONSerialization dataWithJSONObject:identity options:NSJSONWritingSortedKeys error:NULL];
    if (!json || fwrite(json.bytes, 1, json.length, stdout) != json.length || putchar('\n') == EOF) return 1;
    return 0;
}

static BOOL checkSelections(void) {
    NSMutableDictionary *target = [@{@"app": @"TextEdit", @"pid": @12, @"width": @760,
                                     @"path": @"/notes.txt"} mutableCopy];
    BOOL textEditTXT = RWValidSelection(target);
    target[@"app"] = @"Preview";
    BOOL previewTXT = RWValidSelection(target);
    target[@"path"] = @"/book.pdf";
    BOOL previewPDF = RWValidSelection(target);
    target[@"app"] = @"TextEdit";
    BOOL textEditPDF = RWValidSelection(target);
    printf("manager=%d selection TextEdit.txt=%d Preview.pdf=%d TextEdit.pdf=%d Preview.txt=%d\n",
           getpid(), textEditTXT, previewPDF, textEditPDF, previewTXT);
    return textEditTXT && previewPDF && !textEditPDF && !previewTXT;
}

int MFCheckReadingWidth(void) {
    // Fixed inputs only: this entry point cannot select a window, even in an ad-hoc build.
    if (!checkState(NO, nil, 0, NULL) || !startPlugin()) return 1;
    BOOL selections = checkSelections();
    // Missing selection fields are rejected before the plugin consults AX.
    BOOL probed = checkState(YES, nil, 0, "reading-width");
    int enabled = ew_module_enable_v1("{}");
    int configured = ew_module_configure_v1("{}");
    printf("manager=%d empty-enable=%d inactive-configure=%d\n", getpid(), enabled, configured);
    BOOL stopped = stopPlugin();
    return selections && probed && enabled == EW_ERR_INVALID_ARG && configured == EW_ERR_NOT_INITIALIZED && stopped ? 0 : 1;
}

int MFReadingWidth(NSString *app) {
    NSArray<NSString *> *args = NSProcessInfo.processInfo.arguments;
    NSNumber *pid = args.count == 5 ? MFReadingWidthDecimal(args[2]) : nil;
    NSNumber *width = pid ? MFReadingWidthDecimal(args[4]) : nil;
    NSDictionary *target = nil;
    if (width && [args[3] hasPrefix:@"/"] && ![args[3] hasSuffix:@"/"]) {
        target = @{@"app": app, @"pid": pid, @"width": width,
                   @"path": args[3].stringByResolvingSymlinksInPath};
    }
    if (!RWValidSelection(target)) {
        fprintf(stderr, "Usage: MacFoundry %s PID /absolute/document.%s WIDTH_PT (480-4096)\n",
                args[1].UTF8String, [app isEqual:@"TextEdit"] ? "txt" : "pdf");
        return 2;
    }
    if (!signedManager()) {
        fputs("Reading Width requires a certificate-signed Manager.\n", stderr);
        return 1;
    }
    if (!AXIsProcessTrusted()) {
        fputs("Manager lacks Accessibility access; no permission requested.\n", stderr);
        return 1;
    }
    NSArray *baseline;
    id window = RWSelect(target, &baseline);
    if (!window) {
        fprintf(stderr, "Expected one resizable %s window matching PID and AXDocument.\n", app.UTF8String);
        return 1;
    }
    CGFloat original = [baseline[3] doubleValue];
    if (original == width.doubleValue) {
        fputs("Choose a width different from the current width.\n", stderr);
        return 2;
    }
    NSMutableDictionary *selection = target.mutableCopy;
    selection[@"baseline"] = baseline;
    struct sigaction action = {.sa_handler = stopSession};
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGINT, &action, NULL) || sigaction(SIGTERM, &action, NULL) ||
        sigaction(SIGHUP, &action, NULL) || signal(SIGPIPE, SIG_IGN) == SIG_ERR) return 1;
    setvbuf(stdout, NULL, _IONBF, 0);
    printf("manager=%d app=%s pid=%d originalWidth=%g\n", getpid(), app.UTF8String, pid.intValue, original);
    NSData *data = [NSJSONSerialization dataWithJSONObject:selection options:0 error:NULL];
    if (!data) return 1;
    NSString *config = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    if (!config.length || stopping || !startPlugin()) return 1;
    BOOL ok = checkState(YES, nil, 0, "reading-width") && !stopping &&
              ew_module_enable_v1(config.UTF8String) == EW_OK &&
              checkState(YES, selection, width.doubleValue, NULL) &&
              confirmWidth(window, width.doubleValue, "applied") && adjust(window, selection);
    // Keep the original AX reference through teardown, even after a failed write.
    BOOL stopped = stopPlugin();
    BOOL restored = confirmWidth(window, original, "restored");
    if (!restored) fputs("Check the original window and restore its width manually.\n", stderr);
    return ok && stopped && restored ? 0 : 1;
}
