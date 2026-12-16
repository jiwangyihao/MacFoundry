# MacFoundry Win Buddy

Independent MPL-2.0 clean-room remake of the public [winBuddy feature list](https://github.com/w0lfschild/winBuddy/blob/master/readme.md).
Upstream only describes its license as “Pretty much the BSD license” with a no-repackaging request;
exact SPDX terms are **unconfirmed**, not assumed BSD-2-Clause. No upstream implementation or assets were read/copied.

All publicly listed appearance controls are implemented for standard AppKit windows:
`hideShadow` (default true), **full** `hideTitleBar` (default false, clears only the titled style bit),
`border` (false), `borderWidth` (2, range 1–8), `activeBorderColor` (#3B82F6) and
`inactiveBorderColor` (#808080). Key windows in the active app use the active border color.
This is not merely title text hiding. It retains title/file semantics and the remaining style bits.

`hideMenuBarWhenActive` and `hideDockWhenActive` both default **false**. Explicitly enabling them
uses this host's public AppKit presentation options only while the app is active, with restoration
on deactivation or disable. Menu-bar hiding also requires Dock hiding under Apple's option
rules, so the former implies the latter while active. These use `HideDock` / `HideMenuBar`,
not `AutoHide` and not Dock process hooks, preferences or daemon operations. Host presentation
requests are preserved; standard application switching remains available for deactivation.

The Window menu gets a MacFoundry WinBuddy submenu when that menu exists. Its toggles use the same
configuration/lifecycle path; CLI configuration remains available when a host has no Window menu.
A temporary runtime action class is disposed on teardown; there are no compiled class/category
sections, retained menu targets or callbacks into an unloaded image.

Shared scalar ownership and the original cooperative hook chain coordinate shadows with NoShadows;
disabling one does not undo the other. Host changes while forced are restored on final release.
Explicit targets are TextEdit, Preview and `com.macfoundry.ecosystem.batch2-fixture`; a manifest
entry is **not** a compatibility claim. Stock apps remain unverified until W9 accepts their real
lifecycle. Custom-drawn titlebars, borderless-window focus policy and historical blacklist format
are not claimed equivalent. Approved target exclusion replaces the old blacklist; no other process
is discovered or attached by this module.

Build via `./Scripts/macfoundry build-module Modules/WinBuddy`, install, approve the exact SHA/target,
and toggle through the native MacFoundry workflow. The opt-in batch2 fixture exercises the public
controls and reversible ownership; it is never presented as stock-app acceptance.
