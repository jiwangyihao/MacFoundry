# MacFoundry WindowInverter

WindowInverter applies Core Image’s `CIColorInvert` to visible, titled document
windows at the normal window level. It skips panels, sheets, borderless windows
and floating windows. Only the displayed colors change, not the document or
its saved contents.

This independent MPL-2.0 implementation follows the public description of
[NSDex/WindowInverter](https://github.com/NSDex/WindowInverter). No upstream
code or assets were used. The ABI v1 module targets TextEdit, Preview and
`com.macfoundry.ecosystem.batch2-fixture` on macOS 14 or later.

| Setting | Default | Effect |
| --- | --- | --- |
| `enabled` | `true` | Turn off to restore the views and remove the menu command without forgetting window choices. |
| `includeTitlebar` | `true` | Filter the content view’s parent when present. Turn off for content only. Custom chrome outside that view is unaffected. |
| `invertAllWindows` | `true` | Invert documents by default. Turn off to opt in one window at a time. Changing this default clears individual choices. |
| `addMenuItem` | `true` | Show **Window → Invert Window Colors**. Hiding it does not change the filters. |

The command toggles only the key document, falling back to the main document.
A checkmark means that window is inverted. Its choice lasts until the window
closes, the default changes or the module is disabled or unloaded. If the host
has no Window menu or already has a command with the same title or identifier,
WindowInverter leaves the host menu alone.

Live updates keep the backing layer of an unchanged target. When restoring a
view, WindowInverter removes only its own named filter and honors the host’s
current filters and latest Core Image and layer backing requests. Status reports
`metrics.invertedWindowCount`, `metrics.menuItemInstalled` and a `metrics.windows`
entry with `windowNumber` and `inverted` for each eligible document.

Build with `./Scripts/macfoundry build-module Modules/WindowInverter`. Run
`python3 -m unittest -v Tests/test_batch7_window_inverter.py` for portable
manifest and configuration checks. On Apple silicon the same command also
verifies both signed slices and exercises pixels, menu actions and unload in
an offscreen AppKit fixture, not in TextEdit or Preview. The arm64e host runs
only when the system permits arm64e execution.
