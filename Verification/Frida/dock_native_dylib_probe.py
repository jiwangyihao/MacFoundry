"""One-shot owner-approved arm64e native dylib boundary probe on the Apple Dock.

Attempts dlopen(RTLD_NOW|RTLD_LOCAL) of an approved arm64e C dylib inside the
live original Dock. If loaded, verifies ew_module_probe_v1 receipt and closes
the handle, honestly recording dyld RTLD_NOLOAD residency. If rejected by
AMFI/code signing/library validation, archives exact dlerror and system logs
without weakening any security policy, and confirms Dock remains intact.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing as mp
import os
from pathlib import Path
import secrets
import signal
import tempfile

import dock_identity as base
from dock_readonly_hook import list_diagnostic_ips, verify_post_unload_rpc
from frida_cache import inspect_extracted_cache, record_inherited_cache, short_frida_cache

PROBE = Path(__file__).with_name("NativeDylibProbe.js")
DEFAULT_DYLIB = base.OUT / "libew_identity_probe_arm64e.dylib"
COUNTERS = ("attachAttempts", "scriptLoadAttempts", "identityCalls",
            "dlopenAttempts", "scriptUnloadAttempts", "detachAttempts")


def classify_dylib_result(result, host, challenge, expected_dylib_path):
    base.require(isinstance(result, dict) and result.get("protocolVersion") == 1,
                 f"Invalid dylib probe result: {result}")
    loaded = result.get("loaded")
    base.require(type(loaded) is bool, "dylib probe result missing boolean loaded flag")
    if not loaded:
        dlerror = result.get("dlerror")
        base.require(isinstance(dlerror, str) and len(dlerror.strip()) > 0,
                     "dlopen returned NULL without a dlerror explanation")
        return {
            "outcome": "rejected_by_dlopen",
            "dylibLoaded": False,
            "moduleReceiptVerified": False,
            "dlerror": dlerror,
            "dlcloseAttempted": False,
            "stillResidentAfterDlclose": False,
        }
    base.require(result.get("dlcloseAttempted") is True, "Loaded dylib must attempt dlclose")
    base.require(result.get("symbolAddress") is not None and not result.get("symbolError"),
                 f"Failed to resolve ew_module_probe_v1: {result.get('symbolError')}")
    base.require(result.get("moduleReturnCode") == 0,
                 f"ew_module_probe_v1 returned non-zero: {result.get('moduleReturnCode')}")
    receipt = result.get("moduleReceipt")
    base.require(isinstance(receipt, dict), f"Invalid JSON receipt from dylib: {result.get('parseError')}")
    base.require(receipt.get("protocolVersion") == 1, "Unexpected module receipt protocol version")
    base.require(receipt.get("challenge") == challenge, "Module receipt challenge mismatch")
    base.require(receipt.get("modulePid") == host["pid"], "Module receipt PID mismatch")
    base.require(receipt.get("moduleUid") == host["uid"], "Module receipt UID mismatch")
    base.require(receipt.get("architecture") in ("arm64e", "arm64"),
                 f"Unexpected module receipt architecture: {receipt.get('architecture')}")
    base.require(isinstance(receipt.get("dliFbase"), str) and receipt["dliFbase"].startswith("0x"),
                 "Module receipt missing dliFbase address")
    fname = receipt.get("dliFname")
    base.require(isinstance(fname, str) and Path(fname).resolve() == Path(expected_dylib_path).resolve(),
                 f"Module receipt dliFname mismatch: {fname}")
    return {
        "outcome": "loaded_and_probed",
        "dylibLoaded": True,
        "moduleReceiptVerified": True,
        "dlerror": None,
        "dlcloseAttempted": True,
        "dlcloseReturn": result.get("dlcloseReturn"),
        "stillResidentAfterDlclose": bool(result.get("stillResidentAfterDlclose")),
        "postDlcloseNoloadHandle": result.get("postDlcloseNoloadHandle"),
    }


def collect_amfi_diagnostics(directory, dylib_name, dock_pid):
    predicate = (
        f'(process == "amfid" OR process == "kernel" OR process == "Dock") AND '
        f'(eventMessage CONTAINS "{dylib_name}" OR eventMessage CONTAINS "Library Validation" '
        f'OR eventMessage CONTAINS "AMFI" OR eventMessage CONTAINS "code signature" '
        f'OR eventMessage CONTAINS "pid {dock_pid}")'
    )
    try:
        res = base.command(
            ["/usr/bin/log", "show", "--last", "2m", "--style", "compact", "--info", "--predicate", predicate],
            directory, "amfi-diagnostics", timeout=10,
        )
    except Exception as error:
        return {"captured": False, "error": f"{type(error).__name__}: {error}", "lines": []}
    lines = [line for line in res.stdout.splitlines()
             if dylib_name in line or "Library Validation" in line or "AMFI" in line or "code signature" in line or "Dock" in line]
    return {
        "captured": res.returncode == 0,
        "exitCode": res.returncode,
        "matchedLineCount": len(lines),
        "lines": lines[-40:],
    }


def worker(connection, before, source, challenge, dylib_path, directory, cache):
    directory = Path(directory)
    log = (directory / "worker.log").open("a", buffering=1)
    os.dup2(log.fileno(), 1)
    os.dup2(log.fileno(), 2)
    signal.signal(signal.SIGTERM, base.interrupted)
    signal.signal(signal.SIGINT, base.interrupted)
    state = {"stage": "backend-import", "completed": False, "cleanupErrors": [],
             **{name: 0 for name in COUNTERS}}
    session = script = None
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
        script = session.create_script(source, name="ew-dock-native-dylib", runtime="qjs")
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
        base.verify_receipt(identity, before["host"], challenge)
        state["identityVerified"] = True
        stage("dlopen-probe", "dlopenAttempts")
        dylib_result = script.exports_sync.attempt_dylib_probe(dylib_path, challenge)
        state["dylibResult"] = dylib_result
        classification_error = None
        try:
            state["classification"] = classify_dylib_result(dylib_result, before["host"], challenge, dylib_path)
        except Exception as err:
            classification_error = err
        stage("script-unload", "scriptUnloadAttempts")
        script.unload()
        script_unloaded = True
        stage("post-unload-rpc")
        try:
            script.exports_sync.probe_identity(challenge)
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
        if classification_error is not None:
            state["stage"] = "classify-dylib-result"
            raise classification_error
        state["completed"] = True
    except (Exception, KeyboardInterrupt) as error:
        state["failure"] = {"stage": state["stage"], "type": type(error).__name__, "message": str(error)}
    finally:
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-opt-in", action="store_true", help="Owner explicitly enables this dylib boundary probe")
    parser.add_argument("--approve-probe-sha256", help="Approve exact NativeDylibProbe.js SHA-256")
    parser.add_argument("--approve-dylib-sha256", help="Approve exact arm64e native dylib SHA-256")
    parser.add_argument("--dylib-path", type=Path, default=DEFAULT_DYLIB, help="Path to built arm64e native module dylib")
    parser.add_argument("--timeout", type=float, default=30, help="Worker deadline in seconds, 0 < value <= 60")
    parser.add_argument("--output-dir", type=Path, default=base.OUT, help="Directory for timestamped evidence folders")
    args = parser.parse_args()
    if not 0 < args.timeout <= 60:
        parser.error("timeout must be between 0 (exclusive) and 60 seconds")
    signal.signal(signal.SIGTERM, base.interrupted)
    output_dir = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = Path(tempfile.mkdtemp(prefix=f"dock-native-dylib-{stamp}-", dir=output_dir))
    source = PROBE.read_bytes()
    probe_digest = hashlib.sha256(source).hexdigest()
    dylib_path = args.dylib_path.resolve()
    dylib_exists = dylib_path.is_file()
    dylib_digest = hashlib.sha256(dylib_path.read_bytes()).hexdigest() if dylib_exists else None
    evidence = {
        "schemaVersion": 1,
        "kind": "owner-approved-dock-native-dylib-boundary-diagnostic",
        "completed": False,
        "probeSHA256": probe_digest,
        "dylibPath": str(dylib_path),
        "dylibSHA256": dylib_digest,
        "challenge": secrets.token_hex(32),
        "ownerOptIn": args.owner_opt_in,
        "probeApproved": args.approve_probe_sha256 == probe_digest,
        "dylibApproved": bool(dylib_digest) and args.approve_dylib_sha256 == dylib_digest,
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
        base.require(args.approve_probe_sha256 == probe_digest, "Exact NativeDylibProbe.js SHA-256 approval is required")
        base.require(dylib_exists, f"Approved arm64e dylib not found: {dylib_path}")
        base.require(args.approve_dylib_sha256 == dylib_digest, "Exact arm64e dylib SHA-256 approval is required")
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
        parent, child = context.Pipe(duplex=False)
        with short_frida_cache() as cache_info, (directory / "events.jsonl").open("a", buffering=1) as events:
            evidence["cache"] = cache_info
            process = context.Process(
                target=worker,
                args=(child, before, source.decode(), evidence["challenge"],
                      str(dylib_path), str(directory), cache_info["shortRuntimeCache"]),
            )

            def record(event):
                events.write(json.dumps(event) + "\n")
                evidence["worker"] = event["state"]
                if event["state"].get("extractedCache") is not None:
                    cache_info["extracted"] = event["state"]["extractedCache"]

            process.start()
            child.close()
            evidence["supervision"] = base.supervise(process, parent, args.timeout, record)
            process.close()
        state = evidence["worker"]
        base.require(cache_info.get("runtimeCacheRemoved") is True, "Short runtime cache directory was not removed")
        base.require(not evidence["supervision"]["failure"] and evidence["supervision"]["workerExitCode"] == 0
                     and state.get("completed") is True,
                     f"Native dylib boundary probe did not complete: {state.get('failure') or evidence['supervision']}")
        classification = state["classification"]
        evidence["dylibOutcome"] = classification["outcome"]
        evidence["dylibLoaded"] = classification["dylibLoaded"]
        evidence["dlerror"] = classification["dlerror"]
        if not classification["dylibLoaded"]:
            evidence["amfiDiagnostics"] = collect_amfi_diagnostics(directory, dylib_path.name, before["host"]["pid"])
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
