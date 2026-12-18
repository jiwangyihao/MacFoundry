# MacFoundry Finder Sidebar

## Finder Sync extension

The signed `MacFoundry.app` includes **MacFoundry Modules**, a sandboxed Finder Sync extension. It uses Apple's extension point, not the legacy module below. No change to Finder or library validation is required.

1. Enable **MacFoundry Modules** under Finder extensions in System Settings. If needed, add its button using Finder's **Customize Toolbar**.
2. The default folder is `~/.local/share/MacFoundry/modules`. To monitor a different folder, choose **Choose Modules Folder…** and select a directory named `modules` (case insensitive).
3. Drag this root to Favorites yourself to use the sidebar template. Inside a module directory, file badges distinguish `module.json` (orange) from `config.json` (blue); they do not indicate trust, approval or execution.
4. Choose **Stop Marking** from the same menu to stop monitoring. Removing the favorite and disabling the extension are separate Finder and System Settings actions.

You can also manage the installed extension from the CLI:

```sh
macfoundry finder-sync status --json
macfoundry finder-sync enable
macfoundry finder-sync set-root --root "$HOME/Projects/modules"
macfoundry finder-sync disable
```

`set-root` updates the monitored folder without enabling a disabled extension. `disable` stops marking, clears the custom root and disables the extension.

[Apple's Finder Sync guide](https://developer.apple.com/library/archive/documentation/General/Conceptual/ExtensibilityPG/Finder.html) limits sidebar artwork to monochrome templates for monitored roots. It excludes subfolders and system folders such as Desktop, Documents, Downloads and Applications. Colored file badges are **not** colored sidebar icons.

## Legacy window module

This separate module is not a fallback for the extension. On macOS 27.2.1, Finder library validation rejected it. The settings below describe its intended behavior, not confirmed stock Finder support.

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
