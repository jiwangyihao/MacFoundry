"""Unified observe / load / unload orchestration engine for ExtensionWorkbench.

Chains two-gate persistent admission, live ew-preflight host verification,
TaskPortProbe capability query, process-private short Frida cache, supervised
worker execution across pluggable probe adapters, and scoped recovery only for
an instrumented, unresponsive original host. Hardcoded PIDs are prohibited.
"""
from datetime import datetime, timezone
import importlib.util
import json
import multiprocessing as mp
from multiprocessing.connection import wait
import os
from pathlib import Path
import secrets
import signal
import subprocess
import tempfile
import time

from .admission import AdmissionStore, sha256_file
import sys
from .probes import DOCK_ZERO_SLOT, NATIVE_DYLIB_PROBE, ProbeSpec, require, resolve_probe_adapter

DOCK_BUNDLE_ID = "com.apple.dock"
DOCK_EXECUTABLE = "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock"
PINNED_FRIDA_VERSION = "17.27.5"
IDENTITY_KEYS = ("pid", "uid", "startSeconds", "startMicroseconds", "cdhash", "bundleVersion", "executablePath")
WORKER_COUNTERS = (
    "attachAttempts", "scriptLoadAttempts", "receiptCalls", "statusCalls",
    "dlopenAttempts", "teardownCalls", "scriptUnloadAttempts", "detachAttempts",
)


def default_repo_root():
    return Path(__file__).resolve().parents[2]


