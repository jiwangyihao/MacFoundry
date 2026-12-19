"""Ordinary-user LaunchAgent manager for ExtensionWorkbench dock-watch daemon.

Uses only per-user ~/Library/LaunchAgents/<label>.plist and launchctl
bootstrap/bootout/print gui/<uid> (zero sudo). Enforces fail-closed two-gate
preflight before service start and ordered one-click rollback.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import time

from .admission import AdmissionStore, ValidationError
from .engine import DOCK_BUNDLE_ID, default_repo_root, run_dock_health_binary, run_preflight_binary
from .policy import ZeroSlotPolicyStore
from .probes import DOCK_ZERO_SLOT
from .observer_identity import IdentityError, process_identity, same_identity
from .registry import default_modules_dir
DEFAULT_SERVICE_LABEL = "com.macfoundry.dock-watch"
DEFAULT_PROBE_MODULE_ID = "dock-zero-slot-probe"
DEFAULT_DYLIB_MODULE_ID = "dock-zero-slot-dylib"
NATIVE_STATUS_MAX_AGE_MS = 5000
_LABEL_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")

def _observation_age_ms(observed):
    if isinstance(observed, str):
        try:
            at = datetime.fromisoformat(observed.replace('Z', '+00:00'))
            if at.tzinfo is not None:
                age = (datetime.now(timezone.utc) - at).total_seconds() * 1000
                if age >= 0:
                    return age
        except ValueError:
            pass
    return None


def window_stream_ready(daemon, watch):
    observer = daemon.get('observer') or {}
    native = daemon.get('nativeStatus') or {}
    native_age = daemon.get('nativeStatusAgeMs')
    census_age = observer.get('censusAgeMs')
    return bool(watch is not None and same_identity(daemon.get('writerIdentity'), watch) and
                daemon.get('loaded') and observer.get('alive') is True and observer.get('connected') is True and
                observer.get('launchMethod') == 'main_app_session' and observer.get('backend') == 'accessibility' and
                observer.get('axTrusted') is True and type(observer.get('pid')) is int and observer['pid'] > 0 and
                observer.get('startTime') and type(observer.get('ownerAppPid')) is int and observer['ownerAppPid'] > 0 and
                observer.get('ownerAppStart') and observer.get('brokerPid') and observer.get('brokerStart') and
                type(observer.get('sourceGeneration')) is int and observer['sourceGeneration'] > 0 and
                type(observer.get('censusCount')) is int and observer['censusCount'] > 0 and
                observer.get('censusGeneration') == observer['sourceGeneration'] and
                type(census_age) in (int, float) and 0 <= census_age <= NATIVE_STATUS_MAX_AGE_MS and
                type(native_age) in (int, float) and 0 <= native_age <= NATIVE_STATUS_MAX_AGE_MS and
                native.get('state') == 'enabled' and native.get('activeHooks') == 1 and native.get('faultCount') == 0 and
                type(daemon.get('watchedDockPid')) is int and daemon['watchedDockPid'] > 0 and
                daemon.get('nativeStatusPid') == daemon['watchedDockPid'] and not daemon.get('nativeStatusError'))



def _utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_service_label(label):
    if not isinstance(label, str) or len(label) > 128 or not _LABEL_RE.match(label):
        raise ValidationError(f"Invalid LaunchAgent label: {label!r}")
    return label


def default_launch_agents_dir():
    return Path.home() / "Library" / "LaunchAgents"


def default_log_dir():
    override = os.environ.get("MF_LOG_DIR", "").strip() or os.environ.get("EW_LOG_DIR", "").strip()
    return Path(override) if override else (Path.home() / "Library" / "Logs" / "MacFoundry")


def default_state_dir():
    override = os.environ.get("MF_STATE_DIR", "").strip() or os.environ.get("EW_STATE_DIR", "").strip()
    return Path(override) if override else (Path.home() / ".config" / "MacFoundry")


def default_venv_python(repo_root):
    override = os.environ.get("MF_VENV_PYTHON", "").strip() or os.environ.get("EW_VENV_PYTHON", "").strip()
    if override:
        return Path(override)
    env_venv = os.environ.get("MF_VENV", "").strip() or os.environ.get("EW_VENV", "").strip()
    if env_venv:
        cand = Path(env_venv) / "bin" / "python"
        if cand.is_file():
            return cand
    prod_venv = Path.home() / ".local" / "share" / "MacFoundry" / "venv" / "bin" / "python"
    if prod_venv.is_file():
        return prod_venv
    local_venv = Path(repo_root) / "build" / "frida-verify-venv" / "bin" / "python"
    if local_venv.is_file():
        return local_venv
    return Path(sys.executable)


@dataclass(frozen=True)
class ServiceConfig:
    label: str = DEFAULT_SERVICE_LABEL
    repo_root: Path = None
    python_executable: Path = None
    launch_agents_dir: Path = None
    log_dir: Path = None
    state_dir: Path = None
    store_path: Path = None
    policy_path: Path = None
    modules_dir: Path = None
    module_id: str = DEFAULT_PROBE_MODULE_ID
    dylib_module_id: str = DEFAULT_DYLIB_MODULE_ID
    module_path: Path = None
    dylib_path: Path = None
    space_observer_path: Path = None
    target_bundle_id: str = DOCK_BUNDLE_ID
    interval: float = 0.5

    def resolved(self):
        lbl = validate_service_label(self.label)
        root = Path(self.repo_root).resolve() if self.repo_root else default_repo_root()
        py = Path(self.python_executable) if self.python_executable else default_venv_python(root)
        la_dir = Path(self.launch_agents_dir) if self.launch_agents_dir else default_launch_agents_dir()
        lg_dir = Path(self.log_dir) if self.log_dir else default_log_dir()
        st_dir = Path(self.state_dir) if self.state_dir else default_state_dir()
        store = Path(self.store_path) if self.store_path else (st_dir / "admission.json")
        policy = Path(self.policy_path) if self.policy_path else (st_dir / "zero_slot_policy.json")
        mods_dir = Path(self.modules_dir) if self.modules_dir else default_modules_dir()
        if self.module_path:
            mod_path = Path(self.module_path)
        else:
            sdk_probe = root / "Modules" / "DockZeroSlot" / "DockZeroSlotProbe.js"
            mod_path = sdk_probe if sdk_probe.is_file() else (root / "Verification" / "DockZeroSlot" / "DockZeroSlotProbe.js")
        dy_path = Path(self.dylib_path) if self.dylib_path else (root / "build" / "dock-zero-slot" / "libew_dock_zero_slot_arm64e.dylib")
        obs_path = Path(self.space_observer_path) if self.space_observer_path else (root / "build" / "dock-space-observer" / "MacFoundry Observer.app" / "Contents" / "MacOS" / "space-observer")
        return ServiceConfig(
            label=lbl, repo_root=root, python_executable=py, launch_agents_dir=la_dir,
            log_dir=lg_dir, state_dir=st_dir, store_path=store, policy_path=policy,
            modules_dir=mods_dir,
            module_id=self.module_id, dylib_module_id=self.dylib_module_id,
            module_path=mod_path, dylib_path=dy_path, space_observer_path=obs_path,
            target_bundle_id=self.target_bundle_id, interval=self.interval,
        )
    @property
    def plist_path(self):
        return self.launch_agents_dir / f"{self.label}.plist"

    @property
    def status_path(self):
        return self.state_dir / f"{self.label}.status.json"

    @property
    def events_path(self):
        return self.state_dir / f"{self.label}.events.jsonl"

    @property
    def stdout_log(self):
        return self.log_dir / f"{self.label}.out.log"

    @property
    def stderr_log(self):
        return self.log_dir / f"{self.label}.err.log"


def build_launchagent_plist(config):
    cfg = config.resolved()
    program_args = [
        str(cfg.python_executable), "-m", "ew_framework", "watch",
        "--store", str(cfg.store_path),
        "--policy-file", str(cfg.policy_path),
        "--modules-dir", str(cfg.modules_dir),
        "--repo-root", str(cfg.repo_root),
        "--module-id", cfg.module_id,
        "--target", cfg.target_bundle_id,
        "--module-path", str(cfg.module_path),
        "--kind", DOCK_ZERO_SLOT,
        "--dylib-module-id", cfg.dylib_module_id,
        "--dylib-path", str(cfg.dylib_path),
        "--space-observer", str(cfg.space_observer_path),
        "--interval", str(cfg.interval),
        "--max-failures", "5",
        "--events-log", str(cfg.events_path),
        "--status-file", str(cfg.status_path),
    ]
    return {
        "Label": cfg.label,
        "ProgramArguments": program_args,
        "WorkingDirectory": str(cfg.repo_root),
        "EnvironmentVariables": {
            "PYTHONPATH": str(cfg.repo_root / "Runtime"),
            "PYTHONUNBUFFERED": "1",
            "MF_STATE_PATH": str(cfg.store_path),
            "EW_STATE_PATH": str(cfg.store_path),
            "MF_POLICY_PATH": str(cfg.policy_path),
            "EW_POLICY_PATH": str(cfg.policy_path),
            "MF_MODULES_DIR": str(cfg.modules_dir),
            "EW_MODULES_DIR": str(cfg.modules_dir),
        },
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ProcessType": "Background",
        "ThrottleInterval": 5,
        "StandardOutPath": str(cfg.stdout_log),
        "StandardErrorPath": str(cfg.stderr_log),
    }

_MISSING_SERVICE = re.compile(
    r'(?:Bad request\.\r?\n)?Could not find service'
    r'(?: "([A-Za-z0-9.-]+)"(?: in domain for user gui: ([0-9]+))?)?'
)


def _service_fields(output, service_target):
    # A service record can contain coalitions with their own state and PID.
    lines = output.strip().splitlines()
    if lines and lines[0].endswith(" = {"):
        if service_target is not None and lines[0] != f"{service_target} = {{":
            raise ValueError("unexpected service target")
        if lines[-1].strip() != "}":
            raise ValueError("incomplete service record")
        lines.pop()
        del lines[0]
    fields = {}
    depth = 0
    for line in lines:
        line = line.strip()
        if line.endswith("{"):
            depth += 1
        elif line == "}":
            if not depth:
                raise ValueError("unexpected end of service record")
            depth -= 1
        elif not depth and line:
            key, sep, value = line.partition("=")
            key = key.strip()
            if not sep:
                raise ValueError("malformed service field")
            if key in ("state", "pid", "last exit code"):
                if key in fields:
                    raise ValueError(f"duplicate {key}")
                fields[key] = value.strip()
    if depth:
        raise ValueError("incomplete service field")
    state = fields.get("state")
    if state not in ("running", "waiting", "not running", "spawn scheduled", "exited", "exiting", "throttled"):
        raise ValueError("missing or unrecognized service state")
    pid = fields.get("pid")
    if pid is not None:
        if not re.fullmatch(r"[1-9][0-9]{0,9}", pid) or int(pid) > 2**31 - 1:
            raise ValueError(f"invalid pid: {pid[:32]}")
        pid = int(pid)
    elif state in ("running", "exiting"):
        raise ValueError(f"missing pid for {state} service")
    last_exit = fields.get("last exit code")
    if last_exit is not None:
        try:
            last_exit = int(last_exit)
        except ValueError:
            pass  # launchctl also reports e.g. (never exited).
    return state, pid, last_exit


def parse_launchctl_print(returncode, stdout, stderr, *, service_target=None):
    """Only an explicit missing-service diagnostic establishes loaded=False."""
    result = {"loaded": None, "pid": None, "lastExitCode": None, "state": "unknown",
              "queryExitCode": returncode, "rawError": None}
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        result["rawError"] = "Invalid launchctl print output"
        return result
    if type(returncode) is not int or returncode != 0 or stderr.strip():
        message = stderr.strip() or stdout.strip()
        result["rawError"] = message[:300] or f"launchctl print failed (exit {returncode})"
        if type(returncode) is int and returncode == 113 and not (stderr.strip() and stdout.strip()):
            missing = _MISSING_SERVICE.fullmatch(message)
            if missing:
                label, uid = missing.groups()
                if service_target is not None:
                    domain, _, expected_label = service_target.rpartition("/")
                    if (label and label != expected_label) or (uid and domain != f"gui/{uid}"):
                        return result
                result.update(loaded=False, state="unloaded")
        return result
    try:
        state, pid, last_exit = _service_fields(stdout, service_target)
    except ValueError as exc:
        result["rawError"] = f"Invalid launchctl print output: {exc}"
    else:
        result.update(loaded=True, pid=pid, lastExitCode=last_exit, state=state)
    return result


def _default_launchctl(args, timeout=10.0):
    proc = subprocess.run(["/bin/launchctl", *[str(a) for a in args]], capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def _default_plutil_lint(plist_path):
    if sys.platform != "darwin":
        return 0, "skipped-non-darwin", ""
    proc = subprocess.run(["/usr/bin/plutil", "-lint", str(plist_path)], capture_output=True, text=True, timeout=10)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _default_pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _default_frida_caches():
    tmp = Path("/tmp")
    if not tmp.exists():
        return []
    return sorted(str(p) for p in tmp.glob("ew-frida-*"))


class LaunchAgentManager:
    """Pure ordinary-user (gui/<uid>) LaunchAgent controller with fail-closed start and one-click rollback."""

    def __init__(
        self,
        config,
        launchctl_fn=None,
        plutil_fn=None,
        pid_alive_fn=None,
        preflight_fn=None,
        health_fn=None,
        dock_kill_fn=None,
        caches_fn=None,
        uid_fn=None,
    ):
        self.cfg = config.resolved()
        self._launchctl = launchctl_fn or _default_launchctl
        self._plutil = plutil_fn or _default_plutil_lint
        self._pid_alive = pid_alive_fn or _default_pid_alive
        self._preflight = preflight_fn
        self._health = health_fn
        self._dock_kill = dock_kill_fn
        self._caches = caches_fn or _default_frida_caches
        self._uid = uid_fn or os.getuid

    @property
    def domain(self):
        return f"gui/{self._uid()}"

    @property
    def service_target(self):
        return f"{self.domain}/{self.cfg.label}"

    def _check_admission_and_policy(self):
        store = AdmissionStore(self.cfg.store_path)
        probe_dec = store.evaluate(self.cfg.module_id, self.cfg.target_bundle_id, module_path=self.cfg.module_path)
        dylib_dec = store.evaluate(self.cfg.dylib_module_id, self.cfg.target_bundle_id, module_path=self.cfg.dylib_path)
        policy_st = ZeroSlotPolicyStore(self.cfg.policy_path).status()
        corrupt = probe_dec.store_corrupt or dylib_dec.store_corrupt or policy_st["corrupt"]
        allowed = (not corrupt) and probe_dec.allowed and dylib_dec.allowed
        return {
            "allowed": allowed,
            "corrupt": corrupt,
            "probeAdmission": probe_dec.to_dict(),
            "dylibAdmission": dylib_dec.to_dict(),
            "policyStatus": policy_st,
        }

    def _read_daemon_status(self):
        if not self.cfg.status_path.is_file():
            return None
        try:
            return json.loads(self.cfg.status_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"corrupt": True, "error": str(exc)}

    def install(self):
        if self._uid() == 0:
            raise RuntimeError("Refusing to install user LaunchAgent as root; run as ordinary user (EUID 501)")
        self.cfg.launch_agents_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.log_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        plist_data = build_launchagent_plist(self.cfg)
        xml_bytes = plistlib.dumps(plist_data, fmt=plistlib.FMT_XML, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".ew-plist-", suffix=".tmp", dir=str(self.cfg.launch_agents_dir))
        try:
            os.chmod(tmp_name, 0o644)
            with os.fdopen(fd, "wb") as handle:
                handle.write(xml_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.cfg.plist_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        lint_rc, lint_out, lint_err = self._plutil(self.cfg.plist_path)
        return {
            "installed": lint_rc == 0,
            "label": self.cfg.label,
            "domain": self.domain,
            "plistPath": str(self.cfg.plist_path),
            "logDir": str(self.cfg.log_dir),
            "stateDir": str(self.cfg.state_dir),
            "plutilLintExitCode": lint_rc,
            "plutilLintOutput": lint_out or lint_err,
        }

    def start(self, wait_ready=8.0, auto_install=False):
        if self._uid() == 0:
            raise RuntimeError("Refusing to start user LaunchAgent as root")
        gate = self._check_admission_and_policy()
        if not gate["allowed"]:
            return {
                "started": False,
                "reason": "admission_or_policy_denied",
                "exitCode": 4 if gate["corrupt"] else 3,
                "label": self.cfg.label,
                "domain": self.domain,
                "bootstrapCalls": 0,
                **gate,
            }
        if not self.cfg.plist_path.is_file():
            if auto_install:
                inst = self.install()
                if not inst["installed"]:
                    return {"started": False, "reason": "install_failed", "exitCode": 1, "install": inst, "bootstrapCalls": 0}
            else:
                return {"started": False, "reason": "plist_not_installed", "exitCode": 1, "plistPath": str(self.cfg.plist_path), "bootstrapCalls": 0}
        rc_p, out_p, err_p = self._launchctl(["print", self.service_target])
        parsed_before = parse_launchctl_print(rc_p, out_p, err_p)
        boot_rc = 0
        boot_out = boot_err = ""
        boot_calls = 0
        restarted_from_circuit = False
        old_pid = parsed_before.get("pid") if parsed_before["loaded"] else None
        if parsed_before["loaded"]:
            daemon_before = self._read_daemon_status()
            writer_pid = (daemon_before.get("writerIdentity") or {}).get("pid") if isinstance(daemon_before, dict) else None
            status_matches_running = writer_pid is None or old_pid is None or writer_pid == old_pid
            cb_open = isinstance(daemon_before, dict) and not daemon_before.get("corrupt") and status_matches_running and (
                bool((daemon_before.get("circuitBreaker") or {}).get("open"))
                or daemon_before.get("lastAction") in ("circuit_open", "circuit_opened")
            )
            if cb_open:
                stop_res = self.stop(wait_stop=min(5.0, max(1.0, float(wait_ready))))
                if not stop_res.get("stopped"):
                    return {
                        "started": False, "reason": "circuit_restart_stop_failed", "exitCode": 1,
                        "label": self.cfg.label, "domain": self.domain, "bootstrapCalls": 0, "stop": stop_res,
                    }
                parsed_before = {"loaded": False, "pid": None}
                restarted_from_circuit = True
        if not parsed_before["loaded"]:
            boot_calls = 1
            boot_rc, boot_out, boot_err = self._launchctl(["bootstrap", self.domain, str(self.cfg.plist_path)])
            if boot_rc != 0:
                return {
                    "started": False, "reason": "bootstrap_failed", "exitCode": 1,
                    "label": self.cfg.label, "domain": self.domain, "bootstrapCalls": boot_calls,
                    "launchctlExitCode": boot_rc, "launchctlOutput": (boot_err or boot_out).strip(),
                }
        deadline = time.monotonic() + max(0.0, float(wait_ready))
        daemon_st = None
        while True:
            daemon_st = self._read_daemon_status()
            fresh_status = True
            if restarted_from_circuit and isinstance(daemon_st, dict):
                writer_pid = (daemon_st.get("writerIdentity") or {}).get("pid")
                if old_pid is not None and writer_pid is not None:
                    fresh_status = writer_pid != old_pid
                else:
                    fresh_status = daemon_st.get("lastAction") not in ("circuit_open", "circuit_opened", "stopped")
            if isinstance(daemon_st, dict) and not daemon_st.get("corrupt") and fresh_status and (daemon_st.get("counters") or {}).get("reconcileCycles", 0) >= 1:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        st = self.status()
        return {
            "started": bool(st["launchctl"]["loaded"]),
            "exitCode": 0 if st["launchctl"]["loaded"] else 1,
            "label": self.cfg.label,
            "domain": self.domain,
            "bootstrapCalls": boot_calls,
            "restartedFromCircuitOpen": restarted_from_circuit,
            "statusReady": daemon_st is not None and not daemon_st.get("corrupt"),
            "status": st,
        }

    def _service_command(self, command, target):
        try:
            rc, out, err = self._launchctl([command, target])
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            return getattr(exc, "returncode", None), "", f"{type(exc).__name__}: {exc}"
        return rc, out, err

    def _query_service(self, target):
        return parse_launchctl_print(*self._service_command("print", target), service_target=target)

    def status(self):
        lc = self._query_service(self.service_target)
        daemon_st = self._read_daemon_status()
        admission_st = AdmissionStore(self.cfg.store_path).status()
        policy_st = ZeroSlotPolicyStore(self.cfg.policy_path).status()
        counters = (daemon_st or {}).get("counters") or {}
        native_age_ms = _observation_age_ms((daemon_st or {}).get('nativeStatusObservedUTC'))
        observer = dict((daemon_st or {}).get('observer') or {})
        observer['censusAgeMs'] = _observation_age_ms(observer.get('lastCensusUTC'))
        watch = None
        if lc.get('loaded') and lc.get('pid'):
            try:
                candidate = process_identity(lc['pid'])
                if candidate['uid'] == self._uid():
                    watch = candidate
            except IdentityError:
                pass
        result = {
            "schemaVersion": 1,
            "checkedAtUTC": _utc_now(),
            "label": self.cfg.label,
            "domain": self.domain,
            "plistPath": str(self.cfg.plist_path),
            "plistExists": self.cfg.plist_path.is_file(),
            "launchctl": lc,
            "daemon": {
                "statusFile": str(self.cfg.status_path),
                "statusPresent": daemon_st is not None,
                "writerIdentity": (daemon_st or {}).get("writerIdentity"),
                "watchedDockPid": (daemon_st or {}).get("watchedDockPid"),
                "loaded": bool((daemon_st or {}).get("loaded")),
                "hiddenBundles": list((daemon_st or {}).get("hiddenBundles") or []),
                "hideDebounceMs": (daemon_st or {}).get("hideDebounceMs", policy_st.get("hide_debounce_ms")),
                "restartReadmissionCount": counters.get("restartReadmissionCount", 0),
                "observerRestartCount": (daemon_st or {}).get("observerRestartCount", counters.get("observerRestartCount", 0)),
                "daemonRssKb": (daemon_st or {}).get("daemonRssKb"),
                "observer": observer,
                "debounce": (daemon_st or {}).get("debounce"),
                "lastAction": (daemon_st or {}).get("lastAction"),
                "lastError": (daemon_st or {}).get("lastError"),
                "nativeStatus": (daemon_st or {}).get("nativeStatus"),
                "nativeStatusPid": (daemon_st or {}).get("nativeStatusPid"),
                "nativeStatusObservedUTC": (daemon_st or {}).get("nativeStatusObservedUTC"),
                "nativeStatusAgeMs": native_age_ms,
                "nativeStatusError": (daemon_st or {}).get("nativeStatusError"),
                "counters": counters,
                "registryModules": dict((daemon_st or {}).get("registryModules") or {}),
            },
            "admission": {
                "storePath": admission_st["storePath"],
                "corrupt": admission_st["corrupt"],
                "env_opt_in": admission_st["env_opt_in"],
                "approvalCount": len(admission_st["approvals"]),
            },
            "policy": {
                "policyPath": policy_st["policyPath"],
                "corrupt": policy_st["corrupt"],
                "mode": policy_st["mode"],
                "protect_defaults": policy_st["protect_defaults"],
                "hide_debounce_ms": policy_st["hide_debounce_ms"],
                "excludeCount": len(policy_st["exclude_bundles"]),
                "includeCount": len(policy_st["include_bundles"]),
            },
        }
        result['daemon']['watchIdentity'] = watch
        result['daemon']['windowStreamReady'] = bool(lc.get('loaded') and window_stream_ready(result['daemon'], watch))
        return result

    def _wait_for_stop(self, target, previous_pid, wait_stop):
        deadline = time.monotonic() + max(0.0, float(wait_stop))
        while True:
            now = self._query_service(target)
            if now["loaded"] is None:
                return f"launchctl print after bootout: {now['rawError']}"
            if now["loaded"] is False:
                try:
                    if previous_pid is None or self._pid_alive(previous_pid) is False:
                        return None
                except OSError as exc:
                    return f"Cannot verify exit of pid {previous_pid}: {exc}"
            if time.monotonic() >= deadline:
                if now["loaded"]:
                    return f"{target} still loaded after bootout (pid {now['pid']})"
                return f"Exit of pid {previous_pid} not confirmed after bootout"
            time.sleep(0.1)

    def stop(self, wait_stop=10.0):
        target = self.service_target
        before = self._query_service(target)
        known_pid = before["pid"]
        bootout_rc = None
        bootout_msg = ""
        bootout_called = False
        if before["loaded"] is None:
            error = f"launchctl print before bootout: {before['rawError']}"
        elif before["loaded"] is False and not self.cfg.plist_path.is_file():
            error = None  # Already absent; no bootout was needed or observed.
        else:
            bootout_called = True
            bootout_rc, b_out, b_err = self._service_command("bootout", target)
            bootout_msg = (b_err or b_out).strip()
            if type(bootout_rc) is not int or bootout_rc != 0:
                error = f"launchctl bootout failed (exit {bootout_rc}): {bootout_msg}"
            else:
                error = self._wait_for_stop(target, known_pid, wait_stop)
        caches = self._caches()
        confirmed = error is None
        return {
            "stopped": confirmed,
            "exitCode": 0 if (confirmed and not caches) else 1,
            "error": error,
            "absenceConfirmed": confirmed,
            "label": self.cfg.label,
            "domain": self.domain,
            "wasLoaded": before["loaded"],
            "previousPid": known_pid,
            "bootoutCalled": bootout_called,
            "bootoutExitCode": bootout_rc,
            "bootoutOutput": bootout_msg,
            "processExited": confirmed,
            "fridaCacheLeftovers": caches,
        }

    def _observe_dock_health(self):
        pf_fn = self._preflight or (lambda: run_preflight_binary(self.cfg.repo_root, DOCK_BUNDLE_ID, None, "rollback-preflight"))
        pf = pf_fn()
        dock_pid = pf["host"]["pid"]
        h_fn = self._health or (lambda pid: run_dock_health_binary(self.cfg.repo_root, pid, None, "rollback-health"))
        health = h_fn(dock_pid)
        return dock_pid, pf, health

    def rollback(self, wait_stop=10.0, check_dock_health=True):
        steps = []
        # 1. Disable Gate 1 (env_opt_in=False) so even a racing restart refuses to load.
        store = AdmissionStore(self.cfg.store_path)
        env_disabled = False
        env_err = None
        try:
            st = store.env_disable(note="service rollback")
            env_disabled = st["env_opt_in"] is False
        except Exception as exc:
            env_err = f"{type(exc).__name__}: {exc}"
        steps.append({"step": "env_disable", "ok": env_disabled, "error": env_err})

        # 2. Bootout LaunchAgent and wait for clean daemon exit.
        stop_res = self.stop(wait_stop=wait_stop)
        steps.append({"step": "stop_daemon", "ok": stop_res["stopped"], "result": stop_res})

        # 3. Remove LaunchAgent plist.
        plist_removed = False
        plist_existed = self.cfg.plist_path.is_file()
        if plist_existed:
            self.cfg.plist_path.unlink()
            plist_removed = not self.cfg.plist_path.exists()
        else:
            plist_removed = True
        steps.append({"step": "remove_plist", "ok": plist_removed, "existed": plist_existed, "plistPath": str(self.cfg.plist_path)})

        # 4. Verify native Apple Dock AX health; bounded recovery ONLY if confirmed unresponsive.
        dock_health = None
        dock_pid = None
        recovery_attempted = False
        recovery_result = None
        dock_healthy = True
        if check_dock_health:
            try:
                dock_pid, pf, dock_health = self._observe_dock_health()
                dock_healthy = bool(dock_health.get("responsive") is True)
                steps.append({"step": "dock_health_check", "ok": dock_healthy, "dockPid": dock_pid, "health": dock_health})
                if dock_health.get("axTrusted") is True and dock_health.get("axError") == -25204:
                    recovery_attempted = True
                    kill_fn = self._dock_kill or (lambda pid: subprocess.run(["/bin/kill", "-TERM", str(pid)], capture_output=True, text=True, timeout=4).returncode)
                    kill_rc = kill_fn(dock_pid)
                    time.sleep(0.5)
                    after_pid, _, after_health = self._observe_dock_health()
                    dock_healthy = bool(after_health.get("responsive") is True)
                    recovery_result = {"signaledPid": dock_pid, "killExitCode": kill_rc, "afterDockPid": after_pid, "afterHealth": after_health}
                    steps.append({"step": "bounded_dock_recovery", "ok": dock_healthy, "result": recovery_result})
            except Exception as exc:
                dock_healthy = False
                steps.append({"step": "dock_health_check", "ok": False, "error": f"{type(exc).__name__}: {exc}"})

        caches = self._caches()
        rolled_back = env_disabled and stop_res["stopped"] and plist_removed and dock_healthy and (not caches)
        return {
            "schemaVersion": 1,
            "rolledBackAtUTC": _utc_now(),
            "rolledBack": rolled_back,
            "exitCode": 0 if rolled_back else 1,
            "label": self.cfg.label,
            "domain": self.domain,
            "envOptInAfter": False if env_disabled else None,
            "daemonExited": stop_res["stopped"],
            "plistRemoved": plist_removed,
            "dockPid": dock_pid,
            "dockHealth": dock_health,
            "dockRecoveryAttempted": recovery_attempted,
            "dockRecovery": recovery_result,
            "fridaCacheLeftovers": caches,
            "steps": steps,
        }

    def uninstall(self, purge_state=False, wait_stop=10.0):
        stop_res = self.stop(wait_stop=wait_stop)
        plist_existed = self.cfg.plist_path.is_file()
        if plist_existed:
            self.cfg.plist_path.unlink()
        plist_removed = not self.cfg.plist_path.exists()
        purged = []
        if purge_state:
            for p in (self.cfg.status_path, self.cfg.events_path, self.cfg.stdout_log, self.cfg.stderr_log):
                if p.is_file():
                    p.unlink()
                    purged.append(str(p))
        ok = stop_res["stopped"] and plist_removed and not stop_res["fridaCacheLeftovers"]
        return {
            "uninstalled": ok,
            "exitCode": 0 if ok else 1,
            "label": self.cfg.label,
            "domain": self.domain,
            "plistExisted": plist_existed,
            "plistRemoved": plist_removed,
            "ledgerPreserved": True,
            "purgedRuntimeFiles": purged,
            "stop": stop_res,
        }
