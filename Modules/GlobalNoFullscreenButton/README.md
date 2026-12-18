# MacFoundry Global No Fullscreen Button

Keep the green button for in-place Zoom without moving the window to a new
full-screen Space. Modern macOS also uses this button for tiling, so the
button itself stays visible unless you explicitly hide it. AppKit and the app
still decide which window commands are available.

On macOS 14.0 or later, approve TextEdit, Preview or Terminal individually.
The only other supported host is the dedicated Batch 2 fixture. The settings
apply to visible, titled document windows at the normal window level. Floating
utility windows, sheets, document-modal windows and windows already in native
full screen are left alone. The settings apply again after leaving full screen.

- `disableNativeFullscreen` (default `true`): prevent native Spaces full screen.
- `hideGreenButton` (default `false`): hide the entire green button, including its
  Zoom and tiling controls. This does not hide the red or yellow button.
- `includePanels` (default `false`): also apply these settings to titled panels,
  including floating panels. Sheets and document-modal panels remain excluded.

Changes take effect immediately. For example, `{"hideGreenButton":true}` leaves
both other settings unchanged. Only JSON booleans are accepted. Unknown keys
and invalid values reject the whole update. If a window cannot support the
requested change, all windows keep their previous settings.

FFS can still route a normal click to Zoom. Its Option-click full-screen path
requires a window that permits native full screen. Traffic Lights Disabler and
other modules can still disable or hide the button. Turning off a setting or
unloading restores the app's latest preference, subject to those other rules.

This is an independent MPL-2.0 implementation of the feature described by
[inket/GlobalNoFullscreenButton](https://github.com/inket/GlobalNoFullscreenButton)
(`me.inket.GlobalNoFullscreenButton`, GPL-3.0-or-later). It includes no upstream
code or assets. The MacFoundry ID is `com.macfoundry.global-no-fullscreen-button`.

Build with `./Scripts/macfoundry build-module Modules/GlobalNoFullscreenButton`.
Run `MF_NO_ACTIVATE=1 python3 -m unittest -v Tests/test_batch9_global_no_fullscreen_button.py`
for the portable checks and, on Apple silicon, a disposable offscreen AppKit
host for each supported architecture. No desktop application is launched.
