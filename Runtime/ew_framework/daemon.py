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
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time

from .admission import AdmissionStore, sha256_file
from .engine import DOCK_BUNDLE_ID, PINNED_FRIDA_VERSION, environment_debugging_ready, run_preflight_binary
from .policy import ZeroSlotPolicyStore
from .probes import DOCK_ZERO_SLOT, NATIVE_DYLIB_PROBE, ProbeSpec, require, verify_identity_receipt


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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

    def close(self):
        return {"closed": True}


class FridaPersistentBackend(SessionBackend):
    """Real Frida 17.27.5 resident session backend with daemon-scoped short cache.

    Supports both standard script probes and resident dock_zero_slot streaming
    (loadAndProbe + managed space-observer consumer thread + live ZeroSlotPolicyStore
    enforcement + clean uninstall/dlclose + post-unload RPC rejection).
    """

    def __init__(self, repo_root, policy_store=None):
        self.repo_root = Path(repo_root).resolve()
        self.policy_store = policy_store
        self._fc = _load_frida_cache_module(self.repo_root)
        self._cache_cm = None
        self._cache_info = None
        self._frida = None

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

    def _apply_observer_record(self, record, handle, pstore):
        if not isinstance(record, dict):
            return
        bundle = record.get("bundle")
        raw_dec = record.get("decision")
        decision = raw_dec if raw_dec in ("hide", "show", "unknown") else "unknown"
        reason = record.get("reason") or ""
        if not isinstance(bundle, str) or not bundle:
            return
        pdec = pstore.evaluate_bundle(bundle, decision)
        rpc_lock = handle["rpc_lock"]
        script = handle["script"]
        hidden = handle["hidden_set"]
        desired = handle.setdefault("desired_decisions", {})
        with rpc_lock:
            if reason == "no_running_instance":
                desired.pop(bundle, None)
            else:
                desired[bundle] = (decision, reason)
            if handle["detached_event"].is_set() or handle["session"].is_detached or handle["observer_stop"].is_set():
                return
            if pdec.store_corrupt:
                for existing in list(hidden):
                    try:
                        script.exports_sync.apply_decision(existing, "show", "")
                        hidden.discard(existing)
                    except Exception:
                        pass
                return
            if reason == "no_running_instance":
                if bundle in hidden:
                    try:
                        script.exports_sync.drop_dead(bundle)
                    except Exception:
                        pass
                    hidden.discard(bundle)
                return
            if decision == "hide" and pdec.allow_hide:
                try:
                    res = script.exports_sync.apply_decision(bundle, "hide", "")
                    data = (res or {}).get("data") or {}
                    if (res or {}).get("returnCode") == 0 and data.get("action") in ("hidden", "already_hidden"):
                        hidden.add(bundle)
                except Exception:
                    pass
                return
            if decision == "show" or (bundle in hidden and not pdec.allow_hide):
                if bundle in hidden:
                    try:
                        script.exports_sync.apply_decision(bundle, "show", "")
                    except Exception:
                        pass
                    hidden.discard(bundle)

    def _start_zero_slot_observer(self, observer_bin, spec, handle, pstore):
        cmd = [str(observer_bin)]
        bundle_filter = (spec.options or {}).get("observer_bundle_filter")
        if bundle_filter:
            cmd.extend(["--bundle", str(bundle_filter)])
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        handle["observer_proc"] = proc
        stop_ev = handle["observer_stop"]
        def _consume():
            try:
                for line in proc.stdout:
                    if stop_ev.is_set() or handle["detached_event"].is_set():
                        break
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        rec = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    self._apply_observer_record(rec, handle, pstore)
            except Exception:
                pass
        thread = threading.Thread(target=_consume, name="ew-space-observer-consumer", daemon=True)
        handle["observer_thread"] = thread
        thread.start()

    def _stop_zero_slot_observer(self, handle):
        stop_ev = handle.get("observer_stop")
        if stop_ev is not None:
            stop_ev.set()
        proc = handle.get("observer_proc")
        stopped = True
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except OSError:
                    pass
            stopped = proc.poll() is not None
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            handle["observer_proc"] = None
        thread = handle.get("observer_thread")
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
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
            observer_bin = Path((spec.options or {}).get("space_observer") or (self.repo_root / "build" / "dock-space-observer" / "space-observer"))
            require(observer_bin.is_file(), f"Compiled space-observer binary not found: {observer_bin}")
        frida_mod, cache_info = self._ensure_frida_ready()
        session = None
        script = None
        handle = None
        try:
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
                "observer_stop": observer_stop,
                "observer_proc": None,
                "observer_thread": None,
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
                self._start_zero_slot_observer(observer_bin, spec, handle, pstore)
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
        obs_proc = h.get("observer_proc")
        if active.module_kind == DOCK_ZERO_SLOT and obs_proc is not None and obs_proc.poll() is not None:
            return False
        try:
            os.kill(active.host.pid, 0)
            return True
        except OSError:
            return False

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
        with h["rpc_lock"]:
            if h["detached_event"].is_set() or h["session"].is_detached:
                return {"restored": restored}
            hidden = h["hidden_set"]
            applied = []
            for bundle in list(hidden):
                pdec = policy_store.evaluate_bundle(bundle, "hide")
                if not pdec.allow_hide:
                    try:
                        h["script"].exports_sync.apply_decision(bundle, "show", "")
                        hidden.discard(bundle)
                        restored.append(bundle)
                    except Exception:
                        pass
            for bundle, (dec, _) in list((h.get("desired_decisions") or {}).items()):
                if dec == "hide" and bundle not in hidden:
                    pdec = policy_store.evaluate_bundle(bundle, "hide")
                    if pdec.allow_hide:
                        try:
                            res = h["script"].exports_sync.apply_decision(bundle, "hide", "")
                            data = (res or {}).get("data") or {}
                            if (res or {}).get("returnCode") == 0 and data.get("action") in ("hidden", "already_hidden"):
                                hidden.add(bundle)
                                applied.append(bundle)
                        except Exception:
                            pass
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

    def _reset_failure_state(self):
        self.consecutive_failures = 0
        self.next_retry_at = 0.0
        self.circuit_open = False
        self.circuit_opened_at = 0.0
        self.circuit_host_key = None
        self.circuit_code_sha = ""

    def _unload_active(self, reason, decision_code=None):
        if self.active is None:
            return None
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
        if self.active is not None:
            try:
                hidden = list(self.backend.hidden_bundles(self.active) or [])
            except Exception:
                hidden = []
        return {
            "schemaVersion": 1,
            "updatedAtUTC": utc_now(),
            "moduleId": self.spec.module_id,
            "moduleKind": self.spec.kind,
            "target": self.spec.target_bundle_id,
            "watchedDockPid": self.last_host.pid if self.last_host is not None else None,
            "loaded": self.active is not None,
            "hiddenBundles": hidden,
            "restartReadmissionCount": self.counters["restartReadmissionCount"],
            "lastAction": self.last_action,
            "lastError": self.last_error,
            "admitted": bool(self.last_decision and self.last_decision.get("allowed")),
            "lastDecision": self.last_decision,
            "policy": self.policy_store.status() if self.policy_store is not None else None,
            "host": self.last_host.to_dict() if self.last_host is not None else None,
            "activeSession": self.active.to_dict() if self.active is not None else None,
            "circuitBreaker": {
                "open": self.circuit_open,
                "consecutiveFailures": self.consecutive_failures,
                "maxConsecutiveFailures": self.max_consecutive_failures,
                "nextRetryAt": self.next_retry_at,
            },
            "counters": dict(self.counters),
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

    def reconcile_once(self):
        self.counters["reconcileCycles"] += 1
        now = self._clock()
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
            self._write_status()
            return {"action": self.last_action, "admitted": False, "decision": dec_dict, "unloaded": unloaded, "status": self.snapshot_status()}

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
            self._write_status()
            return {"action": self.last_action, "admitted": True, "decision": dec_dict, "unloaded": unloaded, "status": self.snapshot_status()}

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
                self._write_status()
                return {"action": self.last_action, "admitted": True, "decision": dec_dict, "status": self.snapshot_status()}
            self._unload_active(reason="stale_or_dead_session", decision_code="allowed")

        if self.circuit_host_key is not None and (self.circuit_host_key != current_host.key or self.circuit_code_sha != actual_sha):
            self._reset_failure_state()
        if self.circuit_open:
            if self.circuit_cooldown is not None and (now - self.circuit_opened_at) >= self.circuit_cooldown:
                self._reset_failure_state()
            else:
                self.last_action = "circuit_open"
                self._record_event("circuit_open_skip", host=current_host, decision_code="allowed", details={"consecutiveFailures": self.consecutive_failures})
                self._write_status()
                return {"action": self.last_action, "admitted": True, "decision": dec_dict, "status": self.snapshot_status()}
        if now < self.next_retry_at:
            self.counters["backoffSkips"] += 1
            self.last_action = "backoff_wait"
            self._write_status()
            return {"action": self.last_action, "admitted": True, "decision": dec_dict, "status": self.snapshot_status()}

        if getattr(self.resolver, "requires_debug_preflight", False) and current_host.preflight_report is not None:
            if not environment_debugging_ready(current_host.preflight_report):
                self.last_action = "env_not_debug_ready"
                self._record_event("env_not_debug_ready", host=current_host, decision_code="allowed", details={"sip": current_host.preflight_report.get("observations", {}).get("sip")})
                self._write_status()
                return {"action": self.last_action, "admitted": True, "decision": dec_dict, "status": self.snapshot_status()}

        self.counters["loadAttempts"] += 1
        try:
            session = self.backend.load(current_host, self.spec, actual_sha, dylib_sha or None)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.counters["loadFailures"] += 1
            self.consecutive_failures += 1
            self.circuit_host_key = current_host.key
            self.circuit_code_sha = actual_sha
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
            self._write_status()
            return {"action": self.last_action, "admitted": True, "decision": dec_dict, "error": str(exc), "status": self.snapshot_status()}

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
        self._write_status()
        return {"action": self.last_action, "admitted": True, "decision": dec_dict, "session": session.to_dict(), "status": self.snapshot_status()}

    def shutdown(self, reason="shutdown"):
        unloaded = self._unload_active(reason=reason, decision_code=None)
        backend_close = None
        try:
            backend_close = self.backend.close()
        except Exception as exc:
            backend_close = {"closed": False, "error": f"{type(exc).__name__}: {exc}"}
        self.last_action = "stopped"
        self._record_event("daemon_stopped", host=self.last_host, decision_code=None, details={"reason": reason, "unloaded": unloaded, "backendClose": backend_close})
        self._write_status()
        return {"reason": reason, "unloaded": unloaded, "backendClose": backend_close, "status": self.snapshot_status()}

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
