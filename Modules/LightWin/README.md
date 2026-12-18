# MacFoundry LightWin

`com.macfoundry.light-win` gives Terminal a full-size, shadowless window without
removing native resizing or tab groups. On macOS 14.0 or later, the only allowed
hosts are Terminal (`com.apple.Terminal`) and the owned test fixture
(`com.macfoundry.ecosystem.batch2-fixture`). Only normal-level titled windows
qualify. Panels, sheets, floating windows and full-screen windows are excluded.

All four settings are booleans and default to `true`:

- `borderless`: extend content into the transparent titlebar and hide the title,
  directory icon and window buttons. Menu commands and shortcuts still work.
- `shadowless`: suppress the window shadow independently of the titlebar.
- `movableByBackground`: allow dragging from the window background without
  taking over gestures handled by the content view.
- `preserveTabs`: keep the host's native tabbing policy. Turn off to disallow
  tabbing for ungrouped windows without splitting existing groups.

Live updates change only the supplied keys. For example, `{"shadowless":false}`
returns shadow control to the host unless NoShadows or NoTitleBarTerminal still
suppresses it. Unknown keys and non-boolean values reject the entire update.

Disabling or unloading releases only LightWin's changes. NoTitleBarTerminal can
still hide the titlebar and enable background dragging. The last owner restores
the host's latest requests, including the directory icon's visibility. If an
uncoordinated hook prevents safe removal, remove it and retry unloading before
closing the module image.

This independent MPL-2.0 ABI v1 implementation follows the public description of
[lightWin](https://github.com/will118/lightWin) (`org.craptech.lightWin`). No
upstream code or assets are included.

Build with `./Scripts/macfoundry build-module Modules/LightWin`. Run
`python3 -m unittest -v Tests/test_batch8_light_win.py` for manifest and
configuration checks. On Apple silicon the same command also verifies signed
arm64 and arm64e builds and exercises both unload orders in an offscreen AppKit
fixture without opening Terminal.
