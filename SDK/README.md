[README](../README.md) | [简体中文](../README.zh-CN.md) | [Architecture](../docs/ARCHITECTURE.md) | [Security](../docs/SECURITY.md)

# MacFoundry Plugin SDK (ABI v1 · MPL-2.0)

Standalone C, Objective-C, and Swift ABI v1 SDK (`SDK/include/MacFoundrySDK.h`, `ew_module_sdk.h`, `ew_hooks.h`, `ew_swift_bridge.h`) with **zero dependency** on internal host sources and strict LIFO hook teardown for clean `dlclose()` unmapping.

## Quickstart (30 Seconds)

```sh
# 1. Scaffold a new C, ObjC, or Swift module
./Scripts/macfoundry new-module org.example.my_mod --dir ./my-mod --lang c --target com.apple.TextEdit

# 2. Compile arm64e dylib, ad-hoc sign, and verify zero ObjC class sections
./Scripts/macfoundry build-module ./my-mod

# 3. Install (fail-closed), approve exact SHA-256, and enable
./Scripts/macfoundry install-module ./my-mod
./Scripts/macfoundry approve org.example.my_mod
./Scripts/macfoundry toggle-module org.example.my_mod --on
```

> **Clean `dlclose()` rule:** Avoid Objective-C `@interface`/`@implementation` class definitions in native dylibs so macOS `dyld` can fully unmap the image (`RTLD_NOLOAD == NULL`) on unload. Use `objc_msgSend` and `ew_hook_objc_swizzle` instead.

## Lifecycle & Hook Primitives (ABI v1)

- **Headers & Sources:**
  - `SDK/include/MacFoundrySDK.h` — umbrella header (`ew_module_sdk.h` + `ew_hooks.h` + `ew_swift_bridge.h`)
  - `SDK/include/ew_module_sdk.h` — `EW_MODULE_SDK_ABI_VERSION = 1u`, `EW_DEFINE_MODULE_V1(...)`, `ew_crash_guard_run_v1`
  - `SDK/include/ew_hooks.h` + `SDK/src/ew_hooks.c` — `ew_hook_registry_init/destroy/active_count`, `ew_hook_objc_swizzle`, `ew_hook_c_rebind` (Mach-O GOT/`__auth_got` PAC-safe), LIFO `ew_hook_revert` / `ew_hooks_revert_all`
  - `SDK/src/ew_crash_guard.c` — thread-local `sigsetjmp`/`siglongjmp` guard trapping `SIGSEGV`/`SIGBUS`/`SIGILL`/`SIGTRAP` (`EW_ERR_FAULT_ISOLATED = -10`)
  - `SDK/include/ew_swift_bridge.h` + `SDK/include/module.modulemap` — Swift `@_cdecl` module bridge (`import MacFoundrySDK`)
- **Exported Lifecycle C Symbols:**
  - `ew_module_descriptor_v1(void)`
  - `ew_module_init_v1(const ew_host_context_v1_t *ctx)`
  - `ew_module_enable_v1(const char *config_json)`
  - `ew_module_disable_v1(void)`
  - `ew_module_configure_v1(const char *config_json)`
  - `ew_module_status_v1(char *out_buf, size_t cap)`
  - `ew_module_probe_v1(const char *challenge, char *out_buf, size_t cap)`
  - `ew_module_unload_v1(void)` (alias: `ew_module_shutdown_v1`)
- **Capability Flags:** `EW_CAP_NONE` (`0`), `EW_CAP_OBSERVE` (`1<<0`), `EW_CAP_HOOK_READONLY` (`1<<1`), `EW_CAP_HOOK_LAYOUT` (`1<<2`), `EW_CAP_HOOK_WINDOW` (`1<<3`), `EW_CAP_CONFIG_IPC` (`1<<4`).
- **Status Codes:** `EW_OK` (`0`), `EW_ERR_INVALID_ARG` (`-1`), `EW_ERR_BUFFER_TOO_SMALL` (`-2`), `EW_ERR_RUNTIME` (`-3`), `EW_ERR_ABI_MISMATCH` (`-4`), `EW_ERR_ALREADY_INITIALIZED` (`-5`), `EW_ERR_NOT_INITIALIZED` (`-6`), `EW_ERR_CAPABILITY_DENIED` (`-7`), `EW_ERR_NOT_FOUND` (`-8`), `EW_ERR_ALREADY_ENABLED` (`-9`), `EW_ERR_FAULT_ISOLATED` (`-10`), `EW_ERR_NOT_SUPPORTED` (`-11`).

## Reference Modules & Examples

| Module / Example | Language | Target | Highlights |
|---|---|---|---|
| `Modules/DockZeroSlot/` | Pure C (`arm64e`) | `com.apple.dock` | Current-Space zero-slot Dock collapse + `DockAnimationThread` queue safety |
| `Modules/WindowEnhancer/` | Pure C (`arm64+arm64e`) | Cocoa apps | `-[NSWindow setTitle:]` swizzle, `getpid` C interpose, hot config, crash guard |
| `SDK/examples/minimal_observer/` | Pure C (`arm64e`) | `com.apple.dock` | Minimal 4-symbol read-only observer |
| `SDK/examples/swift_observer/` | Swift (`arm64e`) | Cocoa apps | Standalone `@_cdecl` Swift module via `import MacFoundrySDK` |

Run the automated SDK contract suite: `make check-sdk check-sdk-v1-hooks`.
