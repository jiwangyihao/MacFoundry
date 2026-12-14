"""Atomic 0600 JSON persistence and local UNIX domain socket IPC for modules.

Each installed module stores:
- config.json (0600 atomic JSON validated against manifest configSchema)
- state.json  (0600 atomic JSON tracking enabled flag, runtime state, activeHooks,
               faultCount, configVersion, metrics, and active IPC socket path)

When a module host or daemon binds a local AF_UNIX socket (0600 permissions),
ModuleIPCClient delivers hot config updates and queries live runtime status over
the socket; otherwise operations degrade cleanly to atomic file IPC.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
import threading

STATE_SCHEMA_VERSION = 1
MAX_UNIX_SOCK_BYTES = 96


class IPCCorruptionError(RuntimeError):
    """Raised when persisted module config.json or state.json is malformed."""


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path, payload, mode=0o600):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        os.chmod(tmp_name, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def read_json_file(path, default=None):
    target = Path(path)
    if not target.exists():
        return default
    if not target.is_file():
        raise IPCCorruptionError(f"Expected regular JSON file: {target}")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IPCCorruptionError(f"Failed to read/parse JSON file {target}: {exc}") from exc
    if not isinstance(data, dict):
        raise IPCCorruptionError(f"JSON root must be an object in {target}")
    return data


def default_ipc_socket_path(module_id, module_dir):
    """Return an AF_UNIX socket path guaranteed to stay under Darwin's 104-byte sun_path limit."""
    mod_dir = Path(module_dir).resolve()
    candidate = mod_dir / "ipc.sock"
    if len(str(candidate).encode("utf-8")) <= MAX_UNIX_SOCK_BYTES:
        return candidate
    digest = hashlib.sha256(f"{mod_dir}::{module_id}".encode("utf-8")).hexdigest()[:16]
    return Path("/tmp") / f"ew-mod-{digest}.sock"


def default_module_state(module_id, dylib_sha256="", probe_sha256=None):
    now = utc_now()
    return {
        "schemaVersion": STATE_SCHEMA_VERSION,
        "moduleId": module_id,
        "state": "installed",
        "enabled": False,
        "activeHooks": 0,
        "faultCount": 0,
        "configVersion": 1,
        "lastConfigPushAt": None,
        "lastConfigDeliveredVia": None,
        "socketPath": None,
        "dylibSha256": dylib_sha256,
        "probeSha256": probe_sha256,
        "metrics": {},
        "installedAt": now,
        "updatedAt": now,
    }


def load_module_state(state_path, module_id):
    data = read_json_file(state_path, default=None)
    if data is None:
        return default_module_state(module_id)
    if type(data.get("schemaVersion")) is not int or data["schemaVersion"] != STATE_SCHEMA_VERSION:
        raise IPCCorruptionError(f"Unsupported state.json schemaVersion in {state_path}")
    if data.get("moduleId") != module_id:
        raise IPCCorruptionError(
            f"state.json moduleId mismatch: {data.get('moduleId')!r} != {module_id!r}"
        )
    if type(data.get("enabled")) is not bool:
        raise IPCCorruptionError(f"state.json enabled flag must be boolean in {state_path}")
    return data


def save_module_state(state_path, state):
    out = dict(state)
    out["schemaVersion"] = STATE_SCHEMA_VERSION
    out["updatedAt"] = utc_now()
    atomic_write_json(state_path, out, mode=0o600)
    return out


class ModuleIPCClient:
    """Line-delimited JSON client over AF_UNIX with clean offline fallback."""

    def __init__(self, timeout=1.5):
        self.timeout = float(timeout)

    def request(self, socket_path, payload):
        if not socket_path:
            return None
        sock_file = Path(socket_path)
        if not sock_file.exists():
            return None
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(str(sock_file))
            sock.sendall(raw)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
            if not chunks:
                return None
            line = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace")
            parsed = json.loads(line)
            return parsed if isinstance(parsed, dict) else None
        except (OSError, json.JSONDecodeError):
            return None
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def push_config(self, socket_path, config):
        return self.request(socket_path, {"op": "configure", "config": config})

    def push_toggle(self, socket_path, enabled):
        return self.request(socket_path, {"op": "toggle", "enabled": bool(enabled)})

    def query_status(self, socket_path):
        return self.request(socket_path, {"op": "status"})


class ModuleIPCServer:
    """Lightweight per-module AF_UNIX JSON IPC server for live config/status exchange."""

    def __init__(self, module_id, socket_path, handler=None):
        self.module_id = module_id
        self.socket_path = Path(socket_path)
        self._handler = handler
        self._sock = None
        self._thread = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.state = "running"
        self.enabled = True
        self.active_hooks = 0
        self.fault_count = 0
        self.config_version = 1
        self.config = {}
        self.metrics = {}

    def _default_handle(self, req):
        op = req.get("op")
        with self._lock:
            if op == "ping":
                return {"ok": True, "pong": True, "moduleId": self.module_id}
            if op == "status":
                return {
                    "ok": True,
                    "moduleId": self.module_id,
                    "state": self.state,
                    "enabled": self.enabled,
                    "activeHooks": self.active_hooks,
                    "faultCount": self.fault_count,
                    "configVersion": self.config_version,
                    "config": dict(self.config),
                    "metrics": dict(self.metrics),
                }
            if op == "configure":
                cfg = req.get("config")
                if not isinstance(cfg, dict):
                    return {"ok": False, "error": "config must be an object"}
                self.config = dict(cfg)
                self.config_version += 1
                return {
                    "ok": True,
                    "moduleId": self.module_id,
                    "config": dict(self.config),
                    "configVersion": self.config_version,
                }
            if op == "toggle":
                en = bool(req.get("enabled"))
                self.enabled = en
                self.state = "running" if en else "disabled"
                if not en:
                    self.active_hooks = 0
                return {
                    "ok": True,
                    "moduleId": self.module_id,
                    "enabled": self.enabled,
                    "state": self.state,
                    "activeHooks": self.active_hooks,
                }
            return {"ok": False, "error": f"unknown op: {op!r}"}

    def start(self):
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))
        os.chmod(str(self.socket_path), 0o600)
        srv.listen(8)
        srv.settimeout(0.2)
        self._sock = srv
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()
        return self.socket_path

    def _serve_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(1.5)
                chunks = []
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break
                line = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace")
                req = json.loads(line) if line.strip() else {}
                if self._handler is not None:
                    resp = self._handler(req)
                else:
                    resp = self._default_handle(req)
                conn.sendall((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
            except Exception as exc:
                try:
                    conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
                except OSError:
                    pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def stop(self):
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False
