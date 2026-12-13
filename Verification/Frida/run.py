"""One-shot verification; only the child created here is attached through Frida.

With --query-dock-task-port, the original Dock is queried for a task port and
the right is immediately released. Dock code is never loaded. This is not the
production admission path or its default-environment exemption.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import signal
import subprocess
import sys
import threading
import time

from frida_cache import inspect_extracted_cache, short_frida_cache

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "build/frida-verification"
FIXTURES = {
    "hardened": OUT / "NonCooperatingHost",
    "executable-memory": OUT / "ExecutableMemoryHost",
}
PREFLIGHT = ROOT / "build/ew-preflight"
SOURCE = Path(__file__).with_name("IdentityProbe.js")


def command_json(arguments):
    result = subprocess.run(arguments, text=True, capture_output=True, timeout=15)
    if result.returncode:
        raise RuntimeError(f"{Path(arguments[0]).name}: status={result.returncode}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def read_reply(process):
    if not select.select([process.stdout], [], [], 5)[0]:
        raise TimeoutError("Fixture did not respond on its existing pipe")
    line = process.stdout.readline()
    if not line:
        raise RuntimeError(f"Fixture exited early: {process.poll()}")
    return json.loads(line)


def heartbeat(process):
    process.stdin.write("ping\n")
    process.stdin.flush()
    reply = read_reply(process)
    if reply["pid"] != process.pid:
        raise RuntimeError("Fixture PID changed")
    return reply


def stop_on_signal(signum, frame):
    raise KeyboardInterrupt(f"Received signal {signum}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", choices=FIXTURES, default="hardened")
    parser.add_argument("--query-dock-task-port", action="store_true")
    args = parser.parse_args()
    fixture = FIXTURES[args.fixture]
    signal.signal(signal.SIGTERM, stop_on_signal)
    source = SOURCE.read_bytes()
    nonce = secrets.token_hex(32)
    evidence = {
        "schemaVersion": 1,
        "startedAtUTC": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "backendVersion": None,
        "fixtureConfiguration": args.fixture,
        "fixtureExecutableSHA256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
        "scriptSHA256": hashlib.sha256(source).hexdigest(),
        "challenge": nonce,
        "fixtureAttachAttempts": 0,
        "fixtureScriptLoadAttempts": 0,
        "dockFridaAttachAttempts": 0,
        "dockScriptLoadAttempts": 0,
        "completed": False,
    }
    process = session = script = None
    script_unloaded = False
    stage = "version-check"
    cleanup_errors = []
    cache_cm = short_frida_cache()
    cache_info = cache_cm.__enter__()
    evidence["cache"] = cache_info
    try:
        import frida
    except BaseException:
        cache_cm.__exit__(*sys.exc_info())
        raise
    evidence["backendVersion"] = frida.__version__
    try:
        if frida.__version__ != "17.27.5":
            raise RuntimeError("Unexpected backend version; expected the pinned 17.27.5")
        stage = "baseline-preflight"
        evidence["before"] = command_json([str(PREFLIGHT)])
        if args.query_dock_task_port:
            stage = "dock-task-port-query-only"
            evidence["dockTaskPortQuery"] = command_json(
                [str(OUT / "TaskPortProbe"), str(evidence["before"]["host"]["pid"])])
        stage = "fixture-start"
        signature = subprocess.run(
            ["/usr/bin/codesign", "--display", "--verbose=4", "--entitlements", "-", str(fixture)],
            capture_output=True, text=True, check=True, timeout=10)
        evidence["fixtureSigning"] = {"details": signature.stderr, "entitlements": signature.stdout}
        process = subprocess.Popen([str(fixture)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, bufsize=1)
        ready = read_reply(process)
        if ready.get("pid") != process.pid or ready.get("ready") is not True:
            raise RuntimeError("Not a valid fixture readiness reply")
        evidence["fixturePID"] = process.pid
        evidence["heartbeatBeforeAttach"] = heartbeat(process)
        cancelled = frida.Cancellable()
        watchdog = threading.Timer(30, cancelled.cancel)
        watchdog.daemon = True
        watchdog.start()
        try:
            with cancelled:
                stage = "fixture-attach"
                evidence["fixtureAttachAttempts"] += 1
                session = frida.get_local_device().attach(process.pid)
                extracted = inspect_extracted_cache(cache_info["shortRuntimeCache"])
                evidence["cache"]["extracted"] = extracted
                stage = "fixture-script-load"
                script = session.create_script(source.decode("utf-8"), name="ew-identity-probe", runtime="qjs")
                messages = []
                script.on("message", lambda message, data: messages.append(message))
                evidence["fixtureScriptLoadAttempts"] += 1
                script.load()
                post_load = inspect_extracted_cache(cache_info["shortRuntimeCache"])
                if post_load["extractedDylibPath"] or not extracted["extractedDylibPath"]:
                    evidence["cache"]["extracted"] = post_load
                stage = "fixture-in-process-receipt"
                reply = script.exports_sync.identity(nonce)
                evidence["receipt"] = reply
                evidence["scriptMessages"] = messages
                if (reply.get("challenge") != nonce or reply.get("runtimePid") != process.pid
                        or reply.get("nativePid") != process.pid
                        or reply.get("nativeUid") != os.getuid()
                        or Path(reply.get("executable", "")).resolve() != fixture.resolve()):
                    raise RuntimeError("In-process receipt does not match this child and challenge")
                evidence["inProcessReceiptVerified"] = True
                stage = "fixture-script-unload"
                script.unload()
                script_unloaded = True
                try:
                    script.exports_sync.identity(nonce)
                except frida.InvalidOperationError as error:
                    evidence["postUnloadRPC"] = {"rejected": True, "error": str(error)}
                else:
                    raise RuntimeError("RPC still worked after script unload")
                stage = "fixture-session-detach"
                session.detach()
                evidence["sessionDetached"] = bool(session.is_detached)
                if not session.is_detached:
                    raise RuntimeError("Session was not detached")
                session = None
        finally:
            watchdog.cancel()
        stage = "fixture-health-after-detach"
        evidence["heartbeatAfterDetach"] = heartbeat(process)
        stage = "final-preflight"
        evidence["after"] = command_json([str(PREFLIGHT)])
        before, after = evidence["before"], evidence["after"]
        host_keys = ("pid", "startSeconds", "startMicroseconds", "cdhash")
        evidence["sameDockProcessThroughout"] = all(before["host"][k] == after["host"][k] for k in host_keys)
        evidence["securityObservationsUnchanged"] = all(
            before["observations"][k]["state"] == after["observations"][k]["state"]
            for k in ("sip", "authenticatedRoot"))
        if not evidence["sameDockProcessThroughout"] or not evidence["securityObservationsUnchanged"]:
            raise RuntimeError("Dock or security observations changed during the verification")
        evidence["completed"] = True
    except (Exception, KeyboardInterrupt) as error:
        evidence["failure"] = {"stage": stage, "type": type(error).__name__, "message": str(error)}
    finally:
        cleanup_cancel = frida.Cancellable()
        cleanup_timer = threading.Timer(5, cleanup_cancel.cancel)
        cleanup_timer.daemon = True
        cleanup_timer.start()
        try:
            with cleanup_cancel:
                if script is not None and not script_unloaded:
                    try:
                        script.unload()
                    except Exception as error:
                        cleanup_errors.append(f"script unload: {error}")
                if session is not None:
                    try:
                        session.detach()
                    except Exception as error:
                        cleanup_errors.append(f"detach: {error}")
        finally:
            cleanup_timer.cancel()
        if process is not None:
            evidence["fixtureAliveBeforeCleanup"] = process.poll() is None
            evidence["fixtureKilledByHarness"] = False
            if process.poll() is None:
                try:
                    process.stdin.write("quit\n")
                    process.stdin.flush()
                    process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    evidence["fixtureKilledByHarness"] = True
                    process.kill()
                    process.wait(timeout=2)
            evidence["fixtureExitCode"] = process.returncode
            evidence["fixtureStderr"] = process.stderr.read()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        evidence["cleanupErrors"] = cleanup_errors
        if cleanup_errors:
            evidence["completed"] = False
        cache_cm.__exit__(None, None, None)
        OUT.mkdir(parents=True, exist_ok=True)
        destination = OUT / (time.strftime("evidence-%Y%m%dT%H%M%SZ-", time.gmtime()) + str(os.getpid()) + ".json")
        destination.write_text(json.dumps(evidence, indent=2) + "\n")
        print(json.dumps({"evidenceFile": str(destination), **evidence}, indent=2), flush=True)
    return 0 if evidence["completed"] else 1


if __name__ == "__main__":
    sys.exit(main())
