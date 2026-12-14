#!/usr/bin/env python3
"""Real Manager UI acceptance: isolated offline negative and native-host positive cases."""
import json
import hashlib
import os
from pathlib import Path
import socket
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "build/module-host/ManagerUIProbe"
TARGET = "com.macfoundry.ecosystem.fixture"
PACKAGES = ("NoShadows", "WindowIconHider", "WindowTitleHider")
IDS = ("com.macfoundry.no-shadows", "com.macfoundry.window-icon-hider", "com.macfoundry.window-title-hider")
MID = IDS[0]


def main():
    out = ROOT / "build/module-host"
    work = Path(tempfile.mkdtemp(prefix="mf-manager-ui-", dir="/tmp")).resolve()
    env = dict(os.environ, MF_STATE_PATH=str(work / "admission.json"), MF_MODULES_DIR=str(work / "modules"),
               MF_POLICY_PATH=str(work / "policy.json"), MF_STATE_DIR=str(work), MF_LOG_DIR=str(work / "logs"),
               MF_LAUNCH_AGENTS_DIR=str(work / "LaunchAgents"), MF_REPO_ROOT=str(ROOT), MF_VENV_PYTHON=sys.executable,
               MF_SERVICE_LABEL="com.macfoundry.ecosystem.verification", PYTHONPATH=str(ROOT / "Runtime"))
    exe = ROOT / "build/manager-app/MacFoundry.app/Contents/MacOS/MacFoundry"
    log = (out / "manager-ui.log").open("w")
    report_path = out / "manager-ui-launch.json"
    if report_path.exists(): report_path.unlink()
    proc = subprocess.Popen([str(exe), "--smoke-snapshot", str(out / "manager-initial.png"),
                             "--smoke-report", str(report_path), "--smoke-tab", "modules", "--smoke-hold-seconds", "120"],
                            env=env, stdout=log, stderr=log)
    host = None
    steps = []
    receipts = []

    def probe(*argv, optional=False):
        result = subprocess.run([str(PROBE), str(proc.pid), *argv], capture_output=True, text=True, timeout=5)
        if not optional: assert result.returncode == 0, (argv, result.stdout, result.stderr)
        return result

    def tree(): return json.loads(probe("dump").stdout)

    def wait(check, reason):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if check(): return
            time.sleep(.05)
        raise AssertionError(reason)

    def has(text): return any(text in item.values() for item in tree())
    def press(identifier):
        wait(lambda: probe("enabled", identifier).stdout.strip() == "true", "Control did not become enabled: " + identifier)
        probe("press", identifier)

    def cli(*argv):
        result = subprocess.run([str(ROOT / "Scripts/macfoundry"), *argv, "--json", "--label", env["MF_SERVICE_LABEL"]],
                                env=env, capture_output=True, text=True, timeout=8)
        assert result.returncode == 0, (argv, result.stdout, result.stderr)
        return json.loads(result.stdout)

    def runtime(mid): return cli("module-status", mid)["runtimeState"]

    def approve(mid):
        press("ew.module.approvalButton." + mid)
        wait(lambda: has("ew.module.approvalTarget"), "No target picker")
        press("ew.module.approvalTarget")
        wait(lambda: any(item["role"] == "AXMenuItem" and item["title"] == TARGET for item in tree()), "No declared target menu item")
        probe("press-text", TARGET)
        wait(lambda: any(item["id"] == "ew.module.approvalTarget" and item["value"] == TARGET for item in tree()), "Target not selected")
        press("ew.module.approveTarget")
        wait(lambda: cli("module-status", mid)["approvedTargets"] == [TARGET], "Approval did not pin selected target")
        wait(lambda: not has("ew.module.approveTarget"), "Approval sheet did not close")

    def configure(hide):
        press("ew.module.configButton." + MID)
        wait(lambda: has("ew.module.configJSON"), "No generic module config")
        assert not has("Zero-Slot Mode / 作用范围"), "Ordinary config exposes Dock policy"
        wanted = json.dumps({"hideShadow": hide})
        probe("set-text", "ew.module.configJSON", wanted)
        wait(lambda: any(item["id"] == "ew.module.configJSON" and item["value"] == wanted for item in tree()), "Editor did not accept JSON")
        press("ew.module.saveConfig")
        wait(lambda: cli("module-config", MID)["config"] == {"hideShadow": hide}, "Config not saved")
        wait(lambda: not has("ew.module.saveConfig"), "Config sheet did not close")
        assert not (work / "policy.json").exists(), "Ordinary module UI wrote Dock policy"

    def capture(name):
        path = out / (name + ".png")
        capture_proc = subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(launch["windowNumber"]), str(path)],
                                      stdout=log, stderr=log, timeout=8)
        assert capture_proc.returncode == 0 and path.is_file() and path.stat().st_size > 1000, "Own-window capture failed"
        return str(path)

    def record(step):
        states = {mid: runtime(mid) for mid in IDS}
        receipts.append({"step": step, "modules": states})
        steps.append(step)
        return states

    def shadow(expected):
        windows = runtime(MID).get("windows", [])
        document_windows = [w for w in windows if w["title"] == "MacFoundry Verification Document"]
        assert len(document_windows) == 1 and document_windows[0]["hasShadow"] is expected, document_windows

    try:
        wait(lambda: report_path.exists(), "Manager did not render")
        launch = json.loads(report_path.read_text())
        assert launch["ok"] and launch["supportsModuleSubcommands"], launch
        probe("resize")
        press("ew.nav.Ecosystem")
        wait(lambda: has("catalog.search"), "No bundled ecosystem browser")
        wait(lambda: has("Historical index") and has("Native remakes"), "Unfiltered native columns did not render")
        ecosystem_all_png = capture("manager-ecosystem-all")
        probe("set-text", "catalog.search", "noShadows")
        wait(lambda: has("Historical index") and has("Native remakes"), "Native dual-column browser did not render")
        candidate = MID
        catalog = json.loads((ROOT / "Apps/MacFoundryApp/Resources/EcosystemCatalog.json").read_text())
        expected = next(row for row in catalog["entries"] if (row.get("native") or {}).get("id") == candidate)
        probe("set-text", "catalog.host", expected["host"])
        source = "/".join(expected["sourceURLs"][0].split("github.com/")[1].split("/")[:2])
        probe("set-text", "catalog.source", source)
        for control, value in (("catalog.priority", expected["priority"]), ("catalog.license", expected["upstreamLicense"])):
            press(control)
            wait(lambda: any(item["role"] == "AXMenuItem" and item["title"] == value for item in tree()), "Filter menu value not exposed")
            probe("press-text", value)
            wait(lambda: any(item["id"] == control and item["value"] == value for item in tree()), "Filter selection did not apply")
        steps.append("catalog-query-host-source-priority-license-filters")
        wait(lambda: has("catalog.install." + candidate), "Verified local package not offered through catalog")
        press("catalog.install." + candidate)
        wait(lambda: has("Install MacFoundry No Shadows?") or has("Install"), "No native catalog install confirmation")
        probe("press-button", "Install")
        wait(lambda: (work / "modules" / candidate / "module.json").is_file(), "Catalog did not call the native installer")
        installed = cli("module-status", candidate)
        delivered = ROOT / "build/classic-window-modules/NoShadows/libNoShadows.dylib"
        assert installed["dylibSha256"] == hashlib.sha256(delivered.read_bytes()).hexdigest()
        assert not installed["enabled"] and not installed["approved"], "Catalog install granted runtime approval"
        wait(lambda: has("Installed · " + installed["version"]), "Catalog did not display the actual installed package")
        steps.append("catalog-two-columns-search-native-install")
        ecosystem_png = capture("manager-ecosystem")
        cli("uninstall-module", candidate)
        press("ew.nav.Modules")
        press("ew.topbar.refresh")
        wait(lambda: not has("ew.module.approvalButton." + candidate), "Removed catalog module still shown")
        for package, mid in zip(PACKAGES, IDS):
            press("ew.modules.importButton")
            wait(lambda: has("open-panel"), "No native file picker")
            probe("key", "goto")
            wait(lambda: any(item["role"] == "AXSheet" for item in tree()), "No Go To Folder sheet")
            probe("key", "all")
            probe("key", "text", str(ROOT / "build/classic-window-modules" / package))
            probe("key", "return")
            wait(lambda: not any(item["role"] == "AXSheet" for item in tree()), "Go To Folder did not close")
            probe("key", "return")
            wait(lambda: (work / "modules" / mid / "module.json").exists(), "Native import did not install " + package)
            wait(lambda: has("ew.module.approvalButton." + mid), "Imported card did not refresh")
            steps.append("native-import-" + package)
        approve(MID)
        steps.append("target-and-reviewed-sha-approval")
        configure(False)
        steps.append("generic-config-no-dock-write")
        press("ew.module.toggle." + MID)
        wait(lambda: cli("module-status", MID)["enabled"], "Toggle intent not saved")
        assert runtime(MID)["state"] == "waiting_for_host"
        wait(lambda: has("State: waiting_for_host"), "UI did not show waiting host")
        record("offline-waiting-negative")
        offline_png = capture("manager-offline")
        # Native framework Gate 1 for this profile only; does not install/start any service.
        optin = subprocess.run([sys.executable, "-m", "ew_framework", "env-enable", "--store", env["MF_STATE_PATH"],
                               "--note", "isolated Manager UI positive acceptance"], env=env,
                              capture_output=True, text=True, timeout=8)
        assert optin.returncode == 0, (optin.stdout, optin.stderr)
        for mid in IDS[1:]: approve(mid)
        configure(True)
        document = work / "ui-verification.rtf"
        document.write_text(r"{\rtf1 MacFoundry isolated UI verification}")
        host_env = dict(env, MF_HOST_MODULE_IDS=",".join(IDS), MF_HOST_DOCUMENT=str(document))
        host = subprocess.Popen([str(ROOT / "build/module-host/ModuleHost.app/Contents/MacOS/ModuleHost"),
                                 "--socket", str(work / "fixture.sock")], env=host_env, stdout=log, stderr=log)
        wait(lambda: runtime(MID).get("state") == "active", "Own host did not apply previously enabled intent")
        for mid in IDS[1:]:
            press("ew.module.toggle." + mid)
            wait(lambda: runtime(mid).get("state") == "active", "UI toggle did not enable " + mid)
        states = record("three-live-modules-positive")
        assert all(st["hostPid"] == host.pid and st["targetBundleId"] == TARGET and st["state"] == "active" for st in states.values())
        wait(lambda: sum(item["value"] == "State: active" for item in tree()) == 3, "UI did not show three actual active states")
        for st in states.values():
            assert len(st["instances"]) == 1
            instance = st["instances"][0]
            assert instance["bundleId"] == TARGET and instance["pid"] == host.pid and instance["processStart"]
            assert instance["approved"] and instance["state"] == "active"
        wait(lambda: any("Started " in item["value"] and str(host.pid) in item["value"] for item in tree()),
             "Manager did not render the real PID/start instance identity")
        active_png = capture("manager-active")
        configure(False)
        shadow(True)
        record("live-ui-hot-config-false")
        configure(True)
        shadow(False)
        record("live-ui-hot-config-true")
        press("ew.module.toggle." + MID)
        wait(lambda: runtime(MID)["state"] == "disabled", "UI disable not acknowledged")
        assert runtime(MID)["imageMapped"] is False
        shadow(True)
        wait(lambda: sum(item["value"] == "State: active" for item in tree()) == 2, "UI did not reflect individual disable")
        record("one-disabled-others-active")
        press("ew.module.toggle." + MID)
        wait(lambda: runtime(MID)["state"] == "active", "UI re-enable failed")
        shadow(False)
        record("reenabled-without-host-restart")
        for mid in IDS:
            press("ew.module.toggle." + mid)
            wait(lambda: runtime(mid)["state"] == "disabled", "Final UI disable failed")
            assert runtime(mid)["imageMapped"] is False
        shadow(True)
        record("all-disabled-restored")
        # Per-instance review must select one target without silently granting approval.
        cli("revoke", MID, "--target", TARGET)
        press("ew.topbar.refresh")
        wait(lambda: has("catalog.approve." + TARGET), "No real instance approval control")
        press("catalog.approve." + TARGET)
        wait(lambda: has("ew.module.approvalTarget"), "Instance review did not open digest confirmation")
        assert any(item["id"] == "ew.module.approvalTarget" and item["value"] == TARGET for item in tree())
        assert cli("module-status", MID)["approvedTargets"] == [], "Review callback silently approved a target"
        assert has(cli("module-status", MID)["dylibSha256"]), "Review omitted the full installed digest"
        press("ew.module.approveTarget")
        wait(lambda: cli("module-status", MID)["approvedTargets"] == [TARGET], "Explicit target approval failed")
        assert not cli("module-status", MID)["enabled"], "Approval silently enabled the module"
        record("instance-target-digest-confirmation")
        result = {"ok": True, "steps": steps, "pid": proc.pid, "hostPid": host.pid, "hostBundleId": TARGET,
                  "stateDirectory": str(work), "serviceLabel": env["MF_SERVICE_LABEL"], "nativeAppsTested": [],
                  "offlineScreenshot": offline_png, "activeScreenshot": active_png,
                  "ecosystemScreenshot": ecosystem_png, "ecosystemAllScreenshot": ecosystem_all_png,
                  "runtimeReceipts": receipts}
        (out / "manager-ui-acceptance.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps({key: value for key, value in result.items() if key != "runtimeReceipts"}))
    except Exception:
        if proc.poll() is None:
            dump = probe("dump", optional=True)
            if dump.returncode == 0: (out / "manager-ui-failure-tree.json").write_text(dump.stdout)
        raise
    finally:
        if host is not None and host.poll() is None:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(3)
                sock.connect(str(work / "fixture.sock"))
                sock.sendall(b'{"cmd":"quit"}\n')
                sock.recv(4096)
            host.wait(timeout=5)
        proc.terminate()
        try: proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()  # Only the exact owned smoke child; never another Manager process.
            proc.wait(timeout=3)
        log.close()
        shutil.rmtree(work)


if __name__ == "__main__": main()
