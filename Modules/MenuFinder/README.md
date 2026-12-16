# MacFoundry Menu Finder

Public reference: [MenuFinder](https://github.com/chuthan20/MenuFinder).
Upstream license not identified. This is a local command palette for the current
AppKit main menu, not a system-wide index.

Choose **Find Menu Command…** in the app menu or press Option–Command–K. Set
`shortcutEnabled` to `false` to release the shortcut. Type part of a command or its
menu path. Click a result to invoke its original menu item. Disabled, hidden and
removed items are excluded, except menus temporarily folded by More Menu. Standard
Recent Documents submenus are omitted. Menu titles and queries are never written to
status, disk or IPC. There is no script evaluation or arbitrary command endpoint.
Menus supplied outside the standard `NSMenu` hierarchy are out of scope.

## Build and scope

This independent implementation is MPL-2.0 only for the new code. No upstream source,
artwork, binaries or package licenses were imported or relicensed. Provenance is based
on published descriptions, repository metadata and public AppKit APIs.

From this repository, run `./Scripts/macfoundry build-module Modules/MenuFinder` and
`./Scripts/macfoundry install-module Modules/MenuFinder`. Approve the exact digest of
`com.macfoundry.menu-finder` for the chosen target before using `toggle-module`. Changing the package
requires new approval. Shared build headers are in `Modules/Afloat` and `Modules/NoShadows`;
installed images do not require another module to be enabled.

TextEdit and Preview are eligible targets, not verified compatibility claims. The
separate test host is `com.macfoundry.ecosystem.batch3-fixture`.
