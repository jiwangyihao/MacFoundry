"""Command-line interface for ExtensionWorkbench two-gate runtime framework."""
import argparse
import json
import multiprocessing as mp
from pathlib import Path
import sys

from .admission import ALLOWED_MODULE_KINDS, AdmissionStore, StoreCorruptionError, ValidationError
from .daemon import ExecutablePathHostResolver, FridaPersistentBackend, PreflightBundleHostResolver, ReconcileDaemon
from .engine import DOCK_BUNDLE_ID, FrameworkEngine, default_repo_root
from .launchagent import DEFAULT_DYLIB_MODULE_ID, DEFAULT_PROBE_MODULE_ID, DEFAULT_SERVICE_LABEL, LaunchAgentManager, ServiceConfig
from .policy import ALLOWED_POLICY_MODES, PolicyCorruptionError, ZeroSlotPolicyStore
from .ewctl import run_ewctl
from .probes import ProbeSpec
from .registry import default_modules_dir

def _emit(payload):
    print(json.dumps(payload, indent=2, sort_keys=True), flush=True)


def _add_store_arg(parser):
    parser.add_argument("--store", type=Path, default=None, help="Path to admission JSON store")


def _add_policy_arg(parser):
    parser.add_argument("--policy-file", type=Path, default=None, help="Path to Zero-Slot policy JSON store")


def _add_daemon_common_args(parser):
    _add_store_arg(parser)
    _add_policy_arg(parser)
    parser.add_argument("--repo-root", type=Path, default=None)
    parser.add_argument("--module-id", required=True)
    parser.add_argument("--target", required=True, dest="target_bundle_id")
    parser.add_argument("--module-path", type=Path, required=True)
    parser.add_argument("--kind", choices=ALLOWED_MODULE_KINDS, default="identity_probe")
    parser.add_argument("--dylib-module-id", default="")
    parser.add_argument("--dylib-path", type=Path, default=None)
    parser.add_argument("--space-observer", type=Path, default=None)
    parser.add_argument("--modules-dir", type=Path, default=None, help="Installed ABI v1 modules directory for multi-target resident reconciliation")
    parser.add_argument("--executable-path", type=Path, default=None, help="Resolve standalone Mach-O host by exact executable path instead of GUI bundle")
    parser.add_argument("--events-log", type=Path, default=None)
    parser.add_argument("--status-file", type=Path, default=None)
def _add_service_common_args(parser):
    parser.add_argument("--label", default=DEFAULT_SERVICE_LABEL)
    parser.add_argument("--repo-root", type=Path, default=None)
    parser.add_argument("--python", type=Path, default=None, dest="python_executable")
    parser.add_argument("--launch-agents-dir", type=Path, default=None)
    parser.add_argument("--log-dir", type=Path, default=None)
    parser.add_argument("--state-dir", type=Path, default=None)
    _add_store_arg(parser)
    _add_policy_arg(parser)
    parser.add_argument("--modules-dir", type=Path, default=None, help="Installed ABI v1 modules directory")
    parser.add_argument("--module-id", default=DEFAULT_PROBE_MODULE_ID)
    parser.add_argument("--dylib-module-id", default=DEFAULT_DYLIB_MODULE_ID)
    parser.add_argument("--module-path", type=Path, default=None)
    parser.add_argument("--dylib-path", type=Path, default=None)
    parser.add_argument("--space-observer", type=Path, default=None)
    parser.add_argument("--target", default=DOCK_BUNDLE_ID, dest="target_bundle_id")
    parser.add_argument("--interval", type=float, default=0.5)

def _parse_bool_flag(text):
    low = str(text).strip().lower()
    if low in ("true", "1", "yes", "on"):
        return True
    if low in ("false", "0", "no", "off"):
        return False
    raise ValidationError(f"Expected boolean true/false, got {text!r}")


