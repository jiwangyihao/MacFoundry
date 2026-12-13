English | [简体中文](README.zh-CN.md) | [Architecture](docs/ARCHITECTURE.md) | [Security](docs/SECURITY.md) | [SDK](SDK/README.md)

# ExtensionWorkbench

An ordinary-user, fail-closed process-extension framework for Apple Silicon macOS — paired with its built-in reference module **DockZeroSlot**, which gives Apple's native Dock Windows-style current-Space window semantics: unpinned apps with zero windows on the active Space collapse cleanly out of the Dock (zero empty gap, zero replacement taskbar, zero per-app opt-in), and reappear immediately when a window opens or when you return to their Space.

## Core Security Guarantees & Red Lines

- **No `sudo`, no root daemon:** runs strictly as the logged-in user (`gui/$(id -u)` user LaunchAgent).
- **Authenticated Root (SSV), Kext Signing, and Kernel Integrity remain `enabled`:** ExtensionWorkbench never modifies `/System/Library/CoreServices/Dock.app` or any sealed system volume file.
- **Explicit owner OS opt-in required:** attaching to Apple's native Dock on Apple Silicon requires the machine owner to intentionally unlock SIP Debugging Restrictions in macOS Recovery Mode (`csrutil enable --without debug --without fs --without nvram`) and set `-arm64e_preview_abi` in `kern.bootargs` for custom `arm64e` native modules.
- **Two independent fail-closed admission gates:**
  - **Gate 1 (`env_opt_in`)**: persistent owner opt-in (`0600` atomic JSON ledger; defaults to `false`).
  - **Gate 2 (Module × Target × Live SHA-256)**: explicit approval binding exact `(module_id, target_bundle_id, code_sha256)` — wildcards (`*`) are rejected, and hashes are re-verified immediately before attach (TOCTOU protection).
- **Zero silent injection on install:** `ewctl install` builds binaries, initializes safe defaults, and lints the LaunchAgent plist while staying completely fail-closed (`env_opt_in=false`, zero attach attempts) until you run `ewctl enable`.
- **11 protected daily apps + asymmetric debounce:** built-in exclusion defaults protect Finder, Dock, Terminal, WeChat, Microsoft Edge, Tern variants, iTerm2, and System Settings/Preferences. Hide operations wait `hide_debounce_ms` (default `250ms`) and cancel in `0ms` on `show` or `unknown` (e.g. `Cmd+H` app hide), preventing flicker or false hides.

## Quickstart (`Scripts/ewctl`)

### 1. Prerequisites

- Apple Silicon Mac running macOS with Xcode Command Line Tools (`xcode-select --install`).
- SIP Debugging Restrictions disabled while keeping **Authenticated Root enabled**, plus `-arm64e_preview_abi` in `kern.bootargs` (run `Scripts/ewctl doctor` to verify).
- Hash-pinned Frida `17.27.5` virtual environment:

```sh
python3 -m venv build/frida-verify-venv
build/frida-verify-venv/bin/python -m pip install --only-binary=:all: --require-hashes \
  -r Verification/Frida/requirements-arm64.txt
```

### 2. One-Click Operations (`Scripts/ewctl`)

All subcommands support `--json` for scripting and automation:

```sh
# 1. Inspect OS/SIP/AR/boot-args, toolchain, Frida venv, binaries, Dock identity, and gates (read-only)
./Scripts/ewctl doctor

# 2. Build local binaries, initialize safe default policy (11 protected apps, 250ms debounce),
#    and install ~/Library/LaunchAgents/com.extensionworkbench.dock-watch.plist (fail-closed; does NOT inject)
./Scripts/ewctl install

# 3. Explicitly opt in (Gate 1), approve live SHA-256s for com.apple.dock (Gate 2), and start LaunchAgent
./Scripts/ewctl enable

# 4. Inspect LaunchAgent state, watched Dock PID, hidden slots, debounce ms, restart/observer counters & RSS
./Scripts/ewctl status

# 5. Manage exclusions or adjust asymmetric hide debounce (0..5000 ms)
./Scripts/ewctl policy
./Scripts/ewctl policy --add-exclude com.example.KeepInDock --hide-debounce-ms 300
./Scripts/ewctl policy --remove-exclude com.example.KeepInDock

# 6. Gracefully stop service & disable Gate 1 (restores all hidden Dock slots; preserves installed files)
./Scripts/ewctl disable

# 7. One-click emergency rollback (env-disable -> bootout -> delete plist -> verify native Dock AX health)
./Scripts/ewctl rollback

# 8. Uninstall LaunchAgent plist (add --purge-state to also delete runtime status and logs)
./Scripts/ewctl uninstall --purge-state
```

Equivalent `Makefile` shortcuts (`make ewctl-doctor`, `make ewctl-install`, `make ewctl-enable`, `make ewctl-status`, `make ewctl-disable`, `make ewctl-rollback`, `make ewctl-uninstall`) and the backward-compatible wrapper `Scripts/ew-dock-service.sh` are also available.

## Architecture Overview

