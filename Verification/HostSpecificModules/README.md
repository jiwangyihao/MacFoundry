# Host-specific module verification

Each independent package uses SDK ABI v1, an explicit target plus the dedicated
`com.macfoundry.ecosystem.hosts-fixture`, and only `observe`, `hook_window` and
`config_ipc` capabilities. The host adapter is part of the signed plugin; no daemon or
scanner is bundled. The compile-time lifecycle header and make rules live in
`Modules/TerminalCopyOnSelect`. Packages are independent at runtime.

| Package | Eligible stock host (observed on macOS 27.2.1) | Required public UI | Stock acceptance |
| --- | --- | --- | --- |
| [TerminalCopyOnSelect](../../Modules/TerminalCopyOnSelect/README.md) | `com.apple.Terminal` 2.15 (488.9) | Mouse-tracked AX text area with selected range and selected text | Unverified: selection attributes and event routing not confirmed |
| [PreviewNoSidebar](../../Modules/PreviewNoSidebar/README.md) | `com.apple.Preview` 11.0 (1147.1.10) | New document window with a collapsible sidebar item in the controller tree or, without a root controller, on a split view's delegate | Two inspected windows had no root controller and already collapsed sidebars. Visible collapse and restoration pending stock verification. |
| [FinderSidebar](../../Modules/FinderSidebar/README.md) | `com.apple.finder` 27.2 (1865.1.20) | Sidebar split item, source-list outline, standard cell image and URL-backed position | Unverified: an AX outline does not establish an AppKit source list or cell implementation |

`python3 -m unittest Tests/test_host_specific_modules.py -v` builds both native slices,
installs each package via `Scripts/macfoundry install-module` in a temporary profile,
checks rejection before approval and for an undeclared target, approves the exact digest
for the fixture only and calls `toggle-module`. The fixture loads the installed image,
checks its own identity and SDK status, exercises hot configuration, toggles off, restores
UI and checks actual unmapping. Disk intent alone is not proof of an effect. No stock app
is opened or attached. The verification process uses no external command socket.

The arm64e run installs the universal package. The arm64 run installs its separately
signature-verified arm64 slice, since the system can select arm64e from a universal image
even in an arm64 host. Both runs approve the actual installed digest and verify the plugin
architecture reported by the SDK probe. Receipts distinguish `sha256` (tested image) from
`universalSha256` (distribution package).

`build/host-specific-modules/<Package>/` contains the manifest and plugin. Each run writes
`evidence/<architecture>/<Package>/result.json` below that build directory. The terminal
scenario temporarily redirects `+[NSPasteboard generalPasteboard]` in the fixture process
to a unique named board, then restores the original method and checks the saved real board's
change count. The plugin always uses the general pasteboard API. The test copies only
generated text. Preview creates its own PDF, PNG and text control;
Finder compares a standard sidebar against an unrelated list and a same-named custom URL.
Non-macOS runs only check manifests and explicitly skip native acceptance.
