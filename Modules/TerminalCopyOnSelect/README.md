# MacFoundry Terminal Copy on Select

Independent MPL-2.0 implementation of [TerminalCopyOnSelect, D73](https://github.com/MacEnhance/MacForgeRepo/blob/8cfc36ce41ac1153f99ceb91a80af03834535a45/repo/packages.plist)
([listed project](https://github.com/u-minor/terminalcopyonselect)). No upstream license was
identified in the public listing. No third-party implementation or assets are included.

`copyOnSelect: true` copies only a changed, nonempty **mouse** selection from a terminal
AX text area on release. Uses `NSPasteboardContentsCurrentHostOnly`; the general pasteboard
is not read, logged, synced by Universal Clipboard, or rolled back on disable. An intervening
clipboard update wins. This does not detect sensitive text inside an ordinary selection;
select only text you intend to copy. Password fields, field editors and keyboard selection
are excluded. Disabling restores event dispatch and cancels pending selection tracking.

Build from the repository: `./Scripts/macfoundry build-module Modules/TerminalCopyOnSelect`.
[Target, approval and verification matrix](../../Verification/HostSpecificModules/README.md).
