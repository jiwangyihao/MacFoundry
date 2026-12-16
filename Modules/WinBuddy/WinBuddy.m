/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>
#include <math.h>
static int validateWinBuddy(NSDictionary *config);
#define MODULE_ID "com.macfoundry.win-buddy"
#define MODULE_DESCRIPTION "Reversible shadows, full titlebars, focus borders and active-app presentation"
#define MODULE_VALIDATE validateWinBuddy
#include "../MEMiniMe/Batch2Module.h"

static IMP originalStyle, originalPresentation;
static NSMapTable<NSWindow *, CALayer *> *borders;
static NSMapTable<NSWindow *, NSView *> *borderViews;
static NSHashTable<CALayer *> *allBorders;
static NSMapTable<NSWindow *, NSArray *> *detachedToolbars;
static NSMenuItem *menuRoot;
static id actionTarget;
static Class actionClass;
static NSDictionary *colorConfiguration;
static NSColor *activeBorderColor, *inactiveBorderColor;

static NSDictionary *moduleDefaults(void) {
    return @{@"hideShadow":@YES, @"hideTitleBar":@NO, @"border":@NO, @"borderWidth":@2,
             @"activeBorderColor":@"#3B82F6", @"inactiveBorderColor":@"#808080",
             @"hideMenuBarWhenActive":@NO, @"hideDockWhenActive":@NO};
}

static NSColor *parseColor(NSString *text) {
    if (text.length != 7 || ![text hasPrefix:@"#"]) return nil;
    const char *utf8 = text.UTF8String;
    unsigned int rgb = 0;
    for (int i = 1; i <= 6; ++i) {
        unsigned char c = utf8[i];
        unsigned int digit;
        if (c >= '0' && c <= '9') digit = c - '0';
        else if (c >= 'A' && c <= 'F') digit = c - 'A' + 10;
        else if (c >= 'a' && c <= 'f') digit = c - 'a' + 10;
        else return nil;
        rgb = (rgb << 4) | digit;
    }
    return [NSColor colorWithSRGBRed:((rgb >> 16)&255)/255.0 green:((rgb >> 8)&255)/255.0 blue:(rgb&255)/255.0 alpha:1];
}

static int validateWinBuddy(NSDictionary *config) {
    double width = [config[@"borderWidth"] doubleValue];
    if (!isfinite(width) || width < 1 || width > 8 || !parseColor(config[@"activeBorderColor"]) ||
        !parseColor(config[@"inactiveBorderColor"])) return EW_ERR_INVALID_ARG;
    return EW_OK;
}

static void styleSetter(NSWindow *window, SEL cmd, NSWindowStyleMask requested) {
    if (!pthread_main_np()) {
        ((void (*)(NSWindow *,SEL,NSWindowStyleMask))originalStyle)(window,cmd,requested);
        return;
    }
    NSWindowStyleMask effective = mfBeginRequest(window,@selector(styleMask),requested);
    if ((window.styleMask & NSWindowStyleMaskTitled) && !(effective & NSWindowStyleMaskTitled) && window.toolbar) {
        if (!detachedToolbars) detachedToolbars = [NSMapTable weakToStrongObjectsMapTable];
        [detachedToolbars setObject:@[window.toolbar, @(window.toolbar.visible)] forKey:window];
    }
    @try { ((void (*)(NSWindow *,SEL,NSWindowStyleMask))originalStyle)(window,cmd,effective); }
    @finally { mfEndRequest(window,@selector(styleMask)); }
    NSArray *toolbar = [detachedToolbars objectForKey:window];
    if ((window.styleMask & NSWindowStyleMaskTitled) && toolbar) {
        if (!window.toolbar) window.toolbar = toolbar[0];
        if (window.toolbar == toolbar[0]) window.toolbar.visible = [toolbar[1] boolValue];
        [detachedToolbars removeObjectForKey:window];
    }
}
static void presentationSetter(NSApplication *app, SEL cmd, NSApplicationPresentationOptions requested) {
    ((void (*)(NSApplication *,SEL,NSApplicationPresentationOptions))originalPresentation)(app,cmd,
        mfBeginRequest(app,@selector(presentationOptions),requested));
    mfEndRequest(app,@selector(presentationOptions));
}

