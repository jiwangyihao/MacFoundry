<p>
  <a href="https://github.com/jiwangyihao/MacFoundry/releases"><img src="https://img.shields.io/badge/macOS-14%2B%20arm64-0A84FF" alt="macOS 14+ arm64" /></a>
  <a href="https://github.com/jiwangyihao/MacFoundry/releases"><img src="https://img.shields.io/badge/release-v0.2.1-10B981" alt="Release v0.2.1" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MPL--2.0-8B5CF6" alt="MPL-2.0" /></a>
  &nbsp;·&nbsp; <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

# MacFoundry

Modular runtime extension framework for Apple Silicon macOS — write C, Objective-C, or Swift plugins for macOS apps and system processes without disabling Authenticated Root.

<img src="docs/assets/macfoundry-app-showcase.png" alt="MacFoundry.app" width="780" />

## Install

**DMG** — download `MacFoundry-v0.2.1-macos-arm64.dmg` from [Releases](https://github.com/jiwangyihao/MacFoundry/releases) and drag `MacFoundry.app` into `/Applications`.

**Homebrew**

```sh
brew install --formula Packaging/homebrew/macfoundry.rb
```

**CLI (from source)**

```sh
./Scripts/macfoundry doctor
./Scripts/macfoundry install
./Scripts/macfoundry enable
./Scripts/macfoundry status
./Scripts/macfoundry disable
```

## Requirements

- Apple Silicon Mac running macOS 14+ with Xcode Command Line Tools (`xcode-select --install`).
- In macOS Recovery Mode Terminal, run and reboot (Authenticated Root stays enabled):

```sh
csrutil enable --without debug --without fs --without nvram
nvram boot-args="-arm64e_preview_abi"
```

## Writing a Module

```c
#include <MacFoundrySDK.h>

static ew_hook_registry_t g_hooks;
static void (*g_orig_set_title)(id, SEL, id);

static void hooked_set_title(id self, SEL _cmd, id title) {
    g_orig_set_title(self, _cmd, title);
}

EW_SDK_EXPORT int ew_module_enable_v1(const char *config_json) {
    (void)config_json;
    ew_hook_registry_init(&g_hooks);
    return ew_hook_objc_swizzle(&g_hooks, "NSWindow", "setTitle:", false,
                                (IMP)hooked_set_title, (IMP *)&g_orig_set_title, NULL);
}

EW_SDK_EXPORT int ew_module_disable_v1(void) {
    return ew_hooks_revert_all(&g_hooks);
}
```

Scaffold, build, and load a module from the CLI (`--lang c|objc|swift`):

```sh
macfoundry new-module com.example.my-mod --dir ./my-mod --lang c --target com.apple.TextEdit
macfoundry build-module ./my-mod
macfoundry install-module ./my-mod
macfoundry approve com.example.my-mod && macfoundry toggle-module com.example.my-mod --on
```

See [`Modules/DockZeroSlot`](Modules/DockZeroSlot) for a full module targeting `com.apple.dock` (hides windowless unpinned apps on the active Space), [`SDK/README.md`](SDK/README.md) for the C/ObjC/Swift hook API, and [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for internals.

## License

[MPL-2.0](LICENSE)
