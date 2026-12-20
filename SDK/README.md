[README](../README.md) | [简体中文](../README.zh-CN.md) | [Architecture](../docs/ARCHITECTURE.md) | [Security](../docs/SECURITY.md)

# MacFoundry Plugin SDK (ABI v1 · MPL-2.0)

Build C, Objective-C and Swift modules with the public headers in `SDK/include`. The C ABI stays at version 1. Run `make check-sdk check-sdk-v1-hooks` in a checkout or the release's `CLI-SDK` directory to check the reference modules in local test processes.

## Review a multi-target plugin

[Afloat](../Modules/Afloat) and [Win Buddy](../Modules/WinBuddy) declare TextEdit and Preview independently. Review the installed digest and each target in the Manager. A check mark for one target does not grant access to the other. A live instance report and a visible effect are separate checks. The [host-specific modules](../Verification/HostSpecificModules/README.md) document additional compatibility limits.

## Build a packaged module

```sh
# 1. Scaffold a new C, ObjC, or Swift module
./Scripts/macfoundry new-module org.example.my_mod --dir ./my-mod --lang c --target com.apple.TextEdit

# 2. Compile arm64e dylib, ad-hoc sign, and verify zero ObjC class sections
./Scripts/macfoundry build-module ./my-mod

# 3. Install disabled, review status, then pin the reviewed digest and ONE target
./Scripts/macfoundry install-module ./my-mod
./Scripts/macfoundry module-status org.example.my_mod --json
./Scripts/macfoundry approve org.example.my_mod --target com.apple.TextEdit --sha256 "$REVIEWED_SHA256"
./Scripts/macfoundry toggle-module org.example.my_mod --on
```

> **Clean unload:** Lifecycle restoration and image unmapping are separate checks. Avoid Objective-C class definitions in unloadable modules. Images containing other Objective-C metadata can also remain mapped as `MH_DYLIB`; the classic window packages use `MH_BUNDLE` (with the existing `.dylib` entry filename). Do not infer clean unload from an absent `__objc_classlist` or a successful `dlclose()` alone: verify restored effects and `RTLD_NOLOAD == NULL`.

The Swift observer clears its configuration and target on unload. On macOS 27.2.1 the Swift image remained resident even after a successful close with no lifecycle calls. Reopening the library in that process is not a fresh binary load. Use a new test process when checking a rebuilt Swift module.

## Installation, Approval, and Runtime Status

In the Manager's **Modules** tab, **Import Module…** selects a local directory containing
`module.json` and its built, signed dylib. Import does not build arbitrary source,
run installer scripts, approve targets, replace an existing package, or enable code.
Review the digest in **Target Approvals…**, select one declared bundle ID, and approve.
Each target is independent; a changed digest requires review again. CLI approval of a
multi-target module requires `--target`. `--sha256` rejects a stale review if the file changes.
The module card distinguishes partial from full target approval. The approved count applies to this binary, not to all versions of the module or all instances of the target app.

### Offline Ecosystem Browser

The **Ecosystem** tab separates historical research entries from local native MPL-2.0
remakes. The historical snapshot contains 174 work entries and 42 exclusions, not
174 unique, supported plugins. Source, aliases, licenses, host declarations and evidence
gaps remain visible. Legacy URLs are references, not download/install grants.
A native entry's source availability, packaged artifact and matching fixture evidence
are separate states; declared targets are not a compatibility guarantee.
**Install local package…** uses the same disabled-first import and explicit approval
workflow, never a blanket approval or installation of an upstream legacy ZIP.

Runtime instance rows show the backend's concrete target, PID plus process-start
identity, per-target approval, hooks, config version and error. Missing reports remain
unknown; PID/state must not be synthesized from installed metadata or enabled intent.
**Review approval…** opens the normal digest review with that target selected.

The switch records **requested enabled intent**, not execution. `runtimeState=active`
requires a fresh host response. `waiting_for_host` means no live host response;
`error` includes a host rejection or SDK failure. `module-status --json` exposes the
reason, host PID and target when a live host supplies them. A disconnected host never
retains cached active hooks. A file-delivered config is saved for reconciliation;
only `deliveredVia=socket` with a successful host acknowledgement confirms live delivery.
A live rejection returns nonzero from CLI. Revocation disables intent and requests
teardown; an unavailable host is not proof of successful teardown.

