[README](../README.md) | [中文说明](../README.zh-CN.md) | [Architecture](ARCHITECTURE.md) | [SDK](../SDK/README.md)

# Security Model & Rollback Runbook

## 1. Security Boundaries & Non-Goals

ExtensionWorkbench is a **local owner-operated customization framework**. It is explicitly **not**:

- a privilege-escalation tool or kernel exploit;
- a stealth or default-on injector (it does nothing on default macOS security settings and nothing after `ewctl install` until `ewctl enable`);
- a system-volume patcher (it never modifies `/System/Library/CoreServices/Dock.app` or any file on the sealed root volume).

## 2. Why No `sudo` and Why Authenticated Root Stays Enabled

| macOS Protection | Required State | Rationale |
|---|---|---|
| **Authenticated Root (SSV)** | **Enabled (keep on)** | ExtensionWorkbench never modifies system binaries on disk. Disabling SSV breaks delta OTA updates and weakens disk integrity for zero benefit. |
| **Kext Signing / Kernel Integrity** | **Enabled (keep on)** | All code runs strictly in user space; no kernel extensions are built or loaded. |
| **Root / `sudo` / LaunchDaemons** | **Not used (forbidden by CLI)** | `com.apple.dock` runs as the logged-in user (typically `EUID 501`). Once the owner unlocks SIP Debugging Restrictions, the same user can obtain the Dock task port without `sudo`. `ewctl install`/`enable` and `LaunchAgentManager` explicitly refuse to run as `uid == 0`. |
| **SIP Debugging Restrictions** | **Disabled by owner in Recovery Mode** | Required by the macOS kernel before `task_for_pid` succeeds on Apple-signed system processes like `com.apple.dock`. |
| **`kern.bootargs` (`-arm64e_preview_abi`)** | **Set by owner on Apple Silicon** | Required by macOS arm64e ABI enforcement to `dlopen` user-compiled `arm64e` dylibs into an `arm64e` host process. |

## 3. Threat Model & Fail-Closed Controls

| Threat / Failure Mode | Control Implemented |
|---|---|
| Accidental injection right after installation | `ewctl install` never enables Gate 1, never writes Gate 2 approvals, and never calls `launchctl bootstrap`. |
| Tampered script or dylib after approval | Gate 2 binds exact SHA-256 hashes; `FridaPersistentBackend.load()` re-hashes both `DockZeroSlotProbe.js` and `libew_dock_zero_slot_arm64e.dylib` immediately before attach (TOCTOU check). Any mismatch aborts with zero attach attempts. |
| Broad/accidental target scope | Wildcards (`*`) are rejected in both `AdmissionStore` and `ZeroSlotPolicyStore`. Every approval names one exact bundle ID. |
| Corrupted admission or policy JSON | `StoreCorruptionError` / `PolicyCorruptionError` fail closed immediately: zero loads allowed, zero hides allowed, and any currently hidden Dock slots are restored. |
| Unresponsive or crashed Dock | `DockZeroSlotModule.c` serializes all tile operations on `DockAnimationThread` and validates `DockBar` class identity before mutation. `ReconcileDaemon` uses exponential backoff + circuit breaker, and `ewctl rollback` checks live Dock AX responsiveness via `DockHealthProbe`. |
| Leaked Frida temp caches | `frida_cache.py` uses `0700` per-process `/tmp/ew-frida-*` directories and removes them on unload/exit. |
| Unauthorized edits to ledgers | `admission.json` and `zero_slot_policy.json` are written atomically (`mkstemp` + `chmod 0600` + `fsync` + `os.replace`). |

## 4. Dual-Layer Protected Daily-App Exclusion Policy

To ensure essential system and daily-communication apps are never accidentally hidden from the Dock:

1. **Layer 1 — Built-in Protected Defaults (`DEFAULT_PROTECTED_BUNDLE_IDS`, 11 bundle IDs)**, enforced in `Runtime/ew_framework/policy.py` whenever `protect_defaults = true` (the default) — even in `scoped` mode if explicitly listed in `include_bundles`:
   - `com.apple.finder` (Finder)
   - `com.apple.dock` (Dock)
   - `com.apple.Terminal` (Terminal)
   - `com.googlecode.iterm2` (iTerm2)
   - `com.apple.systempreferences` / `com.apple.SystemSettings` (System Settings)
   - `com.tencent.xinWeChat` (WeChat)
   - `com.microsoft.edgemac` (Microsoft Edge)
   - `com.tern.Tern` / `com.tern.app` / `so.stencil.tern` (Tern)
2. **Layer 2 — User Exclusions & Scoped Mode**:
   - Add any additional app via `./Scripts/ewctl policy --add-exclude <bundle.id>`.
   - Or switch to allowlist-only mode: `./Scripts/ewctl policy --mode scoped --add-include <bundle.id>`.
3. **Asymmetric Debounce & `Cmd+H` Safety**:
   - `hide` waits `hide_debounce_ms` (default `250ms`, configurable `0..5000ms`).
   - `show` and `unknown` (including `Cmd+H`, where macOS marks windows unreadable) cancel pending hides and restore hidden slots in **0ms**.

## 5. Emergency Rollback & Recovery Runbook

### Normal Pause (Keep Installed Files)

```sh
./Scripts/ewctl disable
```

Sets `env_opt_in = false`, runs `launchctl bootout gui/$(id -u)/com.extensionworkbench.dock-watch`, triggers graceful `uninstall` (restoring all hidden Dock slots and calling `dlclose`), and confirms clean exit.

### One-Click Emergency Rollback (Recommended on Any Anomaly)

```sh
./Scripts/ewctl rollback --json
```

Executes in strict order:
1. Sets Gate 1 `env_opt_in = false` (prevents any racing reload).
2. Boots out the user LaunchAgent and waits for daemon exit.
3. Deletes `~/Library/LaunchAgents/com.extensionworkbench.dock-watch.plist`.
4. Queries native Apple Dock AX responsiveness via `build/frida-verification/DockHealthProbe` (performing bounded Dock recovery only if confirmed unresponsive with `axError == -25204`).
5. Verifies zero leftover `/tmp/ew-frida-*` directories and outputs an audit JSON.

### Manual Fallback (If CLI Cannot Run)

```sh
launchctl bootout "gui/$(id -u)/com.extensionworkbench.dock-watch" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.extensionworkbench.dock-watch.plist"
rm -f "$HOME/.config/ExtensionWorkbench/admission.json"
killall Dock   # Only if Dock visually froze; macOS launchd immediately restarts clean Apple Dock
```

### Restoring Default macOS Security Settings

When you no longer wish to run ExtensionWorkbench:
1. Run `./Scripts/ewctl uninstall --purge-state`.
2. Reboot into macOS Recovery Mode, open **Utilities → Terminal**, and run:
   ```sh
   csrutil enable
   nvram -d boot-args
   ```
3. Reboot normally. Authenticated Root was never disabled and remains intact.
