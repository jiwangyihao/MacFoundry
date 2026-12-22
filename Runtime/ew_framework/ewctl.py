"""End-user & developer CLI (ewctl) for ExtensionWorkbench.

Core service commands (100% backward compatible):
  doctor, install, enable, disable, status, rollback, uninstall, policy

Declarative SDK v1 module toolchain commands:
  new-module, build-module, install-module, approve, revoke, list-modules,
  toggle-module, module-config, module-status, uninstall-module

Strictly ordinary-user (no sudo, no root daemon), preserves Authenticated Root,
and keeps install / install-module fail-closed.
"""
import argparse
from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from .admission import AdmissionStore, StoreCorruptionError, ValidationError, approval_key, sha256_file
from .app_observer_session import AppSessionManager, SessionError
from .observer_identity import IdentityError, process_identity, same_identity
from .engine import DOCK_BUNDLE_ID, PINNED_FRIDA_VERSION, default_repo_root, environment_debugging_ready
from .launchagent import (
    DEFAULT_DYLIB_MODULE_ID,
    DEFAULT_PROBE_MODULE_ID,
    DEFAULT_SERVICE_LABEL,
    NATIVE_STATUS_MAX_AGE_MS,
    LaunchAgentManager,
    ServiceConfig,
    default_venv_python,
    stop_succeeded,
    window_stream_ready,
)
from .policy import (
    ALLOWED_POLICY_MODES,
    DEFAULT_HIDE_DEBOUNCE_MS,
    DEFAULT_PROTECTED_BUNDLE_IDS,
    PolicyCorruptionError,
    ZeroSlotPolicyStore,
)
from .probes import DOCK_ZERO_SLOT
from .ipc import IPCCorruptionError, load_module_state, read_json_file, save_module_state
from .manifest import ALLOWED_CONFLICT_POLICIES, ManifestConflictError, ManifestValidationError
from .registry import ModuleRegistry
from .scaffold import ALLOWED_LANGUAGES, DEFAULT_MODULE_TARGET, build_module_dir, scaffold_module

BUILTIN_DOCK_MODULE_ID = "com.macfoundry.dock-zero-slot"
FINDER_SYNC_BUNDLE_ID = "com.macfoundry.Manager.FinderSync"
FINDER_SYNC_EXECUTABLE = "MacFoundryFinderSync"
FINDER_SYNC_CONFIG_NOTIFICATION = "com.macfoundry.Manager.FinderSync.configChanged"
FINDER_SYNC_ROOT_PATH_KEY = "modulesDirectoryPath"
FINDER_SYNC_DISABLED_KEY = "monitoringDisabled"

_PLUGINKIT_LINE_RE = re.compile(
    r"^([+\-\s])\s+(\S+?)\(([^)]*)\)\t([^\t]+)\t([^\t]+)\t(.+)$"
)


def _normalize_finder_modules_root(path):
    if path is None or not str(path).strip():
        raise ValidationError("Finder Sync root path must not be empty")
    raw = os.path.normpath(os.path.abspath(os.path.expanduser(str(path).strip())))
    if raw == "/tmp" or raw.startswith("/tmp/"):
        raw = "/private" + raw
    elif raw == "/var" or raw.startswith("/var/"):
        raw = "/private" + raw
    if Path(raw).name.lower() != "modules":
        raise ValidationError(
            f"Finder Sync root must be a directory named 'modules' (case-insensitive), got: {raw}"
        )
    return raw


def _parse_pluginkit_entries(stdout):
    entries = []
    for line in (stdout or "").splitlines():
        m = _PLUGINKIT_LINE_RE.match(line)
        if not m:
            continue
        flag, bundle_id, version, uuid, timestamp, bundle_path = m.groups()
        election = "use" if flag == "+" else ("ignore" if flag == "-" else "default")
        entries.append(
            {
                "election": election,
                "flag": flag,
                "bundleId": bundle_id,
                "version": version,
                "uuid": uuid,
                "timestamp": timestamp.strip(),
                "path": bundle_path.strip(),
            }
        )
    return entries


def _default_finder_sync_plist_path():
    return (
        Path.home()
        / "Library"
        / "Containers"
        / FINDER_SYNC_BUNDLE_ID
        / "Data"
        / "Library"
        / "Preferences"
        / f"{FINDER_SYNC_BUNDLE_ID}.plist"
    )


def _finder_sync_config_json_path(plist_path):
    path = Path(plist_path)
    if path.parent.name == "Preferences":
        return path.parent.parent / "Application Support" / "MacFoundry" / "finder-sync-config.json"
    return path.with_suffix(".json")


def _read_finder_sync_prefs(plist_path):
    cfg_path = _finder_sync_config_json_path(plist_path)
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                root_path = data.get(FINDER_SYNC_ROOT_PATH_KEY)
                return {
                    "monitoringDisabled": bool(data.get(FINDER_SYNC_DISABLED_KEY, False)),
                    "modulesDirectoryPath": str(root_path) if isinstance(root_path, str) and root_path.strip() else None,
                }
        except Exception:
            pass
    path = Path(plist_path)
    if not path.is_file():
        return {"monitoringDisabled": False, "modulesDirectoryPath": None}
    try:
        data = plistlib.loads(path.read_bytes())
    except Exception:
        return {"monitoringDisabled": False, "modulesDirectoryPath": None}
    if not isinstance(data, dict):
        return {"monitoringDisabled": False, "modulesDirectoryPath": None}
    root_path = data.get(FINDER_SYNC_ROOT_PATH_KEY)
    return {
        "monitoringDisabled": bool(data.get(FINDER_SYNC_DISABLED_KEY, False)),
        "modulesDirectoryPath": str(root_path) if isinstance(root_path, str) and root_path.strip() else None,
    }


def _write_finder_sync_prefs(plist_path, *, disable_monitoring, root_path):
    path = Path(plist_path)
    data = {}
    if path.is_file():
        try:
            loaded = plistlib.loads(path.read_bytes())
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    data[FINDER_SYNC_DISABLED_KEY] = bool(disable_monitoring)
    if root_path:
        data[FINDER_SYNC_ROOT_PATH_KEY] = str(root_path)
    else:
        data.pop(FINDER_SYNC_ROOT_PATH_KEY, None)
    data.pop("modulesDirectory", None)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mf-fs-", suffix=".plist", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            plistlib.dump(data, fh, fmt=plistlib.FMT_BINARY)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    cfg_path = _finder_sync_config_json_path(plist_path)
    cfg_obj = {FINDER_SYNC_DISABLED_KEY: bool(disable_monitoring)}
    if root_path:
        cfg_obj[FINDER_SYNC_ROOT_PATH_KEY] = str(root_path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfd, ctmp = tempfile.mkstemp(prefix=".mf-fs-", suffix=".json", dir=str(cfg_path.parent))
    try:
        with os.fdopen(cfd, "w", encoding="utf-8") as fh:
            json.dump(cfg_obj, fh, sort_keys=True)
        os.replace(ctmp, cfg_path)
    except Exception:
        try:
            os.unlink(ctmp)
        except OSError:
            pass
        raise

def _post_distributed_notification(name, obj, platform_name=None):
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return False
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cf.CFNotificationCenterGetDistributedCenter.restype = ctypes.c_void_p
    cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFNotificationCenterPostNotification.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_bool,
    ]
    cf.CFNotificationCenterPostNotification.restype = None
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    kCFStringEncodingUTF8 = 0x08000100
    center = cf.CFNotificationCenterGetDistributedCenter()
    cf_name = cf.CFStringCreateWithCString(None, name.encode("utf-8"), kCFStringEncodingUTF8)
    cf_obj = cf.CFStringCreateWithCString(None, obj.encode("utf-8"), kCFStringEncodingUTF8) if obj is not None else None
    try:
        cf.CFNotificationCenterPostNotification(center, cf_name, cf_obj, None, True)
    finally:
        if cf_obj:
            cf.CFRelease(cf_obj)
        if cf_name:
            cf.CFRelease(cf_name)
    return True

def _utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_run_cmd(argv, cwd=None, timeout=60.0):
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


def _parse_bool_flag(text):
    low = str(text).strip().lower()
    if low in ("true", "1", "yes", "on"):
        return True
    if low in ("false", "0", "no", "off"):
        return False
    raise ValidationError(f"Expected boolean true/false, got {text!r}")


def _parse_csrutil_status(rc, stdout, stderr):
    out = (stdout or "") + ("\n" + stderr if stderr else "")
    low = out.lower()
    if rc != 0:
        return {"state": "unknown", "debuggingDisabled": False, "output": out.strip()}
    if "system integrity protection status: disabled" in low:
        return {"state": "disabled", "debuggingDisabled": True, "output": out.strip()}
    if "system integrity protection status: enabled" in low:
        return {"state": "enabled", "debuggingDisabled": False, "output": out.strip()}
    dbg_lines = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("Debugging Restrictions:")]
    is_custom = "custom configuration" in low or bool(dbg_lines)
    dbg_disabled = dbg_lines == ["Debugging Restrictions: disabled"]
    return {
        "state": "custom" if is_custom else "unknown",
        "debuggingDisabled": dbg_disabled,
        "output": out.strip(),
    }


def _parse_authenticated_root(rc, stdout, stderr):
    out = (stdout or "") + ("\n" + stderr if stderr else "")
    low = out.lower()
    if rc != 0:
        return {"state": "unknown", "enabled": False, "output": out.strip()}
    if "authenticated root status: enabled" in low:
        return {"state": "enabled", "enabled": True, "output": out.strip()}
    if "authenticated root status: disabled" in low:
        return {"state": "disabled", "enabled": False, "output": out.strip()}
    return {"state": "unknown", "enabled": False, "output": out.strip()}


def _integer(value, expected):
    return type(value) is int and value == expected


def _dock_time(value):
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


def _fresh_dock_snapshot(value):
    at = _dock_time(value)
    return at is not None and 0 <= (datetime.now(timezone.utc) - at).total_seconds() * 1000 <= NATIVE_STATUS_MAX_AGE_MS


def _already_logged(events, offset, event):
    # Whole-second timestamps can coincide. Check the overlapping log suffix
    # before the cursor for a replay, without scanning the lifetime of the log.
    observed = _dock_time(event["timestampUTC"])
    size = 8192
    while offset:
        start = max(0, offset - size)
        lines = os.pread(events.fileno(), offset - start, start).splitlines(keepends=True)
        if start:
            if len(lines) < 2:
                size *= 2
                continue
            offset = start + len(lines.pop(0))  # revisit the potentially partial first row
        else:
            offset = 0
        for line in reversed(lines):
            row = json.loads(line)
            if _dock_time(row["timestampUTC"]) < observed:
                return False
            if all(row[key] == event[key] for key in ("moduleId", "target", "host", "cycle", "event")):
                return True
    return False


def _dock_identity(record):
    return (isinstance(record, dict) and type(record.get("pid")) is int and record["pid"] > 0
            and type(record.get("uid")) is int and record["uid"] >= 0
            and all(isinstance(record.get(key), str) and record[key].strip() for key in ("startTime", "executable")))


def _clean_dock_unload(details):
    # The daemon also records session_unloaded on exceptions and increments its
    # success counter for returned errors. Only the actual terminal result counts.
    try:
        result = details["uninstallResult"]
        native = result["moduleUninstall"]
        data = native["data"]
        return (details["reason"] == "admission_denied:module_revoked" and details["errors"] == []
                and details["wasAlreadyDetached"] is False and details["sessionDetached"] is True
                and details["observerStopped"] is True and details["postUnloadRPCRejected"] is True
                and _integer(result["protocolVersion"], 1) and result["uninstalled"] is True
                and result["hooksDetached"] is True and result["dlcloseError"] is None
                and result["postDlcloseNoloadHandle"] is None
                and all(part["dlcloseAttempted"] is True and _integer(part["dlcloseReturn"], 0)
                        and part["stillResidentAfterDlclose"] is False for part in (details, result))
                and _integer(native["returnCode"], 0) and _integer(data["protocolVersion"], 1)
                and data["barrierOk"] is True and _integer(data["stashedRemaining"], 0)
                and _integer(data["restoredCount"], details["restoredCount"]) and data["restoredCount"] >= 0
                and json.loads(native["raw"]) == data)
    except (KeyError, TypeError, ValueError):
        return False


