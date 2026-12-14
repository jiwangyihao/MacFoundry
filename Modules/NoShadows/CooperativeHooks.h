/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

// Main-thread-only intrusive nodes. The associated array owns no module code or blocks.
// Unlinking any image repairs the next image's predecessor before dlclose.
#import <objc/runtime.h>

typedef struct {
    Class cls;
    SEL selector;
    IMP replacement;
    IMP *previous;
} MFHook;
#ifndef MF_HOOK_CAPACITY
#define MF_HOOK_CAPACITY 6
#endif
static MFHook hooks[MF_HOOK_CAPACITY];
static size_t hookCount;

static NSMutableArray<NSValue *> *hookChain(Class cls, SEL selector) {
    const void *key = sel_registerName("com.macfoundry.classic.hook-chains.v1");
    NSMutableDictionary *chains = objc_getAssociatedObject(NSApp, key);
    if (!chains) {
        chains = [NSMutableDictionary dictionary];
        objc_setAssociatedObject(NSApp, key, chains, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
    NSString *name = [NSString stringWithFormat:@"%@/%@", NSStringFromClass(cls), NSStringFromSelector(selector)];
    if (!chains[name]) chains[name] = [NSMutableArray array];
    return chains[name];
}

static int hookClass(Class cls, SEL selector, IMP replacement, IMP *previous) {
    Method method = class_getInstanceMethod(cls, selector);
    if (!method || hookCount == sizeof(hooks)/sizeof(hooks[0])) return EW_ERR_NOT_SUPPORTED;
    NSMutableArray *chain = hookChain(cls, selector);
    MFHook *top = ((NSValue *)chain.lastObject).pointerValue;
    IMP current = method_getImplementation(method);
    if (top && current != top->replacement) return EW_ERR_RUNTIME;
    *previous = current;
    MFHook *node = &hooks[hookCount++];
    *node = (MFHook){cls, selector, replacement, previous};
    // Only owned selectors are used; never add a permanent override to a superclass.
    method_setImplementation(method, replacement);
    [chain addObject:[NSValue valueWithPointer:node]];
    return EW_OK;
}

static int canRevertHooks(void) {
    for (size_t i = 0; i < hookCount; ++i) {
        MFHook *node = &hooks[i];
        MFHook *top = ((NSValue *)hookChain(node->cls, node->selector).lastObject).pointerValue;
        if (!top || method_getImplementation(class_getInstanceMethod(node->cls, node->selector)) != top->replacement)
            return EW_ERR_RUNTIME; // Unknown non-cooperating hook: refuse unload, never leave a stale callback.
    }
    return EW_OK;
}

static void revertHooks(void) {
    while (hookCount) {
        MFHook *node = &hooks[--hookCount];
        NSMutableArray<NSValue *> *chain = hookChain(node->cls, node->selector);
        NSUInteger index = [chain indexOfObject:[NSValue valueWithPointer:node]];
        if (index + 1 < chain.count) {
            MFHook *next = chain[index + 1].pointerValue;
            *next->previous = *node->previous;
        } else {
            method_setImplementation(class_getInstanceMethod(node->cls, node->selector), *node->previous);
        }
        [chain removeObjectAtIndex:index];
    }
}
