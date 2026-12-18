"""Fail-closed resident host watch & re-admission daemon for ExtensionWorkbench.

Monitors target host start, exit, and restart by (pid, start_time, cdhash, executable).
Reloads AdmissionStore fresh from disk on every reconcile cycle, enforces Gate 1
(env_opt_in) + Gate 2 (module_id x live code_sha256 x explicit target_bundle_id),
supports resident dock_zero_slot streaming via space-observer + ZeroSlotPolicyStore,
unloads active sessions immediately on revocation/disable/corruption/drift, and
applies bounded exponential backoff + circuit breaker with graceful SIGTERM/SIGINT.
"""
import ctypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import resource
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time

from .admission import AdmissionStore, ValidationError, sha256_file
from .engine import DOCK_BUNDLE_ID, PINNED_FRIDA_VERSION, environment_debugging_ready, run_preflight_binary
from .app_observer_session import AppObserverConnection, ready_session_token, valid_window_census
from .ipc import IPCCorruptionError, load_module_state, read_json_file, save_module_state
from .manifest import ManifestValidationError, capabilities_bitmask, load_manifest_file, validate_config
from .manual_sdk import discover_running_targets, discover_running_targets_batch
from .observer_identity import IdentityError, process_identity
from .policy import DEFAULT_HIDE_DEBOUNCE_MS, PolicyCorruptionError, ZeroSlotPolicyStore
from .probes import DOCK_ZERO_SLOT, NATIVE_DYLIB_PROBE, ProbeSpec, require, verify_identity_receipt
from .target_staging import stage_verified_binary

BUILTIN_DOCK_MODULE_ID = "com.macfoundry.dock-zero-slot"

def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def current_process_rss_kb():
    """Return current process resident memory in KiB (best-effort, stdlib only)."""
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["/bin/ps", "-o", "rss=", "-p", str(os.getpid())],
                capture_output=True, text=True, timeout=2,
            )
            if proc.returncode == 0 and proc.stdout.strip().isdigit():
                return int(proc.stdout.strip())
        except Exception:
            pass
        try:
            return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
        except Exception:
            return None
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1])
    except OSError:
        pass
    try:
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except Exception:
        return None



