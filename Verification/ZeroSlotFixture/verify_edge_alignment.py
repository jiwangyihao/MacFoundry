#!/usr/bin/env python3
"""Milestone 5A-2 Cmd+H zero-false-hide & rapid-cycle live alignment verification.

Read-only against Apple Dock and space-observer. Never attaches/hooks Dock, never switches
Spaces, never touches WeChat/Edge/TeRN, and scopes space-observer strictly via --bundle.

Scenarios:
  1. ZeroSlotFixture Cmd+H + rapid-cycle:
     start(0) -> open w1 (show) -> hide-app (appHidden=true, observer=unknown, NEVER hide for 2.5s)
     -> unhide-app (appHidden=false, observer=show) -> rapid-cycle (3x @ 80ms, same PID, settles show)
     -> close-windows (0 windows, observer=hide; unhooked Dock slotPresent=true)
     -> quit (Dock restored, socket removed)
  2. Built-in macOS TextEdit (/System/Applications/TextEdit.app) Cmd+H zero-false-hide:
     confirm TextEdit not running -> launch via `open -gj -a /System/Applications/TextEdit.app <tmp.txt>`
     -> unhide without activation -> open doc => show
     -> NSRunningApplication.hide (Cmd+H) => unknown (NEVER hide for 2.5s!)
     -> unhide => show -> close document via AXCloseButton leaving 0 windows => hide
     -> cleanly terminate TextEdit & delete temp file, Dock restored with zero trace.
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
BUNDLE_FIXTURE = "com.extensionworkbench.ZeroSlotFixture"
BUNDLE_TEXTEDIT = "com.apple.TextEdit"
TEXTEDIT_APP = "/System/Applications/TextEdit.app"
DEFAULT_OBSERVER = str(REPO_ROOT / "build/dock-space-observer/space-observer")
DEFAULT_INSPECTOR = str(REPO_ROOT / "build/zero-slot-fixture/DockTileInspector")
DEFAULT_CTL = str(Path(__file__).resolve().with_name("zero_slot_fixture_ctl.py"))
DEFAULT_OUT = str(REPO_ROOT / "build/zero-slot-fixture/edge-alignment-evidence.json")
SOCK_FIXTURE = "/tmp/ew-zero-slot-fixture.sock"

SWIFT_APP_HELPER = r'''
import AppKit
import ApplicationServices
import Foundation

func emit(_ obj: [String: Any]) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([0x0a]))
    exit(0)
}

func axAttr(_ el: AXUIElement, _ key: String) -> AnyObject? {
    var v: CFTypeRef?
    return AXUIElementCopyAttributeValue(el, key as CFString, &v) == .success ? v : nil
}

guard CommandLine.arguments.count >= 3 else {
    emit(["ok": false, "error": "usage"])
}
let action = CommandLine.arguments[1]
let bundleId = CommandLine.arguments[2]
let apps = NSRunningApplication.runningApplications(withBundleIdentifier: bundleId)

if action == "status" {
    if apps.isEmpty {
        emit(["ok": true, "running": false, "bundleId": bundleId, "pids": []])
    }
    let app = apps[0]
    var axWins = -1
    if AXIsProcessTrusted() {
        let el = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(el, 1.0)
        if let arr = axAttr(el, kAXWindowsAttribute) as? [AXUIElement] {
            axWins = arr.count
        }
    }
    emit([
        "ok": true,
        "running": true,
        "bundleId": bundleId,
        "pid": Int(app.processIdentifier),
        "pids": apps.map { Int($0.processIdentifier) },
        "isHidden": app.isHidden,
        "isActive": app.isActive,
        "axWindowCount": axWins,
    ])
}

guard let app = apps.first else {
    emit(["ok": false, "running": false, "bundleId": bundleId, "error": "not_running"])
}
let pid = Int(app.processIdentifier)

if action == "hide" {
    let called = app.hide()
    let deadline = Date().addingTimeInterval(2.5)
    while !app.isHidden && Date() < deadline {
        RunLoop.current.run(until: Date().addingTimeInterval(0.04))
    }
    emit(["ok": app.isHidden, "action": "hide", "called": called, "pid": pid, "isHidden": app.isHidden])
}

if action == "unhide" {
    let called = app.unhide()
    let deadline = Date().addingTimeInterval(2.5)
    while app.isHidden && Date() < deadline {
        RunLoop.current.run(until: Date().addingTimeInterval(0.04))
    }
    emit(["ok": !app.isHidden, "action": "unhide", "called": called, "pid": pid, "isHidden": app.isHidden, "isActive": app.isActive])
}

if action == "close-windows" {
    guard AXIsProcessTrusted() else {
        emit(["ok": false, "action": "close-windows", "error": "ax_not_trusted"])
    }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, 1.0)
    let wins = (axAttr(axApp, kAXWindowsAttribute) as? [AXUIElement]) ?? []
    var pressed = 0
    for w in wins {
        if let closeBtn = axAttr(w, kAXCloseButtonAttribute) {
            let btn = closeBtn as! AXUIElement
            if AXUIElementPerformAction(btn, kAXPressAction as CFString) == .success {
                pressed += 1
            }
        }
    }
    let deadline = Date().addingTimeInterval(3.0)
    var remaining = wins.count
    while Date() < deadline {
        let cur = (axAttr(axApp, kAXWindowsAttribute) as? [AXUIElement]) ?? []
        remaining = cur.count
        if remaining == 0 { break }
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
    }
    emit(["ok": remaining == 0, "action": "close-windows", "pid": pid, "pressed": pressed, "remainingWindows": remaining, "terminated": app.isTerminated])
}

if action == "terminate" {
    let called = app.terminate()
    let deadline = Date().addingTimeInterval(4.0)
    while !app.isTerminated && Date() < deadline {
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
    }
    emit(["ok": app.isTerminated, "action": "terminate", "called": called, "pid": pid, "terminated": app.isTerminated])
}

emit(["ok": false, "error": "unknown_action"])
'''


def run_json(argv, timeout=12.0, check=True):
    res = subprocess.run(argv, text=True, capture_output=True, timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"command failed ({res.returncode}): {argv}\nstdout={res.stdout}\nstderr={res.stderr}")
    return json.loads(res.stdout), res.returncode


def app_helper(action, bundle_id, timeout=15.0):
    res = subprocess.run(
        ["/usr/bin/swift", "-", action, bundle_id],
        input=SWIFT_APP_HELPER,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        raise RuntimeError(f"swift app_helper({action}, {bundle_id}) failed: {res.stderr}")
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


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
            w = last.get("axListFrame", {}).get("width")
            if settle_reads <= 1:
                return last
            if prev_width == w:
                stable += 1
                if stable >= settle_reads:
                    return last
            else:
                prev_width = w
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
        self._stderr = []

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
        threading.Thread(target=_read_out, daemon=True).start()
        threading.Thread(target=_read_err, daemon=True).start()
        time.sleep(0.35)
        if self.proc.poll() is not None:
            raise RuntimeError(f"space-observer exited early ({self.proc.returncode}): {self._stderr}")

    def drain(self):
        drained = []
        while True:
            try:
                drained.append(self._q.get_nowait())
            except queue.Empty:
                break
        return drained

    def wait_for(self, predicate, label, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"space-observer exited while waiting for {label}: {self._stderr}")
            rem = max(0.05, min(0.2, deadline - time.monotonic()))
            try:
                ev = self._q.get(timeout=rem)
            except queue.Empty:
                continue
            if predicate(ev):
                return ev
        raise RuntimeError(f"space-observer timed out waiting for {label}; seen={self.events}")

    def assert_no_event_for(self, seconds, forbidden_predicate, label):
        deadline = time.monotonic() + seconds
        seen_during = []
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"space-observer exited during stability check ({label}): {self._stderr}")
            rem = max(0.05, min(0.2, deadline - time.monotonic()))
            try:
                ev = self._q.get(timeout=rem)
            except queue.Empty:
                continue
            seen_during.append(ev)
            if forbidden_predicate(ev):
                raise RuntimeError(f"forbidden observer event during {label}: {ev}")
        return seen_during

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


def run_fixture_cmd_h_and_rapid_cycle(args):
    ctl = [sys.executable, args.ctl, "--app", "ZeroSlotFixture"]
    run_json(ctl + ["quit"], check=False)
    baseline = poll_dock(
        args.inspector, BUNDLE_FIXTURE,
        lambda d: d.get("slotPresent") is False and int(d.get("matchedTileCount", 0)) == 0,
        "fixture baseline absent",
        timeout=5.0,
    )
    base_dock_pid = baseline["dockPid"]
    base_width = baseline["axListFrame"]["width"]

    obs = ObserverStream(args.observer, BUNDLE_FIXTURE)
    out = {"baseline": baseline, "steps": {}, "observerEvents": []}
    try:
        obs.start()

        # 1. start(0 windows) -> hide
        st_start, _ = run_json(ctl + ["start"])
        assert st_start["ok"] is True and st_start["appHidden"] is False and st_start["windowCount"] == 0, st_start
        pid = st_start["pid"]
        obs_start = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_FIXTURE and e.get("decision") == "hide" and e.get("reason") == "no_current_windows",
            "fixture start hide",
        )
        out["steps"]["1_start"] = {"fixture": st_start, "observer": obs_start}

        # 2. open w1 -> show
        st_open, _ = run_json(ctl + ["open-window", "--id", "w1"])
        assert st_open["ok"] is True and st_open["windowCount"] == 1 and st_open["appHidden"] is False, st_open
        obs_open = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_FIXTURE and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
            "fixture open w1 show",
        )
        dock_open = poll_dock(
            args.inspector, BUNDLE_FIXTURE,
            lambda d: dock_matches_calibrated(baseline, d, 1),
            "fixture open slotPresent=true (calibrated)",
        )
        cal_open = calibrate_dock_width(baseline, dock_open, 1)
        assert dock_open["dockPid"] == base_dock_pid and cal_open["withinTolerance"], (dock_open, cal_open)
        out["steps"]["2_open_w1"] = {"fixture": st_open, "observer": obs_open, "dock": dock_open, "calibration": cal_open}

        # 3. hide-app (Cmd+H) -> appHidden=true, observer=unknown, NEVER hide for 2.5s
        st_hide, _ = run_json(ctl + ["hide-app"])
        assert st_hide["ok"] is True and st_hide["appHidden"] is True and st_hide["pid"] == pid, st_hide
        st_hide_status, _ = run_json(ctl + ["status"])
        assert st_hide_status["ok"] is True and st_hide_status["appHidden"] is True and st_hide_status["windowCount"] == 1, st_hide_status
        obs_hide = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_FIXTURE and e.get("decision") == "unknown" and e.get("reason") == "window_census_unreadable",
            "fixture hide-app unknown",
        )
        assert obs_hide.get("effective") == 1, obs_hide
        obs.assert_no_event_for(
            2.5,
            lambda e: e.get("bundle") == BUNDLE_FIXTURE and e.get("decision") == "hide",
            "fixture hidden must NEVER emit hide",
        )
        dock_hidden = inspect_dock(args.inspector, BUNDLE_FIXTURE)
        assert dock_hidden["dockPid"] == base_dock_pid and dock_hidden["slotPresent"] is True and int(dock_hidden.get("matchedTileCount", 0)) == 1, dock_hidden
        out["steps"]["3_hide_app_cmd_h"] = {
            "fixture": st_hide,
            "status": st_hide_status,
            "observer": obs_hide,
            "dock": dock_hidden,
            "zeroFalseHideObservedSeconds": 2.5,
        }

        # 4. unhide-app -> appHidden=false, observer=show
        st_unhide, _ = run_json(ctl + ["unhide-app"])
        assert st_unhide["ok"] is True and st_unhide["appHidden"] is False and st_unhide["pid"] == pid, st_unhide
        obs_unhide = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_FIXTURE and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
            "fixture unhide-app show",
        )
        assert obs_unhide.get("effective") == 1, obs_unhide
        out["steps"]["4_unhide_app"] = {"fixture": st_unhide, "observer": obs_unhide}

        # 5. rapid-cycle (3x @ 80ms) -> same PID, windowCount=1, settles on show
        obs.drain()
        st_cycle, _ = run_json(ctl + ["rapid-cycle", "--count", "3", "--interval-ms", "80", "--id", "w1"])
        assert st_cycle["ok"] is True and st_cycle["pid"] == pid and len(st_cycle["cycles"]) == 3, st_cycle
        assert st_cycle["finalStatus"]["windowCount"] == 1 and st_cycle["finalStatus"]["appHidden"] is False, st_cycle
        time.sleep(0.6)
        cycle_events = obs.drain()
        latest_decision = obs.events[-1]["decision"] if obs.events else None
        if latest_decision != "show":
            obs_settled = obs.wait_for(
                lambda e: e.get("bundle") == BUNDLE_FIXTURE and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
                "fixture rapid-cycle settle show",
            )
            cycle_events.append(obs_settled)
        else:
            obs_settled = obs.events[-1]
        out["steps"]["5_rapid_cycle"] = {
            "fixture": st_cycle,
            "eventsDuringCycle": cycle_events,
            "settledObserver": obs_settled,
        }

        # 6. close-windows -> 0 windows -> hide (unhooked Dock keeps slot)
        st_close, _ = run_json(ctl + ["close-windows"])
        assert st_close["ok"] is True and st_close["pid"] == pid and st_close["windowCount"] == 0, st_close
        obs_close = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_FIXTURE and e.get("decision") == "hide" and e.get("reason") == "no_current_windows",
            "fixture close-windows hide",
        )
        dock_close = poll_dock(
            args.inspector, BUNDLE_FIXTURE,
            lambda d: dock_matches_calibrated(baseline, d, 1),
            "fixture close-windows unhooked Dock slotPresent=true (calibrated)",
        )
        cal_close = calibrate_dock_width(baseline, dock_close, 1)
        assert dock_close["dockPid"] == base_dock_pid and cal_close["withinTolerance"], (dock_close, cal_close)
        out["steps"]["6_close_windows"] = {"fixture": st_close, "observer": obs_close, "dock": dock_close, "calibration": cal_close}

        # 7. quit -> clean exit, Dock restored
        st_quit, _ = run_json(ctl + ["quit"])
        assert st_quit["ok"] is True and st_quit["exited"] is True and st_quit["socketRemoved"] is True, st_quit
        obs_quit = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_FIXTURE and e.get("decision") == "hide" and e.get("reason") == "no_running_instance",
            "fixture quit no_running_instance",
        )
        dock_quit = poll_dock(
            args.inspector, BUNDLE_FIXTURE,
            lambda d: dock_matches_calibrated(baseline, d, 0),
            "fixture quit Dock restored (calibrated)",
        )
        cal_quit = calibrate_dock_width(baseline, dock_quit, 0)
        assert dock_quit["dockPid"] == base_dock_pid and cal_quit["withinTolerance"], (dock_quit, cal_quit)
        out["steps"]["7_quit"] = {"fixture": st_quit, "observer": obs_quit, "dock": dock_quit, "calibration": cal_quit}
        out["ok"] = True
    finally:
        obs.stop()
        try:
            run_json(ctl + ["quit"], check=False)
        except Exception:
            pass
        out["observerEvents"] = obs.events
    return out


def run_textedit_cmd_h(args):
    pre = app_helper("status", BUNDLE_TEXTEDIT)
    if pre.get("running"):
        raise RuntimeError(f"Refusing to touch already-running TextEdit: {pre}")

    baseline = poll_dock(
        args.inspector, BUNDLE_TEXTEDIT,
        lambda d: d.get("dockPid") is not None,
        "TextEdit baseline Dock snapshot",
        timeout=5.0,
    )
    base_dock_pid = baseline["dockPid"]
    base_width = baseline["axListFrame"]["width"]
    base_slot = baseline["slotPresent"]
    base_target = int(baseline.get("matchedTileCount", 0))

    tmp_doc = Path(f"/tmp/ew-textedit-edge-probe-{os.getpid()}.txt")
    tmp_doc.write_text("ExtensionWorkbench Milestone 5A-2 TextEdit Cmd+H zero-false-hide probe\n", encoding="utf-8")

    obs = ObserverStream(args.observer, BUNDLE_TEXTEDIT)
    out = {"baseline": baseline, "preCheck": pre, "tempDoc": str(tmp_doc), "steps": {}, "observerEvents": []}
    try:
        obs.start()

        # 1. Launch via `open -gj -a /System/Applications/TextEdit.app <tmp_doc>` (non-activating, hidden)
        subprocess.run(["/usr/bin/open", "-gj", "-a", TEXTEDIT_APP, str(tmp_doc)], check=True, timeout=10.0)
        deadline = time.monotonic() + 8.0
        st_launch = None
        while time.monotonic() < deadline:
            st_launch = app_helper("status", BUNDLE_TEXTEDIT)
            if st_launch.get("running"):
                break
            time.sleep(0.15)
        assert st_launch and st_launch.get("running"), f"TextEdit did not start: {st_launch}"
        te_pid = st_launch["pid"]

        # Unhide without activation so its open document is visible on current Space -> observer=show
        st_unhide0 = app_helper("unhide", BUNDLE_TEXTEDIT)
        assert st_unhide0.get("ok") is True and st_unhide0.get("isHidden") is False, st_unhide0
        obs_show = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_TEXTEDIT and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
            "TextEdit open doc show",
        )
        st_open = app_helper("status", BUNDLE_TEXTEDIT)
        assert st_open.get("pid") == te_pid and st_open.get("axWindowCount", 0) >= 1 and st_open.get("isHidden") is False, st_open
        dock_open = poll_dock(
            args.inspector, BUNDLE_TEXTEDIT,
            lambda d: dock_matches_calibrated(baseline, d, 1),
            "TextEdit Dock slotPresent=true (calibrated)",
        )
        cal_open = calibrate_dock_width(baseline, dock_open, 1)
        assert dock_open["dockPid"] == base_dock_pid and cal_open["withinTolerance"], (dock_open, cal_open)
        out["steps"]["1_launch_open_doc_show"] = {
            "launchStatus": st_launch,
            "unhideInitial": st_unhide0,
            "status": st_open,
            "observer": obs_show,
            "dock": dock_open,
            "calibration": cal_open,
        }

        # 2. Hide TextEdit via NSRunningApplication.hide (Cmd+H) -> observer=unknown, NEVER hide for 2.5s
        st_hide = app_helper("hide", BUNDLE_TEXTEDIT)
        assert st_hide.get("ok") is True and st_hide.get("isHidden") is True, st_hide
        obs_hide = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_TEXTEDIT and e.get("decision") == "unknown" and e.get("reason") == "window_census_unreadable",
            "TextEdit hide unknown",
        )
        assert obs_hide.get("effective") == 1, obs_hide
        obs.assert_no_event_for(
            2.5,
            lambda e: e.get("bundle") == BUNDLE_TEXTEDIT and e.get("decision") == "hide",
            "TextEdit hidden must NEVER emit hide",
        )
        out["steps"]["2_hide_cmd_h_unknown"] = {
            "hide": st_hide,
            "observer": obs_hide,
            "zeroFalseHideObservedSeconds": 2.5,
        }

        # 3. Unhide TextEdit -> observer=show
        st_unhide = app_helper("unhide", BUNDLE_TEXTEDIT)
        assert st_unhide.get("ok") is True and st_unhide.get("isHidden") is False, st_unhide
        obs_unhide = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_TEXTEDIT and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
            "TextEdit unhide show",
        )
        assert obs_unhide.get("effective") == 1, obs_unhide
        out["steps"]["3_unhide_show"] = {"unhide": st_unhide, "observer": obs_unhide}

        # 4. Close document leaving 0 windows -> observer=hide (no_current_windows)
        st_close = app_helper("close-windows", BUNDLE_TEXTEDIT)
        assert st_close.get("ok") is True and st_close.get("remainingWindows") == 0, st_close
        obs_zero = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_TEXTEDIT and e.get("decision") == "hide" and e.get("reason") in ("no_current_windows", "no_running_instance"),
            "TextEdit 0 windows hide",
        )
        assert obs_zero.get("reason") == "no_current_windows", f"Expected 0-window running hide, got {obs_zero}"
        st_zero = app_helper("status", BUNDLE_TEXTEDIT)
        assert st_zero.get("running") is True and st_zero.get("pid") == te_pid and st_zero.get("axWindowCount") == 0, st_zero
        out["steps"]["4_close_doc_zero_windows_hide"] = {
            "close": st_close,
            "status": st_zero,
            "observer": obs_zero,
        }

        # 5. Cleanly terminate TextEdit leaving zero trace
        st_term = app_helper("terminate", BUNDLE_TEXTEDIT)
        assert st_term.get("ok") is True and st_term.get("terminated") is True, st_term
        obs_quit = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_TEXTEDIT and e.get("decision") == "hide" and e.get("reason") == "no_running_instance",
            "TextEdit terminate no_running_instance",
        )
        dock_restored = poll_dock(
            args.inspector, BUNDLE_TEXTEDIT,
            lambda d: dock_matches_calibrated(baseline, d, base_target, expect_slot_present=base_slot),
            "TextEdit Dock restored (calibrated)",
        )
        cal_restored = calibrate_dock_width(baseline, dock_restored, base_target)
        assert dock_restored["dockPid"] == base_dock_pid and cal_restored["withinTolerance"], (dock_restored, cal_restored)
        st_after = app_helper("status", BUNDLE_TEXTEDIT)
        assert st_after.get("running") is False, st_after
        out["steps"]["5_quit_clean"] = {
            "terminate": st_term,
            "postStatus": st_after,
            "observer": obs_quit,
            "dock": dock_restored,
            "calibration": cal_restored,
        }
        out["ok"] = True
    finally:
        obs.stop()
        try:
            st_chk = app_helper("status", BUNDLE_TEXTEDIT)
            if st_chk.get("running"):
                app_helper("terminate", BUNDLE_TEXTEDIT)
        except Exception:
            pass
        try:
            if tmp_doc.exists():
                tmp_doc.unlink()
        except OSError:
            pass
        out["tempDocExistsAfterCleanup"] = tmp_doc.exists()
        out["observerEvents"] = obs.events
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--observer", default=DEFAULT_OBSERVER)
    ap.add_argument("--inspector", default=DEFAULT_INSPECTOR)
    ap.add_argument("--ctl", default=DEFAULT_CTL)
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()

    evidence = {
        "ok": False,
        "observerBinary": args.observer,
        "inspectorBinary": args.inspector,
        "controllerScript": args.ctl,
        "observerRuntimeModeNote": "Runs real space-observer binary; when AXIsProcessTrusted() is true it executes AX path (Reader::read running.isHidden -> readable=false -> unknown/window_census_unreadable); Observer.mm WindowServer fallback applies the identical hidden -> readable=false rule.",
        "scenarios": {},
    }
    try:
        s1 = run_fixture_cmd_h_and_rapid_cycle(args)
        evidence["scenarios"]["fixture_cmd_h_and_rapid_cycle"] = s1
        s2 = run_textedit_cmd_h(args)
        evidence["scenarios"]["textedit_cmd_h_zero_false_hide"] = s2
        evidence["ok"] = bool(s1.get("ok") and s2.get("ok"))
    finally:
        evidence["socketExistsAfterCleanup"] = os.path.lexists(SOCK_FIXTURE)
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    print(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True))
    clean = (not evidence["socketExistsAfterCleanup"]) and (not evidence["scenarios"].get("textedit_cmd_h_zero_false_hide", {}).get("tempDocExistsAfterCleanup", False))
    return 0 if evidence["ok"] and clean else 1


if __name__ == "__main__":
    sys.exit(main())