Ordinary modules use their own JSON configuration. Their Manager configuration sheet
does not write Dock policy. Existing Dock controls retain their separate workflow.

### Explicit Manual Target Sessions

For the supported GUI targets, choose a declared **approved target**, enter a concrete
positive PID, and review the full installed digest before starting. The Manager does
not enumerate/launch Apps or pick a PID. It reads the selected instance's current
identity and original Apple signature, and binds the session to that PID/start pair.
When the App exits or identity changes, the session disconnects; it never reattaches.
A saved enabled flag is not an active SDK session.

```sh
# Values below must be the module digest and App instance you explicitly reviewed.
Scripts/macfoundry approve "$MODULE_ID" --target "$BUNDLE_ID" --sha256 "$REVIEWED_SHA256"
Scripts/macfoundry stage-module "$MODULE_ID" --target "$BUNDLE_ID" --sha256 "$REVIEWED_SHA256" --json
Scripts/macfoundry start-manual-session "$MODULE_ID" --target "$BUNDLE_ID" --pid "$APP_PID" --sha256 "$REVIEWED_SHA256" --json
Scripts/macfoundry module-status "$MODULE_ID" --json
Scripts/macfoundry module-config "$MODULE_ID" --set-json "$CONFIG_JSON" --json
Scripts/macfoundry toggle-module "$MODULE_ID" --off --json
```

These operations use the existing environment opt-in and per-target SHA approval in
the selected profile. Normal sandbox targets use their own existing user Data
`Library/Application Support/MacFoundry/Verification/<module>/<sha>/` directory.
Staging preserves the exact approved image and metadata, strictly verifies the copy,
and does not load it, change approval, re-sign an App, strip quarantine or lower any
security setting. There is no arbitrary destination, dylib or script-text argument.
Missing directories, signature failures or execution refusals are reported, not bypassed.

The manually requested controller uses the project's fixed standard SDK bridge and
existing module IPC. It is not a LaunchAgent or an automatic discovery/attach service.
On success, the normal On/Off/config/status controls use current SDK confirmations.
An unload NACK retains the valid image/control channel and original error, not a fake
clean state. Completed bounded checks are historical evidence, never persistent active
status. Real App effects still require target-specific physical acceptance; fixture
results do not automatically establish those effects.

### Owned SDK Host Verification (Not TextEdit/Preview Support)

`Verification/ModuleHost` builds an opt-in host with the independent identity
`com.macfoundry.ecosystem.fixture`, its own Info.plist, a build-only fixture source copy,
and an explicit socket beside its isolated admission store. The old Dock fixture is not
modified or launched under the same ID. No third-party process is attached, and no
LaunchAgent is installed. Explicit `MF_HOST_MODULE_IDS`, `MF_MODULES_DIR`, and
`MF_STATE_PATH` select isolated installed packages and approvals.
The host calls ABI v1 init/enable/configure/status/disable/unload on the main thread,
serves real per-module IPC, and rechecks digest/target/environment admission before
reconciliation. Multiple modules share this owned process, not one enabled registry flag.
The reusable verification host accepts a compile-time `MF_HOST_BUNDLE_ID` string for
each independently built fixture; its Info.plist and manifest allowlist must match.
A separate source copy, profile, socket and document are still required per fixture.
The default first-batch identity is unchanged; this does not enable external App loading.

Build and verify the classic module packages in `build/classic-window-modules/` on macOS:

```sh
python3 Verification/ClassicWindowModules/run.py --arch all
make -f Verification/ModuleHost/Makefile
python3 Verification/ModuleHost/verify.py --report build/module-host/acceptance.json
make manager-app && make verify-manager-app
make -f Verification/ModuleHost/Makefile ui-probe
python3 Verification/ModuleHost/verify_manager.py
```

