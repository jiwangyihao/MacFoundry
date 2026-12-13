"""Command-line interface for ExtensionWorkbench two-gate runtime framework."""
import argparse
import json
import multiprocessing as mp
from pathlib import Path
import sys

from .admission import ALLOWED_MODULE_KINDS, AdmissionStore, StoreCorruptionError, ValidationError
from .daemon import ExecutablePathHostResolver, FridaPersistentBackend, PreflightBundleHostResolver, ReconcileDaemon
from .engine import FrameworkEngine, default_repo_root
from .probes import ProbeSpec


def _emit(payload):
    print(json.dumps(payload, indent=2, sort_keys=True), flush=True)


def _add_store_arg(parser):
    parser.add_argument("--store", type=Path, default=None, help="Path to admission JSON store")


def _add_daemon_common_args(parser):
    _add_store_arg(parser)
    parser.add_argument("--repo-root", type=Path, default=None)
    parser.add_argument("--module-id", required=True)
    parser.add_argument("--target", required=True, dest="target_bundle_id")
    parser.add_argument("--module-path", type=Path, required=True)
    parser.add_argument("--kind", choices=ALLOWED_MODULE_KINDS, default="identity_probe")
    parser.add_argument("--dylib-module-id", default="")
    parser.add_argument("--dylib-path", type=Path, default=None)
    parser.add_argument("--executable-path", type=Path, default=None, help="Resolve standalone Mach-O host by exact executable path instead of GUI bundle")
    parser.add_argument("--events-log", type=Path, default=None)
    parser.add_argument("--status-file", type=Path, default=None)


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
    p_run.add_argument("--dzs-mode", choices=("verify-5-states", "apply-once"), default="verify-5-states")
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
    return parser


def _build_daemon(args, store):
    repo_root = args.repo_root or default_repo_root()
    spec = ProbeSpec(
        module_id=args.module_id, kind=args.kind, module_path=args.module_path,
        target_bundle_id=args.target_bundle_id, dylib_module_id=args.dylib_module_id,
        dylib_path=args.dylib_path,
    )
    resolver = ExecutablePathHostResolver(args.executable_path) if args.executable_path else PreflightBundleHostResolver(repo_root)
    backend = FridaPersistentBackend(repo_root)
    return ReconcileDaemon(
        store=store, spec=spec, resolver=resolver, backend=backend,
        max_consecutive_failures=getattr(args, "max_failures", 3),
        backoff_base=getattr(args, "backoff_base", 0.5),
        backoff_max=getattr(args, "backoff_max", 10.0),
        events_path=args.events_log, status_path=args.status_file,
    )


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    store = AdmissionStore(args.store)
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
    except ValidationError as exc:
        sys.stderr.write(f"ew-framework validation error: {exc}" + chr(10))
        return 2
    except StoreCorruptionError as exc:
        sys.stderr.write(f"ew-framework store corruption: {exc}" + chr(10))
        return 4
    except (FileNotFoundError, ValueError) as exc:
        sys.stderr.write(f"ew-framework error: {exc}" + chr(10))
        return 2
    return 2


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