def _load_frida_cache_module(repo_root):
    path = Path(repo_root) / "Verification" / "Frida" / "frida_cache.py"
    spec = importlib.util.spec_from_file_location("ew_frida_cache", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load frida_cache helper from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def same_host(before, after):
    return all(before["host"][key] == after["host"][key] for key in IDENTITY_KEYS)


def same_policy(before, after):
    return before["system"] == after["system"] and all(
        before["observations"][key] == after["observations"][key]
        for key in ("sip", "authenticatedRoot")
    )


def environment_debugging_ready(report):
    sip = report["observations"]["sip"]
    if sip.get("exitStatus") != 0:
        return False
    if sip.get("state") == "disabled":
        return True
    lines = [line.strip() for line in sip.get("output", "").splitlines() if line.strip().startswith("Debugging Restrictions:")]
    return sip.get("state") == "custom" and lines == ["Debugging Restrictions: disabled"]


def restart_needed(before, after, observed_health, attach_attempts):
    # Never restart an untouched host, a replacement process, or a host whose AX health is unknown.
    return (
        attach_attempts > 0
        and same_host(before, after)
        and isinstance(observed_health, dict)
        and observed_health.get("axTrusted") is True
        and observed_health.get("axError") == -25204
    )


FRAMEWORK_IPS_TOKENS = ("dock", "frida", "ew-", "zeroslotfixture", "executablememoryhost", "harness_arm64e")


def is_framework_ips(path_or_name):
    name = Path(path_or_name).name.lower()
    return name.endswith(".ips") and any(token in name for token in FRAMEWORK_IPS_TOKENS)


def classify_ips_reports(before_ips, after_ips):
    new_all = sorted(set(after_ips) - set(before_ips))
    framework = [p for p in new_all if is_framework_ips(p)]
    unrelated = [p for p in new_all if not is_framework_ips(p)]
    return framework, unrelated


def list_diagnostic_ips():
    found = set()
    for root in (Path.home() / "Library/Logs/DiagnosticReports", Path("/Library/Logs/DiagnosticReports")):
        if not root.exists():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if is_framework_ips(entry.name):
                found.add(str(entry))
    return sorted(found)


def _interrupted(signum, frame):
    raise KeyboardInterrupt(f"signal {signum}")


def run_logged_command(arguments, directory, label, timeout=8):
    cmd = [str(item) for item in arguments]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        if directory is not None:
            for suffix, val in (("stdout", exc.stdout), ("stderr", exc.stderr)):
                if val is not None:
                    (Path(directory) / f"{label}.{suffix}").write_text(val if isinstance(val, str) else val.decode(errors="replace"))
        raise
    if directory is not None:
        (Path(directory) / f"{label}.stdout").write_text(result.stdout)
        (Path(directory) / f"{label}.stderr").write_text(result.stderr)
    return result


def run_preflight_binary(repo_root, target_bundle_id, directory, label):
    binary = Path(repo_root) / "build" / "ew-preflight"
    args = [binary] if target_bundle_id == DOCK_BUNDLE_ID else [binary, target_bundle_id]
    result = run_logged_command(args, directory, label, timeout=8)
    report = json.loads(result.stdout)
    require(result.returncode == 0 and not report.get("errors"), f"{label}: incomplete host observation: {report.get('errors')}")
    host = report["host"]
    if target_bundle_id == DOCK_BUNDLE_ID:
        require(
            host.get("originalSystemDockVerified") is True
            and host.get("identityStableDuringObservation") is True
            and host.get("appleAnchorSatisfied") is True
            and host.get("executablePath") == DOCK_EXECUTABLE
            and host.get("uid") == os.getuid()
            and bool(host.get("cdhash")),
            "Not the stable Apple-signed Dock of this user",
        )
    else:
        require(
            host.get("identityVerified") is True
            and host.get("identityStableDuringObservation") is True
            and isinstance(host.get("pid"), int) and host["pid"] > 0
            and bool(host.get("executablePath")),
            f"Host identity not stably verified for {target_bundle_id}",
        )
    return report


def run_dock_health_binary(repo_root, host_pid, directory, label):
    binary = Path(repo_root) / "build" / "frida-verification" / "DockHealthProbe"
    result = run_logged_command([binary, host_pid], directory, label, timeout=4)
    require(result.returncode == 0, f"{label}: Dock health observation unavailable")
    return json.loads(result.stdout)


def run_task_port_binary(repo_root, host_pid, directory, label):
    binary = Path(repo_root) / "build" / "frida-verification" / "TaskPortProbe"
    result = run_logged_command([binary, host_pid], directory, label, timeout=8)
    payload = json.loads(result.stdout)
    return result.returncode, payload


def collect_amfi_diagnostics(directory, dylib_name, host_pid):
    predicate = (
        f'(process == "amfid" OR process == "kernel" OR process == "Dock") AND '
        f'(eventMessage CONTAINS "{dylib_name}" OR eventMessage CONTAINS "Library Validation" '
        f'OR eventMessage CONTAINS "AMFI" OR eventMessage CONTAINS "code signature" '
        f'OR eventMessage CONTAINS "pid {host_pid}")'
    )
    try:
        res = run_logged_command(
            ["/usr/bin/log", "show", "--last", "2m", "--style", "compact", "--info", "--predicate", predicate],
            directory, "amfi-diagnostics", timeout=10,
        )
    except Exception as exc:
        return {"captured": False, "error": f"{type(exc).__name__}: {exc}", "lines": []}
    lines = [line for line in res.stdout.splitlines() if dylib_name in line or "Library Validation" in line or "AMFI" in line or "code signature" in line or "Dock" in line]
    return {"captured": res.returncode == 0, "exitCode": res.returncode, "matchedLineCount": len(lines), "lines": lines[-40:]}


def _frida_worker_entry(connection, repo_root_str, before, source_text, challenge, spec_dict, directory_str, cache_dir, trigger_wait_seconds):
    directory = Path(directory_str)
    log_handle = (directory / "worker.log").open("a", buffering=1)
    os.dup2(log_handle.fileno(), 1)
    os.dup2(log_handle.fileno(), 2)
    signal.signal(signal.SIGTERM, _interrupted)
    signal.signal(signal.SIGINT, _interrupted)
    state = {"stage": "backend-import", "completed": False, "cleanupErrors": [], **{name: 0 for name in WORKER_COUNTERS}}
    session = None
    fc = _load_frida_cache_module(repo_root_str)
    adapter = resolve_probe_adapter(spec_dict["kind"])
    spec = ProbeSpec(
        module_id=spec_dict["module_id"],
        kind=spec_dict["kind"],
        module_path=Path(spec_dict["module_path"]),
        target_bundle_id=spec_dict["target_bundle_id"],
        dylib_module_id=spec_dict.get("dylib_module_id", ""),
        dylib_path=Path(spec_dict["dylib_path"]) if spec_dict.get("dylib_path") else None,
        options=spec_dict.get("options") or {},
    )
    def emit(kind="state"):
        if kind == "post-load":
            post_load = fc.inspect_extracted_cache(cache_dir)
            prev = state.get("extractedCache") or {}
            if post_load["extractedDylibPath"] or not prev.get("extractedDylibPath"):
                state["extractedCache"] = post_load
            connection.send({"kind": "state", "state": state})
            return
        connection.send({"kind": kind, "state": state})
    def stage(name, counter=None):
        state["stage"] = name
        if counter:
            state[counter] += 1
        emit()
    try:
        os.environ["XDG_CACHE_HOME"] = cache_dir
        state["runtimeCache"] = cache_dir
        import frida
        require(frida.__version__ == PINNED_FRIDA_VERSION, f"Expected pinned Frida {PINNED_FRIDA_VERSION}")
        state["backendVersion"] = frida.__version__
        state["immediatelyBeforeAttach"] = run_preflight_binary(repo_root_str, spec.target_bundle_id, directory, "immediately-before-attach")
        require(
            same_host(before, state["immediatelyBeforeAttach"]) and same_policy(before, state["immediatelyBeforeAttach"]),
            "Host identity or security policy changed before attach",
        )
        stage("attach", "attachAttempts")
        session = frida.get_local_device().attach(before["host"]["pid"])
        state["extractedCache"] = fc.inspect_extracted_cache(cache_dir)
        emit()
        adapter.execute_in_worker(
            session=session, frida_mod=frida, source_text=source_text, host=before["host"],
            challenge=challenge, spec=spec, state=state, stage_cb=stage, emit_cb=emit,
            connection=connection, trigger_wait_seconds=trigger_wait_seconds,
        )
        stage("detach", "detachAttempts")
        session.detach()
        require(session.is_detached, "Session did not detach")
        state["sessionDetached"] = True
        session = None
        state["completed"] = True
    except (Exception, KeyboardInterrupt) as exc:
        state["failure"] = {"stage": state["stage"], "type": type(exc).__name__, "message": str(exc)}
    finally:
        if session is not None:
            try:
                stage("cleanup-detach", "detachAttempts")
                session.detach()
                state["sessionDetached"] = bool(session.is_detached)
            except Exception as exc:
                state["cleanupErrors"].append(f"detach: {exc}")
        if state["cleanupErrors"]:
            state["completed"] = False
        emit("result")
        connection.close()
        log_handle.close()
    raise SystemExit(0 if state["completed"] else 1)


def supervise_duplex(process, connection, seconds, on_event):
    """Monotonic-deadline supervisor for spawned worker with optional duplex trigger."""
    deadline = time.monotonic() + seconds
    failure = None
    pipe_open = True
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failure = "worker deadline exceeded"
                break
            ready = wait(([connection] if pipe_open else []) + [process.sentinel], remaining)
            if not ready:
                failure = "worker deadline exceeded"
                break
            if pipe_open and connection in ready:
                try:
                    on_event(connection.recv(), connection)
                except EOFError:
                    pipe_open = False
            if process.sentinel in ready:
                while pipe_open and connection.poll():
                    try:
                        on_event(connection.recv(), connection)
                    except EOFError:
                        pipe_open = False
                break
    except KeyboardInterrupt:
        failure = "owner cancelled execution"
    finally:
        actions = []
        if failure and process.is_alive():
            actions.append("SIGINT")
            try:
                os.kill(process.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
        process.join(timeout=3)
        if process.is_alive():
            actions.append("SIGTERM")
            process.terminate()
            process.join(timeout=1)
        if process.is_alive():
            actions.append("SIGKILL")
            process.kill()
            process.join(timeout=1)
        while pipe_open and connection.poll():
            try:
                on_event(connection.recv(), connection)
            except EOFError:
                pipe_open = False
        connection.close()
    return {
        "failure": failure,
        "workerExitCode": process.exitcode,
        "workerReaped": process.exitcode is not None,
        "workerStopActions": actions,
    }


class FrameworkEngine:
    """Two-gate guarded orchestration engine for ExtensionWorkbench modules."""

    def __init__(
        self,
        store=None,
        repo_root=None,
        preflight_fn=None,
        bootargs_fn=None,
        health_fn=None,
        task_port_fn=None,
        worker_fn=None,
        recovery_signal_fn=None,
        recovery_launch_fn=None,
        ips_fn=None,
        amfi_fn=None,
        cache_cm_factory=None,
        zero_slot_fn=None,
    ):
        self.repo_root = Path(repo_root).resolve() if repo_root else default_repo_root()
        self.store = store if store is not None else AdmissionStore()
        self._preflight_fn = preflight_fn
        self._bootargs_fn = bootargs_fn
        self._health_fn = health_fn
        self._task_port_fn = task_port_fn
        self._worker_fn = worker_fn
        self._recovery_signal_fn = recovery_signal_fn
        self._recovery_launch_fn = recovery_launch_fn
        self._ips_fn = ips_fn or list_diagnostic_ips
        self._amfi_fn = amfi_fn or collect_amfi_diagnostics
        self._cache_cm_factory = cache_cm_factory
        self._zero_slot_fn = zero_slot_fn

    def _preflight(self, target_bundle_id, directory, label):
        if self._preflight_fn is not None:
            return self._preflight_fn(target_bundle_id, directory, label)
        return run_preflight_binary(self.repo_root, target_bundle_id, directory, label)

    def _bootargs(self, directory, label):
        if self._bootargs_fn is not None:
            return self._bootargs_fn(directory, label)
        res = run_logged_command(["/usr/sbin/sysctl", "-n", "kern.bootargs"], directory, label, timeout=8)
        return res.returncode, res.stdout.strip()

    def _health(self, host_pid, directory, label):
        if self._health_fn is not None:
            return self._health_fn(host_pid, directory, label)
        return run_dock_health_binary(self.repo_root, host_pid, directory, label)

    def _task_port(self, host_pid, directory, label):
        if self._task_port_fn is not None:
            return self._task_port_fn(host_pid, directory, label)
        return run_task_port_binary(self.repo_root, host_pid, directory, label)

    def _signal_host(self, host_pid, directory):
        if self._recovery_signal_fn is not None:
            return self._recovery_signal_fn(host_pid, directory)
        res = run_logged_command(["/bin/kill", "-TERM", str(host_pid)], directory, "emergency-host-recovery", timeout=4)
        return res.returncode

    def _launch_dock(self, directory):
        if self._recovery_launch_fn is not None:
            return self._recovery_launch_fn(directory)
        res = run_logged_command(["/usr/bin/open", "-g", "/System/Library/CoreServices/Dock.app"], directory, "emergency-dock-launch", timeout=4)
        return res.returncode

    def _run_supervised_worker(self, spec, adapter, before, source_text, challenge, directory, cache_info, timeout, evidence):
        if self._worker_fn is not None:
            return self._worker_fn(spec, adapter, before, source_text, challenge, directory, cache_info, timeout, evidence)
        context = mp.get_context("spawn")
        parent, child = context.Pipe(duplex=adapter.uses_duplex_trigger)
        spec_dict = {
            "module_id": spec.module_id,
            "kind": spec.kind,
            "module_path": str(spec.module_path),
            "target_bundle_id": spec.target_bundle_id,
            "dylib_module_id": spec.dylib_module_id,
            "dylib_path": str(spec.dylib_path) if spec.dylib_path else None,
            "options": dict(spec.options),
        }
        events_path = Path(directory) / "events.jsonl"
        with events_path.open("a", encoding="utf-8", buffering=1) as events_file:
            process = context.Process(
                target=_frida_worker_entry,
                args=(child, str(self.repo_root), before, source_text, challenge, spec_dict, str(directory), cache_info["shortRuntimeCache"], max(timeout - 5.0, 5.0)),
            )
            def on_event(event, conn):
                events_file.write(json.dumps(event) + chr(10))
                evidence["worker"] = event["state"]
                if event["state"].get("extractedCache") is not None:
                    cache_info["extracted"] = event["state"]["extractedCache"]
                if adapter.uses_duplex_trigger and event.get("kind") == "ready-for-trigger":
                    trigger_health = self._health(before["host"]["pid"], directory, "health-trigger")
                    evidence["healthTrigger"] = trigger_health
                    conn.send({"cmd": "after-trigger", "healthTrigger": trigger_health})
            process.start()
            child.close()
            supervision = supervise_duplex(process, parent, timeout, on_event)
            process.close()
        return evidence["worker"], supervision

    def execute(self, spec, timeout=25.0, output_dir=None):
        if not (0 < timeout <= 720):
            raise ValueError("timeout must be between 0 (exclusive) and 720 seconds")
        adapter = resolve_probe_adapter(spec.kind)
        fc = _load_frida_cache_module(self.repo_root) if self._cache_cm_factory is None else None
        challenge = secrets.token_hex(32)
        counters = {
            "preflightCalls": 0,
            "taskPortQueryAttempts": 0,
            "workerSpawnAttempts": 0,
            "recoveryAttempts": 0,
        }
        evidence = {
            "schemaVersion": 1,
            "kind": f"ew-framework-{spec.kind}",
            "completed": False,
            "admitted": False,
            "productionAdmissionAssessed": True,
            "moduleId": spec.module_id,
            "moduleKind": spec.kind,
            "target": spec.target_bundle_id,
            "challenge": challenge,
            "stage": "admission",
            "counters": counters,
            "worker": {name: 0 for name in WORKER_COUNTERS},
            "recovery": {"attempted": False},
            "cache": fc.record_inherited_cache() if fc is not None else {},
        }
        directory = None
        if output_dir is not None:
            out_root = Path(output_dir)
            out_root.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            directory = Path(tempfile.mkdtemp(prefix=f"ew-run-{stamp}-", dir=str(out_root)))
        before = None
        ips_before = None
        try:
            primary_decision = self.store.evaluate(
                module_id=spec.module_id,
                target_bundle_id=spec.target_bundle_id,
                module_path=spec.module_path,
            )
            evidence["admission"] = primary_decision.to_dict()
            if not primary_decision.allowed:
                evidence["failure"] = {"stage": "admission", "type": "AdmissionDenied", "code": primary_decision.code, "message": primary_decision.reason}
                return self._finalize_evidence(evidence, directory)
            dylib_decision = None
            if adapter.requires_dylib:
                if not spec.dylib_module_id or spec.dylib_path is None:
                    evidence["failure"] = {"stage": "admission", "type": "AdmissionDenied", "code": "missing_dylib_spec", "message": "native_dylib_probe requires both dylib_module_id and dylib_path"}
                    return self._finalize_evidence(evidence, directory)
                dylib_decision = self.store.evaluate(
                    module_id=spec.dylib_module_id,
                    target_bundle_id=spec.target_bundle_id,
                    module_path=spec.dylib_path,
                )
                evidence["dylibAdmission"] = dylib_decision.to_dict()
                if not dylib_decision.allowed:
                    evidence["failure"] = {"stage": "admission", "type": "AdmissionDenied", "code": dylib_decision.code, "message": dylib_decision.reason}
                    return self._finalize_evidence(evidence, directory)
            evidence["admitted"] = True
            if getattr(adapter, "delegates_orchestration", False) and spec.kind == DOCK_ZERO_SLOT:
                require(spec.target_bundle_id == DOCK_BUNDLE_ID, "dock_zero_slot only targets com.apple.dock")
                evidence["stage"] = "toctou-rehash"
                require(sha256_file(spec.module_path) == primary_decision.actual_sha256, "DockZeroSlot probe SHA-256 drifted before execution")
                require(sha256_file(spec.dylib_path) == dylib_decision.actual_sha256, "DockZeroSlot dylib SHA-256 drifted before execution")
                if self._zero_slot_fn is None:
                    canonical_probes = {
                        (self.repo_root / "Verification" / "DockZeroSlot" / "DockZeroSlotProbe.js").resolve(),
                        (self.repo_root / "Modules" / "DockZeroSlot" / "DockZeroSlotProbe.js").resolve(),
                    }
                    require(Path(spec.module_path).resolve() in canonical_probes, f"dock_zero_slot probe path must match a canonical probe: {sorted(str(p) for p in canonical_probes)}")
                evidence["stage"] = "dock-zero-slot-delegated"
                counters["workerSpawnAttempts"] += 1
                dzs_rc, dzs_ev = self._execute_zero_slot(spec, primary_decision.actual_sha256, dylib_decision.actual_sha256, timeout, directory)
                evidence["dockZeroSlotExitCode"] = dzs_rc
                if isinstance(dzs_ev, dict):
                    for field in ("mode", "policy", "worker", "states", "summaryMetrics", "controllerStats", "soak", "texteditQuit", "finalSpaceTopology", "sameDockProcessThroughout", "securityPolicyUnchanged", "bootargsUnchanged", "cache", "recovery", "newIpsReports", "before", "after", "healthBefore", "healthAfter", "taskPortQuery", "supervision", "failure"):
                        if field in dzs_ev:
                            evidence[field] = dzs_ev[field]
                    if "evidenceFile" in dzs_ev:
                        evidence["dockZeroSlotEvidenceFile"] = dzs_ev["evidenceFile"]
                    evidence["sameHostThroughout"] = dzs_ev.get("sameDockProcessThroughout")
                    evidence["completed"] = bool(dzs_rc == 0 and dzs_ev.get("completed") is True)
                else:
                    evidence["completed"] = False
                return self._finalize_evidence(evidence, directory)
            ips_before = self._ips_fn()
            evidence["ipsBefore"] = ips_before
            evidence["stage"] = "preflight"
            counters["preflightCalls"] += 1
            before = evidence["before"] = self._preflight(spec.target_bundle_id, directory, "before")
            require(environment_debugging_ready(before), "Debugging environment is not explicitly enabled or is unknown")
            boot_rc, boot_val = self._bootargs(directory, "bootargs-before")
            require(boot_rc == 0, "Cannot read effective boot arguments")
            evidence["bootargsBefore"] = boot_val
            is_dock = spec.target_bundle_id == DOCK_BUNDLE_ID
            if is_dock:
                evidence["stage"] = "health-before"
                baseline_health = evidence["healthBefore"] = self._health(before["host"]["pid"], directory, "health-before")
                require(baseline_health.get("responsive") is True, "Dock must be responsive before instrumentation")
                evidence["stage"] = "task-port-query"
                counters["taskPortQueryAttempts"] += 1
                tp_rc, tp_res = self._task_port(before["host"]["pid"], directory, "task-port-query")
                evidence["taskPortQuery"] = tp_res
                require(
                    tp_rc == 0 and tp_res.get("taskPortAcquired") is True and tp_res.get("machResult") == 0
                    and tp_res.get("portReleaseResult") == 0 and tp_res.get("sameDockProcessAfterQuery") is True,
                    "Dock task port was not acquired and released cleanly",
                )
            evidence["stage"] = "toctou-rehash"
            source_bytes = Path(spec.module_path).read_bytes()
            require(sha256_file(spec.module_path) == primary_decision.actual_sha256, "Module file SHA-256 drifted before worker launch")
            if adapter.requires_dylib:
                require(sha256_file(spec.dylib_path) == dylib_decision.actual_sha256, "Native dylib SHA-256 drifted before worker launch")
            evidence["stage"] = "worker"
            cache_factory = self._cache_cm_factory if self._cache_cm_factory is not None else fc.short_frida_cache
            run_dir = directory if directory is not None else Path(tempfile.mkdtemp(prefix="ew-run-work-"))
            owns_run_dir = directory is None
            try:
                with cache_factory() as cache_info:
                    evidence["cache"] = cache_info
                    counters["workerSpawnAttempts"] += 1
                    worker_state, supervision = self._run_supervised_worker(
                        spec=spec, adapter=adapter, before=before, source_text=source_bytes.decode("utf-8"),
                        challenge=challenge, directory=run_dir, cache_info=cache_info, timeout=timeout, evidence=evidence,
                    )
                    evidence["worker"] = worker_state
                    evidence["supervision"] = supervision
            finally:
                if owns_run_dir:
                    import shutil
                    shutil.rmtree(run_dir, ignore_errors=True)
            require(evidence["cache"].get("runtimeCacheRemoved") is True, "Short runtime cache directory was not removed")
            if adapter.uses_duplex_trigger:
                require(evidence.get("healthTrigger", {}).get("responsive") is True, "Read-only trigger health probe did not confirm responsive host")
            require(
                not evidence["supervision"].get("failure") and evidence["supervision"].get("workerExitCode") == 0 and evidence["worker"].get("completed") is True,
                f"Worker execution did not complete: {evidence['worker'].get('failure') or evidence['supervision']}",
            )
            if spec.kind == NATIVE_DYLIB_PROBE:
                classification = evidence["worker"]["classification"]
                evidence["dylibOutcome"] = classification["outcome"]
                evidence["dylibLoaded"] = classification["dylibLoaded"]
                evidence["dlerror"] = classification["dlerror"]
                if not classification["dylibLoaded"]:
                    evidence["amfiDiagnostics"] = self._amfi_fn(directory, Path(spec.dylib_path).name, before["host"]["pid"])
        except (Exception, KeyboardInterrupt) as exc:
            evidence["failure"] = {"stage": evidence["stage"], "type": type(exc).__name__, "message": str(exc)}
        finally:
            if ips_before is not None:
                ips_after = self._ips_fn()
                evidence["ipsAfter"] = ips_after
                evidence["newIpsReports"] = sorted(set(ips_after) - set(ips_before))
            if before is not None:
                try:
                    counters["preflightCalls"] += 1
                    after = evidence["after"] = self._preflight(spec.target_bundle_id, directory, "after")
                    evidence["sameHostThroughout"] = same_host(before, after)
                    evidence["sameDockProcessThroughout"] = evidence["sameHostThroughout"]
                    evidence["securityPolicyUnchanged"] = same_policy(before, after)
                    boot_rc, boot_after = self._bootargs(directory, "bootargs-after")
                    evidence["bootargsAfter"] = boot_after
                    evidence["bootargsUnchanged"] = boot_rc == 0 and boot_after == evidence.get("bootargsBefore")
                    attach_attempts = evidence["worker"].get("attachAttempts", 0)
                    is_dock = spec.target_bundle_id == DOCK_BUNDLE_ID
                    if is_dock:
                        evidence["healthAfter"] = self._health(after["host"]["pid"], directory, "health-after")
                        if restart_needed(before, after, evidence["healthAfter"], attach_attempts):
                            counters["recoveryAttempts"] += 1
                            evidence["recovery"] = {"attempted": True, "reason": "Original Dock no longer responds to bounded AX query"}
                            counters["preflightCalls"] += 1
                            require(same_host(before, self._preflight(spec.target_bundle_id, directory, "before-recovery")), "Dock changed before recovery; do not signal replacement")
                            evidence["recovery"]["exitCode"] = self._signal_host(before["host"]["pid"], directory)
                            counters["preflightCalls"] += 1
                            evidence["recovery"]["after"] = self._preflight(spec.target_bundle_id, directory, "after-recovery")
                        elif attach_attempts > 0 and evidence["healthAfter"].get("responsive") is not True:
                            evidence["recovery"]["reason"] = "Health unknown; do not kill a possibly healthy Dock"
                    if "failure" not in evidence:
                        require(evidence["sameHostThroughout"], "Target host exited or restarted during execution")
                        require(evidence["securityPolicyUnchanged"] and evidence["bootargsUnchanged"], "Security state changed during execution")
                        if is_dock:
                            require(evidence["healthAfter"].get("responsive") is True and not evidence["recovery"]["attempted"], "Dock was not healthy after detach")
                        require(not evidence.get("newIpsReports"), f"New diagnostic crash reports appeared: {evidence.get('newIpsReports')}")
                        evidence["completed"] = True
                except (Exception, KeyboardInterrupt) as exc:
                    evidence["finalObservationError"] = {"type": type(exc).__name__, "message": str(exc)}
                    evidence["completed"] = False
                    attach_attempts = evidence["worker"].get("attachAttempts", 0)
                    if spec.target_bundle_id == DOCK_BUNDLE_ID and attach_attempts > 0 and "after" not in evidence and directory is not None:
                        after_stdout = directory / "after.stdout"
                        if after_stdout.exists():
                            try:
                                discovery = json.loads(after_stdout.read_text(encoding="utf-8"))
                                if discovery.get("host", {}).get("matchingProcesses") == 0:
                                    counters["recoveryAttempts"] += 1
                                    evidence["recovery"] = {"attempted": True, "reason": "Dock absent after instrumentation", "action": "background-launch-system-Dock"}
                                    evidence["recovery"]["exitCode"] = self._launch_dock(directory)
                                    counters["preflightCalls"] += 1
                                    evidence["recovery"]["after"] = self._preflight(spec.target_bundle_id, directory, "after-recovery")
                            except (Exception, KeyboardInterrupt) as rec_exc:
                                evidence["recovery"]["error"] = {"type": type(rec_exc).__name__, "message": str(rec_exc)}
        return self._finalize_evidence(evidence, directory)

    def _execute_zero_slot(self, spec, probe_sha, dylib_sha, timeout, directory):
        if self._zero_slot_fn is not None:
            return self._zero_slot_fn(spec, probe_sha, dylib_sha, timeout, directory)
        opts = spec.options or {}
        script = self.repo_root / "Verification" / "DockZeroSlot" / "dock_zero_slot.py"
        dzs_mode = opts.get("dzs_mode", "verify-5-states")
        target_app = opts.get("fixture_bundle_id", "com.extensionworkbench.ZeroSlotFixture")
        observer = opts.get("space_observer") or (self.repo_root / "build" / "dock-space-observer" / "MacFoundry Observer.app" / "Contents" / "MacOS" / "space-observer")
        fixture_ctl = opts.get("fixture_ctl") or (self.repo_root / "Verification" / "ZeroSlotFixture" / "zero_slot_fixture_ctl.py")
        tile_inspector = opts.get("tile_inspector") or (self.repo_root / "build" / "zero-slot-fixture" / "DockTileInspector")
        mc_controls = opts.get("mc_controls") or (self.repo_root / "build" / "dock-zero-slot" / "mc-controls")
        raw_pmode = opts.get("policy_mode")
        all_non_pinned_modes = ("verify-complex-nondisruptive", "verify-spaces-fullscreen", "verify-everyday-edges", "verify-soak")
        pmode = "all-non-pinned" if raw_pmode in ("all_non_pinned", "all-non-pinned") else ("scoped" if raw_pmode == "scoped" else ("all-non-pinned" if dzs_mode in all_non_pinned_modes else None))
        out_dir = directory if directory is not None else (self.repo_root / "build" / "dock-zero-slot")
        soak_seconds = opts.get("soak_seconds")
        eff_timeout = float(timeout)
        if dzs_mode == "verify-soak":
            soak_val = float(soak_seconds) if soak_seconds is not None else 60.0
            eff_timeout = max(eff_timeout, soak_val + 45.0)
        cmd = [
            sys.executable, str(script),
            "--owner-opt-in",
            "--approve-probe-sha256", probe_sha,
            "--approve-dylib-sha256", dylib_sha,
            "--probe-path", str(Path(spec.module_path).resolve()),
            "--dylib-path", str(Path(spec.dylib_path).resolve()),
            "--mode", str(dzs_mode),
            "--target-bundle-id", str(target_app),
            "--space-observer", str(observer),
            "--fixture-ctl", str(fixture_ctl),
            "--tile-inspector", str(tile_inspector),
            "--mc-controls", str(mc_controls),
            "--timeout", str(eff_timeout),
            "--output-dir", str(out_dir),
        ]
        if pmode is not None:
            cmd.extend(["--policy-mode", pmode])
        if opts.get("hide_debounce_ms") is not None:
            cmd.extend(["--hide-debounce-ms", str(opts["hide_debounce_ms"])])
        if soak_seconds is not None:
            cmd.extend(["--soak-seconds", str(soak_seconds)])
        proc = subprocess.run(cmd, cwd=str(self.repo_root), capture_output=True, text=True, timeout=max(eff_timeout + 60.0, 120.0))
        payload = json.loads(proc.stdout) if proc.stdout.strip() else {"completed": False, "failure": {"stage": "dock-zero-slot-delegated", "message": proc.stderr.strip()}}
        return proc.returncode, payload

    def _finalize_evidence(self, evidence, directory):
        if directory is not None:
            dest = Path(directory) / "evidence.json"
            dest.write_text(json.dumps(evidence, indent=2, sort_keys=True) + chr(10), encoding="utf-8")
            evidence["evidenceFile"] = str(dest)
        return evidence
