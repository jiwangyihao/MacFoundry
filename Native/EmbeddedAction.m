#import "EmbeddedAction.h"
#import "PinWindowFloat.h"
#import "PinWindowTitle.h"
#import <Security/Security.h>

// Each fixed bundle's CodeDirectory hash is compiled into the host.
// An ad-hoc signature alone would accept a replacement.
static OSStatus verifyPinnedBundle(NSURL *url, CFStringRef pin) {
    SecStaticCodeRef code = NULL;
    SecRequirementRef requirement = NULL;
    OSStatus result = SecStaticCodeCreateWithPath((__bridge CFURLRef)url, kSecCSDefaultFlags, &code);
    if (result == errSecSuccess) {
        result = SecRequirementCreateWithString(pin, kSecCSDefaultFlags, &requirement);
    }
    if (result == errSecSuccess) {
        result = SecStaticCodeCheckValidity(code, kSecCSStrictValidate, requirement);
    }
    if (requirement) CFRelease(requirement);
    if (code) CFRelease(code);
    return result;
}

@implementation EWEmbeddedAction {
    CFStringRef _pin;
}
- (instancetype)initWithModule:(EWExampleModule)module {
    if (!(self = [super init])) return nil;
    switch (module) {
        case EWFloat:
            _name = @"WindowFloat";
            _pin = CFSTR("cdhash H\"" EW_CDHASH_WindowFloat "\"");
            break;
        case EWTitle:
            _name = @"WindowTitle";
            _pin = CFSTR("cdhash H\"" EW_CDHASH_WindowTitle "\"");
            break;
        default: return nil;
    }
    return self;
}

- (EWAdmission)admitEnabled:(BOOL)enabled hostAPI:(NSInteger)api targetID:(NSString *)target {
    if (!enabled) {
        _status = @"Disabled · no extension code loaded";
        return EWDisabled;
    }

    NSURL *root = NSBundle.mainBundle.bundleURL.URLByResolvingSymlinksInPath;
    NSString *relativeBundle = [NSString stringWithFormat:@"Contents/PlugIns/%@.bundle", _name];
    NSURL *url = [root URLByAppendingPathComponent:relativeBundle isDirectory:YES];
    // Never resolve a link to another bundle, executable or manifest.
    for (NSString *relative in @[@"Contents/Info.plist", [@"Contents/MacOS/" stringByAppendingString:_name]]) {
        NSURL *file = [url URLByAppendingPathComponent:relative];
        if (![file.path isEqualToString:file.URLByResolvingSymlinksInPath.path]) {
            _status = @"Rejected · unexpected embedded path";
            return EWRejected;
        }
    }
    OSStatus signature = verifyPinnedBundle(url, _pin);
    if (signature != errSecSuccess) {
        _status = [NSString stringWithFormat:@"Rejected · signature check failed (%d)", (int)signature];
        return EWRejected;
    }

    NSBundle *bundle = [NSBundle bundleWithURL:url];
    NSDictionary *info = bundle.infoDictionary;
    if (![bundle.bundleIdentifier isEqual:[@"org.extensionworkbench." stringByAppendingString:_name]] ||
        ![info[@"CFBundleExecutable"] isEqual:_name] ||
        ![info[@"NSPrincipalClass"] isEqual:[@"EW" stringByAppendingString:_name]]) {
        _status = @"Rejected · unexpected embedded bundle identity";
        return EWRejected;
    }
    if (![info[@"EWWindowActionAPI"] isEqual:@(api)] || api != EW_WINDOW_ACTION_API) {
        _status = @"Incompatible · window action API version mismatch";
        return EWIncompatibleAPI;
    }
    if (![target isEqual:EW_EXAMPLE_HOST_ID] || ![info[@"EWTargetApplication"] isEqual:target]) {
        _status = @"Incompatible · not an extension for this host";
        return EWWrongTarget;
    }

    if (!_action) {
        ++_loadAttempts;
        NSError *error = nil;
        if (![bundle loadAndReturnError:&error]) {
            _status = [NSString stringWithFormat:@"Rejected · %@", error.localizedDescription];
            return EWRejected;
        }
        Class principal = bundle.principalClass;
        if (!principal || ![[NSBundle bundleForClass:principal] isEqual:bundle] ||
            ![principal conformsToProtocol:@protocol(EWWindowActionV1)] ||
            ![principal instancesRespondToSelector:@selector(setActive:forWorkbenchWindow:)]) {
            _status = @"Rejected · missing window action implementation";
            return EWRejected;
        }
        _action = [[principal alloc] init];
        if (!_action) {
            _status = @"Rejected · window action could not initialize";
            return EWRejected;
        }
    }
    _status = @"Supported · API 1";
    return EWSupported;
}
@end