def build_parser():
    parser = argparse.ArgumentParser(prog="ew-framework", description="ExtensionWorkbench two-gate admission & runtime framework")
    sub = parser.add_subparsers(dest="command", required=True)

    p_en = sub.add_parser("env-enable", help="Gate 1: explicitly enable owner environment opt-in")
    _add_store_arg(p_en)
    p_en.add_argument("--note", default=None)

    p_dis = sub.add_parser("env-disable", help="Gate 1: disable owner environment opt-in")
    _add_store_arg(p_dis)
    p_dis.add_argument("--note", default=None)

    p_app = sub.add_parser("module-approve", help="Gate 2: approve module code SHA-256 for one explicit target bundle ID")
    _add_store_arg(p_app)
    p_app.add_argument("--module-id", required=True)
    p_app.add_argument("--target", required=True, dest="target_bundle_id")
    p_app.add_argument("--sha256", default=None, dest="code_sha256")
    p_app.add_argument("--module-path", type=Path, default=None)
    p_app.add_argument("--kind", choices=ALLOWED_MODULE_KINDS, default="identity_probe")
    p_app.add_argument("--note", default=None)

    p_rev = sub.add_parser("module-revoke", help="Gate 2: revoke module approval")
    _add_store_arg(p_rev)
    p_rev.add_argument("--module-id", required=True)
    p_rev.add_argument("--target", default=None, dest="target_bundle_id")
    p_rev.add_argument("--all-targets", action="store_true")
    p_rev.add_argument("--note", default=None)

    p_st = sub.add_parser("status", help="Show current two-gate admission store state")
    _add_store_arg(p_st)

    p_ev = sub.add_parser("evaluate", help="Evaluate Gate 1 and Gate 2 without attaching or loading")
    _add_store_arg(p_ev)
    p_ev.add_argument("--module-id", required=True)
    p_ev.add_argument("--target", required=True, dest="target_bundle_id")
    p_ev.add_argument("--sha256", default=None, dest="code_sha256")
    p_ev.add_argument("--module-path", type=Path, default=None)

    p_pshow = sub.add_parser("policy-show", help="Show current Zero-Slot filtering policy and protected exclusions")
    _add_policy_arg(p_pshow)

    p_pset = sub.add_parser("policy-set", help="Update Zero-Slot filtering policy atomically")
    _add_policy_arg(p_pset)
    p_pset.add_argument("--mode", choices=ALLOWED_POLICY_MODES, default=None)
    p_pset.add_argument("--protect-defaults", default=None, help="true or false")
    p_pset.add_argument("--hide-debounce-ms", type=int, default=None, help="Asymmetric hide debounce in ms (0..5000)")
    p_pset.add_argument("--add-exclude", action="append", default=[])
    p_pset.add_argument("--remove-exclude", action="append", default=[])
    p_pset.add_argument("--add-include", action="append", default=[])
    p_pset.add_argument("--remove-include", action="append", default=[])
    p_pset.add_argument("--reset", action="store_true")

    p_run = sub.add_parser("run", help="Run a two-gate admitted probe/module against a live resolved host")
    _add_store_arg(p_run)
    p_run.add_argument("--repo-root", type=Path, default=None)
    p_run.add_argument("--module-id", required=True)
    p_run.add_argument("--target", required=True, dest="target_bundle_id")
    p_run.add_argument("--module-path", type=Path, required=True)
    p_run.add_argument("--kind", choices=ALLOWED_MODULE_KINDS, default="identity_probe")
    p_run.add_argument("--dylib-module-id", default="")
    p_run.add_argument("--dylib-path", type=Path, default=None)
    p_run.add_argument("--timeout", type=float, default=25.0)
    p_run.add_argument("--output-dir", type=Path, default=None)
    p_run.add_argument("--dzs-mode", choices=("verify-5-states", "verify-complex-nondisruptive", "verify-spaces-fullscreen", "verify-everyday-edges", "verify-soak", "apply-once"), default="verify-5-states")
    p_run.add_argument("--policy-mode", choices=("scoped", "all-non-pinned", "all_non_pinned"), default=None)
    p_run.add_argument("--hide-debounce-ms", type=float, default=None, help="Asymmetric hide debounce in ms (0..5000) for dock_zero_slot")
    p_run.add_argument("--soak-seconds", type=float, default=None, help="Soak duration in seconds (5..600) for --dzs-mode verify-soak")
    p_run.add_argument("--mc-controls", type=Path, default=None)
    p_run.add_argument("--dzs-target-app", default="com.extensionworkbench.ZeroSlotFixture")
    p_run.add_argument("--space-observer", type=Path, default=None)
    p_run.add_argument("--fixture-ctl", type=Path, default=None)
    p_run.add_argument("--tile-inspector", type=Path, default=None)

    p_rec = sub.add_parser("reconcile-once", help="Run one fail-closed reconciliation cycle and cleanly release any session")
    _add_daemon_common_args(p_rec)

    p_watch = sub.add_parser("watch", help="Run resident fail-closed host restart & re-admission watch daemon")
    _add_daemon_common_args(p_watch)
    p_watch.add_argument("--interval", type=float, default=0.25)
    p_watch.add_argument("--max-cycles", type=int, default=None)
    p_watch.add_argument("--max-failures", type=int, default=3)
    p_watch.add_argument("--backoff-base", type=float, default=0.5)
    p_watch.add_argument("--backoff-max", type=float, default=10.0)

    p_svc = sub.add_parser("service", help="Manage user-level LaunchAgent (no sudo)")
    svc_sub = p_svc.add_subparsers(dest="service_command", required=True)
    for name in ("install", "start", "stop", "status", "rollback", "uninstall"):
        sp = svc_sub.add_parser(name)
        _add_service_common_args(sp)
        if name == "start":
            sp.add_argument("--wait-ready", type=float, default=8.0)
            sp.add_argument("--auto-install", action="store_true")
        elif name == "stop":
            sp.add_argument("--wait-stop", type=float, default=10.0)
        elif name == "rollback":
            sp.add_argument("--wait-stop", type=float, default=10.0)
            sp.add_argument("--skip-dock-health", action="store_true")
        elif name == "uninstall":
            sp.add_argument("--wait-stop", type=float, default=10.0)
            sp.add_argument("--purge-state", action="store_true")
    return parser


