# MacFoundry Stop Stoplight Light

`hideButtons` defaults to `true` and hides all three standard AppKit traffic lights:
Close, Minimize and Zoom. Set it to `false` to release all three. Missing buttons are
skipped. The module does not change window actions, document proxy icons or custom
controls, or reclaim title-bar space.

Less Widgets can hide the same buttons. Each button stays hidden until its last owner
releases it, then follows the host's latest visibility request, including changes made
while hidden. The standard button and visibility hooks cooperate with Window Title
Hider and Window Icon Hider.

This independent MPL-2.0 implementation follows the public description in
[shishkabibal's StopStoplightLight README](https://raw.githubusercontent.com/shishkabibal/StopStoplightLight/master/README.md).
The upstream [license](https://raw.githubusercontent.com/shishkabibal/StopStoplightLight/main/LICENSE)
is MIT. No upstream implementation, assets or binaries were used. MPL-2.0 covers only
this new implementation.

Build: `./Scripts/macfoundry build-module Modules/StopStoplightLight`.
The manifest permits only TextEdit (`com.apple.TextEdit`), Preview (`com.apple.Preview`)
and the dedicated fixture (`com.macfoundry.ecosystem.batch2-fixture`) on macOS 14.0
or later. Eligibility is not a claim of runtime verification. Use native MacFoundry
installation and per-target/digest approval; no external loader is required or invoked.
