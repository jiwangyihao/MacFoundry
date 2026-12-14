#!/usr/bin/env python3
"""Real own-process lifecycle checks. Never attaches to TextEdit or Preview."""
import argparse
import itertools
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Runtime"))
from ew_framework.ipc import ModuleIPCClient, default_ipc_socket_path

HOST = "com.macfoundry.ecosystem.fixture"
PACKAGES = ("WindowTitleHider", "WindowIconHider", "NoShadows")
IDS = ("com.macfoundry.window-title-hider", "com.macfoundry.window-icon-hider", "com.macfoundry.no-shadows")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--keep-state", type=Path, help="Retain isolated state for Manager UI verification")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mf-module-host-") as tmp:
        work = args.keep_state.resolve() if args.keep_state else Path(tmp)
        work.mkdir(parents=True, exist_ok=True)
        admission = work / "admission.json"
        modules = work / "modules"
        document = work / "verification.rtf"
        document.write_text(r"{\rtf1 MacFoundry own-process verification}")
        env = dict(os.environ, MF_STATE_PATH=str(admission), MF_MODULES_DIR=str(modules),
                   MF_POLICY_PATH=str(work / "dock-policy.json"), MF_STATE_DIR=str(work),
                   MF_LOG_DIR=str(work / "logs"), MF_LAUNCH_AGENTS_DIR=str(work / "LaunchAgents"),
                   MF_HOST_MODULE_IDS=",".join(IDS), MF_HOST_DOCUMENT=str(document),
                   MF_VENV_PYTHON=sys.executable)
        records = []
        def cli(*argv, expected=0):
            command = [str(ROOT / "Scripts" / "macfoundry"), *argv, "--json"]
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=8)
            obj = json.loads(result.stdout)
            if expected is not None:
                assert result.returncode == expected, (argv, result.returncode, obj, result.stderr)
            return obj
        def status(mid):
            return cli("module-status", mid)["runtimeState"]
        def until(test, description):
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                if test(): return
                time.sleep(0.05)
            raise AssertionError(description)
        def windows():
            receipt = status(IDS[0])
            samples = [w for w in receipt.get("windows", []) if w["title"] == "MacFoundry Verification Document"]
            assert len(samples) == 1, receipt
            return samples[0]
        def check(title, icon, shadow, step):
            actual = windows()
            assert actual["titleHidden"] == title and actual["iconHidden"] == icon and actual["hasShadow"] == shadow, (step, actual)
            assert actual["representedURL"] == document.as_uri(), (step, actual)
            records.append({"step": step, "window": actual})
        for package in PACKAGES:
            cli("install-module", str(ROOT / "build" / "classic-window-modules" / package))
        native_env = dict(env, PYTHONPATH=str(ROOT / "Runtime"))
        optin = subprocess.run([sys.executable, "-m", "ew_framework", "env-enable", "--store", str(admission),
                                "--note", "explicit isolated owned-host verification"],
                               env=native_env, capture_output=True, text=True, timeout=8)
        assert optin.returncode == 0, (optin.stdout, optin.stderr)
        for mid in IDS:
            digest = cli("module-status", mid)["dylibSha256"]
            cli("approve", mid, "--target", HOST, "--sha256", digest)
        log = (work / "host.log").open("w")
        process = None
        fixture_socket = work / "fixture.sock"
        def start():
            nonlocal process
            process = subprocess.Popen([str(ROOT / "build/module-host/ModuleHost.app/Contents/MacOS/ModuleHost"),
                                        "--socket", str(fixture_socket)], env=env, stdout=log, stderr=log)
            try:
                until(lambda: all(status(mid).get("ipcConnected") for mid in IDS), "real host IPC did not appear")
            except AssertionError as exc:
                raise AssertionError({"error": str(exc), "status": [status(mid) for mid in IDS],
                                      "hostLog": (work / "host.log").read_text()}) from exc
            assert all(status(mid)["hostPid"] == process.pid for mid in IDS)
        def stop():
            nonlocal process
            if process is None: return
            if process.poll() is None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(3)
                    sock.connect(str(fixture_socket))
                    sock.sendall(b'{"cmd":"quit"}\n')
                    sock.recv(4096)
                process.wait(timeout=5)
            assert process.returncode == 0, (process.returncode, (work / "host.log").read_text())
            process = None
        try:
            start()
            check(False, False, True, "baseline")
            for mid in IDS: cli("toggle-module", mid, "--on")
            assert all(status(mid)["state"] == "active" for mid in IDS)
            check(True, True, False, "three-modules-same-host")
            # All disable orders; title module owns both title and icon by upstream contract.
            for order in itertools.permutations(range(3)):
                remaining = set(range(3))
                for idx in order:
                    cli("toggle-module", IDS[idx], "--off")
                    remaining.remove(idx)
                    assert status(IDS[idx])["state"] == "disabled"
                    assert status(IDS[idx])["imageMapped"] is False, "disabled plugin still mapped"
                    check(0 in remaining, 0 in remaining or 1 in remaining, 2 not in remaining,
                          "disable-" + "".join(map(str, order)) + "-" + str(idx))
                for mid in IDS: cli("toggle-module", mid, "--on")
                check(True, True, False, "reenabled")
            cli("module-config", IDS[2], "--set-json", '{"hideShadow":false}')
            check(True, True, True, "hot-config-false")
            cli("module-config", IDS[2], "--set-json", '{"hideShadow":true}')
            check(True, True, False, "hot-config-true")
            cli("revoke", IDS[2], "--target", HOST)
            check(True, True, True, "revoked-shadow-restored")
            digest = cli("module-status", IDS[2])["dylibSha256"]
            cli("approve", IDS[2], "--target", HOST, "--sha256", digest)
            cli("toggle-module", IDS[2], "--on")
            check(True, True, False, "reapproved")
            # Drift must unload, not continue using a stale admission receipt.
            binary = Path(cli("module-status", IDS[2])["dylibPath"])
            original = binary.read_bytes()
            binary.write_bytes(original + b"sha-drift")
            until(lambda: status(IDS[2])["state"] == "error", "digest drift not rejected")
            check(True, True, True, "digest-drift-restores")
            binary.write_bytes(original)
            until(lambda: status(IDS[2])["state"] == "active", "approved image not restored")
            check(True, True, False, "digest-restored")
            stop()
            assert all(status(mid)["state"] == "waiting_for_host" for mid in IDS)
            records.append({"step": "host-absent", "state": "waiting_for_host"})
            start()
            check(True, True, False, "host-restart-readmission")
            for mid in IDS: cli("toggle-module", mid, "--off")
            check(False, False, True, "all-restored")
            for mid in IDS:
                probe = default_ipc_socket_path(mid, modules / mid)
                assert ModuleIPCClient().query_status(probe)["hostPid"] == process.pid
            stop()
            assert all(not default_ipc_socket_path(mid, modules / mid).exists() for mid in IDS)
            assert not (work / "dock-policy.json").exists(), "module operation wrote Dock policy"
            packages = [{"id": mid, "sha256": cli("module-status", mid)["dylibSha256"],
                         "approvedTargets": cli("module-status", mid)["approvedTargets"]} for mid in IDS]
            report = {"ok": True, "target": HOST, "externalTargetsTested": [], "realLifecycle": True,
                      "steps": records, "moduleIds": IDS, "packages": packages, "stateDirectory": str(work)}
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2) + "\n")
            print(json.dumps({"ok": True, "steps": len(records), "report": str(args.report), "nativeAppsTested": []}))
        finally:
            stop()
            log.close()

if __name__ == "__main__":
    main()
