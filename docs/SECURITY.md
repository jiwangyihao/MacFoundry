[README](../README.md) | [简体中文](../README.zh-CN.md) | [Architecture](ARCHITECTURE.md) | [SDK](../SDK/README.md)

# MacFoundry Security Model & Rollback

## 1. Host Protection Boundaries

| macOS Protection | Required State | Engineering Rationale |
|---|---|---|
| **Authenticated Root (SSV)** | **Enabled** | Never modifies `/System` or disk binaries; preserves delta OTA updates. |
| **Kext Signing & KIP** | **Enabled** | Strictly user-space; zero kernel extensions. |
| **Root / `sudo` / LaunchDaemons** | **Forbidden** | Runs strictly as logged-in user (`gui/$UID`); CLI refuses `uid == 0`. |
| **SIP Debugging Restrictions** | **Disabled (Owner)** | Unlocked in Recovery Mode so user-owned `task_for_pid` succeeds on Apple processes. |
| **`kern.bootargs` (`-arm64e_preview_abi`)** | **Set (Owner)** | Allows loading `arm64e` user dylibs on Apple Silicon. |

## 2. Fail-Closed Admission & Runtime Controls

- **Two Independent Gates:** Gate 1 (`env_opt_in`, default `false`) + Gate 2 (`module_id × explicit target_bundle_id × live disk SHA-256`). Wildcards (`*`) are rejected; hashes are re-verified before every attach (TOCTOU guard).
- **Fail-Closed Install & Storage:** `macfoundry install` and `install-module` never attach or enable modules. Admission, policy, module configs, and `AF_UNIX` IPC sockets use atomic `0600` files; corrupt JSON immediately denies loads and restores Dock tiles.
- **Signature & Conflict Checks:** `install-module` enforces `codesign --verify --strict` and declarative `conflictPolicy` (`allow_coexist`, `exclusive_per_target`, `exclusive_capability`). Only a different ID explicitly disabled and unloaded without retained instances can be excluded from offline install conflicts; missing/corrupt or uncertain state remains fail-closed. This does not approve or enable either module, bypass same-ID protection, or relax enable-time conflicts.
- **Crash Guard & Daily-App Protection:** SDK v1 `ew_crash_guard_run_v1` isolates `SIGSEGV`/`SIGBUS`/`SIGILL`/`SIGTRAP` without crashing the host. 11 essential/daily apps (`Finder`, `Dock`, `Terminal`, `iTerm2`, `System Settings`, `WeChat`, `Edge`, `Tern`) are protected by default; `hide` waits `250ms` debounce while `show`/`unknown` (`Cmd+H`) restore in `0ms`.

## 3. Emergency Rollback & Uninstall

```sh
# Pause cleanly (disables Gate 1, unloads daemon, restores all Dock slots)
./Scripts/macfoundry disable

# One-click emergency rollback (env_opt_in=false -> bootout -> remove plist -> Dock AX health check)
./Scripts/macfoundry rollback --json

# Full uninstall and runtime state cleanup
./Scripts/macfoundry uninstall --purge-state
```

**Manual fallback** (if CLI is unavailable):
```sh
launchctl bootout "gui/$(id -u)/com.extensionworkbench.dock-watch" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.extensionworkbench.dock-watch.plist" "$HOME/.config/ExtensionWorkbench/admission.json"
```

**Restore default macOS protections** (in Recovery Mode Terminal): `csrutil enable && nvram -d boot-args`.
