<div align="center">
  <img src="docs/assets/macfoundry-hero.svg" alt="MacFoundry — Modern Native Runtime Extension Framework &amp; Plugin SDK for Apple Silicon macOS" width="100%" />

  <p><strong><em>The modern native runtime extension framework &amp; plugin SDK for Apple Silicon macOS.</em></strong></p>

  <p>
    <img src="https://img.shields.io/badge/macOS-14%2B%20Apple%20Silicon-0A84FF?style=for-the-badge&amp;logo=apple&amp;logoColor=white" alt="macOS 14+ Apple Silicon" />
    <img src="https://img.shields.io/badge/Release-v0.2.0-10B981?style=for-the-badge" alt="Release v0.2.0" />
    <img src="https://img.shields.io/badge/License-MPL--2.0-8B5CF6?style=for-the-badge" alt="License MPL-2.0" />
    <img src="https://img.shields.io/badge/Zero_sudo-SSV_Intact-0EA5E9?style=for-the-badge" alt="Zero sudo · Authenticated Root Enabled" />
    <img src="https://img.shields.io/badge/SwiftUI_%2B_ABI_v1-C%2FObjC%2FSwift-F59E0B?style=for-the-badge&amp;logo=swift&amp;logoColor=white" alt="SwiftUI + C/ObjC/Swift ABI v1" />
  </p>

  <p>
    <strong>English</strong> &nbsp;·&nbsp; <a href="README.zh-CN.md">简体中文</a>
  </p>

  <p>
    <a href="#why-macfoundry">Features</a> &nbsp;·&nbsp;
    <a href="#dockzeroslot-in-action">DockZeroSlot</a> &nbsp;·&nbsp;
    <a href="#install-in-3-steps">Install</a> &nbsp;·&nbsp;
    <a href="#write-your-first-plugin-in-30-seconds">Build a Plugin</a> &nbsp;·&nbsp;
    <a href="docs/ARCHITECTURE.md">Architecture</a> &nbsp;·&nbsp;
    <a href="docs/SECURITY.md">Security</a>
  </p>

  <br />

  <img src="docs/assets/macfoundry-app-showcase.png" alt="MacFoundry.app native SwiftUI Manager — Modules and Environment Diagnostics" width="940" />
</div>

---

## DockZeroSlot in Action

Bring **Windows-style current-Space window semantics** directly to **Apple's native Dock** — no replacement taskbar, no Dock restarts, and no blank gaps.

<div align="center">
  <img src="docs/assets/dock-zeroslot-showcase.svg" alt="DockZeroSlot Before and After — Native Apple Dock smooth zero-slot collapse" width="940" />
</div>

---

## Why MacFoundry?

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>Native <code>arm64e</code> · Zero <code>sudo</code> · SSV Intact</h3>
      <p>Runs strictly as your logged-in user (<code>gui/$UID</code> LaunchAgent) with <strong>Authenticated Root</strong>, <strong>Kext Signing</strong>, and <strong>Kernel Integrity</strong> kept enabled. Never patches <code>/System</code>.</p>
    </td>
    <td width="50%" valign="top">
      <h3>Universal Hook SDK v1 (C / ObjC / Swift)</h3>
      <p>Standalone <code>MacFoundrySDK.h</code> with PAC-safe ObjC swizzling, Mach-O GOT/<code>__auth_got</code> C interposing, strict LIFO zero-stub <code>dlclose()</code>, and thread-local <code>SIGSEGV</code> Crash Guard.</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>Native SwiftUI Menu Bar App &amp; Safe Mode</h3>
      <p><code>MacFoundry.app</code> delivers live environment diagnostics, explicit SHA-256 two-gate module approvals, debounce/exclusion sliders, live logs, and <strong>one-click Emergency Rollback</strong>.</p>
    </td>
    <td width="50%" valign="top">
      <h3>Out-of-the-Box Reference Plugins</h3>
      <p>Ships with <strong><code>DockZeroSlot</code></strong> (native Apple Dock current-Space slot collapse + <code>Cmd+H</code> protection) and <strong><code>WindowEnhancer</code></strong> (non-Dock Cocoa <code>NSWindow</code> swizzle &amp; C interpose).</p>
    </td>
  </tr>
