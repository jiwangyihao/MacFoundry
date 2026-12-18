# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Explicit, local, one-instance SDK sessions; no discovery, reattach or service install."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import secrets
import signal
import subprocess
import sys
import threading
import time

from .admission import ValidationError, sha256_file, validate_bundle_id, validate_module_id, validate_sha256
from .ipc import ModuleIPCClient, ModuleIPCServer, atomic_write_json, default_ipc_socket_path, load_module_state, save_module_state
from .manifest import capabilities_bitmask, load_manifest_file, validate_config

# Legacy well-known Apple GUI hosts kept for reference compatibility only (no longer an allowlist).
TARGET_APPS = {
    "com.apple.TextEdit": "/System/Applications/TextEdit.app",
    "com.apple.Preview": "/System/Applications/Preview.app",
    "com.apple.Terminal": "/System/Applications/Utilities/Terminal.app",
    "com.apple.finder": "/System/Library/CoreServices/Finder.app",
}
GUI_CAPABILITIES = {"observe", "hook_window", "hook_layout", "hook_readonly", "config_ipc"}


def _validate_app_and_executable_paths(app_path, executable_path):
    if not isinstance(app_path, str) or not app_path or "\x00" in app_path:
        raise ValidationError("Target App path must be a non-empty absolute .app path")
    if not isinstance(executable_path, str) or not executable_path or "\x00" in executable_path:
        raise ValidationError("Target executable path must be a non-empty absolute path inside the .app bundle")
    app_raw = Path(app_path)
    exe_raw = Path(executable_path)
    if not app_raw.is_absolute() or ".." in app_raw.parts:
        raise ValidationError(f"Invalid target App path: {app_path!r}")
    if not exe_raw.is_absolute() or ".." in exe_raw.parts:
        raise ValidationError(f"Invalid target executable path: {executable_path!r}")
    norm_app = os.path.normpath(app_path)
    norm_exe = os.path.normpath(executable_path)
    app_p = Path(norm_app)
    exe_p = Path(norm_exe)
    if not norm_app.endswith(".app") or len(app_p.name) <= 4:
        raise ValidationError(f"Target App path must end with .app: {norm_app!r}")
    if norm_exe == norm_app:
        raise ValidationError("Target executable path must be inside the .app bundle")
    try:
        exe_p.relative_to(app_p)
    except ValueError as exc:
        raise ValidationError(f"Target executable {norm_exe!r} is outside App bundle {norm_app!r}") from exc
    if app_p.exists() and exe_p.exists():
        try:
            exe_p.resolve().relative_to(app_p.resolve())
        except ValueError as exc:
            raise ValidationError(f"Resolved target executable escapes App bundle {norm_app!r}") from exc
    return norm_app, norm_exe


def _verify_target_signature(target, app_path):
    if target.startswith("com.apple."):
        check = subprocess.run(
            ["/usr/bin/codesign", "--verify", "--deep", "--strict", "-R",
             '=anchor apple and identifier "' + target + '"', app_path],
            capture_output=True, text=True, timeout=8,
        )
        if check.returncode:
            raise RuntimeError("Original target signature verification failed: " + check.stderr.strip())
        return
    check = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", app_path],
        capture_output=True, text=True, timeout=8,
    )
    if check.returncode:
        raise RuntimeError("Target signature verification failed: " + check.stderr.strip())
    app_p = Path(app_path)
    info_plist = app_p / "Contents" / "Info.plist"
    if info_plist.is_file():
        try:
            plist_data = plistlib.loads(info_plist.read_bytes())
        except Exception as exc:
            raise RuntimeError(f"Failed to read target Info.plist: {exc}") from exc
        bundle_id = plist_data.get("CFBundleIdentifier") if isinstance(plist_data, dict) else None
        if bundle_id != target:
            raise RuntimeError(
                f"Target CFBundleIdentifier mismatch: expected {target!r}, got {bundle_id!r}"
            )
        return
    if app_p.exists():
        raise RuntimeError(f"Target bundle missing Contents/Info.plist: {app_path}")
    disp = subprocess.run(
        ["/usr/bin/codesign", "--display", "--verbose=2", app_path],
        capture_output=True, text=True, timeout=8,
    )
    if disp.returncode:
        raise RuntimeError("Target signature display failed: " + disp.stderr.strip())
    sig_id = None
    for line in ((disp.stderr or "") + "\n" + (disp.stdout or "")).splitlines():
        if line.startswith("Identifier="):
            sig_id = line.split("=", 1)[1].strip()
            break
    if sig_id != target:
        raise RuntimeError(f"Target signature identifier mismatch: expected {target!r}, got {sig_id!r}")

