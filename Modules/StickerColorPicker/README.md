# MacFoundry StickerColorPicker

A clean-room MPL-2.0 implementation of the note color choices described for
[shishkabibal/StickerColorPicker](https://github.com/shishkabibal/StickerColorPicker)
(MIT). No upstream code, binaries or assets are used. The only ABI v1 targets
are Stickies (`com.apple.Stickies`) and `com.macfoundry.ecosystem.batch2-fixture`
on macOS 14.0 or later.

Choose **Color → Sticker Color Picker** (under **Window** if Color is absent)
to change just the key note, falling back to the main note. **Restore Default**
returns that note to its own original colors. A note needs an editable text
view, not a standard title bar. Panels, sheets and their parents, document-modal
windows, miniaturized windows and non-normal window levels are excluded.

| Setting | Default | Effect |
| --- | --- | --- |
| `preset` | `black` | Choose `black` (white on black), `orange` (black on `#FF9500`), `slate` (white on `#374151`), `custom` or `none` (restore). |
| `backgroundHex` | `#1E1E22` | Custom background in sRGB `#RRGGBB`. |
| `textHex` | `#F5F5F7` | Custom text and insertion point in sRGB `#RRGGBB`. |
| `applyToNewWindows` | `true` | Apply the default to new notes. When off, use the menu to opt in. |
| `addColorMenu` | `true` | Show the submenu without replacing a conflicting host item. |

Enabling or explicitly setting `preset` applies it to all open notes, replacing
individual choices. Other patches keep those choices. Supply a JSON object;
unknown keys, wrong types or invalid hex digits reject the entire patch.
Disable keeps the configuration for the next enable. Close, disable and unload
restore the original backgrounds, drawing flags, text and caret colors. If a
foreign hook blocks removal, the UI is already restored; release that hook and
retry disable or unload before closing the module image.

Status reports `metrics.styledWindowCount`, `metrics.activePreset` (focused
note, otherwise the configured preset; `none` when inactive) and
`metrics.menuInstalled`.

Build with `./Scripts/macfoundry build-module Modules/StickerColorPicker`.
Run `python3 -m unittest -v Tests/test_batch11_sticker_color_picker.py` for
portable contract checks. On Apple silicon the same command builds and signs
arm64 and arm64e offscreen AppKit hosts; arm64e execution requires OS support.
The fixture does not launch Stickies.