static void menuAction(id target, SEL cmd, NSMenuItem *item) {
    (void)target; (void)cmd;
    NSString *key = item.representedObject;
    BOOL next = ![configuration[key] boolValue];
    NSDictionary *change = @{key:@(next)};
    NSData *data = [NSJSONSerialization dataWithJSONObject:change options:0 error:NULL];
    NSString *json = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    int rc = onMain(^int{ return updateConfiguration(json.UTF8String, NO); });
    if (rc != EW_OK) { runtimeError = rc; NSBeep(); }
}

static int installMenu(void) {
    NSMenu *windowMenu = NSApp.windowsMenu;
    if (!windowMenu) return EW_OK; // CLI config works in hosts with no Window menu.
    char name[128];
    snprintf(name,sizeof(name),"MFWinBuddyAction_%d_%p",getpid(),(void *)&menuAction);
    actionClass = objc_allocateClassPair(NSObject.class,name,0);
    if (!actionClass) return EW_ERR_RUNTIME;
    if (!class_addMethod(actionClass,sel_registerName("activateItem:"),(IMP)menuAction,"v@:@")) {
        objc_disposeClassPair(actionClass); actionClass=Nil; return EW_ERR_RUNTIME;
    }
    objc_registerClassPair(actionClass);
    // The temporary class adds only an action method, never ivars. AppKit can
    // retain the target until its event pool drains, beyond module teardown.
    actionTarget = [NSObject new];
    object_setClass(actionTarget, actionClass);
    NSString *menuTitle = [NSString stringWithUTF8String:"MacFoundry WinBuddy"];
    menuRoot = [[NSMenuItem alloc] initWithTitle:menuTitle action:NULL keyEquivalent:@""];
    NSMenu *submenu = [[NSMenu alloc] initWithTitle:menuTitle];
    submenu.autoenablesItems = NO;
    NSArray *entries = @[@[@"Hide Window Shadow",@"hideShadow"], @[@"Hide Full Titlebar",@"hideTitleBar"],
        @[@"Focus Border",@"border"], @[@"Hide Menu Bar While Active",@"hideMenuBarWhenActive"],
        @[@"Hide Dock While Active",@"hideDockWhenActive"]];
    for (NSArray *entry in entries) {
        NSString *title = [[NSString alloc] initWithUTF8String:[entry[0] UTF8String]];
        NSMenuItem *item = [[NSMenuItem alloc] initWithTitle:title action:sel_registerName("activateItem:") keyEquivalent:@""];
        item.target = actionTarget;
        item.representedObject = [[NSString alloc] initWithUTF8String:[entry[1] UTF8String]];
        [submenu addItem:item];
    }
    menuRoot.submenu = submenu;
    [windowMenu addItem:menuRoot];
    return EW_OK;
}

static int moduleInstall(void) {
    int rc=hookWindow(@selector(setStyleMask:),(IMP)styleSetter,&originalStyle);
    if (rc==EW_OK) rc=hookClass(NSApplication.class,@selector(setPresentationOptions:),(IMP)presentationSetter,&originalPresentation);
    if (rc==EW_OK) rc=installMenu();
    borders=[NSMapTable weakToStrongObjectsMapTable];
    borderViews=[NSMapTable weakToWeakObjectsMapTable];
    allBorders=[NSHashTable weakObjectsHashTable];
    return rc;
}

static void removeBorder(NSWindow *window) {
    [[borders objectForKey:window] removeFromSuperlayer];
    NSView *view=[borderViews objectForKey:window];
    if (view) mfReleaseProperty(view,@selector(wantsLayer));
    [borders removeObjectForKey:window];
    [borderViews removeObjectForKey:window];
}