class EwctlController:
    """High-level user operations built on AdmissionStore, ZeroSlotPolicyStore, and LaunchAgentManager."""

    def __init__(
        self,
        config,
        manager=None,
        run_cmd_fn=None,
        platform_name=None,
        machine_name=None,
        uid_fn=None,
        modules_dir=None,
        registry=None,
        observer_sessions=None,
        finder_sync_plist_path=None,
        post_notification_fn=None,
    ):
        self.cfg = config.resolved()
        self._run = run_cmd_fn or _default_run_cmd
        self._platform = platform_name if platform_name is not None else sys.platform
        self._machine = machine_name if machine_name is not None else platform.machine()
        self._uid = uid_fn or os.getuid
        self.mgr = manager if manager is not None else LaunchAgentManager(self.cfg, uid_fn=self._uid)
        self.observer_sessions = observer_sessions if observer_sessions is not None else AppSessionManager(self.cfg)
        self._modules_dir = Path(modules_dir) if modules_dir is not None else self.cfg.modules_dir
        self.registry = (
            registry
            if registry is not None
            else ModuleRegistry(
                modules_dir=self._modules_dir,
                admission_store=AdmissionStore(self.cfg.store_path),
                run_cmd_fn=self._run,
                platform_name=self._platform,
            )
        )
        self._finder_sync_plist_path = (
            Path(finder_sync_plist_path) if finder_sync_plist_path is not None else _default_finder_sync_plist_path()
        )
        self._post_notification = post_notification_fn

    def _core_artifacts(self):
        root = self.cfg.repo_root
        return {
            "ewPreflight": root / "build" / "ew-preflight",
            "spaceObserver": self.cfg.space_observer_path,
            "dockZeroSlotDylib": self.cfg.dylib_path,
            "dockZeroSlotProbe": self.cfg.module_path,
            "dockHealthProbe": root / "build" / "frida-verification" / "DockHealthProbe",
        }

    def doctor(self):
        checks = []
        remediation = []

        def _add(name, ok, summary, details=None, fix=None):
            checks.append({
                "name": name,
                "ok": bool(ok),
                "summary": summary,
                "details": details or {},
                "remediation": fix,
            })
            if not ok and fix:
                remediation.append({"check": name, "fix": fix})

        # 1. OS / Architecture
        is_darwin = self._platform == "darwin"
        prod_ver = None
        build_ver = None
        if is_darwin:
            rc_p, out_p, _ = self._run(["/usr/bin/sw_vers", "-productVersion"], timeout=5)
            rc_b, out_b, _ = self._run(["/usr/bin/sw_vers", "-buildVersion"], timeout=5)
            prod_ver = out_p.strip() if rc_p == 0 else None
            build_ver = out_b.strip() if rc_b == 0 else None
        os_ok = is_darwin and self._machine in ("arm64", "arm64e")
        _add(
            "platform",
            os_ok,
            f"{self._platform}/{self._machine}" + (f" macOS {prod_ver} ({build_ver})" if prod_ver else ""),
            {"platform": self._platform, "machine": self._machine, "productVersion": prod_ver, "buildVersion": build_ver},
            None if os_ok else "ExtensionWorkbench native DockZeroSlot targets Apple Silicon macOS (darwin/arm64).",
        )

        # 2. SIP Debugging Restrictions
        if is_darwin:
            rc_sip, out_sip, err_sip = self._run(["/usr/bin/csrutil", "status"], timeout=5)
            sip_info = _parse_csrutil_status(rc_sip, out_sip, err_sip)
            _add(
                "sip_debugging",
                sip_info["debuggingDisabled"],
                f"SIP={sip_info['state']}, debuggingDisabled={sip_info['debuggingDisabled']}",
                sip_info,
                None if sip_info["debuggingDisabled"] else (
                    "In macOS Recovery Mode Terminal run: csrutil enable --without debug --without fs --without nvram "
                    "(keep Authenticated Root, Kext Signing, and Kernel Integrity enabled)."
                ),
            )
        else:
            _add(
                "sip_debugging",
                False,
                "Not running on macOS; csrutil unavailable",
                {"state": "unavailable"},
                "Run ewctl doctor on macOS to inspect SIP Debugging Restrictions.",
            )

        # 3. Authenticated Root = enabled
        if is_darwin:
            rc_ar, out_ar, err_ar = self._run(["/usr/bin/csrutil", "authenticated-root", "status"], timeout=5)
            ar_info = _parse_authenticated_root(rc_ar, out_ar, err_ar)
            _add(
                "authenticated_root",
                ar_info["enabled"],
                f"Authenticated Root={ar_info['state']}",
                ar_info,
                None if ar_info["enabled"] else (
                    "ExtensionWorkbench does NOT require disabling Authenticated Root. "
                    "Re-enable in Recovery Mode: csrutil authenticated-root enable"
                ),
            )
        else:
            _add(
                "authenticated_root",
                False,
                "Not running on macOS; authenticated-root status unavailable",
                {"state": "unavailable"},
                "Run ewctl doctor on macOS to verify Authenticated Root remains enabled.",
            )

        # 4. sysctl kern.bootargs (-arm64e_preview_abi)
        if is_darwin:
            rc_ba, out_ba, err_ba = self._run(["/usr/sbin/sysctl", "-n", "kern.bootargs"], timeout=5)
            boot_args = out_ba.strip() if rc_ba == 0 else ""
            has_preview_abi = "-arm64e_preview_abi" in boot_args.split()
            _add(
                "boot_args",
                has_preview_abi,
                f"kern.bootargs={'present (-arm64e_preview_abi)' if has_preview_abi else 'missing -arm64e_preview_abi'}",
                {"exitCode": rc_ba, "bootArgs": boot_args, "hasArm64ePreviewAbi": has_preview_abi, "stderr": err_ba.strip()},
                None if has_preview_abi else (
                    "Enable arm64e preview ABI boot-arg (requires NVRAM restrictions unlocked) and reboot: "
                    "sudo nvram boot-args=\"-arm64e_preview_abi\""
                ),
            )
        else:
            _add(
                "boot_args",
                False,
                "Not running on macOS; kern.bootargs unavailable",
                {"hasArm64ePreviewAbi": False},
                "Run ewctl doctor on macOS to check sysctl -n kern.bootargs.",
            )

        # 5. clang toolchain
        if is_darwin:
            rc_cl, out_cl, err_cl = self._run(["/usr/bin/xcrun", "--find", "clang"], timeout=5)
        else:
            rc_cl, out_cl, err_cl = self._run(["clang", "--version"], timeout=5)
        clang_path = out_cl.strip().splitlines()[0] if (rc_cl == 0 and out_cl.strip()) else None
        _add(
            "clang",
            rc_cl == 0 and bool(clang_path),
            f"clang={clang_path or 'missing'}",
            {"exitCode": rc_cl, "path": clang_path, "stderr": err_cl.strip()},
            None if (rc_cl == 0 and clang_path) else "Install Xcode Command Line Tools: xcode-select --install",
        )

        # 6. Pinned Frida venv
        py_bin = self.cfg.python_executable
        frida_ver = None
        frida_ok = False
        frida_err = ""
        if py_bin.is_file():
            rc_fr, out_fr, err_fr = self._run([str(py_bin), "-c", "import frida; print(frida.__version__)"], timeout=8)
            if rc_fr == 0 and out_fr.strip():
                frida_ver = out_fr.strip().splitlines()[-1]
                frida_ok = frida_ver == PINNED_FRIDA_VERSION
            else:
                frida_err = (err_fr or out_fr).strip()[:200]
        else:
            frida_err = f"Python executable not found: {py_bin}"
        _add(
            "frida_venv",
            frida_ok,
            f"python={py_bin}, frida={frida_ver or 'missing'} (expected {PINNED_FRIDA_VERSION})",
            {"python": str(py_bin), "fridaVersion": frida_ver, "expectedVersion": PINNED_FRIDA_VERSION, "error": frida_err or None},
            None if frida_ok else (
                "Create pinned Frida venv: python3 -m venv build/frida-verify-venv && "
                "build/frida-verify-venv/bin/python -m pip install --only-binary=:all: --require-hashes "
                "-r Verification/Frida/requirements-arm64.txt"
            ),
        )

        # 7. Core compiled binaries & probe script
        artifacts = self._core_artifacts()
        artifact_status = {k: p.is_file() for k, p in artifacts.items()}
        missing_artifacts = [f"{k} ({artifacts[k]})" for k, ok in artifact_status.items() if not ok]
        _add(
            "core_binaries",
            len(missing_artifacts) == 0,
            "all core binaries present" if not missing_artifacts else f"missing {len(missing_artifacts)} artifact(s)",
            {"artifacts": {k: {"path": str(p), "exists": p.is_file()} for k, p in artifacts.items()}},
            None if not missing_artifacts else "Run: Scripts/ewctl install",
        )

        # 8. Native Apple Dock identity via ew-preflight (strictly read-only)
        preflight_bin = artifacts["ewPreflight"]
        dock_ok = False
        dock_details = {}
        if is_darwin and preflight_bin.is_file():
            rc_pf, out_pf, err_pf = self._run([str(preflight_bin)], timeout=8)
            if rc_pf == 0 and out_pf.strip():
                try:
                    pf = json.loads(out_pf)
                    host = pf.get("host") or {}
                    obs = pf.get("observations") or {}
                    dock_ok = bool(
                        host.get("originalSystemDockVerified") is True
                        and host.get("identityStableDuringObservation") is True
                        and host.get("appleAnchorSatisfied") is True
                    )
                    dock_details = {
                        "dockPid": host.get("pid"),
                        "bundleVersion": host.get("bundleVersion"),
                        "cdhash": host.get("cdhash"),
                        "originalSystemDockVerified": host.get("originalSystemDockVerified"),
                        "accessibilityTrusted": obs.get("accessibilityTrusted"),
                        "debuggingReady": environment_debugging_ready(pf),
                    }
                except Exception as exc:
                    dock_details = {"parseError": str(exc)}
            else:
                dock_details = {"exitCode": rc_pf, "stderr": err_pf.strip()[:200]}
        else:
            dock_details = {"skipped": True, "reason": "ew-preflight missing or non-darwin"}
        dock_details["cliPid"] = os.getpid()
        dock_details["cliParentPid"] = os.getppid()
        ax_trusted = dock_details.get("accessibilityTrusted")
        ax_display = "true" if ax_trusted is True else "false" if ax_trusted is False else "unknown"
        _add(
            "dock_identity",
            dock_ok,
            (
                f"Apple Dock verified (pid={dock_details.get('dockPid')}, version={dock_details.get('bundleVersion')})"
                if dock_ok else "Native Apple Dock identity not yet verified"
            ) + f"; AX={ax_display}, cliPid={dock_details['cliPid']}, parentPid={dock_details['cliParentPid']}",
            dock_details,
            None if dock_ok else "Build ew-preflight via Scripts/ewctl install and run inside a logged-in macOS GUI session.",
        )

        # 9. Two-gate admission status
        store = AdmissionStore(self.cfg.store_path)
        adm_st = store.status()
        probe_dec = store.evaluate(self.cfg.module_id, self.cfg.target_bundle_id, module_path=self.cfg.module_path)
        dylib_dec = store.evaluate(self.cfg.dylib_module_id, self.cfg.target_bundle_id, module_path=self.cfg.dylib_path)
        adm_ok = (not adm_st["corrupt"]) and probe_dec.allowed and dylib_dec.allowed
        _add(
            "admission",
            adm_ok,
            f"gate1(env_opt_in)={adm_st['env_opt_in']}, probe={probe_dec.code}, dylib={dylib_dec.code}",
            {
                "storePath": adm_st["storePath"],
                "corrupt": adm_st["corrupt"],
                "env_opt_in": adm_st["env_opt_in"],
                "approvalCount": len(adm_st["approvals"]),
                "probeDecision": probe_dec.to_dict(),
                "dylibDecision": dylib_dec.to_dict(),
            },
            None if adm_ok else (
                "Fix corrupt admission store or run: Scripts/ewctl enable"
                if not adm_st["corrupt"] else f"Admission store is corrupt ({adm_st['storePath']}); inspect or remove it before re-enabling."
            ),
        )

        # 10. Zero-Slot policy status
        pstore = ZeroSlotPolicyStore(self.cfg.policy_path)
        pol_st = pstore.status()
        pol_ok = not pol_st["corrupt"]
        _add(
            "policy",
            pol_ok,
            (
                f"mode={pol_st['mode']}, protect_defaults={pol_st['protect_defaults']}, hide_debounce_ms={pol_st['hide_debounce_ms']}ms"
                if pol_ok else f"policy corrupt: {pol_st['error']}"
            ),
            pol_st,
            None if pol_ok else "Reset corrupt policy atomically: Scripts/ewctl policy set --reset",
        )

        env_names = {"platform", "sip_debugging", "authenticated_root", "boot_args", "clang", "frida_venv", "core_binaries", "dock_identity"}
        env_ready = all(c["ok"] for c in checks if c["name"] in env_names)
        all_ready = all(c["ok"] for c in checks)
        return {
            "schemaVersion": 1,
            "command": "doctor",
            "checkedAtUTC": _utc_now(),
            "repoRoot": str(self.cfg.repo_root),
            "environmentReady": env_ready,
            "ready": all_ready,
            "exitCode": 0 if all_ready else 1,
            "checks": checks,
            "missing": [c["name"] for c in checks if not c["ok"]],
            "remediation": remediation,
        }

    def install(self, skip_build=False):
        if self._uid() == 0:
            raise RuntimeError("Refusing to run ewctl install as root; run as ordinary user (no sudo).")

        built_steps = []
        artifacts = self._core_artifacts()
        if not skip_build:
            core_targets = []
            if not artifacts["ewPreflight"].is_file():
                core_targets.append("preflight")
            if not artifacts["spaceObserver"].is_file():
                core_targets.append("dock-observer")
            if not artifacts["dockZeroSlotDylib"].is_file():
                core_targets.append("dock-zero-slot")
            if core_targets:
                rc, out, err = self._run(["make", *core_targets], cwd=self.cfg.repo_root, timeout=180)
                built_steps.append({"targets": core_targets, "exitCode": rc, "stderrTail": err[-400:]})
                if rc != 0:
                    return {
                        "schemaVersion": 1,
                        "command": "install",
                        "installed": False,
                        "exitCode": 1,
                        "reason": "build_failed",
                        "builtSteps": built_steps,
                        "injected": False,
                    }
            if not artifacts["dockHealthProbe"].is_file():
                rc, out, err = self._run(
                    [
                        "make", "-f", "Verification/Frida/build.mk",
                        "build/frida-verification/DockHealthProbe",
                        "build/frida-verification/TaskPortProbe",
                    ],
                    cwd=self.cfg.repo_root,
                    timeout=90,
                )
                built_steps.append({"targets": ["DockHealthProbe"], "exitCode": rc, "stderrTail": err[-400:]})
                if rc != 0:
                    return {
                        "schemaVersion": 1,
                        "command": "install",
                        "installed": False,
                        "exitCode": 1,
                        "reason": "build_failed",
                        "builtSteps": built_steps,
                        "injected": False,
                    }

        # Initialize default safe policy (11 protected bundles + 250ms asymmetric debounce) if missing.
        pstore = ZeroSlotPolicyStore(self.cfg.policy_path)
        policy_initialized = False
        if not pstore.path.exists():
            policy_st = pstore.update(
                mode="all_non_pinned",
                protect_defaults=True,
                hide_debounce_ms=DEFAULT_HIDE_DEBOUNCE_MS,
                reset=True,
            )
            policy_initialized = True
        else:
            policy_st = pstore.status()
            if policy_st["corrupt"]:
                return {
                    "schemaVersion": 1,
                    "command": "install",
                    "installed": False,
                    "exitCode": 4,
                    "reason": "policy_store_corrupt",
                    "policy": policy_st,
                    "injected": False,
                }

        # Register built-in Modules/DockZeroSlot in ModuleRegistry (fail-closed: unapproved & disabled).
        builtin_reg = self._sync_builtin_dock_module()

        # Install LaunchAgent plist & plutil -lint; strictly fail-closed (never enable or bootstrap).
        la_res = self.mgr.install()
        adm_st = AdmissionStore(self.cfg.store_path).status()
        ok = bool(la_res.get("installed"))
        return {
            "schemaVersion": 1,
            "command": "install",
            "installedAtUTC": _utc_now(),
            "installed": ok,
            "exitCode": 0 if ok else 1,
            "builtSteps": built_steps,
            "policyInitialized": policy_initialized,
            "protectedDefaultsCount": len(DEFAULT_PROTECTED_BUNDLE_IDS),
            "policy": {
                "policyPath": policy_st["policyPath"],
                "mode": policy_st["mode"],
                "protect_defaults": policy_st["protect_defaults"],
                "hide_debounce_ms": policy_st["hide_debounce_ms"],
            },
            "builtinModule": builtin_reg,
            "launchAgent": la_res,
            "gate1Enabled": adm_st["env_opt_in"],
            "injected": False,
            "nextStep": "Fail-closed install complete (not running). Run 'Scripts/macfoundry enable' to opt in and start.",
        }

    def _sync_builtin_dock_module(self, verify_codesign=None):
        mf_src = self.cfg.repo_root / "Modules" / "DockZeroSlot" / "module.json"
        if not (mf_src.is_file() and self.cfg.dylib_path.is_file() and self.cfg.module_path.is_file()):
            return None
        mod_dir = self.registry.module_dir(BUILTIN_DOCK_MODULE_ID)
        live_dylib_sha = sha256_file(self.cfg.dylib_path)
        live_probe_sha = sha256_file(self.cfg.module_path)
        if mod_dir.is_dir() and (mod_dir / "module.json").is_file():
            try:
                inst_dylib = mod_dir / "libew_dock_zero_slot_arm64e.dylib"
                inst_probe = mod_dir / "DockZeroSlotProbe.js"
                if (
                    inst_dylib.is_file()
                    and inst_probe.is_file()
                    and sha256_file(inst_dylib) == live_dylib_sha
                    and sha256_file(inst_probe) == live_probe_sha
                ):
                    return {
                        "id": BUILTIN_DOCK_MODULE_ID,
                        "registered": True,
                        "updated": False,
                        "dylibSha256": live_dylib_sha,
                        "probeSha256": live_probe_sha,
                        "installedPath": str(mod_dir),
                    }
            except Exception:
                pass
        with tempfile.TemporaryDirectory(prefix="mf-builtin-dzs-") as td:
            stage = Path(td)
            shutil.copy2(mf_src, stage / "module.json")
            shutil.copy2(self.cfg.dylib_path, stage / "libew_dock_zero_slot_arm64e.dylib")
            shutil.copy2(self.cfg.module_path, stage / "DockZeroSlotProbe.js")
            installed = self.registry.install_module(stage, verify_codesign=verify_codesign, force=True)
            return {
                "id": BUILTIN_DOCK_MODULE_ID,
                "registered": True,
                "updated": True,
                "dylibSha256": installed["dylibSha256"],
                "probeSha256": installed.get("probeSha256"),
                "installedPath": installed["installedPath"],
            }

    @contextmanager
    def _dock_state_file(self):
        # state.json is atomically replaced. Lock the stable module directory,
        # not the replaceable inode, and never hold this lock across service calls.
        directory = self.registry.module_dir(BUILTIN_DOCK_MODULE_ID)
        if not directory.is_dir():
            yield None
            return
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield directory / "state.json"
        finally:
            os.close(fd)

    @staticmethod
    def _file_version(path):
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            # Do not prevent the requested service stop on a local state read failure.
            return exc
        return info.st_dev, info.st_ino, info.st_mtime_ns

    def _dock_state_version(self):
        return self._file_version(self.registry.module_dir(BUILTIN_DOCK_MODULE_ID) / "state.json")

    @staticmethod
    def _save_dock_disabled(path, state):
        state.update(enabled=False, state="disabled", activeHooks=0)
        state.pop("unloadPending", None)
        state.pop("unloadRequest", None)
        save_module_state(path, state)

    def _sync_builtin_dock_state(self, *, enabled, state_str, service_status=None):
        with self._dock_state_file() as state_path:
            if state_path is None:
                return
            st = load_module_state(state_path, BUILTIN_DOCK_MODULE_ID)
            if not enabled and st.get("unloadPending"):
                return
            st["enabled"] = bool(enabled)
            st["state"] = state_str
            st.pop("unloadPending", None)
            st.pop("unloadRequest", None)
            st["activeHooks"] = 1 if (enabled and state_str == "active") else 0
            if isinstance(service_status, dict):
                dm = service_status.get("daemon") or {}
                lc = service_status.get("launchctl") or {}
                po = service_status.get("policy") or {}
                st["metrics"] = {
                    "launchctlLoaded": bool(lc.get("loaded")),
                    "launchctlPid": lc.get("pid"),
                    "watchedDockPid": dm.get("watchedDockPid"),
                    "hiddenBundles": dm.get("hiddenBundles") or [],
                    "hideDebounceMs": dm.get("hideDebounceMs") if dm.get("hideDebounceMs") is not None else po.get("hide_debounce_ms"),
                    "restartReadmissionCount": dm.get("restartReadmissionCount", 0),
                    "observerRestartCount": dm.get("observerRestartCount", 0),
                }
            save_module_state(state_path, st)

    def enable(self, note=None, wait_ready=8.0):
        if self._uid() == 0:
            raise RuntimeError("Refusing to run ewctl enable as root; run as ordinary user (no sudo).")
        missing = []
        for label, path in (
            ("DockZeroSlotProbe.js", self.cfg.module_path),
            ("libew_dock_zero_slot_arm64e.dylib", self.cfg.dylib_path),
            ("space-observer", self.cfg.space_observer_path),
        ):
            if not path.is_file():
                missing.append(f"{label}: {path}")
        if missing:
            return {
                "schemaVersion": 1,
                "command": "enable",
                "enabled": False,
                "exitCode": 2,
                "reason": "missing_artifacts",
                "missing": missing,
                "remediation": "Run 'Scripts/ewctl install' first to build required binaries.",
            }

        pstore = ZeroSlotPolicyStore(self.cfg.policy_path)
        if not pstore.path.exists():
            pstore.update(mode="all_non_pinned", protect_defaults=True, hide_debounce_ms=DEFAULT_HIDE_DEBOUNCE_MS, reset=True)
        else:
            pst = pstore.status()
            if pst["corrupt"]:
                return {
                    "schemaVersion": 1,
                    "command": "enable",
                    "enabled": False,
                    "exitCode": 4,
                    "reason": "policy_store_corrupt",
                    "policy": pst,
                }

        reason_note = note or "ewctl enable"
        probe_sha = sha256_file(self.cfg.module_path)
        dylib_sha = sha256_file(self.cfg.dylib_path)
        store = AdmissionStore(self.cfg.store_path)
        gate1 = store.env_enable(note=reason_note)
        app_probe = store.approve_module(
            module_id=self.cfg.module_id,
            target_bundle_id=self.cfg.target_bundle_id,
            code_sha256=probe_sha,
            module_path=self.cfg.module_path,
            module_kind=DOCK_ZERO_SLOT,
            note=reason_note,
        )
        app_dylib = store.approve_module(
            module_id=self.cfg.dylib_module_id,
            target_bundle_id=self.cfg.target_bundle_id,
            code_sha256=dylib_sha,
            module_path=self.cfg.dylib_path,
            module_kind=DOCK_ZERO_SLOT,
            note=reason_note,
        )
        builtin_reg = self._sync_builtin_dock_module()
        app_builtin = None
        if builtin_reg is not None:
            app_builtin = self.registry.approve_module(BUILTIN_DOCK_MODULE_ID, note=reason_note)
        try:
            observer_session = self.observer_sessions.ensure()
        except (SessionError, IdentityError, OSError) as exc:
            return {
                "schemaVersion": 1, "command": "enable", "enabled": False, "exitCode": 3,
                "reason": "app_observer_not_ready", "error": str(exc),
                "details": getattr(exc, "details", {}),
                "gate1": {"env_opt_in": gate1["env_opt_in"]},
            }
        start_res = self.mgr.start(wait_ready=wait_ready, auto_install=True)
        ok = bool(start_res.get("started"))
        svc_after = None
        if ok:
            try:
                svc_after = self.observer_sessions.wait_ready(self.mgr, wait_ready)
                start_res["status"] = svc_after
            except (SessionError, IdentityError, OSError) as exc:
                ok = False
                start_res = dict(start_res, exitCode=3, observerError=str(exc))
        if builtin_reg is not None:
            self._sync_builtin_dock_state(
                enabled=ok,
                state_str="active" if ok else "not_ready",
                service_status=svc_after,
            )
        return {
            "schemaVersion": 1,
            "command": "enable",
            "enabledAtUTC": _utc_now(),
            "enabled": ok,
            "exitCode": int(start_res.get("exitCode", 1)),
            "target": self.cfg.target_bundle_id,
            "probeSha256": probe_sha,
            "dylibSha256": dylib_sha,
            "gate1": {"env_opt_in": gate1["env_opt_in"]},
            "approvals": {"probe": app_probe, "dylib": app_dylib, "builtinModule": app_builtin},
            "observerSession": observer_session,
            "service": start_res,
        }

    def _finish_dock_stop(self, result, flag, version, ok):
        if ok:
            try:
                if isinstance(version, OSError):
                    raise version
                with self._dock_state_file() as path:
                    if (self._dock_state_version() != version
                            or AdmissionStore(self.cfg.store_path).load_raw()["env_opt_in"]):
                        raise RuntimeError("Dock intent changed during stop")
                    if version is not None:
                        state = load_module_state(path, BUILTIN_DOCK_MODULE_ID)
                        # A service exit is not an acknowledgement from this Dock instance.
                        if state.get("unloadPending") or state.get("state") == "disable_requested":
                            result["unloadPending"] = True
                        elif state["enabled"] or state.get("activeHooks"):
                            state.update(enabled=False, state="disable_requested", unloadPending=True)
                            state.pop("unloadRequest", None)
                            save_module_state(path, state)
                            result["unloadPending"] = True
            except (OSError, RuntimeError) as exc:
                result["error"] = f"Dock stop not committed: {exc}"
                ok = False
        result[flag] = ok
        if not ok:
            result.pop(flag + "AtUTC", None)
            result["exitCode"] = result.get("exitCode") or 1
        return result

    def disable(self, note=None, wait_stop=10.0):
        version = self._dock_state_version()
        store = AdmissionStore(self.cfg.store_path)
        env_disabled = False
        env_err = None
        try:
            st = store.env_disable(note=note or "ewctl disable")
            env_err = st.get("error")
            env_disabled = st.get("env_opt_in") is False and not st.get("corrupt") and not env_err
        except (OSError, RuntimeError, ValueError) as exc:
            env_err = f"{type(exc).__name__}: {exc}"
        try:
            stop_res = self.mgr.stop(wait_stop=wait_stop)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            stop_res = {"stopped": False, "processExited": False, "exitCode": 1, "error": str(exc)}
            observer_stop = None
        else:
            try:
                observer_stop = self.observer_sessions.stop()
            except (RuntimeError, OSError, ValueError) as exc:
                observer_stop = {"stopped": False, "error": str(exc)}
        plist_preserved = self.cfg.plist_path.is_file()
        ok = (env_disabled and stop_succeeded(stop_res, plist_exists=plist_preserved) and isinstance(observer_stop, dict)
              and observer_stop.get("stopped") is True and not observer_stop.get("error")
              and _integer(observer_stop.get("exitCode", 0), 0))
        result = {
            "schemaVersion": 1,
            "command": "disable",
            "exitCode": 0 if ok else 1,
            "envOptInAfter": False if env_disabled else None,
            "envDisableError": env_err,
            "plistPreserved": plist_preserved,
            "plistPath": str(self.cfg.plist_path),
            "stop": stop_res,
            "observerSession": observer_stop,
        }
        self._finish_dock_stop(result, "disabled", version, ok)
        if result["disabled"]:
            result["disabledAtUTC"] = _utc_now()
        return result

    def status(self, include_modules=True):
        st = self.mgr.status()
        store = AdmissionStore(self.cfg.store_path)
        probe_dec = store.evaluate(self.cfg.module_id, self.cfg.target_bundle_id, module_path=self.cfg.module_path)
        dylib_dec = store.evaluate(self.cfg.dylib_module_id, self.cfg.target_bundle_id, module_path=self.cfg.dylib_path)
        st["command"] = "status"
        st["admission"]["probeAllowed"] = probe_dec.allowed
        st["admission"]["probeCode"] = probe_dec.code
        st["admission"]["dylibAllowed"] = dylib_dec.allowed
        st["admission"]["dylibCode"] = dylib_dec.code
        self._consume_dock_unload()
        revision_paths = [self.cfg.store_path, self.registry.modules_dir]
        if self.registry.modules_dir.is_dir():
            revision_paths.extend(path for path in sorted(self.registry.modules_dir.iterdir()) if path.is_dir() and not path.name.startswith('.'))
        revision = []
        for path in revision_paths:
            try:
                info = path.stat()
                revision.append(f'{path.name}:{info.st_mtime_ns}')
            except FileNotFoundError:
                revision.append(f'{path.name}:missing')
        st['modulesRevision'] = '|'.join(revision)
        if include_modules:
            mods = self._enriched_modules_list(svc_status=st)
            st["modules"] = {
                "count": len(mods),
                "activeIds": [m["id"] for m in mods if m.get("runtimeState") == "active"],
                "dockZeroSlot": next((m for m in mods if m["id"] == BUILTIN_DOCK_MODULE_ID), None),
            }
        st["exitCode"] = 4 if (st["admission"]["corrupt"] or st["policy"]["corrupt"]) else 0
        return st

    def rollback(self, wait_stop=10.0, skip_dock_health=False):
        version = self._dock_state_version()
        res = self.mgr.rollback(wait_stop=wait_stop, check_dock_health=not skip_dock_health)
        res["command"] = "rollback"
        stop = next((step.get("result") for step in res.get("steps", [])
                     if step.get("step") == "stop_daemon" and step.get("ok") is True), None)
        ok = (res.get("rolledBack") is True and _integer(res.get("exitCode"), 0)
              and res.get("envOptInAfter") is False and res.get("daemonExited") is True
              and res.get("plistRemoved") is True and stop_succeeded(stop))
        return self._finish_dock_stop(res, "rolledBack", version, ok)

    def uninstall(self, purge_state=False, wait_stop=10.0):
        version = self._dock_state_version()
        store = AdmissionStore(self.cfg.store_path)
        env_disabled = None
        env_error = None
        try:
            if store.path.exists():
                st = store.env_disable(note="ewctl uninstall")
                env_disabled = st.get("env_opt_in") is False and not st.get("corrupt") and not st.get("error")
                if not env_disabled:
                    env_error = st.get("error") or "Environment disable not confirmed"
        except (OSError, RuntimeError, ValueError) as exc:
            env_error = f"{type(exc).__name__}: {exc}"
            env_disabled = False
        res = self.mgr.uninstall(purge_state=purge_state, wait_stop=wait_stop, env_disable_error=env_error)
        res["command"] = "uninstall"
        res["envDisabled"] = env_disabled
        ok = (env_disabled is not False and res.get("uninstalled") is True
              and _integer(res.get("exitCode"), 0) and res.get("plistRemoved") is True
              and stop_succeeded(res.get("stop"), plist_exists=res.get("plistExisted")))
        return self._finish_dock_stop(res, "uninstalled", version, ok)

    def policy(
        self,
        action=None,
        mode=None,
        protect_defaults=None,
        hide_debounce_ms=None,
        add_exclude=None,
        remove_exclude=None,
        add_include=None,
        remove_include=None,
        reset=False,
    ):
        pstore = ZeroSlotPolicyStore(self.cfg.policy_path)
        mutating = any([
            action == "set",
            mode is not None,
            protect_defaults is not None,
            hide_debounce_ms is not None,
            bool(add_exclude),
            bool(remove_exclude),
            bool(add_include),
            bool(remove_include),
            bool(reset),
        ])
        if mutating:
            st = pstore.update(
                mode=mode,
                protect_defaults=protect_defaults,
                hide_debounce_ms=hide_debounce_ms,
                add_exclude=add_exclude,
                remove_exclude=remove_exclude,
                add_include=add_include,
                remove_include=remove_include,
                reset=reset,
            )
            st["command"] = "policy"
            st["action"] = "set"
            st["exitCode"] = 0
            return st
        st = pstore.status()
        st["command"] = "policy"
        st["action"] = "show"
        st["exitCode"] = 4 if st["corrupt"] else 0
        return st

    def new_module(
        self,
        module_id,
        output_dir,
        lang="c",
        target_bundle_id=DEFAULT_MODULE_TARGET,
        name=None,
        conflict_policy="allow_coexist",
        capabilities=None,
        force=False,
    ):
        sdk_inc = self.cfg.repo_root / "SDK" / "include"
        res = scaffold_module(
            module_id,
            output_dir,
            lang=lang,
            target_bundle_id=target_bundle_id,
            name=name,
            conflict_policy=conflict_policy,
            capabilities=capabilities,
            sdk_include_path=sdk_inc if sdk_inc.is_dir() else None,
            force=force,
        )
        return {
            "schemaVersion": 1,
            "command": "new-module",
            "createdAtUTC": _utc_now(),
            "exitCode": 0,
            **res,
        }

    def build_module(self, module_dir, sdk_include=None):
        res = build_module_dir(
            module_dir,
            sdk_include=sdk_include,
            repo_root=self.cfg.repo_root,
            run_cmd_fn=self._run,
            platform_name=self._platform,
        )
        return {
            "schemaVersion": 1,
            "command": "build-module",
            "builtAtUTC": _utc_now(),
            **res,
        }

    def install_module(self, module_dir, force=False, verify_codesign=None):
        if self._uid() == 0:
            raise RuntimeError("Refusing to run ewctl install-module as root; run as ordinary user (no sudo).")
        res = self.registry.install_module(module_dir, verify_codesign=verify_codesign, force=force)
        return {
            "schemaVersion": 1,
            "command": "install-module",
            "installedAtUTC": _utc_now(),
            "installed": True,
            "exitCode": 0,
            **res,
        }

    def stage_module(self, module_id, target_bundle_id, expected_sha256):
        if self._uid() == 0:
            raise ValidationError("Use the ordinary logged-in user for target preparation")
        return {"schemaVersion": 1, "command": "stage-module", "exitCode": 0,
                **self.registry.stage_module(module_id, target_bundle_id, expected_sha256)}

    def start_manual_session(self, module_id, target_bundle_id, pid, expected_sha256):
        from .manual_sdk import start_manual_session
        return {"schemaVersion": 1, "command": "start-manual-session",
                **start_manual_session(self.registry, self.cfg.repo_root, module_id, target_bundle_id,
                                       pid, expected_sha256, python_executable=self.cfg.python_executable)}

    def approve_module(self, module_id, target_bundle_id=None, note=None, expected_sha256=None):
        res = self.registry.approve_module(module_id, target_bundle_id=target_bundle_id, note=note,
                                           expected_sha256=expected_sha256)
        return {
            "schemaVersion": 1,
            "command": "approve",
            "approvedAtUTC": _utc_now(),
            "exitCode": 0,
            **res,
        }

    def _dock_snapshot(self):
        try:
            snapshot = read_json_file(self.cfg.status_path)
        except IPCCorruptionError:
            return None
        if not snapshot or self.cfg.target_bundle_id != DOCK_BUNDLE_ID:
            return None
        host = snapshot.get("host")
        writer = snapshot.get("writerIdentity")
        if (snapshot.get("moduleId") == self.cfg.module_id and snapshot.get("target") == DOCK_BUNDLE_ID
                and snapshot.get("moduleKind") == DOCK_ZERO_SLOT and _fresh_dock_snapshot(snapshot.get("updatedAtUTC"))
                and _dock_identity(host) and _dock_identity(writer) and host["uid"] == writer["uid"] == self._uid()
                and host.get("targetBundleId") == host.get("signingIdentifier") == DOCK_BUNDLE_ID
                and host.get("cdhash") and _integer(snapshot.get("watchedDockPid"), host["pid"])):
            return snapshot

    def _dock_unload_request(self, ledger):
        # Capture the live instance and append boundary BEFORE either binding
        # is revoked: the daemon can finish while the second write is in flight.
        before = self._dock_snapshot()
        if not before or before.get("loaded") is not True or before.get("admitted") is not True:
            return None
        try:
            session = before["activeSession"]
            probe, dylib = (ledger["approvals"][approval_key(mid, DOCK_BUNDLE_ID)]
                            for mid in (self.cfg.module_id, self.cfg.dylib_module_id))
            if (probe["status"] != "approved" or dylib["status"] != "approved"
                    or session["moduleId"] != self.cfg.module_id or session["moduleKind"] != DOCK_ZERO_SLOT
                    or session["host"] != before["host"] or session["codeSha256"] != probe["code_sha256"]
                    or session["dylibSha256"] != dylib["code_sha256"]):
                return None
            counters = before["counters"]
            info = self.cfg.events_path.stat()
            return {"moduleId": self.cfg.module_id, "dylibModuleId": self.cfg.dylib_module_id,
                    "host": before["host"], "writerIdentity": before["writerIdentity"],
                    "cycle": counters["reconcileCycles"], "unloadAttempts": counters["unloadAttempts"],
                    "unloadSuccesses": counters["unloadSuccesses"], "eventsDevice": info.st_dev,
                    "eventsInode": info.st_ino, "eventsOffset": info.st_size}
        except (OSError, KeyError, TypeError):
            return None

    def _dock_unload_confirmed(self, state):
        request = state.get("unloadRequest")
        if not isinstance(request, dict) or request.get("moduleId") != self.cfg.module_id:
            return False
        requested = _dock_time(request.get("requestedAtUTC"))
        if not requested:
            return False
        after = self._dock_snapshot()
        if not after:
            return False
        try:
            decision = after["lastDecision"]
            counters = after["counters"]
            if (after["writerIdentity"] != request["writerIdentity"] or after["host"] != request["host"]
                    or after["loaded"] is not False or after["activeSession"] is not None or after["admitted"] is not False
                    or after.get("nativeStatus") is not None or decision["allowed"] is not False
                    or decision["code"] != "module_revoked" or decision["moduleId"] != self.cfg.module_id
                    or decision["targetBundleId"] != DOCK_BUNDLE_ID or decision["storePath"] != str(self.cfg.store_path)
                    or decision["actualSha256"] != state["probeSha256"] or type(counters["reconcileCycles"]) is not int
                    or not all(type(request[k]) is int and request[k] >= 0
                               for k in ("cycle", "unloadAttempts", "unloadSuccesses", "eventsOffset"))
                    or not all(_integer(counters[k], request[k] + 1) for k in ("unloadAttempts", "unloadSuccesses"))):
                return False
            # Only the current snapshot expires. The request and completed event
            # are historical records ordered by the log cursor and daemon cycles.
            updated = _dock_time(after["updatedAtUTC"])
            last_cycle = None
            with self.cfg.events_path.open("rb") as events:
                info = os.fstat(events.fileno())
                if (info.st_dev, info.st_ino) != (request["eventsDevice"], request["eventsInode"]):
                    return False
                events.seek(request["eventsOffset"])
                for line in events:
                    if not line.endswith(b"\n"):
                        return False
                    event = json.loads(line)
                    if event["moduleId"] != self.cfg.module_id:
                        continue
                    cycle = event["cycle"]
                    observed = _dock_time(event["timestampUTC"])
                    if (event["decisionCode"] != "module_revoked" or event["target"] != DOCK_BUNDLE_ID
                            or event["host"] != request["host"] or not observed or not requested <= observed <= updated
                            or type(cycle) is not int or not request["cycle"] < cycle <= counters["reconcileCycles"]):
                        return False
                    if last_cycle is None:
                        if (event["event"] != "session_unloaded" or not _clean_dock_unload(event["details"])
                                or after["lastAction"] != ("unloaded_denied" if cycle == counters["reconcileCycles"] else "denied")
                                or _already_logged(events, request["eventsOffset"], event)):
                            return False
                    elif event["event"] != "admission_denied" or cycle != last_cycle + 1:
                        return False
                    last_cycle = cycle
            return last_cycle == counters["reconcileCycles"]
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return False

    def _dock_approvals_unchanged(self, state):
        request = state["unloadRequest"]
        try:
            ledger = AdmissionStore(self.cfg.store_path).load_raw()
            if not ledger["env_opt_in"] or request["dylibModuleId"] != self.cfg.dylib_module_id:
                return False
            for mid, digest, at in ((self.cfg.module_id, "probeSha256", "requestedAtUTC"),
                                    (self.cfg.dylib_module_id, "dylibSha256", "dylibRevokedAtUTC")):
                entry = ledger["approvals"][approval_key(mid, DOCK_BUNDLE_ID)]
                if (entry["status"] != "revoked" or entry["code_sha256"] != state[digest]
                        or entry["revoked_at"] != request[at] or not _dock_time(request[at])):
                    return False
            if "builtinRevokedAtUTC" in request:
                builtin = ledger["approvals"][approval_key(BUILTIN_DOCK_MODULE_ID, DOCK_BUNDLE_ID)]
                if builtin["status"] != "revoked" or builtin["revoked_at"] != request["builtinRevokedAtUTC"]:
                    return False
            return True
        except (KeyError, TypeError, StoreCorruptionError):
            return False

    def _consume_dock_unload(self):
        path = self.registry.module_dir(BUILTIN_DOCK_MODULE_ID) / "state.json"
        if not path.is_file():
            return
        version = self._dock_state_version()
        state = load_module_state(path, BUILTIN_DOCK_MODULE_ID)
        if state["enabled"] or state.get("unloadPending") is not True or state.get("state") != "disable_requested":
            return
        admission = self._file_version(self.cfg.store_path)
        if not self._dock_unload_confirmed(state):
            return
        try:
            with self._dock_state_file() as current:
                # Serialize with other Dock intents and revalidate both atomic
                # files after parsing the event stream, not just the old snapshot.
                if (current and load_module_state(current, BUILTIN_DOCK_MODULE_ID) == state
                        and self._dock_approvals_unchanged(state) and self._dock_state_version() == version
                        and self._file_version(self.cfg.store_path) == admission):
                    self._save_dock_disabled(current, state)
        except OSError as exc:
            raise RuntimeError(f"Could not persist confirmed Dock unload: {exc}") from exc

    def _request_dock_off(self, note, *, revoke=False):
        if self.cfg.target_bundle_id != DOCK_BUNDLE_ID:
            raise ValidationError("Dock Zero-Slot requires the Dock target")
        store = AdmissionStore(self.cfg.store_path)
        res = {}
        try:
            with self._dock_state_file() as path:
                ledger = store.load_raw()
                request = self._dock_unload_request(ledger) if path and ledger["env_opt_in"] else None
                revoked = {}
                complete = False
                try:
                    for mid in (self.cfg.module_id, self.cfg.dylib_module_id):
                        entry = ledger["approvals"].get(approval_key(mid, DOCK_BUNDLE_ID))
                        if entry and entry["status"] == "approved":
                            result = store.revoke_module(mid, target_bundle_id=DOCK_BUNDLE_ID, note=note)
                            if not result["revokedCount"]:
                                raise RuntimeError(f"Failed to revoke Dock admission for {mid}")
                            revoked[mid] = result["revoked"][0]
                    if revoke:
                        # Generic registry revocation writes disabled and zero hooks before confirmation.
                        res = store.revoke_module(BUILTIN_DOCK_MODULE_ID, target_bundle_id=DOCK_BUNDLE_ID, note=note)
                        res.update(id=BUILTIN_DOCK_MODULE_ID, disabledAfterRevoke=False, ipcResponse=None)
                    complete = True
                finally:
                    if path and (revoked or complete):
                        state = load_module_state(path, BUILTIN_DOCK_MODULE_ID)
                        if revoked or state["enabled"] or state.get("unloadPending") is not True or state.get("state") != "disable_requested":
                            state.update(enabled=False, state="disable_requested", unloadPending=True)
                            state.pop("unloadRequest", None)
                            if request and complete and len(revoked) == 2:
                                request["requestedAtUTC"] = revoked[self.cfg.module_id]["revoked_at"]
                                request["dylibRevokedAtUTC"] = revoked[self.cfg.dylib_module_id]["revoked_at"]
                                if res.get("revoked"):
                                    request["builtinRevokedAtUTC"] = res["revoked"][0]["revoked_at"]
                                state["unloadRequest"] = request
                            save_module_state(path, state)
        except OSError as exc:
            raise RuntimeError(f"Could not disable Dock Zero-Slot: {exc}") from exc
        return {**res, "enabled": False, "state": "disable_requested", "unloadPending": True,
                "deliveredVia": "admission", "serviceStopped": False}

    def revoke_module(self, module_id, target_bundle_id=None, note=None):
        if module_id == BUILTIN_DOCK_MODULE_ID:
            if target_bundle_id not in (None, DOCK_BUNDLE_ID):
                raise ValidationError(f"Dock Zero-Slot does not target {target_bundle_id!r}")
            res = self._request_dock_off(note or "revoke builtin dock-zero-slot", revoke=True)
        else:
            res = self.registry.revoke_module(module_id, target_bundle_id=target_bundle_id, note=note)
        return {
            "schemaVersion": 1,
            "command": "revoke",
            "revokedAtUTC": _utc_now(),
            "exitCode": 0 if res["revokedCount"] > 0 else 1,
            "serviceStopped": None,
            **res,
        }

    def _build_dock_runtime_details(self, svc_status, base_rt):
        lc = (svc_status or {}).get("launchctl") or {}
        dm = (svc_status or {}).get("daemon") or {}
        po = (svc_status or {}).get("policy") or {}
        ad = (svc_status or {}).get("admission") or {}
        native = dm.get("nativeStatus") or {}
        age = dm.get("nativeStatusAgeMs")
        native_confirmed = (native.get("state") == "enabled" and type(dm.get("watchedDockPid")) is int
                            and dm["watchedDockPid"] > 0 and _integer(dm.get("nativeStatusPid"), dm["watchedDockPid"])
                            and _integer(native.get("activeHooks"), 1)
                            and type(age) in (int, float) and 0 <= age <= NATIVE_STATUS_MAX_AGE_MS and not dm.get("nativeStatusError"))
        rt = dict(base_rt or {})
        pending = rt.get("unloadPending") is True
        is_active = bool(not pending and rt.get("enabled") and lc.get("loaded") and ad.get("env_opt_in")
                         and dm.get("windowStreamReady") is True and native_confirmed)
        if pending:
            reason = ("Awaiting a matching terminal Dock unload receipt" if rt.get("unloadRequest") else
                      "Dock unload unconfirmed: missing request or instance evidence")
            rt.update(enabled=False, state="disable_requested", reason=reason)
        else:
            rt["state"] = "active" if is_active else ("enabled" if rt.get("enabled") else "disabled")
            rt["enabled"] = is_active or bool(rt.get("enabled"))
        rt["activeHooks"] = int(native.get("activeHooks", 0)) if native_confirmed and (pending or rt.get("enabled")) else 0
        rt["launchctlLoaded"] = bool(lc.get("loaded"))
        rt["launchctlPid"] = lc.get("pid")
        rt["launchctlState"] = lc.get("state")
        rt["daemonLoaded"] = bool(dm.get("loaded"))
        rt["watchedDockPid"] = dm.get("watchedDockPid")
        rt["hiddenBundles"] = list(dm.get("hiddenBundles") or [])
        rt["hideDebounceMs"] = dm.get("hideDebounceMs") if dm.get("hideDebounceMs") is not None else po.get("hide_debounce_ms")
        rt["restartReadmissionCount"] = dm.get("restartReadmissionCount", 0)
        rt["observerRestartCount"] = dm.get("observerRestartCount", 0)
        rt["daemonRssKb"] = dm.get("daemonRssKb")
        rt["metrics"] = {
            "watchedDockPid": dm.get("watchedDockPid"), "hiddenBundles": list(dm.get("hiddenBundles") or []),
            "hideDebounceMs": rt["hideDebounceMs"], "restartReadmissionCount": rt["restartReadmissionCount"],
            "observerRestartCount": rt["observerRestartCount"], "launchctlPid": lc.get("pid"),
            "launchctlLoaded": bool(lc.get("loaded")),
            "nativeStatus": native, "nativeStatusPid": dm.get("nativeStatusPid"),
            "nativeStatusObservedUTC": dm.get("nativeStatusObservedUTC"),
            "nativeStatusAgeMs": age, "nativeStatusError": dm.get("nativeStatusError"),
            "windowStreamReady": dm.get("windowStreamReady") is True,
            "observer": dict(dm.get("observer") or {}),
        }
        rt["runtimeSource"] = "daemon_status"
        return rt, is_active

    def _current_dock_host(self, dm):
        host = dm.get("host")
        watch = dm.get("watchIdentity")
        observer = dm.get("observer") or {}
        if not (_dock_identity(host) and _dock_identity(watch) and host["uid"] == watch["uid"] == self._uid()
                and host.get("targetBundleId") == host.get("signingIdentifier") == DOCK_BUNDLE_ID
                and host.get("cdhash") and host["pid"] == dm["watchedDockPid"]
                and host["pid"] not in (watch["pid"], observer["pid"], observer["ownerAppPid"], observer["brokerPid"])):
            return None
        # A fresh snapshot can still outlive the Dock process that produced it.
        try:
            live = process_identity(host["pid"])
        except IdentityError:
            return None
        return host if same_identity(host, live) else None

    @staticmethod
    def _module_runtime_state(module):
        state = module.get("runtimeState")
        return state if isinstance(state, dict) else {"state": str(state or "installed")}

    def _project_dock_module(self, module, base, svc_status):
        rt, active = self._build_dock_runtime_details(svc_status, base)
        dm = (svc_status or {}).get("daemon") or {}
        native = dm.get("nativeStatus") or {}
        observer = dm.get("observer") or {}
        instances = []
        if (active and module.get("enabled") is True and module.get("approved") is True
                and DOCK_BUNDLE_ID in module["approvedTargets"]
                and not dm.get("lastError") and not observer.get("lastError") and not native.get("lastError")
                and not base.get("lastError") and not base.get("faultCount") and base.get("state") != "error"
                and _integer(native.get("faultCount"), 0) and window_stream_ready(dm, dm.get("watchIdentity"))):
            host = self._current_dock_host(dm)
            if host:
                instances.append({
                    "bundleId": host["targetBundleId"], "pid": host["pid"], "processStart": host["startTime"],
                    "approved": True, "state": "active", "activeHooks": native["activeHooks"],
                    "configVersion": native.get("configVersion") if type(native.get("configVersion")) is int else None,
                    "lastError": None,
                })
                rt.pop("reason", None)
        if active and not instances:
            rt["state"] = "enabled" if module["enabled"] else "disabled"
        rt.update(instances=instances, ipcConnected=bool(instances))
        module["instances"] = instances
        return rt

    def _apply_daemon_registry_module_status(self, module_id, base_rt, svc_status):
        rt = dict(base_rt or {})
        if module_id == BUILTIN_DOCK_MODULE_ID or not isinstance(svc_status, dict):
            return rt
        if rt.get("ipcConnected") is True and rt.get("runtimeSource") != "resident_daemon":
            return rt
        lc = svc_status.get("launchctl") or {}
        dm = svc_status.get("daemon") or {}
        reg_mods = dm.get("registryModules") or {}
        entry = reg_mods.get(module_id)
        if not (lc.get("loaded") and isinstance(entry, dict)):
            return rt
        instances = list(entry.get("instances") or [])
        rt.update(
            ipcConnected=True,
            runtimeSource="resident_daemon",
            state=str(entry.get("state") or rt.get("state") or "waiting_for_host"),
            activeHooks=int(entry.get("activeHooks", 0)),
            faultCount=int(entry.get("faultCount", 0)),
            configVersion=entry.get("configVersion", rt.get("configVersion", 1)),
            metrics=dict(entry.get("metrics") or {}),
            instances=instances,
            lastError=entry.get("lastError"),
        )
        if entry.get("lastError"):
            rt["reason"] = entry["lastError"]
        else:
            rt.pop("reason", None)
        if entry.get("hostPid") is not None:
            rt["hostPid"] = entry["hostPid"]
        if entry.get("targetBundleId") is not None:
            rt["targetBundleId"] = entry["targetBundleId"]
        return rt

    def _enriched_modules_list(self, svc_status=None):
        raw_modules = self.registry.list_modules()
        if not raw_modules:
            return []
        st = svc_status
        if st is None:
            try:
                st = self.mgr.status()
            except OSError:
                st = None
        enriched = []
        for item in raw_modules:
            m = dict(item)
            rt_dict = self._module_runtime_state(m)
            if m["id"] == BUILTIN_DOCK_MODULE_ID:
                rt_dict = self._project_dock_module(m, rt_dict, st)
            elif st is not None:
                rt_dict = self._apply_daemon_registry_module_status(m["id"], rt_dict, st)
                m["instances"] = list(rt_dict.get("instances") or [])
            m["runtimeDetails"] = rt_dict
            m["runtimeState"] = str(rt_dict.get("state") or "installed")
            enriched.append(m)
        return enriched
    def list_modules(self):
        self._consume_dock_unload()
        modules = self._enriched_modules_list()
        return {
            "schemaVersion": 1,
            "command": "list-modules",
            "modulesDir": str(self.registry.modules_dir),
            "count": len(modules),
            "modules": modules,
            "exitCode": 0,
        }

    def toggle_module(self, module_id, enabled):
        if module_id == BUILTIN_DOCK_MODULE_ID:
            want = bool(enabled)
            if want:
                st_before = self.registry.module_status(module_id)
                if not st_before.get("approved"):
                    raise ValidationError(
                        f"Module {module_id!r} is not approved for its current disk SHA-256 ({st_before.get('dylibSha256')}); "
                        f"run 'macfoundry approve {module_id}' first"
                    )
                en_res = self.enable(note=f"toggle-module {module_id} --on")
                ok = bool(en_res.get("enabled"))
                pending = (st_before.get("runtimeState") or {}).get("unloadPending")
                return {
                    "schemaVersion": 1,
                    "command": "toggle-module",
                    "updatedAtUTC": _utc_now(),
                    "id": module_id,
                    "enabled": ok,
                    "state": "active" if ok else ("disable_requested" if pending else "not_ready"),
                    "deliveredVia": "launchagent",
                    "service": en_res,
                    "exitCode": 0 if ok else int(en_res.get("exitCode", 1)),
                }
            return {
                "schemaVersion": 1,
                "command": "toggle-module",
                "updatedAtUTC": _utc_now(),
                "id": module_id,
                "exitCode": 0,
                **self._request_dock_off(f"toggle-module {module_id} --off"),
            }
        res = self.registry.toggle_module(module_id, enabled=enabled)
        return {
            "schemaVersion": 1,
            "command": "toggle-module",
            "updatedAtUTC": _utc_now(),
            "exitCode": 0,
            **res,
        }

    def module_config(self, module_id, set_json=None, replace=False):
        parsed = None
        if set_json is not None:
            try:
                parsed = json.loads(set_json)
            except json.JSONDecodeError as exc:
                raise ValidationError(f"Invalid --set-json payload: {exc}") from exc
        res = self.registry.module_config(module_id, set_config=parsed, replace=replace)
        return {
            "schemaVersion": 1,
            "command": "module-config",
            "exitCode": 0,
            **res,
        }

    def module_status(self, module_id):
        if module_id == BUILTIN_DOCK_MODULE_ID:
            self._consume_dock_unload()
        res = self.registry.module_status(module_id)
        if module_id == BUILTIN_DOCK_MODULE_ID:
            try:
                svc_st = self.mgr.status()
            except OSError:
                svc_st = None
            res["runtimeState"] = self._project_dock_module(res, self._module_runtime_state(res), svc_st)
        else:
            try:
                svc_st = self.mgr.status()
            except OSError:
                svc_st = None
            if svc_st is not None:
                rt_dict = self._apply_daemon_registry_module_status(module_id, res.get("runtimeState"), svc_st)
                res["runtimeState"] = rt_dict
                res["instances"] = list(rt_dict.get("instances") or [])
        return {
            "schemaVersion": 1,
            "command": "module-status",
            "checkedAtUTC": _utc_now(),
            "exitCode": 0,
            **res,
        }
    def uninstall_module(self, module_id):
        if module_id == BUILTIN_DOCK_MODULE_ID:
            self._consume_dock_unload()
            directory = self.registry.module_dir(module_id)
            if directory.is_dir() and not self.registry._disabled_and_unloaded_for_install(directory, module_id):
                raise ValidationError("Dock unload is not confirmed; keeping the installed module and its state")
        res = self.registry.uninstall_module(module_id)
        return {
            "schemaVersion": 1,
            "command": "uninstall-module",
            "uninstalledAtUTC": _utc_now(),
            "exitCode": 0,
            **res,
        }

    def _default_finder_modules_root(self):
        candidate = self.registry.modules_dir
        if Path(candidate).name.lower() == "modules":
            return _normalize_finder_modules_root(candidate)
        return _normalize_finder_modules_root(Path.home() / ".local" / "share" / "MacFoundry" / "modules")

    def _notify_finder_sync(self, command_obj):
        if self._post_notification is not None:
            return bool(self._post_notification(FINDER_SYNC_CONFIG_NOTIFICATION, command_obj))
        return _post_distributed_notification(
            FINDER_SYNC_CONFIG_NOTIFICATION, command_obj, platform_name=self._platform
        )

    def finder_sync(self, action="status", root=None):
        allowed = ("status", "enable", "disable", "set-root", "default-root", "stop-marking", "refresh")
        if action not in allowed:
            raise ValidationError(f"Unsupported finder-sync action {action!r}; expected one of {allowed}")
        default_root = self._default_finder_modules_root()
        notif_obj = None
        notif_sent = False

        if action == "enable":
            if root is not None:
                norm_root = _normalize_finder_modules_root(root)
                _write_finder_sync_prefs(self._finder_sync_plist_path, disable_monitoring=False, root_path=norm_root)
                notif_obj = f"set:{norm_root}"
            else:
                existing = _read_finder_sync_prefs(self._finder_sync_plist_path)
                keep_root = existing.get("modulesDirectoryPath")
                _write_finder_sync_prefs(self._finder_sync_plist_path, disable_monitoring=False, root_path=keep_root)
                notif_obj = f"set:{keep_root}" if keep_root else "default"
            rc, out, err = self._run(["/usr/bin/pluginkit", "-e", "use", "-i", FINDER_SYNC_BUNDLE_ID], timeout=15.0)
            if rc != 0:
                raise RuntimeError(f"pluginkit enable failed (rc={rc}): {(err or out).strip()}")
            notif_sent = self._notify_finder_sync(notif_obj)
        elif action == "disable":
            _write_finder_sync_prefs(self._finder_sync_plist_path, disable_monitoring=True, root_path=None)
            notif_obj = "stop"
            notif_sent = self._notify_finder_sync(notif_obj)
            rc, out, err = self._run(["/usr/bin/pluginkit", "-e", "ignore", "-i", FINDER_SYNC_BUNDLE_ID], timeout=15.0)
            if rc != 0:
                raise RuntimeError(f"pluginkit disable failed (rc={rc}): {(err or out).strip()}")
        elif action == "set-root":
            if root is None:
                raise ValidationError("finder-sync set-root requires --root <path/to/modules>")
            norm_root = _normalize_finder_modules_root(root)
            _write_finder_sync_prefs(self._finder_sync_plist_path, disable_monitoring=False, root_path=norm_root)
            notif_obj = f"set:{norm_root}"
            notif_sent = self._notify_finder_sync(notif_obj)
        elif action == "default-root":
            _write_finder_sync_prefs(self._finder_sync_plist_path, disable_monitoring=False, root_path=None)
            notif_obj = "default"
            notif_sent = self._notify_finder_sync(notif_obj)
        elif action == "stop-marking":
            _write_finder_sync_prefs(self._finder_sync_plist_path, disable_monitoring=True, root_path=None)
            notif_obj = "stop"
            notif_sent = self._notify_finder_sync(notif_obj)
        elif action == "refresh":
            notif_obj = "refresh"
            notif_sent = self._notify_finder_sync(notif_obj)

        pk_rc, pk_out, pk_err = self._run(
            ["/usr/bin/pluginkit", "-m", "-A", "-D", "-v", "-i", FINDER_SYNC_BUNDLE_ID], timeout=15.0
        )
        entries = _parse_pluginkit_entries(pk_out) if pk_rc == 0 else []
        pg_rc, pg_out, _ = self._run(["/usr/bin/pgrep", "-f", FINDER_SYNC_EXECUTABLE], timeout=10.0)
        pids = []
        if pg_rc == 0:
            for token in (pg_out or "").split():
                if token.isdigit():
                    pids.append(int(token))
        prefs = _read_finder_sync_prefs(self._finder_sync_plist_path)
        effective_root = None if prefs["monitoringDisabled"] else (prefs["modulesDirectoryPath"] or default_root)
        return {
            "schemaVersion": 1,
            "command": "finder-sync",
            "action": action,
            "bundleId": FINDER_SYNC_BUNDLE_ID,
            "checkedAtUTC": _utc_now(),
            "registered": bool(entries),
            "enabled": any(e["election"] == "use" for e in entries),
            "entries": entries,
            "pluginkitExitCode": pk_rc,
            "pluginkitError": pk_err.strip() if pk_rc != 0 else "",
            "runningPids": pids,
            "runningExtensionInstances": len(pids),
            "monitoringDisabled": prefs["monitoringDisabled"],
            "configuredRoot": prefs["modulesDirectoryPath"],
            "effectiveRoot": effective_root,
            "plistPath": str(self._finder_sync_plist_path),
            "notificationSent": notif_sent,
            "notificationObject": notif_obj,
            "exitCode": 0,
        }


