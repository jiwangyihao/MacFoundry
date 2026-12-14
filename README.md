English | [简体中文](README.zh-CN.md) | [Architecture](docs/ARCHITECTURE.md) | [Security](docs/SECURITY.md) | [SDK](SDK/README.md)

# MacFoundry

> Modern Apple Silicon macOS plugin framework and successor to MacForge (originally prototyped as *ExtensionWorkbench*), licensed under MPL-2.0.
>
> Repository: <https://github.com/jiwangyihao/MacFoundry>

**MacFoundry** is an ordinary-user, fail-closed process-extension framework, declarative SDK v1 module toolchain, and runtime platform for Apple Silicon macOS. Its built-in reference module **DockZeroSlot** gives Apple's native Dock Windows-style current-Space window semantics: unpinned apps with zero windows on the active Space collapse cleanly out of the Dock (zero empty gap, zero replacement taskbar, zero per-app opt-in), and reappear immediately when a window opens or when you return to their Space.

## Core Security Guarantees & Red Lines

- **No `sudo`, no root daemon:** runs strictly as the logged-in user (`gui/$(id -u)` user LaunchAgent).
- **Authenticated Root (SSV), Kext Signing, and Kernel Integrity remain `enabled`:** MacFoundry never modifies `/System/Library/CoreServices/Dock.app` or any sealed system volume file.
- **Explicit owner OS opt-in required:** attaching to Apple's native Dock on Apple Silicon requires the machine owner to intentionally unlock SIP Debugging Restrictions in macOS Recovery Mode (`csrutil enable --without debug --without fs --without nvram`) and set `-arm64e_preview_abi` in `kern.bootargs` for custom `arm64e` native modules.
- **Two independent fail-closed admission gates:**
  - **Gate 1 (`env_opt_in`)**: persistent owner opt-in (`0600` atomic JSON ledger; defaults to `false`).
  - **Gate 2 (Module × Target × Live SHA-256)**: explicit approval binding exact `(module_id, target_bundle_id, code_sha256)` — wildcards (`*`) are rejected, and hashes are re-verified immediately before attach (TOCTOU protection).
- **Zero silent injection on install:** `macfoundry install` and `macfoundry install-module` stay completely fail-closed (`env_opt_in=false`, installed modules unapproved & disabled) until explicit owner approval and opt-in.
- **11 protected daily apps + asymmetric debounce:** built-in exclusion defaults protect Finder, Dock, Terminal, WeChat, Microsoft Edge, Tern variants, iTerm2, and System Settings/Preferences. Hide operations wait `hide_debounce_ms` (default `250ms`) and cancel in `0ms` on `show` or `unknown` (e.g. `Cmd+H` app hide), preventing flicker or false hides.

## Quickstart (`Scripts/macfoundry`)

`Scripts/macfoundry` is the primary CLI entry point (`Scripts/ewctl` is kept as a backward-compatible symlink to `macfoundry`; environment overrides accept `MF_*` with fallback to `EW_*`). All subcommands support `--json`.

### 1. Prerequisites

- Apple Silicon Mac running macOS with Xcode Command Line Tools (`xcode-select --install`).
- SIP Debugging Restrictions disabled while keeping **Authenticated Root enabled**, plus `-arm64e_preview_abi` in `kern.bootargs` (run `./Scripts/macfoundry doctor` to verify).
- Hash-pinned Frida `17.27.5` virtual environment:

```sh
python3 -m venv build/frida-verify-venv
build/frida-verify-venv/bin/python -m pip install --only-binary=:all: --require-hashes \
  -r Verification/Frida/requirements-arm64.txt
```

### 2. Core Service Operations (`Scripts/macfoundry`)

```sh
# 1. Inspect OS/SIP/AR/boot-args, toolchain, Frida venv, binaries, Dock identity, and gates (read-only)
./Scripts/macfoundry doctor

# 2. Build local binaries, initialize safe default policy (11 protected apps, 250ms debounce),
#    and install the user LaunchAgent plist (fail-closed; does NOT inject)
./Scripts/macfoundry install

# 3. Explicitly opt in (Gate 1), approve live SHA-256s for com.apple.dock (Gate 2), and start LaunchAgent
./Scripts/macfoundry enable

# 4. Inspect LaunchAgent state, watched Dock PID, hidden slots, debounce ms, restart/observer counters & RSS
./Scripts/macfoundry status

# 5. Manage exclusions or adjust asymmetric hide debounce (0..5000 ms)
./Scripts/macfoundry policy
./Scripts/macfoundry policy --add-exclude com.example.KeepInDock --hide-debounce-ms 300
./Scripts/macfoundry policy --remove-exclude com.example.KeepInDock

# 6. Gracefully stop service & disable Gate 1 (restores all hidden Dock slots; preserves installed files)
./Scripts/macfoundry disable

# 7. One-click emergency rollback (env-disable -> bootout -> delete plist -> verify native Dock AX health)
./Scripts/macfoundry rollback

# 8. Uninstall LaunchAgent plist (add --purge-state to also delete runtime status and logs)
./Scripts/macfoundry uninstall --purge-state
```

### 3. Declarative Module Developer & User Toolchain

Scaffold, compile (`arm64e`, zero ObjC class sections), sign, install, approve, hot-configure, and uninstall standalone SDK v1 modules (`module.json` schema v1):

