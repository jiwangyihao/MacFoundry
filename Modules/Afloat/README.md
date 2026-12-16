# MacFoundry Afloat

Public reference: [Afloat](https://github.com/w0lfschild/afloat), `net.infinite-labs.Afloat`.
The repository license is classified as **NOASSERTION**, not a grant to reuse code.
This port implements the four window controls specified for this batch.
Only standard titled AppKit document windows in the approved target are selected.
Panels and sheets are excluded. `windowNumber: 0` selects all such windows, including
future ones; a positive number selects just that live `NSWindow.windowNumber` (shown
in the SDK status `metrics.windows` without document names). Do not reuse numbers
across launches. Approve each target separately. Settings are per module, not per file.

| Setting | Effect |
|---|---|
| `alwaysOnTop` | Raise to at least floating level. Default on. |
| `opacity` | 0.2–1.0. A value of 1 releases this override. |
| `clickThrough` | Ignore mouse input. Off by default. |
| `allSpaces` | Join all Spaces instead of moving to the active Space. Off by default. |

Afloat and AfloatX share the original properties, not their settings. Either owner can
request floating, mouse pass-through or joining Spaces. If both request transparency,
AfloatX wins. Removing either owner recomputes the result from the latest host requests;
the last release restores them. During full screen, level and Spaces overrides yield to
AppKit. A property readback does not prove visibility on another display or Space.

Use the separate MacFoundry Manager to set `clickThrough` to `false` in **both**
requesting modules or disable them. This does not require clicking a transparent window.
Confirm the independent control channel is live before enabling mouse pass-through.
This port does not implement inversion, outlines, send-to-back, focus follows mouse,
transient focus movement, or the original Dock or Window menu integration.

## Build and scope

This independent implementation is MPL-2.0 only for the new code. No upstream source,
artwork, binaries or package licenses were imported or relicensed. Provenance is based
on published descriptions, repository metadata and public AppKit APIs.

From this repository, run `./Scripts/macfoundry build-module Modules/Afloat` and
`./Scripts/macfoundry install-module Modules/Afloat`. Approve the exact digest of
`com.macfoundry.afloat` for the chosen target before using `toggle-module`. Changing the package
requires new approval. Shared build headers are in `Modules/Afloat` and `Modules/NoShadows`;
installed images do not require another module to be enabled.

TextEdit and Preview are eligible targets, not verified compatibility claims. The
separate test host is `com.macfoundry.ecosystem.batch3-fixture`.
