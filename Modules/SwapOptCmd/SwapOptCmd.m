/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#include <Carbon/Carbon.h>
#include <IOKit/hidsystem/ev_keymap.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <pthread.h>
#include <string.h>
#include <unistd.h>
#include "../NoShadows/CooperativeHooks.h"

#define MODULE_ID "com.macfoundry.swap-opt-cmd"
#define TARGET_ID "com.apple.Terminal"
#define FIXTURE_ID "com.macfoundry.ecosystem.batch2-fixture"

EW_DEFINE_MODULE_V1(MODULE_ID, "1.0.0", "MacFoundry", "MPL-2.0", TARGET_ID,
    EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW | EW_CAP_CONFIG_IPC,
    "Swap Option and Command in Terminal while preserving system shortcuts and marked text input.")

// Preferences survive disable, but the event path only reads the live switches.
static NSDictionary *configuration;
static struct SwapState {
    BOOL enabled, swapKeyEvents, swapFlagsChanged, preserveSystemShortcuts, bypassWhenIMEComposing;
} active;
static IMP previousSendEvent;
static NSUInteger dispatchDepth;
static int lastError;

static Class implementationClass(id object, SEL selector) {
    Class cls = object_getClass(object);
    Method method = class_getInstanceMethod(cls, selector);
    while (class_getSuperclass(cls) && method == class_getInstanceMethod(class_getSuperclass(cls), selector))
        cls = class_getSuperclass(cls);
    return cls;
}

static NSEventModifierFlags swapPair(NSEventModifierFlags flags, NSEventModifierFlags a, NSEventModifierFlags b) {
    NSEventModifierFlags set = flags & (a | b);
    return set == a || set == b ? flags ^ (a | b) : flags;
}

static BOOL protectedShortcut(NSString *key, unsigned short code) {
    // Prefer the current layout over the physical ANSI positions.
    if (key.length == 1) {
        switch ([key characterAtIndex:0]) {
            case 'q': case 'Q': case 'h': case 'H': case 'm': case 'M': case '\t':
                return YES;
            default: return NO;
        }
    }
    return code == kVK_ANSI_Q || code == kVK_ANSI_H || code == kVK_ANSI_M || code == kVK_Tab;
}

static NSEvent *mappedEvent(NSApplication *app, NSEvent *event) {
    NSEventType type = event.type;
    BOOL modifierChange = type == NSEventTypeFlagsChanged;
    if (modifierChange) {
        if (!active.swapFlagsChanged) return event;
    } else if (!active.swapKeyEvents || (type != NSEventTypeKeyDown && type != NSEventTypeKeyUp)) {
        return event;
    }

    NSEventModifierFlags flags = event.modifierFlags;
    NSEventModifierFlags swapped = swapPair(flags, NSEventModifierFlagOption, NSEventModifierFlagCommand);
    if (swapped == flags) return event;
    // FlagsChanged has a key code but no character or repeat accessors.
    NSString *plain = modifierChange ? NSString.string : event.charactersIgnoringModifiers;
    if (!modifierChange && active.preserveSystemShortcuts && (flags & NSEventModifierFlagCommand) &&
        protectedShortcut(plain, event.keyCode)) return event;
    if (active.bypassWhenIMEComposing) {
        NSResponder *responder = (event.window ?: app.keyWindow).firstResponder;
        if ([responder conformsToProtocol:@protocol(NSTextInputClient)] &&
            [(id<NSTextInputClient>)responder hasMarkedText]) return event;
    }

    swapped = swapPair(swapped, NX_DEVICELALTKEYMASK, NX_DEVICELCMDKEYMASK);
    swapped = swapPair(swapped, NX_DEVICERALTKEYMASK, NX_DEVICERCMDKEYMASK);
    // A translated Command shortcut must not carry the Option glyph or dead key.
    NSString *characters = plain;
    if (!modifierChange && ((flags & NSEventModifierFlagCommand) || !plain.length)) characters = event.characters;
    return [NSEvent keyEventWithType:type location:event.locationInWindow modifierFlags:swapped
        timestamp:event.timestamp windowNumber:event.windowNumber context:nil
        characters:characters charactersIgnoringModifiers:plain
        isARepeat:!modifierChange && event.isARepeat keyCode:event.keyCode] ?: event;
}

typedef void (*SendEventIMP)(NSApplication *, SEL, NSEvent *);
static void swapSendEvent(NSApplication *app, SEL selector, NSEvent *event) {
    SendEventIMP forward = (SendEventIMP)previousSendEvent;
    if (!pthread_main_np()) {
        forward(app, selector, event);
        return;
    }
    ++dispatchDepth;
    @try {
        forward(app, selector, active.enabled ? mappedEvent(app, event) : event);
    } @finally {
        --dispatchDepth;
    }
}

static int onMain(int (^operation)(void)) {
    if (pthread_main_np()) { @autoreleasepool { return operation(); } }
    __block int result;
    dispatch_sync(dispatch_get_main_queue(), ^{ @autoreleasepool { result = operation(); } });
    return result;
}

