#!/usr/bin/env python3
"""5-step live alignment runner for ZeroSlotFixture.app + DockTileInspector + space-observer.

Read-only against Apple Dock and space-observer. Never attaches/hooks Dock, never switches
Spaces, never touches unrelated apps, and always cleans up ZeroSlotFixture and space-observer.
"""
import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
from dock_calibration import calibrate_dock_width, dock_matches_calibrated

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE_ID = "com.extensionworkbench.ZeroSlotFixture"
DEFAULT_OBSERVER = str(REPO_ROOT / "build/dock-space-observer/space-observer")
DEFAULT_INSPECTOR = str(REPO_ROOT / "build/zero-slot-fixture/DockTileInspector")
DEFAULT_CTL = str(Path(__file__).resolve().with_name("zero_slot_fixture_ctl.py"))
DEFAULT_APP = str(REPO_ROOT / "build/zero-slot-fixture/ZeroSlotFixture.app")
DEFAULT_SOCKET = "/tmp/ew-zero-slot-fixture.sock"
DEFAULT_OUT = str(REPO_ROOT / "build/zero-slot-fixture/alignment-evidence.json")


def run_json(argv, timeout=10.0, check=True):
    res = subprocess.run(argv, text=True, capture_output=True, timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"command failed ({res.returncode}): {argv}\nstdout={res.stdout}\nstderr={res.stderr}")
    return json.loads(res.stdout), res.returncode


def inspect_dock(inspector, bundle_id):
    data, _ = run_json([inspector, "--bundle-id", bundle_id, "--summary", "--compact"], timeout=8.0)
    return data


def poll_dock(inspector, bundle_id, predicate, label, timeout=8.0, settle_reads=2):
    deadline = time.monotonic() + timeout
    last = None
    prev_width = None
    stable = 0
    while time.monotonic() < deadline:
        last = inspect_dock(inspector, bundle_id)
        if predicate(last):
            width = (last.get("axListFrame") or {}).get("width")
            if settle_reads <= 1:
                return last
            if prev_width == width:
                stable += 1
                if stable >= settle_reads:
                    return last
            else:
                prev_width = width
                stable = 1
        else:
            prev_width = None
            stable = 0
        time.sleep(0.15)
    raise RuntimeError(f"DockTileInspector did not satisfy {label}: last={json.dumps(last)}")