def format_human(payload):
    cmd = payload.get("command")
    lines = []
    if cmd == "doctor":
        lines.append(f"MacFoundry Doctor — ready={payload['ready']} (env={payload['environmentReady']})")
        for c in payload.get("checks", []):
            tag = "[OK]  " if c["ok"] else "[FAIL]"
            lines.append(f"  {tag} {c['name']}: {c['summary']}")
        if payload.get("remediation"):
            lines.append("Remediation:")
            for item in payload["remediation"]:
                lines.append(f"  - {item['check']}: {item['fix']}")
        return "\n".join(lines)
    if cmd == "status":
        lc = payload.get("launchctl") or {}
        dm = payload.get("daemon") or {}
        ad = payload.get("admission") or {}
        po = payload.get("policy") or {}
        lines.append(f"MacFoundry Status ({payload.get('label')} @ {payload.get('domain')})")
        lines.append(f"  LaunchAgent: loaded={lc.get('loaded')} state={lc.get('state')} pid={lc.get('pid')} plistExists={payload.get('plistExists')}")
        lines.append(
            f"  Daemon:      loaded={dm.get('loaded')} dockPid={dm.get('watchedDockPid')} "
            f"hidden={dm.get('hiddenBundles')} debounceMs={dm.get('hideDebounceMs')}"
        )
        lines.append(
            f"  Resilience:  dockReadmissions={dm.get('restartReadmissionCount')} "
            f"observerRestarts={dm.get('observerRestartCount')} rssKb={dm.get('daemonRssKb')}"
        )
        lines.append(
            f"  Admission:   gate1(env_opt_in)={ad.get('env_opt_in')} "
            f"probe={ad.get('probeCode')} dylib={ad.get('dylibCode')} approvals={ad.get('approvalCount')}"
        )
        lines.append(
            f"  Policy:      mode={po.get('mode')} protect_defaults={po.get('protect_defaults')} "
            f"hide_debounce_ms={po.get('hide_debounce_ms')} excludes={po.get('excludeCount')} includes={po.get('includeCount')}"
        )
        return "\n".join(lines)
    if cmd == "install":
        lines.append(f"MacFoundry Install — installed={payload.get('installed')} (injected={payload.get('injected')})")
        la = payload.get("launchAgent") or {}
        po = payload.get("policy") or {}
        lines.append(f"  LaunchAgent plist: {la.get('plistPath')} (plutil exit={la.get('plutilLintExitCode')})")
        lines.append(
            f"  Policy: mode={po.get('mode')} protect_defaults={po.get('protect_defaults')} "
            f"({payload.get('protectedDefaultsCount')} protected) hide_debounce_ms={po.get('hide_debounce_ms')}ms"
        )
        if payload.get("nextStep"):
            lines.append(f"  Next: {payload['nextStep']}")
        return "\n".join(lines)
    if cmd == "enable":
        lines.append(f"MacFoundry Enable — enabled={payload.get('enabled')} target={payload.get('target')}")
        if payload.get("probeSha256"):
            lines.append(f"  Probe SHA-256: {payload['probeSha256']}")
            lines.append(f"  Dylib SHA-256: {payload['dylibSha256']}")
        if payload.get("remediation"):
            lines.append(f"  Fix: {payload['remediation']}")
        return "\n".join(lines)
    if cmd == "disable":
        lines.append(
            f"MacFoundry Disable — disabled={payload.get('disabled')} "
            f"env_opt_in={payload.get('envOptInAfter')} plistPreserved={payload.get('plistPreserved')}"
        )
        return "\n".join(lines)
    if cmd == "rollback":
        lines.append(
            f"MacFoundry Rollback — rolledBack={payload.get('rolledBack')} "
            f"plistRemoved={payload.get('plistRemoved')} dockPid={payload.get('dockPid')}"
        )
        return "\n".join(lines)
    if cmd == "uninstall":
        lines.append(
            f"MacFoundry Uninstall — uninstalled={payload.get('uninstalled')} "
            f"plistRemoved={payload.get('plistRemoved')} purged={len(payload.get('purgedRuntimeFiles') or [])}"
        )
        return "\n".join(lines)
    if cmd == "policy":
        lines.append(
            f"MacFoundry Policy ({payload.get('action')}) — mode={payload.get('mode')} "
            f"protect_defaults={payload.get('protect_defaults')} hide_debounce_ms={payload.get('hide_debounce_ms')}ms"
        )
        lines.append(f"  User excludes: {payload.get('exclude_bundles')}")
        lines.append(f"  User includes: {payload.get('include_bundles')}")
        lines.append(f"  Effective excludes ({len(payload.get('effective_exclude_bundles') or [])}): {payload.get('effective_exclude_bundles')}")
        return "\n".join(lines)
    if cmd == "new-module":
        lines.append(
            f"MacFoundry New Module — id={payload.get('id')} lang={payload.get('lang')} "
            f"target={payload.get('target')} dir={payload.get('moduleDir')}"
        )
        for f in payload.get("files") or []:
            lines.append(f"  + {f}")
        return "\n".join(lines)
    if cmd == "build-module":
        lines.append(
            f"MacFoundry Build Module — id={payload.get('id')} built={payload.get('built')} "
            f"sha256={payload.get('dylibSha256')}"
        )
        if payload.get("dylibPath"):
            lines.append(f"  Dylib: {payload['dylibPath']} (codesign={payload.get('codesignVerified')})")
        if payload.get("reason"):
            lines.append(f"  Reason: {payload['reason']}")
        return "\n".join(lines)
    if cmd == "install-module":
        lines.append(
            f"MacFoundry Install Module — id={payload.get('id')} installed={payload.get('installed')} "
            f"approved={payload.get('approved')} enabled={payload.get('enabled')}"
        )
        lines.append(f"  Path: {payload.get('installedPath')}")
        lines.append(f"  SHA-256: {payload.get('dylibSha256')}")
        return "\n".join(lines)
    if cmd in ("stage-module", "start-manual-session"):
        return json.dumps(payload, indent=2, sort_keys=True)
    if cmd == "approve":
        lines.append(
            f"MacFoundry Approve — id={payload.get('id')} targets={payload.get('approvedTargets')} "
            f"sha256={payload.get('dylibSha256')}"
        )
        return "\n".join(lines)
    if cmd == "revoke":
        lines.append(
            f"MacFoundry Revoke — id={payload.get('id')} revokedCount={payload.get('revokedCount')} "
            + (f"state={payload['state']}" if payload.get("unloadPending") else
               f"disabledAfterRevoke={payload.get('disabledAfterRevoke')}")
        )
        return "\n".join(lines)
    if cmd == "list-modules":
        mods = payload.get("modules") or []
        lines.append(f"MacFoundry Modules ({len(mods)}) @ {payload.get('modulesDir')}")
        for m in mods:
            tgts = ",".join(t["bundleId"] for t in m.get("targets") or [])
            lines.append(
                f"  - {m['id']} v{m['version']} approved={m['approved']} enabled={m['enabled']} "
                f"state={m['runtimeState']} targets=[{tgts}] approvedTargets={m['approvedTargets']} "
                f"sha256={str(m.get('dylibSha256') or '')[:12]}"
            )
        return "\n".join(lines)
    if cmd == "toggle-module":
        lines.append(
            f"MacFoundry Toggle Module — id={payload.get('id')} enabled={payload.get('enabled')} "
            f"state={payload.get('state')} via={payload.get('deliveredVia')}"
        )
        return "\n".join(lines)
    if cmd == "module-config":
        lines.append(
            f"MacFoundry Module Config ({payload.get('action')}) — id={payload.get('id')} "
            f"via={payload.get('deliveredVia', 'disk')} config={json.dumps(payload.get('config'), sort_keys=True)}"
        )
        return "\n".join(lines)
    if cmd == "module-status":
        rt = payload.get("runtimeState") or {}
        lines.append(
            f"MacFoundry Module Status — id={payload.get('id')} v{payload.get('version')} "
            f"approved={payload.get('approved')} enabled={payload.get('enabled')} state={rt.get('state')}"
        )
        if rt.get("reason"):
            lines.append(f"  {rt['reason']}")
        lines.append(
            f"  Hooks={rt.get('activeHooks')} Faults={rt.get('faultCount')} "
            f"IPC={rt.get('ipcConnected')} SHA-256={payload.get('dylibSha256')}"
        )
        for instance in payload.get("instances") or []:
            lines.append(
                f"  {instance['bundleId']}: pid={instance.get('pid')} processStart={instance.get('processStart')} "
                f"state={instance['state']} approved={instance['approved']} hooks={instance['activeHooks']} "
                f"configVersion={instance.get('configVersion')}"
            )
            if instance.get("lastError"):
                lines.append(f"    {instance['lastError']}")
        return "\n".join(lines)
    if cmd == "uninstall-module":
        lines.append(
            f"MacFoundry Uninstall Module — id={payload.get('id')} "
            f"uninstalled={payload.get('uninstalled')} revokedCount={payload.get('revokedCount')}"
        )
        return "\n".join(lines)
    if cmd == "finder-sync":
        lines.append(
            f"MacFoundry FinderSync ({payload.get('action')}) — registered={payload.get('registered')} "
            f"enabled={payload.get('enabled')} running={payload.get('runningExtensionInstances')} "
            f"effectiveRoot={payload.get('effectiveRoot')}"
        )
        if payload.get("runningPids"):
            lines.append(f"  PIDs: {payload['runningPids']}")
        return "\n".join(lines)
    return json.dumps(payload, indent=2, sort_keys=True)


