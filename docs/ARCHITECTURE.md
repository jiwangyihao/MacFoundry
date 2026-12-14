[README](../README.md) | [中文说明](../README.zh-CN.md) | [Security](SECURITY.md) | [SDK](../SDK/README.md)

# MacFoundry Architecture

**MacFoundry** (modern Apple Silicon successor to MacForge; originally prototyped as *ExtensionWorkbench*, <https://github.com/jiwangyihao/MacFoundry>) separates **policy & admission**, **declarative module registry & IPC**, **read-only window observation**, **process-level lifecycle orchestration**, and **host-specific native modules** into cleanly isolated layers.

## System Overview

```mermaid
flowchart TD
  User["Owner (ordinary user, no sudo)"] --> CLI["Scripts/macfoundry (Scripts/ewctl symlink) & ew_framework/ewctl.py"]
  CLI --> Adm["AdmissionStore (MF_STATE_PATH / EW_STATE_PATH, 0600)"]
  CLI --> Reg["ModuleRegistry + manifest.py + AF_UNIX/0600 IPC (MF_MODULES_DIR / EW_MODULES_DIR)"]
  CLI --> Pol["ZeroSlotPolicyStore (11 protected defaults + 250ms debounce, 0600)"]
  CLI --> LA["LaunchAgentManager (~/Library/LaunchAgents/com.extensionworkbench.dock-watch.plist)"]
  LA -->|"launchctl bootstrap gui/$UID"| Daemon["ReconcileDaemon (Runtime/ew_framework/daemon.py)"]
  Adm -->|"Fresh read + TOCTOU SHA-256 check"| Daemon
  Pol -->|"11 protected defaults + excludes + hide_debounce_ms"| Daemon
  PF["build/ew-preflight"] -->|"Live PID / start_time / CDHash / Apple anchor"| Daemon
  Daemon --> Backend["FridaPersistentBackend (Frida 17.27.5 + /tmp/ew-frida-* short cache)"]
  Backend -->|"Supervised child w/ bounded backoff"| Obs["build/dock-space-observer/space-observer"]
  Obs -->|"AX primary OR WindowServer fallback"| ObsDec["SlotPolicy (show / hide / unknown)"]
  ObsDec -->|"JSONL stream"| Backend
  Backend -->|"Asymmetric debounce (hide delayed; show/unknown 0ms)"| Probe["DockZeroSlotProbe.js (QuickJS)"]
  Probe -->|"dlopen / dlclose"| Mod["libew_dock_zero_slot_arm64e.dylib (pure C)"]
  Mod -->|"[dockBar accessingLockedEventQueue:] on DockAnimationThread"| Dock["Apple com.apple.dock"]
```

## 1. Two-Gate Admission & Revocation (`Runtime/ew_framework/admission.py`)

No module or target is admitted by default. Every load requires two independent gates to pass simultaneously:

1. **Gate 1 (`env_opt_in`)**: Persistent boolean in `admission.json` (atomic temp-file + `fsync` + `os.replace`, mode `0600`; override via `MF_STATE_PATH` or `EW_STATE_PATH`). Defaults to `false`. Missing or corrupted JSON fails closed (`store_corrupt=true`, zero load attempts).
2. **Gate 2 (`module_id × target_bundle_id × live code_sha256`)**:
   - Explicit per-target approval records keyed by `(module_id, target_bundle_id)`; wildcard `*` bundle IDs are rejected by `validate_bundle_id`.
   - `dock_zero_slot` requires **dual SHA-256 approvals**: one for the loader script (`DockZeroSlotProbe.js`) and one for the native dylib (`libew_dock_zero_slot_arm64e.dylib`).
   - Before every attach, `FridaPersistentBackend.load()` re-hashes files on disk (TOCTOU guard). During resident operation, `ReconcileDaemon.reconcile_once()` reloads the admission ledger fresh every cycle; any `env-disable`, `revoke`, SHA-256 drift, or store corruption triggers immediate session unload and Dock tile restoration.

## 2. Declarative Manifest, Module Registry & IPC (`manifest.py`, `registry.py`, `ipc.py`, `scaffold.py`)

- **Manifest v1 (`manifest.py`)**: validates `schemaVersion == 1`, `abiVersion == 1`, SemVer `version`, SPDX `license`, relative traversal-free `entryDylib`/`entryProbe`, non-empty wildcard-free `targets` (`[{bundleId, minOsVersion}]`), allowlisted SDK v1 `capabilities` (`observe`, `hook_readonly`, `hook_layout`, `hook_window`, `config_ipc`), `conflictPolicy` (`allow_coexist`, `exclusive_per_target`, `exclusive_capability`), and `configSchema` (strict `integer`/`boolean`/`string`/`array` validation rejecting booleans for integers and unknown keys).
- **Installed Module Store (`registry.py`)**: manages installed modules under `MF_MODULES_DIR` / `EW_MODULES_DIR` (default `~/.local/share/ExtensionWorkbench/modules/<id>/`). `install-module` verifies manifest schema, strict macOS `codesign --verify --strict`, and `conflictPolicy` across installed modules before staging atomically in **unapproved, disabled** fail-closed state. `toggle-module --on` requires a live disk SHA-256 approval in `AdmissionStore`.
- **Atomic 0600 & Local UNIX Socket IPC (`ipc.py`)**: stores validated `config.json` and `state.json` atomically (`0600`). When a module host binds its `0600` `AF_UNIX` socket (bounded below Darwin's 104-byte `sun_path` limit), `module-config` and `module-status` exchange hot configuration updates and live runtime counters (`state`, `activeHooks`, `faultCount`, `metrics`) over the socket, degrading cleanly to atomic file IPC when offline.
- **Developer Toolchain (`scaffold.py` & `Scripts/macfoundry`)**: `new-module` scaffolds ready-to-compile C, Objective-C (zero ObjC class sections), or Swift SDK v1 projects; `build-module` compiles `arm64e` dylibs, ad-hoc signs, verifies `codesign` & zero ObjC class sections, and reports SHA-256.

## 3. Read-Only Preflight (`Sources/Preflight/`)

`build/ew-preflight` outputs schema v1 JSON containing macOS version/build, `csrutil status`, `csrutil authenticated-root status`, Accessibility trust, and live host identity (`pid`, `uid`, `startSeconds`, `startMicroseconds`, `cdhash`, `signingIdentifier`, `executablePath`). For `com.apple.dock`, it additionally verifies the Apple signing anchor and system bundle path. It always reports `admission.assessed = false` and `executionEvidence = "none"`.

## 4. Current-Space Window Observer (`Modules/DockSpaceObserver/`)

Built from `src/Observer.mm` and `src/SlotPolicy.cpp/.hpp` into `build/dock-space-observer/space-observer`:

- **Three-state contract**: emits JSONL records per app (`decision`: `show` | `hide` | `unknown`, `effective`: `1` | `0` | `null`, `space`, `epoch`, `reason`).
- **Space semantics**: tracks ordinary desktop Spaces (`type == 0`) and native fullscreen Spaces (`type == 4`) on single-display topologies via live read-only WindowServer metadata (`CGSCopyManagedDisplaySpaces`). Unsupported topologies fail closed (`space = null`, `decision = unknown`).
- **Window identity without titles**: tracks session-local `AXUIElement` identities (`CFEqual`), never window titles. Cold-started minimized windows with unknown home report `unknown` rather than guessing.
- **Dual observation mode (AX + WindowServer fallback)**: primary mode uses macOS Accessibility (`AXObserver` + 2s periodic reconciliation); under background `launchd` without AX TCC, `Observer.mm` falls back automatically to read-only `CGWindowListCopyWindowInfo` + `CGSCopySpacesForWindows`.

## 5. Native DockZeroSlot Module (`Verification/DockZeroSlot/`)

- **Pure C `arm64e` dylib (`DockZeroSlotModule.c`)**: defines zero Objective-C classes or categories, invoking Dock methods strictly through `objc_msgSend` and runtime ivar inspection so `dlclose()` genuinely unmaps the image (`stillResidentAfterDlclose == false`).
- **Thread-safe Dock mutation**: locates and validates `DockBar` at runtime and executes every tile removal/re-insertion synchronously on `DockAnimationThread` via `[dockBar accessingLockedEventQueue:]`.
- **True zero-slot collapse & exact restoration**: stashes retained `Tile*`, process identity (`pid` + `CPSProcessSerNum`/`EwPSN`), original index, and CALayer subtrees so neighboring tiles shift together and `AXList.width` collapses cleanly, with exact restoration on show or unload.

## 6. Resident Daemon, Asymmetric Debounce & Resilience (`daemon.py`, `policy.py`, `launchagent.py`)

- **Host identity & restart auto-readmission**: tracks target host by 4-tuple `(pid, start_time, cdhash, executable)` and re-evaluates Gate 1 + Gate 2 automatically across Dock restarts.
- **Asymmetric hide debounce (`hide_debounce_ms`, default `250`, range `0..5000`)**: delays `hide` transitions while executing `show`/`unknown` (`Cmd+H`) on a **0ms fast path**.
- **Observer crash auto-restart & circuit breaker**: supervises `space-observer` with bounded exponential backoff (`0.25s..5.0s`), persists `observerRestartCount` and `daemonRssKb`, and uses process-private `0700` `/tmp/ew-frida-*` cache directories cleaned on exit.
- **User LaunchAgent & rollback**: installs only under `~/Library/LaunchAgents/` controlled via `launchctl bootstrap/bootout/print gui/<uid>` — zero `sudo`. `Scripts/macfoundry rollback` performs `env-disable` → `bootout` → plist removal → `DockHealthProbe` AX health check.

## 7. Standalone Module SDK v1 (`SDK/include/ew_module_sdk.h`) & Release Packaging (`Scripts/package_release.py`)

- **SDK v1**: self-contained C ABI (`EW_MODULE_SDK_ABI_VERSION = 1u`) with zero dependency on MacFoundry internal sources.
- **Reproducible Packaging**: `Scripts/package_release.py` produces bit-for-bit deterministic `MacFoundry-<version>-macos-arm64.tar.gz`, verified `hdiutil` UDZO `MacFoundry-<version>-macos-arm64.dmg`, `SHA256SUMS.txt`, and `Packaging/homebrew/macfoundry.rb`, automated via `.github/workflows/{ci,release}.yml`.
