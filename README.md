<div align="center">

<p>
  <strong>English</strong> &nbsp;·&nbsp; <a href="README.zh-CN.md">简体中文</a> &nbsp;·&nbsp; <a href="LICENSE">MPL-2.0</a>
</p>

<h1>
  <img src="docs/assets/macfoundry-wordmark.svg" alt="MacFoundry · Apple Silicon · macOS 14+ · v0.3.0" width="420" />
</h1>

<p>
  <strong>A macOS extension framework with a native manager and a plugin SDK.</strong>
</p>

<p>
  <img src="docs/assets/macfoundry-app-showcase.png" alt="MacFoundry’s Modules view lists DockZeroSlot and WindowEnhancer in front of the Environment diagnostics window." width="820" />
</p>

<p>
  <sub>Modules and Environment in <strong>Isolated State Mode</strong>.</sub>
</p>

</div>

- **Core features:** MacFoundry.app brings the module list, environment diagnostics, and activity logs together in one window.
- **Getting started:** Each card in the Modules view shows the module’s version, target apps, and approval status.
- **Plugin SDK:** MacFoundry supports plugins written in C, Objective-C, or Swift.

> **System requirements:** v0.3.0 requires an Apple Silicon Mac with macOS 14 or later. Authenticated Root stays enabled, but the framework requires a less restrictive System Integrity Protection (SIP) configuration than the macOS default.

## Install

**DMG** — download `MacFoundry-v0.3.0-macos-arm64.dmg` from [Releases](https://github.com/jiwangyihao/MacFoundry/releases) and drag `MacFoundry.app` into `/Applications`.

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

To build the Manager, select an existing valid code-signing identity in `CODESIGN_IDENTITY`, then run `make manager-app`. Missing or ambiguous identities fail; there is no ad-hoc fallback. `make deploy-runtime` updates only the external Python runtime, without compiling Swift, signing the App, or changing its embedded resources.

`make manager-app-unsigned` builds `build/manager-app/unsigned/MacFoundry.app` without a certificate. Tag pushes and **Unsigned release validation** on GitHub-hosted macOS produce only `unsigned-validation` workflow artifacts, never a release or Homebrew formula.

To publish, manually dispatch **Publish signed release** from protected `main` with an existing version tag pointing to that exact commit. Restrict a dedicated `self-hosted, macOS, ARM64, macfoundry-signing` runner group to this workflow on `main` and protect the `macfoundry-signing` environment. The runner must already have the valid signing certificate and private key, Xcode, Python, Ruby and `gh`. Set the environment variable `CODESIGN_IDENTITY` in GitHub Actions variables to select that identity; the name alone is not a signing credential. No runner means no signed build; a missing identity fails before compilation. The workflow publishes the verified archives, checksums and formula as assets of a new release.

`make -f Apps/MacFoundryApp/Makefile verify-sign` only verifies an existing bundle and its designated requirement. It does not build, select a signing identity, or sign; a missing bundle fails. Repeating `make manager-app` with unchanged contents and the same actual certificate does not sign again, including when that certificate is selected by an equivalent name instead of its fingerprint.

Moving an ad-hoc installation to certificate signing may require one standard Accessibility confirmation. Subsequent builds keep the same designated requirement while the bundle ID and certificate remain the same; certificate rotation or expiry can require a new review.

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
