#!/usr/bin/env python3
"""Automated macOS regression runner for ExtensionWorkbench.

Regression modes:
- --mode sync: pull clean source tree to $EW_MANAGED_DIR (default ~/Developer/ExtensionWorkbench-managed)
- --mode offline: build the unsigned Manager and run offline unit/replay/SDK/policy/LaunchAgent/ewctl/hygiene/Frida/DockZeroSlot checks (zero Dock attach, zero Space switch)
- --mode fixture-daemon: offline suite + real ExecutableMemoryHost restart/reload/revoke daemon test (zero Dock attach)
- --mode live --owner-opt-in: non-disruptive live suite (offline + fixture-daemon + live fixture + default-deny + Dock quad + verify_multi_window_alignment + verify-complex-nondisruptive; zero Space switch, zero killall Dock)
- --mode live-desktop-spaces --owner-opt-in: off-peak Spaces + native fullscreen live suite via ew_framework (verify-spaces-fullscreen)
- --mode live-launchagent --owner-opt-in: isolated user LaunchAgent + controlled Dock restart P1->P2 auto-readmission + one-click rollback verification

Honors EW_FORBIDDEN_WRITE_DIR to guard any separate read-only working tree.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time

DEFAULT_SYNC_SOURCE = os.environ.get("EW_SYNC_SOURCE", "")
DEFAULT_MANAGED_DIR = Path(os.environ.get("EW_MANAGED_DIR") or (Path.home() / "Developer" / "ExtensionWorkbench-managed"))
DEFAULT_VENV = Path(os.environ.get("EW_VENV") or (Path(__file__).resolve().parents[1] / "build" / "frida-verify-venv"))
_FORBIDDEN_ENV = os.environ.get("EW_FORBIDDEN_WRITE_DIR", "").strip()
FORBIDDEN_WRITE_DIR = Path(_FORBIDDEN_ENV) if _FORBIDDEN_ENV else None
DOCK_BUNDLE_ID = "com.apple.dock"
FIXTURE_A_BUNDLE = "com.extensionworkbench.ZeroSlotFixture"
FIXTURE_B_BUNDLE = "com.extensionworkbench.ZeroSlotFixtureB"
LA_VERIFY_LABEL = "com.extensionworkbench.dock-watch-verify"
IDENTITY_KEYS = ("pid", "uid", "startSeconds", "startMicroseconds", "cdhash", "bundleVersion", "executablePath")
FRAMEWORK_IPS_TOKENS = ("dock", "frida", "ew-", "zeroslotfixture", "executablememoryhost", "harness_arm64e")
PROTECTED_DEFAULTS = frozenset({
    "com.apple.finder", "com.apple.dock", "com.apple.Terminal",
    "com.tencent.xinWeChat", "com.microsoft.edgemac", "com.tern.Tern",
    "com.tern.app", "so.stencil.tern", "com.googlecode.iterm2",
    "com.apple.systempreferences", "com.apple.SystemSettings",
})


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


def _manager_app_step(managed_dir, *, signed):
    if signed:
        # Independent goals in one parallel make could verify an absent or stale bundle.
        command = ["/bin/sh", "-c", "make manager-app && make verify-manager-app"]
        name = "live-build-and-verify-macfoundry-app"
    else:
        command = ["make", "manager-app-unsigned"]
        name = "macfoundry-app-build-unsigned"
    step = run_step(name, command, cwd=managed_dir, timeout=120)
    step["signingMode"] = "signed" if signed else "unsigned"
    return step


def run_offline_suite(managed_dir, venv_python, system_python):
    steps = []
    runtime_env = {**os.environ, "PYTHONPATH": str(managed_dir / "Runtime")}
    py_files = sorted(
        [str(p) for p in (managed_dir / "Runtime" / "ew_framework").glob("*.py")]
        + [
            str(managed_dir / "Scripts" / "mac_regression.py"),
            str(managed_dir / "Scripts" / "package_release.py"),
            str(managed_dir / "Modules" / "WindowEnhancer" / "verify_window_enhancer.py"),
            str(managed_dir / "Tests" / "test_runtime_admission.py"),
            str(managed_dir / "Tests" / "test_runtime_daemon.py"),
            str(managed_dir / "Tests" / "test_sdk_contract.py"),
            str(managed_dir / "Tests" / "test_sdk_v1_hooks.py"),
            str(managed_dir / "Tests" / "test_menubar_app.py"),
            str(managed_dir / "Tests" / "test_launchagent_and_policy.py"),
            str(managed_dir / "Tests" / "test_ewctl_and_debounce.py"),
            str(managed_dir / "Tests" / "test_module_toolchain.py"),
            str(managed_dir / "Tests" / "test_packaging.py"),
            str(managed_dir / "Tests" / "test_oss_hygiene.py"),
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
        "sdk-v1-hooks-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_sdk_v1_hooks.py", "-v"],
        cwd=managed_dir, timeout=180,
    ))
    steps.append(run_step(
        "zero-slot-fixture-build-and-codesign",
        [
            "/bin/sh", "-c",
            "make zero-slot-fixture && /usr/bin/codesign --verify --strict --deep --verbose=2 build/zero-slot-fixture/ZeroSlotFixture.app && /usr/bin/codesign --verify --strict --deep --verbose=2 build/zero-slot-fixture/ZeroSlotFixtureB.app && /usr/bin/codesign --verify --strict --verbose=2 build/zero-slot-fixture/DockTileInspector",
        ],
        cwd=managed_dir, timeout=90,
    ))
    dzs_step = run_step(
        "dock-zero-slot-build-and-codesign",
        [
            "/bin/sh", "-c",
            "make dock-zero-slot && /usr/bin/file build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib && /usr/bin/codesign --verify --strict --verbose=2 build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib && /usr/bin/codesign --verify --strict --verbose=2 build/dock-zero-slot/mc-controls && ! /usr/bin/otool -l build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib | /usr/bin/grep -qE '__objc_(classlist|catlist|protolist|nlclslist)'",
        ],
        cwd=managed_dir, timeout=90,
    )
    if dzs_step["passed"] and "arm64e" not in dzs_step["stdoutTail"]:
        dzs_step["passed"] = False
        dzs_step["error"] = "Built DockZeroSlot dylib is not arm64e"
    steps.append(dzs_step)
    steps.append(run_step(
        "dock-zero-slot-module-verify",
        ["/bin/sh", "-c", "make -C Modules/DockZeroSlot && make -C Modules/DockZeroSlot verify"],
        cwd=managed_dir, timeout=90,
    ))
    steps.append(run_step(
        "window-enhancer-build-and-verify",
        ["/bin/sh", "-c", "make -C Modules/WindowEnhancer && make -C Modules/WindowEnhancer verify"],
        cwd=managed_dir, timeout=90,
    ))
    steps.append(_manager_app_step(managed_dir, signed=False))
    steps.append(run_step(
        "menubar-app-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_menubar_app.py", "-v"],
        cwd=managed_dir, env=runtime_env, timeout=180,
    ))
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
        "ewctl-and-debounce-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_ewctl_and_debounce.py", "-v"],
        cwd=managed_dir, env=runtime_env, timeout=60,
    ))
    steps.append(run_step(
        "module-toolchain-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_module_toolchain.py", "-v"],
        cwd=managed_dir, env=runtime_env, timeout=180,
    ))
    steps.append(run_step(
        "release-packaging-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_packaging.py", "-v"],
        cwd=managed_dir, timeout=180,
    ))
    steps.append(run_step(
        "oss-hygiene-guard-tests",
        [system_python, "-m", "unittest", "discover", "-s", "Tests", "-p", "test_oss_hygiene.py", "-v"],
        cwd=managed_dir, timeout=30,
    ))
    steps.append(run_step(
        "ewctl-and-service-wrapper-check",
        ["/bin/sh", "-c", "test -L Scripts/ewctl && bash -n Scripts/macfoundry && bash Scripts/macfoundry --help >/dev/null && bash -n Scripts/ewctl && bash Scripts/ewctl --help >/dev/null"],
        cwd=managed_dir, timeout=15,
    ))
    steps.append(run_step(
        "frida-18-boundary-unit-tests",
        [venv_python, "-m", "unittest", "discover", "-s", "Verification/Frida", "-p", "test_dock_*.py", "-v"],
        cwd=managed_dir, timeout=90,
    ))
    steps.append(run_step(
        "dock-zero-slot-14-boundary-tests",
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
        "mode": evidence.get("mode"),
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
    if "finalSpaceTopology" in evidence:
        out["finalSpaceTopology"] = evidence.get("finalSpaceTopology")
    if "dockZeroSlotEvidenceFile" in evidence:
        out["dockZeroSlotEvidenceFile"] = evidence.get("dockZeroSlotEvidenceFile")
    return out


def _build_post_invariants(before_pf, after_pf, boot_before, boot_after, caches_before, caches_after, ips_before, ips_after, expect_same_dock=True):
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
    dock_ok = same_dock if expect_same_dock else (after_pf["host"].get("originalSystemDockVerified") is True and after_pf["host"]["pid"] != before_pf["host"]["pid"])
    return {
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
            dock_ok and ar_enabled and ar_unchanged and kext_enabled and kip_enabled
            and sip_unchanged and bootargs_unchanged and not new_caches and not caches_after and not fw_ips
        ),
    }


def run_live_suite(managed_dir, venv_python, system_python, owner_opt_in, timeout_sec):
    steps = []
    invariants = {}
    if not owner_opt_in:
        steps.append({"name": "live-owner-opt-in-guard", "passed": False, "exitCode": 2, "error": "--mode live requires explicit --owner-opt-in"})
        return steps, invariants
    build_steps = _ensure_live_binaries(managed_dir)
    steps.extend(build_steps)
    if not all(s["passed"] for s in build_steps):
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
    dzs_sdk_js = managed_dir / "Modules/DockZeroSlot/DockZeroSlotProbe.js"
    we_js = managed_dir / "Modules/WindowEnhancer/WindowEnhancerProbe.js"
    we_dylib = managed_dir / "build/window-enhancer/libew_window_enhancer.dylib"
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
            ("live-framework-approve-zero-slot-sdk-probe", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-zero-slot-sdk-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_sdk_js), "--kind", "dock_zero_slot"]),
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
            complex_timeout = max(timeout_sec, 90.0)
            runs = [
                ("live-dock-identity", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-identity", "--target", DOCK_BUNDLE_ID, "--module-path", str(id_js), "--kind", "identity_probe", "--timeout", str(timeout_sec), "--output-dir", str(ev_out)], timeout_sec + 30),
                ("live-dock-readonly-hook", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-readonly-hook", "--target", DOCK_BUNDLE_ID, "--module-path", str(hook_js), "--kind", "read_only_hook_probe", "--timeout", str(timeout_sec), "--output-dir", str(ev_out)], timeout_sec + 30),
                ("live-dock-native-dylib", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-native-dylib-loader", "--target", DOCK_BUNDLE_ID, "--module-path", str(dylib_js), "--kind", "native_dylib_probe", "--dylib-module-id", "dock-native-identity-dylib", "--dylib-path", str(dylib_bin), "--timeout", str(timeout_sec), "--output-dir", str(ev_out)], timeout_sec + 30),
                ("live-dock-zero-slot", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib), "--dzs-mode", "verify-5-states", "--timeout", str(dzs_timeout), "--output-dir", str(ev_out)], dzs_timeout + 75),
                ("live-dock-zero-slot-sdk-v1", [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-sdk-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_sdk_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib), "--dzs-mode", "verify-5-states", "--timeout", str(dzs_timeout), "--output-dir", str(ev_out)], dzs_timeout + 75),
            ]
            for label, cmd, step_timeout in runs:
                st = run_step(label, cmd, cwd=managed_dir, env=runtime_env, timeout=step_timeout, parse_json=True)
                if st.get("json"):
                    st["summary"] = _extract_probe_summary(st["json"])
                    if st["json"].get("completed") is not True:
                        st["passed"] = False
                steps.append(st)
            multi_out = managed_dir / "build/zero-slot-fixture/multi-window-alignment-evidence.json"
            multi_step = run_step(
                "live-verify-multi-window-alignment",
                [system_python, "Verification/ZeroSlotFixture/verify_multi_window_alignment.py", "--out", str(multi_out)],
                cwd=managed_dir, timeout=120,
            )
            if multi_out.is_file():
                try:
                    mev = json.loads(multi_out.read_text(encoding="utf-8"))
                    socks = mev.get("socketsAfterCleanup") or {}
                    clean_socks = not any(socks.values())
                    multi_step["summary"] = {"ok": mev.get("ok"), "socketsClean": clean_socks, "scenarios": sorted((mev.get("scenarios") or {}).keys()), "evidenceFile": str(multi_out)}
                    if mev.get("ok") is not True or not clean_socks:
                        multi_step["passed"] = False
                except Exception as exc:
                    multi_step["passed"] = False
                    multi_step["error"] = f"multi-window alignment parse error: {exc}"
            steps.append(multi_step)
            complex_step = run_step(
                "live-dock-complex-nondisruptive",
                [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib), "--dzs-mode", "verify-complex-nondisruptive", "--policy-mode", "all-non-pinned", "--timeout", str(complex_timeout), "--output-dir", str(ev_out)],
                cwd=managed_dir, env=runtime_env, timeout=complex_timeout + 90, parse_json=True,
            )
            if complex_step.get("json"):
                complex_step["summary"] = _extract_probe_summary(complex_step["json"])
                if complex_step["json"].get("completed") is not True:
                    complex_step["passed"] = False
            steps.append(complex_step)
            edge_out = managed_dir / "build/zero-slot-fixture/edge-alignment-evidence.json"
            edge_step = run_step(
                "live-verify-edge-alignment",
                [system_python, "Verification/ZeroSlotFixture/verify_edge_alignment.py", "--out", str(edge_out)],
                cwd=managed_dir, timeout=120,
            )
            if edge_out.is_file():
                try:
                    eev = json.loads(edge_out.read_text(encoding="utf-8"))
                    socks = eev.get("socketsAfterCleanup") or {}
                    clean_socks = not any(socks.values())
                    edge_step["summary"] = {"ok": eev.get("ok"), "socketsClean": clean_socks, "scenarios": sorted((eev.get("scenarios") or {}).keys()), "evidenceFile": str(edge_out)}
                    if eev.get("ok") is not True or not clean_socks:
                        edge_step["passed"] = False
                except Exception as exc:
                    edge_step["passed"] = False
                    edge_step["error"] = f"edge alignment parse error: {exc}"
            steps.append(edge_step)
            edges_timeout = max(timeout_sec, 120.0)
            everyday_step = run_step(
                "live-dock-everyday-edges",
                [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib), "--dzs-mode", "verify-everyday-edges", "--policy-mode", "all-non-pinned", "--hide-debounce-ms", "250", "--timeout", str(edges_timeout), "--output-dir", str(ev_out)],
                cwd=managed_dir, env=runtime_env, timeout=edges_timeout + 90, parse_json=True,
            )
            if everyday_step.get("json"):
                everyday_step["summary"] = _extract_probe_summary(everyday_step["json"])
                if everyday_step["json"].get("completed") is not True:
                    everyday_step["passed"] = False
            steps.append(everyday_step)
            import hashlib as _hashlib
            we_build = run_step(
                "live-build-window-enhancer",
                ["make", "-C", "Modules/WindowEnhancer"],
                cwd=managed_dir, timeout=90,
            )
            steps.append(we_build)
            if we_build["passed"] and we_dylib.is_file() and we_js.is_file():
                we_probe_sha = _hashlib.sha256(we_js.read_bytes()).hexdigest()
                we_dylib_sha = _hashlib.sha256(we_dylib.read_bytes()).hexdigest()
                we_step = run_step(
                    "live-window-enhancer",
                    [
                        venv_python, "Modules/WindowEnhancer/verify_window_enhancer.py",
                        "--owner-opt-in",
                        "--approve-probe-sha256", we_probe_sha,
                        "--approve-dylib-sha256", we_dylib_sha,
                    ],
                    cwd=managed_dir, timeout=120, parse_json=True,
                )
                if we_step.get("json"):
                    we_j = we_step["json"]
                    we_step["summary"] = {
                        "completed": we_j.get("completed"),
                        "targetBundleId": we_j.get("targetBundleId"),
                        "evidenceFile": we_j.get("evidenceFile"),
                        "probeSHA256": we_j.get("probeSHA256"),
                        "dylibSHA256": we_j.get("dylibSHA256"),
                    }
                    if we_j.get("completed") is not True:
                        we_step["passed"] = False
                steps.append(we_step)
            app_build = _manager_app_step(managed_dir, signed=True)
            steps.append(app_build)
            if app_build["passed"]:
                app = managed_dir / "build/manager-app/MacFoundry.app"
                with (app / "Contents/Info.plist").open("rb") as handle:
                    release = "v" + plistlib.load(handle)["CFBundleShortVersionString"]
                rel_dir = managed_dir / f"build/release-{release}"
                pkg_step = run_step(
                    f"live-package-{release}-with-app",
                    [
                        system_python, "Scripts/package_release.py",
                        "--version", release,
                        "--output-dir", str(rel_dir),
                        "--include-app", str(app),
                        "--json",
                    ],
                    cwd=managed_dir, timeout=180, parse_json=True,
                )
                if pkg_step.get("json"):
                    pj = pkg_step["json"]
                    dmg_j = pj.get("dmg") or {}
                    pkg_step["summary"] = {
                        "version": pj.get("version"),
                        "tarballName": (pj.get("tarball") or {}).get("name"),
                        "tarballSha256": (pj.get("tarball") or {}).get("sha256"),
                        "dmgCreated": dmg_j.get("created"),
                        "dmgVerified": dmg_j.get("verified"),
                        "dmgSha256": dmg_j.get("sha256"),
                        "includedApp": (pj.get("stage") or {}).get("includedApp"),
                        "rubySyntaxOk": (pj.get("rubySyntaxCheck") or {}).get("ok"),
                    }
                    if not (dmg_j.get("created") and dmg_j.get("verified") and (pj.get("rubySyntaxCheck") or {}).get("ok")):
                        pkg_step["passed"] = False
                steps.append(pkg_step)
                if pkg_step["passed"]:
                    steps.append(run_step(
                        f"live-verify-{release}-sha256sums",
                        ["/usr/bin/shasum", "-a", "256", "-c", "SHA256SUMS.txt"],
                        cwd=rel_dir, timeout=30,
                    ))
    post_step = run_step("live-preflight-after", [managed_dir / "build/ew-preflight"], cwd=managed_dir, timeout=15, parse_json=True)
    steps.append(post_step)
    boot_after_step = run_step("live-bootargs-after", ["/usr/sbin/sysctl", "-n", "kern.bootargs"], cwd=managed_dir, timeout=10)
    steps.append(boot_after_step)
    ips_after = list_all_ips()
    caches_after = list_frida_tmp_caches()
    if post_step["passed"] and boot_after_step["passed"]:
        invariants = _build_post_invariants(before_pf, post_step["json"], boot_before, boot_after_step["stdoutTail"].strip(), caches_before, caches_after, ips_before, ips_after, expect_same_dock=True)
    return steps, invariants


def _ensure_live_binaries(managed_dir):
    return [
        run_step("ensure-core-binaries", ["make", "preflight", "dock-observer", "zero-slot-fixture", "dock-zero-slot"], cwd=managed_dir, timeout=120),
        run_step("ensure-frida-probes", ["make", "-f", "Verification/Frida/build.mk", "build/frida-verification/TaskPortProbe", "build/frida-verification/DockHealthProbe"], cwd=managed_dir, timeout=90),
    ]


def run_live_desktop_spaces_suite(managed_dir, venv_python, owner_opt_in, timeout_sec):
    steps = []
    invariants = {}
    if not owner_opt_in:
        steps.append({"name": "live-spaces-owner-opt-in-guard", "passed": False, "exitCode": 2, "error": "--mode live-desktop-spaces requires explicit --owner-opt-in"})
        return steps, invariants
    build_steps = _ensure_live_binaries(managed_dir)
    steps.extend(build_steps)
    if not all(s["passed"] for s in build_steps):
        return steps, invariants
    ips_before = list_all_ips()
    caches_before = list_frida_tmp_caches()
    pre_step = run_step("spaces-preflight-before", [managed_dir / "build/ew-preflight"], cwd=managed_dir, timeout=15, parse_json=True)
    steps.append(pre_step)
    boot_before_step = run_step("spaces-bootargs-before", ["/usr/sbin/sysctl", "-n", "kern.bootargs"], cwd=managed_dir, timeout=10)
    steps.append(boot_before_step)
    if not pre_step["passed"] or not boot_before_step["passed"]:
        return steps, invariants
    before_pf = pre_step["json"]
    boot_before = boot_before_step["stdoutTail"].strip()
    runtime_env = {**os.environ, "PYTHONPATH": str(managed_dir / "Runtime")}
    dzs_js = managed_dir / "Verification/DockZeroSlot/DockZeroSlotProbe.js"
    dzs_dylib = managed_dir / "build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib"
    ev_out = managed_dir / "build/framework-live-evidence"
    ev_out.mkdir(parents=True, exist_ok=True)
    spaces_timeout = max(timeout_sec, 120.0)
    with tempfile.TemporaryDirectory(prefix="ew-spaces-store-") as tmp_dir:
        store_path = Path(tmp_dir) / "admission.json"
        deny_step = run_step(
            "spaces-default-deny",
            [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib), "--dzs-mode", "verify-spaces-fullscreen"],
            cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True,
        )
        dj = deny_step.get("json") or {}
        deny_step["passed"] = deny_step["exitCode"] == 1 and dj.get("admitted") is False and (dj.get("worker") or {}).get("attachAttempts") == 0
        steps.append(deny_step)
        for label, cmd in (
            ("spaces-env-enable", [venv_python, "-m", "ew_framework", "env-enable", "--store", str(store_path), "--note", "mac_regression --mode live-desktop-spaces"]),
            ("spaces-approve-probe", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot"]),
            ("spaces-approve-dylib", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-zero-slot-dylib", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_dylib), "--kind", "dock_zero_slot"]),
        ):
            steps.append(run_step(label, cmd, cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True))
        sp_step = run_step(
            "live-verify-spaces-fullscreen",
            [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib), "--dzs-mode", "verify-spaces-fullscreen", "--policy-mode", "all-non-pinned", "--timeout", str(spaces_timeout), "--output-dir", str(ev_out)],
            cwd=managed_dir, env=runtime_env, timeout=spaces_timeout + 120, parse_json=True,
        )
        if sp_step.get("json"):
            sp_step["summary"] = _extract_probe_summary(sp_step["json"])
            topo = sp_step["json"].get("finalSpaceTopology")
            if sp_step["json"].get("completed") is not True or topo != [1]:
                sp_step["passed"] = False
        steps.append(sp_step)
    post_step = run_step("spaces-preflight-after", [managed_dir / "build/ew-preflight"], cwd=managed_dir, timeout=15, parse_json=True)
    steps.append(post_step)
    boot_after_step = run_step("spaces-bootargs-after", ["/usr/sbin/sysctl", "-n", "kern.bootargs"], cwd=managed_dir, timeout=10)
    steps.append(boot_after_step)
    ips_after = list_all_ips()
    caches_after = list_frida_tmp_caches()
    if post_step["passed"] and boot_after_step["passed"]:
        invariants = _build_post_invariants(before_pf, post_step["json"], boot_before, boot_after_step["stdoutTail"].strip(), caches_before, caches_after, ips_before, ips_after, expect_same_dock=True)
    return steps, invariants


def _poll_until(fn, predicate, timeout=15.0, interval=0.2):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = fn()
            if predicate(last):
                return True, last
        except Exception as exc:
            last = {"pollError": f"{type(exc).__name__}: {exc}"}
        time.sleep(interval)
    return False, last


def _inspect_dock_tile(inspector_bin, bundle_id):
    res = subprocess.run([str(inspector_bin), "--bundle-id", bundle_id, "--summary", "--compact"], capture_output=True, text=True, timeout=8)
    if res.returncode != 0:
        raise RuntimeError(f"DockTileInspector failed ({res.returncode}): {res.stderr.strip()}")
    return json.loads(res.stdout)


def _wait_dock_settled(inspector_bin, bundle_id, expected_pid, expected_present, timeout=10.0):
    deadline = time.monotonic() + timeout
    last = None
    prev_w = None
    stable = 0
    while time.monotonic() < deadline:
        try:
            cur = _inspect_dock_tile(inspector_bin, bundle_id)
            last = cur
            if cur.get("dockPid") == expected_pid and cur.get("slotPresent") is expected_present:
                w = float((cur.get("axListFrame") or {}).get("width", 0.0))
                if prev_w is not None and abs(w - prev_w) < 1.0:
                    stable += 1
                    if stable >= 2:
                        return True, cur
                else:
                    stable = 0
                prev_w = w
            else:
                prev_w = None
                stable = 0
        except Exception as exc:
            last = {"pollError": f"{type(exc).__name__}: {exc}"}
            prev_w = None
            stable = 0
        time.sleep(0.2)
    return False, last


def _list_unrelated_running_apps():
    jxa = "ObjC.import('AppKit'); const s = new Set(); for (const a of ObjC.unwrap($.NSWorkspace.sharedWorkspace.runningApplications)) { if (Number(a.activationPolicy) === 0 && a.bundleIdentifier) s.add(ObjC.unwrap(a.bundleIdentifier)); } JSON.stringify([...s].sort());"
    res = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", jxa], capture_output=True, text=True, timeout=10)
    if res.returncode != 0:
        return []
    try:
        apps = json.loads(res.stdout.strip())
    except Exception:
        return []
    skip = set(PROTECTED_DEFAULTS) | {FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE}
    return [b for b in apps if isinstance(b, str) and b not in skip and "." in b]


def run_live_launchagent_suite(managed_dir, venv_python, system_python, owner_opt_in):
    steps = []
    invariants = {}
    if not owner_opt_in:
        steps.append({"name": "launchagent-owner-opt-in-guard", "passed": False, "exitCode": 2, "error": "--mode live-launchagent requires explicit --owner-opt-in"})
        return steps, invariants
    build_steps = _ensure_live_binaries(managed_dir)
    steps.extend(build_steps)
    if not all(s["passed"] for s in build_steps):
        return steps, invariants
    ips_before = list_all_ips()
    caches_before = list_frida_tmp_caches()
    pre_step = run_step("la-preflight-before", [managed_dir / "build/ew-preflight"], cwd=managed_dir, timeout=15, parse_json=True)
    steps.append(pre_step)
    boot_before_step = run_step("la-bootargs-before", ["/usr/sbin/sysctl", "-n", "kern.bootargs"], cwd=managed_dir, timeout=10)
    steps.append(boot_before_step)
    if not pre_step["passed"] or not boot_before_step["passed"]:
        return steps, invariants
    before_pf = pre_step["json"]
    boot_before = boot_before_step["stdoutTail"].strip()
    p1 = before_pf["host"]["pid"]
    p2 = None
    runtime_env = {**os.environ, "PYTHONPATH": str(managed_dir / "Runtime")}
    dzs_js = managed_dir / "Verification/DockZeroSlot/DockZeroSlotProbe.js"
    dzs_dylib = managed_dir / "build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib"
    obs_bin = managed_dir / "build/dock-space-observer/space-observer"
    inspector_bin = managed_dir / "build/zero-slot-fixture/DockTileInspector"
    fixture_ctl = managed_dir / "Verification/ZeroSlotFixture/zero_slot_fixture_ctl.py"
    svc_cmd_base = [venv_python, "-m", "ew_framework", "service"]
    plist_path = Path.home() / "Library/LaunchAgents" / f"{LA_VERIFY_LABEL}.plist"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    work_dir = managed_dir / "build" / f"launchagent-verify-{stamp}"
    work_dir.mkdir(parents=True, exist_ok=True)
    store_path = work_dir / "admission.json"
    policy_path = work_dir / "zero_slot_policy.json"
    state_dir = work_dir / "state"
    log_dir = work_dir / "logs"
    svc_common = [
        "--repo-root", str(managed_dir),
        "--label", LA_VERIFY_LABEL,
        "--python", str(venv_python),
        "--store", str(store_path),
        "--policy-file", str(policy_path),
        "--state-dir", str(state_dir),
        "--log-dir", str(log_dir),
        "--module-path", str(dzs_js),
        "--dylib-path", str(dzs_dylib),
        "--space-observer", str(obs_bin),
        "--interval", "0.25",
    ]
    # Pre-clean any stale isolated LaunchAgent or ZeroSlotFixture before starting.
    subprocess.run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{LA_VERIFY_LABEL}"], capture_output=True, text=True, timeout=10)
    if plist_path.exists():
        plist_path.unlink()
    subprocess.run([system_python, str(fixture_ctl), "quit"], cwd=str(managed_dir), capture_output=True, text=True, timeout=10)

    unrelated_running = _list_unrelated_running_apps()
    la_metrics = {"dockPidP1": p1, "unrelatedExcludedCount": len(unrelated_running), "unrelatedExcluded": unrelated_running}
    fixture_started = False
    try:
        # (a) Policy + dual-gate SHA-256 approvals in isolated temp store.
        policy_cmd = [venv_python, "-m", "ew_framework", "policy-set", "--policy-file", str(policy_path), "--mode", "all_non_pinned", "--protect-defaults", "true"]
        for bid in unrelated_running:
            policy_cmd.extend(["--add-exclude", bid])
        setup = [
            ("la-policy-set", policy_cmd),
            ("la-env-enable", [venv_python, "-m", "ew_framework", "env-enable", "--store", str(store_path), "--note", "M4B live-launchagent verify"]),
            ("la-approve-probe", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot"]),
            ("la-approve-dylib", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-zero-slot-dylib", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_dylib), "--kind", "dock_zero_slot"]),
        ]
        for label, cmd in setup:
            st = run_step(label, cmd, cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True)
            steps.append(st)
            if not st["passed"]:
                raise RuntimeError(f"{label} failed")

        # (b) service install + plutil -lint + service start + wait loaded on P1.
        inst_step = run_step("la-service-install", [*svc_cmd_base, "install", *svc_common], cwd=managed_dir, env=runtime_env, timeout=20, parse_json=True)
        if inst_step.get("json"):
            ij = inst_step["json"]
            inst_step["summary"] = {"installed": ij.get("installed"), "plutilLintExitCode": ij.get("plutilLintExitCode"), "plistPath": ij.get("plistPath")}
            if ij.get("installed") is not True or ij.get("plutilLintExitCode") != 0 or not plist_path.is_file():
                inst_step["passed"] = False
        steps.append(inst_step)
        if not inst_step["passed"]:
            raise RuntimeError("la-service-install failed")

        start_step = run_step("la-service-start", [*svc_cmd_base, "start", *svc_common, "--wait-ready", "12"], cwd=managed_dir, env=runtime_env, timeout=30, parse_json=True)
        steps.append(start_step)
        if not start_step["passed"]:
            raise RuntimeError("la-service-start failed")

        def _svc_status():
            r = subprocess.run([*svc_cmd_base, "status", *svc_common], cwd=str(managed_dir), env=runtime_env, capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                raise RuntimeError(r.stderr.strip())
            return json.loads(r.stdout)

        ok_p1, st_p1 = _poll_until(
            _svc_status,
            lambda s: (s.get("launchctl") or {}).get("loaded") is True and (s.get("daemon") or {}).get("loaded") is True and (s.get("daemon") or {}).get("watchedDockPid") == p1,
            timeout=15.0, interval=0.25,
        )
        steps.append({"name": "la-wait-loaded-on-p1", "passed": ok_p1, "exitCode": 0 if ok_p1 else 1, "summary": {"watchedDockPid": ((st_p1 or {}).get("daemon") or {}).get("watchedDockPid"), "loaded": ((st_p1 or {}).get("daemon") or {}).get("loaded"), "daemonPid": ((st_p1 or {}).get("launchctl") or {}).get("pid"), "lastError": ((st_p1 or {}).get("daemon") or {}).get("lastError")}})
        if not ok_p1:
            raise RuntimeError(f"LaunchAgent did not load onto Dock P1={p1}: {st_p1}")
        la_metrics["daemonPid"] = (st_p1.get("launchctl") or {}).get("pid")

        # (c) Start ZeroSlotFixture (0 windows) -> verify auto-collapse + open/close width delta on P1.
        f_start = run_step("la-fixture-start", [system_python, str(fixture_ctl), "start"], cwd=managed_dir, timeout=15, parse_json=True)
        steps.append(f_start)
        if not f_start["passed"]:
            raise RuntimeError("la-fixture-start failed")
        fixture_started = True
        ok_hid1, st_col1 = _poll_until(_svc_status, lambda s: FIXTURE_A_BUNDLE in ((s.get("daemon") or {}).get("hiddenBundles") or []), timeout=10.0, interval=0.2)
        ok_col1, dock_col1 = _wait_dock_settled(inspector_bin, FIXTURE_A_BUNDLE, p1, False, timeout=10.0)
        ok_col1 = ok_col1 and ok_hid1
        hidden_p1 = ((st_col1 or {}).get("daemon") or {}).get("hiddenBundles") or []
        protected_leaked_p1 = sorted(set(hidden_p1) & PROTECTED_DEFAULTS)
        ok_p1_open_cmd = run_step("la-p1-open-window", [system_python, str(fixture_ctl), "open-window", "--id", "w1"], cwd=managed_dir, timeout=15, parse_json=True)
        steps.append(ok_p1_open_cmd)
        ok_open1, dock_open1 = _wait_dock_settled(inspector_bin, FIXTURE_A_BUNDLE, p1, True, timeout=10.0)
        ok_p1_close_cmd = run_step("la-p1-close-windows", [system_python, str(fixture_ctl), "close-windows"], cwd=managed_dir, timeout=15, parse_json=True)
        steps.append(ok_p1_close_cmd)
        ok_col1b, dock_col1b = _wait_dock_settled(inspector_bin, FIXTURE_A_BUNDLE, p1, False, timeout=10.0)
        w_open1 = (dock_open1 or {}).get("axListFrame", {}).get("width", 0.0)
        w_col1b = (dock_col1b or {}).get("axListFrame", {}).get("width", 0.0)
        p1_delta = round(w_col1b - w_open1, 2)
        p1_ok = ok_col1 and ok_open1 and ok_col1b and (not protected_leaked_p1) and (FIXTURE_A_BUNDLE in hidden_p1) and (p1_delta <= -32.0)
        steps.append({"name": "la-p1-zero-slot-collapse-verify", "passed": p1_ok, "exitCode": 0 if p1_ok else 1, "summary": {"dockPid": p1, "hiddenBundles": hidden_p1, "protectedHidden": protected_leaked_p1, "openWidthPx": w_open1, "collapsedWidthPx": w_col1b, "widthDeltaPx": p1_delta}})
        la_metrics["p1WidthDeltaPx"] = p1_delta
        if not p1_ok:
            raise RuntimeError(f"P1 collapse verification failed: delta={p1_delta} hidden={hidden_p1}")

        # (d) Controlled Dock restart: kill -TERM P1 -> launchd spawns P2 != P1 -> auto-readmission.
        kill_step = run_step("la-controlled-dock-restart-term-p1", ["/bin/kill", "-TERM", str(p1)], cwd=managed_dir, timeout=5)
        steps.append(kill_step)
        if not kill_step["passed"]:
            raise RuntimeError(f"Failed to send SIGTERM to Dock P1={p1}")
        def _pf_live():
            r = subprocess.run([str(managed_dir / "build/ew-preflight")], capture_output=True, text=True, timeout=10)
            return json.loads(r.stdout) if r.returncode == 0 else None
        ok_new_dock, pf_p2 = _poll_until(_pf_live, lambda pf: isinstance(pf, dict) and (pf.get("host") or {}).get("originalSystemDockVerified") is True and (pf.get("host") or {}).get("pid") != p1, timeout=15.0, interval=0.25)
        if not ok_new_dock:
            raise RuntimeError(f"New original Apple Dock did not appear after SIGTERM P1={p1}: {pf_p2}")
        p2 = pf_p2["host"]["pid"]
        la_metrics["dockPidP2"] = p2
        ok_readmit, st_p2 = _poll_until(
            _svc_status,
            lambda s: (s.get("launchctl") or {}).get("loaded") is True and (s.get("daemon") or {}).get("loaded") is True and (s.get("daemon") or {}).get("watchedDockPid") == p2 and (s.get("daemon") or {}).get("restartReadmissionCount", 0) >= 1,
            timeout=20.0, interval=0.25,
        )
        steps.append({"name": "la-p2-auto-readmission", "passed": ok_readmit, "exitCode": 0 if ok_readmit else 1, "summary": {"dockPidP1": p1, "dockPidP2": p2, "watchedDockPid": ((st_p2 or {}).get("daemon") or {}).get("watchedDockPid"), "restartReadmissionCount": ((st_p2 or {}).get("daemon") or {}).get("restartReadmissionCount"), "loaded": ((st_p2 or {}).get("daemon") or {}).get("loaded"), "lastError": ((st_p2 or {}).get("daemon") or {}).get("lastError")}})
        la_metrics["restartReadmissionCount"] = ((st_p2 or {}).get("daemon") or {}).get("restartReadmissionCount")
        if not ok_readmit:
            raise RuntimeError(f"LaunchAgent did not auto-readmit onto Dock P2={p2}: {st_p2}")

        # Verify ZeroSlotFixture (still 0 windows) auto-collapses on P2, restores on open-window, collapses again on close-windows.
        ok_hid2, _ = _poll_until(_svc_status, lambda s: FIXTURE_A_BUNDLE in ((s.get("daemon") or {}).get("hiddenBundles") or []), timeout=12.0, interval=0.25)
        ok_p2_col, dock_p2_col = _wait_dock_settled(inspector_bin, FIXTURE_A_BUNDLE, p2, False, timeout=12.0)
        ok_p2_col = ok_p2_col and ok_hid2
        steps.append(run_step("la-p2-open-window", [system_python, str(fixture_ctl), "open-window", "--id", "w1"], cwd=managed_dir, timeout=15, parse_json=True))
        ok_p2_open, dock_p2_open = _wait_dock_settled(inspector_bin, FIXTURE_A_BUNDLE, p2, True, timeout=10.0)
        steps.append(run_step("la-p2-close-windows", [system_python, str(fixture_ctl), "close-windows"], cwd=managed_dir, timeout=15, parse_json=True))
        ok_p2_col2, dock_p2_col2 = _wait_dock_settled(inspector_bin, FIXTURE_A_BUNDLE, p2, False, timeout=10.0)
        st_p2_hidden = _svc_status()
        hidden_p2 = (st_p2_hidden.get("daemon") or {}).get("hiddenBundles") or []
        protected_leaked_p2 = sorted(set(hidden_p2) & PROTECTED_DEFAULTS)
        w_p2_open = (dock_p2_open or {}).get("axListFrame", {}).get("width", 0.0)
        w_p2_col2 = (dock_p2_col2 or {}).get("axListFrame", {}).get("width", 0.0)
        p2_delta = round(w_p2_col2 - w_p2_open, 2)
        p2_ok = ok_p2_col and ok_p2_open and ok_p2_col2 and (not protected_leaked_p2) and (p2_delta <= -32.0)
        steps.append({"name": "la-p2-zero-slot-cycle-verify", "passed": p2_ok, "exitCode": 0 if p2_ok else 1, "summary": {"dockPidP2": p2, "autoCollapsedOnP2": ok_p2_col, "restoredOnOpen": ok_p2_open, "recollapsedOnClose": ok_p2_col2, "hiddenBundles": hidden_p2, "protectedHidden": protected_leaked_p2, "openWidthPx": w_p2_open, "collapsedWidthPx": w_p2_col2, "widthDeltaPx": p2_delta}})
        la_metrics["p2WidthDeltaPx"] = p2_delta
        if not p2_ok:
            raise RuntimeError(f"P2 zero-slot cycle failed: col={ok_p2_col} open={ok_p2_open} col2={ok_p2_col2} delta={p2_delta}")

        # (e) One-click service rollback -> verify immediate slot restore on P2, unloaded, plist removed, AX healthy.
        rb_step = run_step("la-service-rollback", [*svc_cmd_base, "rollback", *svc_common, "--wait-stop", "12"], cwd=managed_dir, env=runtime_env, timeout=30, parse_json=True)
        if rb_step.get("json"):
            rj = rb_step["json"]
            rb_step["summary"] = {
                "rolledBack": rj.get("rolledBack"), "envOptInAfter": rj.get("envOptInAfter"),
                "daemonExited": rj.get("daemonExited"), "plistRemoved": rj.get("plistRemoved"),
                "dockPid": rj.get("dockPid"), "dockHealth": rj.get("dockHealth"),
                "dockRecoveryAttempted": rj.get("dockRecoveryAttempted"), "fridaCacheLeftovers": rj.get("fridaCacheLeftovers"),
            }
            dh = rj.get("dockHealth") or {}
            if not (rj.get("rolledBack") is True and rj.get("envOptInAfter") is False and rj.get("daemonExited") is True and rj.get("plistRemoved") is True and rj.get("dockRecoveryAttempted") is False and dh.get("axError") == 0 and dh.get("responsive") is True and not rj.get("fridaCacheLeftovers")):
                rb_step["passed"] = False
        steps.append(rb_step)
        if not rb_step["passed"]:
            raise RuntimeError("la-service-rollback failed")

        ok_rb_restore, dock_rb = _wait_dock_settled(inspector_bin, FIXTURE_A_BUNDLE, p2, True, timeout=10.0)
        lc_check = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{LA_VERIFY_LABEL}"], capture_output=True, text=True, timeout=8)
        unloaded_ok = lc_check.returncode != 0 and (not plist_path.exists())
        w_rb = (dock_rb or {}).get("axListFrame", {}).get("width", 0.0)
        rb_expand = round(w_rb - w_p2_col2, 2)
        rb_verify_ok = ok_rb_restore and unloaded_ok and (rb_expand >= 32.0)
        steps.append({"name": "la-post-rollback-restore-and-teardown-verify", "passed": rb_verify_ok, "exitCode": 0 if rb_verify_ok else 1, "summary": {"dockPidP2": p2, "slotRestoredOnP2": ok_rb_restore, "widthExpandPx": rb_expand, "launchctlUnloaded": lc_check.returncode != 0, "plistDeleted": not plist_path.exists()}})
        la_metrics["rollbackRestoreExpandPx"] = rb_expand
    except Exception as exc:
        steps.append({"name": "la-suite-error", "passed": False, "exitCode": 1, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        # Always leave LaunchAgent unloaded, plist removed, and ZeroSlotFixture quit.
        subprocess.run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{LA_VERIFY_LABEL}"], capture_output=True, text=True, timeout=10)
        if plist_path.exists():
            try:
                plist_path.unlink()
            except OSError:
                pass
        if fixture_started:
            q_step = run_step("la-fixture-quit", [system_python, str(fixture_ctl), "quit"], cwd=managed_dir, timeout=15)
            steps.append(q_step)
            _poll_until(lambda: _inspect_dock_tile(inspector_bin, FIXTURE_A_BUNDLE), lambda d: d.get("slotPresent") is False, timeout=6.0, interval=0.2)
    post_step = run_step("la-preflight-after", [managed_dir / "build/ew-preflight"], cwd=managed_dir, timeout=15, parse_json=True)
    steps.append(post_step)
    boot_after_step = run_step("la-bootargs-after", ["/usr/sbin/sysctl", "-n", "kern.bootargs"], cwd=managed_dir, timeout=10)
    steps.append(boot_after_step)
    ips_after = list_all_ips()
    caches_after = list_frida_tmp_caches()
    if post_step["passed"] and boot_after_step["passed"]:
        invariants = _build_post_invariants(before_pf, post_step["json"], boot_before, boot_after_step["stdoutTail"].strip(), caches_before, caches_after, ips_before, ips_after, expect_same_dock=False)
        invariants["launchAgentMetrics"] = la_metrics
        invariants["controlledDockRestartP1ToP2Verified"] = (p2 is not None and p2 != p1 and post_step["json"]["host"]["pid"] == p2)
        invariants["allInvariantsPassed"] = bool(invariants["allInvariantsPassed"] and invariants["controlledDockRestartP1ToP2Verified"])
    return steps, invariants


EWCTL_VERIFY_LABEL = "com.extensionworkbench.dock-watch-ewctl-verify"


def run_live_soak_suite(managed_dir, venv_python, system_python, owner_opt_in, soak_seconds=60.0):
    steps = []
    invariants = {}
    if not owner_opt_in:
        steps.append({"name": "live-soak-owner-opt-in-guard", "passed": False, "exitCode": 2, "error": "--mode live-soak requires explicit --owner-opt-in"})
        return steps, invariants
    build_steps = _ensure_live_binaries(managed_dir)
    steps.extend(build_steps)
    if not all(s["passed"] for s in build_steps):
        return steps, invariants
    ips_before = list_all_ips()
    caches_before = list_frida_tmp_caches()
    pre_step = run_step("soak-preflight-before", [managed_dir / "build/ew-preflight"], cwd=managed_dir, timeout=15, parse_json=True)
    steps.append(pre_step)
    boot_before_step = run_step("soak-bootargs-before", ["/usr/sbin/sysctl", "-n", "kern.bootargs"], cwd=managed_dir, timeout=10)
    steps.append(boot_before_step)
    if not pre_step["passed"] or not boot_before_step["passed"]:
        return steps, invariants
    before_pf = pre_step["json"]
    dock_pid_before = before_pf["host"]["pid"]
    boot_before = boot_before_step["stdoutTail"].strip()
    runtime_env = {**os.environ, "PYTHONPATH": str(managed_dir / "Runtime"), "EW_VENV_PYTHON": str(venv_python)}
    dzs_js = managed_dir / "Verification/DockZeroSlot/DockZeroSlotProbe.js"
    dzs_dylib = managed_dir / "build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib"
    ev_out = managed_dir / "build/framework-live-evidence"
    ev_out.mkdir(parents=True, exist_ok=True)
    soak_metrics = {}
    ewctl_metrics = {}

    with tempfile.TemporaryDirectory(prefix="ew-soak-store-") as tmp_dir:
        store_path = Path(tmp_dir) / "admission.json"
        deny_step = run_step(
            "soak-default-deny",
            [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib), "--dzs-mode", "verify-soak", "--soak-seconds", str(soak_seconds)],
            cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True,
        )
        dj = deny_step.get("json") or {}
        deny_step["passed"] = deny_step["exitCode"] == 1 and dj.get("admitted") is False and (dj.get("worker") or {}).get("attachAttempts") == 0
        steps.append(deny_step)
        setup_ok = True
        for label, cmd in (
            ("soak-env-enable", [venv_python, "-m", "ew_framework", "env-enable", "--store", str(store_path), "--note", "mac_regression --mode live-soak --owner-opt-in"]),
            ("soak-approve-probe", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot"]),
            ("soak-approve-dylib", [venv_python, "-m", "ew_framework", "module-approve", "--store", str(store_path), "--module-id", "dock-zero-slot-dylib", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_dylib), "--kind", "dock_zero_slot"]),
        ):
            st = run_step(label, cmd, cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True)
            steps.append(st)
            if not st["passed"]:
                setup_ok = False
                break
        if setup_ok:
            soak_timeout = max(float(soak_seconds) + 60.0, 120.0)
            soak_step = run_step(
                "soak-verify-60s",
                [venv_python, "-m", "ew_framework", "run", "--store", str(store_path), "--repo-root", str(managed_dir), "--module-id", "dock-zero-slot-probe", "--target", DOCK_BUNDLE_ID, "--module-path", str(dzs_js), "--kind", "dock_zero_slot", "--dylib-module-id", "dock-zero-slot-dylib", "--dylib-path", str(dzs_dylib), "--dzs-mode", "verify-soak", "--policy-mode", "all-non-pinned", "--hide-debounce-ms", "250", "--soak-seconds", str(soak_seconds), "--timeout", str(soak_timeout), "--output-dir", str(ev_out)],
                cwd=managed_dir, env=runtime_env, timeout=soak_timeout + 90, parse_json=True,
            )
            if soak_step.get("json"):
                soak_step["summary"] = _extract_probe_summary(soak_step["json"])
                soak_metrics = soak_step["json"].get("summaryMetrics") or {}
                if soak_step["json"].get("completed") is not True:
                    soak_step["passed"] = False
            steps.append(soak_step)

    plist_path = Path.home() / "Library/LaunchAgents" / f"{EWCTL_VERIFY_LABEL}.plist"
    ewctl_sh = managed_dir / "Scripts/ewctl"
    with tempfile.TemporaryDirectory(prefix="ew-ewctl-verify-") as ew_tmp:
        ew_root = Path(ew_tmp)
        state_dir = ew_root / "state"
        log_dir = ew_root / "logs"
        store_path = state_dir / "admission.json"
        policy_path = state_dir / "zero_slot_policy.json"
        ewctl_base = [
            "bash", str(ewctl_sh),
            "--label", EWCTL_VERIFY_LABEL,
            "--python", str(venv_python),
            "--state-dir", str(state_dir),
            "--log-dir", str(log_dir),
            "--store", str(store_path),
            "--policy-file", str(policy_path),
        ]
        try:
            subprocess.run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{EWCTL_VERIFY_LABEL}"], capture_output=True, text=True, timeout=10)
            if plist_path.exists():
                plist_path.unlink()

            doc_pre = run_step("ewctl-doctor-pre", [*ewctl_base, "doctor", "--json"], cwd=managed_dir, env=runtime_env, timeout=30, parse_json=True)
            dpj = doc_pre.get("json") or {}
            doc_pre["passed"] = bool(dpj.get("environmentReady") is True and dpj.get("missing") == ["admission"] and doc_pre["exitCode"] == 1)
            doc_pre["summary"] = {"environmentReady": dpj.get("environmentReady"), "ready": dpj.get("ready"), "missing": dpj.get("missing")}
            steps.append(doc_pre)

            inst = run_step("ewctl-install", [*ewctl_base, "install", "--skip-build", "--json"], cwd=managed_dir, env=runtime_env, timeout=30, parse_json=True)
            ij = inst.get("json") or {}
            inst["passed"] = bool(
                inst["exitCode"] == 0 and ij.get("installed") is True and ij.get("injected") is False
                and ij.get("gate1Enabled") is False and (ij.get("policy") or {}).get("hide_debounce_ms") == 250
                and ij.get("protectedDefaultsCount") == len(PROTECTED_DEFAULTS) and plist_path.is_file()
            )
            inst["summary"] = {"installed": ij.get("installed"), "injected": ij.get("injected"), "hideDebounceMs": (ij.get("policy") or {}).get("hide_debounce_ms"), "plutilExit": (ij.get("launchAgent") or {}).get("plutilLintExitCode")}
            steps.append(inst)

            en = run_step("ewctl-enable", [*ewctl_base, "enable", "--note", "mac_regression live-soak ewctl drill", "--wait-ready", "10", "--json"], cwd=managed_dir, env=runtime_env, timeout=45, parse_json=True)
            ej = en.get("json") or {}
            en["passed"] = bool(en["exitCode"] == 0 and ej.get("enabled") is True and (ej.get("gate1") or {}).get("env_opt_in") is True and len(str(ej.get("probeSha256") or "")) == 64 and len(str(ej.get("dylibSha256") or "")) == 64)
            en["summary"] = {"enabled": ej.get("enabled"), "probeSha256": (ej.get("probeSha256") or "")[:16], "dylibSha256": (ej.get("dylibSha256") or "")[:16], "serviceStarted": (ej.get("service") or {}).get("started")}
            steps.append(en)

            st_json = None
            st_step = None
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                st_step = run_step("ewctl-status", [*ewctl_base, "status", "--json"], cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True)
                st_json = st_step.get("json") or {}
                dm = st_json.get("daemon") or {}
                lc = st_json.get("launchctl") or {}
                if lc.get("loaded") is True and dm.get("loaded") is True and dm.get("watchedDockPid") == dock_pid_before:
                    break
                time.sleep(0.3)
            dm = (st_json or {}).get("daemon") or {}
            lc = (st_json or {}).get("launchctl") or {}
            adm = (st_json or {}).get("admission") or {}
            st_step["passed"] = bool(
                st_step["exitCode"] == 0 and lc.get("loaded") is True and dm.get("loaded") is True
                and dm.get("watchedDockPid") == dock_pid_before and dm.get("hideDebounceMs") == 250
                and isinstance(dm.get("daemonRssKb"), int) and dm["daemonRssKb"] > 0
                and adm.get("env_opt_in") is True and adm.get("probeAllowed") is True and adm.get("dylibAllowed") is True
            )
            st_step["summary"] = {"loaded": lc.get("loaded"), "daemonPid": lc.get("pid"), "watchedDockPid": dm.get("watchedDockPid"), "daemonLoaded": dm.get("loaded"), "hideDebounceMs": dm.get("hideDebounceMs"), "observerRestartCount": dm.get("observerRestartCount"), "daemonRssKb": dm.get("daemonRssKb")}
            steps.append(st_step)

            doc_post = run_step("ewctl-doctor-post-enable", [*ewctl_base, "doctor", "--json"], cwd=managed_dir, env=runtime_env, timeout=30, parse_json=True)
            d2j = doc_post.get("json") or {}
            doc_post["passed"] = bool(doc_post["exitCode"] == 0 and d2j.get("ready") is True and d2j.get("environmentReady") is True)
            doc_post["summary"] = {"ready": d2j.get("ready"), "environmentReady": d2j.get("environmentReady"), "missing": d2j.get("missing")}
            steps.append(doc_post)

            p_show = run_step("ewctl-policy-show", [*ewctl_base, "policy", "--json"], cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True)
            p_set = run_step("ewctl-policy-set", [*ewctl_base, "policy", "set", "--add-exclude", "com.example.KeepVisible", "--hide-debounce-ms", "300", "--json"], cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True)
            p_rst = run_step("ewctl-policy-restore", [*ewctl_base, "policy", "set", "--remove-exclude", "com.example.KeepVisible", "--hide-debounce-ms", "250", "--json"], cwd=managed_dir, env=runtime_env, timeout=15, parse_json=True)
            psj, ptj, prj = p_show.get("json") or {}, p_set.get("json") or {}, p_rst.get("json") or {}
            p_show["passed"] = bool(p_show["exitCode"] == 0 and psj.get("hide_debounce_ms") == 250)
            p_set["passed"] = bool(p_set["exitCode"] == 0 and ptj.get("hide_debounce_ms") == 300 and "com.example.KeepVisible" in (ptj.get("exclude_bundles") or []))
            p_rst["passed"] = bool(p_rst["exitCode"] == 0 and prj.get("hide_debounce_ms") == 250 and "com.example.KeepVisible" not in (prj.get("exclude_bundles") or []))
            p_show["summary"] = {"mode": psj.get("mode"), "hideDebounceMs": psj.get("hide_debounce_ms")}
            p_set["summary"] = {"hideDebounceMs": ptj.get("hide_debounce_ms"), "excludes": ptj.get("exclude_bundles")}
            p_rst["summary"] = {"hideDebounceMs": prj.get("hide_debounce_ms"), "excludes": prj.get("exclude_bundles")}
            steps.extend([p_show, p_set, p_rst])

            dis = run_step("ewctl-disable", [*ewctl_base, "disable", "--wait-stop", "10", "--json"], cwd=managed_dir, env=runtime_env, timeout=30, parse_json=True)
            dj_dis = dis.get("json") or {}
            dis["passed"] = bool(dis["exitCode"] == 0 and dj_dis.get("disabled") is True and dj_dis.get("envOptInAfter") is False and dj_dis.get("plistPreserved") is True and not (dj_dis.get("stop") or {}).get("fridaCacheLeftovers"))
            dis["summary"] = {"disabled": dj_dis.get("disabled"), "plistPreserved": dj_dis.get("plistPreserved"), "fridaCacheLeftovers": (dj_dis.get("stop") or {}).get("fridaCacheLeftovers")}
            steps.append(dis)

            rb = run_step("ewctl-rollback", [*ewctl_base, "rollback", "--wait-stop", "10", "--json"], cwd=managed_dir, env=runtime_env, timeout=30, parse_json=True)
            rbj = rb.get("json") or {}
            rb["passed"] = bool(
                rb["exitCode"] == 0 and rbj.get("rolledBack") is True and rbj.get("plistRemoved") is True
                and rbj.get("dockPid") == dock_pid_before and (rbj.get("dockHealth") or {}).get("responsive") is True
                and not rbj.get("fridaCacheLeftovers") and not plist_path.exists()
            )
            rb["summary"] = {"rolledBack": rbj.get("rolledBack"), "plistRemoved": rbj.get("plistRemoved"), "dockPid": rbj.get("dockPid"), "dockResponsive": (rbj.get("dockHealth") or {}).get("responsive")}
            steps.append(rb)

            un = run_step("ewctl-uninstall-purge", [*ewctl_base, "uninstall", "--purge-state", "--wait-stop", "10", "--json"], cwd=managed_dir, env=runtime_env, timeout=30, parse_json=True)
            unj = un.get("json") or {}
            lc_after = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{EWCTL_VERIFY_LABEL}"], capture_output=True, text=True, timeout=10)
            un["passed"] = bool(
                un["exitCode"] == 0 and unj.get("uninstalled") is True and unj.get("plistRemoved") is True
                and not plist_path.exists() and lc_after.returncode != 0 and len(unj.get("purgedRuntimeFiles") or []) >= 1
            )
            un["summary"] = {"uninstalled": unj.get("uninstalled"), "plistRemoved": unj.get("plistRemoved"), "purgedCount": len(unj.get("purgedRuntimeFiles") or []), "launchctlUnloaded": lc_after.returncode != 0}
            steps.append(un)

            ewctl_metrics = {
                "label": EWCTL_VERIFY_LABEL,
                "doctorPreReady": dpj.get("ready"),
                "doctorPreEnvReady": dpj.get("environmentReady"),
                "doctorPostEnableReady": d2j.get("ready"),
                "statusWatchedDockPid": dm.get("watchedDockPid"),
                "statusDaemonRssKb": dm.get("daemonRssKb"),
                "statusHideDebounceMs": dm.get("hideDebounceMs"),
                "statusObserverRestartCount": dm.get("observerRestartCount"),
                "policyUpdatedDebounceMs": ptj.get("hide_debounce_ms"),
                "rollbackDockResponsive": (rbj.get("dockHealth") or {}).get("responsive"),
                "uninstallPurgedCount": len(unj.get("purgedRuntimeFiles") or []),
                "plistLeftover": plist_path.exists(),
                "launchctlUnloaded": lc_after.returncode != 0,
            }
        finally:
            subprocess.run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{EWCTL_VERIFY_LABEL}"], capture_output=True, text=True, timeout=10)
            if plist_path.exists():
                try:
                    plist_path.unlink()
                except OSError:
                    pass

    post_step = run_step("soak-preflight-after", [managed_dir / "build/ew-preflight"], cwd=managed_dir, timeout=15, parse_json=True)
    steps.append(post_step)
    boot_after_step = run_step("soak-bootargs-after", ["/usr/sbin/sysctl", "-n", "kern.bootargs"], cwd=managed_dir, timeout=10)
    steps.append(boot_after_step)
    ips_after = list_all_ips()
    caches_after = list_frida_tmp_caches()
    if post_step["passed"] and boot_after_step["passed"]:
        invariants = _build_post_invariants(before_pf, post_step["json"], boot_before, boot_after_step["stdoutTail"].strip(), caches_before, caches_after, ips_before, ips_after, expect_same_dock=True)
        invariants["soakMetrics"] = soak_metrics
        invariants["ewctlDrillMetrics"] = ewctl_metrics
    return steps, invariants


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("sync", "offline", "fixture-daemon", "live", "all", "live-desktop-spaces", "live-launchagent", "live-soak"), default="offline")
    parser.add_argument("--sync-source", default=DEFAULT_SYNC_SOURCE)
    parser.add_argument("--managed-dir", type=Path, default=DEFAULT_MANAGED_DIR)
    parser.add_argument("--skip-sync", action="store_true")
    parser.add_argument("--clean-build", action="store_true")
    parser.add_argument("--venv", type=Path, default=DEFAULT_VENV)
    parser.add_argument("--owner-opt-in", action="store_true", help="Explicitly enable live Dock probes in live modes")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--soak-seconds", type=float, default=60.0)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args(argv)
    managed_dir = args.managed_dir.resolve()
    if FORBIDDEN_WRITE_DIR is not None and managed_dir == FORBIDDEN_WRITE_DIR.resolve():
        sys.stderr.write(f"Refusing to write into protected tree (EW_FORBIDDEN_WRITE_DIR): {managed_dir}" + chr(10))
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
        if not args.sync_source:
            sys.stderr.write("--sync-source (or EW_SYNC_SOURCE) is required unless --skip-sync is set" + chr(10))
            return 2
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
    if args.mode == "live-desktop-spaces":
        sp_steps, sp_inv = run_live_desktop_spaces_suite(managed_dir, venv_python, args.owner_opt_in, args.timeout)
        report["steps"].extend(sp_steps)
        report["invariants"].update(sp_inv)
        report["passed"] = all(s["passed"] for s in report["steps"]) and bool(sp_inv.get("allInvariantsPassed"))
        return _finish(report, args.report)
    if args.mode == "live-launchagent":
        la_steps, la_inv = run_live_launchagent_suite(managed_dir, venv_python, system_python, args.owner_opt_in)
        report["steps"].extend(la_steps)
        report["invariants"].update(la_inv)
        report["passed"] = all(s["passed"] for s in report["steps"]) and bool(la_inv.get("allInvariantsPassed"))
        return _finish(report, args.report)
    if args.mode == "live-soak":
        sk_steps, sk_inv = run_live_soak_suite(managed_dir, venv_python, system_python, args.owner_opt_in, soak_seconds=args.soak_seconds)
        report["steps"].extend(sk_steps)
        report["invariants"].update(sk_inv)
        report["passed"] = all(s["passed"] for s in report["steps"]) and bool(sk_inv.get("allInvariantsPassed"))
        return _finish(report, args.report)
    if args.mode != "live":
        caches_before_offline = list_frida_tmp_caches()
        offline_steps = run_offline_suite(managed_dir, venv_python, system_python)
        report["steps"].extend(offline_steps)
        caches_after_offline = list_frida_tmp_caches()
        new_offline_caches = sorted(set(caches_after_offline) - set(caches_before_offline))
        offline_ok = all(s["passed"] for s in offline_steps) and not new_offline_caches
        report["invariants"]["offlineNewFridaCacheLeftovers"] = new_offline_caches
        if args.mode == "offline" or not offline_ok:
            report["passed"] = offline_ok
            return _finish(report, args.report)
        fd_steps, fd_inv = run_fixture_daemon_suite(managed_dir, venv_python)
        report["steps"].extend(fd_steps)
        report["invariants"].update(fd_inv)
        fd_ok = all(s["passed"] for s in fd_steps) and bool(fd_inv.get("fixtureDaemonInvariantsPassed"))
        if args.mode == "fixture-daemon" or not fd_ok:
            report["passed"] = fd_ok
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
