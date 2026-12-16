"""MacFoundry module scaffolding (new-module) and arm64e build/codesign driver (build-module).

Generates ready-to-compile SDK v1 module projects in C, Objective-C (zero ObjC class
sections), or Swift (with C ABI v1 bridge) plus a validated module.json manifest,
standalone Makefile, and README.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .admission import ValidationError, sha256_file, validate_bundle_id, validate_module_id
from .ipc import atomic_write_json
from .manifest import (
    ALLOWED_CONFLICT_POLICIES,
    MANIFEST_SCHEMA_VERSION,
    SUPPORTED_ABI_VERSION,
    load_manifest_file,
    validate_manifest,
)

ALLOWED_LANGUAGES = ("c", "objc", "swift")
DEFAULT_MODULE_TARGET = "com.apple.TextEdit"

_C_MODULE_TEMPLATE = r'''/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#include <ew_module_sdk.h>

#include <dlfcn.h>
#include <inttypes.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#ifndef EW_CAP_CONFIG_IPC
#define EW_CAP_CONFIG_IPC (1ULL << 4)
#endif

EW_DEFINE_MODULE_V1(
    "__MODULE_ID__",
    "__VERSION__",
    "MacFoundry Developer",
    "MPL-2.0",
    "__TARGET_BUNDLE_ID__",
    EW_CAP_OBSERVE,
    "__DESCRIPTION__"
)

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static int g_initialized = 0;
static int g_enabled = 0;
static uint64_t g_active_hooks = 0;
static uint64_t g_fault_count = 0;
static uint64_t g_config_updates = 0;
static int32_t g_bound_pid = 0;
static char g_bound_target[256];
static char g_last_config[1024] = "{}";

EW_SDK_EXPORT int ew_module_init_v1(const ew_host_context_v1_t *ctx) {
    if (!ctx) return EW_ERR_INVALID_ARG;
    if (ctx->abi_version != EW_MODULE_SDK_ABI_VERSION || ctx->struct_size < sizeof(ew_host_context_v1_t)) {
        return EW_ERR_ABI_MISMATCH;
    }
    if (ctx->host_pid <= 0 || !ctx->target_bundle_id || ctx->target_bundle_id[0] == 0) {
        return EW_ERR_INVALID_ARG;
    }
    if (strchr(ctx->target_bundle_id, 0x2a) != NULL) {
        return EW_ERR_INVALID_ARG;
    }
    const ew_module_manifest_v1_t *desc = ew_module_descriptor_v1();
    if ((ctx->granted_capabilities & desc->capabilities) != desc->capabilities) {
        return EW_ERR_CAPABILITY_DENIED;
    }
    pthread_mutex_lock(&g_lock);
    if (g_initialized) {
        pthread_mutex_unlock(&g_lock);
        return EW_ERR_ALREADY_INITIALIZED;
    }
    g_initialized = 1;
    g_enabled = 0;
    g_active_hooks = 0;
    g_bound_pid = ctx->host_pid;
    snprintf(g_bound_target, sizeof(g_bound_target), "%s", ctx->target_bundle_id);
    pthread_mutex_unlock(&g_lock);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_configure_v1(const char *config_json) {
    if (!config_json || config_json[0] == 0) return EW_ERR_INVALID_ARG;
    size_t len = strlen(config_json);
    if (len >= sizeof(g_last_config)) return EW_ERR_BUFFER_TOO_SMALL;
    pthread_mutex_lock(&g_lock);
    memcpy(g_last_config, config_json, len + 1);
    g_config_updates += 1;
    pthread_mutex_unlock(&g_lock);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_enable_v1(const char *config_json) {
    if (config_json && config_json[0] != 0) {
        int rc = ew_module_configure_v1(config_json);
        if (rc != EW_OK) return rc;
    }
    pthread_mutex_lock(&g_lock);
    if (!g_initialized) {
        pthread_mutex_unlock(&g_lock);
        return EW_ERR_NOT_INITIALIZED;
    }
    __ENABLE_STMT__
    pthread_mutex_unlock(&g_lock);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_disable_v1(void) {
    pthread_mutex_lock(&g_lock);
    g_enabled = 0;
    g_active_hooks = 0;
    pthread_mutex_unlock(&g_lock);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_status_v1(char *out_buf, size_t cap) {
    if (!out_buf || cap == 0) return EW_ERR_INVALID_ARG;
    pthread_mutex_lock(&g_lock);
    const char *state = !g_initialized ? "unloaded" : (g_enabled ? "enabled" : "disabled");
    uint64_t hooks = g_active_hooks;
    uint64_t faults = g_fault_count;
    uint64_t updates = g_config_updates;
    int32_t pid = g_bound_pid;
    pthread_mutex_unlock(&g_lock);
    int n = snprintf(
        out_buf, cap,
        "{\"state\":\"%s\",\"activeHooks\":%" PRIu64 ",\"faultCount\":%" PRIu64
        ",\"metrics\":{\"configUpdates\":%" PRIu64 ",\"boundPid\":%" PRId32 "}}",
        state, hooks, faults, updates, pid
    );
    if (n < 0 || (size_t)n >= cap) return EW_ERR_BUFFER_TOO_SMALL;
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_probe_v1(const char *challenge, char *out_buf, size_t out_cap) {
    if (!challenge || challenge[0] == 0 || !out_buf || out_cap == 0) return EW_ERR_INVALID_ARG;
    Dl_info info;
    memset(&info, 0, sizeof(info));
    if (dladdr((const void *)&ew_module_probe_v1, &info) == 0) return EW_ERR_RUNTIME;
    const ew_module_manifest_v1_t *desc = ew_module_descriptor_v1();
    pthread_mutex_lock(&g_lock);
    int is_init = g_initialized;
    int is_en = g_enabled;
    int32_t bound_pid = g_bound_pid;
    pthread_mutex_unlock(&g_lock);
    int n = snprintf(
        out_buf, out_cap,
        "{\"protocolVersion\":1,\"sdkAbiVersion\":%" PRIu32 ",\"moduleId\":\"%s\",\"moduleVersion\":\"%s\""
        ",\"initialized\":%s,\"enabled\":%s,\"boundPid\":%" PRId32 ",\"modulePid\":%" PRId64
        ",\"challenge\":\"%s\"}",
        desc->abi_version, desc->module_id, desc->module_version,
        is_init ? "true" : "false", is_en ? "true" : "false",
        bound_pid, (int64_t)getpid(), challenge
    );
    if (n < 0 || (size_t)n >= out_cap) return EW_ERR_BUFFER_TOO_SMALL;
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_unload_v1(void) {
    pthread_mutex_lock(&g_lock);
    g_enabled = 0;
    g_active_hooks = 0;
    g_initialized = 0;
    g_bound_pid = 0;
    g_bound_target[0] = 0;
    pthread_mutex_unlock(&g_lock);
    return EW_OK;
}

EW_SDK_EXPORT int ew_module_shutdown_v1(void) {
    return ew_module_unload_v1();
}
'''


def _module_slug(module_id):
    slug = re.sub(r"[^A-Za-z0-9]+", "_", module_id).strip("_").lower()
    if not slug:
        slug = "module"
    if slug[0].isdigit():
        slug = f"m_{slug}"
    return slug


def _default_display_name(module_id):
    tail = module_id.split(".")[-1]
    words = [w for w in re.split(r"[-_]+", tail) if w]
    return " ".join(w.capitalize() for w in words) or module_id


def _c_escape(text):
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _render_c_source(module_id, version, target_bundle_id, description, enable_stmt="g_enabled = 1;"):
    return (
        _C_MODULE_TEMPLATE
        .replace("__MODULE_ID__", _c_escape(module_id))
        .replace("__VERSION__", _c_escape(version))
        .replace("__TARGET_BUNDLE_ID__", _c_escape(target_bundle_id))
        .replace("__DESCRIPTION__", _c_escape(description))
        .replace("__ENABLE_STMT__", enable_stmt)
    )


def _render_objc_source(module_id, version, target_bundle_id, description):
    # Strictly zero @interface/@implementation declarations so Mach-O has no
    # __objc_classlist/__objc_catlist sections and dlclose() unmaps cleanly.
    base = _render_c_source(module_id, version, target_bundle_id, description)
    banner = (
        "/* MacFoundry Objective-C dynamic runtime module (zero ObjC class sections for clean dlclose). */\n"
        "#include <objc/runtime.h>\n\n"
    )
    return banner + base


def _render_swift_sources(module_id, version, target_bundle_id, description):
    c_abi = "#include <stdint.h>\nextern int32_t ew_swift_module_on_enable(void);\n" + _render_c_source(
        module_id,
        version,
        target_bundle_id,
        description,
        enable_stmt="g_enabled = ew_swift_module_on_enable() == 0 ? 1 : 0;",
    )
    swift_src = f'''// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// MacFoundry Swift entry points for {module_id} (zero ObjC classes emitted).
@_cdecl("ew_swift_module_on_enable")
public func ewSwiftModuleOnEnable() -> Int32 {{
    return 0
}}
'''
    return c_abi, swift_src


def _render_makefile(module_id, lang, dylib_rel, sdk_include_default):
    if lang == "c":
        return f'''# Standalone MacFoundry SDK v1 C module build.
SDK_INCLUDE ?= {sdk_include_default}
DYLIB := {dylib_rel}
CC := xcrun --sdk macosx clang
CFLAGS := -arch arm64e -mmacosx-version-min=14.0 -Wall -Wextra -Werror -O2 -fvisibility=hidden -I$(SDK_INCLUDE)

.PHONY: all verify clean
all: $(DYLIB)

$(DYLIB): src/module.c $(SDK_INCLUDE)/ew_module_sdk.h
	@mkdir -p "$(@D)"
	$(CC) $(CFLAGS) -dynamiclib "$<" -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier {module_id} "$@"

verify: $(DYLIB)
	/usr/bin/file "$(DYLIB)"
	/usr/bin/codesign --verify --strict --verbose=2 "$(DYLIB)"
	! /usr/bin/otool -l "$(DYLIB)" | /usr/bin/grep -qE '__objc_(classlist|catlist|protolist|nlclslist)'
	/usr/bin/nm -gU "$(DYLIB)"

clean:
	rm -rf build
'''
    if lang == "objc":
        return f'''# Standalone MacFoundry SDK v1 Objective-C module build (zero ObjC class sections).
SDK_INCLUDE ?= {sdk_include_default}
DYLIB := {dylib_rel}
CC := xcrun --sdk macosx clang
CFLAGS := -arch arm64e -mmacosx-version-min=14.0 -fobjc-arc -Wall -Wextra -Werror -O2 -fvisibility=hidden -I$(SDK_INCLUDE)
LDFLAGS := -lobjc

.PHONY: all verify clean
all: $(DYLIB)

$(DYLIB): src/module.m $(SDK_INCLUDE)/ew_module_sdk.h
	@mkdir -p "$(@D)"
	$(CC) $(CFLAGS) -dynamiclib "$<" $(LDFLAGS) -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier {module_id} "$@"

verify: $(DYLIB)
	/usr/bin/file "$(DYLIB)"
	/usr/bin/codesign --verify --strict --verbose=2 "$(DYLIB)"
	! /usr/bin/otool -l "$(DYLIB)" | /usr/bin/grep -qE '__objc_(classlist|catlist|protolist|nlclslist)'
	/usr/bin/nm -gU "$(DYLIB)"

clean:
	rm -rf build
'''
    return f'''# Standalone MacFoundry SDK v1 Swift + C ABI bridge module build.
SDK_INCLUDE ?= {sdk_include_default}
DYLIB := {dylib_rel}
CC := xcrun --sdk macosx clang
SWIFTC := xcrun --sdk macosx swiftc
CFLAGS := -arch arm64e -mmacosx-version-min=14.0 -Wall -Wextra -Werror -O2 -fvisibility=hidden -I$(SDK_INCLUDE)
SWIFT_FLAGS := -target arm64e-apple-macosx14.0 -O -parse-as-library

.PHONY: all verify clean
all: $(DYLIB)

build/module_abi.o: src/module_abi.c $(SDK_INCLUDE)/ew_module_sdk.h
	@mkdir -p "$(@D)"
	$(CC) $(CFLAGS) -c "$<" -o "$@"

build/module_swift.o: src/module.swift
	@mkdir -p "$(@D)"
	$(SWIFTC) $(SWIFT_FLAGS) -emit-object "$<" -o "$@"

$(DYLIB): build/module_abi.o build/module_swift.o
	@mkdir -p "$(@D)"
	$(SWIFTC) -target arm64e-apple-macosx14.0 -emit-library build/module_abi.o build/module_swift.o -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier {module_id} "$@"

verify: $(DYLIB)
	/usr/bin/file "$(DYLIB)"
	/usr/bin/codesign --verify --strict --verbose=2 "$(DYLIB)"
	/usr/bin/nm -gU "$(DYLIB)"

clean:
	rm -rf build
'''


def _render_readme(module_id, display_name, lang, target_bundle_id, dylib_rel):
    return f'''# {display_name}

Standalone MacFoundry SDK v1 module (`{module_id}`, language: `{lang}`).

- Target application: `{target_bundle_id}`
- Output dylib: `{dylib_rel}`
- License: MPL-2.0

## Build, Install & Enable

```bash
macfoundry build-module .
macfoundry install-module .
macfoundry approve {module_id}
macfoundry toggle-module {module_id} --on
macfoundry module-status {module_id}
```
'''


def scaffold_module(
    module_id,
    output_dir,
    *,
    lang="c",
    target_bundle_id=DEFAULT_MODULE_TARGET,
    name=None,
    conflict_policy="allow_coexist",
    capabilities=None,
    sdk_include_path=None,
    force=False,
):
    mid = validate_module_id(module_id)
    tid = validate_bundle_id(target_bundle_id)
    if lang not in ALLOWED_LANGUAGES:
        raise ValidationError(f"Unsupported language {lang!r}; expected one of {ALLOWED_LANGUAGES}")
    if conflict_policy not in ALLOWED_CONFLICT_POLICIES:
        raise ValidationError(
            f"Invalid conflictPolicy {conflict_policy!r}; expected one of {ALLOWED_CONFLICT_POLICIES}"
        )

    out_dir = Path(output_dir).resolve()
    if out_dir.exists() and any(out_dir.iterdir()) and not force:
        raise ValidationError(f"Target directory is not empty: {out_dir} (pass --force to overwrite)")

    slug = _module_slug(mid)
    dylib_rel = f"build/libew_{slug}_arm64e.dylib"
    display_name = name.strip() if isinstance(name, str) and name.strip() else _default_display_name(mid)
    caps = list(capabilities) if capabilities else ["observe", "config_ipc"]
    description = f"{display_name} MacFoundry SDK v1 ({lang}) module"

    manifest_raw = {
        "schemaVersion": MANIFEST_SCHEMA_VERSION,
        "id": mid,
        "name": display_name,
        "version": "0.1.0",
        "license": "MPL-2.0",
        "abiVersion": SUPPORTED_ABI_VERSION,
        "entryDylib": dylib_rel,
        "targets": [
            {"bundleId": tid, "minOsVersion": "14.0"},
        ],
        "capabilities": caps,
        "conflictPolicy": conflict_policy,
        "description": description,
        "configSchema": {
            "type": "object",
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "default": True,
                    "description": "Logical feature toggle delivered via ew_module_configure_v1",
                },
                "pollIntervalMs": {
                    "type": "integer",
                    "min": 50,
                    "max": 60000,
                    "default": 250,
                    "description": "Observation polling interval in milliseconds",
                },
                "tag": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "default": "default",
                    "description": "Diagnostic label included in status metrics",
                },
            },
            "additionalProperties": False,
        },
        "defaultConfig": {
            "enabled": True,
            "pollIntervalMs": 250,
            "tag": "default",
        },
    }
    manifest = validate_manifest(manifest_raw)

    sdk_inc_default = str(sdk_include_path) if sdk_include_path else "$(or $(MF_SDK_INCLUDE),$(EW_SDK_INCLUDE))"
    (out_dir / "src").mkdir(parents=True, exist_ok=True)

    created_files = []
    mf_path = out_dir / "module.json"
    mf_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    created_files.append(str(mf_path))

    if lang == "c":
        src_path = out_dir / "src" / "module.c"
        src_path.write_text(_render_c_source(mid, manifest["version"], tid, description), encoding="utf-8")
        created_files.append(str(src_path))
    elif lang == "objc":
        src_path = out_dir / "src" / "module.m"
        src_path.write_text(_render_objc_source(mid, manifest["version"], tid, description), encoding="utf-8")
        created_files.append(str(src_path))
    else:
        c_abi, swift_src = _render_swift_sources(mid, manifest["version"], tid, description)
        c_path = out_dir / "src" / "module_abi.c"
        s_path = out_dir / "src" / "module.swift"
        c_path.write_text(c_abi, encoding="utf-8")
        s_path.write_text(swift_src, encoding="utf-8")
        created_files.extend([str(c_path), str(s_path)])

    mk_path = out_dir / "Makefile"
    mk_path.write_text(_render_makefile(mid, lang, dylib_rel, sdk_inc_default), encoding="utf-8")
    created_files.append(str(mk_path))

    rd_path = out_dir / "README.md"
    rd_path.write_text(_render_readme(mid, display_name, lang, tid, dylib_rel), encoding="utf-8")
    created_files.append(str(rd_path))

    return {
        "id": mid,
        "name": display_name,
        "lang": lang,
        "target": tid,
        "moduleDir": str(out_dir),
        "entryDylib": dylib_rel,
        "files": created_files,
        "manifest": manifest,
    }


def _default_run_cmd(argv, cwd=None, timeout=120.0):
    try:
        proc = subprocess.run(
            [str(a) for a in argv],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s"


def build_module_dir(
    module_dir,
    *,
    sdk_include=None,
    repo_root=None,
    run_cmd_fn=None,
    platform_name=None,
):
    runner = run_cmd_fn or _default_run_cmd
    plat = platform_name if platform_name is not None else sys.platform
    mod_dir = Path(module_dir).resolve()
    if not mod_dir.is_dir():
        raise FileNotFoundError(f"Module directory not found: {mod_dir}")

    manifest = load_manifest_file(mod_dir / "module.json")
    env_sdk = os.environ.get("MF_SDK_INCLUDE", "").strip() or os.environ.get("EW_SDK_INCLUDE", "").strip()
    if sdk_include is not None:
        sdk_inc = Path(sdk_include).resolve()
    elif env_sdk:
        sdk_inc = Path(env_sdk).resolve()
    elif repo_root is not None:
        sdk_inc = (Path(repo_root) / "SDK" / "include").resolve()
    else:
        sdk_inc = (Path(__file__).resolve().parents[2] / "SDK" / "include").resolve()

    if not (sdk_inc / "ew_module_sdk.h").is_file():
        raise FileNotFoundError(f"SDK header ew_module_sdk.h not found in {sdk_inc}")

    makefile = mod_dir / "Makefile"
    if not makefile.is_file():
        raise FileNotFoundError(f"Makefile not found in module directory: {mod_dir}")

    rc, out, err = runner(["make", f"SDK_INCLUDE={sdk_inc}"], cwd=mod_dir, timeout=180)
    if rc != 0:
        return {
            "built": False,
            "exitCode": 1,
            "id": manifest["id"],
            "version": manifest["version"],
            "moduleDir": str(mod_dir),
            "sdkInclude": str(sdk_inc),
            "reason": "make_failed",
            "makeExitCode": rc,
            "stdoutTail": out[-1200:],
            "stderrTail": err[-1200:],
        }

    dylib_path = (mod_dir / manifest["entryDylib"]).resolve()
    try:
        dylib_path.relative_to(mod_dir)
    except ValueError as exc:
        raise ValidationError(f"entryDylib escapes module directory: {manifest['entryDylib']!r}") from exc
    if not dylib_path.is_file():
        return {
            "built": False,
            "exitCode": 1,
            "id": manifest["id"],
            "version": manifest["version"],
            "moduleDir": str(mod_dir),
            "reason": "missing_built_dylib",
            "expectedDylib": str(dylib_path),
        }

    codesign_verified = None
    file_output = None
    zero_objc_classes = None
    if plat == "darwin":
        rc_cs, out_cs, err_cs = runner(
            ["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", "--identifier", manifest["id"], str(dylib_path)],
            cwd=mod_dir,
            timeout=30,
        )
        if rc_cs != 0:
            return {
                "built": False,
                "exitCode": 1,
                "id": manifest["id"],
                "reason": "codesign_failed",
                "stderrTail": (err_cs or out_cs)[-600:],
            }
        rc_v, out_v, err_v = runner(
            ["/usr/bin/codesign", "--verify", "--strict", "--verbose=2", str(dylib_path)],
            cwd=mod_dir,
            timeout=30,
        )
        if rc_v != 0:
            return {
                "built": False,
                "exitCode": 1,
                "id": manifest["id"],
                "reason": "codesign_verify_failed",
                "stderrTail": (err_v or out_v)[-600:],
            }
        codesign_verified = True
        rc_f, out_f, _ = runner(["/usr/bin/file", str(dylib_path)], cwd=mod_dir, timeout=15)
        file_output = out_f.strip() if rc_f == 0 else None
        rc_ot, out_ot, _ = runner(["/usr/bin/otool", "-l", str(dylib_path)], cwd=mod_dir, timeout=15)
        if rc_ot == 0:
            zero_objc_classes = not bool(
                re.search(r"__objc_(classlist|catlist|protolist|nlclslist)", out_ot)
            )

    dylib_sha = sha256_file(dylib_path)
    probe_sha = None
    if manifest["entryProbe"]:
        probe_path = (mod_dir / manifest["entryProbe"]).resolve()
        if not probe_path.is_file():
            raise FileNotFoundError(f"Declared entryProbe missing: {probe_path}")
        probe_sha = sha256_file(probe_path)

    raw_manifest = json.loads((mod_dir / "module.json").read_text(encoding="utf-8"))
    raw_manifest["native"] = {"binarySHA256": dylib_sha}
    atomic_write_json(mod_dir / "module.json", raw_manifest, mode=0o644)

    return {
        "built": True,
        "exitCode": 0,
        "id": manifest["id"],
        "name": manifest["name"],
        "version": manifest["version"],
        "moduleDir": str(mod_dir),
        "sdkInclude": str(sdk_inc),
        "entryDylib": manifest["entryDylib"],
        "dylibPath": str(dylib_path),
        "dylibSha256": dylib_sha,
        "probeSha256": probe_sha,
        "native": {"binarySHA256": dylib_sha},
        "codesignVerified": codesign_verified,
        "fileInfo": file_output,
        "zeroObjCClassSections": zero_objc_classes,
        "targets": manifest["targets"],
        "capabilities": manifest["capabilities"],
    }
