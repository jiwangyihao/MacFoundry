# MacFoundry ZestyWin

Independent MPL-2.0 remake of the window vibrancy feature of
[w0lfschild/zestyWin](https://github.com/w0lfschild/zestyWin) (D80, `org.w0lf.zestyWin`).
The historical BSD-like terms are unconfirmed. No upstream source or assets were used.

Unlike the historical plugin, this ABI v1 module targets only TextEdit, Preview and
`com.macfoundry.ecosystem.batch2-fixture` on macOS 14 or later. It adds a single
resizing AppKit visual effect behind the content of each standard document window.
It leaves panels, existing effects and custom drawing alone. An opaque custom view
can still hide the material; Reduce Transparency and window activity also affect it.

Build with `./Scripts/macfoundry build-module Modules/ZestyWin`. Install the package
and approve the exact build for the intended target in MacFoundry. All changes apply live:

| Setting | Default | Choices or effect |
| --- | --- | --- |
| `enabled` | `true` | Set to `false` to remove the effect and restore the original backgrounds. |
| `material` | `hudWindow` | `hudWindow`, `sidebar`, `underWindowBackground`, `popover`, `headerView` |
| `blendingMode` | `behindWindow` | `behindWindow` samples behind the window; `withinWindow` blends inside it. |
| `state` | `active` | `followsWindowActiveState`, `active`, `inactive` |
| `transparentContentBackground` | `true` | Temporarily clear standard scroll and text view backgrounds. Turn off to restore them without removing the effect. |

Disabling or unloading removes only ZestyWin's effects, restores the saved colors and
background drawing flags, and applies the host's latest window opacity request. Run
`python3 -m unittest Tests.test_batch5_zestywin -v` from the repository root for
manifest checks and, on Apple silicon, an AppKit lifecycle test in an owned fixture.
The fixture is not evidence of compatibility with a particular stock app.
