# Classic window module verification

Run only `python3 -m unittest Tests/test_classic_window_modules.py -v`. On macOS this
builds and runs real arm64 and arm64e AppKit hosts, dynamically loading all three modules
through their SDK v1 lifecycle. Other platforms check the manifests and explicitly skip
native execution. `python3 Verification/ClassicWindowModules/run.py --arch all` runs the
native part directly. Module packages stay in `build/classic-window-modules/`.
The dedicated `com.macfoundry.ecosystem.fixture` apps, isolated
`ecosystem-fixture-document.txt`, PNGs and per-architecture JSON results stay in
`build/classic-window-modules/ecosystem-fixture/`. This fixture has no sockets; the
integration host owns its separate ecosystem IPC paths. No Dock fixture ID or paths
are used. JSON records the actual host bundle ID; earlier results from other IDs are not
evidence for this host. The native tests also reject the old Dock fixture ID at init.

Each JSON `windowStates` item contains the step, window number, preserved document/name/AX
fields, and `actual` / `expected` arrays in `windowStateFields` order. Recompute equality
for every item, not just the aggregate `ok` flag. The fixture rebuilds a document titlebar,
checks proxy-button restoration, and compares all six method implementations to their pre-load pointers.

`sdkWindowDiagnostics` contains real ABI v1 `status.metrics.windows` receipts for
enabled and independently disabled modules. Each window exposes only `windowNumber`,
`hasShadow`, `titleVisibility`, `proxyPresent` and `proxyHidden`; absent proxies use
JSON `null` for `proxyHidden`. No title, URL or document body is read by this diagnostic
path. Native consumers compare these values against AppKit's current properties,
including a real borderless window without a proxy, rather than echoing configuration.

Exact signed slices are extracted under `build/classic-window-modules/execution/`
and their actual probe architecture/path is verified. `acceptance.json` binds the
universal package hashes and execution-slice hashes to both native results.

The fixture covers existing/new/closed windows, preserved names/AX titles/URLs,
36 enable/disable permutations, pre-hidden UI, repeated operations, live config,
subsequent host requests, background-to-main handoff, unloading a lower hook while
an upper owner remains active, and true `dlclose` image disappearance. No process
attachment, installed runtime replacement, system service manipulation or Dock operation
is performed. TextEdit and Preview remain **unverified** here; manifest eligibility,
compilation and the fixture results must not be presented as their product acceptance.

Cooperating hook nodes are shared via AppKit-associated Foundation containers. Removing
any node rewires its successor before its dylib is unmapped. Proxy ownership uses only
Foundation values and stable SEL keys; no callbacks from an unloaded module remain.
Unknown outside hooks prevent unload with an error rather than claiming success.
Standard AppKit methods are required; an override that never calls AppKit is outside scope.

## Image format and unload

These Objective-C plugin images use `MH_BUNDLE` (linked with `-bundle`), retaining the
schema-v1 `entryDylib` filename suffix `.dylib`. They are loadable by `dlopen`, but are not
link-time dependent dylibs. The image type is checked in addition to the zero-class-section
check, and actual unmapping is asserted with `RTLD_NOLOAD` after lifecycle teardown.
Apple's [dyld MachOAnalyzer::neverUnload](https://github.com/apple-oss-distributions/dyld/blob/main/common/MachOAnalyzer.cpp)
retains Objective-C `MH_DYLIB` images even without classes. No loader flags or system
security settings are changed to get around that rule.
