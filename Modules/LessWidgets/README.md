# MacFoundry Less Widgets

Choose which standard AppKit traffic lights to hide. The three boolean settings are
independent:

| Setting | Default | Button |
| --- | --- | --- |
| `hideClose` | `false` | Close |
| `hideMinimize` | `true` | Minimize |
| `hideZoom` | `true` | Zoom |

The public [LessWidgets description and README](https://github.com/btrask/LessWidgets)
mention hiding window widgets and a hover highlight next to the close box, but do not
specify a complete default set. Leaving Close under host control is a conservative new
choice, not a claim about historical defaults. The upstream license is unknown. No
upstream implementation, assets or binaries were used. MPL-2.0 applies only to this
independent implementation.

`false` releases that button rather than forcing it visible. Stop Stoplight Light can
keep it hidden; once the last owner releases it, the host's latest visibility request
applies. The hooks cooperate with Window Title Hider and Window Icon Hider. Missing
buttons are skipped. The module does not reflow the title bar or change window actions,
document proxy icons or custom controls.

Build: `./Scripts/macfoundry build-module Modules/LessWidgets`.
The manifest permits only TextEdit (`com.apple.TextEdit`), Preview (`com.apple.Preview`)
and the dedicated fixture (`com.macfoundry.ecosystem.batch2-fixture`) on macOS 14.0
or later. Eligibility is not a claim of runtime verification. Use native MacFoundry
installation and per-target/digest approval; no external loader is required or invoked.
