# MacFoundry Menufela

An independent MPL-2.0 ABI v1 implementation of the per-application menu bar
and Dock behavior publicly described by [fjolnir/Menufela](https://github.com/fjolnir/Menufela).
The upstream license is unconfirmed. No upstream code, binaries or assets are used.

Build with `./Scripts/macfoundry build-module Modules/Menufela`. Import disabled,
review the digest and approve an individual target as in the [SDK guide](../../SDK/README.md).
Only TextEdit, Preview and `com.macfoundry.ecosystem.batch2-fixture` on macOS 14.0+
are eligible. Menufela changes the approved app's presentation request, not system
preferences. It never targets the Dock process.

## Configuration

- `menuBarMode` and `dockMode` each start at `autoHide` (reveal at the screen edge).
  `hide` hides the item entirely. `default` follows the host for that item; setting
  both to `default` releases the override.
- `onlyWhenActive` starts at `true`. Losing activation restores the latest host
  request; regaining it reapplies the configuration. With `false`, the override
  stays on this app while it is inactive, not on the foreground app.

[AppKit's combination rules](https://developer.apple.com/documentation/appkit/nsapplication/presentationoptions-swift.struct)
take precedence over a mode. A hidden menu bar requires a hidden Dock. An
auto-hiding menu bar needs at least an auto-hiding Dock. If the host requests
an auto-hiding full-screen toolbar, the menu bar must auto-hide rather than
stay hidden. These adjustments do not rewrite the configuration or toggle
full screen. Only the four menu bar and Dock visibility flags are overridden.

Disable or unload restores the host's latest valid request, including changes
made while overridden. If an uncoordinated hook replaces the setter, remove
that hook before retrying the failed change or unload.

Run `python3 -m unittest Tests.test_batch7_menufela -v` for portable manifest
and configuration checks. On Apple silicon the native test also verifies both
signed slices and runs a nonactivating AppKit fixture for each executable
architecture. It does not launch or establish compatibility with the stock apps.
