# MacFoundry FullscreenER

`com.macfoundry.fullscreen-er` unlocks resizing and native full screen for
visible, titled document windows at the normal window level. It enables the
standard green button without changing its visibility, target or action.
[FFS](../FFS/README.md) (`com.macfoundry.ffs-zoom`) can still route a click to
Zoom and Option-click to full screen. Sheets are always excluded.

On macOS 14.0 or later, approve TextEdit (`com.apple.TextEdit`), Preview
(`com.apple.Preview`) or Terminal (`com.apple.Terminal`) individually. The only
other allowed host is `com.macfoundry.ecosystem.batch2-fixture`.

- `allowResize` (default `true`): make the window resizable.
- `enableFullscreen` (default `true`): allow the window to enter its own full-screen Space.
- `includePanels` (default `false`): also apply these settings to titled panels.
- `relaxSizeLimits` (default `true`): lift finite maximum widths and heights.
  Keep each minimum unless the app fixed that dimension at a single size.

Boolean updates take effect immediately. For example, `{"includePanels":true}`
leaves the other settings unchanged. Unknown keys and non-booleans reject the
entire update.

Disabling or unloading restores each window's latest requested style,
full-screen behavior, size limits and green-button state. If an external hook
blocks removal, the windows are still restored. Remove the conflicting hook
and retry disable or unload before closing the module image.

This is an independent MPL-2.0 implementation of the window behavior of
[fullscreenER and _fullscreenER](https://github.com/w0lfschild/fullscreenER)
for MacFoundry ABI v1. No upstream code or assets are included.

Build with `./Scripts/macfoundry build-module Modules/FullscreenER`. Run
`python3 -m unittest -v Tests/test_batch8_fullscreen_er.py` for the portable
contracts and, on Apple silicon, signed offscreen AppKit tests with FFS in both
load orders. The fixture does not launch the target apps.
