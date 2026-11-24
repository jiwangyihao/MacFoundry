#import "ExampleWindowAction.h"

@interface EWWindowFloat : NSObject <EWWindowActionV1>
@end

@implementation EWWindowFloat
- (void)setActive:(BOOL)active forWorkbenchWindow:(NSWindow *)window {
    window.level = active ? NSFloatingWindowLevel : NSNormalWindowLevel;
}
@end
