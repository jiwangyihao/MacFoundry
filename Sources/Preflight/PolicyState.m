#import "PolicyState.h"

NSString *EWPolicyState(NSString *output, int exitStatus, BOOL authenticatedRoot) {
    if (exitStatus != 0 || !output) return @"unknown";
    NSString *prefix = authenticatedRoot ? @"Authenticated Root status: "
                                         : @"System Integrity Protection status: ";
    NSString *state = nil;
    for (NSString *line in [output componentsSeparatedByCharactersInSet:NSCharacterSet.newlineCharacterSet]) {
        if (![line hasPrefix:prefix]) continue;
        // Conflicting or repeated headers indicate an ambiguous observation.
        if (state) return @"unknown";
        NSString *value = [[line substringFromIndex:prefix.length]
                          stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if ([value isEqual:@"enabled"] || [value isEqual:@"enabled."]) state = @"enabled";
        else if ([value isEqual:@"disabled"] || [value isEqual:@"disabled."]) state = @"disabled";
        else if (!authenticatedRoot && [value isEqual:@"unknown (Custom Configuration)."]) state = @"custom";
        else return @"unknown";
    }
    return state ?: @"unknown";
}
