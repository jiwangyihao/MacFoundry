// Ordinary-user metadata observation; only an explicit permission request may prompt.
// No Apple Events, AX actions, screenshots, preference writes or injection.
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#include <dlfcn.h>
#include <unistd.h>
#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>
#include "SlotPolicy.hpp"
#include "AccessibilityCLI.hpp"

// NSWorkspace's notification has no Space ID. Use the live, read-only WindowServer metadata;
// refuse to infer an ID from the preferences file, menu contents, window titles or delayed events.
// Accept ordinary desktop Spaces (type == 0) and native fullscreen Spaces (type == 4);
// fail closed (return 0) on any other Space type (e.g. Mission Control/system) or unrecognized schema/display setup.
static uint64_t currentSpace() {
    using Connection = int32_t (*)(void);
    using CopyDisplays = CFArrayRef (*)(int32_t);
    static auto connection = reinterpret_cast<Connection>(dlsym(RTLD_DEFAULT, "CGSMainConnectionID"));
    static auto copy = reinterpret_cast<CopyDisplays>(dlsym(RTLD_DEFAULT, "CGSCopyManagedDisplaySpaces"));
    if (!connection || !copy || NSScreen.screens.count != 1) return 0;
    NSArray *displays = CFBridgingRelease(copy(connection()));
    if (![displays isKindOfClass:NSArray.class] || displays.count != 1) return 0;
    id display = displays.firstObject;
    if (![display isKindOfClass:NSDictionary.class]) return 0;
    id space = display[@"Current Space"];
    if (![space isKindOfClass:NSDictionary.class]) return 0;
    id number = space[@"ManagedSpaceID"], type = space[@"type"];
    if (![number isKindOfClass:NSNumber.class] || [number longLongValue] <= 0 ||
        ![type isKindOfClass:NSNumber.class]) return 0;
    NSInteger spaceType = [type integerValue];
    if (spaceType != 0 && spaceType != 4) return 0;
    return [number unsignedLongLongValue];
}

static bool windowServerFallbackReady() {
    using Connection = int32_t (*)(void);
    using CopySpaces = CFArrayRef (*)(int32_t, int32_t, CFArrayRef);
    static auto connection = reinterpret_cast<Connection>(dlsym(RTLD_DEFAULT, "CGSMainConnectionID"));
    static auto copySpaces = reinterpret_cast<CopySpaces>(dlsym(RTLD_DEFAULT, "CGSCopySpacesForWindows"));
    return connection != nullptr && copySpaces != nullptr;
}

static bool snapshotWindowServerWindows(uint64_t activeSpace, CGRect displayBounds, std::unordered_map<pid_t, std::vector<slots::Window>>& out) {
    out.clear();
    if (activeSpace == 0 || CGRectIsEmpty(displayBounds)) return false;
    using Connection = int32_t (*)(void);
    using CopySpaces = CFArrayRef (*)(int32_t, int32_t, CFArrayRef);
    static auto connection = reinterpret_cast<Connection>(dlsym(RTLD_DEFAULT, "CGSMainConnectionID"));
    static auto copySpaces = reinterpret_cast<CopySpaces>(dlsym(RTLD_DEFAULT, "CGSCopySpacesForWindows"));
    if (!connection || !copySpaces) return false;
    NSArray *wins = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionAll | kCGWindowListExcludeDesktopElements, kCGNullWindowID));
    if (![wins isKindOfClass:NSArray.class]) return false;
    int32_t cid = connection();
    for (id item in wins) {
        if (![item isKindOfClass:NSDictionary.class]) continue;
        NSDictionary *w = (NSDictionary *)item;
        if ([w[(id)kCGWindowLayer] intValue] != 0) continue;
        if ([w[(id)kCGWindowAlpha] doubleValue] <= 0.0) continue;
        NSDictionary *b = w[(id)kCGWindowBounds];
        if (![b isKindOfClass:NSDictionary.class]) continue;
        if ([b[@"Width"] doubleValue] < 1.0 || [b[@"Height"] doubleValue] < 1.0) continue;
        NSNumber *widNum = w[(id)kCGWindowNumber];
        NSNumber *pidNum = w[(id)kCGWindowOwnerPID];
        if (![widNum isKindOfClass:NSNumber.class] || ![pidNum isKindOfClass:NSNumber.class]) continue;
        uint64_t wid = [widNum unsignedLongLongValue];
        pid_t pid = (pid_t)[pidNum intValue];
        if (wid == 0 || pid <= 0) continue;
        NSArray *spaces = CFBridgingRelease(copySpaces(cid, 7, (__bridge CFArrayRef)@[widNum]));
        if (![spaces isKindOfClass:NSArray.class] || spaces.count == 0) continue;
        bool inSpace = false;
        for (id sp in spaces) {
            if ([sp isKindOfClass:NSNumber.class] && [sp unsignedLongLongValue] == activeSpace) { inSpace = true; break; }
        }
        if (!inSpace) continue;
        CGRect windowBounds = CGRectMake([b[@"X"] doubleValue], [b[@"Y"] doubleValue],
                                         [b[@"Width"] doubleValue], [b[@"Height"] doubleValue]);
        BOOL onscreen = [w[(id)kCGWindowIsOnscreen] boolValue] && CGRectIntersectsRect(displayBounds, windowBounds);
        out[pid].push_back({wid, onscreen ? slots::Kind::normal : slots::Kind::unknown});
    }
    return true;
}

