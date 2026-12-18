# MacFoundry No Title Bar Terminal

Independent MPL-2.0 implementation of the window appearance described by
[noTitleBar-Terminal](https://github.com/choco/noTitleBar-Terminal) and the shadow option from
[lightWin](https://github.com/will118/lightWin). The upstream licenses are unconfirmed.
No upstream code or assets are included.

Targets: Apple Terminal (`com.apple.Terminal`) and the owned `com.macfoundry.ecosystem.batch2-fixture`
on macOS 14 or newer. Only normal-level titled windows are affected. Panels, sheets and
full-screen windows keep their native appearance.

| Setting | Default | Effect |
| --- | --- | --- |
| `hideTitleBar` | `true` | Extend content into the transparent titlebar. Hide the title, directory icon and three window buttons without changing the working directory, window title, resize controls or native tabs. |
| `movableByBackground` | `true` | While the titlebar is hidden, allow dragging from the window background. Text selection and other view-owned gestures stay with Terminal. Turn off to use the host's setting. |
| `hideShadow` | `false` | Suppress the window shadow independently of the titlebar. |

Use Terminal's menus or keyboard shortcuts for the hidden controls. For a shadowless window,
apply `{"hideShadow":true}`. To return both the titlebar and shadow to Terminal without unloading,
apply `{"hideTitleBar":false,"hideShadow":false}`. Patches accept only the listed boolean keys.
Disabling or unloading releases this module's claims, respecting the host's latest changes and
any remaining cooperative owners. No Terminal profile or shell settings are changed.
If a live change cannot be applied, the module restores the previous settings. If a window
cannot be restored, its claims are released and status reports an error.

Build with `./Scripts/macfoundry build-module Modules/NoTitleBarTerminal`. Install and approve
the exact module and target through MacFoundry. Run
`python3 -m unittest -v Tests/test_batch6_notitlebar_terminal.py` for manifest and configuration
checks. On Apple silicon this also builds and verifies both signed slices and runs an offscreen
AppKit host for each executable architecture. The fixture does not open Terminal.
