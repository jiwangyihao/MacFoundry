#import "PolicyState.h"

int main(void) {
    @autoreleasepool {
        // The command may change format, terminate abnormally, or print a
        // disabled sub-feature inside a CUSTOM configuration. None is a
        // trustworthy observation of fully disabled SIP.
        NSArray<NSDictionary *> *cases = @[
            @{@"text": @"System Integrity Protection status: enabled.\n", @"exit": @0, @"root": @NO, @"want": @"enabled"},
            @{@"text": @"System Integrity Protection status: disabled.\n", @"exit": @0, @"root": @NO, @"want": @"disabled"},
            @{@"text": @"System Integrity Protection status: unknown (Custom Configuration).\n\tFilesystem Protections: disabled\n", @"exit": @0, @"root": @NO, @"want": @"custom"},
            @{@"text": @"System Integrity Protection status: disabled.\n", @"exit": @1, @"root": @NO, @"want": @"unknown"},
            @{@"text": @"System Integrity Protection status: disabled.\n", @"exit": @(-1), @"root": @NO, @"want": @"unknown"},
            @{@"text": @"System Integrity Protection status: disabled.\nSystem Integrity Protection status: enabled.\n", @"exit": @0, @"root": @NO, @"want": @"unknown"},
            @{@"text": @"Authenticated Root status: disabled\n", @"exit": @0, @"root": @NO, @"want": @"unknown"},
            @{@"text": @"Authenticated Root status: enabled\n", @"exit": @0, @"root": @YES, @"want": @"enabled"},
            @{@"text": @"Authenticated Root status: disabled\n", @"exit": @0, @"root": @YES, @"want": @"disabled"},
            @{@"text": @"System Integrity Protection status: disabled (new qualifier).\n", @"exit": @0, @"root": @NO, @"want": @"unknown"},
            @{@"text": @"", @"exit": @0, @"root": @NO, @"want": @"unknown"}
        ];
        for (NSDictionary *test in cases) {
            NSString *state = EWPolicyState(test[@"text"], [test[@"exit"] intValue], [test[@"root"] boolValue]);
            if (![state isEqual:test[@"want"]]) {
                fprintf(stderr, "Policy state mismatch: %s, got %s\n", [test description].UTF8String, state.UTF8String);
                return 1;
            }
        }
        puts("Policy parsing: enabled, disabled, custom, failed and ambiguous observations handled");
        return 0;
    }
}
