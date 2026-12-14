English | [简体中文](README.zh-CN.md) | [Architecture](docs/ARCHITECTURE.md) | [Security](docs/SECURITY.md) | [SDK](SDK/README.md)

# MacFoundry

> Modern Apple Silicon macOS plugin framework and successor to MacForge (originally prototyped as *ExtensionWorkbench*), licensed under MPL-2.0.
>
> Repository: <https://github.com/jiwangyihao/MacFoundry>

**MacFoundry** is an ordinary-user, fail-closed macOS plugin platform for Apple Silicon combining:
- **SDK v1 universal C/ObjC/Swift hook primitives & crash isolation** (`SDK/include/MacFoundrySDK.h`, `ew_hooks.h`, `ew_crash_guard.c`, `ew_swift_bridge.h`),
- **Declarative `module.json` developer & user CLI toolchain** (`Scripts/macfoundry`, with `Scripts/ewctl` compatibility symlink),
- **Native macOS SwiftUI menu bar manager app** (`Apps/MacFoundryApp/` → `MacFoundry.app`),
- **Two built-in SDK v1 reference plugins**:
  - **DockZeroSlot (`Modules/DockZeroSlot/`)**: gives Apple's native Dock Windows-style current-Space window semantics (unpinned apps with zero windows on the active Space collapse cleanly out of the Dock and restore immediately on window open or Space switch).
  - **WindowEnhancer (`Modules/WindowEnhancer/`)**: non-Dock Cocoa reference plugin demonstrating ObjC method swizzling (`-[NSWindow setTitle:]`), C symbol GOT/`__auth_got` interposing, hot config updates, crash-guard fault isolation, and zero-residue disable/unload restoration.

## Core Security Guarantees & Red Lines

- **No `sudo`, no root daemon:** runs strictly as the logged-in user (`gui/$(id -u)` user LaunchAgent); `MacFoundry.app` is a pure ordinary-user `LSUIElement` UI that delegates exclusively to `Scripts/macfoundry --json` (zero direct `task_for_pid` or `frida.attach`).
- **Authenticated Root (SSV), Kext Signing, and Kernel Integrity remain `enabled`:** MacFoundry never modifies `/System/Library/CoreServices/Dock.app` or any sealed system volume file.
- **Explicit owner OS opt-in required:** attaching to Apple-signed processes on Apple Silicon requires the machine owner to unlock SIP Debugging Restrictions in macOS Recovery Mode (`csrutil enable --without debug --without fs --without nvram`) and set `-arm64e_preview_abi` in `kern.bootargs`.
- **Two independent fail-closed admission gates:**
  - **Gate 1 (`env_opt_in`)**: persistent owner opt-in (`0600` atomic JSON ledger; defaults to `false`).
  - **Gate 2 (Module × Target × Live SHA-256)**: explicit approval binding exact `(module_id, target_bundle_id, code_sha256)` — wildcards (`*`) are rejected, and hashes are re-verified immediately before attach (TOCTOU protection).
- **Zero silent injection on install:** `macfoundry install` and `macfoundry install-module` stay completely fail-closed (`env_opt_in=false`, installed modules unapproved & disabled) until explicit owner approval and opt-in.
- **11 protected daily apps + asymmetric debounce:** built-in exclusion defaults protect Finder, Dock, Terminal, WeChat, Microsoft Edge, Tern variants, iTerm2, and System Settings/Preferences. Hide operations wait `hide_debounce_ms` (default `250ms`) and cancel in `0ms` on `show` or `unknown` (`Cmd+H`).

## Quickstart (`Scripts/macfoundry` & `MacFoundry.app`)

`Scripts/macfoundry` is the primary CLI entry point (`Scripts/ewctl` is kept as a backward-compatible symlink to `macfoundry`; environment overrides accept `MF_*` with fallback to `EW_*`). All subcommands support `--json`.

### 1. Prerequisites

- Apple Silicon Mac running macOS 14+ with Xcode Command Line Tools (`xcode-select --install`).
- SIP Debugging Restrictions disabled while keeping **Authenticated Root enabled**, plus `-arm64e_preview_abi` in `kern.bootargs` (run `./Scripts/macfoundry doctor` to verify).
- Hash-pinned Frida `17.27.5` virtual environment:

```sh
python3 -m venv build/frida-verify-venv
build/frida-verify-venv/bin/python -m pip install --only-binary=:all: --require-hashes \
  -r Verification/Frida/requirements-arm64.txt
```

### 2. Native Menu Bar & SwiftUI App (`MacFoundry.app`)

Build and sign `build/manager-app/MacFoundry.app` cleanly from the command line (no Xcode GUI required):

