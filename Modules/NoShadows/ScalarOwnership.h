/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

// Shared main-thread bit/scalar ownership; contains no class definitions or retained image objects.
// Kept beside the original cooperative chain so all batches use one coordination mechanism.
#include <objc/message.h>
static NSMapTable<id, NSMutableSet<NSString *> *> *mfProperties;
static BOOL mfReleasing;
static NSString *mfOwnerName;
static NSString *mfOwner(void) {
    if (!mfOwnerName) mfOwnerName = [[NSString alloc] initWithUTF8String:MODULE_ID];
    return mfOwnerName;
}
#define MF_FIELD(text) [NSString stringWithUTF8String:text]
#define MF_OWNER mfOwner()

static const void *mfScalarKey(SEL getter) {
    const char prefix[] = "com.macfoundry.scalar.v1/";
    const char *name = sel_getName(getter);
    char key[sizeof(prefix) + strlen(name)];
    memcpy(key, prefix, sizeof(prefix) - 1);
    strcpy(key + sizeof(prefix) - 1, name);
    return sel_registerName(key);
}

static NSUInteger mfReadScalar(id object, SEL getter) {
    char type[8];
    method_getReturnType(class_getInstanceMethod(object_getClass(object), getter), type, sizeof(type));
    if (type[0] == 'B' || type[0] == 'c') return ((BOOL (*)(id, SEL))objc_msgSend)(object, getter);
    return ((NSUInteger (*)(id, SEL))objc_msgSend)(object, getter);
}

static NSUInteger mfEffective(NSDictionary *state) {
    NSUInteger clear = 0, set = 0;
    for (NSArray *rule in [state[MF_FIELD("owners")] allValues]) {
        clear |= [rule[0] unsignedIntegerValue];
        set |= [rule[1] unsignedIntegerValue];
    }
    return ([state[MF_FIELD("requested")] unsignedIntegerValue] & ~clear) | set;
}

static void mfWriteScalar(id object, SEL getter, NSMutableDictionary *state, NSUInteger value) {
    SEL setter = sel_registerName([state[MF_FIELD("setter")] UTF8String]);
    NSUInteger depth = [state[MF_FIELD("depth")] unsignedIntegerValue];
    state[MF_FIELD("depth")] = @(depth + 1);
    char type[8];
    method_getArgumentType(class_getInstanceMethod(object_getClass(object), setter), 2, type, sizeof(type));
    if (type[0] == 'B' || type[0] == 'c') ((void (*)(id, SEL, BOOL))objc_msgSend)(object, setter, value != 0);
    else ((void (*)(id, SEL, NSUInteger))objc_msgSend)(object, setter, value);
    state[MF_FIELD("depth")] = @(depth);
    (void)getter;
}

static void mfClaimBits(id object, SEL getter, SEL setter, NSUInteger clear, NSUInteger set) {
    NSCAssert(pthread_main_np(), @"Scalar ownership requires AppKit main thread");
    if (!object || mfReleasing) return;
    NSMutableDictionary *state = objc_getAssociatedObject(object, mfScalarKey(getter));
    if (!state) {
        state = [NSMutableDictionary dictionary];
        state[MF_FIELD("requested")] = @(mfReadScalar(object, getter));
        state[MF_FIELD("owners")] = [NSMutableDictionary dictionary];
        state[MF_FIELD("setter")] = [NSString stringWithUTF8String:sel_getName(setter)];
        state[MF_FIELD("depth")] = [NSNumber numberWithUnsignedInteger:0];
        objc_setAssociatedObject(object, mfScalarKey(getter), state, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
    NSMutableDictionary *owners = state[MF_FIELD("owners")];
    NSString *owner = MF_OWNER;
    NSArray *rule = owners[owner];
    if (!rule || [rule[0] unsignedIntegerValue] != clear || [rule[1] unsignedIntegerValue] != set)
        owners[owner] = @[@(clear), @(set)];
    if (!mfProperties) mfProperties = [NSMapTable mapTableWithKeyOptions:NSPointerFunctionsWeakMemory |
                                               NSPointerFunctionsObjectPointerPersonality valueOptions:NSPointerFunctionsStrongMemory];
    NSMutableSet *properties = [mfProperties objectForKey:object];
    if (!properties) { properties = [NSMutableSet set]; [mfProperties setObject:properties forKey:object]; }
    [properties addObject:[NSString stringWithUTF8String:sel_getName(getter)]];
    NSUInteger value = mfEffective(state);
    if (value != mfReadScalar(object, getter)) mfWriteScalar(object, getter, state, value);
}

static NSUInteger mfBeginRequest(id object, SEL getter, NSUInteger requested) {
    if (!pthread_main_np()) return requested;
    NSMutableDictionary *state = objc_getAssociatedObject(object, mfScalarKey(getter));
    if (!state) return requested;
    NSUInteger depth = [state[MF_FIELD("depth")] unsignedIntegerValue];
    if (!depth) state[MF_FIELD("requested")] = @(requested);
    state[MF_FIELD("depth")] = @(depth + 1);
    return mfEffective(state);
}

static void mfEndRequest(id object, SEL getter) {
    if (!pthread_main_np()) return;
    NSMutableDictionary *state = objc_getAssociatedObject(object, mfScalarKey(getter));
    if (!state) return;
    NSUInteger depth = [state[MF_FIELD("depth")] unsignedIntegerValue];
    // An original setter can synchronously cause the first claim for this property.
    // In that case this frame did not enter the new record and must not decrement it.
    if (depth) state[MF_FIELD("depth")] = @(depth - 1);
}

static void mfReleaseProperty(id object, SEL getter) {
    NSMutableDictionary *state = objc_getAssociatedObject(object, mfScalarKey(getter));
    if (!state) return;
    NSMutableDictionary *owners = state[MF_FIELD("owners")];
    if (!owners[MF_OWNER]) return;
    [owners removeObjectForKey:MF_OWNER];
    NSUInteger value = mfEffective(state);
    if (mfReadScalar(object, getter) != value) mfWriteScalar(object, getter, state, value);
    if (owners.count) {
        NSUInteger effective = mfEffective(state);
        if (mfReadScalar(object, getter) != effective) mfWriteScalar(object, getter, state, effective);
    } else objc_setAssociatedObject(object, mfScalarKey(getter), nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    [[mfProperties objectForKey:object] removeObject:NSStringFromSelector(getter)];
}

static void mfReleaseClaims(void) {
    mfReleasing = YES;
    for (id object in mfProperties) {
        for (NSString *name in [[mfProperties objectForKey:object] allObjects])
            mfReleaseProperty(object, sel_registerName(name.UTF8String));
    }
    mfProperties = nil;
    mfOwnerName = nil;
    mfReleasing = NO;
}
