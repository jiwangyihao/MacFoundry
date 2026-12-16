# Batch 2 window module verification

Run `python3 -m unittest Tests/test_batch2_modules.py -v` from the repository root.
The portable tests use the runtime's manifest and configuration validators. They check
host eligibility, coexistence, independent button settings, defaults, unknown keys,
boolean types and Win Buddy's border-width limits. Outside macOS the native test is
skipped, not simulated.

On an Apple silicon Mac with the macOS SDK, an active GUI session and support for
both requested architectures, run `python3 Verification/Batch2Modules/run.py --arch all`
for the native checks alone. `--arch arm64` or `--arch arm64e` selects just one host;
a single-host report is not evidence for both. The driver signs and launches only
its own `com.macfoundry.ecosystem.batch2-fixture` apps. It does not attach to another
process, operate on the production Dock, or run TextEdit or Preview. Those stock hosts
are eligible by manifest but **unverified** by this fixture.

The two exact fixture app paths are launched normally through public LaunchServices
with `NSWorkspace.OpenConfiguration`, not by changing activation state or posting fake
active notifications. The bounded launcher accepts only this build's two app paths,
slice paths and fresh run directories. It controls only the new instance returned by
that launch, observes its actual termination, and checks the native result's PID/run ID.
Each `fixture/run-<arch>-<run-id>/` retains its own result and launch receipt; focus and
system-presentation checks still read real AppKit/WindowServer state.

## What the fixture checks

- MEMiniMe compacts a standard toolbar without replacing it. Stop Stoplight Light
  and Less Widgets control the same three traffic lights, together or individually.
- Win Buddy covers shadows, the titled style bit, focus borders and active-application
  presentation. `hideMenuBarWhenActive` and `hideDockWhenActive` both default to
  `false`. When enabled, they fully hide the requested UI while the host is active,
  rather than auto-hiding it. AppKit requires hiding the Dock when hiding the menu
  bar. On deactivation or disable, the host's latest presentation options are
  restored. No system preferences are changed.
- Mixed cases exercise the first batch's shadow, title and document-proxy behavior.
  A shared scalar owner record keeps each host request separately from the effective
  value. Releasing one claim must not cancel another. The final release restores the
  latest host request, including a request made while an effect was active. Shared
  hook chains must still work when a lower owner is disabled or unloaded first.

The four new packages are built directly under `build/batch2-modules/`. The three
packages under `compat/` are fresh builds of the first-batch **sources**, not the
frozen packages in `build/classic-window-modules/`. No frozen package is rebuilt or
replaced. The driver verifies signatures, both `arm64` and `arm64e` slices, SDK v1
exports and the unloadable `MH_BUNDLE` image type despite the `.dylib` suffix. The
ban on Objective-C class/category definitions and thread-local storage applies to
the plugins, not the host. Thin app bundles and private fixture documents stay under
`build/batch2-modules/fixture/`.

## Evidence

The driver compares the actual host bundle ID and architecture with the requested
host and checks `actual` against `expected` for every `windowStates` row. It hashes
all seven manifests and signed universal images before execution and checks them
after each host exits. Any mismatch fails the run. `build/batch2-modules/acceptance.json`
contains the complete `results` and a `packages` map keyed by relative package path,
with `manifestSHA256` and `binarySHA256` for each. Because dyld can select arm64e
from a universal image even in an arm64 host, execution uses exact signed slices
extracted with `lipo -thin` under `execution/<architecture>/`. The `execution` record
binds each actual slice's manifest/image hashes to the source universal package;
slice signatures, architecture, module probes and post-run hashes are all checked.
Standard output summarizes assertions, scenarios and window-state counts instead
of printing all observations. No architecture mismatch is accepted as success.

To run the original classic consumer fixture separately on both architectures:

```sh
python3 -c 'from Verification.Batch2Modules.run import verify_first_batch_consumers; verify_first_batch_consumers()'
```

This stages the unmodified classic driver and fixture with current first-batch sources,
shared headers and SDK header in `build/batch2-modules/compat-repo/`. Its build products
and fixture results stay within that tree, separate from the batch 2 acceptance report.
