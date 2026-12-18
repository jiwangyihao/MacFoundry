/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#include <ew_module_sdk.h>

/* The descriptor and its strings live in the image, independent of Swift state. */
EW_DEFINE_MODULE_V1(
    "com.macfoundry.example.swift-observer",
    "1.0.0",
    "MacFoundry",
    "MPL-2.0",
    "com.extensionworkbench.ZeroSlotFixture",
    EW_CAP_OBSERVE | EW_CAP_CONFIG_IPC,
    "Standalone Swift arm64e observer module using MacFoundry SDK v1"
)