class ObserverStream:
    def __init__(self, binary, bundle_id):
        self.binary = binary
        self.bundle_id = bundle_id
        self.proc = None
        self.events = []
        self._q = queue.Queue()
        self._thread = None
        self._stderr = []
        self._err_thread = None

    def start(self):
        self.proc = subprocess.Popen(
            [self.binary, "--bundle", self.bundle_id],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        def _read_out():
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    obj = {"raw": line}
                self.events.append(obj)
                self._q.put(obj)
        def _read_err():
            for line in self.proc.stderr:
                self._stderr.append(line.rstrip())
        self._thread = threading.Thread(target=_read_out, daemon=True)
        self._err_thread = threading.Thread(target=_read_err, daemon=True)
        self._thread.start()
        self._err_thread.start()
        time.sleep(0.4)
        if self.proc.poll() is not None:
            raise RuntimeError(f"space-observer exited early ({self.proc.returncode}): {self._stderr}")

    def wait_for(self, predicate, label, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"space-observer exited while waiting for {label}: {self._stderr}")
            rem = max(0.05, min(0.25, deadline - time.monotonic()))
            try:
                ev = self._q.get(timeout=rem)
            except queue.Empty:
                continue
            if predicate(ev):
                return ev
        raise RuntimeError(f"space-observer timed out waiting for {label}; seen={self.events}")

    def stop(self):
        if not self.proc:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--observer", default=DEFAULT_OBSERVER)
    ap.add_argument("--inspector", default=DEFAULT_INSPECTOR)
    ap.add_argument("--ctl", default=DEFAULT_CTL)
    ap.add_argument("--app", default=DEFAULT_APP)
    ap.add_argument("--bundle-id", default=BUNDLE_ID)
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()

    ctl_base = [sys.executable, args.ctl, "--socket", args.socket, "--app", args.app]

    # Ensure no leftover fixture from a previous interrupted run.
    run_json(ctl_base + ["quit"], check=False)

    observer = ObserverStream(args.observer, args.bundle_id)
    evidence = {
        "ok": False,
        "bundleId": args.bundle_id,
        "observerBinary": args.observer,
        "inspectorBinary": args.inspector,
        "controllerScript": args.ctl,
        "fixtureApp": args.app,
        "socket": args.socket,
        "steps": {},
        "observerEvents": [],
    }

    try:
        baseline_dock = poll_dock(
            args.inspector,
            args.bundle_id,
            lambda d: d.get("slotPresent") is False and int(d.get("matchedTileCount", 0)) == 0,
            "baseline slotPresent=false",
            timeout=5.0,
            settle_reads=2,
        )
        base_dock_pid = baseline_dock["dockPid"]
        base_width = baseline_dock["axListFrame"]["width"]
        evidence["baseline"] = baseline_dock

        observer.start()

        # Step 1: start (0 windows)
        st1, _ = run_json(ctl_base + ["start"])
        assert st1["ok"] and st1["windowCount"] == 0 and st1["minimizedCount"] == 0, st1
        fixture_pid = st1["pid"]
        st1_status, _ = run_json(ctl_base + ["status"])
        assert st1_status["ok"] is True and st1_status["pid"] == fixture_pid and st1_status["windowCount"] == 0 and st1_status["minimizedCount"] == 0 and st1_status["socket"] == args.socket, st1_status
        dock1 = poll_dock(
            args.inspector,
            args.bundle_id,
            lambda d: dock_matches_calibrated(baseline_dock, d, 1),
            "step1 slotPresent=true and calibrated Dock width",
            settle_reads=2,
        )
        cal1 = calibrate_dock_width(baseline_dock, dock1, 1)
        assert dock1["dockPid"] == base_dock_pid and cal1["withinTolerance"], (dock1, cal1)
        obs1 = observer.wait_for(
            lambda e: e.get("bundle") == args.bundle_id and e.get("decision") == "hide" and e.get("reason") == "no_current_windows",
            "step1 observer hide (no_current_windows)",
        )
        evidence["steps"]["1_start"] = {
            "fixture": st1,
            "status": st1_status,
            "dock": dock1,
            "calibration": cal1,
            "observer": obs1,
            "widthDeltaFromBaseline": round(dock1["axListFrame"]["width"] - base_width, 2),
        }

        # Step 2: open-window (1 standard window on current desktop)
        st2, _ = run_json(ctl_base + ["open-window"])
        assert st2["ok"] and st2["pid"] == fixture_pid and st2["windowCount"] == 1 and st2["minimizedCount"] == 0, st2
        obs2 = observer.wait_for(
            lambda e: e.get("bundle") == args.bundle_id and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
            "step2 observer show (normal_on_current_desktop)",
        )
        dock2 = inspect_dock(args.inspector, args.bundle_id)
        assert dock2["dockPid"] == base_dock_pid and dock2["slotPresent"] is True
        evidence["steps"]["2_open_window"] = {"fixture": st2, "dock": dock2, "observer": obs2}

        # Step 3: minimize-window (minimized on known home Space)
        st3, _ = run_json(ctl_base + ["minimize-window"])
        assert st3["ok"] and st3["pid"] == fixture_pid and st3["windowCount"] == 1 and st3["minimizedCount"] == 1, st3
        obs3 = observer.wait_for(
            lambda e: e.get("bundle") == args.bundle_id and e.get("decision") == "show" and e.get("reason") == "minimized_on_known_home",
            "step3 observer show (minimized_on_known_home)",
        )
        dock3 = inspect_dock(args.inspector, args.bundle_id)
        assert dock3["dockPid"] == base_dock_pid and dock3["slotPresent"] is True
        evidence["steps"]["3_minimize_window"] = {"fixture": st3, "dock": dock3, "observer": obs3}

        # Step 4: close-windows (0 windows, app still running, unhooked Dock still holds slot)
        st4, _ = run_json(ctl_base + ["close-windows"])
        assert st4["ok"] and st4["pid"] == fixture_pid and st4["windowCount"] == 0 and st4["minimizedCount"] == 0, st4
        obs4 = observer.wait_for(
            lambda e: e.get("bundle") == args.bundle_id and e.get("decision") == "hide" and e.get("reason") == "no_current_windows",
            "step4 observer hide (no_current_windows)",
        )
        dock4 = poll_dock(
            args.inspector,
            args.bundle_id,
            lambda d: dock_matches_calibrated(baseline_dock, d, 1),
            "step4 unhooked Dock retains calibrated slotPresent=true",
            settle_reads=2,
        )
        cal4 = calibrate_dock_width(baseline_dock, dock4, 1)
        assert dock4["dockPid"] == base_dock_pid and cal4["withinTolerance"], (dock4, cal4)
        evidence["steps"]["4_close_windows"] = {
            "fixture": st4,
            "dock": dock4,
            "calibration": cal4,
            "observer": obs4,
            "widthDeltaFromBaseline": round(dock4["axListFrame"]["width"] - base_width, 2),
        }

        # Step 5: quit (clean exit, Dock restored to baseline, no leftover process/socket)
        st5, _ = run_json(ctl_base + ["quit"])
        assert st5["ok"] and st5["exited"] is True and st5["socketRemoved"] is True, st5
        obs5 = observer.wait_for(
            lambda e: e.get("bundle") == args.bundle_id and e.get("decision") == "hide" and e.get("reason") == "no_running_instance",
            "step5 observer hide (no_running_instance)",
        )
        dock5 = poll_dock(
            args.inspector,
            args.bundle_id,
            lambda d: dock_matches_calibrated(baseline_dock, d, 0),
            "step5 Dock restored (calibrated)",
            settle_reads=2,
        )
        cal5 = calibrate_dock_width(baseline_dock, dock5, 0)
        assert dock5["dockPid"] == base_dock_pid and cal5["withinTolerance"], (dock5, cal5)
        evidence["steps"]["5_quit"] = {
            "fixture": st5,
            "dock": dock5,
            "calibration": cal5,
            "observer": obs5,
            "widthDeltaFromBaseline": round(dock5["axListFrame"]["width"] - base_width, 2),
        }
        evidence["ok"] = True
    finally:
        observer.stop()
        try:
            run_json(ctl_base + ["quit"], check=False)
        except Exception:
            pass
        evidence["observerEvents"] = observer.events
        evidence["socketExistsAfterCleanup"] = os.path.lexists(args.socket)
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    print(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if evidence["ok"] and not evidence["socketExistsAfterCleanup"] else 1


if __name__ == "__main__":
    sys.exit(main())