def read_target_identity(target, pid, *, verify_signature=False):
    target = validate_bundle_id(target)
    if type(pid) is not int or pid <= 0:
        raise ValidationError("Select one supported target and a positive concrete PID")
    if sys.platform != "darwin":
        raise RuntimeError("Manual SDK sessions require macOS")
    # Fixed public AppKit query for this PID via NSRunningApplication / NSWorkspace.
    script = '''ObjC.import('AppKit');
const a=$.NSRunningApplication.runningApplicationWithProcessIdentifier(%d);
if (!a || a.isNil()) { JSON.stringify({absent:true}); }
else {
const ld = a.launchDate;
const bid = a.bundleIdentifier;
const bundleId = (!bid || bid.isNil()) ? null : ObjC.unwrap(bid);
const bUrl = a.bundleURL;
const eUrl = a.executableURL;
let appPath = (!bUrl || bUrl.isNil()) ? null : ObjC.unwrap(bUrl.path);
if (!appPath && bundleId) {
  const wsUrl = $.NSWorkspace.sharedWorkspace.URLForApplicationWithBundleIdentifier(bundleId);
  if (wsUrl && !wsUrl.isNil()) { appPath = ObjC.unwrap(wsUrl.path); }
}
const executablePath = (!eUrl || eUrl.isNil()) ? null : ObjC.unwrap(eUrl.path);
JSON.stringify({pid:Number(a.processIdentifier),bundleId:bundleId,appPath:appPath,
executablePath:executablePath,processStart:(!ld || ld.isNil()) ? null : String(Number(ld.timeIntervalSince1970))}); }''' % pid
    proc = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
                          capture_output=True, text=True, timeout=5)
    if proc.returncode:
        raise RuntimeError("Target identity read failed: " + proc.stderr.strip())
    identity = json.loads(proc.stdout)
    if identity.get("absent"):
        return None
    uid = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "uid="], capture_output=True, text=True, timeout=3)
    if uid.returncode or not uid.stdout.strip():
        return None
    identity["uid"] = int(uid.stdout.strip())
    if not identity.get("processStart"):
        lstart = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=3)
        if lstart.returncode or not lstart.stdout.strip():
            return None
        identity["processStart"] = "ps:" + lstart.stdout.strip()
    if (identity.get("pid") != pid or identity.get("bundleId") != target
            or identity["uid"] != os.getuid() or not identity.get("processStart")):
        raise ValidationError("PID does not identify the selected user's target App")
    norm_app, norm_exe = _validate_app_and_executable_paths(
        identity.get("appPath"), identity.get("executablePath")
    )
    identity["appPath"] = norm_app
    identity["executablePath"] = norm_exe
    if verify_signature:
        _verify_target_signature(target, norm_app)
    return identity