</table>

---

## Install in 3 Steps

### Option A — Download `MacFoundry.app` DMG

Grab **`MacFoundry-v0.2.0-macos-arm64.dmg`** from [GitHub Releases](https://github.com/jiwangyihao/MacFoundry/releases), drag **`MacFoundry.app`** to `/Applications`, and launch.

### Option B — Homebrew

```sh
brew install --formula Packaging/homebrew/macfoundry.rb
```

### Option C — CLI Quickstart (From Source)

```sh
./Scripts/macfoundry doctor    # Check SIP Debugging, SSV, arm64e boot-args, toolchain & Dock
./Scripts/macfoundry install   # Build core arm64e binaries & install LaunchAgent (fail-closed)
./Scripts/macfoundry enable    # Explicit two-gate SHA-256 approval & start
```

> Roll back to a clean native Dock at any instant: `./Scripts/macfoundry rollback --json`

<details>
<summary><strong>Apple Silicon Host Prerequisites (One-Time Recovery Mode Setup)</strong></summary>

Attaching to Apple-signed processes like `com.apple.dock` requires the machine owner to relax only SIP Debugging/FS/NVRAM restrictions while **keeping Authenticated Root enabled**:

1. Boot into **macOS Recovery Mode → Utilities → Terminal** and run:
   ```sh
   csrutil enable --without debug --without fs --without nvram
   nvram boot-args="-arm64e_preview_abi"
   ```
2. Reboot normally and verify `Authenticated Root status: enabled` via `./Scripts/macfoundry doctor`.
3. Install the hash-pinned Frida runtime venv once (`Verification/Frida/requirements-arm64.txt`). See [docs/SECURITY.md](docs/SECURITY.md) for full details and one-line restore.

</details>

---

## Write Your First Plugin in 30 Seconds

Every MacFoundry plugin compiles to a standalone `arm64e` dylib against `SDK/include/MacFoundrySDK.h` — zero host source coupling, zero ObjC class sections, clean LIFO unload:

```c
#include <MacFoundrySDK.h>

EW_DEFINE_MODULE_V1("org.example.title_tag", "1.0.0", "You", "MPL-2.0",
                    "com.apple.TextEdit", EW_CAP_HOOK_WINDOW, "Prefix window titles")

static ew_hook_registry_t g_hooks;
static void (*g_orig_set_title)(id, SEL, id) = NULL;

static void hooked_set_title(id self, SEL _cmd, id title) {
    g_orig_set_title(self, _cmd, title); /* Customize safely inside crash guard */
}

EW_SDK_EXPORT int ew_module_enable_v1(const char *config_json) {
    (void)config_json;
    ew_hook_registry_init(&g_hooks);
    return ew_hook_objc_swizzle(&g_hooks, "NSWindow", "setTitle:", false,
                                (IMP)hooked_set_title, (IMP *)&g_orig_set_title, NULL);
}

EW_SDK_EXPORT int ew_module_unload_v1(void) {
    return ew_hooks_revert_all(&g_hooks); /* Strict LIFO restore -> clean dlclose() */
}
```

Scaffold, compile, sign, and run with 3 commands:

```sh
./Scripts/macfoundry new-module org.example.title_tag --dir ./title-tag --lang c --target com.apple.TextEdit
./Scripts/macfoundry build-module ./title-tag
./Scripts/macfoundry install-module ./title-tag && ./Scripts/macfoundry approve org.example.title_tag && ./Scripts/macfoundry toggle-module org.example.title_tag --on
```

---

## Documentation & License

- **[Architecture](docs/ARCHITECTURE.md)** — Two-gate admission, `space-observer`, SDK v1 internals, and packaging.
- **[Security & Rollback](docs/SECURITY.md)** — Threat model, daily-app exclusions, and emergency rollback runbook.
- **[Plugin SDK Reference](SDK/README.md)** — C / ObjC / Swift ABI v1 symbols, hook primitives, and crash guard.
- **License:** [Mozilla Public License 2.0 (MPL-2.0)](LICENSE).
