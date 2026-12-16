# MacFoundry Finder Sidebar

Independent MPL-2.0 remake of the Finder portion of the public
[colorfulSidebar description](https://github.com/w0lfschild/colorfulSidebar/blob/master/README.md)
([MIT repository](https://github.com/w0lfschild/colorfulSidebar/blob/master/LICENSE)). The
separate [colorfulSidebarX catalog package, D20](https://github.com/MacEnhance/MacForgeRepo/blob/8cfc36ce41ac1153f99ceb91a80af03834535a45/repo/packages.plist)
does not declare its license there. No icon lists, images or upstream code are included.

`colorIcons: true` uses Apple system-symbol palettes for URL-confirmed Home, Desktop,
Documents, Downloads, Applications, Music, Movies and Pictures in a standard Finder
source list. It leaves custom, unidentified and non-template images unchanged. Disabling
restores original images unless the host replaced them. It does not reskin unrelated
image views, open/save panels, third-party favorites or labels that merely match a folder.

`windowNumber` optionally limits the effect to one live Finder window. Its default,
`0`, keeps the original all-window behavior. Changing the selection restores icons
in the previous window before applying the new selection.

Build: `./Scripts/macfoundry build-module Modules/FinderSidebar`.
[Role requirements, approval and verification matrix](../../Verification/HostSpecificModules/README.md).
