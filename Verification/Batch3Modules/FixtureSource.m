/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

// Included only by the repository's cooperating host, not by any plugin.
// The dedicated fixture exits when its parent closes stdin. No Dock sockets.
int main(int argc, const char **argv) {
    (void)argc; (void)argv;
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    NSMenu *bar = [NSMenu new];
    for (NSString *title in @[@"Batch Three", @"Document", @"Window"]) {
        NSMenuItem *parent = [bar addItemWithTitle:title action:NULL keyEquivalent:@""];
        parent.submenu = [[NSMenu alloc] initWithTitle:title];
    }
    NSApp.mainMenu = bar;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        char input;
        while (read(STDIN_FILENO, &input, 1) > 0) {}
        dispatch_async(dispatch_get_main_queue(), ^{ [NSApp terminate:nil]; });
    });
    [NSApp run];
    return 0;
}
