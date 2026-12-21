/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

// Scoped AX traversal from b21f137. Only fixture identity and geometry leave the bundle.
#include "observer.h"
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#include <libproc.h>
#include <stdio.h>
#include <string.h>

static id readAX(AXUIElementRef el, CFStringRef key, AXError *outErr) {
    CFTypeRef value = NULL;
    AXError err = AXUIElementCopyAttributeValue(el, key, &value);
    if (outErr) *outErr = err;
    return err == kAXErrorSuccess ? CFBridgingRelease(value) : nil;
}

static id readFrameDict(AXUIElementRef el) {
    id posVal = readAX(el, kAXPositionAttribute, NULL);
    id sizeVal = readAX(el, kAXSizeAttribute, NULL);
    CGPoint pt = CGPointZero;
    CGSize sz = CGSizeZero;
    if (posVal && sizeVal &&
        AXValueGetValue((__bridge AXValueRef)posVal, kAXValueTypeCGPoint, &pt) &&
        AXValueGetValue((__bridge AXValueRef)sizeVal, kAXValueTypeCGSize, &sz)) {
        return @{
            @"x": @(pt.x),
            @"y": @(pt.y),
            @"width": @(sz.width),
            @"height": @(sz.height),
        };
    }
    id frameVal = readAX(el, CFSTR("AXFrame"), NULL);
    CGRect rect = CGRectZero;
    if (frameVal && AXValueGetValue((__bridge AXValueRef)frameVal, kAXValueTypeCGRect, &rect)) {
        return @{
            @"x": @(rect.origin.x),
            @"y": @(rect.origin.y),
            @"width": @(rect.size.width),
            @"height": @(rect.size.height),
        };
    }
    return NSNull.null;
}

static NSString *localPath(NSURL *url) {
    if (![url isKindOfClass:NSURL.class] || !url.isFileURL ||
        (url.host.length && [url.host caseInsensitiveCompare:@"localhost"] != NSOrderedSame) ||
        !url.path.isAbsolutePath) return nil;
    return url.URLByResolvingSymlinksInPath.URLByStandardizingPath.path;
}

