[README](../README.md) | [中文说明](../README.zh-CN.md) | [Security](SECURITY.md) | [SDK](../SDK/README.md)

# ExtensionWorkbench Architecture

ExtensionWorkbench separates **policy & admission**, **read-only window observation**, **process-level lifecycle orchestration**, and **host-specific native modules** into cleanly isolated layers.

## System Overview

```mermaid
flowchart TD
  User["Owner (EUID 501, no sudo)"] --> Ewctl["Scripts/ewctl & Runtime/ew_framework/ewctl.py"]
  Ewctl --> Adm["AdmissionStore (~/.config/ExtensionWorkbench/admission.json, 0600)"]
  Ewctl --> Pol["ZeroSlotPolicyStore (~/.config/ExtensionWorkbench/zero_slot_policy.json, 0600)"]
  Ewctl --> LA["LaunchAgentManager (~/Library/LaunchAgents/com.extensionworkbench.dock-watch.plist)"]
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

1. **Gate 1 (`env_opt_in`)**: Persistent boolean in `admission.json` (atomic temp-file + `fsync` + `os.replace`, mode `0600`). Defaults to `false`. Missing or corrupted JSON fails closed (`store_corrupt=true`, zero load attempts).
2. **Gate 2 (`module_id × target_bundle_id × live code_sha256`)**:
   - Explicit per-target approval records keyed by `(module_id, target_bundle_id)`; wildcard `*` bundle IDs are rejected by `validate_bundle_id`.
   - `dock_zero_slot` requires **dual SHA-256 approvals**: one for the loader script (`DockZeroSlotProbe.js`) and one for the native dylib (`libew_dock_zero_slot_arm64e.dylib`).
   - Before every attach, `FridaPersistentBackend.load()` re-hashes files on disk (TOCTOU guard). During resident operation, `ReconcileDaemon.reconcile_once()` reloads the admission ledger fresh every cycle; any `env-disable`, `module-revoke`, SHA-256 drift, or store corruption triggers immediate session unload and Dock tile restoration.

## 2. Read-Only Preflight (`Sources/Preflight/`)

`build/ew-preflight` outputs schema v1 JSON containing macOS version/build, `csrutil status`, `csrutil authenticated-root status`, Accessibility trust, and live host identity (`pid`, `uid`, `startSeconds`, `startMicroseconds`, `cdhash`, `signingIdentifier`, `executablePath`). For `com.apple.dock`, it additionally verifies the Apple signing anchor and system bundle path. It always reports `admission.assessed = false` and `executionEvidence = "none"`.

## 3. Current-Space Window Observer (`Modules/DockSpaceObserver/`)

Built from `src/Observer.mm` and `src/SlotPolicy.cpp/.hpp` into `build/dock-space-observer/space-observer`:

- **Three-state contract**: emits JSONL records per app (`decision`: `show` | `hide` | `unknown`, `effective`: `1` | `0` | `null`, `space`, `epoch`, `reason`).
- **Space semantics**: tracks ordinary desktop Spaces (`type == 0`) and native fullscreen Spaces (`type == 4`) on single-display topologies via live read-only WindowServer metadata (`CGSCopyManagedDisplaySpaces`). Unsupported topologies fail closed (`space = null`, `decision = unknown`).
- **Window identity without titles**: tracks session-local `AXUIElement` identities (`CFEqual`), never window titles. A window minimized after being observed normal on the same Space generation retains its confirmed home Space (`minimized_on_known_home` -> `show` on home Space, `minimized_on_other_desktop` -> `hide` on other Spaces). Cold-started minimized windows with unknown home report `unknown` rather than guessing.
- **Dual observation mode (AX + WindowServer fallback)**:
  - Primary mode uses the macOS Accessibility API (`AXUIElementCopyAttributeValue` + `AXObserver` notifications + 2s periodic reconciliation).
  - When running under a background `launchd` LaunchAgent without Accessibility TCC, `Observer.mm` automatically falls back to read-only `CGWindowListCopyWindowInfo` + `CGSCopySpacesForWindows` so the daemon continues producing accurate current-Space `show`/`hide`/`unknown` decisions without requiring interactive TCC prompts.

## 4. Native DockZeroSlot Module (`Verification/DockZeroSlot/`)

- **Pure C `arm64e` dylib (`DockZeroSlotModule.c`)**: intentionally defines zero Objective-C classes or categories (`@interface`/`@implementation`), invoking Dock methods strictly through `objc_msgSend` and runtime ivar inspection. Because the ObjC runtime holds no permanent class metadata pointing into the image, `dlclose()` genuinely unmaps the dylib on unload (`stillResidentAfterDlclose == false`).
- **Thread-safe Dock mutation**: locates `DockBar` at runtime and validates its Objective-C class name before touching any state. Every tile removal (`hide`) and re-insertion (`show`) executes synchronously on `DockAnimationThread` via `[dockBar accessingLockedEventQueue:]` + `[queue addBlock:]` + `[animationThread wakeup]`.
- **True zero-slot collapse & exact restoration**: hides unpinned app tiles by removing them from the live tile list and stashing the retained `Tile*`, process identity (`pid` + `CPSProcessSerNum`/`EwPSN` to defeat PID reuse on hidden-state quit/relaunch), original index, and CALayer subtrees (`_layer`, `_indicatorLayer`, `_progressLayer` plus superlayers). Neighboring tiles shift together and `AXList.width` collapses cleanly (no empty gap). Restoring re-inserts the tile at its saved position; `drop_dead` releases stashed entries for apps that quit while hidden; `uninstall` restores all stashed tiles before `dlclose()`.
- **Loader (`DockZeroSlotProbe.js`)**: QuickJS Frida script loaded into `com.apple.dock` that runs `dlopen`, verifies in-process identity challenge (`pid`/`uid`/executable), bridges `apply_decision` / `drop_dead` / `status` / `uninstall` RPCs, and enforces `dlclose` on teardown.

## 5. Resident Daemon, Asymmetric Debounce & Resilience (`Runtime/ew_framework/daemon.py` & `policy.py`)

- **Host identity & restart auto-readmission**: `ReconcileDaemon` tracks the target host by 4-tuple `(pid, start_time, cdhash, executable)`. When Dock restarts (`P1 -> P2`), the daemon detects the identity change, re-evaluates Gate 1 + Gate 2 fresh from disk, re-admits the new Dock process automatically, increments `restartReadmissionCount`, and re-converges hidden slots.
- **Asymmetric hide debounce (`hide_debounce_ms`, default `250`, range `0..5000`)**:
  - `hide` transitions are delayed by `hide_debounce_ms` via a tokenized per-bundle timer and re-validated against both latest `desired_decisions` and `ZeroSlotPolicyStore` before committing.
  - `show` and `unknown` (including `Cmd+H` application hide, where AX reports hidden apps as unreadable -> `unknown`) execute on a **0ms fast path**: immediately cancelling any pending hide timer (zero flicker across rapid `8×60ms` open/close oscillations) and immediately restoring any hidden slot (zero false hides).
- **Observer crash auto-restart**: `FridaPersistentBackend` (and the standalone soak controller `everyday_soak.py`) supervises the `space-observer` child process in a dedicated supervisor loop. If `space-observer` exits unexpectedly (including `SIGKILL` recovery verified during 60s soak), pending hides are cleared and the observer is restarted with bounded exponential backoff (`0.25s .. 5.0s`) without detaching the Dock Frida session. `observerRestartCount` and `daemonRssKb` are persisted atomically into `<label>.status.json`.
- **Short Frida cache isolation**: `Verification/Frida/frida_cache.py` creates a process-private `0700` directory under `/tmp/ew-frida-*` before importing Frida to stay safely below Frida 17.27.5's 256-byte GLib `dylib_path_storage` limit, and removes it cleanly on shutdown.
- **Circuit breaker**: consecutive load failures apply bounded exponential backoff and trip an open circuit breaker until host identity or approved code changes.

## 6. User LaunchAgent Lifecycle & Rollback (`Runtime/ew_framework/launchagent.py` & `Scripts/ewctl`)

- Installs only to `~/Library/LaunchAgents/com.extensionworkbench.dock-watch.plist` (`KeepAlive: {SuccessfulExit: false}`, `ProcessType: Background`, `ThrottleInterval: 5`) and validates with `plutil -lint`.
- Controlled exclusively via `launchctl bootstrap/bootout/print gui/<uid>` — zero `sudo`, zero `/Library/LaunchDaemons`.
- `ewctl rollback` executes an ordered emergency sequence: `env-disable` (fail-closed) → `launchctl bootout` → remove plist → verify native Apple Dock AX responsiveness (`build/frida-verification/DockHealthProbe`), emitting a complete audit JSON.

## 7. Standalone Module SDK v1 (`SDK/include/ew_module_sdk.h`)

Defines a self-contained C ABI (`EW_MODULE_SDK_ABI_VERSION = 1u`) with zero dependency on ExtensionWorkbench internals:

- Capability bitflags: `EW_CAP_OBSERVE` (`1 << 0`), `EW_CAP_HOOK_READONLY` (`1 << 1`), `EW_CAP_HOOK_LAYOUT` (`1 << 2`).
- Versioned structs: `ew_module_manifest_v1_t` and `ew_host_context_v1_t` (both carry `abi_version` and `struct_size`).
- Four exported entry points (`-fvisibility=hidden` + `EW_SDK_EXPORT`): `ew_module_descriptor_v1`, `ew_module_init_v1`, `ew_module_probe_v1`, and idempotent `ew_module_shutdown_v1`.
