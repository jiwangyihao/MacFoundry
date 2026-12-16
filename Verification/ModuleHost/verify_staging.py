#!/usr/bin/env python3
"""Verify approved byte-preserving target staging only. Never attach or load an App."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Runtime"))
from ew_framework.admission import sha256_file


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "darwin" or os.getuid() == 0:
        raise SystemExit("Ordinary logged-in macOS user required")
    records = []
    with tempfile.TemporaryDirectory(prefix="mf-stage-verify-", dir="/tmp") as tmp:
        work = Path(tmp).resolve()
        env = dict(os.environ, MF_MODULES_DIR=str(work / "modules"), MF_STATE_PATH=str(work / "admission.json"),
                   MF_STATE_DIR=str(work), MF_POLICY_PATH=str(work / "policy.json"),
                   MF_LOG_DIR=str(work / "logs"), MF_LAUNCH_AGENTS_DIR=str(work / "LaunchAgents"),
                   MF_VENV_PYTHON=sys.executable, PYTHONPATH=str(ROOT / "Runtime"))
        def cli(*argv, expected=0):
            proc = subprocess.run([str(ROOT / "Scripts/macfoundry"), *argv, "--json", "--label", "com.macfoundry.staging.verification"],
                                  env=env, capture_output=True, text=True, timeout=10)
            result = json.loads(proc.stdout)
            assert proc.returncode == expected, (argv, result, proc.stderr)
            return result
        mid = "com.macfoundry.no-shadows"
        installed = cli("install-module", str(ROOT / "build/classic-window-modules/NoShadows"))
        digest = installed["dylibSha256"]
        optin = subprocess.run([sys.executable, "-m", "ew_framework", "env-enable", "--store", env["MF_STATE_PATH"],
                                "--note", "explicit staging-only verification"], env=env, capture_output=True, text=True, timeout=5)
        assert optin.returncode == 0, optin.stderr
        for target in ("com.apple.TextEdit", "com.apple.Preview"):
            rejected = cli("stage-module", mid, "--target", target, "--sha256", digest, expected=2)
            assert rejected["kind"] == "validation_error"
            cli("approve", mid, "--target", target, "--sha256", digest)
            stage = cli("stage-module", mid, "--target", target, "--sha256", digest)
            path = Path(stage["stagedPath"])
            expected_root = Path.home() / "Library/Containers" / target / "Data/Library/Application Support/MacFoundry/Verification"
            assert path.is_relative_to(expected_root), path
            try:
                assert stage["sourceSha256"] == stage["stagedSha256"] == digest == sha256_file(path)
                assert stage["codesign"]["verified"] is True
                assert stage["loaded"] is False and stage["securitySettingsChanged"] is False
                reused = cli("stage-module", mid, "--target", target, "--sha256", digest)
                assert reused["reused"] is True and reused["stagedSha256"] == digest
                state = cli("module-status", mid)
                assert state["enabled"] is False and state["runtimeState"]["state"] != "active"
                records.append({"target": target, "sha256": digest, "stage": stage, "reused": True,
                                "active": False, "ownFileRemoved": not stage["reused"]})
            finally:
                # No library was loaded; remove only this verifier's newly created bytes.
                if not stage["reused"] and path.is_file() and sha256_file(path) == digest:
                    path.unlink()
        assert not (work / "policy.json").exists(), "Staging wrote Dock policy"
    report = {"ok": True, "kind": "staging-only-no-app-execution", "appAttachAttempted": False,
              "sdkLoadAttempted": False, "securitySettingsChanged": False, "records": records}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"ok": True, "targets": len(records), "report": str(args.report), "sdkLoadAttempted": False}))


if __name__ == "__main__": main()