```sh
# Scaffold a standalone C, Objective-C, or Swift SDK v1 module
./Scripts/macfoundry new-module org.example.my_mod --dir ./my-mod --lang c --target com.apple.TextEdit

# Build arm64e dylib, ad-hoc sign, verify codesign & zero ObjC class sections, print SHA-256
./Scripts/macfoundry build-module ./my-mod

# Validate module.json, strict codesign & conflictPolicy, then install fail-closed (unapproved, disabled)
./Scripts/macfoundry install-module ./my-mod

# Approve live on-disk SHA-256 into AdmissionStore and enable
./Scripts/macfoundry approve org.example.my_mod
./Scripts/macfoundry toggle-module org.example.my_mod --on

# Inspect modules, hot-update validated config.json (over UNIX socket IPC or atomic 0600 file), check status
./Scripts/macfoundry list-modules --json
./Scripts/macfoundry module-config org.example.my_mod --set-json '{"pollIntervalMs": 500}'
./Scripts/macfoundry module-status org.example.my_mod

# Revoke approval (immediately disables) or uninstall cleanly
./Scripts/macfoundry revoke org.example.my_mod
./Scripts/macfoundry uninstall-module org.example.my_mod
```

## Architecture Overview

```mermaid
flowchart LR
  CLI["Scripts/macfoundry (ewctl symlink)"] --> Gates["AdmissionStore (Gate 1 + Gate 2)"]
  CLI --> Reg["ModuleRegistry + manifest.py + AF_UNIX IPC"]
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

## Repository Layout

| Path | Role |
|---|---|
| `Scripts/macfoundry` | Primary ordinary-user CLI (`Scripts/ewctl` is a compatibility symlink) |
| `Scripts/package_release.py` | Reproducible release packager (`MacFoundry-<ver>-macos-arm64.{tar.gz,dmg}`, `SHA256SUMS.txt`, Homebrew formula) |
| `Runtime/ew_framework/` | Two-gate admission ledger, declarative `manifest.py`, `registry.py`, `ipc.py`, `scaffold.py`, zero-slot policy store, reconcile daemon, LaunchAgent manager, and CLI controller |
| `Modules/DockSpaceObserver/` | Read-only C++/ObjC++ current-Space window observer (`space-observer`) supporting ordinary (`type=0`) and native fullscreen (`type=4`) Spaces with WindowServer fallback |
| `Verification/DockZeroSlot/` | Pure-C `arm64e` Dock slot collapse module (`DockZeroSlotModule.c`) + Frida loader script (`DockZeroSlotProbe.js`) |
| `Verification/ZeroSlotFixture/` | Non-activating test apps (`ZeroSlotFixture.app`, `ZeroSlotFixtureB.app`), calibrated alignment verifiers, and read-only `DockTileInspector` |
| `Sources/Preflight/` | Read-only host & policy inspector (`build/ew-preflight`) |
| `Sources/Catalog/` | Offline legacy MacForge `packages.plist` -> schema v1 JSON metadata importer (`build/mf-catalog`) |
| `Packaging/homebrew/macfoundry.rb` | Homebrew formula pointing to GitHub Releases |
| `.github/workflows/` | Automated CI (`ci.yml`) and tagged macOS arm64 draft release (`release.yml`) workflows |
| `SDK/` | Standalone C ABI v1 module SDK (`SDK/include/ew_module_sdk.h`) and buildable `arm64e` example |
| `Tests/` | Offline & macOS unit tests (admission, daemon, policy, LaunchAgent, CLI, module toolchain, packaging, SDK contract, OSS hygiene guard) |

## Packaging & Release Verification

Build deterministic release archives, a verified macOS UDZO DMG, `SHA256SUMS.txt`, and an updated Homebrew formula:

```sh
python3 Scripts/package_release.py --version v0.2.0 --output-dir build/release --homebrew-out Packaging/homebrew/macfoundry.rb --json
```

Run offline checks without touching Apple Dock:

```sh
make check-runtime check-daemon check-policy-and-service check-ewctl check-module-toolchain check-packaging check-oss-hygiene
```

## Verified Scope & Current Limitations

- **Single-display Spaces:** `DockSpaceObserver` currently validates single-display ordinary Spaces (`type=0`) and native fullscreen Spaces (`type=4`), failing closed to `unknown` on unsupported display/Space topologies rather than guessing.
- **Everyday edge cases & soak:** verified on live Apple Dock for `Cmd+H` (`unknown` -> 0ms cancel/restore, zero false hides), rapid `8×60ms` window open/close oscillation (zero flicker under 250ms asymmetric hide debounce), hidden-state quit/relaunch race protection, real Apple `TextEdit` hide/restore, and 60s continuous soak with `space-observer` SIGKILL auto-recovery.
- **Apple Dock binary version sensitivity:** `DockZeroSlotModule.c` validates the `DockBar` Objective-C class at runtime before touching any tile state, but relies on a version-specific `DockBar` global offset verified against Apple Dock `2571.1.32.402` (`arm64e`). Future macOS updates may require re-verifying the offset before re-enabling.

## License & Third-Party Notices

- MacFoundry is licensed under the **Mozilla Public License Version 2.0** ([LICENSE](LICENSE)).
- Runtime process attachment uses pinned **Frida Core / Gum `17.27.5`**, licensed under the **wxWindows Library Licence 3.1** (installed into an isolated user virtual environment via `Verification/Frida/requirements-arm64.txt` with hash pinning; not vendored in this repository).
- `Sources/Catalog/` implements offline metadata import compatible with legacy MacForge `packages.plist` catalogs without executing legacy plugin binaries.