def _load_frida_cache_module(repo_root):
    path = Path(repo_root) / "Verification" / "Frida" / "frida_cache.py"
    spec = importlib.util.spec_from_file_location("ew_frida_cache", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load frida_cache helper from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass(frozen=True)
class HostIdentity:
    target_bundle_id: str
    pid: int
    uid: int
    start_time: str
    cdhash: str
    executable: str
    signing_identifier: str
    preflight_report: dict = field(default=None, compare=False, hash=False)

    @property
    def key(self):
        return (self.pid, self.start_time, self.cdhash, self.executable)

    def to_dict(self):
        return {
            "targetBundleId": self.target_bundle_id,
            "pid": self.pid,
            "uid": self.uid,
            "startTime": self.start_time,
            "cdhash": self.cdhash,
            "executable": self.executable,
            "signingIdentifier": self.signing_identifier,
        }


@dataclass
class ActiveSession:
    host: HostIdentity
    module_id: str
    module_kind: str
    code_sha256: str
    dylib_sha256: str
    loaded_at: str
    receipt: dict
    handle: dict

    def to_dict(self):
        return {
            "host": self.host.to_dict(),
            "moduleId": self.module_id,
            "moduleKind": self.module_kind,
            "codeSha256": self.code_sha256,
            "dylibSha256": self.dylib_sha256 or None,
            "loadedAtUTC": self.loaded_at,
            "receipt": self.receipt,
        }


class HostResolver:
    """Abstract live host discovery resolving (pid, start_time, cdhash, executable)."""
    requires_debug_preflight = False

    def resolve(self, target_bundle_id):
        raise NotImplementedError


class PreflightBundleHostResolver(HostResolver):
    """Resolves GUI .app bundle hosts via build/ew-preflight."""
    requires_debug_preflight = True

    def __init__(self, repo_root):
        self.repo_root = Path(repo_root).resolve()

    def resolve(self, target_bundle_id):
        try:
            report = run_preflight_binary(self.repo_root, target_bundle_id, None, "daemon-preflight")
        except Exception:
            return None
        host = report.get("host") or {}
        pid = host.get("pid")
        uid = host.get("uid")
        s_sec = host.get("startSeconds")
        s_usec = host.get("startMicroseconds")
        cdhash = host.get("cdhash") or ""
        exe = host.get("executablePath") or ""
        sig_id = host.get("signingIdentifier") or target_bundle_id
        if not (isinstance(pid, int) and pid > 0 and isinstance(uid, int) and s_sec is not None and s_usec is not None and cdhash and exe):
            return None
        return HostIdentity(
            target_bundle_id=target_bundle_id,
            pid=pid,
            uid=uid,
            start_time=f"{s_sec}.{int(s_usec):06d}",
            cdhash=cdhash,
            executable=str(Path(exe).resolve()),
            signing_identifier=sig_id,
            preflight_report=report,
        )


def _darwin_proc_pidpath(pid):
    if sys.platform != "darwin":
        return None
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    lib.proc_pidpath.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(4096)
    n = lib.proc_pidpath(int(pid), buf, 4096)
    if n <= 0:
        return None
    return buf.value.decode("utf-8", errors="replace")


def _read_codesign_identity(executable_path):
    proc = subprocess.run(
        ["/usr/bin/codesign", "--display", "--verbose=3", str(executable_path)],
        capture_output=True, text=True, timeout=5,
    )
    if proc.returncode != 0:
        return "", ""
    sig_id = ""
    cdhash = ""
    for line in (proc.stderr + chr(10) + proc.stdout).splitlines():
        if line.startswith("Identifier="):
            sig_id = line.split("=", 1)[1].strip()
        elif line.startswith("CDHash="):
            cdhash = line.split("=", 1)[1].strip()
    return sig_id, cdhash


class ExecutablePathHostResolver(HostResolver):
    """Resolves a standalone signed Mach-O host (e.g. ExecutableMemoryHost) without hardcoded PIDs."""
    requires_debug_preflight = False

    def __init__(self, executable_path):
        self.executable_path = Path(executable_path).resolve()

    def resolve(self, target_bundle_id):
        if not self.executable_path.is_file():
            return None
        uid = os.getuid()
        proc = subprocess.run(["/bin/ps", "-axo", "pid=,uid=,lstart="], capture_output=True, text=True, timeout=5)
        if proc.returncode != 0:
            return None
        matches = []
        for raw in proc.stdout.splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            parts = stripped.split(None, 2)
            if len(parts) != 3:
                continue
            try:
                pid = int(parts[0])
                row_uid = int(parts[1])
            except ValueError:
                continue
            if row_uid != uid:
                continue
            start_str = parts[2].strip()
            exe_str = _darwin_proc_pidpath(pid)
            if not exe_str:
                continue
            try:
                if Path(exe_str).resolve() == self.executable_path:
                    matches.append((pid, start_str, str(self.executable_path)))
            except OSError:
                continue
        if len(matches) != 1:
            return None
        pid, start_str, exe_resolved = matches[0]
        sig_id, cdhash = _read_codesign_identity(self.executable_path)
        if not cdhash or sig_id != target_bundle_id:
            return None
        confirm_path = _darwin_proc_pidpath(pid)
        if not confirm_path or Path(confirm_path).resolve() != self.executable_path:
            return None
        return HostIdentity(
            target_bundle_id=target_bundle_id,
            pid=pid,
            uid=uid,
            start_time=start_str,
            cdhash=cdhash,
            executable=exe_resolved,
            signing_identifier=sig_id,
            preflight_report=None,
        )


class SessionBackend:
    """Pluggable resident session lifecycle backend for ReconcileDaemon."""

    def load(self, host, spec, expected_sha256, expected_dylib_sha256=None):
        raise NotImplementedError

    def is_alive(self, active):
        raise NotImplementedError

    def unload(self, active, reason):
        raise NotImplementedError

    def hidden_bundles(self, active):
        return []

    def sync_policy(self, active, policy_store):
        return None
    def runtime_metrics(self, active):
        return {}

    def readiness_token(self, spec):
        return None


    def close(self):
        return {"closed": True}


class FridaPersistentBackend(SessionBackend):
    """Real Frida 17.27.5 resident session backend with daemon-scoped short cache.

    Supports both standard script probes and resident dock_zero_slot streaming
    (loadAndProbe + managed space-observer consumer thread + live ZeroSlotPolicyStore
    enforcement + clean uninstall/dlclose + post-unload RPC rejection).
    """

    def __init__(
        self,
        repo_root,
        policy_store=None,
        observer_popen_fn=None,
        timer_factory=None,
        observer_backoff_base=0.25,
        observer_backoff_max=5.0,
    ):
        self.repo_root = Path(repo_root).resolve()
        self.policy_store = policy_store
        self._observer_popen = observer_popen_fn or AppObserverConnection
        self._timer_factory = timer_factory or threading.Timer
        self.observer_backoff_base = max(0.0, float(observer_backoff_base))
        self.observer_backoff_max = max(self.observer_backoff_base, float(observer_backoff_max))
        self._fc = _load_frida_cache_module(self.repo_root)
        self._cache_cm = None
        self._cache_info = None
        self._frida = None

    def readiness_token(self, spec):
        if spec.kind != DOCK_ZERO_SLOT or self._observer_popen is not AppObserverConnection:
            return None
        return ready_session_token()

    def _ensure_frida_ready(self):
        if self._cache_cm is None:
            self._cache_cm = self._fc.short_frida_cache()
            self._cache_info = self._cache_cm.__enter__()
        if self._frida is None:
            import frida
            require(frida.__version__ == PINNED_FRIDA_VERSION, f"Expected pinned Frida {PINNED_FRIDA_VERSION}")
            self._frida = frida
        return self._frida, self._cache_info

    def _resolve_policy_store(self, spec):
        if self.policy_store is not None:
            return self.policy_store
        opts = spec.options or {}
        if opts.get("policy_path"):
            return ZeroSlotPolicyStore(opts["policy_path"])
        return ZeroSlotPolicyStore()

    def _read_hide_debounce_ms(self, pstore):
        if pstore is None:
            return DEFAULT_HIDE_DEBOUNCE_MS
        try:
            return int(pstore.load_raw().get("hide_debounce_ms", DEFAULT_HIDE_DEBOUNCE_MS))
        except PolicyCorruptionError:
            return DEFAULT_HIDE_DEBOUNCE_MS

    def _cancel_pending_hide_locked(self, handle, bundle, count_cancel=True):
        pending = (handle.get("pending_hides") or {}).pop(bundle, None)
        if pending is None:
            return False
        timer = pending.get("timer")
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        if count_cancel:
            stats = handle.setdefault("debounce_stats", {"scheduled": 0, "committed": 0, "cancelled": 0})
            stats["cancelled"] = int(stats.get("cancelled", 0)) + 1
        return True

    def _cancel_all_pending_hides_locked(self, handle, count_cancel=False):
        pending_map = handle.get("pending_hides")
        if not pending_map:
            return 0
        count = 0
        for bundle in list(pending_map.keys()):
            if self._cancel_pending_hide_locked(handle, bundle, count_cancel=count_cancel):
                count += 1
        return count

    def _sync_hidden_from_module_locked(self, handle):
        status_fn = getattr(handle["script"].exports_sync, "status", None)
        if not callable(status_fn):
            return False
        try:
            st = status_fn()
        except Exception:
            return False
        if not isinstance(st, dict) or st.get("returnCode") != 0:
            return False
        data = st.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("stashedBundles"), list):
            return False
        actual = {b for b in data["stashedBundles"] if isinstance(b, str) and b}
        actual.difference_update(data.get("presentAppBundles") or ())
        hidden = handle["hidden_set"]
        pruned = hidden - actual
        hidden.intersection_update(actual)
        hidden.update(actual)
        return bool(pruned)

    def _sync_native_policy_locked(self, handle, policy_store):
        status = policy_store.status()
        if status.get("corrupt"):
            return
        config = {"policyMode": status["mode"].replace("_", "-"),
                  "hideDebounceMs": status["hide_debounce_ms"]}
        if handle.get("native_policy") == config:
            return
        result = handle["script"].exports_sync.sdk_configure(json.dumps(config))
        require(isinstance(result, dict) and result.get("returnCode") == 0,
                "Native Dock policy configuration was rejected")
        handle["native_policy"] = config

    def _commit_hide_locked(self, handle, bundle):
        try:
            res = handle["script"].exports_sync.apply_decision(bundle, "hide", "")
            data = (res or {}).get("data") or {}
            if (res or {}).get("returnCode") == 0 and data.get("action") in ("hidden", "already_hidden"):
                handle["hidden_set"].add(bundle)
                return True
        except Exception:
            pass
        return False

    def _schedule_hide_locked(self, handle, bundle, pstore, debounce_ms):
        hidden = handle["hidden_set"]
        if bundle in hidden:
            self._cancel_pending_hide_locked(handle, bundle, count_cancel=False)
            return False
        handle["hide_debounce_ms"] = int(debounce_ms)
        if debounce_ms <= 0:
            self._cancel_pending_hide_locked(handle, bundle, count_cancel=False)
            committed = self._commit_hide_locked(handle, bundle)
            if committed:
                stats = handle.setdefault("debounce_stats", {"scheduled": 0, "committed": 0, "cancelled": 0})
                stats["committed"] = int(stats.get("committed", 0)) + 1
            return committed
        pending_map = handle.setdefault("pending_hides", {})
        if bundle in pending_map:
            return False
        seq = int(handle.get("debounce_seq", 0)) + 1
        handle["debounce_seq"] = seq
        timer = self._timer_factory(
            debounce_ms / 1000.0,
            self._fire_debounced_hide,
            args=(handle, bundle, seq, pstore),
        )
        try:
            timer.daemon = True
        except Exception:
            pass
        pending_map[bundle] = {"timer": timer, "token": seq, "debounceMs": int(debounce_ms)}
        stats = handle.setdefault("debounce_stats", {"scheduled": 0, "committed": 0, "cancelled": 0})
        stats["scheduled"] = int(stats.get("scheduled", 0)) + 1
        timer.start()
        return False

    def _fire_debounced_hide(self, handle, bundle, token, pstore):
        rpc_lock = handle["rpc_lock"]
        with rpc_lock:
            pending_map = handle.get("pending_hides") or {}
            pending = pending_map.get(bundle)
            if pending is None or pending.get("token") != token:
                return
            pending_map.pop(bundle, None)
            if handle["detached_event"].is_set() or handle["session"].is_detached or handle["observer_stop"].is_set():
                return
            desired = (handle.get("desired_decisions") or {}).get(bundle)
            if not desired or desired[0] != "hide":
                return
            pdec = pstore.evaluate_bundle(bundle, "hide")
            if pdec.store_corrupt:
                self._cancel_all_pending_hides_locked(handle, count_cancel=True)
                for existing in list(handle["hidden_set"]):
                    try:
                        handle["script"].exports_sync.apply_decision(existing, "show", "")
                        handle["hidden_set"].discard(existing)
                    except Exception:
                        pass
                return
            if not pdec.allow_hide:
                return
            if bundle not in handle["hidden_set"]:
                if self._commit_hide_locked(handle, bundle):
                    stats = handle.setdefault("debounce_stats", {"scheduled": 0, "committed": 0, "cancelled": 0})
                    stats["committed"] = int(stats.get("committed", 0)) + 1

    def _apply_observer_record(self, record, handle, pstore):
        if not isinstance(record, dict):
            return
        if record.get("type") == "observer_status":
            with handle["rpc_lock"]:
                handle["observer_backend"] = record.get("backend")
                handle["observer_ax_trusted"] = record.get("axTrusted") is True
            return
        bundle = record.get("bundle")
        raw_dec = record.get("decision")
        decision = raw_dec if raw_dec in ("hide", "show", "unknown") else "unknown"
        reason = record.get("reason") or ""
        if not isinstance(bundle, str) or not bundle:
            return
        pdec = pstore.evaluate_bundle(bundle, decision)
        retain_exited_hide = (
            reason == "no_running_instance" and decision == "hide" and pdec.allow_hide
            and pstore.status()["mode"] in ("all_running", "scoped")
        )
        debounce_ms = self._read_hide_debounce_ms(pstore)
        rpc_lock = handle["rpc_lock"]
        script = handle["script"]
        hidden = handle["hidden_set"]
        desired = handle.setdefault("desired_decisions", {})
        with rpc_lock:
            if (valid_window_census(record) and
                    record.get('sourceGeneration') == handle.get('observer_source_generation') and
                    isinstance(record.get('observedAtUTC'), str)):
                handle['observer_census_count'] = handle.get('observer_census_count', 0) + 1
                handle['observer_last_census_utc'] = record['observedAtUTC']
                handle['observer_census_generation'] = record['sourceGeneration']
            handle["hide_debounce_ms"] = debounce_ms
            if reason == "no_running_instance" and not retain_exited_hide:
                desired.pop(bundle, None)
            else:
                desired[bundle] = (decision, reason)
            if handle["detached_event"].is_set() or handle["session"].is_detached or handle["observer_stop"].is_set():
                return
            if pdec.store_corrupt:
                self._cancel_all_pending_hides_locked(handle, count_cancel=True)
                for existing in list(hidden):
                    try:
                        script.exports_sync.apply_decision(existing, "show", "")
                        hidden.discard(existing)
                    except Exception:
                        pass
                return
            if reason == "no_running_instance" and not retain_exited_hide:
                self._cancel_pending_hide_locked(handle, bundle, count_cancel=True)
                if bundle in hidden:
                    try:
                        script.exports_sync.drop_dead(bundle)
                    except Exception:
                        pass
                    self._sync_hidden_from_module_locked(handle)
                return
            if decision == "hide" and pdec.allow_hide:
                if bundle in hidden:
                    self._sync_hidden_from_module_locked(handle)
                self._schedule_hide_locked(handle, bundle, pstore, debounce_ms)
                return
            # Asymmetric fast-path: show, unknown (e.g. Cmd+H), or policy exclusion cancel pending hide
            # immediately (0ms) and restore any currently hidden slot without delay.
            self._cancel_pending_hide_locked(handle, bundle, count_cancel=True)
            if decision in ("show", "unknown") or (bundle in hidden and not pdec.allow_hide):
                if bundle in hidden:
                    try:
                        script.exports_sync.apply_decision(bundle, "show", "")
                    except Exception:
                        pass
                    hidden.discard(bundle)

    def _observer_command(self, observer_bin, spec):
        command = [str(observer_bin)]
        bundle_filter = (spec.options or {}).get("observer_bundle_filter")
        if bundle_filter:
            command.extend(["--bundle", str(bundle_filter)])
        return command

    def _observer_unavailable_locked(self, handle):
        self._cancel_all_pending_hides_locked(handle, count_cancel=False)
        handle.setdefault("desired_decisions", {}).clear()
        handle["observer_alive"] = False
        handle['observer_connected'] = False
        handle['observer_census_count'] = 0
        handle['observer_last_census_utc'] = None
        handle['observer_census_generation'] = None
        handle["observer_backend"] = None
        handle["observer_ax_trusted"] = None
        for bundle in list(handle["hidden_set"]):
            try:
                response = handle["script"].exports_sync.apply_decision(bundle, "show", "observer_unavailable")
                if isinstance(response, dict) and response.get("returnCode") == 0:
                    handle["hidden_set"].discard(bundle)
            except Exception as exc:
                handle["observer_last_error"] = f"slot restore failed: {exc}"

    def _start_zero_slot_observer(self, observer_bin, spec, handle, pstore, initial_proc=None):
        command = self._observer_command(observer_bin, spec)
        stop = handle["observer_stop"]
        first = [initial_proc] if initial_proc is not None else []
        handle["hide_debounce_ms"] = self._read_hide_debounce_ms(pstore)
        if initial_proc is not None:
            handle["observer_proc"] = initial_proc

        def supervise():
            failures = 0
            try:
                while not stop.is_set() and not handle["detached_event"].is_set():
                    proc = None
                    try:
                        proc = first.pop() if first else self._observer_popen(command)
                        with handle["rpc_lock"]:
                            handle["observer_proc"] = proc
                            handle["observer_pid"] = proc.pid
                            handle["observer_alive"] = True
                            handle["observer_last_error"] = None
                            handle["observer_start_time"] = getattr(proc, "start_time", None)
                            handle["observer_launch_method"] = getattr(proc, "launch_method", "subprocess")
                            handle["observer_owner_app"] = getattr(proc, "owner_app", {})
                            handle['observer_connected'] = isinstance(proc, AppObserverConnection)
                            handle['observer_source_generation'] = getattr(proc, 'generation', None)
                            handle['observer_census_count'] = 0
                            handle['observer_last_census_utc'] = None
                            handle['observer_census_generation'] = None
                            handle["observer_broker"] = getattr(proc, "broker", {})
                        for line in proc.stdout:
                            if stop.is_set() or handle["detached_event"].is_set():
                                break
                            record = json.loads(line)
                            self._apply_observer_record(record, handle, pstore)
                            failures = 0
                    except Exception as exc:
                        with handle["rpc_lock"]:
                            handle["observer_last_error"] = f"{type(exc).__name__}: {exc}"
                    finally:
                        rc = proc.poll() if proc is not None else None
                        if proc is not None:
                            if isinstance(proc, AppObserverConnection):
                                proc.close()
                            else:
                                for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                                    if stream is not None:
                                        stream.close()
                        with handle["rpc_lock"]:
                            self._observer_unavailable_locked(handle)
                            handle["observer_proc"] = None
                            handle["observer_pid"] = None
                            handle["observer_last_exit_code"] = getattr(proc, "observer_returncode", rc)
                            handle["observer_last_connection_exit_code"] = rc if isinstance(proc, AppObserverConnection) else None
                    if stop.is_set() or handle["detached_event"].is_set():
                        break
                    failures += 1
                    delay = min(self.observer_backoff_max, self.observer_backoff_base * (2 ** min(failures - 1, 8)))
                    if stop.wait(delay):
                        break
                    with handle["rpc_lock"]:
                        handle["observer_restart_count"] = int(handle.get("observer_restart_count", 0)) + 1
                        handle["observer_last_restart_utc"] = utc_now()
            finally:
                for proc in first:
                    proc.close()

        thread = threading.Thread(target=supervise, name="ew-app-observer-consumer", daemon=True)
        handle["observer_thread"] = thread
        thread.start()

    def _stop_zero_slot_observer(self, handle):
        handle["observer_stop"].set()
        with handle["rpc_lock"]:
            self._cancel_all_pending_hides_locked(handle, count_cancel=False)
            proc = handle.get("observer_proc")
        if proc is not None:
            if isinstance(proc, AppObserverConnection):
                proc.close()  # Stop consuming; only the App session owns its reader.
            elif proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        thread = handle.get("observer_thread")
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
        stopped = thread is None or not thread.is_alive()
        with handle["rpc_lock"]:
            handle["observer_alive"] = False
            if stopped:
                handle["observer_proc"] = None
                handle["observer_pid"] = None
                handle["observer_thread"] = None
        return stopped

    def load(self, host, spec, expected_sha256, expected_dylib_sha256=None):
        # TOCTOU re-hash right before attach.
        source_bytes = Path(spec.module_path).read_bytes()
        require(sha256_file(spec.module_path) == expected_sha256, "Module SHA-256 drifted right before attach")
        needs_dylib = spec.kind in (NATIVE_DYLIB_PROBE, DOCK_ZERO_SLOT)
        if needs_dylib:
            require(spec.dylib_path is not None and expected_dylib_sha256, f"Missing approved dylib for {spec.kind}")
            require(sha256_file(spec.dylib_path) == expected_dylib_sha256, "Native dylib SHA-256 drifted right before attach")
        observer_bin = None
        if spec.kind == DOCK_ZERO_SLOT:
            require(host.target_bundle_id == DOCK_BUNDLE_ID, "dock_zero_slot resident mode only supports com.apple.dock")
            observer_bin = Path((spec.options or {}).get("space_observer") or (self.repo_root / "build" / "dock-space-observer" / "MacFoundry Observer.app" / "Contents" / "MacOS" / "space-observer"))
            require(observer_bin.is_file(), f"Compiled space-observer binary not found: {observer_bin}")
        initial_proc = None
        session = None
        script = None
        handle = None
        try:
            if spec.kind == DOCK_ZERO_SLOT:
                initial_proc = self._observer_popen(self._observer_command(observer_bin, spec))
            frida_mod, cache_info = self._ensure_frida_ready()
            detached_event = threading.Event()
            detach_reason = []
            session = frida_mod.get_local_device().attach(host.pid)
            def _on_detached(reason, crash):
                detach_reason.append(str(reason))
                detached_event.set()
            session.on("detached", _on_detached)
            script = session.create_script(source_bytes.decode("utf-8"), name=f"ew-daemon-{spec.module_id}", runtime="qjs")
            messages = []
            script.on("message", lambda msg, data: messages.append(msg))
            script.load()
            cache_info["extracted"] = self._fc.inspect_extracted_cache(cache_info["shortRuntimeCache"])
            challenge = secrets.token_hex(24)
            exports = script.exports_sync
            rpc_lock = threading.Lock()
            hidden_set = set()
            observer_stop = threading.Event()
            handle = {
                "kind": spec.kind,
                "session": session,
                "script": script,
                "frida": frida_mod,
                "rpc_lock": rpc_lock,
                "hidden_set": hidden_set,
                "desired_decisions": {},
                "pending_hides": {},
                "debounce_seq": 0,
                "hide_debounce_ms": DEFAULT_HIDE_DEBOUNCE_MS,
                "debounce_stats": {"scheduled": 0, "committed": 0, "cancelled": 0},
                "observer_stop": observer_stop,
                "observer_proc": None,
                "observer_thread": None,
                "observer_alive": False,
                "observer_pid": None,
                "observer_restart_count": 0,
                "observer_last_exit_code": None,
                "observer_last_error": None,
                "observer_last_restart_utc": None,
                "detached_event": detached_event,
                "detach_reason": detach_reason,
                "messages": messages,
            }
            if spec.kind == DOCK_ZERO_SLOT:
                dylib_resolved = str(Path(spec.dylib_path).resolve())
                load_res = exports.load_and_probe(dylib_resolved, challenge)
                require(isinstance(load_res, dict) and load_res.get("loaded") is True, f"DockZeroSlot loadAndProbe failed: {load_res}")
                require(load_res.get("nativePid") == host.pid and load_res.get("runtimePid") == host.pid and load_res.get("nativeUid") == host.uid, "DockZeroSlot PID/UID mismatch")
                require(Path(str(load_res.get("executable", ""))).resolve() == Path(host.executable).resolve(), "DockZeroSlot executable mismatch")
                require(load_res.get("hookInstalled") is True, "DockZeroSlot layout hook not installed")
                require(load_res.get("moduleProbeReturnCode") == 0 and isinstance(load_res.get("moduleProbe"), dict), "DockZeroSlot module probe failed")
                mprobe = load_res["moduleProbe"]
                require(mprobe.get("challenge") == challenge and mprobe.get("modulePid") == host.pid, "DockZeroSlot module probe receipt mismatch")
                receipt = load_res
                pstore = self._resolve_policy_store(spec)
                with rpc_lock:
                    self._sync_native_policy_locked(handle, pstore)
                self._start_zero_slot_observer(observer_bin, spec, handle, pstore, initial_proc=initial_proc)
                initial_proc = None
            else:
                if hasattr(exports, "identity"):
                    receipt = exports.identity(challenge)
                elif hasattr(exports, "probe_identity"):
                    receipt = exports.probe_identity(challenge)
                else:
                    raise RuntimeError("Module script must export identity() or probeIdentity()")
                verify_identity_receipt(
                    receipt,
                    {"pid": host.pid, "uid": host.uid, "executablePath": host.executable},
                    challenge,
                    require_runtime_pid=True,
                )
            return ActiveSession(
                host=host,
                module_id=spec.module_id,
                module_kind=spec.kind,
                code_sha256=expected_sha256,
                dylib_sha256=expected_dylib_sha256 or "",
                loaded_at=utc_now(),
                receipt=receipt,
                handle=handle,
            )
        except BaseException:
            if initial_proc is not None:
                initial_proc.close()
            if handle is not None:
                self._stop_zero_slot_observer(handle)
            if script is not None:
                try:
                    if spec.kind == DOCK_ZERO_SLOT and hasattr(script.exports_sync, "uninstall"):
                        script.exports_sync.uninstall()
                except Exception:
                    pass
                try:
                    script.unload()
                except Exception:
                    pass
            if session is not None:
                try:
                    session.detach()
                except Exception:
                    pass
            raise

    def is_alive(self, active):
        h = active.handle
        if h["detached_event"].is_set() or h["session"].is_detached:
            return False
        obs_thread = h.get("observer_thread")
        if active.module_kind == DOCK_ZERO_SLOT and (not h.get("observer_alive") or
                (obs_thread is not None and not obs_thread.is_alive())):
            return False
        try:
            os.kill(active.host.pid, 0)
            return True
        except OSError:
            return False

    def runtime_metrics(self, active):
        if active is None:
            return {}
        h = active.handle
        lock = h.get("rpc_lock")
        def _extract():
            now = time.monotonic()
            if active.module_kind == DOCK_ZERO_SLOT and ("native_status_checked" not in h or now - h["native_status_checked"] >= 1.0):
                h["native_status_checked"] = now
                try:
                    response = h["script"].exports_sync.sdk_status()
                    require(isinstance(response, dict) and response.get("returnCode") == 0,
                            "Native Dock status returned a nonzero result")
                    require(response.get("nativePid") == active.host.pid and response.get("runtimePid") == active.host.pid,
                            "Native Dock status PID does not match the admitted host")
                    h["native_status"] = response["data"]
                    h["native_status_pid"] = response["nativePid"]
                    h["native_status_observed"] = now
                    h["native_status_utc"] = utc_now()
                    h["native_status_error"] = None
                except Exception as exc:
                    h["native_status_error"] = f"{type(exc).__name__}: {exc}"
            return {
                "observerRestartCount": int(h.get("observer_restart_count", 0)),
                "observerAlive": bool(h.get("observer_alive", False)),
                "observerPid": h.get("observer_pid"),
                "observerLastExitCode": h.get("observer_last_exit_code"),
                "observerLastRestartUTC": h.get("observer_last_restart_utc"),
                "observerBackend": h.get("observer_backend"),
                "observerAXTrusted": h.get("observer_ax_trusted"),
                "observerStartTime": h.get("observer_start_time"),
                "observerLaunchMethod": h.get("observer_launch_method"),
                "observerLastConnectionExitCode": h.get("observer_last_connection_exit_code"),
                "observerOwnerAppPid": (h.get("observer_owner_app") or {}).get("pid"),
                "observerOwnerAppStart": (h.get("observer_owner_app") or {}).get("startTime"),
                "observerBrokerPid": (h.get("observer_broker") or {}).get("pid"),
                "observerBrokerStart": (h.get("observer_broker") or {}).get("startTime"),
                "observerConnected": bool(h.get("observer_connected", False)),
                "observerSourceGeneration": h.get("observer_source_generation"),
                "observerCensusCount": h.get("observer_census_count", 0),
                "observerLastCensusUTC": h.get("observer_last_census_utc"),
                "observerCensusGeneration": h.get("observer_census_generation"),
                "observerLastError": h.get("observer_last_error"),
                "hideDebounceMs": h.get("hide_debounce_ms", DEFAULT_HIDE_DEBOUNCE_MS),
                "pendingHideCount": len(h.get("pending_hides") or {}),
                "debounceStats": dict(h.get("debounce_stats") or {}),
                "nativeStatus": h.get("native_status"),
                "nativeStatusPid": h.get("native_status_pid"),
                "nativeStatusObservedUTC": h.get("native_status_utc"),
                "nativeStatusAgeMs": (now - h["native_status_observed"]) * 1000 if "native_status_observed" in h else None,
                "nativeStatusError": h.get("native_status_error"),
            }
        if lock is not None:
            with lock:
                return _extract()
        return _extract()

    def hidden_bundles(self, active):
        if active is None:
            return []
        h = active.handle
        lock = h.get("rpc_lock")
        hidden = h.get("hidden_set")
        if hidden is None:
            return []
        if lock is not None:
            with lock:
                return sorted(hidden)
        return sorted(hidden)

    def sync_policy(self, active, policy_store):
        if active is None or active.module_kind != DOCK_ZERO_SLOT or policy_store is None:
            return None
        h = active.handle
        restored = []
        debounce_ms = self._read_hide_debounce_ms(policy_store)
        with h["rpc_lock"]:
            if h["detached_event"].is_set() or h["session"].is_detached:
                return {"restored": restored}
            h["hide_debounce_ms"] = debounce_ms
            self._sync_native_policy_locked(h, policy_store)
            hidden = h["hidden_set"]
            if hidden:
                self._sync_hidden_from_module_locked(h)
            applied = []
            for bundle in list((h.get("pending_hides") or {}).keys()):
                pdec = policy_store.evaluate_bundle(bundle, "hide")
                if not pdec.allow_hide:
                    self._cancel_pending_hide_locked(h, bundle, count_cancel=True)
            for bundle in list(hidden):
                pdec = policy_store.evaluate_bundle(bundle, "hide")
                if not pdec.allow_hide:
                    try:
                        h["script"].exports_sync.apply_decision(bundle, "show", "")
                        hidden.discard(bundle)
                        restored.append(bundle)
                    except Exception:
                        pass
            for bundle, (dec, reason) in list((h.get("desired_decisions") or {}).items()):
                if (reason == "no_running_instance" and
                        h["native_policy"]["policyMode"] not in ("all-running", "scoped")):
                    h["desired_decisions"].pop(bundle, None)
                    self._cancel_pending_hide_locked(h, bundle, count_cancel=True)
                    continue
                if dec == "hide" and bundle not in hidden:
                    pdec = policy_store.evaluate_bundle(bundle, "hide")
                    if pdec.allow_hide:
                        if self._schedule_hide_locked(h, bundle, policy_store, debounce_ms):
                            applied.append(bundle)
        return {"restored": sorted(restored), "applied": sorted(applied)}

    def unload(self, active, reason):
        h = active.handle
        observer_stopped = self._stop_zero_slot_observer(h)
        frida_mod = h["frida"]
        script = h["script"]
        session = h["session"]
        was_detached = h["detached_event"].is_set() or session.is_detached
        errors = []
        uninstalled_hooks = None
        dzs_uninstall = None
        post_unload_rejected = None
        with h["rpc_lock"]:
            if not was_detached:
                if active.module_kind == DOCK_ZERO_SLOT:
                    try:
                        dzs_uninstall = script.exports_sync.uninstall()
                    except Exception as exc:
                        errors.append(f"uninstall: {exc}")
                    try:
                        script.unload()
                    except Exception as exc:
                        errors.append(f"script.unload: {exc}")
                    try:
                        script.exports_sync.status()
                        post_unload_rejected = False
                    except frida_mod.InvalidOperationError:
                        post_unload_rejected = True
                    except Exception:
                        post_unload_rejected = True
                else:
                    try:
                        if hasattr(script.exports_sync, "uninstall_hooks"):
                            uninstalled_hooks = script.exports_sync.uninstall_hooks()
                    except Exception as exc:
                        errors.append(f"uninstall_hooks: {exc}")
                    try:
                        script.unload()
                    except Exception as exc:
                        errors.append(f"script.unload: {exc}")
                    try:
                        fn = getattr(script.exports_sync, "identity", None) or getattr(script.exports_sync, "probe_identity", None)
                        if fn is not None:
                            fn("post-unload-check")
                            post_unload_rejected = False
                    except frida_mod.InvalidOperationError:
                        post_unload_rejected = True
                    except Exception:
                        post_unload_rejected = True
            if not session.is_detached:
                try:
                    session.detach()
                except Exception as exc:
                    errors.append(f"session.detach: {exc}")
            h["hidden_set"].clear()
        out = {
            "reason": reason,
            "wasAlreadyDetached": was_detached,
            "sessionDetached": bool(session.is_detached),
            "observerStopped": observer_stopped,
            "uninstalledHooks": uninstalled_hooks,
            "postUnloadRPCRejected": post_unload_rejected,
            "errors": errors,
        }
        if isinstance(dzs_uninstall, dict):
            out["uninstallResult"] = dzs_uninstall
            out["dlcloseAttempted"] = dzs_uninstall.get("dlcloseAttempted")
            out["dlcloseReturn"] = dzs_uninstall.get("dlcloseReturn")
            out["stillResidentAfterDlclose"] = dzs_uninstall.get("stillResidentAfterDlclose")
            out["restoredCount"] = ((dzs_uninstall.get("moduleUninstall") or {}).get("data") or {}).get("restoredCount")
        return out

    def close(self):
        if self._cache_cm is None:
            return {"closed": True, "runtimeCacheRemoved": True}
        cm = self._cache_cm
        info = self._cache_info or {}
        self._cache_cm = None
        self._cache_info = None
        cm.__exit__(None, None, None)
        return {
            "closed": True,
            "shortRuntimeCache": info.get("shortRuntimeCache"),
            "runtimeCacheRemoved": bool(info.get("runtimeCacheRemoved")),
        }

