# MacFoundry FFS

Click the standard green button to use AppKit's **Zoom** in the current Space.
Click again to return to the previous size. The app chooses its standard frame;
Zoom does not necessarily fill the screen. Option-click requests native full
screen. The menu command and the green button for leaving full screen stay native.

- `zoomOnGreenButton` (default `true`): turn off to pass all clicks back to AppKit.
- `optionClickEntersFullscreen` (default `true`): turn off to Zoom even with Option
  held while green-button Zoom is on. Both settings take effect without a restart.

This is an independent MPL-2.0 implementation of the classic Zoom behavior of
[evanlucas/FFS](https://github.com/evanlucas/FFS) (MIT). No upstream code or
assets are included. This version uses the MacFoundry ABI v1 cooperative action
chain and per-window weak references, not a SIMBL plugin. It leaves button
visibility, target/action and window collection behavior to AppKit, so Less
Widgets and Stop Stoplight Light can independently hide the buttons. Disabling
or unloading the module does not undo a window size the user chose.

Build with `./Scripts/macfoundry build-module Modules/FFS`. Use MacFoundry's
per-target approval for TextEdit or Preview on macOS 14.0 or later. The only
other allowed host is the dedicated Batch 2 fixture. Run
`python3 -m unittest Tests.test_batch5_ffs -v` for the manifest checks and, on
Apple silicon, the disposable AppKit host test. The fixture does not launch
TextEdit or Preview.
