"""Pluggable probe and module contracts aligned with verified Milestone 2A probes.

Supports three verified real protocols behind two-gate admission:
- identity_probe: Verification/Frida/IdentityProbe.js
- read_only_hook_probe: Verification/Frida/ReadOnlyHookProbe.js
- native_dylib_probe: Verification/Frida/NativeDylibProbe.js + arm64e dylib
"""
from dataclasses import dataclass, field
from pathlib import Path

IDENTITY_PROBE = "identity_probe"
READ_ONLY_HOOK_PROBE = "read_only_hook_probe"
NATIVE_DYLIB_PROBE = "native_dylib_probe"
DOCK_ZERO_SLOT = "dock_zero_slot"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


@dataclass(frozen=True)
class ProbeSpec:
    module_id: str
    kind: str
    module_path: Path
    target_bundle_id: str
    dylib_module_id: str = ""
    dylib_path: Path = None
    options: dict = field(default_factory=dict)


def verify_identity_receipt(receipt, host, challenge, require_runtime_pid=True):
    require(isinstance(receipt, dict), "In-process receipt must be a JSON object")
    expected = {
        "protocolVersion": 1,
        "challenge": challenge,
        "nativePid": host["pid"],
        "nativeUid": host["uid"],
        "platform": "darwin",
    }
    if require_runtime_pid:
        expected["runtimePid"] = host["pid"]
    for key, value in expected.items():
        require(receipt.get(key) == value, f"In-process receipt mismatch: {key}")
    actual_exe = receipt.get("executable")
    require(isinstance(actual_exe, str) and bool(actual_exe), "In-process receipt missing executable")
    require(
        Path(actual_exe).resolve() == Path(host["executablePath"]).resolve(),
        f"In-process executable mismatch: {actual_exe!r} != {host['executablePath']!r}",
    )
    require(receipt.get("architecture") == "arm64", "Expected an arm64/arm64e Darwin process")


def verify_hook_identity(receipt, host, challenge):
    verify_identity_receipt(receipt, host, challenge, require_runtime_pid=True)
    require(receipt.get("hookInstalled") is True, "Read-only hook was not reported installed")
    require(
        receipt.get("readOnly") is True and receipt.get("mutatedArgsOrReturn") is False,
        "Hook identity did not confirm read-only zero-mutation contract",
    )
    require(
        bool(receipt.get("targetSymbol")) and bool(receipt.get("targetAddress")),
        "Hook identity did not report target symbol and address",
    )


def evaluate_hook_delta(before_status, after_status):
    for label, status in (("before", before_status), ("after", after_status)):
        require(isinstance(status, dict), f"Missing {label} hook status")
        require(status.get("protocolVersion") == 1, f"Unexpected {label} hook status protocol version")
        require(
            status.get("readOnly") is True and status.get("mutatedArgsOrReturn") is False,
            f"{label} hook status did not confirm zero mutation",
        )
        require(
            status.get("hookInstalled") is True and status.get("hookActive") is True,
            f"{label} hook status was not active",
        )
    require(
        before_status.get("targetSymbol") == after_status.get("targetSymbol")
        and before_status.get("targetModule") == after_status.get("targetModule"),
        "Hook target changed between before and after status",
    )
    hits_before = before_status.get("totalHits")
    hits_after = after_status.get("totalHits")
    require(
        type(hits_before) is int and type(hits_after) is int and hits_before >= 0 and hits_after >= 0,
        "Hook hit counters must be non-negative integers",
    )
    delta = hits_after - hits_before
    require(delta >= 1, f"Read-only hook received zero hits during deterministic trigger (delta={delta})")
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
    require(isinstance(uninstall_result, dict), "Missing uninstallHooks result")
    require(uninstall_result.get("protocolVersion") == 1, "Unexpected uninstall protocol version")
    require(
        uninstall_result.get("uninstalled") is True
        and uninstall_result.get("detached") is True
        and uninstall_result.get("hookInstalled") is False
        and uninstall_result.get("hookActive") is False,
        f"Hooks did not cleanly detach: {uninstall_result}",
    )
    require(
        uninstall_result.get("readOnly") is True and uninstall_result.get("mutatedArgsOrReturn") is False,
        "Uninstall result did not confirm zero mutation",
    )
    if isinstance(after_status, dict) and type(after_status.get("totalHits")) is int:
        require(
            type(uninstall_result.get("totalHits")) is int
            and uninstall_result["totalHits"] >= after_status["totalHits"],
            "Uninstall hit counter regressed",
        )