@class Monitor;
static void changedAX(AXObserverRef, AXUIElementRef, CFStringRef, void *);

static uint64_t axWindowNumber(AXUIElementRef window) {
    using ReadWindow = AXError (*)(AXUIElementRef, CGWindowID *);
    static auto read = reinterpret_cast<ReadWindow>(dlsym(RTLD_DEFAULT, "_AXUIElementGetWindow"));
    CGWindowID number = 0;
    return read && read(window, &number) == kAXErrorSuccess ? number : 0;
}

struct Reader {
    NSRunningApplication *running;
    AXUIElementRef application;
    AXObserverRef observer = nullptr;
    // Key comparison uses CFEqual on the actual AXUIElement. Values are opaque, never-dereferenced integers.
    CFMutableDictionaryRef keys = CFDictionaryCreateMutable(nullptr, 0, &kCFTypeDictionaryKeyCallBacks, nullptr);
    CFMutableDictionaryRef next = CFDictionaryCreateMutable(nullptr, 0, &kCFTypeDictionaryKeyCallBacks, nullptr);
    uintptr_t nextKey = 0;
    uint64_t seen = 0;
    size_t index;
    bool wasHidden = false;
    bool triedNotifications = false;
    explicit Reader(NSRunningApplication *a, size_t slot): running(a), application(AXUIElementCreateApplication(a.processIdentifier)), index(slot) {
        AXUIElementSetMessagingTimeout(application, 0.25f);
    }
    Reader(const Reader&) = delete;
    Reader& operator=(const Reader&) = delete;
    ~Reader() {
        if (observer) {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), kCFRunLoopCommonModes);
            CFRelease(observer);
        }
        CFRelease(keys); CFRelease(next); CFRelease(application);
    }
    void listen(void *context) {
        if (triedNotifications) return;
        AXError e = AXObserverCreate(running.processIdentifier, changedAX, &observer);
        if (e != kAXErrorSuccess || !observer) { triedNotifications = e == kAXErrorNotImplemented; return; }
        triedNotifications = true;
        // Register at application scope for descendant events. Unsupported notifications are optional;
        // a periodic full reconciliation also covers apps which never post them.
        const CFStringRef names[] = { kAXWindowCreatedNotification, kAXUIElementDestroyedNotification,
            kAXWindowMiniaturizedNotification, kAXWindowDeminiaturizedNotification, kAXWindowMovedNotification };
        for (CFStringRef name : names) AXObserverAddNotification(observer, application, name, context);
        CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), kCFRunLoopCommonModes);
    }
    void read(slots::Instance& dst, void *context, const std::vector<slots::Window> *currentWindows, bool windowServerReady) {
        dst.windows.clear(); dst.readable = false;
        if (running.isHidden) return; // No reliable desktop-local absence evidence from a hidden application.
        CFTypeRef raw = nullptr;
        if (AXUIElementCopyAttributeValue(application, kAXWindowsAttribute, &raw) != kAXErrorSuccess || !raw) return;
        NSArray *windows = CFBridgingRelease(raw);
        if (![windows isKindOfClass:NSArray.class]) return;
        listen(context);
        static NSArray *const attrs = @[(__bridge id)kAXSubroleAttribute, (__bridge id)kAXMinimizedAttribute];
        dst.windows.reserve(windows.count);
        for (id val in windows) {
            AXUIElementRef element = (__bridge AXUIElementRef)val;
            if (CFGetTypeID(element) != AXUIElementGetTypeID()) { dst.windows.push_back({0,slots::Kind::unknown}); continue; }
            const void *key = CFDictionaryGetValue(keys, element);
            if (!key) key = reinterpret_cast<const void *>(++nextKey);
            CFDictionarySetValue(next, element, key);
            AXUIElementSetMessagingTimeout(element, 0.25f);
            slots::Kind kind = slots::Kind::unknown;
            bool auxiliary = false;
            CFArrayRef values = nullptr;
            if (AXUIElementCopyMultipleAttributeValues(element, (__bridge CFArrayRef)attrs, 0, &values) == kAXErrorSuccess && values) {
                if (CFArrayGetCount(values) == 2) {
                    CFTypeRef role = CFArrayGetValueAtIndex(values, 0), mini = CFArrayGetValueAtIndex(values, 1);
                    auxiliary = CFEqual(role, CFSTR("AXFloatingWindow")) || CFEqual(role, CFSTR("AXSystemFloatingWindow"));
                    if ((CFEqual(role, kAXStandardWindowSubrole) || CFEqual(role, kAXDialogSubrole) || CFEqual(role, kAXSystemDialogSubrole)) &&
                        CFGetTypeID(mini) == CFBooleanGetTypeID())
                        kind = CFBooleanGetValue(static_cast<CFBooleanRef>(mini)) ? slots::Kind::minimized : slots::Kind::normal;
                }
                CFRelease(values);
            }
            if (auxiliary) continue;
            if (kind != slots::Kind::minimized) {
                uint64_t wid = axWindowNumber(element);
                if (!windowServerReady || !wid) kind = slots::Kind::unknown;
                else {
                    auto match = currentWindows ? std::find_if(currentWindows->begin(), currentWindows->end(),
                        [wid](const slots::Window& item) { return item.key == wid; }) : std::vector<slots::Window>::const_iterator{};
                    if (!currentWindows || match == currentWindows->end() || match->kind != slots::Kind::normal) continue;
                }
            }
            dst.windows.push_back({reinterpret_cast<uintptr_t>(key),kind});
        }
        std::swap(keys,next); CFDictionaryRemoveAllValues(next); dst.readable = true;
    }
};

