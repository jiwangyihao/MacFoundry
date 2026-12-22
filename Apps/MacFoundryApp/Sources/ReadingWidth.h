/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import <Foundation/Foundation.h>

// Called only by an explicit Manager command, before the regular app starts.
int MFReadingWidth(NSString * _Nonnull app);
int MFCheckReadingWidth(void);
int MFInspectDocumentWindow(void);
