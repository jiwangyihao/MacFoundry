#import "ExampleWindowAction.h"

typedef NS_ENUM(NSInteger, EWAdmission) {
    EWDisabled, EWIncompatibleAPI, EWWrongTarget, EWRejected, EWSupported
};

typedef NS_ENUM(NSInteger, EWExampleModule) {
    EWFloat, EWTitle, EWModuleCount
};

@interface EWEmbeddedAction : NSObject
- (instancetype)initWithModule:(EWExampleModule)module;
- (instancetype)init NS_UNAVAILABLE;
@property(readonly) NSString *name;
@property(readonly) id<EWWindowActionV1> action;
@property(readonly) NSUInteger loadAttempts;
@property(readonly) NSString *status;
- (EWAdmission)admitEnabled:(BOOL)enabled hostAPI:(NSInteger)api targetID:(NSString *)target;
@end