def discover_running_targets_batch(targets, *, verify_signature=False):
    """Discover running same-UID macOS App instances for multiple bundleIds in one osascript + one ps call."""
    clean_targets = []
    seen = set()
    for raw in (targets or ()):
        valid = validate_bundle_id(raw)
        if valid not in seen:
            seen.add(valid)
            clean_targets.append(valid)
    grouped = {tid: [] for tid in clean_targets}
    if not clean_targets or sys.platform != "darwin":
        return grouped
    script = '''ObjC.import('AppKit');
const bids = %s;
const out = [];
for (let b = 0; b < bids.length; b++) {
  const bid = bids[b];
  const arr = $.NSRunningApplication.runningApplicationsWithBundleIdentifier(bid);
  const n = arr ? Number(arr.count) : 0;
  for (let i = 0; i < n; i++) {
    const a = arr.objectAtIndex(i);
    if (!a || a.isNil() || a.terminated) continue;
    const ld = a.launchDate;
    const bUrl = a.bundleURL;
    const eUrl = a.executableURL;
    let appPath = (!bUrl || bUrl.isNil()) ? null : ObjC.unwrap(bUrl.path);
    if (!appPath) {
      const wsUrl = $.NSWorkspace.sharedWorkspace.URLForApplicationWithBundleIdentifier(bid);
      if (wsUrl && !wsUrl.isNil()) { appPath = ObjC.unwrap(wsUrl.path); }
    }
    const executablePath = (!eUrl || eUrl.isNil()) ? null : ObjC.unwrap(eUrl.path);
    const actualBid = a.bundleIdentifier;
    out.push({pid:Number(a.processIdentifier),
      bundleId:(!actualBid || actualBid.isNil()) ? null : ObjC.unwrap(actualBid),
      appPath:appPath,executablePath:executablePath,
      processStart:(!ld || ld.isNil()) ? null : String(Number(ld.timeIntervalSince1970))});
  }
}
JSON.stringify(out);''' % json.dumps(clean_targets)
    proc = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
                          capture_output=True, text=True, timeout=5)
    if proc.returncode or not proc.stdout.strip():
        return grouped
    try:
        rows = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return grouped
    if not isinstance(rows, list):
        return grouped
    candidates = []
    candidate_pids = []
    seen_pids = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = row.get("pid")
        bid = row.get("bundleId")
        if type(pid) is not int or pid <= 0 or bid not in grouped:
            continue
        candidates.append(row)
        if pid not in seen_pids:
            seen_pids.add(pid)
            candidate_pids.append(pid)
    if not candidate_pids:
        return grouped
    ps_proc = subprocess.run(
        ["/bin/ps", "-p", ",".join(str(p) for p in candidate_pids), "-o", "pid=,uid=,lstart="],
        capture_output=True, text=True, timeout=3,
    )
    if ps_proc.returncode or not ps_proc.stdout.strip():
        return grouped
    ps_info = {}
    for line in ps_proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            row_pid = int(parts[0])
            row_uid = int(parts[1])
        except ValueError:
            continue
        lstart = parts[2].strip() if len(parts) >= 3 else ""
        ps_info[row_pid] = (row_uid, lstart)
    my_uid = os.getuid()
    for row in candidates:
        pid = row["pid"]
        bid = row["bundleId"]
        info = ps_info.get(pid)
        if info is None:
            continue
        proc_uid, lstart = info
        if proc_uid != my_uid:
            continue
        row["uid"] = proc_uid
        if not row.get("processStart"):
            if not lstart:
                continue
            row["processStart"] = "ps:" + lstart
        try:
            norm_app, norm_exe = _validate_app_and_executable_paths(row.get("appPath"), row.get("executablePath"))
            if verify_signature:
                _verify_target_signature(bid, norm_app)
        except (ValidationError, RuntimeError, OSError, subprocess.SubprocessError):
            continue
        row["appPath"] = norm_app
        row["executablePath"] = norm_exe
        grouped[bid].append(row)
    for tid in clean_targets:
        grouped[tid].sort(key=lambda item: (item["pid"], item["processStart"]))
    return grouped


def discover_running_targets(target, *, verify_signature=False):
    """Discover all running same-UID macOS App instances matching an explicit bundleId."""
    valid = validate_bundle_id(target)
    return discover_running_targets_batch([valid], verify_signature=verify_signature)[valid]

def supported_targets(manifest):
    if not isinstance(manifest, dict):
        return []
    if manifest.get("license") != "MPL-2.0":
        return []
    caps = manifest.get("capabilities")
    if not isinstance(caps, (list, tuple, set)) or not set(caps).issubset(GUI_CAPABILITIES):
        return []
    raw_targets = manifest.get("targets")
    if not isinstance(raw_targets, (list, tuple)) or not raw_targets:
        return []
    resolved = []
    seen = set()
    for entry in raw_targets:
        if not isinstance(entry, dict):
            return []
        bid = entry.get("bundleId")
        try:
            valid = validate_bundle_id(bid)
        except ValidationError:
            return []
        if valid not in seen:
            seen.add(valid)
            resolved.append(valid)
    return resolved