// The worker owns the census during capture; the main run loop borrows it for a commit only after
// capture completes. A second capture is never launched until this commit/discard has finished.
struct Census {
    uint64_t captureID = 0, lifetime = 0;
    std::vector<slots::Instance> frame;
    std::vector<pid_t> pids;
    std::unordered_map<pid_t,std::unique_ptr<Reader>> readers;
    void scan(NSArray<NSRunningApplication *> *roster, NSString *filter, bool full,
              const std::unordered_set<pid_t>& dirty, void *context, const std::atomic<uint64_t>& epoch, uint64_t ticket, uint64_t space, CGRect displayBounds, bool useAX) {
        ++captureID;
        std::unordered_map<pid_t, std::vector<slots::Window>> wsWindows;
        bool wsOk = false;
        wsOk = snapshotWindowServerWindows(space, displayBounds, wsWindows);
        for (NSRunningApplication *app in roster) { @autoreleasepool {
            if (epoch.load(std::memory_order_relaxed) != ticket) return;
            NSString *bid = app.bundleIdentifier;
            if (app.isTerminated || app.activationPolicy != NSApplicationActivationPolicyRegular || !bid.length ||
                (filter && ![bid isEqual:filter])) continue;
            pid_t pid = app.processIdentifier;
            if (pid <= 0) continue;
            auto& ptr = readers[pid];
            bool fresh = !ptr || ptr->running.isTerminated || ![ptr->running isEqual:app] || ![ptr->running.bundleIdentifier isEqual:bid];
            if (fresh) {
                size_t i = ptr ? ptr->index : frame.size();
                if (!ptr) { frame.emplace_back(); pids.push_back(pid); }
                ptr = std::make_unique<Reader>(app,i);
                auto& slot = frame[i]; slot.bundle = bid.UTF8String; slot.instance = ++lifetime;
            }
            ptr->seen = captureID;
            bool hidden = app.isHidden;
            if (useAX) {
                if (full || fresh || ptr->wasHidden != hidden || dirty.count(pid)) {
                    auto found = wsWindows.find(pid);
                    ptr->read(frame[ptr->index], context, found == wsWindows.end() ? nullptr : &found->second, wsOk);
                }
            } else {
                auto& dst = frame[ptr->index];
                dst.windows.clear();
                if (hidden || !wsOk) { dst.readable = false; }
                else { dst.readable = true; auto it = wsWindows.find(pid); if (it != wsWindows.end()) dst.windows = it->second; }
            }
            ptr->wasHidden = hidden;
        } }
        for (auto it=readers.begin();it!=readers.end();) {
            if (it->second->seen == captureID) { ++it; continue; }
            size_t i=it->second->index, last=frame.size()-1;
            if (i!=last) {
                std::swap(frame[i],frame[last]);pids[i]=pids[last];readers.at(pids[i])->index=i;
            }
            frame.pop_back(); pids.pop_back(); it=readers.erase(it);
        }
    }
};

