/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import "ReadingWidth.h"
#import "window.h"
#import <Security/Security.h>
#include <errno.h>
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

// Do not release or reselect the window until the original width is confirmed.
static BOOL applyWidth(id window, NSDictionary *selection, CGFloat width, const char *phase) {
    CGRect frame;
    BOOL ok = RWResize(window, selection, width) && RWFrame(window, &frame) && frame.size.width == width;
    if (ok) {
        printf("%s width=%g\n", phase, frame.size.width);
    } else {
        fprintf(stderr, "%s width=%g not confirmed\n", phase, width);
    }
    return ok;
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
            if (width < 480 || !applyWidth(window, selection, width, "adjusted")) return NO;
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
        valid = [signature[(__bridge NSString *)kSecCodeInfoIdentifier] isEqual:@"com.macfoundry.Manager"] &&
                [signature[(__bridge NSString *)kSecCodeInfoCertificates] count] > 0;
    }
    if (image) CFRelease(image);
    CFRelease(code);
    return valid;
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
    if (stopping) return 1;
    BOOL ok = applyWidth(window, selection, width.doubleValue, "applied") && adjust(window, selection);
    // Even an unconfirmed first write may have changed the window (AppKit clamping).
    BOOL restored = applyWidth(window, selection, original, "restored");
    if (!restored) fputs("Check the original window and restore its width manually.\n", stderr);
    return ok && restored ? 0 : 1;
}
