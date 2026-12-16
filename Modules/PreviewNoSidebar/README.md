# MacFoundry Preview No Sidebar

Independent MPL-2.0 recreation of [PreviewNoSidebar, D63](https://github.com/elanini/PreviewNoSidebar/blob/master/README.md).
No upstream source license identified; no upstream implementation or assets included.
The original public description covers PDFs. This version also handles file-backed images.

`hideOnOpen: true` collapses the standard AppKit sidebar once for each newly presented
PDF or image window. Existing windows, non-document panels and already hidden sidebars are
left alone. Changing the sidebar later transfers control back to the user. Turning the
option off or disabling restores only the sidebars still owned. No saved layout preference
is edited. A custom sidebar or an in-place document switch in an existing window is not a
new standard split-view window.

The controller tree is checked first. Only when the window has no root controller does
the module inspect existing split views for a loaded `NSSplitViewController` delegate.
Only items with the sidebar behavior qualify. Already collapsed and non-collapsible
sidebars remain unchanged and do not increment the effect count.

While enabled, `status.metrics.windowStructures` describes
visible document windows by number, controller classes, loaded split-view hierarchy,
pane state and split item behavior. It contains no document titles, URLs or text.
Use a 64 KiB status buffer; check `structuresTruncated` and each window's `truncated`
flag before interpreting missing nodes. Existing windows remain excluded from folding.

Build: `./Scripts/macfoundry build-module Modules/PreviewNoSidebar`.
[Target, approval and verification matrix](../../Verification/HostSpecificModules/README.md).