class SDKSessionError(RuntimeError):
    def __init__(self, stage, message, receipt=None):
        detail = "" if receipt is None else ": " + json.dumps(receipt, sort_keys=True)
        super().__init__(stage + ": " + message + detail)
        self.stage = stage
        self.receipt = receipt


class ManualSDKSession:
    """Bound to an existing, explicitly verified PID and the fixed project's SDK RPC bridge.

    The caller supplies the already-connected proxy. This class never searches or attaches.
    On NACK it keeps the proxy/image live so a user can retry cleanup; no forced dlclose.
    """
    def __init__(self, registry, module_id, target, identity, rpc, *, identity_reader=read_target_identity, rpc_errors=()):
        self.registry, self.module_id, self.target = registry, validate_module_id(module_id), target
        self.identity, self.rpc, self.identity_reader = dict(identity), rpc, identity_reader
        self.directory = registry.module_dir(module_id)
        self.manifest = load_manifest_file(self.directory / "module.json")
        if target not in supported_targets(self.manifest):
            raise ValidationError("Module does not declare this supported GUI target")
        if identity.get("bundleId") != target or type(identity.get("pid")) is not int or not identity.get("processStart"):
            raise ValidationError("A concrete verified PID/start pair is required")
        self.loaded = False
        self.owns_lifecycle = False
        self.enabled = False
        self.version = None
        self.error = None
        self.stage = "not_loaded"
        self.staged = None
        self.last_status = {}
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.operation_errors = (SDKSessionError, ValidationError, RuntimeError, ValueError, OSError, subprocess.SubprocessError) + tuple(rpc_errors)

    def _identity(self):
        current = self.identity_reader(self.target, self.identity["pid"])
        if current is None:
            raise SDKSessionError("host_absent", "Selected App exited; explicit selection is required to reconnect")
        for key in ("pid", "bundleId", "uid", "processStart", "executablePath"):
            if current.get(key) != self.identity.get(key):
                raise SDKSessionError("identity_changed", "Selected instance identity changed; not reattaching")

    def _approval(self):
        source = self.directory / self.manifest["entryDylib"]
        decision = self.registry.admission_store.evaluate(self.module_id, self.target, module_path=source)
        if not decision.allowed:
            raise SDKSessionError("admission", decision.reason)
        return source, decision.actual_sha256

    def _config(self, config=None):
        if config is None:
            config = json.loads((self.directory / "config.json").read_text())
        return validate_config(config, self.manifest["configSchema"], self.manifest["defaultConfig"], apply_defaults=True)

    @staticmethod
    def _zero(stage, response):
        if not isinstance(response, dict) or response.get("returnCode") != 0:
            raise SDKSessionError(stage, "SDK returned a nonzero or invalid result", response)
        return response

    def _read_status(self):
        result = self._zero("status", self.rpc.status())
        data = result.get("data")
        if not isinstance(data, dict) or data.get("state") not in ("enabled", "disabled", "initialized", "unloaded"):
            raise SDKSessionError("status", "SDK did not provide a recognized current state", result)
        self.last_status = data

        self.enabled = data["state"] == "enabled"
        return data

    def enable(self):
        self._identity()
        _, digest = self._approval()
        if not self.loaded:
            self.staged = self.registry.stage_module(self.module_id, self.target, expected_sha256=digest)
            challenge = secrets.token_hex(24)
            result = self.rpc.load_and_init(self.staged["stagedPath"], self.target, challenge,
                                           capabilities_bitmask(self.manifest["capabilities"]))
            self.loaded = result.get("loaded") is True
            self.stage = "init"
            if not self.loaded or result.get("initReturnCode") != 0 or result.get("probeReturnCode") != 0:
                raise SDKSessionError("init", "SDK load/init/probe failed; result preserved", result)
            desc, probe = result.get("manifest") or {}, result.get("probe") or {}
            if (result.get("nativePid") != self.identity["pid"] or result.get("runtimePid") != self.identity["pid"]
                    or result.get("nativeUid") != self.identity["uid"] or result.get("executable") != self.identity["executablePath"]
                    or desc.get("abiVersion") != 1 or desc.get("moduleId") != self.module_id
                    or probe.get("challenge") != challenge or probe.get("modulePid") != self.identity["pid"]
                    or probe.get("moduleId") != self.module_id):
                raise SDKSessionError("receipt", "SDK instance/module identity mismatch", result)
            self.owns_lifecycle = True
        if not self.owns_lifecycle:
            raise SDKSessionError("ownership", "Initialization was not confirmed; refusing to adopt an existing lifecycle")
        if not self.enabled:
            self._zero("enable", self.rpc.enable(json.dumps(self._config(), separators=(",", ":"))))
            self.version = int(load_module_state(self.directory / "state.json", self.module_id).get("configVersion", 1))
        self._read_status()
        if not self.enabled:
            raise SDKSessionError("enable", "SDK did not confirm enabled state")
        self.stage, self.error = "active", None

    def configure(self, config):
        self._identity()
        self._approval()
        if not self.loaded or not self.owns_lifecycle:
            raise SDKSessionError("configure", "No initialized manual session")
        self._zero("configure", self.rpc.configure(json.dumps(self._config(config), separators=(",", ":"))))
        self._read_status()
        self.version = (self.version or 0) + 1
        self.error = None

    def disable(self):
        self._identity()
        if not self.loaded:
            self.enabled = False
            self.stop.set()
            return
        if not self.owns_lifecycle:
            raise SDKSessionError("ownership", "Cannot release an unconfirmed lifecycle; retain the bridge for operator recovery")
        self._zero("disable", self.rpc.disable())
        self._read_status()
        result = self.rpc.unload()
        if (result.get("uninstalled") is not True or result.get("unloadReturnCode") != 0
                or result.get("dlcloseAttempted") is not True or result.get("dlcloseReturn") != 0
                or result.get("stillResidentAfterDlclose") is not False):
            raise SDKSessionError("unload", "SDK did not confirm a clean release; bridge/image retained", result)
        self.loaded = self.owns_lifecycle = self.enabled = False
        self.last_status, self.version, self.stage, self.error = {}, None, "disabled", None
        self._remove_owned_stage()
        self.stop.set()

    def _remove_owned_stage(self):
        if self.staged and not self.staged.get("reused"):
            path = Path(self.staged["stagedPath"])
            if path.is_file() and sha256_file(path) == self.staged["stagedSha256"]:
                path.unlink()
        self.staged = None

    def snapshot(self, *, refresh=True):
        self._identity()
        if refresh and self.loaded and self.owns_lifecycle:
            self._read_status()
        data = self.last_status
        state = "error" if self.error else ("active" if self.loaded and self.enabled else self.stage)
        row = {"bundleId": self.target, "pid": self.identity["pid"], "processStart": self.identity["processStart"],
               "approved": self.registry.admission_store.evaluate(self.module_id, self.target,
                    module_path=self.directory / self.manifest["entryDylib"]).gate2_module_approved,
               "state": state, "activeHooks": int(data.get("activeHooks", 0)),
               "configVersion": self.version, "lastError": self.error}
        return {"ok": self.error is None, "moduleId": self.module_id, "state": state, "enabled": self.enabled,
                "targetBundleId": self.target, "hostPid": self.identity["pid"], "imageMapped": self.loaded,
                "activeHooks": row["activeHooks"], "faultCount": data.get("faultCount", 0),
                "metrics": data.get("metrics", {}), "configVersion": self.version, "instances": [row],
                **({"error": self.error, "reason": self.error} if self.error else {})}

    def handle(self, request):
        with self.lock:
            try:
                if not isinstance(request, dict):
                    raise ValidationError("Request must be an object")
                op = request.get("op")
                if op == "toggle":
                    if type(request.get("enabled")) is not bool:
                        raise ValidationError("enabled must be boolean")
                    self.enable() if request["enabled"] else self.disable()
                elif op == "configure":
                    if not isinstance(request.get("config"), dict):
                        raise ValidationError("config must be an object")
                    self.configure(request["config"])
                elif op != "status":
                    raise ValidationError("Only status, toggle and configure are accepted")
                return self.snapshot()
            except self.operation_errors as exc:
                self.error = str(exc)
                try:
                    self._identity()
                except SDKSessionError as identity_error:
                    self.stop.set()
                    return self._disconnected(str(identity_error))
                except (RuntimeError, ValueError) as identity_error:
                    return self._disconnected(str(identity_error))
                if self.loaded and self.owns_lifecycle:
                    try:
                        self._read_status()
                    except self.operation_errors as status_error:
                        self.error += "; status unavailable: " + str(status_error)
                return self.snapshot(refresh=False)

    def _disconnected(self, reason):
        return {"ok": False, "moduleId": self.module_id, "state": "disconnected", "activeHooks": 0,
                "imageMapped": self.loaded, "error": reason,
                "instances": [{"bundleId": self.target, "pid": None, "processStart": None,
                "approved": False, "state": "disconnected", "activeHooks": 0,
                "configVersion": None, "lastError": reason}]}


