<div align="center">

<p>
  <strong>English</strong> &nbsp;·&nbsp; <a href="README.zh-CN.md">简体中文</a> &nbsp;·&nbsp; <a href="LICENSE">MPL-2.0</a>
</p>

<h1>
  <img src="docs/assets/macfoundry-wordmark.svg" alt="MacFoundry · Apple Silicon · macOS 14+ · v0.7.1" width="420" />
</h1>

<p>
  <strong>A macOS extension framework with a native manager and a plugin SDK.</strong>
</p>

<p>
  <img src="docs/assets/macfoundry-app-showcase.png" alt="MacFoundry’s Ecosystem view showing historical projects and local source manifests." width="820" />
</p>

<p>
  <sub>Development build in <strong>Isolated State Mode</strong>. A matching source manifest does not verify a binary or a running app.</sub>
</p>

</div>

- **Core features:** MacFoundry.app brings the module list, environment diagnostics, and activity logs together in one window.
- **Target approvals:** Check which apps are approved for the installed binary. Partial approval is not full approval, and the switch shows intent, not live execution.
- **Plugin SDK:** Build ABI v1 modules in C, Objective-C or Swift. [Afloat](Modules/Afloat) and [Win Buddy](Modules/WinBuddy) declare both TextEdit and Preview as targets. [Preview No Sidebar](Modules/PreviewNoSidebar) is specific to Preview.
- **Batch 5 modules:** [Goodbye](Modules/Goodbye) asks the app to quit after the last document window closes. [FFS](Modules/FFS) makes the green button zoom, [GrayFocus](Modules/GrayFocus) desaturates inactive windows, and [ZestyWin](Modules/ZestyWin) adds a translucent backdrop.
- **Batch 6 modules:** [BlurFocus](Modules/BlurFocus) blurs unfocused document windows. [ScrollbarsOnTheLeft](Modules/ScrollbarsOnTheLeft) moves vertical scroll bars to the left without changing text direction. [NoTitleBarTerminal](Modules/NoTitleBarTerminal) hides Terminal’s title bar while keeping native tabs.
- **Batch 7 modules:** [Menufela](Modules/Menufela) controls menu bar and Dock visibility per app. [Traffic Lights Disabler](Modules/TrafficLightsDisabler) disables individual window buttons without hiding them. [WindowInverter](Modules/WindowInverter) inverts colors in one or all document windows.
- **Screenshot checks:** [Verification/ScreenshotDiff/assert_diff.py](Verification/ScreenshotDiff/assert_diff.py) compares existing PNGs or checks that an effect appears and then disappears on unload.

> **System requirements:** Apple Silicon, macOS 14 or later. The offline SDK checks need no changes to System Integrity Protection (SIP) or Authenticated Root. System-host modules may require a less restrictive SIP configuration than the macOS default. A declared target is not proof of compatibility.

## Install

