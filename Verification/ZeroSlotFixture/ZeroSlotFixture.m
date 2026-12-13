// Minimal, harmless, non-activating Cocoa test host for Dock zero-slot verification.
// Starts with 0 windows, uses NSApplicationActivationPolicyRegular, never steals focus,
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

@interface ZeroSlotFixtureDelegate : NSObject <NSApplicationDelegate, NSWindowDelegate>
- (instancetype)initWithSocketPath:(NSString *)socketPath defaultTitle:(NSString *)defaultTitle;
@end

@implementation ZeroSlotFixtureDelegate {
    NSString *_socketPath;
    NSString *_defaultTitle;
    NSMutableArray<NSWindow *> *_windows;
    NSUInteger _windowSeq;
    int _listenFd;
    BOOL _ownsSocket;
    dispatch_source_t _acceptSource;
    dispatch_source_t _termSource;
    dispatch_source_t _intSource;
}

- (instancetype)initWithSocketPath:(NSString *)socketPath defaultTitle:(NSString *)defaultTitle {
    if ((self = [super init])) {
        _socketPath = [socketPath copy];
        _defaultTitle = [defaultTitle copy];
        _windows = [NSMutableArray new];
        _listenFd = -1;
    }
    return self;
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    return NO;
}

- (void)windowWillClose:(NSNotification *)notification {
    NSWindow *w = notification.object;
    if ([w isKindOfClass:NSWindow.class]) {
        [_windows removeObjectIdenticalTo:w];
    }
}

