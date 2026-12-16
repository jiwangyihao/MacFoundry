// Minimal, harmless, non-activating Cocoa test host for Dock zero-slot verification.
// Starts with 0 windows, uses NSApplicationActivationPolicyRegular, never steals focus
// on window creation, supports named multi-window operations and native fullscreen transitions,
// and serves deterministic newline-delimited commands over a local UNIX domain socket.
#import <AppKit/AppKit.h>
#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

static BOOL writeAll(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = write(fd, p + sent, len - sent);
        if (n < 0) {
            if (errno == EINTR) continue;
            return NO;
        }
        if (n == 0) return NO;
        sent += (size_t)n;
    }
    return YES;
}

static void sendJSONAndClose(int fd, NSDictionary *payload) {
    NSError *err = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:NSJSONWritingSortedKeys error:&err];
    if (data) {
        writeAll(fd, data.bytes, data.length);
        writeAll(fd, "\n", 1);
    } else {
        const char *fallback = "{\"ok\":false,\"error\":\"json_encode_failed\"}\n";
        writeAll(fd, fallback, strlen(fallback));
    }
    close(fd);
}

static NSString *policyName(NSApplicationActivationPolicy policy) {
    switch (policy) {
        case NSApplicationActivationPolicyRegular: return @"regular";
        case NSApplicationActivationPolicyAccessory: return @"accessory";
        case NSApplicationActivationPolicyProhibited: return @"prohibited";
    }
    return @"unknown";
}

static BOOL windowIsFullscreen(NSWindow *w) {
    return (w.styleMask & NSWindowStyleMaskFullScreen) != 0;
}

@interface EWOffscreenWindow : NSWindow
@end

@implementation EWOffscreenWindow
- (NSRect)constrainFrameRect:(NSRect)frameRect toScreen:(NSScreen *)screen {
    return frameRect;
}
@end

@interface EWManagedWindow : NSObject
@property(copy) NSString *windowId;
@property(strong) NSWindow *window;
@end

@implementation EWManagedWindow
@end

@interface ZeroSlotFixtureDelegate : NSObject <NSApplicationDelegate, NSWindowDelegate>
- (instancetype)initWithSocketPath:(NSString *)socketPath defaultTitle:(NSString *)defaultTitle;
@end

@implementation ZeroSlotFixtureDelegate {
    NSString *_socketPath;
    NSString *_defaultTitle;
    NSMutableArray<EWManagedWindow *> *_entries;
    NSMutableDictionary<NSValue *, void (^)(NSString *)> *_fullscreenFailHandlers;
    NSUInteger _windowSeq;
    int _listenFd;
    BOOL _ownsSocket;
    BOOL _shuttingDown;
    dispatch_source_t _acceptSource;
    dispatch_source_t _termSource;
    dispatch_source_t _intSource;
}

- (instancetype)initWithSocketPath:(NSString *)socketPath defaultTitle:(NSString *)defaultTitle {
    if ((self = [super init])) {
        _socketPath = [socketPath copy];
        _defaultTitle = [defaultTitle copy];
        _entries = [NSMutableArray new];
        _fullscreenFailHandlers = [NSMutableDictionary new];
        _listenFd = -1;
    }
    return self;
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    return NO;
}

- (void)windowDidFailToEnterFullScreen:(NSWindow *)window {
    NSValue *key = [NSValue valueWithNonretainedObject:window];
    void (^handler)(NSString *) = _fullscreenFailHandlers[key];
    if (handler) handler(@"enter_fullscreen_failed");
}

- (void)windowDidFailToExitFullScreen:(NSWindow *)window {
    NSValue *key = [NSValue valueWithNonretainedObject:window];
    void (^handler)(NSString *) = _fullscreenFailHandlers[key];
    if (handler) handler(@"exit_fullscreen_failed");
}

- (EWManagedWindow *)entryForId:(NSString *)windowId {
    if (windowId.length == 0) return nil;
    for (EWManagedWindow *entry in _entries) {
        if ([entry.windowId isEqualToString:windowId]) {
            return entry;
        }
    }
    return nil;
}

- (NSString *)nextDefaultWindowId {
    for (NSUInteger n = 1; n < 100000; ++n) {
        NSString *candidate = [NSString stringWithFormat:@"w%lu", (unsigned long)n];
        if (![self entryForId:candidate]) {
            return candidate;
        }
    }
    return [NSString stringWithFormat:@"w%lu", (unsigned long)(++_windowSeq)];
}

- (void)windowWillClose:(NSNotification *)notification {
    NSWindow *w = notification.object;
    if (![w isKindOfClass:NSWindow.class]) return;
    for (NSUInteger i = 0; i < _entries.count; ++i) {
        if (_entries[i].window == w) {
            [_entries removeObjectAtIndex:i];
            break;
        }
    }
}

