# MacFoundry WindowBlur

WindowBlur filters the live content of visible, titled Terminal windows at
the normal window level, including the focused window by default. It leaves
the title bar, window opacity, background material and terminal data alone.
Borderless popups, sheets, document-modal windows, panels and floating windows
are excluded. Unlike BlurFocus, it does not target TextEdit or Preview.

This is an independent MPL-2.0 implementation inspired by
[jspiros/WindowBlur](https://github.com/jspiros/WindowBlur), without upstream
code or assets. The ABI v1 targets are Terminal and the MacFoundry Batch 2
fixture on macOS 14 or later.

| Setting | Default | Effect |
| --- | --- | --- |
| `radius` | `6.0` | Gaussian blur radius, 0–24. Zero removes the blur. |
| `saturation` | `1.0` | Color saturation, 0–2. Zero gives grayscale; 1 omits the color filter. |
| `onlyWhenUnfocused` | `false` | Set to `true` to leave the active app's key and main windows unfiltered. |

Changes merge with the current settings. Fractional values are supported;
unknown keys, wrong types and out-of-range values reject the whole update.
The content layer runs the host's filters first, then `CIGaussianBlur` and
`CIColorControls` as needed. Neutral settings (0, 1), close, disable and unload
remove only WindowBlur's filters and honor the host's latest layer preferences.
If another hook prevents unload, the effect stops and the module stays loaded
until the hook is removed and unload is retried.

Build with `./Scripts/macfoundry build-module Modules/WindowBlur`. Run
`MF_NO_ACTIVATE=1 python3 -m unittest -v Tests/test_batch9_window_blur.py`
for manifest and configuration checks. On Apple silicon the test also builds
and verifies signed arm64 and arm64e slices and runs an invisible, offscreen
fixture for pixel output, focus, host changes and unload. It never opens Terminal.
