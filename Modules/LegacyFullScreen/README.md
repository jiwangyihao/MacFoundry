# MacFoundry Legacy Full Screen

`com.macfoundry.legacy-fullscreen` is an independent MPL-2.0 ABI v1 implementation
of the in-Space full-screen behavior described by
[RJVB/SIMBL-LegacyFullScreen](https://github.com/RJVB/SIMBL-LegacyFullScreen)
(`org.RJVB.LegacyFullScreen`). The upstream license is unconfirmed. No upstream
code, binaries or assets are used.

Build with `./Scripts/macfoundry build-module Modules/LegacyFullScreen`. Import
disabled, review the digest and approve an individual target as in the
[SDK guide](../../SDK/README.md). Only TextEdit (`com.apple.TextEdit`), Preview
(`com.apple.Preview`), Terminal (`com.apple.Terminal`) and
`com.macfoundry.ecosystem.batch2-fixture` on macOS 14.0+ are eligible.

Use **Window → Legacy Full Screen** to toggle the current document without
entering a native full-screen Space. The checkmark tracks each document's
choice. Sheets, panels and native full-screen windows are excluded.

## Configuration

- `activeByDefault` (false): start documents in this mode. Changing the setting
  also updates the selection for tracked documents.
- `coverMenuBar` (true): fill the entire display at floating level. With false,
  use the display's visible frame and leave the window level to the host.
- `hideMenuBar` and `hideDock` (both true): request hiding them while any display
  has a covered window. AppKit requires hiding the Dock when hiding the menu bar.
- `menuTitle` (`Legacy Full Screen`): Window menu label, 1–80 characters.

Updates preserve omitted keys. The four switches accept only booleans. Invalid
values and unknown keys reject the entire update.

Switching apps suspends coverage. Toggling off or closing a document restores
its frame, style, level and collection behavior, including intervening host
requests. The last covered window releases the app's presentation override.
Disable or unload restores all windows and removes the menu item. If another
hook prevents safe removal, remove that hook before retrying unload.

Run `python3 -m unittest -v Tests/test_batch8_legacy_fullscreen.py` for manifest
and configuration checks. On Apple silicon the same command tests both signed
slices in a nonactivating, transparent AppKit host, not the stock applications.
