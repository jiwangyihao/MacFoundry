"""One-shot owner-approved diagnostic for the live, original Apple Dock.

Not a production loader: no arbitrary PID/module, hooks, persistence, privilege
escalation, or security-policy writes. The parent never imports Frida; its
independent deadline remains effective if the instrumentation worker blocks.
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
import subprocess
import sys
import tempfile
import time
from frida_cache import inspect_extracted_cache, record_inherited_cache, short_frida_cache

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "build/frida-verification"
PROBE = Path(__file__).with_name("IdentityProbe.js")
DOCK = "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock"
IDENTITY_KEYS = ("pid", "uid", "startSeconds", "startMicroseconds", "cdhash", "bundleVersion", "executablePath")
COUNTERS = ("attachAttempts", "scriptLoadAttempts", "receiptCalls", "scriptUnloadAttempts", "detachAttempts")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(arguments, directory, label, timeout=8):
    """Preserve raw stdout/stderr even when the queried program returns nonzero."""
    try:
        result = subprocess.run([str(arg) for arg in arguments], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        for suffix, value in (("stdout", error.stdout), ("stderr", error.stderr)):
            (directory / (label + "." + suffix)).write_text(
                value.decode(errors="replace") if isinstance(value, bytes) else value or "")
        raise
    (directory / (label + ".stdout")).write_text(result.stdout)
    (directory / (label + ".stderr")).write_text(result.stderr)
    return result


def preflight(directory, label):
    result = command([ROOT / "build/ew-preflight"], directory, label)
    report = json.loads(result.stdout)
    require(result.returncode == 0 and not report["errors"], f"{label}: incomplete host observation: {report.get('errors')}")
    host = report["host"]
    require(host.get("originalSystemDockVerified") is True and host.get("identityStableDuringObservation") is True
            and host.get("appleAnchorSatisfied") is True and host.get("executablePath") == DOCK
            and host.get("uid") == os.getuid() and bool(host.get("cdhash")), "Not the stable Apple-signed Dock of this user")
    return report


def same_host(before, after):
    return all(before["host"][key] == after["host"][key] for key in IDENTITY_KEYS)


def environment_enabled(report):
    sip = report["observations"]["sip"]
    if sip["exitStatus"] != 0:
        return False
    if sip["state"] == "disabled":
        return True
    # Custom is not generally permissive: require one unambiguous debugging line.
    lines = [line.strip() for line in sip["output"].splitlines()
             if line.strip().startswith("Debugging Restrictions:")]
    return sip["state"] == "custom" and lines == ["Debugging Restrictions: disabled"]


def same_policy(before, after):
    return before["system"] == after["system"] and all(
        before["observations"][key] == after["observations"][key]
        for key in ("sip", "authenticatedRoot"))


def verify_receipt(receipt, host, challenge):
    expected = {"protocolVersion": 1, "challenge": challenge, "nativePid": host["pid"],
                "runtimePid": host["pid"], "nativeUid": host["uid"], "executable": DOCK, "platform": "darwin"}
    for key, value in expected.items():
        require(receipt.get(key) == value, f"In-process receipt mismatch: {key}")
    require(receipt.get("architecture") == "arm64", "Expected an arm64/arm64e Darwin process")


def health(directory, report, label):
    result = command([OUT / "DockHealthProbe", report["host"]["pid"]], directory, label, timeout=4)
    require(result.returncode == 0, f"{label}: Dock health observation unavailable")
    return json.loads(result.stdout)


def restart_needed(before, after, observed_health, attach_attempts):
    # Never restart a replacement process, an untouched Dock, or a target whose
    # health cannot be established because AX permission was lost.
    return (attach_attempts > 0 and same_host(before, after)
            and observed_health.get("axTrusted") is True
            and observed_health.get("axError") == -25204)


def interrupted(signum, frame):
    raise KeyboardInterrupt(f"signal {signum}")


def worker(connection, before, source, challenge, directory, cache):
    directory = Path(directory)
    log = (directory / "worker.log").open("a", buffering=1)
    os.dup2(log.fileno(), 1)
    os.dup2(log.fileno(), 2)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    state = {"stage": "backend-import", "completed": False, "cleanupErrors": [],
             **{name: 0 for name in COUNTERS}}
    session = script = None
    unloaded = False

    def emit(kind="state"):
        connection.send({"kind": kind, "state": state})

    def stage(name, counter=None):
        state["stage"] = name
        if counter:
            state[counter] += 1
        emit()

    try:
        # Configure GLib's cache before importing Frida. Long bridge cache paths
        # overflow this pinned backend's 256-byte native dylib-path storage.
        os.environ["XDG_CACHE_HOME"] = cache
        state["runtimeCache"] = cache
        import frida
        require(frida.__version__ == "17.27.5", "Expected pinned Frida 17.27.5")
        state["backendVersion"] = frida.__version__
        state["immediatelyBeforeAttach"] = preflight(directory, "immediately-before-attach")
        require(same_host(before, state["immediatelyBeforeAttach"]) and same_policy(before, state["immediatelyBeforeAttach"]),
                "Host identity or security policy changed before attach")
        stage("attach", "attachAttempts")
        session = frida.get_local_device().attach(before["host"]["pid"])
        extracted = inspect_extracted_cache(cache)
        state["extractedCache"] = extracted
        emit()
        stage("create-script")
        script = session.create_script(source, name="ew-dock-identity", runtime="qjs")
        messages = []
        script.on("message", lambda message, data: messages.append(message))
        stage("script-load", "scriptLoadAttempts")
        script.load()
        post_load = inspect_extracted_cache(cache)
        if post_load["extractedDylibPath"] or not extracted["extractedDylibPath"]:
            state["extractedCache"] = post_load
            emit()
        stage("receipt", "receiptCalls")
        receipt = script.exports_sync.identity(challenge)
        state["receipt"] = receipt
        verify_receipt(receipt, before["host"], challenge)
        state["receiptVerified"] = True
        state["scriptMessages"] = messages
        stage("script-unload", "scriptUnloadAttempts")
        script.unload()
        unloaded = True
        stage("post-unload-rpc")
        try:
            script.exports_sync.identity(challenge)
        except frida.InvalidOperationError as error:
            state["postUnloadRPC"] = {"rejected": True, "error": str(error)}
        else:
            raise RuntimeError("RPC remained callable after script unload")
        stage("detach", "detachAttempts")
        session.detach()
        require(session.is_detached, "Session did not detach")
        state["sessionDetached"] = True
        session = None
        state["completed"] = True
    except (Exception, KeyboardInterrupt) as error:
        state["failure"] = {"stage": state["stage"], "type": type(error).__name__, "message": str(error)}
    finally:
        # This cleanup may itself block; the independent parent bounds it.
        if script is not None and not unloaded:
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


def supervise(process, connection, seconds, on_event):
    """Blocking IPC + process sentinel, no timer left to fire after return."""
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
                    on_event(connection.recv())
                except EOFError:
                    pipe_open = False
            if process.sentinel in ready:
                # The worker flushes its result before exiting. Drain pending IPC.
                while pipe_open and connection.poll():
                    try:
                        on_event(connection.recv())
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
                on_event(connection.recv())
            except EOFError:
                pipe_open = False
        connection.close()
    return {"failure": failure, "workerExitCode": process.exitcode,
            "workerReaped": process.exitcode is not None, "workerStopActions": actions}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-opt-in", action="store_true", help="Owner explicitly enables this one diagnostic")
    parser.add_argument("--approve-probe-sha256", help="Approve this exact fixed IdentityProbe.js, for com.apple.dock only")
    parser.add_argument("--timeout", type=float, default=25, help="Worker deadline in seconds, 0 < value <= 60")
    parser.add_argument("--output-dir", type=Path, default=OUT, help="Directory for timestamped evidence folders")
    args = parser.parse_args()
    if not 0 < args.timeout <= 60:
        parser.error("timeout must be between 0 (exclusive) and 60 seconds")
    signal.signal(signal.SIGTERM, interrupted)
    output_dir = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = Path(tempfile.mkdtemp(prefix=f"dock-identity-{stamp}-", dir=output_dir))
    source = PROBE.read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    evidence = {"schemaVersion": 1, "kind": "owner-approved-dock-identity-diagnostic",
                "completed": False, "probeSHA256": digest, "challenge": secrets.token_hex(32),
                "ownerOptIn": args.owner_opt_in, "probeApproved": args.approve_probe_sha256 == digest,
                "target": "com.apple.dock", "stage": "diagnostic-approval",
                "cache": record_inherited_cache(),
                "worker": {name: 0 for name in COUNTERS},
                "recovery": {"attempted": False}, "productionAdmissionAssessed": False}
    evidence["identityEvidenceSources"] = {
        "inProcess": ["challenge", "nativePid", "runtimePid", "nativeUid", "executable", "architecture", "platform"],
        "externalLiveObservation": ["processStart", "cdhash", "bundleVersion", "appleAnchor", "systemVersion", "systemBuild"]}
    before = None
    try:
        require(args.owner_opt_in, "Owner opt-in is required for this diagnostic")
        require(args.approve_probe_sha256 == digest, "Exact fixed probe approval is required")
        evidence["stage"] = "preflight"
        before = evidence["before"] = preflight(directory, "before")
        require(environment_enabled(before), "Debugging environment is not explicitly enabled or is unknown")
        boot = command(["/usr/sbin/sysctl", "-n", "kern.bootargs"], directory, "bootargs-before")
        require(boot.returncode == 0, "Cannot read effective boot arguments")
        evidence["bootargsBefore"] = boot.stdout.strip()
        evidence["stage"] = "health-before"
        baseline_health = evidence["healthBefore"] = health(directory, before, "health-before")
        require(baseline_health["responsive"] is True, "Dock must be responsive and observable before this test")
        evidence["stage"] = "task-port-query"
        query = command([OUT / "TaskPortProbe", before["host"]["pid"]], directory, "task-port-query")
        result = evidence["taskPortQuery"] = json.loads(query.stdout)
        require(query.returncode == 0 and result.get("taskPortAcquired") is True
                and result.get("machResult") == 0 and result.get("portReleaseResult") == 0
                and result.get("sameDockProcessAfterQuery") is True, "Dock task port was not acquired and released cleanly")
        evidence["stage"] = "worker"
        context = mp.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        with short_frida_cache() as cache_info, (directory / "events.jsonl").open("a", buffering=1) as events:
            evidence["cache"] = cache_info
            process = context.Process(
                target=worker,
                args=(child, before, source.decode(), evidence["challenge"], str(directory), cache_info["shortRuntimeCache"]),
            )

            def record(event):
                events.write(json.dumps(event) + "\n")
                evidence["worker"] = event["state"]
                if event["state"].get("extractedCache") is not None:
                    cache_info["extracted"] = event["state"]["extractedCache"]
            process.start()
            child.close()
            evidence["supervision"] = supervise(process, parent, args.timeout, record)
            process.close()
        state = evidence["worker"]
        require(cache_info.get("runtimeCacheRemoved") is True, "Short runtime cache directory was not removed")
        require(not evidence["supervision"]["failure"] and evidence["supervision"]["workerExitCode"] == 0
                and state.get("completed") is True, f"Instrumentation did not complete: {state.get('failure') or evidence['supervision']}")
    except (Exception, KeyboardInterrupt) as error:
        evidence["failure"] = {"stage": evidence["stage"], "type": type(error).__name__, "message": str(error)}
    finally:
        if before is not None:
            try:
                evidence["after"] = after = preflight(directory, "after")
                evidence["sameDockProcessThroughout"] = same_host(before, after)
                evidence["securityPolicyUnchanged"] = same_policy(before, after)
                boot = command(["/usr/sbin/sysctl", "-n", "kern.bootargs"], directory, "bootargs-after")
                evidence["bootargsAfter"] = boot.stdout.strip()
                evidence["bootargsUnchanged"] = boot.returncode == 0 and boot.stdout.strip() == evidence.get("bootargsBefore")
                evidence["healthAfter"] = health(directory, after, "health-after")
                # An already-restarted Dock is a FAIL, not grounds to kill its replacement.
                if restart_needed(before, after, evidence["healthAfter"], evidence["worker"]["attachAttempts"]):
                    evidence["recovery"] = {"attempted": True, "reason": "Original Dock no longer responds to bounded AX query"}
                    # Recheck lifetime immediately before signaling only this PID.
                    require(same_host(before, preflight(directory, "before-recovery")), "Dock changed before recovery; do not signal replacement")
                    restore = command(["/bin/kill", "-TERM", str(before["host"]["pid"])], directory, "emergency-dock-recovery", timeout=4)
                    evidence["recovery"]["exitCode"] = restore.returncode
                    evidence["recovery"]["after"] = preflight(directory, "after-recovery")
                elif evidence["worker"]["attachAttempts"] > 0 and evidence["healthAfter"]["responsive"] is not True:
                    evidence["recovery"]["reason"] = "Health unknown; do not kill a possibly healthy Dock"
                if "failure" not in evidence:
                    require(evidence["sameDockProcessThroughout"], "Dock exited or restarted during the diagnostic")
                    require(evidence["securityPolicyUnchanged"] and evidence["bootargsUnchanged"], "Security state changed during the diagnostic")
                    require(evidence["healthAfter"]["responsive"] is True and not evidence["recovery"]["attempted"], "Dock was not healthy after detach")
                    evidence["completed"] = True
            except (Exception, KeyboardInterrupt) as error:
                evidence["finalObservationError"] = {"type": type(error).__name__, "message": str(error)}
                evidence["completed"] = False
                # If instrumentation killed the original and no replacement is
                # registered, request only the system Dock to launch in background.
                # A naturally restarted Dock is recorded above and never killed.
                if evidence["worker"]["attachAttempts"] > 0 and "after" not in evidence:
                    try:
                        discovery = json.loads((directory / "after.stdout").read_text())
                        if discovery.get("host", {}).get("matchingProcesses") == 0:
                            evidence["recovery"] = {"attempted": True, "reason": "Dock absent after instrumentation", "action": "background-launch-system-Dock"}
                            restored = command(["/usr/bin/open", "-g", "/System/Library/CoreServices/Dock.app"], directory, "emergency-dock-launch", timeout=4)
                            evidence["recovery"]["exitCode"] = restored.returncode
                            evidence["recovery"]["after"] = preflight(directory, "after-recovery")
                    except (Exception, KeyboardInterrupt) as recovery_error:
                        evidence["recovery"]["error"] = {"type": type(recovery_error).__name__, "message": str(recovery_error)}
        destination = directory / "evidence.json"
        destination.write_text(json.dumps(evidence, indent=2) + "\n")
        print(json.dumps({"evidenceFile": str(destination), **evidence}, indent=2), flush=True)
    return 0 if evidence["completed"] else 1


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