def _add_common_flags(parser, suppress_defaults=False):
    def _d(val):
        return argparse.SUPPRESS if suppress_defaults else val

    parser.add_argument("--json", action="store_true", default=_d(False), help="Emit machine-readable JSON output")
    parser.add_argument("--repo-root", type=Path, default=_d(None), help="Repository root directory")
    parser.add_argument("--label", default=_d(DEFAULT_SERVICE_LABEL), help="User LaunchAgent label")
    parser.add_argument("--python", type=Path, default=_d(None), dest="python_executable", help="Frida venv Python path")
    parser.add_argument("--launch-agents-dir", type=Path, default=_d(None))
    parser.add_argument("--log-dir", type=Path, default=_d(None))
    parser.add_argument("--state-dir", type=Path, default=_d(None))
    parser.add_argument("--store", type=Path, default=_d(None), help="Admission store path")
    parser.add_argument("--policy-file", type=Path, default=_d(None), help="Zero-Slot policy store path")
    parser.add_argument("--modules-dir", type=Path, default=_d(None), help="Installed modules directory (overrides MF_MODULES_DIR / EW_MODULES_DIR)")


def build_ewctl_parser(prog=None):
    cli_prog = prog if prog is not None else (os.environ.get("MF_CLI_NAME", "").strip() or "macfoundry")
    parser = argparse.ArgumentParser(
        prog=cli_prog,
        description="MacFoundry ordinary-user CLI (modern MacForge successor; no sudo; Authenticated Root stays enabled).",
    )
    _add_common_flags(parser, suppress_defaults=False)
    sub = parser.add_subparsers(dest="ewctl_command", required=True)

    p_doc = sub.add_parser("doctor", help="Check macOS SIP/AR/boot-args, toolchain, Frida venv, binaries, Dock, and gates")
    _add_common_flags(p_doc, suppress_defaults=True)

    p_inst = sub.add_parser("install", help="Build local binaries, initialize safe policy, and install LaunchAgent (fail-closed)")
    _add_common_flags(p_inst, suppress_defaults=True)
    p_inst.add_argument("--skip-build", action="store_true", help="Skip make builds when binaries already exist")

    p_en = sub.add_parser("enable", help="Enable Gate 1, approve live SHA-256s for Dock, and start LaunchAgent")
    _add_common_flags(p_en, suppress_defaults=True)
    p_en.add_argument("--note", default=None)
    p_en.add_argument("--wait-ready", type=float, default=8.0)

    p_dis = sub.add_parser("disable", help="Disable Gate 1, stop LaunchAgent (restoring Dock slots), keep installed files")
    _add_common_flags(p_dis, suppress_defaults=True)
    p_dis.add_argument("--note", default=None)
    p_dis.add_argument("--wait-stop", type=float, default=10.0)

    p_st = sub.add_parser("status", help="Show LaunchAgent, Dock PID, hidden slots, debounce, restarts, RSS, and gates")
    _add_common_flags(p_st, suppress_defaults=True)
    p_st.add_argument('--brief', action='store_true', help='State and configuration revisions only; do not read or enrich module configurations')

    p_rb = sub.add_parser("rollback", help="Emergency rollback: env-disable -> bootout -> remove plist -> verify Dock AX health")
    _add_common_flags(p_rb, suppress_defaults=True)
    p_rb.add_argument("--wait-stop", type=float, default=10.0)
    p_rb.add_argument("--skip-dock-health", action="store_true")

    p_un = sub.add_parser("uninstall", help="Stop service and remove LaunchAgent plist (--purge-state cleans runtime logs)")
    _add_common_flags(p_un, suppress_defaults=True)
    p_un.add_argument("--wait-stop", type=float, default=10.0)
    p_un.add_argument("--purge-state", action="store_true")

    p_pol = sub.add_parser("policy", help="Show or update Zero-Slot exclusions and hide-debounce-ms")
    _add_common_flags(p_pol, suppress_defaults=True)
    p_pol.add_argument("policy_action", nargs="?", choices=("show", "set"), default=None)
    p_pol.add_argument("--mode", choices=ALLOWED_POLICY_MODES, default=None)
    p_pol.add_argument("--protect-defaults", default=None, help="true or false")
    p_pol.add_argument("--hide-debounce-ms", type=int, default=None, help="Asymmetric hide debounce in ms (0..5000)")
    p_pol.add_argument("--add-exclude", action="append", default=[])
    p_pol.add_argument("--remove-exclude", action="append", default=[])
    p_pol.add_argument("--add-include", action="append", default=[])
    p_pol.add_argument("--remove-include", action="append", default=[])
    p_pol.add_argument("--reset", action="store_true")

    p_new = sub.add_parser("new-module", help="Scaffold a standalone SDK v1 module (C, Objective-C, or Swift)")
    _add_common_flags(p_new, suppress_defaults=True)
    p_new.add_argument("module_id", help="Reverse-DNS module identifier (e.g. org.example.my_module)")
    p_new.add_argument("--dir", required=True, type=Path, dest="module_dir", help="Output directory for scaffold")
    p_new.add_argument("--lang", choices=ALLOWED_LANGUAGES, default="c", help="Implementation language (c, objc, swift)")
    p_new.add_argument("--target", default=DEFAULT_MODULE_TARGET, dest="target_bundle_id", help="Explicit target bundle ID (no wildcards)")
    p_new.add_argument("--name", default=None, help="Human-readable module display name")
    p_new.add_argument("--conflict-policy", choices=ALLOWED_CONFLICT_POLICIES, default="allow_coexist")
    p_new.add_argument("--capability", action="append", dest="capabilities", default=None)
    p_new.add_argument("--force", action="store_true")

    p_bld = sub.add_parser("build-module", help="Build and ad-hoc sign an arm64e module dylib from module.json")
    _add_common_flags(p_bld, suppress_defaults=True)
    p_bld.add_argument("module_dir", type=Path, help="Module project directory containing module.json")
    p_bld.add_argument("--sdk-include", type=Path, default=None, help="Override SDK/include directory")

    p_imod = sub.add_parser("install-module", help="Validate manifest, codesign, and conflicts, then install module (fail-closed)")
    _add_common_flags(p_imod, suppress_defaults=True)
    p_imod.add_argument("module_dir", type=Path, help="Built module directory containing module.json and entryDylib")
    p_imod.add_argument("--force", action="store_true", help="Replace an already-installed module with the same id")

    p_stage = sub.add_parser("stage-module", help="Prepare the exact approved bytes in the selected App's normal user data directory; does not load")
    _add_common_flags(p_stage, suppress_defaults=True)
    p_stage.add_argument("module_id")
    p_stage.add_argument("--target", required=True, dest="target_bundle_id")
    p_stage.add_argument("--sha256", required=True)

    p_manual = sub.add_parser("start-manual-session", help="User-selected local GUI target/PID manual SDK session; no discovery or reattach")
    _add_common_flags(p_manual, suppress_defaults=True)
    p_manual.add_argument("module_id")
    p_manual.add_argument("--target", required=True, dest="target_bundle_id")
    p_manual.add_argument("--pid", type=int, required=True)
    p_manual.add_argument("--sha256", required=True)

    p_app = sub.add_parser("approve", help="Approve an installed module using its live on-disk SHA-256")
    _add_common_flags(p_app, suppress_defaults=True)
    p_app.add_argument("module_id", help="Installed module identifier")
    p_app.add_argument("--target", default=None, dest="target_bundle_id", help="Declared target bundle ID (required for multi-target modules)")
    p_app.add_argument("--sha256", "--expected-sha256", dest="sha256", help="Require the exact reviewed installed digest")
    p_app.add_argument("--note", default=None)

    p_rev = sub.add_parser("revoke", help="Revoke an installed module approval and disable it")
    _add_common_flags(p_rev, suppress_defaults=True)
    p_rev.add_argument("module_id", help="Module identifier")
    p_rev.add_argument("--target", default=None, dest="target_bundle_id", help="Revoke only a single target bundle ID")
    p_rev.add_argument("--note", default=None)

    p_lm = sub.add_parser("list-modules", help="List installed modules with approval, enabled, SHA-256, and runtime state")
    _add_common_flags(p_lm, suppress_defaults=True)

    p_tog = sub.add_parser("toggle-module", help="Enable or disable an installed module (--on requires active approval)")
    _add_common_flags(p_tog, suppress_defaults=True)
    p_tog.add_argument("module_id", help="Installed module identifier")
    tog_grp = p_tog.add_mutually_exclusive_group(required=True)
    tog_grp.add_argument("--on", action="store_true", dest="toggle_on")
    tog_grp.add_argument("--off", action="store_true", dest="toggle_off")

    p_mcfg = sub.add_parser("module-config", help="Show or hot-update an installed module's validated config.json")
    _add_common_flags(p_mcfg, suppress_defaults=True)
    p_mcfg.add_argument("module_id", help="Installed module identifier")
    p_mcfg.add_argument("--set-json", default=None, help="JSON object merged (or replaced with --replace) into config.json")
    p_mcfg.add_argument("--replace", action="store_true", help="Replace full config instead of patching keys")

    p_mst = sub.add_parser("module-status", help="Inspect installed module approval, config, and live IPC runtime status")
    _add_common_flags(p_mst, suppress_defaults=True)
    p_mst.add_argument("module_id", help="Installed module identifier")

    p_umod = sub.add_parser("uninstall-module", help="Revoke approvals and remove an installed module from the registry")
    _add_common_flags(p_umod, suppress_defaults=True)
    p_umod.add_argument("module_id", help="Installed module identifier")

    p_fs = sub.add_parser(
        "finder-sync",
        help="Inspect, enable/disable, or configure the MacFoundry Finder Sync extension",
    )
    _add_common_flags(p_fs, suppress_defaults=True)
    p_fs.add_argument(
        "finder_sync_action",
        nargs="?",
        choices=("status", "enable", "disable", "set-root", "default-root", "stop-marking", "refresh"),
        default="status",
    )
    p_fs.add_argument("--root", type=Path, default=None, help="Modules directory named 'modules' (case-insensitive)")

    return parser