- (NSMutableDictionary *)baseStatusForCommand:(NSString *)cmd ok:(BOOL)ok {
    NSUInteger minimized = 0;
    NSUInteger fullscreen = 0;
    NSUInteger visible = 0;
    NSMutableArray<NSNumber *> *ids = [NSMutableArray arrayWithCapacity:_entries.count];
    NSMutableArray<NSDictionary *> *windows = [NSMutableArray arrayWithCapacity:_entries.count];
    for (EWManagedWindow *entry in _entries) {
        NSWindow *w = entry.window;
        BOOL isMin = w.isMiniaturized;
        BOOL isFS = windowIsFullscreen(w);
        BOOL isVis = w.isVisible && !isMin;
        BOOL onActive = w.isOnActiveSpace;
        if (isMin) minimized++;
        if (isFS) fullscreen++;
        if (isVis) visible++;
        [ids addObject:@(w.windowNumber)];
        [windows addObject:@{
            @"id": entry.windowId,
            @"windowNumber": @(w.windowNumber),
            @"title": w.title ?: @"",
            @"minimized": isMin ? @YES : @NO,
            @"isFullscreen": isFS ? @YES : @NO,
            @"onActiveSpace": onActive ? @YES : @NO,
            @"visible": isVis ? @YES : @NO,
        }];
    }
    return [@{
        @"ok": ok ? @YES : @NO,
        @"command": cmd ?: @"status",
        @"running": @YES,
        @"pid": @(getpid()),
        @"bundleId": NSBundle.mainBundle.bundleIdentifier ?: @"",
        @"activationPolicy": policyName(NSApp.activationPolicy),
        @"appHidden": NSApp.isHidden ? @YES : @NO,
        @"windowCount": @(_entries.count),
        @"minimizedCount": @(minimized),
        @"fullscreenCount": @(fullscreen),
        @"visibleCount": @(visible),
        @"windowIds": ids,
        @"windows": windows,
        @"socket": _socketPath ?: @"",
    } mutableCopy];
}

- (void)cleanupSocket {
    if (_acceptSource) {
        dispatch_source_cancel(_acceptSource);
        _acceptSource = nil;
    }
    if (_listenFd >= 0) {
        close(_listenFd);
        _listenFd = -1;
    }
    if (_ownsSocket && _socketPath.length > 0) {
        unlink(_socketPath.fileSystemRepresentation);
        _ownsSocket = NO;
    }
}

- (void)closeAllWindowsInternal {
    NSArray<EWManagedWindow *> *snapshot = [_entries copy];
    for (EWManagedWindow *entry in snapshot) {
        entry.window.delegate = nil;
        [entry.window close];
    }
    [_entries removeAllObjects];
}

- (void)transitionWindow:(NSWindow *)target
            toFullscreen:(BOOL)wantFullscreen
              completion:(void (^)(BOOL ok, NSString * _Nullable errCode))completion {
    if (windowIsFullscreen(target) == wantFullscreen) {
        completion(YES, nil);
        return;
    }
    __block BOOL done = NO;
    __block id okObserver = nil;
    __block dispatch_source_t pollTimer = nil;
    NSValue *winKey = [NSValue valueWithNonretainedObject:target];
    double deadline = NSProcessInfo.processInfo.systemUptime + 6.0;

    void (^finish)(BOOL, NSString *) = ^(BOOL ok, NSString *errCode) {
        if (done) return;
        done = YES;
        [self->_fullscreenFailHandlers removeObjectForKey:winKey];
        if (pollTimer) {
            dispatch_source_cancel(pollTimer);
            pollTimer = nil;
        }
        if (okObserver) {
            [NSNotificationCenter.defaultCenter removeObserver:okObserver];
            okObserver = nil;
        }
        completion(ok, errCode);
    };

    NSNotificationName okName = wantFullscreen ? NSWindowDidEnterFullScreenNotification : NSWindowDidExitFullScreenNotification;
    _fullscreenFailHandlers[winKey] = ^(NSString *errCode) {
        finish(NO, errCode);
    };
    okObserver = [NSNotificationCenter.defaultCenter addObserverForName:okName
                                                                 object:target
                                                                  queue:NSOperationQueue.mainQueue
                                                             usingBlock:^(__unused NSNotification *note) {
        finish(YES, nil);
    }];
    pollTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    dispatch_source_set_timer(pollTimer, dispatch_time(DISPATCH_TIME_NOW, 50 * NSEC_PER_MSEC), 50 * NSEC_PER_MSEC, 15 * NSEC_PER_MSEC);
    dispatch_source_set_event_handler(pollTimer, ^{
        if (windowIsFullscreen(target) == wantFullscreen) {
            finish(YES, nil);
        } else if (NSProcessInfo.processInfo.systemUptime >= deadline) {
            finish(NO, wantFullscreen ? @"enter_fullscreen_timeout" : @"exit_fullscreen_timeout");
        }
    });
    dispatch_resume(pollTimer);
    [target toggleFullScreen:nil];
    if (windowIsFullscreen(target) == wantFullscreen) {
        finish(YES, nil);
    }
}