int dock_snapshot(const char *selection, char *out, size_t cap) {
    @autoreleasepool {
        if (!AXIsProcessTrusted()) return EW_ERR_CAPABILITY_DENIED;
        NSArray *filterBundleIds = [NSJSONSerialization JSONObjectWithData:
            [NSData dataWithBytes:selection length:strlen(selection)] options:0 error:NULL];
        NSDictionary *fixtures = @{@FIXTURE_A: @"ZeroSlotFixture.app", @FIXTURE_B: @"ZeroSlotFixtureB.app"};
        NSArray<NSRunningApplication *> *docks = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.apple.dock"];
        if (docks.count != 1) {
            fprintf(stderr, "DockTileInspector: expected one running com.apple.dock\n");
            return EW_ERR_NOT_FOUND;
        }
        pid_t dockPid = docks.firstObject.processIdentifier;
        char procPath[PROC_PIDPATHINFO_MAXSIZE] = {0};
        if (proc_pidpath(dockPid, procPath, sizeof(procPath)) <= 0 ||
            strcmp(procPath, "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock") != 0) {
            fprintf(stderr, "DockTileInspector: PID %d is not Apple system Dock\n", dockPid);
            return EW_ERR_NOT_FOUND;
        }

        NSURL *directory = NSBundle.mainBundle.executableURL.URLByDeletingLastPathComponent;
        NSMutableDictionary<NSString *, NSString *> *targets = [NSMutableDictionary new];
        for (NSString *bid in filterBundleIds) {
            NSURL *bundle = [directory URLByAppendingPathComponent:fixtures[bid] isDirectory:YES];
            NSString *path = localPath(bundle);
            if (![path isEqual:bundle.path]) return EW_ERR_RUNTIME;
            NSURL *plist = [bundle URLByAppendingPathComponent:@"Contents/Info.plist"];
            NSDictionary *info = [NSDictionary dictionaryWithContentsOfURL:plist error:NULL];
            if (![bid isEqual:info[@"CFBundleIdentifier"]] || targets[path]) {
                fprintf(stderr, "DockTileInspector: cannot verify requested bundle identity\n");
                return EW_ERR_RUNTIME;
            }
            targets[path] = bid;
        }

        AXUIElementRef dockEl = AXUIElementCreateApplication(dockPid);
        if (!dockEl) return EW_ERR_RUNTIME;
        AXUIElementSetMessagingTimeout(dockEl, 2.0f);
        AXError rootErr = kAXErrorSuccess;
        NSArray *rootChildren = readAX(dockEl, kAXChildrenAttribute, &rootErr);
        if (rootErr != kAXErrorSuccess || ![rootChildren isKindOfClass:NSArray.class]) {
            CFRelease(dockEl);
            fprintf(stderr, "DockTileInspector: failed to read Dock AXChildren (AXError=%d)\n", rootErr);
            return EW_ERR_RUNTIME;
        }

        AXUIElementRef listEl = NULL;
        for (id child in rootChildren) {
            AXUIElementRef el = (__bridge AXUIElementRef)child;
            NSString *role = readAX(el, kAXRoleAttribute, NULL);
            if (![role isKindOfClass:NSString.class] || !role.length || [role isEqualToString:@"AXUnknown"] ||
                (listEl && [role isEqualToString:@"AXList"])) {
                listEl = NULL;
                break;
            }
            if ([role isEqualToString:@"AXList"]) listEl = el;
        }
        if (!listEl) {
            CFRelease(dockEl);
            fprintf(stderr, "DockTileInspector: cannot identify a unique Dock AXList\n");
            return EW_ERR_RUNTIME;
        }

        id axListFrame = readFrameDict(listEl);
        AXError listErr = kAXErrorSuccess;
        NSArray *items = readAX(listEl, kAXChildrenAttribute, &listErr);
        if (listErr != kAXErrorSuccess || ![items isKindOfClass:NSArray.class] || axListFrame == NSNull.null) {
            CFRelease(dockEl);
            fprintf(stderr, "DockTileInspector: incomplete Dock AXList frame or children (AXError=%d)\n", listErr);
            return EW_ERR_RUNTIME;
        }

        NSMutableArray<NSDictionary *> *matched = [NSMutableArray new];
        NSUInteger appTileCount = 0;
        NSUInteger minimizedWindowTileCount = 0;
        NSUInteger tileCount = 0;
        NSMutableSet<NSString *> *seen = [NSMutableSet new];
        BOOL incomplete = NO;

        for (id obj in items) {
            AXUIElementRef item = (__bridge AXUIElementRef)obj;
            NSString *role = readAX(item, kAXRoleAttribute, NULL);
            if (![role isKindOfClass:NSString.class] || !role.length || [role isEqualToString:@"AXUnknown"]) {
                incomplete = YES;
                break;
            }
            if (![role isEqualToString:@"AXDockItem"]) continue;
            NSUInteger tileIndex = tileCount++;
            NSString *subrole = readAX(item, kAXSubroleAttribute, NULL);
            if (![subrole isKindOfClass:NSString.class] || !subrole.length || [subrole isEqualToString:@"AXUnknown"]) {
                incomplete = YES;
                break;
            }
            if ([subrole isEqualToString:@"AXMinimizedWindowDockItem"]) minimizedWindowTileCount++;
            if (![subrole isEqualToString:@"AXApplicationDockItem"]) continue;
            appTileCount++;

            id rawUrl = readAX(item, kAXURLAttribute, NULL);
            NSURL *url = [rawUrl isKindOfClass:NSString.class] ? [NSURL URLWithString:rawUrl] : rawUrl;
            NSString *path = localPath(url);
            if (!path.length || [seen containsObject:path]) {
                incomplete = YES;
                break;
            }
            NSString *bundleId = targets[path];
            if (!bundleId) {
                // Another copy of a requested bundle cannot establish absence.
                for (NSString *target in targets) {
                    if ([path.lastPathComponent caseInsensitiveCompare:target.lastPathComponent] == NSOrderedSame) {
                        incomplete = YES;
                        break;
                    }
                }
                if (incomplete) break;
                continue;
            }
            [seen addObject:path];

            id frame = readFrameDict(item);
            if (frame == NSNull.null) {
                incomplete = YES;
                break;
            }
            [matched addObject:@{@"bundleId": bundleId, @"index": @(tileIndex), @"frame": frame}];
        }
        CFRelease(dockEl);
        if (incomplete || !appTileCount) return EW_ERR_RUNTIME;

        NSMutableDictionary *slots = [NSMutableDictionary new];
        for (NSString *path in targets) slots[targets[path]] = @([seen containsObject:path]);
        NSDictionary *result = @{
            @"dockPid": @(dockPid), @"axListFrame": axListFrame,
            @"totalTileCount": @(tileCount), @"applicationTileCount": @(appTileCount),
            @"minimizedWindowTileCount": @(minimizedWindowTileCount),
            @"slotPresent": @(matched.count > 0), @"bundleSlots": slots, @"matchedTiles": matched,
        };
        NSData *data = [NSJSONSerialization dataWithJSONObject:result options:0 error:NULL];
        if (!data) return EW_ERR_RUNTIME;
        if (data.length >= cap) return EW_ERR_BUFFER_TOO_SMALL;
        memcpy(out, data.bytes, data.length);
        out[data.length] = 0;
        return EW_OK;
    }
}
