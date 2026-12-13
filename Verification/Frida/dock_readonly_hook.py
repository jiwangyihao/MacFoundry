"""One-shot owner-approved read-only hook verification on the live Apple Dock.

Reuses frida_cache.py, ew-preflight, TaskPortProbe, DockHealthProbe, and
dock_identity.py's identity/policy/recovery helpers. The parent never imports
Frida; it supervises the spawned worker with an independent monotonic deadline
and triggers read-only DockHealthProbe while the hook is active.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing as mp
from multiprocessing.connection import wait
import os
from pathlib import Path
import secrets
import signal
import tempfile
import time

import dock_identity as base
from frida_cache import inspect_extracted_cache, record_inherited_cache, short_frida_cache

PROBE = Path(__file__).with_name("ReadOnlyHookProbe.js")
COUNTERS = ("attachAttempts", "scriptLoadAttempts", "identityCalls",
            "statusCalls", "uninstallCalls", "scriptUnloadAttempts", "detachAttempts")


def list_diagnostic_ips():
    found = set()
    for root in (Path.home() / "Library/Logs/DiagnosticReports", Path("/Library/Logs/DiagnosticReports")):
        if not root.exists():
            continue
        for entry in root.iterdir():
            name = entry.name
            if name.endswith(".ips") and ("Dock" in name or "frida" in name.lower()):
                found.add(str(entry))
    return sorted(found)


def verify_hook_identity(receipt, host, challenge):
    base.verify_receipt(receipt, host, challenge)
    base.require(receipt.get("hookInstalled") is True, "Read-only hook was not reported installed")
    base.require(receipt.get("readOnly") is True and receipt.get("mutatedArgsOrReturn") is False,
                 "Hook identity did not confirm read-only zero-mutation contract")
    base.require(bool(receipt.get("targetSymbol")) and bool(receipt.get("targetAddress")),
                 "Hook identity did not report target symbol and address")


def evaluate_hook_delta(before_status, after_status):
    for label, status in (("before", before_status), ("after", after_status)):
        base.require(isinstance(status, dict), f"Missing {label} hook status")
        base.require(status.get("protocolVersion") == 1, f"Unexpected {label} hook status protocol version")
        base.require(status.get("readOnly") is True and status.get("mutatedArgsOrReturn") is False,
                     f"{label} hook status did not confirm zero mutation")
        base.require(status.get("hookInstalled") is True and status.get("hookActive") is True,
                     f"{label} hook status was not active")
    base.require(before_status.get("targetSymbol") == after_status.get("targetSymbol")
                 and before_status.get("targetModule") == after_status.get("targetModule"),
                 "Hook target changed between before and after status")
    hits_before = before_status.get("totalHits")
    hits_after = after_status.get("totalHits")
    base.require(type(hits_before) is int and type(hits_after) is int and hits_before >= 0 and hits_after >= 0,
                 "Hook hit counters must be non-negative integers")
    delta = hits_after - hits_before
    base.require(delta >= 1, f"Read-only hook received zero hits during deterministic trigger (delta={delta})")
    return {
        "targetModule": after_status["targetModule"],
        "targetSymbol": after_status["targetSymbol"],
        "targetAddress": after_status.get("targetAddress"),
        "hitsBefore": hits_before,
        "hitsAfter": hits_after,
        "deltaHits": delta,
        "readOnly": True,
        "mutatedArgsOrReturn": False,
    }


def verify_uninstall_result(uninstall_result, after_status):
    base.require(isinstance(uninstall_result, dict), "Missing uninstallHooks result")
    base.require(uninstall_result.get("protocolVersion") == 1, "Unexpected uninstall protocol version")
    base.require(uninstall_result.get("uninstalled") is True and uninstall_result.get("detached") is True
                 and uninstall_result.get("hookInstalled") is False and uninstall_result.get("hookActive") is False,
                 f"Hooks did not cleanly detach: {uninstall_result}")
    base.require(uninstall_result.get("readOnly") is True and uninstall_result.get("mutatedArgsOrReturn") is False,
                 "Uninstall result did not confirm zero mutation")
    if isinstance(after_status, dict) and type(after_status.get("totalHits")) is int:
        base.require(type(uninstall_result.get("totalHits")) is int
                     and uninstall_result["totalHits"] >= after_status["totalHits"],
                     "Uninstall hit counter regressed")


def verify_post_unload_rpc(post_unload):
    base.require(isinstance(post_unload, dict) and post_unload.get("rejected") is True,
                 f"Post-unload RPC was not rejected: {post_unload}")


def worker(connection, before, source, challenge, directory, cache, trigger_wait_seconds):
    directory = Path(directory)
    log = (directory / "worker.log").open("a", buffering=1)
    os.dup2(log.fileno(), 1)
    os.dup2(log.fileno(), 2)
    signal.signal(signal.SIGTERM, base.interrupted)
    signal.signal(signal.SIGINT, base.interrupted)
    state = {"stage": "backend-import", "completed": False, "cleanupErrors": [],
             **{name: 0 for name in COUNTERS}}
    session = script = None
    hooks_uninstalled = False
    script_unloaded = False

    def emit(kind="state"):
        connection.send({"kind": kind, "state": state})

    def stage(name, counter=None):
        state["stage"] = name
        if counter:
            state[counter] += 1
        emit()

    try:
        os.environ["XDG_CACHE_HOME"] = cache
        state["runtimeCache"] = cache
        import frida
        base.require(frida.__version__ == "17.27.5", "Expected pinned Frida 17.27.5")
        state["backendVersion"] = frida.__version__
        state["immediatelyBeforeAttach"] = base.preflight(directory, "immediately-before-attach")
        base.require(base.same_host(before, state["immediatelyBeforeAttach"])
                     and base.same_policy(before, state["immediatelyBeforeAttach"]),
                     "Host identity or security policy changed before attach")
        stage("attach", "attachAttempts")
        session = frida.get_local_device().attach(before["host"]["pid"])
        extracted = inspect_extracted_cache(cache)
        state["extractedCache"] = extracted
        emit()
        stage("create-script")
        script = session.create_script(source, name="ew-dock-readonly-hook", runtime="qjs")
        messages = []
        script.on("message", lambda message, data: messages.append(message))
        stage("script-load", "scriptLoadAttempts")
        script.load()
        post_load = inspect_extracted_cache(cache)
        if post_load["extractedDylibPath"] or not extracted["extractedDylibPath"]:
            state["extractedCache"] = post_load
            emit()
        stage("probe-identity", "identityCalls")
        identity = script.exports_sync.probe_identity(challenge)
        state["identityReceipt"] = identity
        verify_hook_identity(identity, before["host"], challenge)
        state["identityVerified"] = True
        stage("hook-status-before", "statusCalls")
        status_before = script.exports_sync.hook_status()
        state["hookStatusBefore"] = status_before
        state["stage"] = "await-parent-trigger"
        emit("ready-for-trigger")
        if not connection.poll(trigger_wait_seconds):
            raise TimeoutError("Parent did not deliver trigger completion before deadline")
        reply = connection.recv()
        base.require(isinstance(reply, dict) and reply.get("cmd") == "after-trigger",
                     f"Unexpected parent trigger command: {reply}")
        stage("hook-status-after", "statusCalls")
        status_after = script.exports_sync.hook_status()
        state["hookStatusAfter"] = status_after
        delta_error = None
        try:
            state["hookDelta"] = evaluate_hook_delta(status_before, status_after)
            state["hookHitVerified"] = True
        except Exception as err:
            state["hookHitVerified"] = False
            delta_error = err
        stage("uninstall-hooks", "uninstallCalls")
        uninstall_res = script.exports_sync.uninstall_hooks()
        state["uninstallResult"] = uninstall_res
        verify_uninstall_result(uninstall_res, status_after)
        hooks_uninstalled = True
        stage("script-unload", "scriptUnloadAttempts")
        script.unload()
        script_unloaded = True
        stage("post-unload-rpc")
        try:
            script.exports_sync.hook_status()
        except frida.InvalidOperationError as error:
            state["postUnloadRPC"] = {"rejected": True, "error": str(error)}
        else:
            state["postUnloadRPC"] = {"rejected": False, "error": None}
        verify_post_unload_rpc(state["postUnloadRPC"])
        state["scriptMessages"] = messages
        stage("detach", "detachAttempts")
        session.detach()
        base.require(session.is_detached, "Session did not detach")
        state["sessionDetached"] = True
        session = None
        if delta_error is not None:
            state["stage"] = "hook-delta-verify"
            raise delta_error
        state["completed"] = True
    except (Exception, KeyboardInterrupt) as error:
        state["failure"] = {"stage": state["stage"], "type": type(error).__name__, "message": str(error)}
    finally:
        if script is not None and not hooks_uninstalled and not script_unloaded:
            try:
                stage("cleanup-uninstall", "uninstallCalls")
                state["cleanupUninstall"] = script.exports_sync.uninstall_hooks()
                hooks_uninstalled = True
            except Exception as error:
                state["cleanupErrors"].append(f"uninstallHooks: {error}")
        if script is not None and not script_unloaded:
            try:
                stage("cleanup-unload", "scriptUnloadAttempts")
                script.unload()
                state["cleanupUnloaded"] = True
            except Exception as error:
                state["cleanupErrors"].append(f"unload: {error}")
        if session is not None:
            try:
                stage("cleanup-detach", "detachAttempts")
                session.detach()
                state["sessionDetached"] = bool(session.is_detached)
            except Exception as error:
                state["cleanupErrors"].append(f"detach: {error}")
        if state["cleanupErrors"]:
            state["completed"] = False
        emit("result")
        connection.close()
        log.close()
    raise SystemExit(0 if state["completed"] else 1)


def supervise_duplex(process, connection, seconds, on_event):
    """Monotonic-deadline supervisor supporting one duplex trigger handshake."""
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
        failure = "owner cancelled verification"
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
    return {"failure": failure, "workerExitCode": process.exitcode,
            "workerReaped": process.exitcode is not None, "workerStopActions": actions}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-opt-in", action="store_true", help="Owner explicitly enables this read-only hook diagnostic")
    parser.add_argument("--approve-probe-sha256", help="Approve this exact ReadOnlyHookProbe.js for com.apple.dock only")
    parser.add_argument("--timeout", type=float, default=30, help="Worker deadline in seconds, 0 < value <= 60")
    parser.add_argument("--output-dir", type=Path, default=base.OUT, help="Directory for timestamped evidence folders")
    args = parser.parse_args()
    if not 0 < args.timeout <= 60:
        parser.error("timeout must be between 0 (exclusive) and 60 seconds")
    signal.signal(signal.SIGTERM, base.interrupted)
    output_dir = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = Path(tempfile.mkdtemp(prefix=f"dock-readonly-hook-{stamp}-", dir=output_dir))
    source = PROBE.read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    evidence = {
        "schemaVersion": 1,
        "kind": "owner-approved-dock-readonly-hook-diagnostic",
        "completed": False,
        "probeSHA256": digest,
        "challenge": secrets.token_hex(32),
        "ownerOptIn": args.owner_opt_in,
        "probeApproved": args.approve_probe_sha256 == digest,
        "target": "com.apple.dock",
        "stage": "diagnostic-approval",
        "cache": record_inherited_cache(),
        "worker": {name: 0 for name in COUNTERS},
        "recovery": {"attempted": False},
        "productionAdmissionAssessed": False,
    }
    before = None
    ips_before = None
    try:
        base.require(args.owner_opt_in, "Owner opt-in is required for this diagnostic")
        base.require(args.approve_probe_sha256 == digest, "Exact ReadOnlyHookProbe.js SHA-256 approval is required")
        ips_before = list_diagnostic_ips()
        evidence["ipsBefore"] = ips_before
        evidence["stage"] = "preflight"
        before = evidence["before"] = base.preflight(directory, "before")
        base.require(base.environment_enabled(before), "Debugging environment is not explicitly enabled or is unknown")
        boot = base.command(["/usr/sbin/sysctl", "-n", "kern.bootargs"], directory, "bootargs-before")
        base.require(boot.returncode == 0, "Cannot read effective boot arguments")
        evidence["bootargsBefore"] = boot.stdout.strip()
        evidence["stage"] = "health-before"
        baseline_health = evidence["healthBefore"] = base.health(directory, before, "health-before")
        base.require(baseline_health["responsive"] is True, "Dock must be responsive and observable before this test")
        evidence["stage"] = "task-port-query"
        query = base.command([base.OUT / "TaskPortProbe", before["host"]["pid"]], directory, "task-port-query")
        result = evidence["taskPortQuery"] = json.loads(query.stdout)
        base.require(query.returncode == 0 and result.get("taskPortAcquired") is True
                     and result.get("machResult") == 0 and result.get("portReleaseResult") == 0
                     and result.get("sameDockProcessAfterQuery") is True,
                     "Dock task port was not acquired and released cleanly")
        evidence["stage"] = "worker"
        context = mp.get_context("spawn")
        parent, child = context.Pipe(duplex=True)
        with short_frida_cache() as cache_info, (directory / "events.jsonl").open("a", buffering=1) as events:
            evidence["cache"] = cache_info
            process = context.Process(
                target=worker,
                args=(child, before, source.decode(), evidence["challenge"],
                      str(directory), cache_info["shortRuntimeCache"], max(args.timeout - 5.0, 5.0)),
            )

            def record(event, conn):
                events.write(json.dumps(event) + "\n")
                evidence["worker"] = event["state"]
                if event["state"].get("extractedCache") is not None:
                    cache_info["extracted"] = event["state"]["extractedCache"]
                if event.get("kind") == "ready-for-trigger":
                    trigger_health = base.health(directory, before, "health-trigger")
                    evidence["healthTrigger"] = trigger_health
                    conn.send({"cmd": "after-trigger", "healthTrigger": trigger_health})

            process.start()
            child.close()
            evidence["supervision"] = supervise_duplex(process, parent, args.timeout, record)
            process.close()
        state = evidence["worker"]
        base.require(cache_info.get("runtimeCacheRemoved") is True, "Short runtime cache directory was not removed")
        base.require(evidence.get("healthTrigger", {}).get("responsive") is True,
                     "Read-only DockHealthProbe trigger did not report responsive Dock")
        base.require(not evidence["supervision"]["failure"] and evidence["supervision"]["workerExitCode"] == 0
                     and state.get("completed") is True,
                     f"Read-only hook verification did not complete: {state.get('failure') or evidence['supervision']}")
    except (Exception, KeyboardInterrupt) as error:
        evidence["failure"] = {"stage": evidence["stage"], "type": type(error).__name__, "message": str(error)}
    finally:
        if ips_before is not None:
            ips_after = list_diagnostic_ips()
            evidence["ipsAfter"] = ips_after
            evidence["newIpsReports"] = sorted(set(ips_after) - set(ips_before))
        if before is not None:
            try:
                evidence["after"] = after = base.preflight(directory, "after")
                evidence["sameDockProcessThroughout"] = base.same_host(before, after)
                evidence["securityPolicyUnchanged"] = base.same_policy(before, after)
                boot = base.command(["/usr/sbin/sysctl", "-n", "kern.bootargs"], directory, "bootargs-after")
                evidence["bootargsAfter"] = boot.stdout.strip()
                evidence["bootargsUnchanged"] = boot.returncode == 0 and boot.stdout.strip() == evidence.get("bootargsBefore")
                evidence["healthAfter"] = base.health(directory, after, "health-after")
                if base.restart_needed(before, after, evidence["healthAfter"], evidence["worker"]["attachAttempts"]):
                    evidence["recovery"] = {"attempted": True, "reason": "Original Dock no longer responds to bounded AX query"}
                    base.require(base.same_host(before, base.preflight(directory, "before-recovery")),
                                 "Dock changed before recovery; do not signal replacement")
                    restore = base.command(["/bin/kill", "-TERM", str(before["host"]["pid"])], directory, "emergency-dock-recovery", timeout=4)
                    evidence["recovery"]["exitCode"] = restore.returncode
                    evidence["recovery"]["after"] = base.preflight(directory, "after-recovery")
                elif evidence["worker"]["attachAttempts"] > 0 and evidence["healthAfter"]["responsive"] is not True:
                    evidence["recovery"]["reason"] = "Health unknown; do not kill a possibly healthy Dock"
                if "failure" not in evidence:
                    base.require(evidence["sameDockProcessThroughout"], "Dock exited or restarted during the diagnostic")
                    base.require(evidence["securityPolicyUnchanged"] and evidence["bootargsUnchanged"],
                                 "Security state changed during the diagnostic")
                    base.require(evidence["healthAfter"]["responsive"] is True and not evidence["recovery"]["attempted"],
                                 "Dock was not healthy after detach")
                    base.require(not evidence.get("newIpsReports"),
                                 f"New diagnostic crash reports appeared: {evidence.get('newIpsReports')}")
                    evidence["completed"] = True
            except (Exception, KeyboardInterrupt) as error:
                evidence["finalObservationError"] = {"type": type(error).__name__, "message": str(error)}
                evidence["completed"] = False
                if evidence["worker"]["attachAttempts"] > 0 and "after" not in evidence:
                    try:
                        discovery = json.loads((directory / "after.stdout").read_text())
                        if discovery.get("host", {}).get("matchingProcesses") == 0:
                            evidence["recovery"] = {"attempted": True, "reason": "Dock absent after instrumentation", "action": "background-launch-system-Dock"}
                            restored = base.command(["/usr/bin/open", "-g", "/System/Library/CoreServices/Dock.app"], directory, "emergency-dock-launch", timeout=4)
                            evidence["recovery"]["exitCode"] = restored.returncode
                            evidence["recovery"]["after"] = base.preflight(directory, "after-recovery")
                    except (Exception, KeyboardInterrupt) as recovery_error:
                        evidence["recovery"]["error"] = {"type": type(recovery_error).__name__, "message": str(recovery_error)}
        destination = directory / "evidence.json"
        destination.write_text(json.dumps(evidence, indent=2) + "\n")
        print(json.dumps({"evidenceFile": str(destination), **evidence}, indent=2), flush=True)
    return 0 if evidence["completed"] else 1


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
