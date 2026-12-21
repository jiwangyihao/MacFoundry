/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#pragma once

#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#include <ew_module_sdk.h>

#define RW_HOST "org.macfoundry.example.reading-width"
#define RW_MODULE RW_HOST ".plugin"
#define RW_CAPS (EW_CAP_OBSERVE | EW_CAP_HOOK_WINDOW)

BOOL RWInteger(id number, int min, int max);
BOOL RWValidSelection(NSDictionary *selection);
BOOL RWDocumentMatches(id document, NSString *path);
// The returned object retains the actual AX element. Never reselect on teardown.
id RWSelect(NSDictionary *selection, NSArray **baseline);
BOOL RWFrame(id window, CGRect *frame);
BOOL RWResize(id window, NSDictionary *selection, CGFloat width);