def _controller_from_args(args, manager=None, run_cmd_fn=None, platform_name=None, machine_name=None, uid_fn=None):
    cfg = ServiceConfig(
        label=args.label,
        repo_root=args.repo_root,
        python_executable=args.python_executable,
        launch_agents_dir=args.launch_agents_dir,
        log_dir=args.log_dir,
        state_dir=args.state_dir,
        store_path=args.store,
        policy_path=args.policy_file,
        modules_dir=getattr(args, "modules_dir", None),
        module_id=DEFAULT_PROBE_MODULE_ID,
        dylib_module_id=DEFAULT_DYLIB_MODULE_ID,
        target_bundle_id=DOCK_BUNDLE_ID,
    )
    return EwctlController(
        cfg,
        manager=manager,
        run_cmd_fn=run_cmd_fn,
        platform_name=platform_name,
        machine_name=machine_name,
        uid_fn=uid_fn,
        modules_dir=getattr(args, "modules_dir", None),
    )


def run_ewctl(argv=None, controller_factory=None):
    parser = build_ewctl_parser()
    args = parser.parse_args(argv)
    ctrl = controller_factory(args) if controller_factory is not None else _controller_from_args(args)
    try:
        cmd = args.ewctl_command
        if cmd == "doctor":
            res = ctrl.doctor()
        elif cmd == "install":
            res = ctrl.install(skip_build=args.skip_build)
        elif cmd == "enable":
            res = ctrl.enable(note=args.note, wait_ready=args.wait_ready)
        elif cmd == "disable":
            res = ctrl.disable(note=args.note, wait_stop=args.wait_stop)
        elif cmd == "status":
            res = ctrl.status(include_modules=False) if args.brief else ctrl.status()
        elif cmd == "rollback":
            res = ctrl.rollback(wait_stop=args.wait_stop, skip_dock_health=args.skip_dock_health)
        elif cmd == "uninstall":
            res = ctrl.uninstall(purge_state=args.purge_state, wait_stop=args.wait_stop)
        elif cmd == "policy":
            prot = _parse_bool_flag(args.protect_defaults) if args.protect_defaults is not None else None
            res = ctrl.policy(
                action=args.policy_action,
                mode=args.mode,
                protect_defaults=prot,
                hide_debounce_ms=args.hide_debounce_ms,
                add_exclude=args.add_exclude,
                remove_exclude=args.remove_exclude,
                add_include=args.add_include,
                remove_include=args.remove_include,
                reset=args.reset,
            )
        elif cmd == "new-module":
            res = ctrl.new_module(
                args.module_id,
                args.module_dir,
                lang=args.lang,
                target_bundle_id=args.target_bundle_id,
                name=args.name,
                conflict_policy=args.conflict_policy,
                capabilities=args.capabilities,
                force=args.force,
            )
        elif cmd == "build-module":
            res = ctrl.build_module(args.module_dir, sdk_include=args.sdk_include)
        elif cmd == "install-module":
            res = ctrl.install_module(args.module_dir, force=args.force)
        elif cmd == "stage-module":
            res = ctrl.stage_module(args.module_id, args.target_bundle_id, args.sha256)
        elif cmd == "start-manual-session":
            res = ctrl.start_manual_session(args.module_id, args.target_bundle_id, args.pid, args.sha256)
        elif cmd == "approve":
            res = ctrl.approve_module(args.module_id, target_bundle_id=args.target_bundle_id, note=args.note,
                                      expected_sha256=args.sha256)
        elif cmd == "revoke":
            res = ctrl.revoke_module(args.module_id, target_bundle_id=args.target_bundle_id, note=args.note)
        elif cmd == "list-modules":
            res = ctrl.list_modules()
        elif cmd == "toggle-module":
            res = ctrl.toggle_module(args.module_id, enabled=bool(args.toggle_on))
        elif cmd == "module-config":
            res = ctrl.module_config(args.module_id, set_json=args.set_json, replace=args.replace)
        elif cmd == "module-status":
            res = ctrl.module_status(args.module_id)
        elif cmd == "uninstall-module":
            res = ctrl.uninstall_module(args.module_id)
        elif cmd == "finder-sync":
            res = ctrl.finder_sync(action=args.finder_sync_action, root=args.root)
        else:
            return 2
        reply = res.get("ipcResponse")
        if reply is not None and reply.get("ok") is not True:
            res["exitCode"] = 1
            res["error"] = reply.get("error") or "Host did not confirm the requested change"
            if not args.json:
                sys.stderr.write(f"Host error: {res['error']}\n")
        if args.json:
            print(json.dumps(res, indent=2, sort_keys=True), flush=True)
        else:
            print(format_human(res), flush=True)
        return int(res.get("exitCode", 0))
    except ManifestConflictError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc), "kind": "conflict_error", "conflicts": exc.conflicts, "exitCode": 3}, indent=2, sort_keys=True), flush=True)
        else:
            sys.stderr.write(f"ewctl conflict error: {exc}\n")
        return 3
    except ValidationError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc), "kind": "validation_error", "exitCode": 2}, indent=2, sort_keys=True), flush=True)
        else:
            sys.stderr.write(f"ewctl validation error: {exc}\n")
        return 2
    except (StoreCorruptionError, PolicyCorruptionError, IPCCorruptionError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc), "kind": "store_corruption", "exitCode": 4}, indent=2, sort_keys=True), flush=True)
        else:
            sys.stderr.write(f"ewctl store corruption: {exc}\n")
        return 4
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc), "kind": "runtime_error", "exitCode": 2}, indent=2, sort_keys=True), flush=True)
        else:
            sys.stderr.write(f"ewctl error: {exc}\n")
        return 2


def main(argv=None):
    return run_ewctl(argv)


if __name__ == "__main__":
    raise SystemExit(main())
