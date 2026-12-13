// Strictly read-only Dock AX tile and geometry inspector.
// Never performs AX actions, never writes attributes, never prompts for TCC,
// never calls task_for_pid, and never injects or attaches to Dock.
// Supports single or multiple --bundle-id filters plus --title filtering.
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#include <libproc.h>
#include <stdio.h>
#include <stdlib.h>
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

static NSString *resolveBundleId(NSURL *url, NSDictionary<NSString *, NSString *> *runningPathMap) {
    if (![url isKindOfClass:NSURL.class] || !url.isFileURL) return nil;
    NSURL *resolved = url.URLByResolvingSymlinksInPath;
    NSURL *plistURL = [resolved URLByAppendingPathComponent:@"Contents/Info.plist"];
    NSDictionary *info = [NSDictionary dictionaryWithContentsOfURL:plistURL];
    id bid = info[@"CFBundleIdentifier"];
    if ([bid isKindOfClass:NSString.class] && [bid length] > 0) {
        return bid;
    }
    NSString *stdPath = resolved.URLByStandardizingPath.path;
    if (stdPath.length > 0) {
        return runningPathMap[stdPath];
    }
    return nil;
}

static void printUsage(FILE *stream) {
    fprintf(stream, "Usage: DockTileInspector [--bundle-id BUNDLE_ID]... [--title TITLE] [--compact] [--summary]\n");
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        NSMutableArray<NSString *> *filterBundleIds = [NSMutableArray new];
        NSMutableSet<NSString *> *filterBundleIdSet = [NSMutableSet new];
        NSString *filterTitle = nil;
        BOOL compact = NO;
        BOOL summaryOnly = NO;

        for (int i = 1; i < argc; ++i) {
            if (strcmp(argv[i], "--bundle-id") == 0 && i + 1 < argc) {
                NSString *raw = [NSString stringWithUTF8String:argv[++i]];
                for (NSString *part in [raw componentsSeparatedByString:@","]) {
                    NSString *trimmed = [part stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
                    if (trimmed.length > 0 && ![filterBundleIdSet containsObject:trimmed]) {
                        [filterBundleIdSet addObject:trimmed];
                        [filterBundleIds addObject:trimmed];
                    }
                }
            } else if (strcmp(argv[i], "--title") == 0 && i + 1 < argc) {
                filterTitle = [NSString stringWithUTF8String:argv[++i]];
            } else if (strcmp(argv[i], "--compact") == 0) {
                compact = YES;
            } else if (strcmp(argv[i], "--summary") == 0) {
                summaryOnly = YES;
            } else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
                printUsage(stdout);
                return 0;
            } else {
                fprintf(stderr, "DockTileInspector: unrecognized argument: %s\n", argv[i]);
                printUsage(stderr);
                return 2;
            }
        }

        if (!AXIsProcessTrusted()) {
            fprintf(stderr, "DockTileInspector: Accessibility permission not granted (no prompt requested)\n");
            return 3;
        }

        NSRunningApplication *dockApp = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.apple.dock"].firstObject;
        if (!dockApp) {
            fprintf(stderr, "DockTileInspector: com.apple.dock is not running\n");
            return 4;
        }
        pid_t dockPid = dockApp.processIdentifier;
        char procPath[PROC_PIDPATHINFO_MAXSIZE] = {0};
        if (proc_pidpath(dockPid, procPath, sizeof(procPath)) <= 0 ||
            strcmp(procPath, "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock") != 0) {
            fprintf(stderr, "DockTileInspector: PID %d is not Apple system Dock\n", dockPid);
            return 4;
        }

        NSMutableDictionary<NSString *, NSString *> *runningPathMap = [NSMutableDictionary new];
        for (NSRunningApplication *app in NSWorkspace.sharedWorkspace.runningApplications) {
            NSString *bid = app.bundleIdentifier;
            NSURL *burl = app.bundleURL;
            if (bid.length > 0 && burl.isFileURL) {
                NSString *std = burl.URLByResolvingSymlinksInPath.URLByStandardizingPath.path;
                if (std.length > 0) runningPathMap[std] = bid;
            }
        }

        AXUIElementRef dockEl = AXUIElementCreateApplication(dockPid);
        AXUIElementSetMessagingTimeout(dockEl, 2.0f);
        AXError rootErr = kAXErrorSuccess;
        NSArray *rootChildren = readAX(dockEl, kAXChildrenAttribute, &rootErr);
        if (rootErr != kAXErrorSuccess || ![rootChildren isKindOfClass:NSArray.class]) {
            CFRelease(dockEl);
            fprintf(stderr, "DockTileInspector: failed to read Dock AXChildren (AXError=%d)\n", rootErr);
            return 5;
        }

        AXUIElementRef listEl = NULL;
        for (id child in rootChildren) {
            AXUIElementRef el = (__bridge AXUIElementRef)child;
            NSString *role = readAX(el, kAXRoleAttribute, NULL);
            if ([role isKindOfClass:NSString.class] && [role isEqualToString:@"AXList"]) {
                listEl = el;
                break;
            }
        }
        if (!listEl) {
            CFRelease(dockEl);
            fprintf(stderr, "DockTileInspector: Dock AXList not found\n");
            return 5;
        }

        id axListFrame = readFrameDict(listEl);
        AXError listErr = kAXErrorSuccess;
        NSArray *items = readAX(listEl, kAXChildrenAttribute, &listErr);
        if (listErr != kAXErrorSuccess || ![items isKindOfClass:NSArray.class]) {
            CFRelease(dockEl);
            fprintf(stderr, "DockTileInspector: failed to read Dock AXList children (AXError=%d)\n", listErr);
            return 5;
        }

        NSMutableArray<NSDictionary *> *tiles = [NSMutableArray arrayWithCapacity:items.count];
        NSMutableArray<NSDictionary *> *matched = [NSMutableArray new];
        NSMutableDictionary<NSString *, NSMutableArray<NSDictionary *> *> *perBundleMatches = [NSMutableDictionary new];
        for (NSString *bid in filterBundleIds) {
            perBundleMatches[bid] = [NSMutableArray new];
        }
        NSUInteger appTileCount = 0;
        NSUInteger minimizedWindowTileCount = 0;
        BOOL hasBundleFilter = (filterBundleIds.count > 0);
        BOOL hasFilter = (hasBundleFilter || filterTitle != nil);
        NSUInteger tileIndex = 0;

        for (id obj in items) {
            AXUIElementRef item = (__bridge AXUIElementRef)obj;
            NSString *role = readAX(item, kAXRoleAttribute, NULL);
            if (![role isKindOfClass:NSString.class] || ![role isEqualToString:@"AXDockItem"]) {
                continue;
            }
            NSString *title = readAX(item, kAXTitleAttribute, NULL);
            if (![title isKindOfClass:NSString.class]) title = nil;
            NSString *subrole = readAX(item, kAXSubroleAttribute, NULL);
            if (![subrole isKindOfClass:NSString.class]) subrole = nil;

            id rawUrl = readAX(item, kAXURLAttribute, NULL);
            NSURL *urlObj = nil;
            NSString *urlString = nil;
            if ([rawUrl isKindOfClass:NSURL.class]) {
                urlObj = rawUrl;
                urlString = urlObj.absoluteString;
            } else if ([rawUrl isKindOfClass:NSString.class]) {
                urlString = rawUrl;
                urlObj = [NSURL URLWithString:urlString];
            }

            NSString *bundleId = resolveBundleId(urlObj, runningPathMap);
            id rawRunning = readAX(item, CFSTR("AXIsApplicationRunning"), NULL);
            id isRunning = [rawRunning isKindOfClass:NSNumber.class] ? ([rawRunning boolValue] ? @YES : @NO) : NSNull.null;
            id frame = readFrameDict(item);

            if ([subrole isEqualToString:@"AXApplicationDockItem"]) {
                appTileCount++;
            } else if ([subrole isEqualToString:@"AXMinimizedWindowDockItem"]) {
                minimizedWindowTileCount++;
            }

            NSDictionary *tile = @{
                @"index": @(tileIndex),
                @"title": title ?: NSNull.null,
                @"subrole": subrole ?: NSNull.null,
                @"url": urlString ?: NSNull.null,
                @"bundleId": bundleId ?: NSNull.null,
                @"isRunning": isRunning,
                @"frame": frame,
            };
            [tiles addObject:tile];

            if (hasFilter) {
                BOOL matches = YES;
                if (hasBundleFilter) {
                    matches = matches && [subrole isEqualToString:@"AXApplicationDockItem"] &&
                              bundleId != nil && [filterBundleIdSet containsObject:bundleId];
                }
                if (filterTitle != nil) {
                    matches = matches && title != nil && [title isEqualToString:filterTitle];
                }
                if (matches) {
                    [matched addObject:tile];
                    if (hasBundleFilter && bundleId != nil) {
                        [perBundleMatches[bundleId] addObject:tile];
                    }
                }
            }
            tileIndex++;
        }

        CFRelease(dockEl);

        NSMutableDictionary *result = [@{
            @"dockPid": @(dockPid),
            @"axListFrame": axListFrame,
            @"totalTileCount": @(tiles.count),
            @"applicationTileCount": @(appTileCount),
            @"minimizedWindowTileCount": @(minimizedWindowTileCount),
        } mutableCopy];
        if (!summaryOnly) {
            result[@"tiles"] = tiles;
        }
        if (hasFilter) {
            result[@"filter"] = @{
                @"bundleId": (filterBundleIds.count == 1) ? filterBundleIds[0] : NSNull.null,
                @"bundleIds": filterBundleIds,
                @"title": filterTitle ?: NSNull.null,
            };
            result[@"slotPresent"] = (matched.count > 0) ? @YES : @NO;
            result[@"matchedTileCount"] = @(matched.count);
            result[@"matchedTiles"] = matched;
            if (hasBundleFilter) {
                NSMutableDictionary *bundleSlots = [NSMutableDictionary dictionaryWithCapacity:filterBundleIds.count];
                BOOL allPresent = YES;
                for (NSString *bid in filterBundleIds) {
                    NSArray<NSDictionary *> *list = perBundleMatches[bid];
                    BOOL present = (list.count > 0);
                    if (!present) allPresent = NO;
                    bundleSlots[bid] = @{
                        @"slotPresent": present ? @YES : @NO,
                        @"matchedTileCount": @(list.count),
                        @"matchedTiles": list,
                    };
                }
                result[@"bundleSlots"] = bundleSlots;
                result[@"allSlotsPresent"] = allPresent ? @YES : @NO;
            }
        }

        NSJSONWritingOptions opts = compact ? NSJSONWritingSortedKeys : (NSJSONWritingPrettyPrinted | NSJSONWritingSortedKeys);
        NSError *jsonErr = nil;
        NSData *json = [NSJSONSerialization dataWithJSONObject:result options:opts error:&jsonErr];
        if (!json) {
            fprintf(stderr, "DockTileInspector: JSON serialization failed: %s\n", jsonErr.localizedDescription.UTF8String);
            return 1;
        }
        [NSFileHandle.fileHandleWithStandardOutput writeData:json];
        [NSFileHandle.fileHandleWithStandardOutput writeData:[@"\n" dataUsingEncoding:NSUTF8StringEncoding]];
        return 0;
    }
}