- (void)exitFullscreenQueue:(NSArray<NSWindow *> *)queue
                      index:(NSUInteger)index
                     exited:(NSUInteger)exited
                 completion:(void (^)(NSUInteger exitedCount))completion {
    if (index >= queue.count) {
        completion(exited);
        return;
    }
    NSWindow *w = queue[index];
    if (!windowIsFullscreen(w)) {
        [self exitFullscreenQueue:queue index:index + 1 exited:exited completion:completion];
        return;
    }
    [self transitionWindow:w toFullscreen:NO completion:^(BOOL ok, __unused NSString *errCode) {
        [self exitFullscreenQueue:queue index:index + 1 exited:(exited + (ok ? 1 : 0)) completion:completion];
    }];
}

- (void)exitAllFullscreenThen:(void (^)(NSUInteger exitedCount))completion {
    NSMutableArray<NSWindow *> *fsWindows = [NSMutableArray new];
    for (EWManagedWindow *entry in _entries) {
        if (windowIsFullscreen(entry.window)) {
            [fsWindows addObject:entry.window];
        }
    }
    if (fsWindows.count == 0) {
        completion(0);
        return;
    }
    [self exitFullscreenQueue:fsWindows index:0 exited:0 completion:completion];
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    [self closeAllWindowsInternal];
    [self cleanupSocket];
}

- (BOOL)startSocketServer {
    const char *path = _socketPath.fileSystemRepresentation;
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    if (!path || strlen(path) == 0 || strlen(path) >= sizeof(addr.sun_path)) {
        fprintf(stderr, "ZeroSlotFixture: invalid or overly long socket path\n");
        return NO;
    }
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, path, sizeof(addr.sun_path) - 1);

    struct stat st;
    if (lstat(path, &st) == 0) {
        if (!S_ISSOCK(st.st_mode)) {
            fprintf(stderr, "ZeroSlotFixture: existing path is not a UNIX socket: %s\n", path);
            return NO;
        }
        int probe = socket(AF_UNIX, SOCK_STREAM, 0);
        if (probe >= 0) {
            int rc = connect(probe, (struct sockaddr *)&addr, (socklen_t)sizeof(addr));
            close(probe);
            if (rc == 0) {
                fprintf(stderr, "ZeroSlotFixture: socket already active: %s\n", path);
                return NO;
            }
        }
        if (unlink(path) != 0 && errno != ENOENT) {
            fprintf(stderr, "ZeroSlotFixture: failed to unlink stale socket %s: %s\n", path, strerror(errno));
            return NO;
        }
    }

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        fprintf(stderr, "ZeroSlotFixture: socket() failed: %s\n", strerror(errno));
        return NO;
    }
    if (bind(fd, (struct sockaddr *)&addr, (socklen_t)sizeof(addr)) != 0) {
        fprintf(stderr, "ZeroSlotFixture: bind(%s) failed: %s\n", path, strerror(errno));
        close(fd);
        return NO;
    }
    chmod(path, 0600);
    if (listen(fd, 16) != 0) {
        fprintf(stderr, "ZeroSlotFixture: listen() failed: %s\n", strerror(errno));
        close(fd);
        unlink(path);
        return NO;
    }
    _listenFd = fd;
    _ownsSocket = YES;

    _acceptSource = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, (uintptr_t)_listenFd, 0, dispatch_get_main_queue());
    __weak typeof(self) weakSelf = self;
    dispatch_source_set_event_handler(_acceptSource, ^{
        __strong typeof(self) strongSelf = weakSelf;
        if (!strongSelf || strongSelf->_listenFd < 0) return;
        int clientFd = accept(strongSelf->_listenFd, NULL, NULL);
        if (clientFd < 0) return;
        struct timeval tv;
        tv.tv_sec = 2;
        tv.tv_usec = 0;
        setsockopt(clientFd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        setsockopt(clientFd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            char buf[4096];
            size_t total = 0;
            while (total + 1 < sizeof(buf)) {
                ssize_t n = read(clientFd, buf + total, 1);
                if (n < 0) {
                    if (errno == EINTR) continue;
                    break;
                }
                if (n == 0) break;
                if (buf[total] == '\n') break;
                total += (size_t)n;
            }
            buf[total] = '\0';
            NSString *line = [[NSString stringWithUTF8String:buf] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
            dispatch_async(dispatch_get_main_queue(), ^{
                [strongSelf handleCommandLine:line ?: @"" clientFd:clientFd];
            });
        });
    });
    dispatch_resume(_acceptSource);
    return YES;
}