def verify_post_unload_rpc(post_unload):
    require(
        isinstance(post_unload, dict) and post_unload.get("rejected") is True,
        f"Post-unload RPC was not rejected: {post_unload}",
    )


def classify_dylib_result(result, host, challenge, expected_dylib_path):
    require(isinstance(result, dict) and result.get("protocolVersion") == 1, f"Invalid dylib probe result: {result}")
    loaded = result.get("loaded")
    require(type(loaded) is bool, "dylib probe result missing boolean loaded flag")
    if not loaded:
        dlerror = result.get("dlerror")
        require(isinstance(dlerror, str) and len(dlerror.strip()) > 0, "dlopen returned NULL without a dlerror explanation")
        return {
            "outcome": "rejected_by_dlopen",
            "dylibLoaded": False,
            "moduleReceiptVerified": False,
            "dlerror": dlerror,
            "dlcloseAttempted": False,
            "stillResidentAfterDlclose": False,
        }
    require(result.get("dlcloseAttempted") is True, "Loaded dylib must attempt dlclose")
    require(result.get("symbolAddress") is not None and not result.get("symbolError"), f"Failed to resolve ew_module_probe_v1: {result.get('symbolError')}")
    require(result.get("moduleReturnCode") == 0, f"ew_module_probe_v1 returned non-zero: {result.get('moduleReturnCode')}")
    receipt = result.get("moduleReceipt")
    require(isinstance(receipt, dict), f"Invalid JSON receipt from dylib: {result.get('parseError')}")
    require(receipt.get("protocolVersion") == 1, "Unexpected module receipt protocol version")
    require(receipt.get("challenge") == challenge, "Module receipt challenge mismatch")
    require(receipt.get("modulePid") == host["pid"], "Module receipt PID mismatch")
    require(receipt.get("moduleUid") == host["uid"], "Module receipt UID mismatch")
    require(receipt.get("architecture") in ("arm64e", "arm64"), f"Unexpected module receipt architecture: {receipt.get('architecture')}")
    require(isinstance(receipt.get("dliFbase"), str) and receipt["dliFbase"].startswith("0x"), "Module receipt missing dliFbase address")
    fname = receipt.get("dliFname")
    require(isinstance(fname, str) and Path(fname).resolve() == Path(expected_dylib_path).resolve(), f"Module receipt dliFname mismatch: {fname}")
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


class ProbeAdapter:
    """Contract implemented by each pluggable module/probe backend."""
    kind = ""
    uses_duplex_trigger = False
    requires_dylib = False
    delegates_orchestration = False

    def execute_in_worker(self, session, frida_mod, source_text, host, challenge, spec, state, stage_cb, emit_cb, connection, trigger_wait_seconds):
        raise NotImplementedError


class IdentityProbeAdapter(ProbeAdapter):
    kind = IDENTITY_PROBE

    def execute_in_worker(self, session, frida_mod, source_text, host, challenge, spec, state, stage_cb, emit_cb, connection, trigger_wait_seconds):
        script = None
        unloaded = False
        messages = []
        try:
            stage_cb("create-script")
            script = session.create_script(source_text, name=f"ew-{spec.module_id}", runtime="qjs")
            script.on("message", lambda msg, data: messages.append(msg))
            stage_cb("script-load", "scriptLoadAttempts")
            script.load()
            emit_cb("post-load")
            stage_cb("receipt", "receiptCalls")
            receipt = script.exports_sync.identity(challenge)
            state["receipt"] = receipt
            verify_identity_receipt(receipt, host, challenge, require_runtime_pid=True)
            state["receiptVerified"] = True
            state["scriptMessages"] = messages
            stage_cb("script-unload", "scriptUnloadAttempts")
            script.unload()
            unloaded = True
            stage_cb("post-unload-rpc")
            try:
                script.exports_sync.identity(challenge)
            except frida_mod.InvalidOperationError as exc:
                state["postUnloadRPC"] = {"rejected": True, "error": str(exc)}
            else:
                state["postUnloadRPC"] = {"rejected": False, "error": None}
            verify_post_unload_rpc(state["postUnloadRPC"])
        finally:
            if script is not None and not unloaded:
                try:
                    stage_cb("cleanup-unload", "scriptUnloadAttempts")
                    script.unload()
                    state["cleanupUnloaded"] = True
                except Exception as exc:
                    state["cleanupErrors"].append(f"unload: {exc}")


