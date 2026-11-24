#import <AppKit/AppKit.h>

// Version 1: the host supplies only its own example window, on the main thread.
// The host owns the controls and the window; an extension must not retain either.
#define EW_WINDOW_ACTION_API 1
#define EW_EXAMPLE_HOST_ID @"org.extensionworkbench.ExampleHost"

@protocol EWWindowActionV1 <NSObject>
- (void)setActive:(BOOL)active forWorkbenchWindow:(NSWindow *)window;
@end
