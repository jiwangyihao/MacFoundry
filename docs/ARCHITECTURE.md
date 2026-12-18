[README](../README.md) | [简体中文](../README.zh-CN.md) | [Security](SECURITY.md) | [SDK](../SDK/README.md)

# MacFoundry Architecture

**MacFoundry** (<https://github.com/jiwangyihao/MacFoundry>, modern Apple Silicon successor to MacForge) separates **native UI**, **policy & admission**, **declarative module registry & IPC**, **SDK v1 universal hook & crash-isolation primitives**, **read-only window observation**, **process-level lifecycle orchestration**, and **host-specific native modules** into cleanly isolated layers.

## System Overview

```mermaid
flowchart TD
  User["Owner (ordinary user, no sudo)"] --> App["Apps/MacFoundryApp (MacFoundry.app SwiftUI + Menu Bar)"]
  App -->|"JSON CLI"| CLI["Scripts/macfoundry (Scripts/ewctl symlink) & ew_framework/ewctl.py"]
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
  Backend -->|"Asymmetric debounce (hide delayed; show/unknown 0ms)"| DockProbe["Modules/DockZeroSlot/DockZeroSlotProbe.js"]
  DockProbe -->|"dlopen / dlclose"| DockMod["Modules/DockZeroSlot/DockZeroSlotModule.c (SDK v1 + ew_hooks + crash guard)"]
  DockMod -->|"[dockBar accessingLockedEventQueue:] on DockAnimationThread"| Dock["Apple com.apple.dock"]
  SDK["SDK v1 (ew_hooks.c + ew_crash_guard.c + ew_swift_bridge.h)"] --> WinMod["Modules/WindowEnhancer (non-Dock Cocoa NSWindow reference)"]
```

## 1. Two-Gate Admission & Revocation (`Runtime/ew_framework/admission.py`)

No module or target is admitted by default. Every load requires two independent gates to pass simultaneously:

1. **Gate 1 (`env_opt_in`)**: Persistent boolean in `admission.json` (atomic temp-file + `fsync` + `os.replace`, mode `0600`; override via `MF_STATE_PATH` or `EW_STATE_PATH`). Defaults to `false`. Missing or corrupted JSON fails closed (`store_corrupt=true`, zero load attempts).
2. **Gate 2 (`module_id × target_bundle_id × live code_sha256`)**:
   - Explicit per-target approval records keyed by `(module_id, target_bundle_id)`; wildcard `*` bundle IDs are rejected by `validate_bundle_id`.
   - `dock_zero_slot` requires **dual SHA-256 approvals**: one for the loader script (`DockZeroSlotProbe.js`) and one for the native dylib (`libew_dock_zero_slot_arm64e.dylib`).
   - Before every attach, `FridaPersistentBackend.load()` re-hashes files on disk (TOCTOU guard). During resident operation, `ReconcileDaemon.reconcile_once()` reloads the admission ledger fresh every cycle; any `env-disable`, `revoke`, SHA-256 drift, or store corruption triggers immediate session unload and Dock tile restoration.

## 2. Native Menu Bar & SwiftUI App (`Apps/MacFoundryApp/`)

- `make manager-app && make verify-manager-app` builds then checks `build/manager-app/MacFoundry.app` (`com.macfoundry.Manager`, `LSUIElement = true`, macOS 14+, Swift 5.9+, zero Xcode GUI). Verification alone is read-only.
- Pure UI orchestration layer: discovers `Scripts/macfoundry` / `MF_*` first (falling back to `Scripts/ewctl` / `EW_*`) and communicates solely via structured CLI JSON. Never invokes `sudo`, `killall Dock`, `task_for_pid`, or direct `frida.attach`.
- Provides Environment/Doctor checks, Module registry controls (install, approve, toggle, hot config, revoke, uninstall), Zero-Slot policy management, one-click Emergency Rollback, and Activity Logs.

## 3. Declarative Manifest, Module Registry & IPC (`manifest.py`, `registry.py`, `ipc.py`, `scaffold.py`)

- **Manifest v1 (`manifest.py`)**: validates `schemaVersion == 1`, `abiVersion == 1`, SemVer `version`, SPDX `license`, relative traversal-free `entryDylib`/`entryProbe`, non-empty wildcard-free `targets` (`[{bundleId, minOsVersion}]`), allowlisted SDK v1 `capabilities` (`observe`, `hook_readonly`, `hook_layout`, `hook_window`, `config_ipc`), `conflictPolicy` (`allow_coexist`, `exclusive_per_target`, `exclusive_capability`), and `configSchema` (strict `integer`/`number`/`boolean`/`string`/`array` validation rejecting booleans for numeric fields and unknown keys).
- **Installed Module Store (`registry.py`)**: manages installed modules under `MF_MODULES_DIR` / `EW_MODULES_DIR`. `install-module` verifies manifest schema, strict macOS `codesign --verify --strict`, and `conflictPolicy` before staging atomically in **unapproved, disabled** fail-closed state. A different module ID explicitly recorded as disabled and unloaded, with no retained instances or runtime errors, does not reserve an offline storage slot. Missing, corrupt, active, or uncertain state still participates in conflict checks; same-ID replacement protection and enable-time checks are unchanged.
- **Atomic 0600 & Local UNIX Socket IPC (`ipc.py`)**: stores validated `config.json` and `state.json` atomically (`0600`). When a module host binds its `0600` `AF_UNIX` socket (bounded below Darwin's 104-byte `sun_path` limit), `module-config` and `module-status` exchange hot configuration updates and live runtime counters (`state`, `activeHooks`, `faultCount`, `metrics`) over the socket, degrading cleanly to atomic file IPC when offline.
- **Developer Toolchain (`scaffold.py` & `Scripts/macfoundry`)**: `new-module` scaffolds ready-to-compile C, Objective-C (zero ObjC class sections), or Swift SDK v1 projects; `build-module` compiles `arm64e` dylibs, ad-hoc signs, verifies `codesign` & zero ObjC class sections, and reports SHA-256.

## 4. SDK v1 ABI, Universal Hook Primitives & Crash Isolation (`SDK/`)

- **Versioned C ABI (`SDK/include/MacFoundrySDK.h` & `ew_module_sdk.h`)**: keeps `EW_MODULE_SDK_ABI_VERSION = 1u` backward compatible with `SDK/examples/minimal_observer` while adding full lifecycle entry points (`ew_module_descriptor_v1`, `ew_module_init_v1`, `ew_module_enable_v1`, `ew_module_disable_v1`, `ew_module_configure_v1`, `ew_module_status_v1`, `ew_module_probe_v1`, `ew_module_unload_v1` / `ew_module_shutdown_v1`), capability flags up to `EW_CAP_CONFIG_IPC`, and `EW_ERR_FAULT_ISOLATED = -10`.
- **Universal Hook Primitives (`SDK/include/ew_hooks.h` & `SDK/src/ew_hooks.c`)**: pure-C Darwin runtime implementation (zero ObjC class sections, arm64e PAC-safe) providing `ew_hook_objc_swizzle` (inheritance-isolated swizzling), `ew_hook_c_rebind` (Mach-O `__DATA`/`__DATA_CONST` `__la_symbol_ptr`/`__nl_symbol_ptr`/`__got`/`__auth_got` with `vm_protect` restore), and strict LIFO `ew_hook_revert` / `ew_hooks_revert_all`.
- **Crash Guard (`SDK/src/ew_crash_guard.c`)**: `ew_crash_guard_run_v1` uses thread-local `sigsetjmp`/`siglongjmp` to trap `SIGSEGV`/`SIGBUS`/`SIGILL`/`SIGTRAP` inside module callbacks, incrementing `faultCount` and returning `EW_ERR_FAULT_ISOLATED` so the host process survives.
- **Swift Bridge (`SDK/include/ew_swift_bridge.h` + `module.modulemap`)**: enables standalone `arm64e` Swift modules (`SDK/examples/swift_observer/`).

## 5. Built-in SDK v1 Reference Modules & Window Observer

- **DockZeroSlot (`Modules/DockZeroSlot/`)**: built on SDK v1 + `ew_hooks` + `ew_crash_guard` (`DockZeroSlotModule.c`, `DockZeroSlotProbe.js`, `module.json`). Pure-C `arm64e` dylib with zero ObjC class sections (`stillResidentAfterDlclose == false`), executing tile collapse/restoration synchronously on `DockAnimationThread` via `[dockBar accessingLockedEventQueue:]`.
- **WindowEnhancer (`Modules/WindowEnhancer/`)**: non-Dock universal `arm64 + arm64e` Cocoa reference plugin (`WindowEnhancerModule.c`, `WindowEnhancerProbe.js`, `verify_window_enhancer.py`, `module.json`) demonstrating `-[NSWindow setTitle:]` swizzling, read-only `getpid` C symbol interposing, hot prefix configuration, crash-guard fault isolation self-test, and 100% clean title restoration + `dlclose` on disable/unload.
- **Current-Space Window Observer (`Modules/DockSpaceObserver/`)**: read-only C++/ObjC++ `space-observer` supporting ordinary (`type == 0`) and native fullscreen (`type == 4`) single-display Spaces with AX primary observation and automatic WindowServer fallback under `launchd`.

## 6. Resident Daemon, LaunchAgent & Reproducible Packaging

- **Resident Daemon & Policy (`daemon.py`, `policy.py`, `launchagent.py`)**: 4-tuple host identity tracking with restart auto-readmission, asymmetric hide debounce (`250ms` default; `show`/`unknown` `0ms` fast path), `space-observer` crash auto-restart, `0700` `/tmp/ew-frida-*` short cache isolation, circuit breaker, user-level `~/Library/LaunchAgents/` management, and one-click `Scripts/macfoundry rollback`.
- **Reproducible Packaging (`Scripts/package_release.py` & `.github/workflows/`)**: builds bit-for-bit deterministic `MacFoundry-<version>-macos-arm64.tar.gz`, verified `hdiutil` UDZO `MacFoundry-<version>-macos-arm64.dmg` (bundling `MacFoundry.app`), `SHA256SUMS.txt`, and `Packaging/homebrew/macfoundry.rb`.
