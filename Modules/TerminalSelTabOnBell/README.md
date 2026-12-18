# MacFoundry Terminal Select Tab on Bell

When a background tab rings, select it in its own native Terminal tab group.
By default the bell still sounds and the module does not raise the window or
activate Terminal. “Background” means a tab other than the selected one, not
an inactive app. Panels, sheets, windows with an attached sheet, document-modal
windows, floating windows and minimized windows are left alone.

| Setting | Default | Effect |
| --- | --- | --- |
| `selectTabOnBell` | `true` | Select the ringing tab. Turning this off also prevents raising the window. |
| `onlyWhenBackgroundTab` | `true` | Ignore bells in the selected tab and in standalone windows. Turn off to allow raising those windows too. |
| `bringWindowToFront` | `false` | Raise the selected window within Terminal, without asking macOS to activate the app. |
| `suppressBeepOnBackgroundTab` | `false` | Skip Terminal's bell callback for a background tab, independently of selection. This can also suppress its visual bell. |

To raise a standalone window on a bell, keep `selectTabOnBell` enabled and
apply `{"onlyWhenBackgroundTab":false,"bringWindowToFront":true}`. A standalone
window is never a background tab, so its bell is not suppressed.

For example, apply `{"suppressBeepOnBackgroundTab":true}` to silence background
bells while keeping the other settings. Updates accept only the listed JSON
booleans; a rejected patch changes nothing. Disabling stops future actions and
does not undo a tab selection. If another extension blocks removal, the module
stays inactive. Remove the conflicting hook and retry disable or unload.

Targets: Apple Terminal (`com.apple.Terminal`) and the owned
`com.macfoundry.ecosystem.batch2-fixture` on macOS 14.0 or later. The module
requires Terminal's private `TTView` callback `emulatorDidBeep:`. If the class
or compatible callback is missing, enable reports unsupported rather than
guessing from tab titles or intercepting system sounds.

Independent MPL-2.0 remake of the behavior described by
[r4um/TerminalSelTabOnBell](https://github.com/r4um/TerminalSelTabOnBell).
The upstream license is unconfirmed. No upstream code or assets are included.

Build with `./Scripts/macfoundry build-module Modules/TerminalSelTabOnBell`.
Run `python3 -m unittest -v Tests/test_batch10_terminal_sel_tab_on_bell.py`
for the portable manifest and configuration checks. On Apple silicon the same
command also builds and signs arm64 and arm64e slices and tests them in an
invisible offscreen AppKit fixture. It does not launch Terminal.
