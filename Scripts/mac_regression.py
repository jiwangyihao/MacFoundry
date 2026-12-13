#!/usr/bin/env python3
"""Server-managed -> Mac M5 automated regression runner for ExtensionWorkbench.

Supports:
- --mode sync: pull clean server tree to /Users/jwyh/Developer/ExtensionWorkbench-managed
- --mode offline: build + offline unit/replay/SDK/ZeroSlotFixture/DockZeroSlot/daemon/Frida boundary suite (zero Dock attach, zero Space switch)
- --mode fixture-daemon: offline suite + real Mac M5 ExecutableMemoryHost restart/reload/revoke daemon test (zero Dock attach)
- --mode live: offline + fixture-daemon + live fixture + two-gate ew_framework Dock quad (identity, readonly-hook, native-dylib, dock_zero_slot 5-state)
  + verify_alignment with post-run Dock PID, security policy, boot-args, cache, and framework-scoped .ips invariant checks.

NEVER writes to /Users/jwyh/Developer/ExtensionWorkbench (W1 single-writer tree).
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

DEFAULT_SYNC_SOURCE = "wawa-dev:/root/dev/projects/ExtensionWorkbench"
DEFAULT_MANAGED_DIR = Path("/Users/jwyh/Developer/ExtensionWorkbench-managed")
DEFAULT_VENV = Path("/Users/jwyh/Developer/ExtensionWorkbench/build/frida-verify-venv")
FORBIDDEN_W1_DIR = Path("/Users/jwyh/Developer/ExtensionWorkbench")
DOCK_BUNDLE_ID = "com.apple.dock"
IDENTITY_KEYS = ("pid", "uid", "startSeconds", "startMicroseconds", "cdhash", "bundleVersion", "executablePath")
FRAMEWORK_IPS_TOKENS = ("dock", "frida", "ew-", "zeroslotfixture", "executablememoryhost", "harness_arm64e")


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_all_ips():
    found = set()
    for root in (Path.home() / "Library/Logs/DiagnosticReports", Path("/Library/Logs/DiagnosticReports")):
        if not root.exists():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.endswith(".ips"):
                found.add(str(entry))
    return sorted(found)


def classify_new_ips(before_ips, after_ips):
    new_all = sorted(set(after_ips) - set(before_ips))
    framework = [p for p in new_all if any(tok in Path(p).name.lower() for tok in FRAMEWORK_IPS_TOKENS)]
    unrelated = [p for p in new_all if p not in framework]
    return framework, unrelated


def list_frida_tmp_caches():
    tmp = Path("/tmp")
    if not tmp.exists():
        return []
    return sorted(str(p) for p in tmp.glob("ew-frida-*"))


def run_step(name, cmd, cwd, env=None, timeout=180, parse_json=False):
    started = time.monotonic()
    cmd_str = [str(c) for c in cmd]
    try:
        proc = subprocess.run(
            cmd_str, cwd=str(cwd) if cwd else None, env=env,
            capture_output=True, text=True, timeout=timeout,
        )
        elapsed = round(time.monotonic() - started, 3)
        entry = {
            "name": name,
            "command": cmd_str,
            "exitCode": proc.returncode,
            "passed": proc.returncode == 0,
            "durationSec": elapsed,
            "stdoutTail": proc.stdout[-4000:],
            "stderrTail": proc.stderr[-2000:],
        }
        if parse_json and proc.stdout.strip():
            try:
                entry["json"] = json.loads(proc.stdout)
            except json.JSONDecodeError as exc:
                entry["jsonParseError"] = str(exc)
                entry["passed"] = False
        return entry
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - started, 3)
        return {
            "name": name,
            "command": cmd_str,
            "exitCode": -1,
            "passed": False,
            "durationSec": elapsed,
            "error": f"TimeoutExpired after {timeout}s",
            "stdoutTail": (exc.stdout or "")[-2000:] if isinstance(exc.stdout, str) else "",
            "stderrTail": (exc.stderr or "")[-2000:] if isinstance(exc.stderr, str) else "",
        }


def sync_from_server(sync_source, managed_dir):
    managed_dir.mkdir(parents=True, exist_ok=True)
    src = sync_source.rstrip("/") + "/"
    dst = str(managed_dir).rstrip("/") + "/"
    cmd = [
        "rsync", "-az", "--delete",
        "--exclude=.git", "--exclude=build", "--exclude=__pycache__", "--exclude=*.pyc",
        "-e", "ssh -o BatchMode=yes",
        src, dst,
    ]
    return run_step("sync-managed-tree", cmd, cwd=None, timeout=120)


def run_offline_suite(managed_dir, venv_python, system_python):
    steps = []
    runtime_env = {**os.environ, "PYTHONPATH": str(managed_dir / "Runtime")}
    py_files = sorted(
        [str(p) for p in (managed_dir / "Runtime" / "ew_framework").glob("*.py")]
        + [
            str(managed_dir / "Scripts" / "mac_regression.py"),
            str(managed_dir / "Tests" / "test_runtime_admission.py"),
            str(managed_dir / "Tests" / "test_runtime_daemon.py"),
            str(managed_dir / "Tests" / "test_sdk_contract.py"),
            str(managed_dir / "Tests" / "test_launchagent_and_policy.py"),
        ]
        + [str(p) for p in (managed_dir / "Verification" / "Frida").glob("*.py")]
        + [str(p) for p in (managed_dir / "Verification" / "ZeroSlotFixture").glob("*.py")]
        + [str(p) for p in (managed_dir / "Verification" / "DockZeroSlot").glob("*.py")]
    )
    steps.append(run_step("py-compile", [system_python, "-m", "py_compile", *py_files], cwd=managed_dir, timeout=30))
    steps.append(run_step("catalog-build-and-test", ["make", "catalog", "check-catalog"], cwd=managed_dir, timeout=60))
    steps.append(run_step("preflight-build-and-test", ["make", "preflight", "check-preflight"], cwd=managed_dir, timeout=60))
    steps.append(run_step("dock-observer-offline-42-policy-36-replay", ["make", "dock-observer", "check-dock-observer"], cwd=managed_dir, timeout=90))
    steps.append(run_step("sdk-example-build", ["make", "sdk-example"], cwd=managed_dir, timeout=60))
    steps.append(run_step(
        "sdk-contract-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_sdk_contract.py", "-v"],
        cwd=managed_dir, timeout=90,
    ))
    steps.append(run_step(
        "zero-slot-fixture-build-and-codesign",
        [
            "/bin/sh", "-c",
            "make zero-slot-fixture && /usr/bin/codesign --verify --strict --deep --verbose=2 build/zero-slot-fixture/ZeroSlotFixture.app && /usr/bin/codesign --verify --strict --verbose=2 build/zero-slot-fixture/DockTileInspector",
        ],
        cwd=managed_dir, timeout=90,
    ))
    dzs_step = run_step(
        "dock-zero-slot-build-and-codesign",
        [
            "/bin/sh", "-c",
            "make dock-zero-slot && /usr/bin/file build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib && /usr/bin/codesign --verify --strict --verbose=2 build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib",
        ],
        cwd=managed_dir, timeout=90,
    )
    if dzs_step["passed"] and "arm64e" not in dzs_step["stdoutTail"]:
        dzs_step["passed"] = False
        dzs_step["error"] = "Built DockZeroSlot dylib is not arm64e"
    steps.append(dzs_step)
    steps.append(run_step(
        "runtime-admission-unit-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_runtime_admission.py", "-v"],
        cwd=managed_dir, env=runtime_env, timeout=60,
    ))
    steps.append(run_step(
        "runtime-daemon-offline-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_runtime_daemon.py", "-v"],
        cwd=managed_dir, env=runtime_env, timeout=60,
    ))
    steps.append(run_step(
        "launchagent-and-policy-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_launchagent_and_policy.py", "-v"],
        cwd=managed_dir, env=runtime_env, timeout=60,
    ))
    steps.append(run_step(
        "ew-dock-service-wrapper-check",
        ["/bin/sh", "-c", "bash -n Scripts/ew-dock-service.sh && bash Scripts/ew-dock-service.sh --help >/dev/null"],
        cwd=managed_dir, timeout=15,
    ))
    steps.append(run_step(
        "frida-18-boundary-unit-tests",
        [venv_python, "-m", "unittest", "discover", "-s", "Verification/Frida", "-p", "test_dock_*.py", "-v"],
        cwd=managed_dir, timeout=90,
    ))
    steps.append(run_step(
        "dock-zero-slot-7-boundary-tests",
        [venv_python, "-m", "unittest", "discover", "-s", "Verification/DockZeroSlot", "-p", "test_dock_zero_slot.py", "-v"],
        cwd=managed_dir, timeout=90,
    ))
    return steps


def run_fixture_daemon_suite(managed_dir, venv_python):
    steps = []
    ips_before = list_all_ips()
    caches_before = list_frida_tmp_caches()
    dock_before = run_step("fixture-daemon-dock-pid-before", ["/usr/bin/pgrep", "-x", "Dock"], cwd=managed_dir, timeout=10)
    steps.append(dock_before)
    build_step = run_step(
        "fixture-daemon-build-host",
        ["make", "-f", "Verification/Frida/build.mk", "build/frida-verification/ExecutableMemoryHost"],
        cwd=managed_dir, timeout=60,
    )
    steps.append(build_step)
    if not build_step["passed"]:
        return steps, {"fixtureDaemonInvariantsPassed": False}
    live_env = {**os.environ, "PYTHONPATH": str(managed_dir / "Runtime"), "EW_RUN_FIXTURE_DAEMON_LIVE": "1"}
    daemon_step = run_step(
        "fixture-daemon-restart-reload-revoke-live",
        [venv_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_runtime_daemon.py", "-v"],
        cwd=managed_dir, env=live_env, timeout=120,
    )
    steps.append(daemon_step)
    dock_after = run_step("fixture-daemon-dock-pid-after", ["/usr/bin/pgrep", "-x", "Dock"], cwd=managed_dir, timeout=10)
    steps.append(dock_after)
    ips_after = list_all_ips()
    caches_after = list_frida_tmp_caches()
    new_caches = sorted(set(caches_after) - set(caches_before))
    fw_ips, unrelated_ips = classify_new_ips(ips_before, ips_after)
    dock_unchanged = dock_before["passed"] and dock_after["passed"] and dock_before["stdoutTail"].strip() == dock_after["stdoutTail"].strip()
    inv = {
        "fixtureDaemonDockPidBefore": dock_before["stdoutTail"].strip(),
        "fixtureDaemonDockPidAfter": dock_after["stdoutTail"].strip(),
        "fixtureDaemonDockUnchanged": dock_unchanged,
        "fixtureDaemonNewFridaCacheLeftovers": new_caches,
        "fixtureDaemonNewIpsReports": fw_ips,
        "fixtureDaemonUnrelatedNewIpsReports": unrelated_ips,
        "fixtureDaemonInvariantsPassed": dock_unchanged and not new_caches and not fw_ips,
    }
    return steps, inv


def _extract_probe_summary(evidence):
    if not isinstance(evidence, dict):
        return {}
    worker = evidence.get("worker") or {}
    out = {
        "completed": evidence.get("completed"),
        "admitted": evidence.get("admitted"),
        "productionAdmissionAssessed": evidence.get("productionAdmissionAssessed"),
        "sameDockProcessThroughout": evidence.get("sameDockProcessThroughout"),
        "securityPolicyUnchanged": evidence.get("securityPolicyUnchanged"),
        "bootargsUnchanged": evidence.get("bootargsUnchanged"),
        "runtimeCacheRemoved": (evidence.get("cache") or {}).get("runtimeCacheRemoved"),
        "attachAttempts": worker.get("attachAttempts"),
        "scriptLoadAttempts": worker.get("scriptLoadAttempts"),
        "scriptUnloadAttempts": worker.get("scriptUnloadAttempts"),
        "detachAttempts": worker.get("detachAttempts"),
        "postUnloadRPCRejected": (worker.get("postUnloadRPC") or {}).get("rejected"),
        "recoveryAttempted": (evidence.get("recovery") or {}).get("attempted"),
        "newIpsReports": evidence.get("newIpsReports"),
        "evidenceFile": evidence.get("evidenceFile"),
    }
    if "hookDelta" in worker:
        out["hookDelta"] = worker["hookDelta"]
    if "uninstallResult" in worker:
        out["hookUninstalled"] = (worker["uninstallResult"] or {}).get("uninstalled")
    if "dylibOutcome" in evidence:
        out["dylibOutcome"] = evidence.get("dylibOutcome")
        out["dylibLoaded"] = evidence.get("dylibLoaded")
        out["dlerror"] = evidence.get("dlerror")
    if "summaryMetrics" in evidence:
        out["summaryMetrics"] = evidence.get("summaryMetrics")
    if "dockZeroSlotEvidenceFile" in evidence:
        out["dockZeroSlotEvidenceFile"] = evidence.get("dockZeroSlotEvidenceFile")
    return out


def run_live_suite(managed_dir, venv_python, system_python, owner_opt_in, timeout_sec):
    steps = []
    invariants = {}
    if not owner_opt_in:
        steps.append({"name": "live-owner-opt-in-guard", "passed": False, "exitCode": 2, "error": "--mode live requires explicit --owner-opt-in"})
        return steps, invariants
    ips_before = list_all_ips()
    caches_before = list_frida_tmp_caches()
    pre_step = run_step("live-preflight-before", [managed_dir / "build/ew-preflight"], cwd=managed_dir, timeout=15, parse_json=True)
    steps.append(pre_step)
    boot_before_step = run_step("live-bootargs-before", ["/usr/sbin/sysctl", "-n", "kern.bootargs"], cwd=managed_dir, timeout=10)
    steps.append(boot_before_step)
    if not pre_step["passed"] or not boot_before_step["passed"]:
        return steps, invariants
    before_pf = pre_step["json"]
    boot_before = boot_before_step["stdoutTail"].strip()
    build_step = run_step(
        "live-build-frida-probes",
        [
            "make", "-f", "Verification/Frida/build.mk",
            "build/frida-verification/ExecutableMemoryHost",
            "build/frida-verification/TaskPortProbe",
            "build/frida-verification/DockHealthProbe",
            "build/frida-verification/libew_identity_probe_arm64e.dylib",
        ],
        cwd=managed_dir, timeout=90,
    )
    steps.append(build_step)
    if not build_step["passed"]:
        return steps, invariants
    fixture_step = run_step(
        "live-fixture-executable-memory",
        [venv_python, "Verification/Frida/run.py", "--fixture", "executable-memory"],
        cwd=managed_dir, timeout=60, parse_json=True,
    )
    if fixture_step.get("json"):
        fixture_step["summary"] = {
            "completed": fixture_step["json"].get("completed"),
            "fixturePID": fixture_step["json"].get("fixturePID"),
            "inProcessReceiptVerified": fixture_step["json"].get("inProcessReceiptVerified"),
            "sessionDetached": fixture_step["json"].get("sessionDetached"),
            "sameDockProcessThroughout": fixture_step["json"].get("sameDockProcessThroughout"),
            "runtimeCacheRemoved": (fixture_step["json"].get("cache") or {}).get("runtimeCacheRemoved"),
        }
        if fixture_step["json"].get("completed") is not True:
            fixture_step["passed"] = False
    steps.append(fixture_step)

    runtime_env = {**os.environ, "PYTHONPATH": str(managed_dir / "Runtime")}
    id_js = managed_dir / "Verification/Frida/IdentityProbe.js"
    hook_js = managed_dir / "Verification/Frida/ReadOnlyHookProbe.js"
    dylib_js = managed_dir / "Verification/Frida/NativeDylibProbe.js"
    dylib_bin = managed_dir / "build/frida-verification/libew_identity_probe_arm64e.dylib"
    dzs_js = managed_dir / "Verification/DockZeroSlot/DockZeroSlotProbe.js"
    dzs_dylib = managed_dir / "build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib"
    ev_out = managed_dir / "build/framework-live-evidence"
    ev_out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ew-regression-store-") as tmp_dir:
        store_path = Path(tmp_dir) / "admission.json"
        deny_checks = [
            ("live-framework-default-deny-identity", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(id_js), "--kind", "identity_probe"]),
            ("live-framework-default-deny-zero-slot", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib)]),
        ]
        for label, cmd in deny_checks:
            deny_step = run_step(label, cmd, cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True)
            deny_json = deny_step.get("json") or {}
            deny_step["passed"] = (
                deny_step["exitCode"] == 1
                and deny_json.get("admitted") is False
                and (deny_json.get("worker") or {}).get("attachAttempts") == 0
                and (deny_json.get("counters") or {}).get("workerSpawnAttempts") == 0
            )
            steps.append(deny_step)
        setup_cmds = [
            ("live-framework-env-enable", [venv_python, "-m", "ew_framework", "env-enable", "--store", str(store_path), "--note", "mac_regression --mode live --owner-opt-in"]),
            ("live-framework-approve-identity", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(id_js), "--kind", "identity_probe"]),
            ("live-framework-approve-readonly-hook", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-readonly-hook", "--target", DOCK_BUNDLE_ID, "--module-path", str(hook_js), "--kind", "read_only_hook_probe"]),
            ("live-framework-approve-dylib-loader", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-native-dylib-loader", "--target", DOCK_BUNDLE_ID, "--module-path", str(dylib_js), "--kind", "native_dylib_probe"]),
            ("live-framework-approve-dylib-binary", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-native-identity-dylib", "--target", DOCK_BUNDLE_ID, "--module-path", str(dylib_bin), "--kind", "native_dylib_probe"]),
            ("live-framework-approve-zero-slot-probe", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot"]),
            ("live-framework-approve-zero-slot-dylib", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-zero-slot-dylib", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_dylib), "--kind", "dock_zero_slot"]),
        ]
        setup_ok = True
        for label, cmd in setup_cmds:
            st = run_step(label, cmd, cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True)
            steps.append(st)
            if not st["passed"]:
                setup_ok = False
                break
        if setup_ok:
            dzs_timeout = max(timeout_sec, 45.0)
            quad = [
                ("live-dock-identity", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(id_js), "--kind", "identity_probe", "--timeout", str(timeout_sec), "--output-dir", str(ev_out)], timeout_sec + 30),
                ("live-dock-readonly-hook", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-readonly-hook", "--target", DOCK_BUNDLE_ID, "--module-path", str(hook_js), "--kind", "read_only_hook_probe", "--timeout", str(timeout_sec), "--output-dir", str(ev_out)], timeout_sec + 30),
                ("live-dock-native-dylib", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-native-dylib-loader", "--target", DOCK_BUNDLE_ID, "--module-path", str(dylib_js), "--kind", "native_dylib_probe", "--dylib-module-id", "dock-native-identity-dylib", "--dylib-path", str(dylib_bin), "--timeout", str(timeout_sec), "--output-dir", str(ev_out)], timeout_sec + 30),
                ("live-dock-zero-slot", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib), "--dzs-mode", "verify-5-states", "--timeout", str(dzs_timeout), "--output-dir", str(ev_out)], dzs_timeout + 75),
            ]
            for label, cmd, step_timeout in quad:
                st = run_step(label, cmd, cwd=managed_dir, env=runtime_env, timeout=step_timeout, parse_json=True)
                if st.get("json"):
                    st["summary"] = _extract_probe_summary(st["json"])
                    if st["json"].get("completed") is not True:
                        st["passed"] = False
                steps.append(st)
    align_out = managed_dir / "build/zero-slot-fixture/alignment-evidence.json"
    align_step = run_step(
        "live-verify-alignment",
        [system_python, "Verification/ZeroSlotFixture/verify_alignment.py", "--out", str(align_out)],
        cwd=managed_dir, timeout=90,
    )
    if align_out.is_file():
        try:
            align_ev = json.loads(align_out.read_text(encoding="utf-8"))
            align_step["summary"] = {
                "ok": align_ev.get("ok"),
                "socketExistsAfterCleanup": align_ev.get("socketExistsAfterCleanup"),
                "stepCount": len(align_ev.get("steps") or {}),
                "evidenceFile": str(align_out),
            }
            if align_ev.get("ok") is not True or align_ev.get("socketExistsAfterCleanup") is not False:
                align_step["passed"] = False
        except Exception as exc:
            align_step["passed"] = False
            align_step["error"] = f"alignment evidence parse error: {exc}"
    steps.append(align_step)
    post_step = run_step("live-preflight-after", [managed_dir / "build/ew-preflight"], cwd=managed_dir, timeout=15, parse_json=True)
    steps.append(post_step)
    boot_after_step = run_step("live-bootargs-after", ["/usr/sbin/sysctl", "-n", "kern.bootargs"], cwd=managed_dir, timeout=10)
    steps.append(boot_after_step)
    ips_after = list_all_ips()
    caches_after = list_frida_tmp_caches()
    if post_step["passed"] and boot_after_step["passed"]:
        after_pf = post_step["json"]
        boot_after = boot_after_step["stdoutTail"].strip()
        sip_out = after_pf["observations"]["sip"].get("output", "")
        same_dock = all(before_pf["host"][k] == after_pf["host"][k] for k in IDENTITY_KEYS)
        sip_unchanged = before_pf["observations"]["sip"] == after_pf["observations"]["sip"]
        ar_enabled = after_pf["observations"]["authenticatedRoot"].get("state") == "enabled"
        ar_unchanged = before_pf["observations"]["authenticatedRoot"] == after_pf["observations"]["authenticatedRoot"]
        kext_enabled = "Kext Signing: enabled" in sip_out
        kip_enabled = "Kernel Integrity Protections: enabled" in sip_out
        bootargs_unchanged = boot_before == boot_after
        new_caches = sorted(set(caches_after) - set(caches_before))
        fw_ips, unrelated_ips = classify_new_ips(ips_before, ips_after)
        invariants = {
            "dockPidBefore": before_pf["host"]["pid"],
            "dockPidAfter": after_pf["host"]["pid"],
            "dockCdhash": after_pf["host"]["cdhash"],
            "sameDockProcessThroughout": same_dock,
            "authenticatedRootEnabled": ar_enabled,
            "authenticatedRootUnchanged": ar_unchanged,
            "kextSigningEnabled": kext_enabled,
            "kernelIntegrityEnabled": kip_enabled,
            "sipUnchanged": sip_unchanged,
            "bootargsBefore": boot_before,
            "bootargsAfter": boot_after,
            "bootargsUnchanged": bootargs_unchanged,
            "fridaCacheLeftoversBefore": caches_before,
            "fridaCacheLeftoversAfter": caches_after,
            "newFridaCacheLeftovers": new_caches,
            "newIpsReports": fw_ips,
            "unrelatedNewIpsReports": unrelated_ips,
            "allInvariantsPassed": (
                same_dock and ar_enabled and ar_unchanged and kext_enabled and kip_enabled
                and sip_unchanged and bootargs_unchanged and not new_caches and not caches_after and not fw_ips
            ),
        }
    return steps, invariants


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("sync", "offline", "fixture-daemon", "live"), default="offline")
    parser.add_argument("--sync-source", default=DEFAULT_SYNC_SOURCE)
    parser.add_argument("--managed-dir", type=Path, default=DEFAULT_MANAGED_DIR)
    parser.add_argument("--skip-sync", action="store_true")
    parser.add_argument("--clean-build", action="store_true")
    parser.add_argument("--venv", type=Path, default=DEFAULT_VENV)
    parser.add_argument("--owner-opt-in", action="store_true", help="Explicitly enable live Dock probes in --mode live")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args(argv)
    managed_dir = args.managed_dir.resolve()
    if managed_dir == FORBIDDEN_W1_DIR.resolve():
        sys.stderr.write(f"Refusing to write into W1 single-writer tree: {managed_dir}" + chr(10))
        return 2
    report = {
        "schemaVersion": 1,
        "mode": args.mode,
        "startedAtUTC": utc_now(),
        "managedDir": str(managed_dir),
        "syncSource": args.sync_source,
        "venv": str(args.venv),
        "steps": [],
        "invariants": {},
        "passed": False,
    }
    if args.mode == "sync" or not args.skip_sync:
        sync_step = sync_from_server(args.sync_source, managed_dir)
        report["steps"].append(sync_step)
        if not sync_step["passed"]:
            return _finish(report, args.report)
    if args.mode == "sync":
        report["passed"] = True
        return _finish(report, args.report)
    if args.clean_build and (managed_dir / "build").exists():
        shutil.rmtree(managed_dir / "build")
    venv_python = args.venv / "bin/python"
    if not venv_python.is_file():
        report["steps"].append({"name": "check-venv", "passed": False, "exitCode": 2, "error": f"Read-only venv python not found: {venv_python}"})
        return _finish(report, args.report)
    system_python = sys.executable
    caches_before_offline = list_frida_tmp_caches()
    offline_steps = run_offline_suite(managed_dir, venv_python, system_python)
    report["steps"].extend(offline_steps)
    caches_after_offline = list_frida_tmp_caches()
    new_offline_caches = sorted(set(caches_after_offline) - set(caches_before_offline))
    offline_ok = all(s["passed"] for s in offline_steps) and not new_offline_caches
    report["invariants"]["offlineNewFridaCacheLeftovers"] = new_offline_caches
    if args.mode == "offline":
        report["passed"] = offline_ok
        return _finish(report, args.report)
    if not offline_ok:
        report["passed"] = False
        return _finish(report, args.report)
    fd_steps, fd_inv = run_fixture_daemon_suite(managed_dir, venv_python)
    report["steps"].extend(fd_steps)
    report["invariants"].update(fd_inv)
    fd_ok = all(s["passed"] for s in fd_steps) and bool(fd_inv.get("fixtureDaemonInvariantsPassed"))
    if args.mode == "fixture-daemon":
        report["passed"] = fd_ok
        return _finish(report, args.report)
    if not fd_ok:
        report["passed"] = False
        return _finish(report, args.report)
    live_steps, live_invariants = run_live_suite(managed_dir, venv_python, system_python, args.owner_opt_in, args.timeout)
    report["steps"].extend(live_steps)
    report["invariants"].update(live_invariants)
    report["passed"] = all(s["passed"] for s in report["steps"]) and bool(live_invariants.get("allInvariantsPassed"))
    return _finish(report, args.report)


def _finish(report, report_path):
    report["finishedAtUTC"] = utc_now()
    for step in report["steps"]:
        if "json" in step and "summary" in step:
            del step["json"]
    text = json.dumps(report, indent=2, sort_keys=True) + chr(10)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(text, encoding="utf-8")
    print(text, end="", flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
