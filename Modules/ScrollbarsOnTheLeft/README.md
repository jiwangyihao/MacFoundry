# MacFoundry ScrollbarsOnTheLeft

An independent MPL-2.0 implementation of the left-hand scroll bar described by
[btrask/ScrollbarsOnTheLeft](https://github.com/btrask/ScrollbarsOnTheLeft) (D67).
No upstream code or assets are included. This ABI v1 module targets TextEdit,
Preview and `com.macfoundry.ecosystem.batch2-fixture` on macOS 14 or later.

In standard AppKit document windows, the vertical scroll bar moves to the left
without changing text alignment, writing direction or system preferences.
Overlay bars still fade; the document viewport reserves space for the bar.
Legacy bars use the existing gutter on the opposite side. Panels, sheets and
custom controls that do not use standard `NSScrollView` layout are not covered.

| Setting | Default | Effect |
| --- | --- | --- |
| `enabled` | `true` | Turn off to remove the layout hook and restore native placement immediately. |
| `forceLegacyScrollerStyle` | `false` | Give each managed view a persistent legacy bar. Turn off to use the latest style requested by the app. |
| `skipRightToLeft` | `true` | Leave right-to-left scroll views to AppKit. Turn off to include them without changing direction. |

Settings apply live. Rulers and horizontal bars move with the document.
Disable or unload to restore each view's latest requested style and let
AppKit lay out the views again at their current sizes.

Build with `./Scripts/macfoundry build-module Modules/ScrollbarsOnTheLeft`.
Run `python3 -m unittest -v Tests/test_batch6_scrollbars_left.py` for configuration
checks and, on Apple silicon, signed arm64 and arm64e builds and an offscreen
AppKit test. The arm64e host runs only on systems permitting that ABI.
