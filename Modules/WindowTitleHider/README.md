# MacFoundry Window Title Hider

Independent MPL-2.0 remake of the public description **Hides window titles+icons.**
The [MacForge catalog package](https://github.com/w0lfschild/macplugins/blob/master/packages_v2.plist)
does not state that binary package's license. The separate
[inket/GlobalNoWindowTitle project](https://github.com/inket/GlobalNoWindowTitle) is
[GPL-3.0-or-later](https://github.com/inket/GlobalNoWindowTitle/blob/master/LICENSE#L1-L6):
its project-specific copyright notice explicitly grants version 3 or any later version,
not just a license template. No upstream implementation, assets or binaries were read
or copied. Our MPL-2.0 grant applies only to this independent new implementation and
does not relicense the upstream project or infer the old package's license.

`hideTitle` defaults to `true` and hides both the standard title and document proxy icon.
It does not erase `title`, document names, accessibility titles, represented URL or path.
It uses public `titleVisibility` and `NSWindowDocumentIconButton` UI controls. Disabling
or configuring `hideTitle: false` restores the latest title-visibility request, and only
releases this module's claim on the proxy. A separately enabled Window Icon Hider keeps
it hidden until its own final release. Originally hidden controls stay hidden.

Build: `./Scripts/macfoundry build-module Modules/WindowTitleHider`.
Install, approve each exact target/digest and toggle via the native MacFoundry workflow.
The manifest is an eligibility list, not evidence of execution in TextEdit or Preview.
The dedicated test host is `com.macfoundry.ecosystem.fixture`, separate from Dock fixtures.
Only standard AppKit chrome is covered; custom title views and subclass methods that
do not call AppKit are outside scope. A new host needs explicit allowlisting and an
actual reversible host test. No global process scanning is performed by this module.
