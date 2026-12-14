# MacFoundry No Shadows

An independent MPL-2.0 implementation of the publicly described behavior of
[MacEnhance/noShadows](https://github.com/MacEnhance/noShadows) (upstream BSD-2-Clause).
No upstream implementation, binaries, artwork or other assets are included or relicensed.

`hideShadow` defaults to `true`. Existing and newly presented AppKit windows lose their
standard shadow. A later `setHasShadow:` request is remembered, not discarded. Setting
`hideShadow` to `false`, disabling or unloading restores the latest requested value.
Custom shadows drawn by the app itself are outside this module's scope.

Build from the repository with `./Scripts/macfoundry build-module Modules/NoShadows`.
Use the native `install-module`, `approve` (specific target and digest), then
`toggle-module` workflow. The modules share main-thread hook-chain coordination and
proxy-icon ownership records attached to their opt-in host. Scalar ownership also
coordinates `hasShadow` with WinBuddy. Each module owns its own configuration and
lifecycle state; no configuration is shared between modules.
The manifest lists eligible hosts, not verified compatibility. A host must actually load
the SDK v1 module and service the main queue. Adding another host requires an explicit
manifest and native allowlist change, a new approval and a reversible test in that host.

## Explicit modern exclusions

Upstream's historical blacklist is not copied. This remake uses a narrower explicit
target allowlist: TextEdit, Preview, `com.macfoundry.ecosystem.fixture` and the dedicated
cross-batch test host `com.macfoundry.ecosystem.batch2-fixture`. Every other bundle is
excluded by both manifest and native init checks, rather than applying to all applications
except a blacklist. This is a safety-oriented scope difference, not a claim of blacklist
format or universal-app compatibility. TextEdit and Preview execution remains unverified
until the integration owner exercises their real lifecycle path.
