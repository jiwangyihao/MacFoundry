/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#pragma once
#include "ew_module_sdk.h"

#define HOST_ID "org.macfoundry.example.dock-observer"
#define MODULE_ID HOST_ID ".plugin"
#define FIXTURE_A "com.extensionworkbench.ZeroSlotFixture"
#define FIXTURE_B FIXTURE_A "B"

// Closed set of canonical v1 configurations; no arbitrary paths or selectors.
#define SELECT_A "[\"" FIXTURE_A "\"]"
#define SELECT_B "[\"" FIXTURE_B "\"]"
#define SELECT_AB "[\"" FIXTURE_A "\",\"" FIXTURE_B "\"]"

#ifdef __APPLE__
int dock_snapshot(const char *selection, char *out, size_t cap);
#endif
