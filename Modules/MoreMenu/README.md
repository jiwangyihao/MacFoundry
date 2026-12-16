# MacFoundry More Menu

Public reference: [moreMenu](https://github.com/w0lfschild/moreMenu), `org.w0lf.moreMenu`
([MIT](https://github.com/w0lfschild/moreMenu/blob/master/LICENSE)).

Use **More → Expand Menus / Collapse Menus** in the current app. `collapsed` sets the
initial state and live updates it. A manual choice is remembered by host bundle ID in
the module's preferences suite. No item titles or document paths are stored. The app
menu remains visible. Existing top-level items stay in place; hidden status and hidden
shortcut eligibility are restored, and newly added or replaced menus are reconciled.
This is a native AppKit implementation, not a copy of the original visual treatment.
It does not rearrange menu extras, status items or another application's menus.

## Build and scope

This independent implementation is MPL-2.0 only for the new code. No upstream source,
artwork, binaries or package licenses were imported or relicensed. Provenance is based
on published descriptions, repository metadata and public AppKit APIs.

From this repository, run `./Scripts/macfoundry build-module Modules/MoreMenu` and
`./Scripts/macfoundry install-module Modules/MoreMenu`. Approve the exact digest of
`com.macfoundry.more-menu` for the chosen target before using `toggle-module`. Changing the package
requires new approval. Shared build headers are in `Modules/Afloat` and `Modules/NoShadows`;
installed images do not require another module to be enabled.

TextEdit and Preview are eligible targets, not verified compatibility claims. The
separate test host is `com.macfoundry.ecosystem.batch3-fixture`.
