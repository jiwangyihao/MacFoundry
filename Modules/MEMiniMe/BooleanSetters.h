/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#include <stdlib.h>
// Capture requests at the concrete button/view's owning setter, before subclass
// same-value fast paths can bypass NSView. Only explicitly obtained objects are used.
typedef struct {
    Class __unsafe_unretained cls;
    SEL setter;
    IMP previous;
    IMP replacement;
} MFBooleanSetter;
static NSMutableArray<NSValue *> *booleanSetters;

static __attribute__((unused)) int mfEnsureBooleanSetter(id object, SEL getter, SEL setter) {
    Class cls = object_getClass(object);
    Method method = class_getInstanceMethod(cls, setter);
    if (!method) return EW_ERR_NOT_SUPPORTED;
    while (class_getSuperclass(cls) && method == class_getInstanceMethod(class_getSuperclass(cls), setter))
        cls = class_getSuperclass(cls);
    for (NSValue *value in booleanSetters) {
        MFBooleanSetter *record = value.pointerValue;
        if (record->cls == cls && record->setter == setter) return EW_OK;
    }
    MFBooleanSetter *record = calloc(1, sizeof(*record));
    if (!record) return EW_ERR_RUNTIME;
    record->cls = cls; record->setter = setter;
    record->replacement = imp_implementationWithBlock(^(id receiver, BOOL requested) {
        BOOL effective = mfBeginRequest(receiver, getter, requested) != 0;
        @try { ((void (*)(id, SEL, BOOL))record->previous)(receiver, setter, effective); }
        @finally { mfEndRequest(receiver, getter); }
    });
    int rc = hookClass(cls, setter, record->replacement, &record->previous);
    if (rc != EW_OK) { imp_removeBlock(record->replacement); free(record); return rc; }
    if (!booleanSetters) booleanSetters = [NSMutableArray array];
    [booleanSetters addObject:[NSValue valueWithPointer:record]];
    return EW_OK;
}

static void mfDisposeBooleanSetters(void) {
    // All method-chain nodes must have been unlinked before their trampolines die.
    for (NSValue *value in booleanSetters) {
        MFBooleanSetter *record = value.pointerValue;
        imp_removeBlock(record->replacement);
        free(record);
    }
    booleanSetters = nil;
}