def start_manual_session(registry, repo_root, module_id, target, pid, expected_sha256, *, python_executable=None):
    if os.getuid() == 0:
        raise ValidationError("Run manual sessions as the ordinary logged-in user")
    target = validate_bundle_id(target)
    directory = registry.module_dir(module_id)
    manifest = load_manifest_file(directory / "module.json")
    if target not in supported_targets(manifest):
        raise ValidationError("Module does not declare this supported GUI target")
    source = directory / manifest["entryDylib"]
    digest = validate_sha256(expected_sha256)
    if sha256_file(source) != digest:
        raise ValidationError("Reviewed module SHA-256 changed")
    decision = registry.admission_store.evaluate(module_id, target, code_sha256=digest, module_path=source)
    if not decision.allowed:
        raise ValidationError(decision.reason)
    identity = read_target_identity(target, int(pid), verify_signature=True)
    if identity is None:
        raise ValidationError("Selected App is not running")
    sock = default_ipc_socket_path(module_id, directory)
    if sock.exists():
        raise ValidationError("Module controller socket already exists; disable the existing session first")
    marker = directory / "manual-session.json"
    state_path = directory / "state.json"
    intent = load_module_state(state_path, module_id)
    intent.update(enabled=True, state="enabled", activeHooks=0,
                  manualSession={"pid": pid, "processStart": identity["processStart"], "targetBundleId": target})
    save_module_state(state_path, intent)
    env = dict(os.environ, PYTHONPATH=str(Path(repo_root) / "Runtime"), PYTHONUNBUFFERED="1")
    argv = [str(python_executable or sys.executable), "-m", "ew_framework.manual_sdk", "--repo-root", str(repo_root),
            "--modules-dir", str(registry.modules_dir), "--store", str(registry.admission_store.path),
            "--module-id", module_id, "--target", target, "--pid", str(pid),
            "--process-start", identity["processStart"], "--sha256", digest]
    with (directory / "manual-session.log").open("ab") as log:
        process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    deadline = time.monotonic() + 12
    client = ModuleIPCClient(timeout=.6)
    while time.monotonic() < deadline:
        response = client.query_status(sock)
        if response and response.get("moduleId") == module_id:
            if response.get("state") in ("initializing", "not_loaded"):
                time.sleep(.04)
                continue
            if response.get("state") != "active" or response.get("ok") is not True:
                return {"started": False, "exitCode": 1, "error": response.get("error") or "SDK startup failed", "runtimeState": response}
            state_path = directory / "state.json"
            state = load_module_state(state_path, module_id)
            state.update(enabled=True, state="enabled", activeHooks=0,
                         manualSession={"pid": pid, "processStart": identity["processStart"], "targetBundleId": target,
                                        "controllerPid": process.pid})
            save_module_state(state_path, state)
            return {"started": True, "exitCode": 0, "sessionPid": process.pid, "runtimeState": response,
                    "instances": response["instances"]}
        if process.poll() is not None:
            failure = json.loads(marker.read_text()) if marker.is_file() else {}
            return {"started": False, "exitCode": 1, "error": failure.get("error") or "Manual SDK controller exited", "failure": failure}
        time.sleep(.04)
    return {"started": False, "exitCode": 1, "error": "Manual SDK startup did not confirm active; inspect session log", "sessionPid": process.pid}