class ReadOnlyHookProbeAdapter(ProbeAdapter):
    kind = READ_ONLY_HOOK_PROBE
    uses_duplex_trigger = True

    def execute_in_worker(self, session, frida_mod, source_text, host, challenge, spec, state, stage_cb, emit_cb, connection, trigger_wait_seconds):
        script = None
        hooks_uninstalled = False
        unloaded = False
        messages = []
        try:
            stage_cb("create-script")
            script = session.create_script(source_text, name=f"ew-{spec.module_id}", runtime="qjs")
            script.on("message", lambda msg, data: messages.append(msg))
            stage_cb("script-load", "scriptLoadAttempts")
            script.load()
            emit_cb("post-load")
            stage_cb("probe-identity", "receiptCalls")
            identity = script.exports_sync.probe_identity(challenge)
            state["identityReceipt"] = identity
            verify_hook_identity(identity, host, challenge)
            state["identityVerified"] = True
            stage_cb("hook-status-before", "statusCalls")
            status_before = script.exports_sync.hook_status()
            state["hookStatusBefore"] = status_before
            state["stage"] = "await-parent-trigger"
            emit_cb("ready-for-trigger")
            if not connection.poll(trigger_wait_seconds):
                raise TimeoutError("Parent did not deliver trigger completion before deadline")
            reply = connection.recv()
            require(isinstance(reply, dict) and reply.get("cmd") == "after-trigger", f"Unexpected trigger reply: {reply}")
            stage_cb("hook-status-after", "statusCalls")
            status_after = script.exports_sync.hook_status()
            state["hookStatusAfter"] = status_after
            delta_error = None
            try:
                state["hookDelta"] = evaluate_hook_delta(status_before, status_after)
                state["hookHitVerified"] = True
                state["receipt"] = state["hookDelta"]
                state["receiptVerified"] = True
            except Exception as err:
                state["hookHitVerified"] = False
                delta_error = err
            stage_cb("uninstall-hooks", "teardownCalls")
            uninstall_res = script.exports_sync.uninstall_hooks()
            state["uninstallResult"] = uninstall_res
            verify_uninstall_result(uninstall_res, status_after)
            hooks_uninstalled = True
            stage_cb("script-unload", "scriptUnloadAttempts")
            script.unload()
            unloaded = True
            stage_cb("post-unload-rpc")
            try:
                script.exports_sync.hook_status()
            except frida_mod.InvalidOperationError as exc:
                state["postUnloadRPC"] = {"rejected": True, "error": str(exc)}
            else:
                state["postUnloadRPC"] = {"rejected": False, "error": None}
            verify_post_unload_rpc(state["postUnloadRPC"])
            state["scriptMessages"] = messages
            if delta_error is not None:
                state["stage"] = "hook-delta-verify"
                raise delta_error
        finally:
            if script is not None and not hooks_uninstalled and not unloaded:
                try:
                    stage_cb("cleanup-uninstall", "teardownCalls")
                    state["cleanupUninstall"] = script.exports_sync.uninstall_hooks()
                    hooks_uninstalled = True
                except Exception as exc:
                    state["cleanupErrors"].append(f"uninstallHooks: {exc}")
            if script is not None and not unloaded:
                try:
                    stage_cb("cleanup-unload", "scriptUnloadAttempts")
                    script.unload()
                    state["cleanupUnloaded"] = True
                except Exception as exc:
                    state["cleanupErrors"].append(f"unload: {exc}")