```sh
make verify-manager-app
open build/manager-app/MacFoundry.app
```

`MacFoundry.app` surfaces live Environment/Doctor diagnostics, Module registry management (install, approve, toggle, hot config, revoke, uninstall), Zero-Slot exclusion/debounce policy controls, one-click Emergency Rollback, and Activity Logs through `Scripts/macfoundry --json`.

### 3. Core Service Operations (`Scripts/macfoundry`)

```sh
./Scripts/macfoundry doctor
./Scripts/macfoundry install
./Scripts/macfoundry enable
./Scripts/macfoundry status
./Scripts/macfoundry policy --add-exclude com.example.KeepInDock --hide-debounce-ms 300
./Scripts/macfoundry disable
./Scripts/macfoundry rollback
./Scripts/macfoundry uninstall --purge-state
```

### 4. Declarative Module Developer & User Toolchain

Scaffold, compile (`arm64e`, zero ObjC class sections), sign, install, approve, hot-configure, and uninstall standalone SDK v1 modules (`module.json` schema v1):

```sh
./Scripts/macfoundry new-module org.example.my_mod --dir ./my-mod --lang c --target com.apple.TextEdit
./Scripts/macfoundry build-module ./my-mod
./Scripts/macfoundry install-module ./my-mod
./Scripts/macfoundry approve org.example.my_mod
./Scripts/macfoundry toggle-module org.example.my_mod --on
./Scripts/macfoundry list-modules --json
./Scripts/macfoundry module-config org.example.my_mod --set-json '{"pollIntervalMs": 500}'
./Scripts/macfoundry module-status org.example.my_mod
./Scripts/macfoundry revoke org.example.my_mod
./Scripts/macfoundry uninstall-module org.example.my_mod
```

### 5. SDK v1 Universal Hook Primitives, Crash Isolation & Swift Bridge (`SDK/`)

Build standalone C, Objective-C, or Swift plugins against `SDK/include/MacFoundrySDK.h` (see [SDK/README.md](SDK/README.md)):
- **ObjC method swizzling (`ew_hook_objc_swizzle`)**: inheritance-safe swizzle with handle tracking and strict LIFO revert (`ew_hook_revert` / `ew_hooks_revert_all`).
- **Mach-O C symbol rebind (`ew_hook_c_rebind`)**: GOT / `__auth_got` PAC-aware symbol interposing with exact bit-for-bit restoration.
- **Thread-local crash guard (`ew_crash_guard_run_v1`)**: catches `SIGSEGV`/`SIGBUS`/`SIGILL`/`SIGTRAP` via `sigsetjmp`/`siglongjmp`, returning `EW_ERR_FAULT_ISOLATED (-10)` without crashing the host.
- **Swift module bridge (`ew_swift_bridge.h` + `module.modulemap`)**: demonstrated in `SDK/examples/swift_observer/` (`make sdk-swift-example`).

## Architecture Overview