```mermaid
flowchart LR
  CLI["Scripts/ewctl / ew_framework CLI"] --> Gates["AdmissionStore (Gate 1 + Gate 2)"]
  CLI --> Policy["ZeroSlotPolicyStore (11 protected + 250ms debounce)"]
  CLI --> LA["LaunchAgentManager (gui/$UID, no sudo)"]
  LA --> Daemon["ReconcileDaemon + FridaPersistentBackend"]
  Gates --> Daemon
  Policy --> Daemon
  Preflight["build/ew-preflight (read-only)"] --> Daemon
  Obs["Modules/DockSpaceObserver (AX + WindowServer fallback)"] -->|"show / hide / unknown JSONL"| Daemon
  Daemon -->|"asymmetric debounce + Frida 17.27.5"| Probe["DockZeroSlotProbe.js"]
  Probe -->|"dlopen / dlclose"| Dylib["libew_dock_zero_slot_arm64e.dylib (pure C)"]
  Dylib -->|"DockAnimationThread locked queue"| Dock["Apple com.apple.dock"]
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full technical internals and [docs/SECURITY.md](docs/SECURITY.md) for the security model and rollback runbook.

## Repository Layout & Additional Tools

| Path | Role |
|---|---|
| `Scripts/ewctl` | End-user one-click CLI (`doctor`, `install`, `enable`, `disable`, `status`, `rollback`, `uninstall`, `policy`) |
| `Runtime/ew_framework/` | Two-gate admission ledger, zero-slot policy store, resident reconcile daemon (asymmetric debounce + observer crash recovery), user LaunchAgent manager, and `ewctl` controller |
| `Modules/DockSpaceObserver/` | Read-only C++/ObjC++ current-Space window observer (`space-observer`) supporting ordinary (`type=0`) and native fullscreen (`type=4`) Spaces with WindowServer fallback |
| `Verification/DockZeroSlot/` | Pure-C `arm64e` Dock slot collapse module (`DockZeroSlotModule.c`) + Frida loader script (`DockZeroSlotProbe.js`) |
| `Verification/ZeroSlotFixture/` | Non-activating test apps (`ZeroSlotFixture.app`, `ZeroSlotFixtureB.app`) and read-only `DockTileInspector` |
| `Sources/Preflight/` | Read-only host & policy inspector (`build/ew-preflight`) |
| `Sources/Catalog/` | Offline MacForge `packages.plist` -> schema v1 JSON metadata importer (`build/mf-catalog`) |
| `Native/` | Cooperative AppKit host sample (`ExtensionWorkbench.app`) with two embedded window-action bundles |
| `SDK/` | Standalone C ABI v1 module SDK (`SDK/include/ew_module_sdk.h`) and buildable `arm64e` example |
| `Tests/` | Offline unit tests (admission, daemon, policy, LaunchAgent, `ewctl`, asymmetric debounce, SDK contract, OSS hygiene guard) |

## Third-Party Module SDK

Build standalone `arm64e` modules with zero dependency on ExtensionWorkbench internal sources — see the 3-step guide in [SDK/README.md](SDK/README.md):

```sh
make -C SDK/examples/minimal_observer
make -C SDK/examples/minimal_observer verify
```

## Verified Scope & Current Limitations

- **Single-display Spaces:** `DockSpaceObserver` currently validates single-display ordinary Spaces (`type=0`) and native fullscreen Spaces (`type=4`), failing closed to `unknown` on unsupported display/Space topologies rather than guessing.
- **Everyday edge cases & soak:** verified on live Apple Dock for `Cmd+H` (`unknown` -> 0ms cancel/restore, zero false hides), rapid `8×60ms` window open/close oscillation (zero flicker under 250ms asymmetric hide debounce), hidden-state quit/relaunch race protection (stashed tiles bind both PID and `CPSProcessSerNum` so dead entries drop cleanly), real Apple `TextEdit` hide/restore, and 60s continuous soak with `space-observer` SIGKILL auto-recovery.
- **Apple Dock binary version sensitivity:** `DockZeroSlotModule.c` validates the `DockBar` Objective-C class at runtime before touching any tile state, but relies on a version-specific `DockBar` global offset verified against Apple Dock `2571.1.32.402` (`arm64e`). Future macOS updates may require re-verifying the offset before re-enabling.
- **Offline verification:** Run `make check-runtime check-daemon check-policy-and-service check-ewctl check-oss-hygiene` (or `Scripts/mac_regression.py --mode offline --skip-sync --managed-dir "$PWD"` on macOS) without touching the running Dock.

## License & Third-Party Notices

- ExtensionWorkbench is licensed under the **Mozilla Public License Version 2.0** ([LICENSE](LICENSE)).
- Runtime process attachment uses pinned **Frida Core / Gum `17.27.5`**, licensed under the **wxWindows Library Licence 3.1** (installed into an isolated user virtual environment via `Verification/Frida/requirements-arm64.txt` with hash pinning; not vendored in this repository).
- `Sources/Catalog/` implements offline metadata import compatible with legacy MacForge `packages.plist` catalogs without executing legacy plugin binaries.
