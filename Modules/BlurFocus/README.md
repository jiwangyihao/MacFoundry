# MacFoundry BlurFocus

BlurFocus applies a Core Image `CIGaussianBlur` to visible, titled windows at
the normal window level. The active app's key and main windows stay sharp.
When the app is inactive, both blur too. Panels, sheets, borderless windows
and floating windows are excluded. The filter changes the displayed content,
not the document, window opacity or background material.

This independent MPL-2.0 implementation of the effect described by
[w0lfschild/BlurFocus](https://github.com/w0lfschild/BlurFocus) (D10) uses no
upstream code or assets. The ABI v1 targets are TextEdit, Preview and the
MacFoundry Batch 2 fixture on macOS 14 or later.

| Setting | Default | Effect |
| --- | --- | --- |
| `blurUnfocused` | `true` | Turn off to restore all tracked views. |
| `blurRadius` | `4.0` | Accepts 0–20, including fractions. Zero removes the filter and releases the layer. |
| `includeTitlebar` | `true` | Filter the content view's parent if present. Turn off for content only. Custom chrome outside the selected view is unaffected. |

Changing the radius keeps the view's existing layer in place. On focus,
close, disable or unload, BlurFocus removes only its named filter and keeps
the host's current filters and latest Core Image and layer backing requests.
Module status reports `metrics.blurredWindowCount` and each document window's
`blurred` flag and current `blurRadius`.

Build with `./Scripts/macfoundry build-module Modules/BlurFocus`. Run
`python3 -m unittest -v Tests/test_batch6_blurfocus.py` for portable manifest
and configuration checks. On Apple silicon the same command verifies both
signed slices and runs a nonactivating AppKit fixture for pixel output and
unload. The arm64e fixture runs only if the system permits arm64e execution.
The fixture does not run TextEdit or Preview.