class TargetProcessResolver:
    """Abstract multi-instance running target process resolver."""

    def resolve_all(self, target_bundle_id):
        raise NotImplementedError

    def resolve_batch(self, target_bundle_ids):
        return {tid: (self.resolve_all(tid) or []) for tid in target_bundle_ids}


class RunningAppTargetResolver(TargetProcessResolver):
    """Resolves running same-UID macOS Apps dynamically via NSRunningApplication / NSWorkspace."""

    def __init__(self, *, verify_signature=False):
        self.verify_signature = bool(verify_signature)

    def resolve_all(self, target_bundle_id):
        return discover_running_targets(target_bundle_id, verify_signature=self.verify_signature)

    def resolve_batch(self, target_bundle_ids):
        return discover_running_targets_batch(target_bundle_ids, verify_signature=self.verify_signature)

class FridaSDKSessionHandle:
    """Live Frida session + universal SDK v1 RPC script handle."""

    def __init__(self, session, script):
        self.session = session
        self.script = script
        self.rpc = script.exports_sync
        self._detached_event = threading.Event()
        self.detach_reasons = []
        if hasattr(session, "on"):
            session.on("detached", self._on_detached)

    def _on_detached(self, reason, crash=None):
        self.detach_reasons.append(str(reason))
        self._detached_event.set()

    def is_detached(self):
        return self._detached_event.is_set() or bool(getattr(self.session, "is_detached", False))

    def detach(self):
        if not self.is_detached():
            try:
                self.script.unload()
            except Exception:
                pass
            try:
                self.session.detach()
            except Exception:
                pass
        self._detached_event.set()


