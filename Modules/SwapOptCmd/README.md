# MacFoundry SwapOptCmd

Clean-room MPL-2.0 implementation of the public behavior of the SIMBL plug-in
`com.hayatoito.SwapOptCmd`. No upstream GPL code or assets are used.

Targets: Apple Terminal (`com.apple.Terminal`) and the owned test host
`com.macfoundry.ecosystem.batch2-fixture` on macOS 14 or later. The swap applies
only to events delivered to the application. It does not remap the keyboard
system-wide or change Terminal profiles.

| Setting | Default | Effect |
| --- | --- | --- |
| `swapKeyEvents` | `true` | Exchange Option and Command on key down and key up, including repeats. |
| `swapFlagsChanged` | `true` | Exchange the flags on modifier changes, without changing the physical key code. |
| `preserveSystemShortcuts` | `true` | Pass Command-Q, Command-H, Command-M and Command-Tab through unchanged. |
| `bypassWhenIMEComposing` | `true` | Leave events alone while the destination window’s text input client has marked text. Events without a window use the key window. |

With both modifiers down or neither down, the original event passes through.
Otherwise the swap keeps left and right modifiers on their original sides and
preserves other flags, timestamps, window numbers and key codes. Option-F, for
example, sends Command-F rather than Command-ƒ when the keyboard layout supplies
`f` as the base character. Command-to-Option keeps the original characters.

For example, `{"swapFlagsChanged":false}` limits the swap to key events without
changing the other settings. Updates accept only the listed JSON booleans;
an unknown key or invalid value rejects the entire update.

Disabling stops the swap immediately. If an unrelated hook blocks removal,
remove that hook and retry disable or unload before closing the module image.

Build with `./Scripts/macfoundry build-module Modules/SwapOptCmd`. Run
`MF_NO_ACTIVATE=1 python3 -m unittest -v Tests/test_batch9_swap_opt_cmd.py`
for the manifest and configuration checks. On Apple silicon the test also runs
signed arm64 and arm64e fixtures with synthetic events, without opening Terminal,
activating the host or posting keystrokes to other applications.