The CLI test creates only its own window, document and store, then tests coexistence,
independent disable, configuration, revocation, digest drift, host absence and restart.
The UI test imports packages through the native file selector, approves one target at
a time, retains a `waiting_for_host` negative case, then uses native `env-enable` on
the **same isolated profile** and starts the dedicated host. It checks three real active
states, individual disable/re-enable and hot configuration against live SDK/IPC receipts.
Its service label is `com.macfoundry.ecosystem.verification`; no Dock service is started.
`manager-ui-acceptance.json` records the negative and positive states separately from
`acceptance.json`. The window-only screenshots are `manager-offline.png` and
`manager-active.png`. These are owned-host results, not TextEdit or Preview acceptance.

The UI probe requires normal Accessibility and event-posting permissions. It refuses
input when the foreground changes away from its own Manager. `MF_SERVICE_LABEL`
(`EW_SERVICE_LABEL` fallback) selects an explicit service label for isolated Manager
status queries; leave it unset for the normal installed Dock workflow.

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
| [`SDK/examples/minimal_observer/`](examples/minimal_observer) | Pure C (`arm64e`) | `com.apple.dock` declared; checked in a local host | Full ABI v1 lifecycle, read-only status, probe and unload |
| [`SDK/examples/swift_observer/`](examples/swift_observer) | Swift (`arm64e`) | ZeroSlotFixture | `@_cdecl` lifecycle and stable C descriptor via `import MacFoundrySDK` |
| [`SDK/examples/reading_width/`](examples/reading_width) | Local ABI v1 host | TextEdit and Preview | Explicit document selection and reversible window sizing via Accessibility |

Run the automated SDK contract suite: `make check-sdk check-sdk-v1-hooks`.

## Reading Width

The [Reading Width example](examples/reading_width) uses the same ABI in a dedicated local host. It uses the public macOS Accessibility API to resize one open document window, without loading code into TextEdit or Preview. It is not an importable Manager package. No system protection changes are required.

On macOS, run `make -C SDK/examples/reading_width test` to build and run the offline tests, including both checks below. To build only, omit `test`.

### Validate arguments only

```sh
SDK/examples/reading_width/build/reading-width --check-selection TextEdit 12 /absolute/path/notes.txt 760
SDK/examples/reading_width/build/reading-width --check-selection Preview 12 /absolute/path/book.pdf 900
```

`--check-selection` checks the app, positive PID, absolute path, matching extension (`.txt` for TextEdit, `.pdf` for Preview, case-insensitive) and integer width (480–4096 points). It exits 0 for valid arguments or 2 for invalid ones. It does not load the bundle, inspect document contents, verify a running app or query Accessibility.

### Check the local bundle offline

```sh
SDK/examples/reading_width/build/reading-width --check
```

Look for `cycle=1` and `cycle=2` with the same `host` PID. Each cycle verifies the adjacent `ReadingWidth.bundle` against the SHA-256 embedded at build time, loads it with `dlopen` and checks its ABI v1 exports and descriptor. The host then checks these transitions:

1. Before initialization, `enable` must fail. Initialization must reject a wrong ABI, short context, wrong PID, UID or host ID, and missing capability. The plugin must remain uninitialized and disabled.
2. After valid `init` and `probe`, duplicate `init`, `enable` with `{}` and `configure` while inactive must fail. The plugin must remain initialized but disabled, with no selected app, document PID or recorded widths.
3. `unload` must clear initialization and leave no window state. `enable` must fail again before `shutdown`. Each successful cycle reports `result=0 unload=0 shutdown=0` and `dlclose=0 RTLD_NOLOAD=present->NULL`. Only then can the next cycle reload the bundle from a clean state.

An expected rejection is a passing check. `--check` exits 0 only if both cycles pass, otherwise 1. It never queries Accessibility or changes a window. Neither offline check verifies resizing or restoration.

### Verify a live window with your authorization

On your own Mac, use a terminal you have already authorized for Accessibility. The host does not request access. Open your document first and use Activity Monitor to identify its app's PID. Replace the PID and absolute path below and run one command at a time, without either check flag:

```sh
SDK/examples/reading_width/build/reading-width TextEdit "$TEXTEDIT_PID" "/absolute/path/notes.txt" 760
SDK/examples/reading_width/build/reading-width Preview "$PREVIEW_PID" "/absolute/path/book.pdf" 900
```

Enter a width in points (480–4096) and press Return to adjust it. A blank line, EOF or Ctrl-C ends the session and restores the original width. The host must be able to identify the selected document unambiguously.