class SDKModuleLoaderBackend:
    """Pluggable SDK v1 native module loader backend (Frida / Native loader)."""

    def attach(self, identity, module_id, dylib_path):
        raise NotImplementedError

    def close(self):
        return {"closed": True}


class FridaSDKModuleBackend(SDKModuleLoaderBackend):
    """Real Frida SDK v1 native dylib loader using universal WindowEnhancerProbe.js RPC bridge."""

    def __init__(self, repo_root, *, frida_backend=None, bridge_script_path=None):
        self.repo_root = Path(repo_root).resolve()
        self._frida_backend = frida_backend
        self.bridge_script_path = (
            Path(bridge_script_path).resolve()
            if bridge_script_path is not None
            else (self.repo_root / "Modules" / "WindowEnhancer" / "WindowEnhancerProbe.js")
        )
        self._fc = None
        self._cache_cm = None
        self._cache_info = None
        self._frida = None

    def _ensure_frida(self):
        if self._frida_backend is not None:
            frida_mod, _ = self._frida_backend._ensure_frida_ready()
            return frida_mod
        if self._fc is None:
            self._fc = _load_frida_cache_module(self.repo_root)
        if self._cache_cm is None:
            self._cache_cm = self._fc.short_frida_cache()
            self._cache_info = self._cache_cm.__enter__()
        if self._frida is None:
            import frida
            require(frida.__version__ == PINNED_FRIDA_VERSION, f"Expected pinned Frida {PINNED_FRIDA_VERSION}")
            self._frida = frida
        return self._frida

    def attach(self, identity, module_id, dylib_path):
        require(self.bridge_script_path.is_file(), f"SDK v1 bridge script not found: {self.bridge_script_path}")
        frida_mod = self._ensure_frida()
        session = frida_mod.get_local_device().attach(int(identity["pid"]))
        script = None
        try:
            script = session.create_script(
                self.bridge_script_path.read_text(encoding="utf-8"),
                name=f"ew-sdk-{module_id}",
                runtime="qjs",
            )
            script.load()
            return FridaSDKSessionHandle(session, script)
        except BaseException:
            if script is not None:
                try:
                    script.unload()
                except Exception:
                    pass
            try:
                session.detach()
            except Exception:
                pass
            raise

    def close(self):
        if self._cache_cm is None:
            return {"closed": True, "runtimeCacheRemoved": True}
        cm = self._cache_cm
        info = self._cache_info or {}
        self._cache_cm = None
        self._cache_info = None
        cm.__exit__(None, None, None)
        return {
            "closed": True,
            "shortRuntimeCache": info.get("shortRuntimeCache"),
            "runtimeCacheRemoved": bool(info.get("runtimeCacheRemoved")),
        }


@dataclass
class RegistryModuleSession:
    module_id: str
    target_bundle_id: str
    pid: int
    uid: int
    process_start: str
    executable_path: str
    dylib_path: str
    dylib_sha256: str
    handle: object
    staged: dict = None
    loaded: bool = False
    owns_lifecycle: bool = False
    enabled: bool = False
    config_hash: str = ""
    last_failed_config_hash: str = ""
    config_version: int = 1
    active_hooks: int = 0
    fault_count: int = 0
    metrics: dict = field(default_factory=dict)
    state: str = "not_loaded"
    last_error: str = None
    unload_pending: bool = False

    @property
    def key(self):
        return (self.module_id, self.target_bundle_id, self.pid, self.process_start)

    def instance_receipt(self, approved):
        return {
            "bundleId": self.target_bundle_id,
            "pid": self.pid,
            "processStart": self.process_start,
            "approved": bool(approved),
            "state": self.state,
            "activeHooks": int(self.active_hooks),
            "configVersion": self.config_version if (self.loaded or self.enabled) else None,
            "lastError": self.last_error,
        }


def _default_dylib_codesign_verify(path):
    if sys.platform != "darwin":
        return {"checked": False, "verified": None, "reason": "skipped_non_darwin"}
    proc = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", "--verbose=2", str(path)],
        capture_output=True, text=True, timeout=20,
    )
    if proc.returncode != 0:
        raise ValidationError(
            f"Strict codesign verification failed for {path} (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()[:300]}"
        )
    return {"checked": True, "verified": True, "output": (proc.stderr or proc.stdout).strip()}