static int moduleApply(NSWindow *window) {
    if (colorConfiguration != configuration) {
        activeBorderColor = parseColor(configuration[@"activeBorderColor"]);
        inactiveBorderColor = parseColor(configuration[@"inactiveBorderColor"]);
        colorConfiguration = configuration;
    }
    if ([configuration[@"hideShadow"] boolValue]) {
        int rc=mfEnsureBooleanSetter(window,@selector(hasShadow),@selector(setHasShadow:));
        if (rc!=EW_OK) return rc;
        mfClaimBits(window,@selector(hasShadow),@selector(setHasShadow:),1,0);
    }
    if ([configuration[@"hideTitleBar"] boolValue])
        mfClaimBits(window,@selector(styleMask),@selector(setStyleMask:),NSWindowStyleMaskTitled,0);
    if ([configuration[@"border"] boolValue]) {
        NSView *frame=window.contentView.superview;
        if ([borderViews objectForKey:window] != frame) removeBorder(window);
        if (frame) {
            int rc=mfEnsureBooleanSetter(frame,@selector(wantsLayer),@selector(setWantsLayer:));
            if (rc!=EW_OK) return rc;
            mfClaimBits(frame,@selector(wantsLayer),@selector(setWantsLayer:),0,1);
            CALayer *border=[borders objectForKey:window];
            if (!border || border.superlayer != frame.layer) {
                [border removeFromSuperlayer];
                border=[CALayer layer]; border.name=[NSString stringWithUTF8String:"com.macfoundry.win-buddy.focus-border"];
                border.frame=frame.layer.bounds; border.autoresizingMask=kCALayerWidthSizable|kCALayerHeightSizable;
                border.zPosition=10000; border.cornerRadius=7;
                [frame.layer addSublayer:border];
                [allBorders addObject:border];
                [borders setObject:border forKey:window]; [borderViews setObject:frame forKey:window];
            }
            double width=[configuration[@"borderWidth"] doubleValue];
            if (border.borderWidth != width) border.borderWidth=width;
            NSColor *color=NSApp.isActive && window.isKeyWindow ? activeBorderColor : inactiveBorderColor;
            if (!border.borderColor || !CGColorEqualToColor(border.borderColor,color.CGColor)) border.borderColor=color.CGColor;
        }
    } else removeBorder(window);
    NSUInteger visibility=NSApplicationPresentationAutoHideDock|NSApplicationPresentationHideDock|
        NSApplicationPresentationAutoHideMenuBar|NSApplicationPresentationHideMenuBar;
    BOOL menu=[configuration[@"hideMenuBarWhenActive"] boolValue], dock=[configuration[@"hideDockWhenActive"] boolValue];
    if (NSApp.isActive && (menu || dock)) {
        NSUInteger flags=NSApplicationPresentationHideDock;
        if (menu) flags|=NSApplicationPresentationHideMenuBar;
        mfClaimBits(NSApp,@selector(presentationOptions),@selector(setPresentationOptions:),visibility,flags);
    } else mfReleaseProperty(NSApp,@selector(presentationOptions));
    for (NSMenuItem *item in menuRoot.submenu.itemArray)
        item.state=[configuration[item.representedObject] boolValue] ? NSControlStateValueOn : NSControlStateValueOff;
    return EW_OK;
}

static void moduleRestore(void) {
    for (NSWindow *window in detachedToolbars.keyEnumerator.allObjects)
        mfReleaseProperty(window, @selector(styleMask));
    detachedToolbars = nil;
    for (CALayer *border in allBorders) [border removeFromSuperlayer];
    allBorders=nil; borders=nil; borderViews=nil;
    colorConfiguration=nil; activeBorderColor=nil; inactiveBorderColor=nil;
    for (NSMenuItem *item in menuRoot.submenu.itemArray) {
        item.action = NULL;
        item.target = nil;
    }
    [menuRoot.menu removeItem:menuRoot];
    menuRoot = nil;
    if (actionTarget) {
        object_setClass(actionTarget, NSObject.class);
        actionTarget = nil;
    }
    if (actionClass) { objc_disposeClassPair(actionClass); actionClass=Nil; }
}