def run_worker(args):
    import fcntl
    from .admission import AdmissionStore
    from .registry import ModuleRegistry
    registry = ModuleRegistry(args.modules_dir, AdmissionStore(args.store))
    directory = registry.module_dir(args.module_id)
    marker = directory / "manual-session.json"
    errors = (ValidationError, SDKSessionError, OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError)
    controller = script = native_session = None
    stage = "identity"
    lock = (directory / "manual-session.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identity = read_target_identity(args.target, args.pid, verify_signature=True)
        if identity is None or identity["processStart"] != args.process_start:
            raise ValidationError("Selected PID/start changed before connection")
        manifest = load_manifest_file(directory / "module.json")
        source = directory / manifest["entryDylib"]
        if sha256_file(source) != args.sha256 or args.target not in supported_targets(manifest):
            raise ValidationError("Approved module or target changed before connection")
        decision = registry.admission_store.evaluate(args.module_id, args.target, module_path=source)
        if not decision.allowed:
            raise ValidationError(decision.reason)
        socket_path = default_ipc_socket_path(args.module_id, directory)
        if socket_path.exists():
            raise ValidationError("Another module controller owns the socket")
        bridge = Path(args.repo_root) / "Modules/WindowEnhancer/WindowEnhancerProbe.js"
        cache_path = Path(args.repo_root) / "Verification/Frida/frida_cache.py"
        spec = importlib.util.spec_from_file_location("mf_manual_frida_cache", cache_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Existing short-cache helper unavailable")
        cache = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cache)
        with cache.short_frida_cache() as info:
            os.environ["XDG_CACHE_HOME"] = info["shortRuntimeCache"]
            stage = "backend_import"
            import frida
            from frida.core import RPCException
            rpc_errors = (RPCException, frida.InvalidOperationError)
            errors += rpc_errors + tuple(getattr(frida, name) for name in
                ("PermissionDeniedError", "ProcessNotFoundError", "ServerNotRunningError", "TransportError"))
            stage = "attach_selected_instance"
            native_session = frida.get_local_device().attach(args.pid)
            script = native_session.create_script(bridge.read_text(), name="macfoundry-manual-sdk", runtime="qjs")
            script.load()
            controller = ManualSDKSession(registry, args.module_id, args.target, identity, script.exports_sync,
                                          rpc_errors=rpc_errors)
            controller.stage = "initializing"
            controller._identity()
            requested_stop = threading.Event()
            signal.signal(signal.SIGTERM, lambda *_: requested_stop.set())
            signal.signal(signal.SIGINT, lambda *_: requested_stop.set())
            # Bind the existing protocol before loading any image, so a bind failure
            # cannot strand a new module without an independent control channel.
            with ModuleIPCServer(args.module_id, socket_path, handler=controller.handle):
                stage = "sdk_start"
                initial = controller.handle({"op": "toggle", "enabled": True})
                atomic_write_json(marker, {"controllerPid": os.getpid(), "target": args.target, "pid": args.pid,
                    "processStart": args.process_start, "state": initial["state"], "error": initial.get("error")})
                if not initial["ok"] and not controller.loaded:
                    controller.stop.set()
                while not controller.stop.wait(.25):
                    if native_session.is_detached:
                        controller.error = "Selected App/session disconnected; not reattaching"
                        break
                    if requested_stop.is_set():
                        controller.handle({"op": "toggle", "enabled": False})
                        requested_stop.clear()
                atomic_write_json(marker, {"controllerPid": os.getpid(), "state": "disconnected" if controller.loaded else "disabled",
                                           "error": controller.error})
            # A normal stop only occurs after verified unmapping, or after the App
            # disappeared. A cleanup NACK keeps the loop and control socket alive.
            if not native_session.is_detached:
                script.unload()
                native_session.detach()
            return 0 if not controller.error else 1
    except errors as exc:
        atomic_write_json(marker, {"controllerPid": os.getpid(), "state": "error", "stage": stage,
                                  "errorType": type(exc).__name__, "error": str(exc)})
        return 1
    finally:
        lock.close()




def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("repo-root", "modules-dir", "store"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--module-id", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--process-start", required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    if os.getuid() == 0:
        parser.error("Ordinary logged-in user required")
    try:
        args.target = validate_bundle_id(args.target)
    except ValidationError as exc:
        parser.error(str(exc))
    return run_worker(args)


if __name__ == "__main__":
    raise SystemExit(main())