**DMG** — download [MacFoundry-v0.7.1-macos-arm64.dmg](https://github.com/jiwangyihao/MacFoundry/releases/tag/v0.7.1) and drag `MacFoundry.app` into `/Applications`. The app is the manager; the CLI and SDK are in `CLI-SDK` on the disk image. If you have no existing runtime or Homebrew installation, copy that folder to the standard location before opening the manager:

```sh
root="$HOME/.local/share/MacFoundry"
mkdir -p "$root" && test ! -e "$root/runtime" && ditto "/Volumes/MacFoundry v0.7.1/CLI-SDK" "$root/runtime"
```

Dragging the app alone does not replace an existing external runtime. The Manager in this source tree refuses an external CLI if its version is missing or different. Use `MacFoundry.app/Contents/MacOS/MacFoundry --selftest-resolve` to inspect the selected paths and versions without running the CLI.

**Homebrew**

```sh
brew install --formula Packaging/homebrew/macfoundry.rb
```

**CLI (from source)**

```sh
./Scripts/macfoundry doctor
./Scripts/macfoundry install
./Scripts/macfoundry enable
./Scripts/macfoundry status
./Scripts/macfoundry disable
```

To build the Manager, select an existing valid code-signing identity in `CODESIGN_IDENTITY`, then run `make manager-app`. Missing or ambiguous identities fail; there is no ad-hoc fallback. `make deploy-runtime` updates only the external Python runtime, without compiling Swift, signing the App, or changing its embedded resources.

`make manager-app-unsigned` builds `build/manager-app/unsigned/MacFoundry.app` without a certificate. Tag pushes and **Unsigned release validation** on GitHub-hosted macOS produce only `unsigned-validation` workflow artifacts, never a release or Homebrew formula.

**Catalog review:** Run `python3 Verification/CatalogManager/generate.py --check` from the checkout. A clean result is silent; drift returns a nonzero exit code and lists only the differences. Omit `--check` to regenerate the Manager resource from the reviewed history, native associations and local manifests. Regeneration does not certify any binary.

**Release verification:** `python3 Scripts/check_release_catalog.py --source-only` is for development without build output. The default check requires the complete build index. **Publish signed release** requires a protected `main`, a matching tag, the `macfoundry-signing` environment and a dedicated signing runner. It rejects missing or stale indexes and checks the Manager, unpacked archive and read-only mounted DMG before publication. Unsigned validation artifacts are not releases.

`make -f Apps/MacFoundryApp/Makefile verify-sign` only verifies an existing bundle and its designated requirement. It does not build, select a signing identity, or sign; a missing bundle fails. Repeating `make manager-app` with unchanged contents and the same actual certificate does not sign again, including when that certificate is selected by an equivalent name instead of its fingerprint.

Moving an ad-hoc installation to certificate signing may require one standard Accessibility confirmation. Subsequent builds keep the same designated requirement while the bundle ID and certificate remain the same; certificate rotation or expiry can require a new review.

### Production pair replacement and recovery (0.7.3 candidate)

Use the packaging checkout for the commands below, not the extracted source. The Manager 0.7.3 (9) and CLI-SDK must come from the same frozen revision. On Apple Silicon macOS, use a separately signed Manager from that revision; these commands only build the CLI-SDK and stage the pair. The `v0.7.2` tag and assets remain unchanged.

```sh
git archive cc7d45c6ce4e1629001d873945f2c52e094c0c4c | tar -x -C "$release_source"
python3 Scripts/build_production_runtime.py --source-root "$release_source" --output-dir "$cli_sdk"
python3 Scripts/stage_manager_release.py --app "$signed_app" --identity "$approved_leaf_sha1" \
  --cli-sdk "$cli_sdk" --output-dir "$pair_dir"
```

Set these variables to reviewed absolute paths; `release_source` must be an empty directory, `cli_sdk` and `pair_dir` must not exist, and their parents must exist. `signed_app` is the existing signed Manager; `approved_leaf_sha1` is its independently approved 40-hex certificate fingerprint. Staging verifies the complete source/catalog/native payload; it does not execute candidate Python code. The printed pair digest is an inventory, not approval.

Run replacement as the non-root console login user, with no `MF_`/`EW_` CLI, repository or state overrides. It targets `/Applications/MacFoundry.app` and `~/.local/share/MacFoundry/runtime`; the existing external venv, admission, policy and LaunchAgent configuration must remain unchanged. After independent approval of the pair digest:

```sh
python3 Scripts/replace_manager.py "$pair_dir" --apply "$approved_pair_sha256" \
  --manage-dock-watch --manage-finder
# Keep the exact pair.json path printed as “Recovery transaction”. To undo:
python3 Scripts/replace_manager.py --restore "$pair_json" --manage-dock-watch --manage-finder
```

- **Normal App recovery:** The transaction persists backups before normally terminating this user's exact installed Manager and waiting for its observer children to exit. Installation relaunches the Manager in the background; if dock-watch was loaded, the App must supply its approved observer session. The lifecycle flags explicitly authorize this product's dock-watch stop/restart and Finder Sync deselection/restoration, never killing Finder or changing permissions. Restore requires the same flags used for installation and restores the captured Manager-running state.
- **Native plist fallback:** If Python cannot parse an installed LaunchAgent plist, the tool scans its raw text for product dependencies and asks `/usr/bin/plutil -convert json -o - -- PATH` to parse it natively. It still checks converted dependencies. Conversion failures include the path and stop the operation; malformed or unrelated jobs are not silently skipped. This preflight precedes stopping the Manager.
- **Same-snapshot ages:** Readiness derives `nativeStatusAgeMs` and observer `censusAgeMs` from timestamps in the same raw daemon snapshot, retaining its health/error fields. Missing, invalid, future or stale timestamps fail readiness, as do mismatched live writer/registered owner-reader-broker identities, generations or unhealthy native hooks. A timeout saves `watch-timeout-*.json` beside `pair.json`, with raw status, registration/identity errors and unmet fields.
- **Original degraded recovery:** Rollback may restore the captured dock-watch failure only when its health summary matches the original baseline with a non-null error. `original-degraded` is explicitly **not healthy**; different failures are rejected. A missing original observer session is not silently upgraded. Keep both swap slots and the trusted transaction's own `pair.json` until recovery is complete; interrupted restoration can retry `--restore`, but an already-restored receipt is rejected. If preferences or CLI links changed, review the displaced state before explicitly authorizing the current digest with `--restore-settings CURRENT_SHA256`; protected policy/LaunchAgent changes are not overridden.

### Manager UI-only snapshot (unreleased)

To review the layout without opening a window or calling the CLI, build this branch with `make manager-app` on macOS, then run from the repository root:

```sh
build/manager-app/MacFoundry.app/Contents/MacOS/MacFoundry \
  --smoke-ui-only --smoke-snapshot build/manager-ui.png \
  --smoke-tab modules --smoke-report build/manager-ui.json
```

`--smoke-snapshot` requires a PNG path. The JSON report goes to stdout; optional `--smoke-report` saves a copy to a separate path. `--smoke-tab` accepts `environment` (default, alias `env`), `modules` (`mod`), `ecosystem` (`catalog`) or `activity` (`logs`).

- **UI-only:** With `mode: "ui-only"` and `okScope: "render-only"`, `ok: true` means only that Manager rendered its own view and wrote a nonempty PNG. `badgeState`, `diagnostics`, `service`, `permissions` and `systemEffects` are `not_checked`; `doctorLoaded`, `statusLoaded` and `policyLoaded` are `false`.
- **Live diagnostics:** `--smoke-snapshot` without `--smoke-ui-only` refreshes data via the CLI before drawing Manager’s window content. Check the diagnostic results separately; `ok` does not mean the environment is ready.
- **System window acceptance:** Neither snapshot captures the system desktop. You must personally confirm the expected effect in the actual target window.

## Finder integration

The signed app includes **MacFoundry Modules**, an optional [Finder Sync extension](Modules/FinderSidebar/README.md). Enable it in System Settings or run `macfoundry finder-sync enable`. It monitors `~/.local/share/MacFoundry/modules` by default. To change the folder, use **Choose Modules Folder…** in the Finder toolbar menu. Drag the folder to Favorites for a sidebar icon. The extension does not recolor built-in favorites or approve any plugin.

## Build and review plugins

From a checkout or the extracted `CLI-SDK` directory, with Xcode Command Line Tools installed:

```sh
make check-sdk check-sdk-v1-hooks
make -C SDK/examples/reading_width test
```

The checks run in local test processes. To try a complete packaged C module, run `make -C SDK/examples/minimal_observer` and choose its directory in **Modules → Import Module…**. Import leaves it disabled.

For a multi-target module such as [Afloat](Modules/Afloat), review the SHA-256 in **Target Approvals…** and approve only the intended app. Approval for TextEdit does not cover Preview. Review the instance report, not the switch, for live status.

**Service and module status:** In this isolated example, the service is `Active` while Dock Zero-Slot still shows `disable_requested`. The module has not confirmed unloading. A service refresh does not change that status.

<img src="docs/assets/macfoundry-module-pending.png" alt="The Modules tab shows an active service and a pending Dock Zero-Slot unload." width="820" />

**Live target receipt:** The installed, signed MacFoundry 0.7.3 Manager reports the actual Dock PID and process start with `Running (active receipt)`. Its own view below reads the production CLI; it is not a screenshot of effects in TextEdit or Preview.

<img src="docs/assets/macfoundry-module-active.png" alt="MacFoundry 0.7.3 Modules view showing the real Dock PID and a running active instance receipt." width="820" />

The [SDK guide](SDK/README.md) covers the lifecycle, build commands and additional examples. See [architecture](docs/ARCHITECTURE.md) for the runtime design.

### Reading Width

The [Reading Width host](SDK/README.md#reading-width) runs outside TextEdit and Preview. The macOS `test` target above includes these offline checks. To run them separately after building:

```sh
SDK/examples/reading_width/build/reading-width --check-selection TextEdit 12 /absolute/path/notes.txt 760
SDK/examples/reading_width/build/reading-width --check-selection Preview 12 /absolute/path/book.pdf 900
SDK/examples/reading_width/build/reading-width --check
```

- `--check-selection` validates arguments only. The sample PID and paths need not exist. It does not load the plugin.
- `--check` loads the actual adjacent `ReadingWidth.bundle` twice in the same host process. Each cycle checks that invalid contexts and out-of-order calls are rejected, verifies clean state after unload, then closes the bundle and expects `RTLD_NOLOAD=present->NULL` before any reload.
- Neither check uses Accessibility or proves that a window resized or was restored. Only run a live session without either flag on your own Mac with Accessibility access you have already granted, using your open document and its app's real PID.

## License

[MPL-2.0](LICENSE)