- (void)setupSignalHandlers {
    signal(SIGPIPE, SIG_IGN);
    signal(SIGTERM, SIG_IGN);
    signal(SIGINT, SIG_IGN);
    __weak typeof(self) weakSelf = self;
    dispatch_block_t shutdownBlock = ^{
        __strong typeof(self) strongSelf = weakSelf;
        if (!strongSelf) exit(0);
        if (strongSelf->_shuttingDown) return;
        strongSelf->_shuttingDown = YES;
        [strongSelf exitAllFullscreenThen:^(__unused NSUInteger exitedCount) {
            [strongSelf closeAllWindowsInternal];
            [strongSelf cleanupSocket];
            [NSApp terminate:nil];
        }];
    };
    _termSource = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(_termSource, shutdownBlock);
    dispatch_resume(_termSource);
    _intSource = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(_intSource, shutdownBlock);
    dispatch_resume(_intSource);
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    if (NSApp.activationPolicy != NSApplicationActivationPolicyRegular) {
        fprintf(stderr, "ZeroSlotFixture: expected regular activation policy, got %ld\n", (long)NSApp.activationPolicy);
        exit(3);
    }
    [self setupSignalHandlers];
    if (![self startSocketServer]) {
        exit(4);
    }
}

- (void)handleCommandLine:(NSString *)line clientFd:(int)clientFd {
    NSString *cmd = line;
    NSString *requestedId = nil;
    NSString *requestedTitle = nil;
    NSString *requestedKind = @"standard";
    if ([line hasPrefix:@"{"]) {
        NSData *raw = [line dataUsingEncoding:NSUTF8StringEncoding];
        id parsed = raw ? [NSJSONSerialization JSONObjectWithData:raw options:0 error:nil] : nil;
        if ([parsed isKindOfClass:NSDictionary.class]) {
            id c = parsed[@"cmd"];
            if ([c isKindOfClass:NSString.class]) cmd = c;
            id wid = parsed[@"id"];
            if ([wid isKindOfClass:NSString.class] && [wid length] > 0) requestedId = wid;
            id t = parsed[@"title"];
            if ([t isKindOfClass:NSString.class] && [t length] > 0) requestedTitle = t;
            id kind = parsed[@"kind"];
            if ([kind isKindOfClass:NSString.class]) requestedKind = kind;
        }
    }

    if ([cmd isEqualToString:@"status"]) {
        sendJSONAndClose(clientFd, [self baseStatusForCommand:@"status" ok:YES]);
        return;
    }

    if ([cmd isEqualToString:@"open-window"]) {
        NSString *winId = nil;
        if (requestedId.length > 0) {
            if ([self entryForId:requestedId]) {
                NSMutableDictionary *resp = [self baseStatusForCommand:@"open-window" ok:NO];
                resp[@"id"] = requestedId;
                resp[@"error"] = @"window_id_already_exists";
                sendJSONAndClose(clientFd, resp);
                return;
            }
            winId = requestedId;
        } else {
            winId = [self nextDefaultWindowId];
        }
        NSUInteger seq = ++_windowSeq;
        NSRect frame = NSMakeRect(120 + (CGFloat)((seq - 1) % 6) * 28.0,
                                  140 + (CGFloat)((seq - 1) % 6) * 24.0,
                                  320.0, 140.0);
        NSWindowStyleMask style = NSWindowStyleMaskTitled |
                                  NSWindowStyleMaskClosable |
                                  NSWindowStyleMaskMiniaturizable |
                                  NSWindowStyleMaskResizable;
        BOOL auxiliary = [requestedKind isEqualToString:@"auxiliary"];
        if (auxiliary) style |= NSWindowStyleMaskUtilityWindow;
        Class windowClass = auxiliary ? NSPanel.class : ([requestedKind isEqualToString:@"offscreen"] ? EWOffscreenWindow.class : NSWindow.class);
        NSWindow *w = [[windowClass alloc] initWithContentRect:frame
                                                  styleMask:style
                                                    backing:NSBackingStoreBuffered
                                                      defer:NO];
        w.releasedWhenClosed = NO;
        w.delegate = self;
        w.collectionBehavior = NSWindowCollectionBehaviorFullScreenPrimary;
        if (auxiliary) {
            NSPanel *panel = (NSPanel *)w;
            panel.floatingPanel = YES;
            panel.hidesOnDeactivate = NO;
            panel.level = NSNormalWindowLevel;
        }
        if ([requestedKind isEqualToString:@"invisible"]) w.alphaValue = 0.0;
        NSString *prefix = _defaultTitle.length > 0 ? _defaultTitle : @"ZeroSlotFixture Window";
        w.title = requestedTitle ?: [NSString stringWithFormat:@"%@ (%@)", prefix, winId];
        NSString *labelText = [NSString stringWithFormat:@"%@ [%@] (non-activating)", prefix, winId];
        NSTextField *label = [NSTextField labelWithString:labelText];
        label.frame = NSMakeRect(16, 56, 288, 24);
        [w.contentView addSubview:label];

        EWManagedWindow *entry = [EWManagedWindow new];
        entry.windowId = winId;
        entry.window = w;
        [_entries addObject:entry];
        // Strictly non-activating: order behind other windows without stealing foreground focus.
        [w orderBack:nil];
        if ([requestedKind isEqualToString:@"offscreen"]) {
            NSRect screen = NSScreen.screens.firstObject.frame;
            [w setFrameOrigin:NSMakePoint(NSMaxX(screen) + 1024.0, NSMaxY(screen) + 1024.0)];
        }

        NSMutableDictionary *resp = [self baseStatusForCommand:@"open-window" ok:YES];
        resp[@"id"] = winId;
        resp[@"windowId"] = @(w.windowNumber);
        resp[@"windowNumber"] = @(w.windowNumber);
        resp[@"windowTitle"] = w.title ?: @"";
        sendJSONAndClose(clientFd, resp);
        return;
    }

    if ([cmd isEqualToString:@"close-window"]) {
        if (requestedId.length == 0) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"close-window" ok:NO];
            resp[@"error"] = @"missing_window_id";
            sendJSONAndClose(clientFd, resp);
            return;
        }
        EWManagedWindow *entry = [self entryForId:requestedId];
        if (!entry) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"close-window" ok:NO];
            resp[@"id"] = requestedId;
            resp[@"error"] = @"window_not_found";
            sendJSONAndClose(clientFd, resp);
            return;
        }
        NSWindow *target = entry.window;
        NSInteger winNum = target.windowNumber;
        [self transitionWindow:target toFullscreen:NO completion:^(__unused BOOL ok, __unused NSString *errCode) {
            target.delegate = nil;
            [target close];
            [self->_entries removeObjectIdenticalTo:entry];
            NSMutableDictionary *resp = [self baseStatusForCommand:@"close-window" ok:YES];
            resp[@"id"] = requestedId;
            resp[@"windowId"] = @(winNum);
            resp[@"windowNumber"] = @(winNum);
            resp[@"closedCount"] = @1;
            sendJSONAndClose(clientFd, resp);
        }];
        return;
    }

    if ([cmd isEqualToString:@"minimize-window"]) {
        if (_entries.count == 0) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"minimize-window" ok:NO];
            resp[@"error"] = @"no_window_to_minimize";
            sendJSONAndClose(clientFd, resp);
            return;
        }
        EWManagedWindow *entry = nil;
        if (requestedId.length > 0) {
            entry = [self entryForId:requestedId];
            if (!entry) {
                NSMutableDictionary *resp = [self baseStatusForCommand:@"minimize-window" ok:NO];
                resp[@"id"] = requestedId;
                resp[@"error"] = @"window_not_found";
                sendJSONAndClose(clientFd, resp);
                return;
            }
        } else {
            for (EWManagedWindow *candidate in [_entries reverseObjectEnumerator]) {
                if (!candidate.window.isMiniaturized) {
                    entry = candidate;
                    break;
                }
            }
            if (!entry) {
                EWManagedWindow *last = _entries.lastObject;
                NSMutableDictionary *resp = [self baseStatusForCommand:@"minimize-window" ok:YES];
                resp[@"alreadyMinimized"] = @YES;
                resp[@"id"] = last.windowId;
                resp[@"windowId"] = @(last.window.windowNumber);
                resp[@"windowNumber"] = @(last.window.windowNumber);
                sendJSONAndClose(clientFd, resp);
                return;
            }
        }
        NSWindow *target = entry.window;
        if (target.isMiniaturized) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"minimize-window" ok:YES];
            resp[@"alreadyMinimized"] = @YES;
            resp[@"id"] = entry.windowId;
            resp[@"windowId"] = @(target.windowNumber);
            resp[@"windowNumber"] = @(target.windowNumber);
            sendJSONAndClose(clientFd, resp);
            return;
        }
        if (windowIsFullscreen(target)) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"minimize-window" ok:NO];
            resp[@"id"] = entry.windowId;
            resp[@"error"] = @"window_is_fullscreen";
            sendJSONAndClose(clientFd, resp);
            return;
        }

        __block BOOL replied = NO;
        __block id observer = nil;
        __block dispatch_source_t pollTimer = nil;
        double deadline = NSProcessInfo.processInfo.systemUptime + 3.5;

        void (^finish)(void) = ^{
            if (replied) return;
            replied = YES;
            if (pollTimer) {
                dispatch_source_cancel(pollTimer);
                pollTimer = nil;
            }
            if (observer) {
                [NSNotificationCenter.defaultCenter removeObserver:observer];
                observer = nil;
            }
            BOOL ok = target.isMiniaturized;
            NSMutableDictionary *resp = [self baseStatusForCommand:@"minimize-window" ok:ok];
            resp[@"id"] = entry.windowId;
            resp[@"windowId"] = @(target.windowNumber);
            resp[@"windowNumber"] = @(target.windowNumber);
            if (!ok) resp[@"error"] = @"minimize_timeout";
            sendJSONAndClose(clientFd, resp);
        };

        observer = [NSNotificationCenter.defaultCenter addObserverForName:NSWindowDidMiniaturizeNotification
                                                                   object:target
                                                                    queue:NSOperationQueue.mainQueue
                                                               usingBlock:^(__unused NSNotification *note) {
            finish();
        }];
        pollTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
        dispatch_source_set_timer(pollTimer, dispatch_time(DISPATCH_TIME_NOW, 40 * NSEC_PER_MSEC), 40 * NSEC_PER_MSEC, 10 * NSEC_PER_MSEC);
        dispatch_source_set_event_handler(pollTimer, ^{
            if (target.isMiniaturized || NSProcessInfo.processInfo.systemUptime >= deadline) {
                finish();
            }
        });
        dispatch_resume(pollTimer);
        [target miniaturize:nil];
        if (target.isMiniaturized) {
            finish();
        }
        return;
    }

    if ([cmd isEqualToString:@"unminimize-window"]) {
        if (_entries.count == 0) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"unminimize-window" ok:NO];
            resp[@"error"] = @"no_window_to_unminimize";
            sendJSONAndClose(clientFd, resp);
            return;
        }
        EWManagedWindow *entry = nil;
        if (requestedId.length > 0) {
            entry = [self entryForId:requestedId];
            if (!entry) {
                NSMutableDictionary *resp = [self baseStatusForCommand:@"unminimize-window" ok:NO];
                resp[@"id"] = requestedId;
                resp[@"error"] = @"window_not_found";
                sendJSONAndClose(clientFd, resp);
                return;
            }
        } else {
            for (EWManagedWindow *candidate in [_entries reverseObjectEnumerator]) {
                if (candidate.window.isMiniaturized) {
                    entry = candidate;
                    break;
                }
            }
            if (!entry) {
                EWManagedWindow *last = _entries.lastObject;
                NSMutableDictionary *resp = [self baseStatusForCommand:@"unminimize-window" ok:YES];
                resp[@"alreadyVisible"] = @YES;
                resp[@"id"] = last.windowId;
                resp[@"windowId"] = @(last.window.windowNumber);
                resp[@"windowNumber"] = @(last.window.windowNumber);
                sendJSONAndClose(clientFd, resp);
                return;
            }
        }
        NSWindow *target = entry.window;
        if (!target.isMiniaturized) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"unminimize-window" ok:YES];
            resp[@"alreadyVisible"] = @YES;
            resp[@"id"] = entry.windowId;
            resp[@"windowId"] = @(target.windowNumber);
            resp[@"windowNumber"] = @(target.windowNumber);
            sendJSONAndClose(clientFd, resp);
            return;
        }

        __block BOOL replied = NO;
        __block id observer = nil;
        __block dispatch_source_t pollTimer = nil;
        double deadline = NSProcessInfo.processInfo.systemUptime + 3.5;

        void (^finish)(void) = ^{
            if (replied) return;
            replied = YES;
            if (pollTimer) {
                dispatch_source_cancel(pollTimer);
                pollTimer = nil;
            }
            if (observer) {
                [NSNotificationCenter.defaultCenter removeObserver:observer];
                observer = nil;
            }
            if (!target.isMiniaturized) {
                [target orderBack:nil];
            }
            BOOL ok = !target.isMiniaturized;
            NSMutableDictionary *resp = [self baseStatusForCommand:@"unminimize-window" ok:ok];
            resp[@"id"] = entry.windowId;
            resp[@"windowId"] = @(target.windowNumber);
            resp[@"windowNumber"] = @(target.windowNumber);
            if (!ok) resp[@"error"] = @"unminimize_timeout";
            sendJSONAndClose(clientFd, resp);
        };

        observer = [NSNotificationCenter.defaultCenter addObserverForName:NSWindowDidDeminiaturizeNotification
                                                                   object:target
                                                                    queue:NSOperationQueue.mainQueue
                                                               usingBlock:^(__unused NSNotification *note) {
            finish();
        }];
        pollTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
        dispatch_source_set_timer(pollTimer, dispatch_time(DISPATCH_TIME_NOW, 40 * NSEC_PER_MSEC), 40 * NSEC_PER_MSEC, 10 * NSEC_PER_MSEC);
        dispatch_source_set_event_handler(pollTimer, ^{
            if (!target.isMiniaturized || NSProcessInfo.processInfo.systemUptime >= deadline) {
                finish();
            }
        });
        dispatch_resume(pollTimer);
        [target deminiaturize:nil];
        if (!target.isMiniaturized) {
            finish();
        }
        return;
    }

    if ([cmd isEqualToString:@"enter-fullscreen"] || [cmd isEqualToString:@"exit-fullscreen"]) {
        BOOL wantFullscreen = [cmd isEqualToString:@"enter-fullscreen"];
        if (requestedId.length == 0) {
            NSMutableDictionary *resp = [self baseStatusForCommand:cmd ok:NO];
            resp[@"error"] = @"missing_window_id";
            sendJSONAndClose(clientFd, resp);
            return;
        }
        EWManagedWindow *entry = [self entryForId:requestedId];
        if (!entry) {
            NSMutableDictionary *resp = [self baseStatusForCommand:cmd ok:NO];
            resp[@"id"] = requestedId;
            resp[@"error"] = @"window_not_found";
            sendJSONAndClose(clientFd, resp);
            return;
        }
        NSWindow *target = entry.window;
        if (wantFullscreen && target.isMiniaturized) {
            NSMutableDictionary *resp = [self baseStatusForCommand:cmd ok:NO];
            resp[@"id"] = entry.windowId;
            resp[@"error"] = @"window_is_minimized";
            sendJSONAndClose(clientFd, resp);
            return;
        }
        if (windowIsFullscreen(target) == wantFullscreen) {
            NSMutableDictionary *resp = [self baseStatusForCommand:cmd ok:YES];
            resp[wantFullscreen ? @"alreadyFullscreen" : @"alreadyWindowed"] = @YES;
            resp[@"id"] = entry.windowId;
            resp[@"windowId"] = @(target.windowNumber);
            resp[@"windowNumber"] = @(target.windowNumber);
            sendJSONAndClose(clientFd, resp);
            return;
        }
        [self transitionWindow:target toFullscreen:wantFullscreen completion:^(BOOL ok, NSString *errCode) {
            NSMutableDictionary *resp = [self baseStatusForCommand:cmd ok:ok];
            resp[@"id"] = entry.windowId;
            resp[@"windowId"] = @(target.windowNumber);
            resp[@"windowNumber"] = @(target.windowNumber);
            if (!ok && errCode) resp[@"error"] = errCode;
            sendJSONAndClose(clientFd, resp);
        }];
        return;
    }

    if ([cmd isEqualToString:@"hide-app"]) {
        if (NSApp.isHidden) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"hide-app" ok:YES];
            resp[@"alreadyHidden"] = @YES;
            sendJSONAndClose(clientFd, resp);
            return;
        }
        __block BOOL replied = NO;
        __block BOOL triedFallback = NO;
        __block id observer = nil;
        __block dispatch_source_t pollTimer = nil;
        double startTime = NSProcessInfo.processInfo.systemUptime;
        double deadline = startTime + 3.0;

        void (^finish)(void) = ^{
            if (replied) return;
            replied = YES;
            if (pollTimer) {
                dispatch_source_cancel(pollTimer);
                pollTimer = nil;
            }
            if (observer) {
                [NSNotificationCenter.defaultCenter removeObserver:observer];
                observer = nil;
            }
            BOOL ok = NSApp.isHidden;
            NSMutableDictionary *resp = [self baseStatusForCommand:@"hide-app" ok:ok];
            resp[@"usedRunningAppHideFallback"] = triedFallback ? @YES : @NO;
            if (!ok) resp[@"error"] = @"hide_app_timeout";
            sendJSONAndClose(clientFd, resp);
        };

        observer = [NSNotificationCenter.defaultCenter addObserverForName:NSApplicationDidHideNotification
                                                                   object:NSApp
                                                                    queue:NSOperationQueue.mainQueue
                                                               usingBlock:^(__unused NSNotification *note) {
            finish();
        }];
        pollTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
        dispatch_source_set_timer(pollTimer, dispatch_time(DISPATCH_TIME_NOW, 40 * NSEC_PER_MSEC), 40 * NSEC_PER_MSEC, 10 * NSEC_PER_MSEC);
        dispatch_source_set_event_handler(pollTimer, ^{
            double now = NSProcessInfo.processInfo.systemUptime;
            if (NSApp.isHidden) {
                finish();
                return;
            }
            if (!triedFallback && now >= startTime + 0.35) {
                triedFallback = YES;
                [[NSRunningApplication currentApplication] hide];
                if (NSApp.isHidden) {
                    finish();
                    return;
                }
            }
            if (now >= deadline) {
                finish();
            }
        });
        dispatch_resume(pollTimer);
        [NSApp hide:nil];
        if (NSApp.isHidden) {
            finish();
        }
        return;
    }

    if ([cmd isEqualToString:@"unhide-app"]) {
        if (!NSApp.isHidden) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"unhide-app" ok:YES];
            resp[@"alreadyVisible"] = @YES;
            sendJSONAndClose(clientFd, resp);
            return;
        }
        __block BOOL replied = NO;
        __block BOOL triedFallback = NO;
        __block id observer = nil;
        __block dispatch_source_t pollTimer = nil;
        double startTime = NSProcessInfo.processInfo.systemUptime;
        double deadline = startTime + 3.0;

        void (^finish)(void) = ^{
            if (replied) return;
            replied = YES;
            if (pollTimer) {
                dispatch_source_cancel(pollTimer);
                pollTimer = nil;
            }
            if (observer) {
                [NSNotificationCenter.defaultCenter removeObserver:observer];
                observer = nil;
            }
            BOOL ok = !NSApp.isHidden;
            NSMutableDictionary *resp = [self baseStatusForCommand:@"unhide-app" ok:ok];
            resp[@"usedRunningAppUnhideFallback"] = triedFallback ? @YES : @NO;
            if (!ok) resp[@"error"] = @"unhide_app_timeout";
            sendJSONAndClose(clientFd, resp);
        };

        observer = [NSNotificationCenter.defaultCenter addObserverForName:NSApplicationDidUnhideNotification
                                                                   object:NSApp
                                                                    queue:NSOperationQueue.mainQueue
                                                               usingBlock:^(__unused NSNotification *note) {
            finish();
        }];
        pollTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
        dispatch_source_set_timer(pollTimer, dispatch_time(DISPATCH_TIME_NOW, 40 * NSEC_PER_MSEC), 40 * NSEC_PER_MSEC, 10 * NSEC_PER_MSEC);
        dispatch_source_set_event_handler(pollTimer, ^{
            double now = NSProcessInfo.processInfo.systemUptime;
            if (!NSApp.isHidden) {
                finish();
                return;
            }
            if (!triedFallback && now >= startTime + 0.35) {
                triedFallback = YES;
                [[NSRunningApplication currentApplication] unhide];
                if (!NSApp.isHidden) {
                    finish();
                    return;
                }
            }
            if (now >= deadline) {
                finish();
            }
        });
        dispatch_resume(pollTimer);
        [NSApp unhideWithoutActivation];
        if (!NSApp.isHidden) {
            finish();
        }
        return;
    }

    if ([cmd isEqualToString:@"close-windows"]) {
        [self exitAllFullscreenThen:^(NSUInteger exitedCount) {
            NSUInteger closedCount = self->_entries.count;
            [self closeAllWindowsInternal];
            NSMutableDictionary *resp = [self baseStatusForCommand:@"close-windows" ok:YES];
            resp[@"closedCount"] = @(closedCount);
            resp[@"exitedFullscreenCount"] = @(exitedCount);
            sendJSONAndClose(clientFd, resp);
        }];
        return;
    }

    if ([cmd isEqualToString:@"quit"]) {
        if (_shuttingDown) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"quit" ok:YES];
            resp[@"quitting"] = @YES;
            sendJSONAndClose(clientFd, resp);
            return;
        }
        _shuttingDown = YES;
        [self exitAllFullscreenThen:^(NSUInteger exitedCount) {
            [self closeAllWindowsInternal];
            NSMutableDictionary *resp = [self baseStatusForCommand:@"quit" ok:YES];
            resp[@"quitting"] = @YES;
            resp[@"exitedFullscreenCount"] = @(exitedCount);
            sendJSONAndClose(clientFd, resp);
            [self cleanupSocket];
            dispatch_async(dispatch_get_main_queue(), ^{
                [NSApp terminate:nil];
            });
        }];
        return;
    }

    NSMutableDictionary *resp = [self baseStatusForCommand:cmd ok:NO];
    resp[@"error"] = @"unknown_command";
    sendJSONAndClose(clientFd, resp);
}

