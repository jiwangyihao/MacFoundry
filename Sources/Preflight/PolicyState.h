#import <Foundation/Foundation.h>

// Unknown is deliberately distinct from enabled and disabled. A command error or
// an unrecognized/new csrutil format must never imply a permissive environment.
NSString *EWPolicyState(NSString *output, int exitStatus, BOOL authenticatedRoot);
