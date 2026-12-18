# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Goodbye: runtime admission and real AppKit close/quit negotiation in an owned host."""
import json
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Runtime"), str(ROOT)]
from ew_framework.manifest import ManifestValidationError, load_manifest_file, validate_config
from Tests.test_sdk_v1_hooks import _can_execute_arm64e

HOST = "com.macfoundry.ecosystem.batch2-fixture"
DEFAULTS = {"enabledOnLastWindowClose": True, "delayMs": 250,
            "respectEditedDocuments": True, "ignoreAuxiliaryPanels": True}


class Goodbye(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_manifest_file(ROOT / "Modules/Goodbye/module.json")

    def test_admission_is_per_target(self):
        m = self.module
        self.assertEqual((m["id"], m["entryDylib"], m["abiVersion"], m["license"], m["conflictPolicy"]),
                         ("com.macfoundry.goodbye", "libGoodbye.dylib", 1, "MPL-2.0", "allow_coexist"))
        self.assertCountEqual(m["targets"], [{"bundleId": target, "minOsVersion": "14.0"}
                                             for target in ("com.apple.TextEdit", "com.apple.Preview", HOST)])
        self.assertEqual(m["author"], "MacFoundry")
        self.assertCountEqual(m["capabilities"], ["observe", "config_ipc"])

    def test_config_defaults_bounds_and_partial_updates(self):
        schema = self.module["configSchema"]
        self.assertEqual(self.module["defaultConfig"], DEFAULTS)
        self.assertEqual(validate_config({}, schema), DEFAULTS)
        for delay in (0, 5000):
            change = {"delayMs": delay, "respectEditedDocuments": False}
            self.assertEqual(validate_config(change, schema), {**DEFAULTS, **change})
        for value in (-1, 5001, 1.0, 1.5, True, "250", None):
            with self.subTest(delay=value), self.assertRaises(ManifestValidationError):
                validate_config({"delayMs": value}, schema)
        for key in DEFAULTS.keys() - {"delayMs"}:
            self.assertIs(validate_config({key: False}, schema)[key], False)
            for value in (0, 1, "false", None):
                with self.subTest(key=key, value=value), self.assertRaises(ManifestValidationError):
                    validate_config({key: value}, schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"target": "*"}, schema)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS and real AppKit windows")
    def test_native_last_window_and_unload(self):
        from Verification.Batch2Modules.run import build_package, run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "Goodbye"
            build_package(package)  # Checks signatures, MH_BUNDLE, both slices and SDK exports.
            source = root / "Host.m"
            source.write_text(HOST_SOURCE, encoding="utf-8")
            for arch in ("arm64", "arm64e"):
                with self.subTest(arch=arch):
                    app = root / f"Host-{arch}.app"
                    binary = app / "Contents/MacOS/GoodbyeHost"
                    binary.parent.mkdir(parents=True)
                    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": HOST, "CFBundleExecutable": binary.name,
                        "CFBundlePackageType": "APPL", "LSUIElement": True,
                    }))
                    run("xcrun", "--sdk", "macosx", "clang", "-arch", arch, "-fobjc-arc", "-Werror",
                        "-Wall", "-Wextra", "-mmacosx-version-min=14.0", f"-I{ROOT / 'SDK/include'}",
                        source, "-framework", "AppKit", "-o", binary)
                    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
                    image = root / f"Goodbye-{arch}.dylib"
                    run("lipo", package / self.module["entryDylib"], "-thin", arch, "-output", image)
                    run("codesign", "--verify", "--strict", image)
                    if arch == "arm64e" and not _can_execute_arm64e():
                        print("Goodbye: arm64e built and verified; host disallows arm64e execution")
                        continue
                    result = subprocess.run([binary, image], text=True, capture_output=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    receipt = json.loads(result.stdout)
                    self.assertEqual(receipt["architecture"], arch)
                    self.assertEqual(receipt["quitRequests"], 4)
                    self.assertIs(receipt["stillResident"], False)
                    print(result.stdout.strip())


HOST_SOURCE = r'''
#import <AppKit/AppKit.h>
#include <dlfcn.h>
#include <ew_module_sdk.h>
#include <string.h>
#include <stdio.h>
#include <unistd.h>

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "Host.m:%d: %s\n", __LINE__, #condition); return 1; } } while (0)
#define LOAD(op) __typeof__(&ew_module_##op##_v1) op = dlsym(handle, "ew_module_" #op "_v1"); CHECK(op)

@interface QuitDelegate : NSObject <NSApplicationDelegate>
@property(nonatomic) NSUInteger requests;
@end
@implementation QuitDelegate
- (NSApplicationTerminateReply)applicationShouldTerminate:(NSApplication *)sender {
    (void)sender;
    ++self.requests;
    return NSTerminateCancel;
}
@end

static NSWindow *show(Class type) {
    NSWindow *window = [[type alloc] initWithContentRect:NSMakeRect(-20000, -20000, 180, 100)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
        backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    [window orderFront:nil];
    return window;
}

static void settle(void) {
    [NSRunLoop.mainRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.16]];
}

static __typeof__(&ew_module_status_v1) status;
static NSDictionary *snapshot(void) {
    char buf[4096];
    if (status(buf, sizeof(buf)) != EW_OK) return nil;
    return [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:strlen(buf)]
        options:0 error:NULL];
}
static BOOL pending(void) { return [snapshot()[@"metrics"][@"pending"] boolValue]; }

int main(int argc, const char **argv) {
    @autoreleasepool {
        CHECK(argc == 2);
        [NSApplication sharedApplication];
        QuitDelegate *delegate = [QuitDelegate new];
        NSApp.delegate = delegate;
        [NSApp finishLaunching];
        void *handle = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!handle) { fprintf(stderr, "%s\n", dlerror()); return 1; }
        LOAD(descriptor); LOAD(init); LOAD(enable); LOAD(configure); LOAD(disable); LOAD(unload); LOAD(probe);
        status = dlsym(handle, "ew_module_status_v1");
        CHECK(status);
        char info[4096];
        CHECK(probe("goodbye-test", info, sizeof(info)) == EW_OK);
        NSDictionary *identity = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:info length:strlen(info)]
            options:0 error:NULL];
        CHECK([identity[@"moduleId"] isEqual:@"com.macfoundry.goodbye"]);
        ew_host_context_v1_t ctx = {.abi_version=1, .struct_size=sizeof(ctx), .host_pid=getpid(),
            .host_uid=getuid(), .target_bundle_id="com.apple.TextEdit", .granted_capabilities=descriptor()->capabilities};
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED); // The claimed bundle must match this process.
        ctx.target_bundle_id = NSBundle.mainBundle.bundleIdentifier.UTF8String;
        ctx.granted_capabilities = 0;
        CHECK(init(&ctx) == EW_ERR_CAPABILITY_DENIED);
        ctx.granted_capabilities = EW_CAP_OBSERVE | EW_CAP_CONFIG_IPC;
        CHECK(descriptor()->capabilities == ctx.granted_capabilities);
        CHECK(strcmp(descriptor()->author, "MacFoundry") == 0);
        CHECK(init(&ctx) == EW_OK);
        CHECK(enable("{\"delayMs\":-1}") == EW_ERR_INVALID_ARG);
        CHECK(enable("{\"delayMs\":5000}") == EW_OK);
        for (NSString *bad in @[@"{\"delayMs\":5001}", @"{\"delayMs\":true}", @"{\"delayMs\":1.0}",
                @"{\"delayMs\":1.5}", @"{\"delayMs\":\"50\"}", @"{\"delayMs\":null}", @"{\"extra\":false}",
                @"{\"respectEditedDocuments\":0}", @"{\"enabledOnLastWindowClose\":false,\"delayMs\":-1}"]) {
            CHECK(configure(bad.UTF8String) == EW_ERR_INVALID_ARG);
        }
        CHECK([snapshot()[@"configuration"][@"delayMs"] integerValue] == 5000);
        CHECK([snapshot()[@"configuration"][@"enabledOnLastWindowClose"] boolValue]);
        CHECK(configure("{\"delayMs\":80}") == EW_OK);

        NSWindow *minimized = show(NSWindow.class);
        minimized.styleMask |= NSWindowStyleMaskMiniaturizable;
        minimized.animationBehavior = NSWindowAnimationBehaviorNone;
        [minimized miniaturize:nil];
        settle();
        CHECK(minimized.miniaturized);
        [show(NSWindow.class) close];
        CHECK(!pending());
        settle();
        CHECK(minimized.miniaturized && delegate.requests == 0);
        CHECK(configure("{\"ignoreAuxiliaryPanels\":false}") == EW_OK);
        [show(NSWindow.class) close];
        settle();
        CHECK(!pending() && minimized.miniaturized && delegate.requests == 0);
        [minimized close];
        CHECK(!pending());
        CHECK(configure("{\"ignoreAuxiliaryPanels\":true}") == EW_OK);

        NSWindow *first = show(NSWindow.class), *last = show(NSWindow.class), *panel = show(NSPanel.class);
        CHECK([snapshot()[@"metrics"][@"visibleWindows"] integerValue] == 2);
        [first close];
        settle();
        CHECK(!pending() && last.visible && delegate.requests == 0);
        [last close];
        CHECK(pending() && delegate.requests == 0);
        settle();
        CHECK(!pending() && panel.visible && delegate.requests == 1);
        [panel close];
        CHECK(!pending());

        [show(NSWindow.class) close];
        CHECK(pending());
        NSWindow *replacement = show(NSWindow.class);
        [NSApp updateWindows];
        CHECK(!pending());
        [replacement orderOut:nil]; // A final recount alone would now quit incorrectly.
        settle();
        CHECK(delegate.requests == 1);

        // A discard can leave both edit indicators set until will-close returns.
        NSDocument *draft = [NSDocument new];
        [NSDocumentController.sharedDocumentController addDocument:draft];
        [draft updateChangeCount:NSChangeDone];
        NSWindow *dirty = show(NSWindow.class);
        dirty.documentEdited = YES;
        [dirty close];
        CHECK(pending() && draft.documentEdited);
        [draft updateChangeCount:NSChangeCleared];
        [NSDocumentController.sharedDocumentController removeDocument:draft];
        CHECK(!NSDocumentController.sharedDocumentController.hasEditedDocuments);
        BOOL retainedEditFlag = dirty.documentEdited && [NSApp.windows containsObject:dirty];
        settle();
        CHECK(!pending() && delegate.requests == 2);
        CHECK(!dirty.visible);
        dirty.documentEdited = NO;

        // A different document that remains edited must veto the delayed request.
        [NSDocumentController.sharedDocumentController addDocument:draft];
        [show(NSWindow.class) close];
        CHECK(pending());
        [draft updateChangeCount:NSChangeDone];
        CHECK(draft.documentEdited);
        settle();
        CHECK(delegate.requests == 2 && !pending());
        [show(NSWindow.class) close];
        CHECK(pending());
        settle();
        CHECK(delegate.requests == 2 && !pending());
        [draft updateChangeCount:NSChangeCleared];
        [NSDocumentController.sharedDocumentController removeDocument:draft];

        // An auxiliary window is ignored for counting, not for edit protection.
        panel = show(NSPanel.class);
        panel.documentEdited = YES;
        [show(NSWindow.class) close];
        CHECK(!pending());
        panel.documentEdited = NO;
        [show(NSWindow.class) close];
        CHECK(pending());
        panel.documentEdited = YES;
        settle();
        CHECK(!pending() && delegate.requests == 2);
        CHECK(configure("{\"respectEditedDocuments\":false}") == EW_OK);
        [show(NSWindow.class) close];
        settle();
        CHECK(delegate.requests == 3);
        panel.documentEdited = NO;
        [panel close];

        CHECK(configure("{\"ignoreAuxiliaryPanels\":false,\"respectEditedDocuments\":true}") == EW_OK);
        panel = show(NSPanel.class);
        [show(NSWindow.class) close];
        CHECK(!pending());
        [panel close];
        CHECK(!pending());
        CHECK(configure("{\"ignoreAuxiliaryPanels\":true,\"delayMs\":0}") == EW_OK);
        [show(NSWindow.class) close];
        CHECK(delegate.requests == 3);
        settle();
        CHECK(delegate.requests == 4);

        CHECK(configure("{\"delayMs\":80}") == EW_OK);
        [show(NSWindow.class) close];
        CHECK(pending());
        CHECK(configure("{\"enabledOnLastWindowClose\":false}") == EW_OK);
        CHECK(!pending() && [snapshot()[@"metrics"][@"observerCount"] integerValue] == 0);
        [show(NSWindow.class) close];
        settle();
        CHECK(delegate.requests == 4);
        CHECK(configure("{\"enabledOnLastWindowClose\":true}") == EW_OK);
        [show(NSWindow.class) close];
        CHECK(pending());
        CHECK(disable() == EW_OK && !pending());
        CHECK([snapshot()[@"state"] isEqual:@"disabled"]);
        [show(NSWindow.class) close];
        settle();
        CHECK(delegate.requests == 4);
        CHECK(enable(NULL) == EW_OK);
        [show(NSWindow.class) close];
        CHECK(pending());
        CHECK(unload() == EW_OK);
        CHECK([snapshot()[@"state"] isEqual:@"uninitialized"] && !pending());
        CHECK(dlclose(handle) == 0);
        BOOL resident = dlopen(argv[1], RTLD_NOLOAD | RTLD_NOW) != NULL;
        CHECK(!resident);
        [show(NSWindow.class) close];
        settle();
        CHECK(delegate.requests == 4);
        NSData *receipt = [NSJSONSerialization dataWithJSONObject:@{@"architecture":identity[@"architecture"],
            @"retainedEditFlagAfterDiscard":@(retainedEditFlag),
            @"quitRequests":@(delegate.requests), @"stillResident":@(resident)} options:0 error:NULL];
        fwrite(receipt.bytes, 1, receipt.length, stdout);
        return 0;
    }
}
'''


if __name__ == "__main__":
    unittest.main()