```mermaid
flowchart LR
  App["Apps/MacFoundryApp (MacFoundry.app SwiftUI)"] -->|"JSON CLI"| CLI["Scripts/macfoundry (ewctl symlink)"]
  CLI --> Gates["AdmissionStore (Gate 1 + Gate 2)"]
  CLI --> Reg["ModuleRegistry + manifest.py + AF_UNIX IPC"]
  CLI --> Policy["ZeroSlotPolicyStore (11 protected + 250ms debounce)"]
  CLI --> LA["LaunchAgentManager (gui/$UID, no sudo)"]
  LA --> Daemon["ReconcileDaemon + FridaPersistentBackend"]
  Gates --> Daemon
  Policy --> Daemon
  Preflight["build/ew-preflight (read-only)"] --> Daemon
  Obs["Modules/DockSpaceObserver (AX + WindowServer fallback)"] -->|"show / hide / unknown JSONL"| Daemon
  Daemon -->|"asymmetric debounce + Frida 17.27.5"| DockMod["Modules/DockZeroSlot (SDK v1 + ew_hooks + crash guard)"]
  DockMod -->|"DockAnimationThread locked queue"| Dock["Apple com.apple.dock"]
  SDK["SDK v1 (ew_hooks + ew_crash_guard + Swift bridge)"] --> WinMod["Modules/WindowEnhancer (non-Dock NSWindow reference)"]
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full technical internals and [docs/SECURITY.md](docs/SECURITY.md) for the security model and rollback runbook.

## Repository Layout

| Path | Role |
|---|---|
| `Apps/MacFoundryApp/` | Native macOS 14+ SwiftUI + Menu Bar manager app (`build/manager-app/MacFoundry.app`) |
| `Scripts/macfoundry` | Primary ordinary-user CLI (`Scripts/ewctl` is a compatibility symlink) |
| `Scripts/package_release.py` | Reproducible release packager (`MacFoundry-<ver>-macos-arm64.{tar.gz,dmg}`, `SHA256SUMS.txt`, Homebrew formula) |
| `Runtime/ew_framework/` | Two-gate admission ledger, declarative `manifest.py`, `registry.py`, `ipc.py`, `scaffold.py`, zero-slot policy store, reconcile daemon, LaunchAgent manager, and CLI controller |
| `SDK/` | Stable C ABI v1 headers (`MacFoundrySDK.h`, `ew_module_sdk.h`, `ew_hooks.h`, `ew_swift_bridge.h`), pure-C hook & crash-guard implementation (`SDK/src/`), and C/Swift examples |
| `Modules/DockZeroSlot/` | SDK v1 Dock slot-collapse module (`DockZeroSlotModule.c`, `DockZeroSlotProbe.js`, `module.json`) |
| `Modules/WindowEnhancer/` | Non-Dock Cocoa SDK v1 reference plugin (`WindowEnhancerModule.c`, `WindowEnhancerProbe.js`, `verify_window_enhancer.py`, `module.json`) |
| `Modules/DockSpaceObserver/` | Read-only C++/ObjC++ current-Space window observer (`space-observer`) supporting ordinary (`type=0`) and native fullscreen (`type=4`) Spaces with WindowServer fallback |
| `Verification/ZeroSlotFixture/` | Non-activating test apps (`ZeroSlotFixture.app`, `ZeroSlotFixtureB.app`), calibrated alignment verifiers, and read-only `DockTileInspector` |
| `Sources/Preflight/` | Read-only host & policy inspector (`build/ew-preflight`) |
| `Sources/Catalog/` | Offline legacy MacForge `packages.plist` -> schema v1 JSON metadata importer (`build/mf-catalog`) |
| `Packaging/homebrew/macfoundry.rb` | Homebrew formula pointing to GitHub Releases |
| `.github/workflows/` | Automated CI (`ci.yml`) and tagged macOS arm64 draft release (`release.yml`) workflows |
| `Tests/` | Offline & macOS unit tests (admission, daemon, policy, LaunchAgent, CLI, SDK v1 hooks, SwiftUI app, module toolchain, packaging, OSS hygiene guard) |

## Packaging & Verification

Build deterministic release archives, a verified macOS UDZO DMG containing `MacFoundry.app`, `SHA256SUMS.txt`, and an updated Homebrew formula:

```sh
make verify-manager-app
python3 Scripts/package_release.py --version v0.2.0 --output-dir build/release-v0.2.0 --include-app build/manager-app/MacFoundry.app --homebrew-out Packaging/homebrew/macfoundry.rb --json
```

Run offline checks without touching Apple Dock:

```sh
make check-runtime check-daemon check-policy-and-service check-ewctl check-sdk-v1-hooks check-menubar-app check-module-toolchain check-packaging check-oss-hygiene
```

## Verified Scope & Current Limitations

- **Single-display Spaces:** `DockSpaceObserver` currently validates single-display ordinary Spaces (`type=0`) and native fullscreen Spaces (`type=4`), failing closed to `unknown` on unsupported display/Space topologies rather than guessing.
- **Everyday edge cases, non-Dock plugin & soak:** verified on Apple Silicon macOS for `WindowEnhancer` non-Dock `NSWindow` title swizzle / `getpid` C interpose / hot config / SIGSEGV crash guard / 100% unload restore, `DockZeroSlot` SDK v1 5-state collapse & restore, `Cmd+H` (`unknown` -> 0ms cancel/restore), rapid `8×60ms` window oscillation, hidden-state quit/relaunch race protection, real Apple `TextEdit` hide/restore, and 60s continuous soak with `space-observer` SIGKILL auto-recovery.
- **Apple Dock binary version sensitivity:** `DockZeroSlotModule.c` validates the `DockBar` Objective-C class at runtime before touching any tile state, but relies on a version-specific `DockBar` global offset verified against Apple Dock `2571.1.32.402` (`arm64e`). Future macOS updates may require re-verifying the offset before re-enabling.

## License & Third-Party Notices

- MacFoundry is licensed under the **Mozilla Public License Version 2.0** ([LICENSE](LICENSE)).
- Runtime process attachment uses pinned **Frida Core / Gum `17.27.5`**, licensed under the **wxWindows Library Licence 3.1** (installed into an isolated user virtual environment via `Verification/Frida/requirements-arm64.txt` with hash pinning; not vendored in this repository).
- `Sources/Catalog/` implements offline metadata import compatible with legacy MacForge `packages.plist` catalogs without executing legacy plugin binaries.
