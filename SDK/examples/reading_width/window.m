/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import "window.h"
#include <sys/stat.h>

BOOL RWInteger(id number, int min, int max) {
    return [number isKindOfClass:NSNumber.class] &&
           CFGetTypeID((__bridge CFTypeRef)number) != CFBooleanGetTypeID() &&
           [number doubleValue] == [number intValue] && [number intValue] >= min && [number intValue] <= max;
}

static NSString *bundleID(NSString *name) {
    if ([name isEqual:@"TextEdit"]) return @"com.apple.TextEdit";
    if ([name isEqual:@"Preview"]) return @"com.apple.Preview";
    return nil;
}

BOOL RWValidSelection(NSDictionary *s) {
    if (![s isKindOfClass:NSDictionary.class]) return NO;
    NSString *path = s[@"path"];
    return bundleID(s[@"app"]) && RWInteger(s[@"pid"], 1, INT_MAX) &&
           [path isKindOfClass:NSString.class] && [path hasPrefix:@"/"] && ![path hasSuffix:@"/"] &&
           [path.pathExtension.lowercaseString isEqual:([s[@"app"] isEqual:@"TextEdit"] ? @"txt" : @"pdf")] &&
           [path rangeOfString:@"\0"].location == NSNotFound && RWInteger(s[@"width"], 480, 4096);
}

static NSRunningApplication *application(NSDictionary *s) {
    NSRunningApplication *app = [NSRunningApplication runningApplicationWithProcessIdentifier:[s[@"pid"] intValue]];
    NSString *name = s[@"app"];
    NSString *exe = [NSString stringWithFormat:@"/System/Applications/%@.app/Contents/MacOS/%@", name, name];
    if (!app || app.terminated || app.processIdentifier != [s[@"pid"] intValue] || ![app.bundleIdentifier isEqual:bundleID(name)] ||
        ![app.executableURL.URLByResolvingSymlinksInPath.path isEqual:exe.stringByResolvingSymlinksInPath]) return nil;
    return app;
}

static id attr(id element, CFStringRef key) {
    CFTypeRef value = NULL;
    AXUIElementCopyAttributeValue((__bridge AXUIElementRef)element, key, &value);
    return CFBridgingRelease(value);
}

BOOL RWDocumentMatches(id document, NSString *path) {
    NSString *candidate;
    if ([document isKindOfClass:NSString.class] && [document hasPrefix:@"/"]) {
        candidate = document;
    } else {
        NSURL *url = [document isKindOfClass:NSURL.class] ? document : nil;
        if ([document isKindOfClass:NSString.class]) url = [NSURL URLWithString:document];
        if (!url.isFileURL || url.baseURL) return NO;
        NSURLComponents *parts = [NSURLComponents componentsWithURL:url resolvingAgainstBaseURL:NO];
        if (parts.user || parts.password || parts.port || parts.query || parts.fragment ||
            (parts.host.length && ![parts.host.lowercaseString isEqual:@"localhost"])) return NO;
        candidate = parts.path;
    }
    return [candidate hasPrefix:@"/"] && [candidate rangeOfString:@"\0"].location == NSNotFound &&
           [candidate.stringByResolvingSymlinksInPath isEqual:path];
}

static NSString *fileIdentity(NSString *path) {
    struct stat info;
    if (lstat(path.fileSystemRepresentation, &info) || !S_ISREG(info.st_mode)) return nil;
    return [NSString stringWithFormat:@"%lld:%llu", (long long)info.st_dev, (unsigned long long)info.st_ino];
}

static BOOL matches(id window, NSDictionary *s) {
    pid_t pid = 0;
    return AXUIElementGetPid((__bridge AXUIElementRef)window, &pid) == kAXErrorSuccess &&
           pid == [s[@"pid"] intValue] && RWDocumentMatches(attr(window, kAXDocumentAttribute), s[@"path"]);
}

static BOOL resizable(id window) {
    Boolean writable = false;
    if (![attr(window, kAXRoleAttribute) isEqual:(__bridge NSString *)kAXWindowRole] ||
        ![attr(window, kAXSubroleAttribute) isEqual:(__bridge NSString *)kAXStandardWindowSubrole] ||
        ![attr(window, kAXMinimizedAttribute) isEqual:@NO] || [attr(window, CFSTR("AXFullScreen")) boolValue] ||
        AXUIElementIsAttributeSettable((__bridge AXUIElementRef)window, kAXSizeAttribute, &writable) != kAXErrorSuccess ||
        !writable) return NO;
    // Shared tab frames and sheets are not single-document windows.
    for (id child in attr(window, kAXChildrenAttribute)) {
        id role = attr(child, kAXRoleAttribute);
        if ([role isEqual:(__bridge NSString *)kAXSheetRole] || [role isEqual:(__bridge NSString *)kAXTabGroupRole]) return NO;
    }
    return YES;
}

BOOL RWFrame(id window, CGRect *frame) {
    id p = attr(window, kAXPositionAttribute), s = attr(window, kAXSizeAttribute);
    return p && s && CFGetTypeID((__bridge CFTypeRef)p) == AXValueGetTypeID() &&
           CFGetTypeID((__bridge CFTypeRef)s) == AXValueGetTypeID() &&
           AXValueGetValue((__bridge AXValueRef)p, kAXValueTypeCGPoint, &frame->origin) &&
           AXValueGetValue((__bridge AXValueRef)s, kAXValueTypeCGSize, &frame->size) && !CGRectIsEmpty(*frame);
}

id RWSelect(NSDictionary *s, NSArray **baseline) {
    if (!RWValidSelection(s) || !AXIsProcessTrusted()) return nil;
    NSRunningApplication *app = application(s);
    NSString *identity = fileIdentity(s[@"path"]);
    if (!app.launchDate || !identity) return nil;
    id ax = CFBridgingRelease(AXUIElementCreateApplication(app.processIdentifier));
    id found = nil;
    for (id window in attr(ax, kAXWindowsAttribute)) {
        if (!matches(window, s)) continue;
        if (found) return nil;
        found = window;
    }
    CGRect f;
    if (!found || !resizable(found) || !RWFrame(found, &f)) return nil;
    *baseline = @[@(app.launchDate.timeIntervalSince1970), @(f.origin.x), @(f.origin.y),
                  @(f.size.width), @(f.size.height), identity];
    return found;
}

BOOL RWResize(id window, NSDictionary *s, CGFloat width) {
    CGRect before, after;
    NSArray *baseline = s[@"baseline"];
    if (baseline.count != 6 || !resizable(window) || !RWFrame(window, &before)) return NO;
    NSDate *launch = application(s).launchDate;
    if (!launch || ![@(launch.timeIntervalSince1970) isEqual:baseline[0]] ||
        ![fileIdentity(s[@"path"]) isEqual:baseline[5]] || !matches(window, s)) return NO;
    if (before.size.width == width) return YES;
    CGSize size = CGSizeMake(width, before.size.height);
    AXValueRef value = AXValueCreate(kAXValueTypeCGSize, &size);
    AXError result = AXUIElementSetAttributeValue((__bridge AXUIElementRef)window, kAXSizeAttribute, value);
    CFRelease(value);
    if (result != kAXErrorSuccess || !RWFrame(window, &after) || !CGSizeEqualToSize(after.size, size) ||
        !CGPointEqualToPoint(before.origin, after.origin)) {
        fprintf(stderr, "AXSize request %.0fx%.0f, AXError=%d; frame not confirmed\n", width, size.height, result);
        return NO;
    }
    return YES;
}
