# MacFoundry Traffic Lights Disabler

Keep the window controls in place but grey them out so they cannot be clicked.
Unlike Stop Stoplight Light and Less Widgets, this module never changes button
visibility. A button hidden by the app or another module stays hidden. Menu
commands, shortcuts and custom controls are not intercepted.

All three switches default to `true` and take effect without restarting the app:

- `disableClose`: disable the red Close button.
- `disableMinimize`: disable the yellow Minimize button.
- `disableZoom`: disable the green Zoom / full-screen button.

For example, `{"disableZoom": false}` returns the green button to the app without
changing the other two settings. Turning a switch off or unloading restores the
app's latest enabled preference, even if the app requested a change while the
button was greyed out. A rejected update leaves the previous settings in force.

Only visible, titled document windows at the normal window level qualify.
Panels, sheets, floating windows and full-screen windows are excluded. On macOS
14.0 or later, approve TextEdit or Preview individually in MacFoundry. The only
other allowed host is the dedicated Batch 2 fixture.

This is an independent MPL-2.0 implementation for MacFoundry ABI v1, based on the
public description of [indragiek/INTrafficLightsDisabler](https://github.com/indragiek/INTrafficLightsDisabler).
No upstream code or assets are included.

Build with `./Scripts/macfoundry build-module Modules/TrafficLightsDisabler`.
Run `python3 -m unittest Tests.test_batch7_traffic_lights_disabler -v` for the
portable manifest and configuration checks. On Apple silicon this also verifies
both signed slices and runs a disposable offscreen AppKit host for each executable
architecture, without launching TextEdit or Preview.