def _build_daemon(args, store):
    repo_root = args.repo_root or default_repo_root()
    opts = {}
    if getattr(args, "space_observer", None):
        opts["space_observer"] = str(args.space_observer)
    if getattr(args, "policy_file", None):
        opts["policy_path"] = str(args.policy_file)
    spec = ProbeSpec(
        module_id=args.module_id, kind=args.kind, module_path=args.module_path,
        target_bundle_id=args.target_bundle_id, dylib_module_id=args.dylib_module_id,
        dylib_path=args.dylib_path, options=opts,
    )
    policy_store = ZeroSlotPolicyStore(args.policy_file) if (args.kind == "dock_zero_slot" or getattr(args, "policy_file", None)) else None
    resolver = ExecutablePathHostResolver(args.executable_path) if args.executable_path else PreflightBundleHostResolver(repo_root)
    backend = FridaPersistentBackend(repo_root, policy_store=policy_store)
    modules_dir = getattr(args, "modules_dir", None)
    is_watch = getattr(args, "command", None) == "watch"
    if modules_dir is None and is_watch:
        modules_dir = default_modules_dir()
    return ReconcileDaemon(
        store=store, spec=spec, resolver=resolver, backend=backend, policy_store=policy_store,
        max_consecutive_failures=getattr(args, "max_failures", 3),
        backoff_base=getattr(args, "backoff_base", 0.5),
        backoff_max=getattr(args, "backoff_max", 10.0),
        events_path=args.events_log, status_path=args.status_file,
        modules_dir=modules_dir, repo_root=repo_root,
        probe_interval=2.0 if is_watch else 0.0,
    )

def _build_service_manager(args):
    cfg = ServiceConfig(
        label=args.label, repo_root=args.repo_root, python_executable=args.python_executable,
        launch_agents_dir=args.launch_agents_dir, log_dir=args.log_dir, state_dir=args.state_dir,
        store_path=args.store, policy_path=args.policy_file,
        modules_dir=getattr(args, "modules_dir", None),
        module_id=args.module_id, dylib_module_id=args.dylib_module_id,
        module_path=args.module_path, dylib_path=args.dylib_path,
        space_observer_path=args.space_observer, target_bundle_id=args.target_bundle_id,
        interval=args.interval,
    )
    return LaunchAgentManager(cfg)

