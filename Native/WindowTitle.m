#import "ExampleWindowAction.h"

@interface EWWindowTitle : NSObject <EWWindowActionV1>
@end

@implementation EWWindowTitle
- (void)setActive:(BOOL)active forWorkbenchWindow:(NSWindow *)window {
    window.titleVisibility = active ? NSWindowTitleHidden : NSWindowTitleVisible;
}
@end