@end

int main(int argc, const char **argv) {
    @autoreleasepool {
        NSString *bundleId = NSBundle.mainBundle.bundleIdentifier ?: @"";
        BOOL isB = [bundleId isEqualToString:@"com.extensionworkbench.ZeroSlotFixtureB"];
        NSString *socketPath = isB ? @"/tmp/ew-zero-slot-fixture-b.sock" : @"/tmp/ew-zero-slot-fixture.sock";
        NSString *defaultTitle = isB ? @"ZeroSlotFixtureB Window" : @"ZeroSlotFixture Window";
        for (int i = 1; i < argc; ++i) {
            if (strcmp(argv[i], "--socket") == 0 && i + 1 < argc) {
                socketPath = [NSString stringWithUTF8String:argv[++i]];
            } else if (strcmp(argv[i], "--title") == 0 && i + 1 < argc) {
                defaultTitle = [NSString stringWithUTF8String:argv[++i]];
            } else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
                printf("Usage: %s [--socket PATH] [--title PREFIX]\n", isB ? "ZeroSlotFixtureB" : "ZeroSlotFixture");
                return 0;
            }
        }
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        __attribute__((objc_precise_lifetime)) ZeroSlotFixtureDelegate *delegate =
            [[ZeroSlotFixtureDelegate alloc] initWithSocketPath:socketPath defaultTitle:defaultTitle];
        app.delegate = delegate;
        [app run];
        return 0;
    }
}