static NSString *nameFor(slots::Decision d) {
    switch (d) { case slots::Decision::show:return @"show"; case slots::Decision::hide:return @"hide"; default:return @"unknown"; }
}
struct Published { slots::Decision decision=slots::Decision::unknown; std::string reason; uint64_t stamp=0; };
@interface Monitor : NSObject
- (instancetype)initWithFilter:(NSString *)bundle useAX:(BOOL)useAX;
- (void)dirty:(pid_t)pid;
- (void)start;
@end
@implementation Monitor {
    NSString *_filter;
    bool _useAX;
    dispatch_queue_t _reader;
    dispatch_source_t _timer, _reconcile;
    Census _census;
    slots::Policy _policy;
    uint64_t _space;
    std::atomic<uint64_t> _epoch;
    double _notBefore;
    bool _busy, _armed, _full, _pending, _refreshOutput;
    std::unordered_set<pid_t> _dirty, _passDirty;
    uint64_t _publishCount;
    std::map<std::string,Published> _last;
    std::unordered_map<uint64_t,std::map<std::string,int>> _effective;
    std::vector<slots::Result> _results;
}
- (instancetype)initWithFilter:(NSString *)bundle useAX:(BOOL)useAX {
    if ((self=[super init])) { _filter=[bundle copy]; _useAX=useAX; _reader=dispatch_queue_create("local.space-observer.read",DISPATCH_QUEUE_SERIAL); }
    return self;
}
- (void)arm {
    if (_busy || _armed || !_pending) return;
    _armed=true;
    double delay=std::max(0.065, _notBefore-NSProcessInfo.processInfo.systemUptime);
    dispatch_source_set_timer(_timer,dispatch_time(DISPATCH_TIME_NOW,(int64_t)(delay*NSEC_PER_SEC)), DISPATCH_TIME_FOREVER,10*NSEC_PER_MSEC);
}
- (void)dirty:(pid_t)pid { if (pid>0) _dirty.insert(pid); else _full=true; _pending=true; [self arm]; }
- (void)full { _full=true; _refreshOutput=true; _pending=true; [self arm]; }
- (void)enter:(uint64_t)space {
    _space=space; _epoch.store(_policy.enter(space),std::memory_order_relaxed);
    _notBefore=NSProcessInfo.processInfo.systemUptime+0.32; _refreshOutput=true; [self full];
}
- (void)emit:(const std::string&)bundle decision:(slots::Decision)d reason:(const char *)reason effective:(id)effective {
    NSDictionary *obj=@{@"bundle":[NSString stringWithUTF8String:bundle.c_str()],@"epoch":@(_policy.generation()),
        @"space":_space ? @(_space) : NSNull.null,@"decision":nameFor(d),@"reason":[NSString stringWithUTF8String:reason],@"effective":effective};
    NSData *data=[NSJSONSerialization dataWithJSONObject:obj options:0 error:NULL];
    if (fwrite(data.bytes,1,data.length,stdout)!=data.length || fputc('\n',stdout)==EOF || fflush(stdout)!=0) exit(1);
}
- (void)publish {
    ++_publishCount;
    for (const auto& result:_results) {
        auto d=result.decision; const char *r=result.reason;
        auto [it, inserted]=_last.try_emplace(result.bundle);
        Published& entry=it->second;
        entry.stamp=_publishCount;
        if (_space && d!=slots::Decision::unknown) _effective[_space][result.bundle]=(d==slots::Decision::show);
        if (_refreshOutput || inserted || entry.decision!=d || entry.reason!=r) {
            id effective=NSNull.null;
            auto scope=_effective.find(_space);
            if(scope!=_effective.end()) { auto prev=scope->second.find(result.bundle); if(prev!=scope->second.end()) effective=@(prev->second); }
            [self emit:result.bundle decision:d reason:r effective:effective];
            entry.decision=d; entry.reason=r;
        }
    }
    for(auto it=_last.begin();it!=_last.end();) {
        if(it->second.stamp==_publishCount){++it;continue;}
        for(auto& [s,values]:_effective) values.erase(it->first);
        [self emit:it->first decision:slots::Decision::hide reason:"no_running_instance" effective:@0];
        it=_last.erase(it);
    }
    _refreshOutput=false;
}
- (void)begin {
    _armed=false; if (_busy || !_pending) return;
    uint64_t space=currentSpace(); if (space!=_space) { [self enter:space]; return; }
    if (NSProcessInfo.processInfo.systemUptime < _notBefore) { [self arm]; return; }
    _busy=true; _pending=false; const bool full=_full; _full=false;
    const uint64_t ticket=_policy.generation();
    _passDirty.clear(); _passDirty.swap(_dirty);
    NSArray<NSRunningApplication *> *apps=NSWorkspace.sharedWorkspace.runningApplications;
    // Main-thread display snapshot; the reader uses only immutable CG-global geometry.
    const CGRect displayBounds=CGDisplayBounds(CGMainDisplayID());
    dispatch_async(_reader, ^{ @autoreleasepool {
        self->_census.scan(apps,self->_filter,full,self->_passDirty,(__bridge void *)self,self->_epoch,ticket,space,displayBounds,self->_useAX);
        dispatch_async(dispatch_get_main_queue(), ^{
            self->_busy=false;
            uint64_t live=currentSpace();
            if(live!=self->_space) [self enter:live];
            if(ticket==self->_policy.generation() && self->_policy.apply(ticket,self->_census.frame,self->_results)) [self publish];
            [self arm];
        });
    } });
}
- (void)start {
    _timer=dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER,0,0,dispatch_get_main_queue());
    dispatch_source_set_event_handler(_timer,^{[self begin];});dispatch_resume(_timer);
    NSNotificationCenter *center=NSWorkspace.sharedWorkspace.notificationCenter;
    [center addObserverForName:NSWorkspaceActiveSpaceDidChangeNotification object:nil queue:NSOperationQueue.mainQueue usingBlock:^(__unused NSNotification *n){[self enter:currentSpace()];}];
    [NSNotificationCenter.defaultCenter addObserverForName:NSApplicationDidChangeScreenParametersNotification object:nil queue:NSOperationQueue.mainQueue usingBlock:^(__unused NSNotification *n){[self enter:currentSpace()];}];
    for(NSString *name in @[NSWorkspaceDidLaunchApplicationNotification,NSWorkspaceDidTerminateApplicationNotification,
                            NSWorkspaceDidHideApplicationNotification,NSWorkspaceDidUnhideApplicationNotification,
                            NSWorkspaceDidActivateApplicationNotification]) {
        [center addObserverForName:name object:nil queue:NSOperationQueue.mainQueue usingBlock:^(NSNotification *n){
            NSRunningApplication *app=n.userInfo[NSWorkspaceApplicationKey];
            if(!self->_filter || [app.bundleIdentifier isEqual:self->_filter]) [self dirty:app.processIdentifier];
        }];
    }
    _reconcile=dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER,0,0,dispatch_get_main_queue());
    uint64_t cadence = _useAX ? (2*NSEC_PER_SEC) : (250*NSEC_PER_MSEC);
    dispatch_source_set_timer(_reconcile,dispatch_time(DISPATCH_TIME_NOW,cadence),cadence,50*NSEC_PER_MSEC);
    dispatch_source_set_event_handler(_reconcile,^{[self full];});dispatch_resume(_reconcile);
    [self enter:currentSpace()];
}
@end
static void changedAX(AXObserverRef, AXUIElementRef element, CFStringRef, void *ctx) {
    pid_t pid=0; AXUIElementGetPid(element,&pid);
    [(__bridge Monitor *)ctx dirty:pid];
}
int main(int argc, char **argv) { @autoreleasepool {
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    [NSApp finishLaunching];
    NSString *filter=nil;
    auto control = observer_cli::control(argc, argv, getuid() && geteuid(), [](bool request) {
        bool trusted;
        if (request) {
            NSDictionary *options = @{(__bridge NSString *)kAXTrustedCheckOptionPrompt:@YES};
            trusted = AXIsProcessTrustedWithOptions((__bridge CFDictionaryRef)options);
        } else {
            trusted = AXIsProcessTrusted();
        }
        NSDictionary *status = @{ @"axTrusted":@(trusted), @"bundle":NSBundle.mainBundle.bundleIdentifier ?: @"",
                                   @"executable":NSBundle.mainBundle.executablePath ?: @"" };
        NSData *data = [NSJSONSerialization dataWithJSONObject:status options:0 error:NULL];
        fwrite(data.bytes,1,data.length,stdout); fputc('\n',stdout);
        return trusted;
    });
    if (control) return *control;
    if (argc == 3) {
        filter=[NSString stringWithUTF8String:argv[2]];
        if(!filter) { fprintf(stderr,"Invalid UTF-8 bundle identifier.\n");return 2; }
    }
    if(!getuid() || !geteuid()){fprintf(stderr,"Run as a normal user in your graphical session, not as root.\n");return 2;}
    bool useAX = AXIsProcessTrusted();
    if(!useAX && !windowServerFallbackReady()){fputs("Accessibility permission or WindowServer space API required.",stderr);fputc(10,stderr);return 3;}
    NSDictionary *backend = @{ @"type":@"observer_status", @"backend":useAX ? @"accessibility" : @"windowserver",
                               @"axTrusted":@(useAX), @"pid":@(getpid()) };
    NSData *backendJSON = [NSJSONSerialization dataWithJSONObject:backend options:0 error:NULL];
    fwrite(backendJSON.bytes,1,backendJSON.length,stdout); fputc('\n',stdout); fflush(stdout);
    __attribute__((objc_precise_lifetime)) Monitor *monitor=[[Monitor alloc] initWithFilter:filter useAX:useAX];[monitor start];
    [NSApp run];return 0;
} }
