# MacFoundry GrayFocus

Independent MPL-2.0 remake of the inactive-window effect described by
[w0lfschild/GrayFocus](https://github.com/w0lfschild/GrayFocus) (D37) and
[cbowns/GrayFocus](https://github.com/cbowns/GrayFocus) (D38). The historical
license terms are unconfirmed. No upstream source, binaries or assets were used.

Unlike the historical Cocoa plug-ins, this ABI v1 module targets only TextEdit,
Preview and `com.macfoundry.ecosystem.batch2-fixture` on macOS 14 or later.
It gives the active app's key and main windows their original color. Other visible
document windows, including those of an inactive app, get a named Core Image
`CIColorControls` filter. Window opacity and document data do not change.

| Setting | Default | Effect |
| --- | --- | --- |
| `desaturateUnfocused` | `true` | Turn off to restore every tracked view immediately. |
| `saturation` | `0.0` | 0 means grayscale, fractions retain some color, and 1 removes the filter and restores the view. |
| `includeTitlebar` | `true` | Filter the content view's parent when available; turn off for content only. |

Changes apply live. On focus, close, disable or unload, GrayFocus removes only
its own filter from the current list, retaining host edits and restoring layer
settings. Custom titlebars drawn outside that view hierarchy are not covered.

Build with `./Scripts/macfoundry build-module Modules/GrayFocus`. Import the
built package and approve only the intended target and reviewed digest. Run
`python3 -m unittest discover -s Tests -p test_batch5_grayfocus.py -v` for the
manifest checks and, on Apple silicon, the isolated offscreen AppKit lifecycle.
The fixture does not establish compatibility with either stock app.