class RegistryModuleReconciler:
    """Multi-target ABI v1 resident module coordinator backed by ModuleRegistry + AdmissionStore."""

    def __init__(
        self,
        store,
        modules_dir,
        *,
        repo_root=None,
        target_resolver=None,
        sdk_backend=None,
        stager=None,
        excluded_module_ids=(BUILTIN_DOCK_MODULE_ID,),
        excluded_targets=(DOCK_BUNDLE_ID,),
        writer_identity=None,
        event_sink=None,
        clock=None,
        max_consecutive_failures=3,
        backoff_base=1.0,
        backoff_max=30.0,
        probe_interval=0.0,
        state_heartbeat_interval=10.0,
    ):
        if max_consecutive_failures < 1:
            raise ValueError("max_consecutive_failures must be >= 1")
        if backoff_base < 0 or backoff_max < backoff_base:
            raise ValueError("Invalid backoff_base / backoff_max")
        self.store = store
        self.modules_dir = Path(modules_dir)
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else None
        self.target_resolver = target_resolver if target_resolver is not None else RunningAppTargetResolver()
        self.sdk_backend = sdk_backend if sdk_backend is not None else (
            FridaSDKModuleBackend(self.repo_root) if self.repo_root is not None else None
        )
        self.stager = stager
        self.excluded_module_ids = set(excluded_module_ids or ())
        self.excluded_targets = set(excluded_targets or ())
        self._writer_identity = writer_identity
        self._event_sink = event_sink
        self._clock = clock or time.monotonic
        self.max_consecutive_failures = int(max_consecutive_failures)
        self.backoff_base = float(backoff_base)
        self.backoff_max = float(backoff_max)
        self.probe_interval = max(0.0, float(probe_interval))
        self.state_heartbeat_interval = max(0.0, float(state_heartbeat_interval))
        self.sessions = {}
        self._failure_state = {}
        self._last_probe_at = None
        self._cached_live_by_target = {}
        self._cached_live_map_by_target = {}
        self._cached_targets_set = set()
        self._last_state_write = {}
        self._latest_snapshot = {}
        self._known_state_paths = {}
        self.counters = {
            "cycles": 0,
            "loads": 0,
            "loadFailures": 0,
            "configures": 0,
            "unloads": 0,
            "unloadNacks": 0,
            "exits": 0,
            "backoffSkips": 0,
            "circuitSkips": 0,
            "circuitTrips": 0,
            "probeCalls": 0,
            "probeCacheHits": 0,
            "stateWrites": 0,
            "stateWriteSkips": 0,
            "stateWriteConflicts": 0,
        }
    def _emit(self, event_name, module_id, target_bundle_id=None, details=None):
        if callable(self._event_sink):
            try:
                self._event_sink(event_name, module_id, target_bundle_id, details or {})
            except Exception:
                pass

    def _scan_installed_modules(self):
        installed = {}
        if not self.modules_dir.is_dir():
            return installed
        for child in sorted(self.modules_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            mf_path = child / "module.json"
            if not mf_path.is_file():
                continue
            try:
                manifest = load_manifest_file(mf_path)
            except (ValidationError, ManifestValidationError, OSError, ValueError):
                continue
            mid = manifest["id"]
            if mid != child.name or mid in self.excluded_module_ids:
                continue
            if manifest.get("abiVersion") != 1:
                continue
            non_dock_targets = [
                t["bundleId"] for t in manifest["targets"]
                if t["bundleId"] not in self.excluded_targets
            ]
            if not non_dock_targets:
                continue
            dylib_path = child / manifest["entryDylib"]
            state_path = child / "state.json"
            config_path = child / "config.json"
            self._known_state_paths[mid] = state_path
            load_error = None
            state = None
            config = None
            try:
                state = load_module_state(state_path, mid)
                raw_cfg = read_json_file(config_path, default={})
                config = validate_config(
                    raw_cfg,
                    manifest["configSchema"],
                    manifest["defaultConfig"],
                    apply_defaults=True,
                )
            except (IPCCorruptionError, ManifestValidationError, ValidationError, OSError, ValueError) as exc:
                load_error = f"{type(exc).__name__}: {exc}"
                state = {"enabled": False, "configVersion": 1}
                config = dict(manifest.get("defaultConfig") or {})
            installed[mid] = {
                "dir": child,
                "manifest": manifest,
                "dylib_path": dylib_path,
                "state_path": state_path,
                "state": state,
                "config_path": config_path,
                "config": config,
                "non_dock_targets": non_dock_targets,
                "load_error": load_error,
            }
        return installed

    @staticmethod
    def _refresh_session_status(session):
        try:
            st = session.handle.rpc.status()
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        if not isinstance(st, dict) or st.get("returnCode") != 0 or not isinstance(st.get("data"), dict):
            return False, f"status returned invalid/nonzero result: {st}"
        data = st["data"]
        session.active_hooks = int(data.get("activeHooks", 0))
        session.fault_count = int(data.get("faultCount", 0))
        session.metrics = dict(data.get("metrics") or {})
        raw_state = data.get("state")
        session.enabled = raw_state == "enabled"
        if session.last_error is None:
            session.state = "active" if session.enabled else str(raw_state or "disabled")
        return True, data

    def _teardown_session(self, session, reason):
        if session.handle.is_detached():
            try:
                session.handle.detach()
            except Exception:
                pass
            self.sessions.pop(session.key, None)
            self.counters["exits"] += 1
            self._emit("registry_session_exited", session.module_id, session.target_bundle_id, {"pid": session.pid, "reason": reason})
            return {"unloaded": True, "alreadyDetached": True}
        if not session.loaded:
            try:
                session.handle.detach()
            except Exception:
                pass
            self.sessions.pop(session.key, None)
            return {"unloaded": True, "alreadyDetached": False}
        if not session.owns_lifecycle:
            session.unload_pending = True
            session.state = "error"
            if not session.last_error:
                session.last_error = f"Cannot release unconfirmed lifecycle ({reason}); session retained"
            self.counters["unloadNacks"] += 1
            return {"unloaded": False, "nack": True, "stage": "ownership", "error": session.last_error}
        if session.enabled:
            try:
                dis = session.handle.rpc.disable()
            except Exception as exc:
                dis = {"error": f"{type(exc).__name__}: {exc}"}
            if not isinstance(dis, dict) or dis.get("returnCode") != 0:
                session.unload_pending = True
                session.state = "error"
                session.last_error = f"disable NACK ({reason}): {json.dumps(dis, sort_keys=True)}"
                self._refresh_session_status(session)
                self.counters["unloadNacks"] += 1
                self._emit("registry_session_unload_nack", session.module_id, session.target_bundle_id, {"pid": session.pid, "stage": "disable", "error": session.last_error})
                return {"unloaded": False, "nack": True, "stage": "disable", "error": session.last_error}
            session.enabled = False
            self._refresh_session_status(session)
        try:
            ul = session.handle.rpc.unload()
        except Exception as exc:
            ul = {"uninstalled": False, "error": f"{type(exc).__name__}: {exc}"}
        clean_unload = (
            isinstance(ul, dict)
            and ul.get("uninstalled") is True
            and ul.get("unloadReturnCode") == 0
            and ul.get("dlcloseAttempted") is True
            and ul.get("dlcloseReturn") == 0
            and ul.get("stillResidentAfterDlclose") is False
        )
        if not clean_unload:
            # Strict NACK contract: never force dlclose or detach; retain session and record lastError.
            session.unload_pending = True
            session.state = "error"
            session.last_error = f"unload NACK ({reason}): {json.dumps(ul, sort_keys=True)}"
            self._refresh_session_status(session)
            self.counters["unloadNacks"] += 1
            self._emit("registry_session_unload_nack", session.module_id, session.target_bundle_id, {"pid": session.pid, "stage": "unload", "result": ul})
            return {"unloaded": False, "nack": True, "stage": "unload", "result": ul, "error": session.last_error}
        session.loaded = False
        session.owns_lifecycle = False
        session.enabled = False
        session.unload_pending = False
        session.active_hooks = 0
        session.state = "disabled"
        session.last_error = None
        try:
            session.handle.detach()
        except Exception:
            pass
        self._remove_owned_stage(session)
        self.sessions.pop(session.key, None)
        self.counters["unloads"] += 1
        self._emit("registry_session_unloaded", session.module_id, session.target_bundle_id, {"pid": session.pid, "reason": reason, "result": ul})
        return {"unloaded": True, "nack": False, "result": ul}

    @staticmethod
    def _remove_owned_stage(session):
        staged = getattr(session, "staged", None)
        if isinstance(staged, dict) and not staged.get("reused") and staged.get("stagedPath"):
            try:
                p = Path(staged["stagedPath"])
                if p.is_file() and sha256_file(p) == staged.get("stagedSha256"):
                    p.unlink()
            except OSError:
                pass
        session.staged = None

    def _stage_for_target(self, dylib_path, module_id, target_bundle_id, live_sha):
        if self.stager is not None:
            staged = self.stager(dylib_path, module_id, target_bundle_id, live_sha)
            if isinstance(staged, (str, Path)):
                return {"stagedPath": str(staged), "stagedSha256": live_sha, "reused": True}
            if not isinstance(staged, dict) or not staged.get("stagedPath"):
                raise ValidationError(f"Invalid staging result for {module_id} -> {target_bundle_id}")
            return staged
        if sys.platform == "darwin":
            return stage_verified_binary(
                dylib_path,
                module_id,
                target_bundle_id,
                live_sha,
                verify_signature=_default_dylib_codesign_verify,
            )
        return {"stagedPath": str(dylib_path.resolve()), "stagedSha256": live_sha, "reused": True}

    def _load_session(self, entry, target_bundle_id, proc, expected_sha256):
        if self.sdk_backend is None:
            return None, "SDK module loader backend is not configured"
        manifest = entry["manifest"]
        mid = manifest["id"]
        dylib_path = entry["dylib_path"]
        # TOCTOU re-hash right before staging & attach.
        try:
            live_sha = sha256_file(dylib_path)
        except OSError as exc:
            return None, f"Failed to hash dylib before attach: {exc}"
        if live_sha != expected_sha256:
            return None, f"Dylib SHA-256 drifted before attach ({live_sha} != {expected_sha256})"
        if manifest.get("native") and live_sha != manifest["native"]["binarySHA256"]:
            return None, "Dylib SHA-256 does not match native build pin"
        try:
            staged = self._stage_for_target(dylib_path, mid, target_bundle_id, live_sha)
        except (ValidationError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return None, f"staging failed: {type(exc).__name__}: {exc}"
        load_path = str(staged["stagedPath"])
        handle = None
        try:
            handle = self.sdk_backend.attach(proc, mid, Path(load_path))
        except Exception as exc:
            return None, f"attach failed: {type(exc).__name__}: {exc}"
        session = RegistryModuleSession(
            module_id=mid,
            target_bundle_id=target_bundle_id,
            pid=proc["pid"],
            uid=proc["uid"],
            process_start=proc["processStart"],
            executable_path=proc["executablePath"],
            dylib_path=load_path,
            dylib_sha256=live_sha,
            handle=handle,
            staged=staged,
            config_version=int(entry["state"].get("configVersion", 1)),
        )
        challenge = secrets.token_hex(24)
        caps_mask = capabilities_bitmask(manifest["capabilities"])
        try:
            init_res = handle.rpc.load_and_init(load_path, target_bundle_id, challenge, caps_mask)
        except Exception as exc:
            try:
                handle.detach()
            except Exception:
                pass
            return None, f"load_and_init failed: {type(exc).__name__}: {exc}"
        if not isinstance(init_res, dict) or init_res.get("loaded") is not True:
            try:
                handle.detach()
            except Exception:
                pass
            return None, f"dlopen/load failed: {init_res}"
        init_rc = init_res.get("initReturnCode")
        if init_rc != 0:
            # Module explicitly refused initialization (no hooks/lifecycle owned): clean detach immediately
            # so we never leak a zombie Frida session, and let per-PID backoff/circuit-breaker govern retries.
            try:
                handle.detach()
            except Exception:
                pass
            return None, f"init rejected (initReturnCode={init_rc}): {json.dumps(init_res, sort_keys=True)}"
        session.loaded = True
        desc = init_res.get("manifest") or {}
        probe = init_res.get("probe") or {}
        receipt_ok = (
            init_res.get("probeReturnCode") == 0
            and init_res.get("nativePid") == proc["pid"]
            and init_res.get("runtimePid") == proc["pid"]
            and init_res.get("nativeUid") == proc["uid"]
            and init_res.get("executable") == proc["executablePath"]
            and desc.get("abiVersion") == 1
            and desc.get("moduleId") == mid
            and probe.get("challenge") == challenge
            and probe.get("modulePid") == proc["pid"]
            and probe.get("moduleId") == mid
        )
        if not receipt_ok:
            session.owns_lifecycle = False
            session.state = "error"
            session.last_error = f"probe/receipt rejected after init: {json.dumps(init_res, sort_keys=True)}"
            self.sessions[session.key] = session
            return session, session.last_error
        session.owns_lifecycle = True
        cfg_json = json.dumps(entry["config"], sort_keys=True, separators=(",", ":"))
        try:
            en_res = handle.rpc.enable(cfg_json)
        except Exception as exc:
            en_res = {"error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(en_res, dict) or en_res.get("returnCode") != 0:
            session.state = "error"
            session.last_failed_config_hash = cfg_json
            session.last_error = f"enable failed: {en_res}"
            self._refresh_session_status(session)
            self.sessions[session.key] = session
            return session, session.last_error
        session.config_hash = cfg_json
        ok_st, st_info = self._refresh_session_status(session)
        if not ok_st or not session.enabled:
            session.state = "error"
            session.last_failed_config_hash = cfg_json
            session.last_error = f"enable not confirmed by status: {st_info}"
            self.sessions[session.key] = session
            return session, session.last_error
        session.state = "active"
        session.last_error = None
        self.sessions[session.key] = session
        self.counters["loads"] += 1
        self._emit("registry_session_loaded", mid, target_bundle_id, {"pid": proc["pid"], "processStart": proc["processStart"], "dylibSha256": live_sha, "stagedPath": load_path})
        return session, None

    def _write_module_state_back(self, state_path, module_id, summary, *, daemon_alive=True, expected_enabled=None, force=False, now=None):
        if not state_path.parent.is_dir():
            return False
        cur_now = self._clock() if now is None else now
        semantic = json.dumps({
            "state": summary["state"],
            "instances": summary["instances"],
            "activeHooks": summary["activeHooks"],
            "faultCount": summary["faultCount"],
            "configVersion": summary["configVersion"],
            "lastError": summary["lastError"],
            "metrics": summary["metrics"],
            "daemonAlive": bool(daemon_alive),
        }, sort_keys=True, separators=(",", ":"))
        prev = self._last_state_write.get(module_id)
        dirty = prev is None or prev[0] != semantic
        heartbeat_due = daemon_alive and (prev is None or (cur_now - prev[1]) >= self.state_heartbeat_interval)
        if not force and not dirty and not heartbeat_due:
            self.counters["stateWriteSkips"] += 1
            return False
        try:
            disk = load_module_state(state_path, module_id)
        except Exception:
            return False
        if expected_enabled is not None and bool(disk.get("enabled")) != bool(expected_enabled):
            # Concurrent toggle-module changed enabled on disk mid-cycle; do not clobber user intent.
            self.counters["stateWriteConflicts"] += 1
            return False
        disk["state"] = summary["state"]
        disk["activeHooks"] = summary["activeHooks"]
        disk["faultCount"] = summary["faultCount"]
        if summary.get("configVersion") is not None:
            disk["configVersion"] = max(int(disk.get("configVersion", 1)), int(summary["configVersion"]))
        disk["metrics"] = summary["metrics"]
        disk["instances"] = summary["instances"]
        disk["lastError"] = summary["lastError"]
        if daemon_alive:
            disk["residentDaemon"] = {
                "pid": os.getpid(),
                "updatedAtUTC": utc_now(),
                "writerIdentity": self._writer_identity,
                "active": summary["state"] == "active",
            }
        else:
            disk.pop("residentDaemon", None)
        try:
            save_module_state(state_path, disk)
            self._last_state_write[module_id] = (semantic, cur_now)
            self.counters["stateWrites"] += 1
            return True
        except Exception:
            return False

    def _resolve_targets_cached(self, targets_to_resolve, my_uid, now):
        if not targets_to_resolve:
            self._cached_live_by_target = {}
            self._cached_live_map_by_target = {}
            self._cached_targets_set = set()
            return {}, {}
        any_detached = any(s.handle.is_detached() for s in self.sessions.values())
        need_probe = (
            self.probe_interval <= 0.0
            or self._last_probe_at is None
            or (now - self._last_probe_at) >= self.probe_interval
            or not targets_to_resolve.issubset(self._cached_targets_set)
            or any_detached
        )
        if not need_probe:
            self.counters["probeCacheHits"] += 1
            return (
                {tid: list(self._cached_live_by_target.get(tid, [])) for tid in targets_to_resolve},
                {tid: dict(self._cached_live_map_by_target.get(tid, {})) for tid in targets_to_resolve},
            )
        sorted_targets = sorted(targets_to_resolve)
        self.counters["probeCalls"] += 1
        try:
            raw_by_target = self.target_resolver.resolve_batch(sorted_targets) or {}
        except Exception:
            raw_by_target = {}
        live_by_target = {}
        live_map_by_target = {}
        for tid in sorted_targets:
            raw_procs = raw_by_target.get(tid) or []
            valid_procs = []
            proc_map = {}
            for p in raw_procs:
                if not isinstance(p, dict):
                    continue
                if (p.get("bundleId") != tid or type(p.get("pid")) is not int or p["pid"] <= 0
                        or p.get("uid") != my_uid or not p.get("processStart") or not p.get("executablePath")):
                    continue
                pkey = (p["pid"], p["processStart"])
                if pkey not in proc_map:
                    proc_map[pkey] = p
                    valid_procs.append(p)
            live_by_target[tid] = valid_procs
            live_map_by_target[tid] = proc_map
        self._last_probe_at = now
        self._cached_live_by_target = live_by_target
        self._cached_live_map_by_target = live_map_by_target
        self._cached_targets_set = set(sorted_targets)
        return live_by_target, live_map_by_target

    def _record_load_failure(self, fkey, err_msg, now):
        entry = self._failure_state.get(fkey) or {"failures": 0, "next_retry_at": 0.0, "circuit_open": False, "last_error": ""}
        failures = int(entry["failures"]) + 1
        delay = min(self.backoff_max, self.backoff_base * (2 ** (failures - 1))) if self.backoff_base > 0 else 0.0
        circuit_open = failures >= self.max_consecutive_failures
        was_open = bool(entry["circuit_open"])
        self._failure_state[fkey] = {
            "failures": failures,
            "next_retry_at": now + delay,
            "circuit_open": circuit_open,
            "last_error": err_msg,
        }
        if circuit_open and not was_open:
            self.counters["circuitTrips"] += 1
            self._emit("registry_session_circuit_opened", fkey[0], fkey[1], {"pid": fkey[2], "processStart": fkey[3], "failures": failures, "error": err_msg})

    def reconcile_once(self):
        self.counters["cycles"] += 1
        now = self._clock()
        adm_status = self.store.status()
        gate1_ok = (not adm_status["corrupt"]) and bool(adm_status["env_opt_in"])
        installed = self._scan_installed_modules()
        my_uid = os.getuid()

        targets_to_resolve = {s.target_bundle_id for s in self.sessions.values()}
        if gate1_ok:
            for entry in installed.values():
                if entry["state"].get("enabled") and not entry["load_error"]:
                    targets_to_resolve.update(entry["non_dock_targets"])

        live_by_target, live_map_by_target = self._resolve_targets_cached(targets_to_resolve, my_uid, now)

        # Prune stale per-instance failure/circuit entries whose process exited or module was disabled/removed.
        for fkey in list(self._failure_state.keys()):
            f_mid, f_tid, f_pid, f_start, _f_sha = fkey
            f_entry = installed.get(f_mid)
            if (f_entry is None or not f_entry["state"].get("enabled") or not gate1_ok
                    or (f_pid, f_start) not in live_map_by_target.get(f_tid, {})):
                self._failure_state.pop(fkey, None)

        # 1. Reconcile existing tracked sessions (exit cleanup, revocation/disable/tamper teardown, hot config).
        for session in list(self.sessions.values()):
            proc_map = live_map_by_target.get(session.target_bundle_id, {})
            live_proc = proc_map.get((session.pid, session.process_start))
            if (live_proc is None or live_proc.get("executablePath") != session.executable_path
                    or live_proc.get("uid") != session.uid or session.handle.is_detached()):
                try:
                    session.handle.detach()
                except Exception:
                    pass
                self._remove_owned_stage(session)
                self.sessions.pop(session.key, None)
                self.counters["exits"] += 1
                self._emit("registry_session_exited", session.module_id, session.target_bundle_id, {"pid": session.pid, "processStart": session.process_start})
                continue

            entry = installed.get(session.module_id)
            teardown_reason = None
            if adm_status["corrupt"]:
                teardown_reason = "admission_store_corrupt"
            elif not gate1_ok:
                teardown_reason = "gate1_disabled"
            elif entry is None:
                teardown_reason = "module_uninstalled"
            elif entry["load_error"]:
                teardown_reason = "module_corrupt"
            elif not entry["state"].get("enabled"):
                teardown_reason = "module_disabled"
            elif not entry["dylib_path"].is_file():
                teardown_reason = "dylib_missing"
            else:
                dec = self.store.evaluate(session.module_id, session.target_bundle_id, module_path=entry["dylib_path"])
                native_pin = (entry["manifest"].get("native") or {}).get("binarySHA256")
                if not dec.allowed:
                    teardown_reason = f"admission_denied:{dec.code}"
                elif native_pin and dec.actual_sha256 != native_pin:
                    teardown_reason = "native_pin_mismatch"
                elif dec.actual_sha256 != session.dylib_sha256:
                    teardown_reason = "dylib_sha_changed"

            if teardown_reason is not None:
                self._teardown_session(session, teardown_reason)
                continue

            # Session remains authorized and enabled -> ensure enabled, hot-configure on change, refresh status.
            if session.loaded and session.owns_lifecycle:
                cfg_json = json.dumps(entry["config"], sort_keys=True, separators=(",", ":"))
                if not session.enabled:
                    if cfg_json != session.last_failed_config_hash:
                        try:
                            en_res = session.handle.rpc.enable(cfg_json)
                        except Exception as exc:
                            en_res = {"error": f"{type(exc).__name__}: {exc}"}
                        if isinstance(en_res, dict) and en_res.get("returnCode") == 0:
                            session.enabled = True
                            session.config_hash = cfg_json
                            session.last_failed_config_hash = ""
                            session.unload_pending = False
                            session.last_error = None
                        else:
                            session.last_failed_config_hash = cfg_json
                            session.state = "error"
                            session.last_error = f"re-enable failed: {en_res}"
                elif cfg_json != session.config_hash and cfg_json != session.last_failed_config_hash:
                    try:
                        cfg_res = session.handle.rpc.configure(cfg_json)
                    except Exception as exc:
                        cfg_res = {"error": f"{type(exc).__name__}: {exc}"}
                    if isinstance(cfg_res, dict) and cfg_res.get("returnCode") == 0:
                        session.config_hash = cfg_json
                        session.last_failed_config_hash = ""
                        disk_ver = int(entry["state"].get("configVersion", 1))
                        session.config_version = max(session.config_version + 1, disk_ver)
                        session.last_error = None
                        self.counters["configures"] += 1
                        self._emit("registry_session_configured", session.module_id, session.target_bundle_id, {"pid": session.pid, "configVersion": session.config_version})
                    else:
                        session.last_failed_config_hash = cfg_json
                        session.last_error = f"configure failed: {cfg_res}"
                        session.state = "error"
                ok_st, st_info = self._refresh_session_status(session)
                if not ok_st:
                    session.state = "error"
                    session.last_error = str(st_info)

        # 2. Load newly authorized/started target instances (with per-instance backoff & circuit breaker).
        transient_errors = {}
        for mid, entry in installed.items():
            if entry["load_error"] or not entry["state"].get("enabled") or not gate1_ok:
                continue
            dylib_path = entry["dylib_path"]
            native_pin = (entry["manifest"].get("native") or {}).get("binarySHA256")
            for tid in entry["non_dock_targets"]:
                if not dylib_path.is_file():
                    transient_errors.setdefault(mid, []).append({
                        "bundleId": tid, "pid": None, "processStart": None, "approved": False,
                        "state": "error", "activeHooks": 0, "configVersion": None,
                        "lastError": f"Installed dylib missing: {dylib_path}",
                    })
                    continue
                dec = self.store.evaluate(mid, tid, module_path=dylib_path)
                if native_pin and dec.actual_sha256 and dec.actual_sha256 != native_pin:
                    transient_errors.setdefault(mid, []).append({
                        "bundleId": tid, "pid": None, "processStart": None, "approved": False,
                        "state": "error", "activeHooks": 0, "configVersion": None,
                        "lastError": "Native build SHA-256 mismatch",
                    })
                    continue
                if not dec.allowed:
                    if dec.code in ("sha256_mismatch", "store_corrupt"):
                        transient_errors.setdefault(mid, []).append({
                            "bundleId": tid, "pid": None, "processStart": None, "approved": False,
                            "state": "error", "activeHooks": 0, "configVersion": None,
                            "lastError": dec.reason,
                        })
                    continue
                for proc in live_by_target.get(tid, []):
                    skey = (mid, tid, proc["pid"], proc["processStart"])
                    if skey in self.sessions:
                        continue
                    fkey = (mid, tid, proc["pid"], proc["processStart"], dec.actual_sha256)
                    # Reset older SHA failure records for this same (mid, tid, pid, start).
                    for old_key in [k for k in self._failure_state if k[:4] == skey and k[4] != dec.actual_sha256]:
                        self._failure_state.pop(old_key, None)
                    fstate = self._failure_state.get(fkey)
                    if fstate is not None:
                        if fstate["circuit_open"]:
                            self.counters["circuitSkips"] += 1
                            transient_errors.setdefault(mid, []).append({
                                "bundleId": tid, "pid": proc["pid"], "processStart": proc["processStart"],
                                "approved": True, "state": "error", "activeHooks": 0,
                                "configVersion": None,
                                "lastError": f"circuit_open (failures={fstate['failures']}): {fstate['last_error']}",
                            })
                            continue
                        if now < fstate["next_retry_at"]:
                            self.counters["backoffSkips"] += 1
                            transient_errors.setdefault(mid, []).append({
                                "bundleId": tid, "pid": proc["pid"], "processStart": proc["processStart"],
                                "approved": True, "state": "error", "activeHooks": 0,
                                "configVersion": None,
                                "lastError": f"backoff_wait: {fstate['last_error']}",
                            })
                            continue
                    sess, err = self._load_session(entry, tid, proc, dec.actual_sha256)
                    if err is not None:
                        self.counters["loadFailures"] += 1
                        self._record_load_failure(fkey, err, now)
                        if sess is None:
                            transient_errors.setdefault(mid, []).append({
                                "bundleId": tid, "pid": proc["pid"], "processStart": proc["processStart"],
                                "approved": True, "state": "error", "activeHooks": 0,
                                "configVersion": None, "lastError": err,
                            })
                    else:
                        self._failure_state.pop(fkey, None)
        new_snapshot = {}
        all_mids = sorted(set(installed.keys()) | {s.module_id for s in self.sessions.values()})
        for mid in all_mids:
            entry = installed.get(mid)
            mod_sessions = sorted(
                [s for s in self.sessions.values() if s.module_id == mid],
                key=lambda s: (s.target_bundle_id, s.pid, s.process_start),
            )
            instances = []
            covered_targets = set()
            for s in mod_sessions:
                approved_now = False
                if entry is not None and entry["dylib_path"].is_file():
                    approved_now = self.store.evaluate(
                        mid, s.target_bundle_id, module_path=entry["dylib_path"]
                    ).gate2_module_approved
                instances.append(s.instance_receipt(approved_now))
                covered_targets.add(s.target_bundle_id)
            for err_row in transient_errors.get(mid, []):
                instances.append(err_row)
                covered_targets.add(err_row["bundleId"])
            if entry is not None and entry["state"].get("enabled") and not entry["load_error"] and gate1_ok:
                for tid in entry["non_dock_targets"]:
                    if tid in covered_targets:
                        continue
                    if entry["dylib_path"].is_file():
                        dec = self.store.evaluate(mid, tid, module_path=entry["dylib_path"])
                        if dec.allowed:
                            instances.append({
                                "bundleId": tid, "pid": None, "processStart": None, "approved": True,
                                "state": "host_absent", "activeHooks": 0, "configVersion": None,
                                "lastError": None,
                            })
            active_instances = [i for i in instances if i["state"] == "active"]
            error_instances = [i for i in instances if i["state"] == "error"]
            enabled_flag = bool(entry["state"].get("enabled")) if entry is not None else False
            if error_instances and not active_instances:
                agg_state = "error"
            elif active_instances:
                agg_state = "active"
            elif enabled_flag:
                agg_state = "waiting_for_host" if gate1_ok else "denied"
            else:
                agg_state = "disabled"
            active_hooks = sum(int(i.get("activeHooks", 0)) for i in instances)
            fault_count = sum(int(s.fault_count) for s in mod_sessions)
            disk_ver = int(entry["state"].get("configVersion", 1)) if entry is not None else 1
            sess_vers = [s.config_version for s in mod_sessions if s.config_version is not None]
            config_version = max([disk_ver, *sess_vers])
            if len(mod_sessions) == 1:
                metrics = dict(mod_sessions[0].metrics)
            elif len(mod_sessions) > 1:
                metrics = {f"{s.target_bundle_id}:{s.pid}": dict(s.metrics) for s in mod_sessions}
            else:
                metrics = {}
            last_error = next((i["lastError"] for i in instances if i.get("lastError")), None)
            if last_error is None and entry is not None and entry["load_error"]:
                last_error = entry["load_error"]
                agg_state = "error"
            elif last_error is None and enabled_flag and not gate1_ok:
                last_error = "Admission store is corrupt" if adm_status["corrupt"] else "Gate 1 env_opt_in is disabled"
            summary = {
                "moduleId": mid,
                "enabled": enabled_flag,
                "state": agg_state,
                "activeHooks": active_hooks,
                "faultCount": fault_count,
                "configVersion": config_version,
                "metrics": metrics,
                "lastError": last_error,
                "instances": instances,
                "runtimeSource": "resident_daemon",
                "updatedAtUTC": utc_now(),
            }
            if active_instances:
                summary["hostPid"] = active_instances[0]["pid"]
                summary["targetBundleId"] = active_instances[0]["bundleId"]
            new_snapshot[mid] = summary
            if entry is not None:
                self._write_module_state_back(
                    entry["state_path"],
                    mid,
                    summary,
                    daemon_alive=True,
                    expected_enabled=enabled_flag,
                    now=now,
                )

        self._latest_snapshot = new_snapshot
        return dict(self._latest_snapshot)

    def snapshot(self):
        return json.loads(json.dumps(self._latest_snapshot))

    def shutdown(self, reason="shutdown"):
        unloaded = []
        retained = []
        for session in list(self.sessions.values()):
            res = self._teardown_session(session, reason=reason)
            if res.get("unloaded"):
                unloaded.append({"moduleId": session.module_id, "bundleId": session.target_bundle_id, "pid": session.pid})
            else:
                retained.append(session.instance_receipt(False))
        for mid, state_path in list(self._known_state_paths.items()):
            still_held = [s for s in self.sessions.values() if s.module_id == mid]
            if still_held:
                instances = [s.instance_receipt(False) for s in still_held]
                summary = {
                    "moduleId": mid, "enabled": False, "state": "error",
                    "activeHooks": sum(s.active_hooks for s in still_held),
                    "faultCount": sum(s.fault_count for s in still_held),
                    "configVersion": max(s.config_version for s in still_held),
                    "metrics": {}, "lastError": still_held[0].last_error,
                    "instances": instances, "runtimeSource": "resident_daemon", "updatedAtUTC": utc_now(),
                }
                self._latest_snapshot[mid] = summary
                self._write_module_state_back(state_path, mid, summary, daemon_alive=False, force=True)
            else:
                summary = {
                    "moduleId": mid, "enabled": False, "state": "disabled",
                    "activeHooks": 0, "faultCount": 0, "configVersion": None,
                    "metrics": {}, "lastError": None, "instances": [],
                    "runtimeSource": "resident_daemon", "updatedAtUTC": utc_now(),
                }
                self._latest_snapshot.pop(mid, None)
                self._write_module_state_back(state_path, mid, summary, daemon_alive=False, force=True)
        backend_close = None
        if self.sdk_backend is not None:
            try:
                backend_close = self.sdk_backend.close()
            except Exception as exc:
                backend_close = {"closed": False, "error": f"{type(exc).__name__}: {exc}"}
        return {
            "reason": reason,
            "unloadedCount": len(unloaded),
            "unloaded": unloaded,
            "retainedNackCount": len(retained),
            "retained": retained,
            "backendClose": backend_close,
        }


class ReconcileDaemon:
    """Fail-closed resident reconciliation state machine with backoff & circuit breaker."""

    def __init__(
        self,
        store,
        spec,
        resolver,
        backend,
        policy_store=None,
        max_consecutive_failures=3,
        backoff_base=0.5,
        backoff_max=10.0,
        circuit_cooldown=None,
        events_path=None,
        status_path=None,
        clock=None,
        modules_dir=None,
        registry_reconciler=None,
        target_resolver=None,
        sdk_backend=None,
        stager=None,
        repo_root=None,
        probe_interval=0.0,
        state_heartbeat_interval=10.0,
    ):
        if max_consecutive_failures < 1:
            raise ValueError("max_consecutive_failures must be >= 1")
        if backoff_base < 0 or backoff_max < backoff_base:
            raise ValueError("Invalid backoff_base / backoff_max")
        self.store = store
        self.spec = spec
        self.resolver = resolver
        self.backend = backend
        self.policy_store = policy_store
        self.max_consecutive_failures = int(max_consecutive_failures)
        self.backoff_base = float(backoff_base)
        self.backoff_max = float(backoff_max)
        self.circuit_cooldown = float(circuit_cooldown) if circuit_cooldown is not None else None
        self.events_path = Path(events_path) if events_path is not None else None
        self.status_path = Path(status_path) if status_path is not None else None
        self._clock = clock or time.monotonic
        try:
            self._status_writer = process_identity(os.getpid())
        except IdentityError:
            self._status_writer = None
        if registry_reconciler is not None:
            self.registry_reconciler = registry_reconciler
        elif modules_dir is not None:
            eff_root = repo_root if repo_root is not None else getattr(backend, "repo_root", None)
            eff_sdk_backend = sdk_backend
            if eff_sdk_backend is None and isinstance(backend, FridaPersistentBackend):
                eff_sdk_backend = FridaSDKModuleBackend(backend.repo_root, frida_backend=backend)
            self.registry_reconciler = RegistryModuleReconciler(
                store=store,
                modules_dir=modules_dir,
                repo_root=eff_root,
                target_resolver=target_resolver,
                sdk_backend=eff_sdk_backend,
                stager=stager,
                writer_identity=self._status_writer,
                event_sink=self._record_registry_event,
                clock=self._clock,
                max_consecutive_failures=self.max_consecutive_failures,
                backoff_base=self.backoff_base,
                backoff_max=self.backoff_max,
                probe_interval=probe_interval,
                state_heartbeat_interval=state_heartbeat_interval,
            )
        else:
            self.registry_reconciler = None
        self.active = None
        self.last_host = None
        self.last_loaded_host_key = None
        self.last_decision = None
        self.last_action = "initialized"
        self.last_error = None
        self.consecutive_failures = 0
        self.next_retry_at = 0.0
        self.circuit_open = False
        self.circuit_opened_at = 0.0
        self.circuit_host_key = None
        self.circuit_code_sha = ""
        self.circuit_dylib_sha = ""
        self.circuit_readiness_token = None
        self._banked_observer_restarts = 0
        self.events = []
        self.counters = {
            "reconcileCycles": 0,
            "loadAttempts": 0,
            "loadSuccesses": 0,
            "loadFailures": 0,
            "unloadAttempts": 0,
            "unloadSuccesses": 0,
            "hostRestarts": 0,
            "restartReadmissionCount": 0,
            "policyDenials": 0,
            "circuitTrips": 0,
            "backoffSkips": 0,
            "idempotentSkips": 0,
            "observerRestartCount": 0,
        }

    def _record_event(self, event_name, host=None, decision_code=None, details=None):
        record = {
            "timestampUTC": utc_now(),
            "cycle": self.counters["reconcileCycles"],
            "event": event_name,
            "moduleId": self.spec.module_id,
            "target": self.spec.target_bundle_id,
            "host": host.to_dict() if host is not None else None,
            "decisionCode": decision_code,
            "details": details or {},
        }
        self.events.append(record)
        if len(self.events) > 500:
            self.events = self.events[-500:]
        if self.events_path is not None:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + chr(10))
                handle.flush()
        return record
    def _record_registry_event(self, event_name, module_id, target_bundle_id=None, details=None):
        record = {
            "timestampUTC": utc_now(),
            "cycle": self.counters["reconcileCycles"],
            "event": event_name,
            "moduleId": module_id,
            "target": target_bundle_id,
            "host": None,
            "decisionCode": None,
            "details": details or {},
        }
        self.events.append(record)
        if len(self.events) > 500:
            self.events = self.events[-500:]
        if self.events_path is not None:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + chr(10))
                handle.flush()
        return record

    def _reset_failure_state(self):
        self.consecutive_failures = 0
        self.next_retry_at = 0.0
        self.circuit_open = False
        self.circuit_opened_at = 0.0
        self.circuit_host_key = None
        self.circuit_code_sha = ""
        self.circuit_dylib_sha = ""
        self.circuit_readiness_token = None

    def _current_readiness_token(self):
        readiness_fn = getattr(self.backend, "readiness_token", None)
        if not callable(readiness_fn):
            return None
        try:
            return readiness_fn(self.spec)
        except Exception:
            return None

    def _unload_active(self, reason, decision_code=None):
        if self.active is None:
            return None
        try:
            m = self.backend.runtime_metrics(self.active) or {}
            self._banked_observer_restarts += int(m.get("observerRestartCount", 0))
            self.counters["observerRestartCount"] = self._banked_observer_restarts
        except Exception:
            pass
        old = self.active
        self.active = None
        self.counters["unloadAttempts"] += 1
        try:
            result = self.backend.unload(old, reason)
            self.counters["unloadSuccesses"] += 1
        except Exception as exc:
            result = {"reason": reason, "errors": [f"{type(exc).__name__}: {exc}"]}
        self._record_event("session_unloaded", host=old.host, decision_code=decision_code, details=result)
        return result

    def _evaluate_fresh_admission(self):
        primary = self.store.evaluate(
            module_id=self.spec.module_id,
            target_bundle_id=self.spec.target_bundle_id,
            module_path=self.spec.module_path,
        )
        if not primary.allowed:
            return False, primary, None
        if self.spec.kind in (NATIVE_DYLIB_PROBE, DOCK_ZERO_SLOT):
            if not self.spec.dylib_module_id or self.spec.dylib_path is None:
                return False, primary, {"allowed": False, "code": "missing_dylib_spec", "reason": f"{self.spec.kind} requires dylib_module_id and dylib_path"}
            dylib_dec = self.store.evaluate(
                module_id=self.spec.dylib_module_id,
                target_bundle_id=self.spec.target_bundle_id,
                module_path=self.spec.dylib_path,
            )
            if not dylib_dec.allowed:
                return False, primary, dylib_dec
            return True, primary, dylib_dec
        return True, primary, None

    def snapshot_status(self):
        hidden = []
        metrics = {}
        if self.active is not None:
            try:
                hidden = list(self.backend.hidden_bundles(self.active) or [])
            except Exception:
                hidden = []
            try:
                metrics = dict(self.backend.runtime_metrics(self.active) or {})
            except Exception:
                metrics = {}
        obs_restarts = self._banked_observer_restarts + int(metrics.get("observerRestartCount", 0))
        self.counters["observerRestartCount"] = obs_restarts
        policy_st = self.policy_store.status() if self.policy_store is not None else None
        debounce_ms = (
            policy_st.get("hide_debounce_ms")
            if isinstance(policy_st, dict) and policy_st.get("hide_debounce_ms") is not None
            else metrics.get("hideDebounceMs", DEFAULT_HIDE_DEBOUNCE_MS)
        )
        return {
            "schemaVersion": 1,
            "updatedAtUTC": utc_now(),
            "writerIdentity": self._status_writer,
            "moduleId": self.spec.module_id,
            "moduleKind": self.spec.kind,
            "target": self.spec.target_bundle_id,
            "watchedDockPid": self.last_host.pid if self.last_host is not None else None,
            "loaded": self.active is not None,
            "hiddenBundles": hidden,
            "hideDebounceMs": debounce_ms,
            "restartReadmissionCount": self.counters["restartReadmissionCount"],
            "observerRestartCount": obs_restarts,
            "daemonRssKb": current_process_rss_kb(),
            "observer": {
                "alive": bool(metrics.get("observerAlive", False)),
                "pid": metrics.get("observerPid"),
                "restartCount": obs_restarts,
                "lastExitCode": metrics.get("observerLastExitCode"),
                "lastRestartUTC": metrics.get("observerLastRestartUTC"),
                "backend": metrics.get("observerBackend"),
                "axTrusted": metrics.get("observerAXTrusted"),
                "startTime": metrics.get("observerStartTime"),
                "launchMethod": metrics.get("observerLaunchMethod"),
                "lastConnectionExitCode": metrics.get("observerLastConnectionExitCode"),
                "ownerAppPid": metrics.get("observerOwnerAppPid"),
                "ownerAppStart": metrics.get("observerOwnerAppStart"),
                "brokerPid": metrics.get("observerBrokerPid"),
                "brokerStart": metrics.get("observerBrokerStart"),
                "connected": bool(metrics.get("observerConnected", False)),
                "sourceGeneration": metrics.get("observerSourceGeneration"),
                "censusCount": metrics.get("observerCensusCount", 0),
                "lastCensusUTC": metrics.get("observerLastCensusUTC"),
                "censusGeneration": metrics.get("observerCensusGeneration"),
                "lastError": metrics.get("observerLastError"),
            },
            "debounce": {
                "hideDebounceMs": debounce_ms,
                "pendingHideCount": int(metrics.get("pendingHideCount", 0)),
                "stats": dict(metrics.get("debounceStats") or {}),
            },
            "nativeStatus": metrics.get("nativeStatus"),
            "nativeStatusPid": metrics.get("nativeStatusPid"),
            "nativeStatusObservedUTC": metrics.get("nativeStatusObservedUTC"),
            "nativeStatusAgeMs": metrics.get("nativeStatusAgeMs"),
            "nativeStatusError": metrics.get("nativeStatusError"),
            "lastAction": self.last_action,
            "lastError": self.last_error,
            "admitted": bool(self.last_decision and self.last_decision.get("allowed")),
            "lastDecision": self.last_decision,
            "policy": policy_st,
            "host": self.last_host.to_dict() if self.last_host is not None else None,
            "activeSession": self.active.to_dict() if self.active is not None else None,
            "circuitBreaker": {
                "open": self.circuit_open,
                "consecutiveFailures": self.consecutive_failures,
                "maxConsecutiveFailures": self.max_consecutive_failures,
                "nextRetryAt": self.next_retry_at,
            },
            "counters": dict(self.counters),
            "registryModules": self.registry_reconciler.snapshot() if self.registry_reconciler is not None else {},
        }
    def _write_status(self):
        if self.status_path is None:
            return
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".daemon-status-", suffix=".tmp", dir=str(self.status_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(self.snapshot_status(), indent=2, sort_keys=True) + chr(10))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.status_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _reconcile_primary_once(self, now):
        admitted, primary, dylib_dec = self._evaluate_fresh_admission()
        effective_dec = dylib_dec if (primary.allowed and dylib_dec is not None and not (isinstance(dylib_dec, dict) and dylib_dec.get("allowed")) and not getattr(dylib_dec, "allowed", False)) else primary
        dec_dict = effective_dec.to_dict() if hasattr(effective_dec, "to_dict") else dict(effective_dec)
        dec_code = dec_dict.get("code")
        self.last_decision = dec_dict
        if not admitted:
            self.counters["policyDenials"] += 1
            unloaded = None
            if self.active is not None:
                unloaded = self._unload_active(reason=f"admission_denied:{dec_code}", decision_code=dec_code)
                self.last_action = "unloaded_denied"
            else:
                self.last_action = "denied"
                self._record_event("admission_denied", host=self.last_host, decision_code=dec_code, details={"reason": dec_dict.get("reason")})
            return {"action": self.last_action, "admitted": False, "decision": dec_dict, "unloaded": unloaded}

        current_host = self.resolver.resolve(self.spec.target_bundle_id)
        if current_host is None:
            unloaded = None
            if self.active is not None:
                unloaded = self._unload_active(reason="host_exited", decision_code="allowed")
            if self.last_host is not None:
                self._record_event("host_absent", host=None, decision_code="allowed", details={"previousHost": self.last_host.to_dict()})
            self.last_host = None
            self._reset_failure_state()
            self.last_action = "host_absent"
            return {"action": self.last_action, "admitted": True, "decision": dec_dict, "unloaded": unloaded}

        prev_host = self.last_host
        direct_restart = prev_host is not None and prev_host.key != current_host.key
        gap_restart = (not direct_restart) and (self.last_loaded_host_key is not None and self.last_loaded_host_key != current_host.key)
        host_restarted = direct_restart or gap_restart
        if host_restarted:
            self.counters["hostRestarts"] += 1
            self._record_event("host_restarted", host=current_host, decision_code="allowed", details={"previousHost": prev_host.to_dict() if prev_host is not None else None})
            if self.active is not None:
                self._unload_active(reason="host_restarted", decision_code="allowed")
            self._reset_failure_state()
        self.last_host = current_host

        actual_sha = primary.actual_sha256
        dylib_sha = dylib_dec.actual_sha256 if (dylib_dec is not None and hasattr(dylib_dec, "actual_sha256")) else ""
        if self.active is not None:
            same_identity = self.active.host.key == current_host.key
            same_code = self.active.code_sha256 == actual_sha and self.active.dylib_sha256 == dylib_sha
            alive = False
            try:
                alive = bool(self.backend.is_alive(self.active))
            except Exception:
                alive = False
            if same_identity and same_code and alive:
                if self.policy_store is not None:
                    try:
                        self.backend.sync_policy(self.active, self.policy_store)
                    except Exception:
                        pass
                self.counters["idempotentSkips"] += 1
                self.last_action = "already_loaded"
                return {"action": self.last_action, "admitted": True, "decision": dec_dict}
            self._unload_active(reason="stale_or_dead_session", decision_code="allowed")

        if self.circuit_host_key is not None and (
            self.circuit_host_key != current_host.key
            or (self.circuit_code_sha, self.circuit_dylib_sha) != (actual_sha, dylib_sha)
        ):
            self._reset_failure_state()
        elif self.circuit_open:
            current_readiness = self._current_readiness_token()
            if current_readiness is not None and current_readiness != self.circuit_readiness_token:
                self._reset_failure_state()
        if self.circuit_open:
            if self.circuit_cooldown is not None and (now - self.circuit_opened_at) >= self.circuit_cooldown:
                self._reset_failure_state()
            else:
                if self.last_action != "circuit_open":
                    self._record_event("circuit_open_skip", host=current_host, decision_code="allowed", details={"consecutiveFailures": self.consecutive_failures})
                self.last_action = "circuit_open"
                return {"action": self.last_action, "admitted": True, "decision": dec_dict}
        if now < self.next_retry_at:
            self.counters["backoffSkips"] += 1
            self.last_action = "backoff_wait"
            return {"action": self.last_action, "admitted": True, "decision": dec_dict}

        if getattr(self.resolver, "requires_debug_preflight", False) and current_host.preflight_report is not None:
            if not environment_debugging_ready(current_host.preflight_report):
                self.last_action = "env_not_debug_ready"
                self._record_event("env_not_debug_ready", host=current_host, decision_code="allowed", details={"sip": current_host.preflight_report.get("observations", {}).get("sip")})
                return {"action": self.last_action, "admitted": True, "decision": dec_dict}

        self.counters["loadAttempts"] += 1
        try:
            session = self.backend.load(current_host, self.spec, actual_sha, dylib_sha or None)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.counters["loadFailures"] += 1
            self.consecutive_failures += 1
            self.circuit_host_key = current_host.key
            self.circuit_code_sha = actual_sha
            self.circuit_dylib_sha = dylib_sha
            self.circuit_readiness_token = self._current_readiness_token()
            delay = min(self.backoff_max, self.backoff_base * (2 ** (self.consecutive_failures - 1))) if self.backoff_base > 0 else 0.0
            self.next_retry_at = now + delay
            if self.consecutive_failures >= self.max_consecutive_failures:
                self.circuit_open = True
                self.circuit_opened_at = now
                self.counters["circuitTrips"] += 1
                self.last_action = "circuit_opened"
                self._record_event("circuit_opened", host=current_host, decision_code="allowed", details={"error": self.last_error, "consecutiveFailures": self.consecutive_failures})
            else:
                self.last_action = "load_failed"
                self._record_event("load_failed", host=current_host, decision_code="allowed", details={"error": self.last_error, "backoffSec": delay})
            return {"action": self.last_action, "admitted": True, "decision": dec_dict, "error": str(exc)}

        was_prior_host_loaded = self.last_loaded_host_key is not None and self.last_loaded_host_key != current_host.key
        self.active = session
        self.last_loaded_host_key = current_host.key
        self.last_error = None
        self.counters["loadSuccesses"] += 1
        if was_prior_host_loaded:
            self.counters["restartReadmissionCount"] += 1
        self._reset_failure_state()
        self.last_action = "reloaded" if (host_restarted or was_prior_host_loaded) else "loaded"
        self._record_event(self.last_action, host=current_host, decision_code="allowed", details={"codeSha256": actual_sha, "dylibSha256": dylib_sha or None, "restartReadmissionCount": self.counters["restartReadmissionCount"], "receipt": session.receipt})
        return {"action": self.last_action, "admitted": True, "decision": dec_dict, "session": session.to_dict()}

    def reconcile_once(self):
        self.counters["reconcileCycles"] += 1
        now = self._clock()
        result = self._reconcile_primary_once(now)
        if self.registry_reconciler is not None:
            result["registryModules"] = self.registry_reconciler.reconcile_once()
        self._write_status()
        result["status"] = self.snapshot_status()
        return result

    def shutdown(self, reason="shutdown"):
        unloaded = self._unload_active(reason=reason, decision_code=None)
        registry_shutdown = None
        if self.registry_reconciler is not None:
            registry_shutdown = self.registry_reconciler.shutdown(reason=reason)
        backend_close = None
        try:
            backend_close = self.backend.close()
        except Exception as exc:
            backend_close = {"closed": False, "error": f"{type(exc).__name__}: {exc}"}
        self.last_action = "stopped"
        self._record_event("daemon_stopped", host=self.last_host, decision_code=None, details={"reason": reason, "unloaded": unloaded, "registryModules": registry_shutdown, "backendClose": backend_close})
        self._write_status()
        out = {"reason": reason, "unloaded": unloaded, "backendClose": backend_close, "status": self.snapshot_status()}
        if registry_shutdown is not None:
            out["registryModules"] = registry_shutdown
        return out
    def watch(self, interval=0.25, max_cycles=None, stop_event=None, install_signals=True):
        if interval <= 0:
            raise ValueError("interval must be > 0")
        stopper = stop_event if stop_event is not None else threading.Event()
        stop_reason = ["completed"]
        prev_handlers = {}
        if install_signals and threading.current_thread() is threading.main_thread():
            def _handle(signum, frame):
                stop_reason[0] = f"signal_{signum}"
                stopper.set()
            for sig in (signal.SIGTERM, signal.SIGINT):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle)
        self._record_event("daemon_started", host=None, decision_code=None, details={"interval": interval, "maxCycles": max_cycles})
        try:
            cycles = 0
            while not stopper.is_set():
                self.reconcile_once()
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    stop_reason[0] = "max_cycles_reached"
                    break
                stopper.wait(interval)
        finally:
            shutdown_res = self.shutdown(reason=stop_reason[0])
            for sig, old_handler in prev_handlers.items():
                signal.signal(sig, old_handler)
        return shutdown_res