int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(*ctx)) return EW_ERR_ABI_MISMATCH;
    const char *target = ctx->target_bundle_id;
    if (!target || ctx->host_pid != getpid() || ctx->host_uid != getuid()) return EW_ERR_INVALID_ARG;
    uint64_t required = ew_module_descriptor_v1()->capabilities;
    if ((strcmp(target, TARGET_ID) && strcmp(target, FIXTURE_ID)) ||
        (ctx->granted_capabilities & required) != required) return EW_ERR_CAPABILITY_DENIED;
    return onMain(^int{
        if (configuration) return EW_ERR_ALREADY_INITIALIZED;
        if (![NSBundle.mainBundle.bundleIdentifier isEqualToString:@(target)]) return EW_ERR_CAPABILITY_DENIED;
        if (!NSApp) return EW_ERR_NOT_SUPPORTED;
        NSNumber *on = (__bridge NSNumber *)kCFBooleanTrue;
        configuration = @{@"swapKeyEvents":on, @"swapFlagsChanged":on,
                          @"preserveSystemShortcuts":on, @"bypassWhenIMEComposing":on};
        return EW_OK;
    });
}

static int configure(const char *json, BOOL activate) {
    if (!configuration) return EW_ERR_NOT_INITIALIZED;
    if (activate && active.enabled) return EW_ERR_ALREADY_ENABLED;
    if (lastError != EW_OK) return lastError; // Finish an interrupted unlink before reusing the node.
    NSDictionary *next = configuration;
    if (json && *json) {
        NSData *data = [NSData dataWithBytes:json length:strlen(json)];
        NSDictionary *patch = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (![patch isKindOfClass:NSDictionary.class]) return EW_ERR_INVALID_ARG;
        for (NSString *key in patch) {
            if (!configuration[key] || CFGetTypeID((__bridge CFTypeRef)patch[key]) != CFBooleanGetTypeID())
                return EW_ERR_INVALID_ARG;
        }
        if (patch.count) {
            NSMutableDictionary *merged = [configuration mutableCopy];
            [merged addEntriesFromDictionary:patch];
            next = merged;
        }
    } else if (!activate) return EW_ERR_INVALID_ARG;

    if (activate) {
        Class owner = implementationClass(NSApp, @selector(sendEvent:));
        int rc = hookClass(owner, @selector(sendEvent:), (IMP)swapSendEvent, &previousSendEvent);
        if (rc != EW_OK) return rc;
    }
    configuration = next;
    if (activate || active.enabled) {
        active = (struct SwapState){
            .enabled = YES,
            .swapKeyEvents = [next[@"swapKeyEvents"] boolValue],
            .swapFlagsChanged = [next[@"swapFlagsChanged"] boolValue],
            .preserveSystemShortcuts = [next[@"preserveSystemShortcuts"] boolValue],
            .bypassWhenIMEComposing = [next[@"bypassWhenIMEComposing"] boolValue],
        };
    }
    return EW_OK;
}

static int stop(void) {
    // A foreign hook can still call us. Become a pure forwarder before checking
    // ownership and keep the predecessor valid until the unlink actually succeeds.
    active = (struct SwapState){0};
    lastError = dispatchDepth ? EW_ERR_RUNTIME : canRevertHooks();
    if (lastError != EW_OK) return lastError;
    revertHooks();
    previousSendEvent = NULL;
    return EW_OK;
}

int ew_module_enable_v1(const char *json) { return onMain(^int{ return configure(json, YES); }); }
int ew_module_configure_v1(const char *json) { return onMain(^int{ return configure(json, NO); }); }
int ew_module_disable_v1(void) { return onMain(^int{ return stop(); }); }
int ew_module_unload_v1(void) {
    return onMain(^int{
        int rc = stop();
        if (rc == EW_OK) configuration = nil;
        return rc;
    });
}
int ew_module_shutdown_v1(void) { return ew_module_unload_v1(); }

static int writeJSON(NSDictionary *payload, char *out, size_t capacity) {
    if (!out || !capacity) return EW_ERR_INVALID_ARG;
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:0 error:NULL];
    if (!data) return EW_ERR_RUNTIME;
    if (data.length >= capacity) return EW_ERR_BUFFER_TOO_SMALL;
    memcpy(out, data.bytes, data.length);
    out[data.length] = 0;
    return EW_OK;
}

int ew_module_status_v1(char *out, size_t capacity) {
    return onMain(^int{
        NSString *state = !configuration ? @"uninitialized" : lastError != EW_OK ? @"error" :
                          active.enabled ? @"enabled" : @"disabled";
        return writeJSON(@{@"state":state, @"configuration":configuration ?: @{}, @"lastError":@(lastError),
            @"activeHooks":@(hookCount), @"faultCount":@0, @"metrics":@{}}, out, capacity);
    });
}

int ew_module_probe_v1(const char *challenge, char *out, size_t capacity) {
    @autoreleasepool {
        if (!challenge || !*challenge) return EW_ERR_INVALID_ARG;
        NSString *nonce = [NSString stringWithUTF8String:challenge];
        if (!nonce) return EW_ERR_INVALID_ARG;
        Dl_info info;
        if (!dladdr((void *)&ew_module_probe_v1, &info)) return EW_ERR_RUNTIME;
#if defined(__arm64e__)
        NSString *arch = @"arm64e";
#else
        NSString *arch = @"arm64";
#endif
        return writeJSON(@{@"protocolVersion":@1, @"sdkAbiVersion":@(EW_MODULE_SDK_ABI_VERSION), @"moduleId":@MODULE_ID,
            @"modulePid":@(getpid()), @"moduleUid":@(getuid()), @"architecture":arch, @"challenge":nonce,
            @"dliFname":@(info.dli_fname), @"dliFbase":[NSString stringWithFormat:@"%p", info.dli_fbase]},
            out, capacity);
    }
}