- (NSMutableDictionary *)baseStatusForCommand:(NSString *)cmd ok:(BOOL)ok {
    NSUInteger minimized = 0;
    NSUInteger visible = 0;
    NSMutableArray<NSNumber *> *ids = [NSMutableArray arrayWithCapacity:_windows.count];
    for (NSWindow *w in _windows) {
        [ids addObject:@(w.windowNumber)];
        if (w.isMiniaturized) {
            minimized++;
        } else if (w.isVisible) {
            visible++;
        }
    }
    return [@{
        @"ok": ok ? @YES : @NO,
        @"command": cmd ?: @"status",
        @"running": @YES,
        @"pid": @(getpid()),
        @"bundleId": NSBundle.mainBundle.bundleIdentifier ?: @"",
        @"activationPolicy": policyName(NSApp.activationPolicy),
        @"windowCount": @(_windows.count),
        @"minimizedCount": @(minimized),
        @"visibleCount": @(visible),
        @"windowIds": ids,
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
    NSArray<NSWindow *> *snapshot = [_windows copy];
    for (NSWindow *w in snapshot) {
        w.delegate = nil;
        [w close];
    }
    [_windows removeAllObjects];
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
        [strongSelf closeAllWindowsInternal];
        [strongSelf cleanupSocket];
        [NSApp terminate:nil];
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
    NSString *requestedTitle = nil;
    if ([line hasPrefix:@"{"]) {
        NSData *raw = [line dataUsingEncoding:NSUTF8StringEncoding];
        id parsed = raw ? [NSJSONSerialization JSONObjectWithData:raw options:0 error:nil] : nil;
        if ([parsed isKindOfClass:NSDictionary.class]) {
            id c = parsed[@"cmd"];
            if ([c isKindOfClass:NSString.class]) cmd = c;
            id t = parsed[@"title"];
            if ([t isKindOfClass:NSString.class] && [t length] > 0) requestedTitle = t;
        }
    }

    if ([cmd isEqualToString:@"status"]) {
        sendJSONAndClose(clientFd, [self baseStatusForCommand:@"status" ok:YES]);
        return;
    }

    if ([cmd isEqualToString:@"open-window"]) {
        NSUInteger seq = ++_windowSeq;
        NSRect frame = NSMakeRect(120 + (CGFloat)((seq - 1) % 6) * 28.0,
                                  140 + (CGFloat)((seq - 1) % 6) * 24.0,
                                  320.0, 140.0);
        NSWindowStyleMask style = NSWindowStyleMaskTitled |
                                  NSWindowStyleMaskClosable |
                                  NSWindowStyleMaskMiniaturizable |
                                  NSWindowStyleMaskResizable;
        NSWindow *w = [[NSWindow alloc] initWithContentRect:frame
                                                  styleMask:style
                                                    backing:NSBackingStoreBuffered
                                                      defer:NO];
        w.releasedWhenClosed = NO;
        w.delegate = self;
        w.collectionBehavior = NSWindowCollectionBehaviorDefault;
        w.title = requestedTitle ?: (_defaultTitle.length > 0
            ? [NSString stringWithFormat:@"%@ %lu", _defaultTitle, (unsigned long)seq]
            : [NSString stringWithFormat:@"ZeroSlotFixture Window %lu", (unsigned long)seq]);
        NSTextField *label = [NSTextField labelWithString:@"ZeroSlotFixture (non-activating test host)"];
        label.frame = NSMakeRect(16, 56, 288, 24);
        [w.contentView addSubview:label];
        [_windows addObject:w];
        // Strictly non-activating: order behind other windows without stealing foreground focus.
        [w orderBack:nil];
        NSMutableDictionary *resp = [self baseStatusForCommand:@"open-window" ok:YES];
        resp[@"windowId"] = @(w.windowNumber);
        resp[@"windowTitle"] = w.title ?: @"";
        sendJSONAndClose(clientFd, resp);
        return;
    }

    if ([cmd isEqualToString:@"minimize-window"]) {
        if (_windows.count == 0) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"minimize-window" ok:NO];
            resp[@"error"] = @"no_window_to_minimize";
            sendJSONAndClose(clientFd, resp);
            return;
        }
        NSWindow *target = nil;
        for (NSWindow *w in [_windows reverseObjectEnumerator]) {
            if (!w.isMiniaturized) {
                target = w;
                break;
            }
        }
        if (!target) {
            NSMutableDictionary *resp = [self baseStatusForCommand:@"minimize-window" ok:YES];
            resp[@"alreadyMinimized"] = @YES;
            resp[@"windowId"] = @(_windows.lastObject.windowNumber);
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
            resp[@"windowId"] = @(target.windowNumber);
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

    if ([cmd isEqualToString:@"close-windows"]) {
        NSUInteger closedCount = _windows.count;
        [self closeAllWindowsInternal];
        NSMutableDictionary *resp = [self baseStatusForCommand:@"close-windows" ok:YES];
        resp[@"closedCount"] = @(closedCount);
        sendJSONAndClose(clientFd, resp);
        return;
    }

    if ([cmd isEqualToString:@"quit"]) {
        [self closeAllWindowsInternal];
        NSMutableDictionary *resp = [self baseStatusForCommand:@"quit" ok:YES];
        resp[@"quitting"] = @YES;
        sendJSONAndClose(clientFd, resp);
        [self cleanupSocket];
        dispatch_async(dispatch_get_main_queue(), ^{
            [NSApp terminate:nil];
        });
        return;
    }

    NSMutableDictionary *resp = [self baseStatusForCommand:cmd ok:NO];
    resp[@"error"] = @"unknown_command";
    sendJSONAndClose(clientFd, resp);
}

@end

int main(int argc, const char **argv) {
    @autoreleasepool {
        NSString *socketPath = @"/tmp/ew-zero-slot-fixture.sock";
        NSString *defaultTitle = @"ZeroSlotFixture Window";
        for (int i = 1; i < argc; ++i) {
            if (strcmp(argv[i], "--socket") == 0 && i + 1 < argc) {
                socketPath = [NSString stringWithUTF8String:argv[++i]];
            } else if (strcmp(argv[i], "--title") == 0 && i + 1 < argc) {
                defaultTitle = [NSString stringWithUTF8String:argv[++i]];
            } else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
                printf("Usage: ZeroSlotFixture [--socket PATH] [--title PREFIX]\n");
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