def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "ewctl":
        return run_ewctl(raw_argv[1:])
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    store = AdmissionStore(getattr(args, "store", None))
    try:
        if args.command == "env-enable":
            _emit(store.env_enable(note=args.note))
            return 0
        if args.command == "env-disable":
            _emit(store.env_disable(note=args.note))
            return 0
        if args.command == "module-approve":
            rec = store.approve_module(
                module_id=args.module_id, target_bundle_id=args.target_bundle_id,
                code_sha256=args.code_sha256, module_path=args.module_path,
                module_kind=args.kind, note=args.note,
            )
            _emit(rec)
            return 0
        if args.command == "module-revoke":
            res = store.revoke_module(
                module_id=args.module_id, target_bundle_id=args.target_bundle_id,
                all_targets=args.all_targets, note=args.note,
            )
            _emit(res)
            return 0 if res["revokedCount"] > 0 else 1
        if args.command == "status":
            st = store.status()
            _emit(st)
            return 4 if st["corrupt"] else 0
        if args.command == "evaluate":
            dec = store.evaluate(
                module_id=args.module_id, target_bundle_id=args.target_bundle_id,
                code_sha256=args.code_sha256, module_path=args.module_path,
            )
            _emit(dec.to_dict())
            if dec.store_corrupt:
                return 4
            return 0 if dec.allowed else 3
        if args.command == "policy-show":
            st = ZeroSlotPolicyStore(args.policy_file).status()
            _emit(st)
            return 4 if st["corrupt"] else 0
        if args.command == "policy-set":
            pstore = ZeroSlotPolicyStore(args.policy_file)
            prot = _parse_bool_flag(args.protect_defaults) if args.protect_defaults is not None else None
            st = pstore.update(
                mode=args.mode, protect_defaults=prot,
                hide_debounce_ms=args.hide_debounce_ms,
                add_exclude=args.add_exclude, remove_exclude=args.remove_exclude,
                add_include=args.add_include, remove_include=args.remove_include,
                reset=args.reset,
            )
            _emit(st)
            return 0
        if args.command == "run":
            engine = FrameworkEngine(store=store, repo_root=args.repo_root or default_repo_root())
            opts = {}
            if args.kind == "dock_zero_slot":
                opts = {
                    "dzs_mode": args.dzs_mode,
                    "fixture_bundle_id": args.dzs_target_app,
                    "space_observer": str(args.space_observer) if args.space_observer else None,
                    "fixture_ctl": str(args.fixture_ctl) if args.fixture_ctl else None,
                    "tile_inspector": str(args.tile_inspector) if args.tile_inspector else None,
                    "mc_controls": str(args.mc_controls) if args.mc_controls else None,
                    "policy_mode": args.policy_mode,
                    "hide_debounce_ms": args.hide_debounce_ms,
                    "soak_seconds": args.soak_seconds,
                }
            spec = ProbeSpec(
                module_id=args.module_id, kind=args.kind, module_path=args.module_path,
                target_bundle_id=args.target_bundle_id, dylib_module_id=args.dylib_module_id,
                dylib_path=args.dylib_path, options=opts,
            )
            evidence = engine.execute(spec=spec, timeout=args.timeout, output_dir=args.output_dir)
            _emit(evidence)
            return 0 if evidence.get("completed") else 1
        if args.command == "reconcile-once":
            daemon = _build_daemon(args, store)
            cycle_res = daemon.reconcile_once()
            shutdown_res = daemon.shutdown(reason="reconcile_once_complete")
            payload = {"cycle": cycle_res, "shutdown": shutdown_res}
            _emit(payload)
            dec = cycle_res.get("decision") or {}
            if dec.get("storeCorrupt"):
                return 4
            if not cycle_res.get("admitted"):
                return 3
            return 0 if cycle_res.get("action") in ("loaded", "reloaded", "already_loaded", "host_absent") else 1
        if args.command == "watch":
            daemon = _build_daemon(args, store)
            summary = daemon.watch(interval=args.interval, max_cycles=args.max_cycles, install_signals=True)
            _emit(summary)
            return 0
        if args.command == "service":
            mgr = _build_service_manager(args)
            scmd = args.service_command
            if scmd == "install":
                res = mgr.install()
                _emit(res)
                return 0 if res["installed"] else 1
            if scmd == "start":
                res = mgr.start(wait_ready=args.wait_ready, auto_install=args.auto_install)
                _emit(res)
                return int(res.get("exitCode", 1))
            if scmd == "status":
                res = mgr.status()
                _emit(res)
                return 0
            if scmd == "stop":
                res = mgr.stop(wait_stop=args.wait_stop)
                _emit(res)
                return int(res.get("exitCode", 1))
            if scmd == "rollback":
                res = mgr.rollback(wait_stop=args.wait_stop, check_dock_health=not args.skip_dock_health)
                _emit(res)
                return int(res.get("exitCode", 1))
            if scmd == "uninstall":
                res = mgr.uninstall(purge_state=args.purge_state, wait_stop=args.wait_stop)
                _emit(res)
                return int(res.get("exitCode", 1))
    except ValidationError as exc:
        sys.stderr.write(f"ew-framework validation error: {exc}" + chr(10))
        return 2
    except (StoreCorruptionError, PolicyCorruptionError) as exc:
        sys.stderr.write(f"ew-framework store corruption: {exc}" + chr(10))
        return 4
    except (FileNotFoundError, ValueError) as exc:
        sys.stderr.write(f"ew-framework error: {exc}" + chr(10))
        return 2
    return 2


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
