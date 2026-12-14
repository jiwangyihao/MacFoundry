# MacFoundry Window Icon Hider

Independent MPL-2.0 remake of the public description **Hides window icons on (almost) all apps.**
The [MacForge catalog package](https://github.com/w0lfschild/macplugins/blob/master/packages_v2.plist)
does not state that binary package's license. The separate
[inket/GlobalNoWindowIcon project](https://github.com/inket/GlobalNoWindowIcon) is
[GPL-3.0-or-later](https://github.com/inket/GlobalNoWindowIcon/blob/master/LICENSE#L1-L6):
its project-specific notice explicitly grants version 3 or any later version, rather than
merely including the license's application template. No upstream implementation, artwork
or binaries were read or copied. MPL-2.0 applies only to our new implementation; it neither
relicenses upstream GPL code nor determines the old catalog package's license.

`hideIcon` defaults to `true`. The standard document proxy button is hidden without
clearing the represented URL, filename, title or document metadata. A shared ownership
record preserves the latest host `setHidden:` request. This module and Window Title Hider
may enable, disable and unload in either order. Only the last owner restores the proxy.
There are no hard-coded window counts or strong references retaining closed windows.

Build: `./Scripts/macfoundry build-module Modules/WindowIconHider`.
Installation, per-target/digest approval and toggling use native MacFoundry commands.
The dedicated test host is `com.macfoundry.ecosystem.fixture`, separate from Dock fixtures.
The manifest lists eligible targets, not verified execution. A new host requires explicit
allowlisting and a reversible test. Custom proxy widgets that do not use standard AppKit
controls are outside scope. No process discovery, external loading or Dock policy is added.