class NativeDylibProbeAdapter(ProbeAdapter):
    kind = NATIVE_DYLIB_PROBE
    requires_dylib = True

    def execute_in_worker(self, session, frida_mod, source_text, host, challenge, spec, state, stage_cb, emit_cb, connection, trigger_wait_seconds):
        require(spec.dylib_path is not None, "NativeDylibProbeAdapter requires dylib_path")
        dylib_str = str(Path(spec.dylib_path).resolve())
        script = None
        unloaded = False
        messages = []
        try:
            stage_cb("create-script")
            script = session.create_script(source_text, name=f"ew-{spec.module_id}", runtime="qjs")
            script.on("message", lambda msg, data: messages.append(msg))
            stage_cb("script-load", "scriptLoadAttempts")
            script.load()
            emit_cb("post-load")
            stage_cb("probe-identity", "receiptCalls")
            identity = script.exports_sync.probe_identity(challenge)
            state["identityReceipt"] = identity
            verify_identity_receipt(identity, host, challenge, require_runtime_pid=True)
            state["identityVerified"] = True
            stage_cb("dlopen-probe", "dlopenAttempts")
            dylib_result = script.exports_sync.attempt_dylib_probe(dylib_str, challenge)
            state["dylibResult"] = dylib_result
            classification_error = None
            try:
                state["classification"] = classify_dylib_result(dylib_result, host, challenge, dylib_str)
                state["receipt"] = state["classification"]
                state["receiptVerified"] = True
            except Exception as err:
                classification_error = err
            stage_cb("script-unload", "scriptUnloadAttempts")
            script.unload()
            unloaded = True
            stage_cb("post-unload-rpc")
            try:
                script.exports_sync.probe_identity(challenge)
            except frida_mod.InvalidOperationError as exc:
                state["postUnloadRPC"] = {"rejected": True, "error": str(exc)}
            else:
                state["postUnloadRPC"] = {"rejected": False, "error": None}
            verify_post_unload_rpc(state["postUnloadRPC"])
            state["scriptMessages"] = messages
            if classification_error is not None:
                state["stage"] = "classify-dylib-result"
                raise classification_error
        finally:
            if script is not None and not unloaded:
                try:
                    stage_cb("cleanup-unload", "scriptUnloadAttempts")
                    script.unload()
                    state["cleanupUnloaded"] = True
                except Exception as exc:
                    state["cleanupErrors"].append(f"unload: {exc}")


class DockZeroSlotAdapter(ProbeAdapter):
    """Two-gate dual-SHA-256 contract for verified DockZeroSlot 5-state / apply-once runner."""
    kind = DOCK_ZERO_SLOT
    requires_dylib = True
    delegates_orchestration = True

    def execute_in_worker(self, session, frida_mod, source_text, host, challenge, spec, state, stage_cb, emit_cb, connection, trigger_wait_seconds):
        raise RuntimeError("DockZeroSlotAdapter delegates full orchestration to FrameworkEngine")


ADAPTER_REGISTRY = {
    IDENTITY_PROBE: IdentityProbeAdapter(),
    READ_ONLY_HOOK_PROBE: ReadOnlyHookProbeAdapter(),
    NATIVE_DYLIB_PROBE: NativeDylibProbeAdapter(),
    DOCK_ZERO_SLOT: DockZeroSlotAdapter(),
}


def register_probe_adapter(adapter):
    if not isinstance(adapter, ProbeAdapter) or not adapter.kind:
        raise ValueError("adapter must be a ProbeAdapter instance with non-empty kind")
    ADAPTER_REGISTRY[adapter.kind] = adapter


def resolve_probe_adapter(kind):
    adapter = ADAPTER_REGISTRY.get(kind)
    if adapter is None:
        raise ValueError(f"No probe adapter registered for kind {kind!r}")
    return adapter
