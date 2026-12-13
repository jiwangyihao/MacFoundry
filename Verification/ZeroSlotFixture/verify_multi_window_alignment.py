#!/usr/bin/env python3
"""Non-disruptive live alignment verification for Milestone 4B-1 on Mac M5.

Never attaches/hooks Dock, never switches Spaces, never enters fullscreen, and scopes
space-observer strictly via --bundle to avoid touching unrelated apps (WeChat/Edge/TeRN).

Scenarios:
  1. Same-app multi-window (ZeroSlotFixture):
     start(0) -> open w1 + open w2 (show) -> close-window w1 (still show across reconcile!)
     -> minimize-window w2 (still show / minimized_on_known_home)
     -> unminimize-window w2 (show / normal_on_current_desktop)
     -> minimize-window w2 (show / minimized_on_known_home)
     -> close-window w2 (0 windows, hide!) -> quit (Dock restored)
  2. Dual independent unpinned apps (ZeroSlotFixture + ZeroSlotFixtureB):
     start both -> ZeroSlotFixture stays 0 windows (hide), ZeroSlotFixtureB opens w1 (show)
     -> DockTileInspector confirms both bundleIds present simultaneously (+2 app tiles)
     -> quit both, verify both sockets removed and Dock restored to exact baseline.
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
BUNDLE_A = "com.extensionworkbench.ZeroSlotFixture"
BUNDLE_B = "com.extensionworkbench.ZeroSlotFixtureB"
SOCK_A = "/tmp/ew-zero-slot-fixture.sock"
SOCK_B = "/tmp/ew-zero-slot-fixture-b.sock"
DEFAULT_OBSERVER = str(REPO_ROOT / "build/dock-space-observer/space-observer")
DEFAULT_INSPECTOR = str(REPO_ROOT / "build/zero-slot-fixture/DockTileInspector")
DEFAULT_CTL = str(Path(__file__).resolve().with_name("zero_slot_fixture_ctl.py"))
DEFAULT_OUT = str(REPO_ROOT / "build/zero-slot-fixture/multi-window-alignment-evidence.json")


def run_json(argv, timeout=12.0, check=True):
    res = subprocess.run(argv, text=True, capture_output=True, timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"command failed ({res.returncode}): {argv}\nstdout={res.stdout}\nstderr={res.stderr}")
    return json.loads(res.stdout), res.returncode


def inspect_dock(inspector, bundle_ids):
    cmd = [inspector]
    for bid in bundle_ids:
        cmd.extend(["--bundle-id", bid])
    cmd.extend(["--summary", "--compact"])
    data, _ = run_json(cmd, timeout=8.0)
    return data


def poll_dock(inspector, bundle_ids, predicate, label, timeout=8.0, settle_reads=1):
    deadline = time.monotonic() + timeout
    last = None
    prev_width = None
    stable_hits = 0
    while time.monotonic() < deadline:
        last = inspect_dock(inspector, bundle_ids)
        if predicate(last):
            width = last.get("axListFrame", {}).get("width")
            if settle_reads <= 1:
                return last
            if prev_width == width:
                stable_hits += 1
                if stable_hits >= settle_reads:
                    return last
            else:
                prev_width = width
                stable_hits = 1
        else:
            prev_width = None
            stable_hits = 0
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
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"space-observer exited during stability check ({label}): {self._stderr}")
            rem = max(0.05, min(0.2, deadline - time.monotonic()))
            try:
                ev = self._q.get(timeout=rem)
            except queue.Empty:
                continue
            if forbidden_predicate(ev):
                raise RuntimeError(f"unexpected observer event during {label}: {ev}")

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


def run_multi_window_scenario(args, baseline):
    ctl_a = [sys.executable, args.ctl, "--app", "ZeroSlotFixture"]
    obs = ObserverStream(args.observer, BUNDLE_A)
    result = {"steps": {}, "observerEvents": []}
    base_dock_pid = baseline["dockPid"]
    base_total = baseline["totalTileCount"]
    base_app = baseline["applicationTileCount"]
    base_width = baseline["axListFrame"]["width"]

    try:
        obs.start()

        # 1. start (0 windows)
        st_start, _ = run_json(ctl_a + ["start"])
        assert st_start["ok"] is True and st_start["windowCount"] == 0 and st_start["fullscreenCount"] == 0, st_start
        pid = st_start["pid"]
        obs_start = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_A and e.get("decision") == "hide" and e.get("reason") == "no_current_windows",
            "multi-window start hide",
        )
        dock_start = poll_dock(
            args.inspector, [BUNDLE_A],
            lambda d: dock_matches_calibrated(baseline, d, 1),
            "multi-window start slotPresent=true (calibrated)",
            settle_reads=2,
        )
        cal_start = calibrate_dock_width(baseline, dock_start, 1)
        assert dock_start["dockPid"] == base_dock_pid and cal_start["withinTolerance"], (dock_start, cal_start)
        result["steps"]["1_start"] = {"fixture": st_start, "observer": obs_start, "dock": dock_start, "calibration": cal_start}

        # 2. open w1 + open w2 -> show
        st_w1, _ = run_json(ctl_a + ["open-window", "--id", "w1"])
        assert st_w1["ok"] is True and st_w1["id"] == "w1" and st_w1["windowCount"] == 1, st_w1
        obs_w1 = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_A and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
            "multi-window open w1 show",
        )
        st_w2, _ = run_json(ctl_a + ["open-window", "--id", "w2"])
        assert st_w2["ok"] is True and st_w2["id"] == "w2" and st_w2["windowCount"] == 2, st_w2
        st_both, _ = run_json(ctl_a + ["status"])
        assert st_both["ok"] is True and st_both["windowCount"] == 2 and st_both["minimizedCount"] == 0 and st_both["fullscreenCount"] == 0, st_both
        assert [w["id"] for w in st_both["windows"]] == ["w1", "w2"], st_both
        for w in st_both["windows"]:
            assert set(["id", "windowNumber", "minimized", "isFullscreen", "onActiveSpace"]).issubset(w.keys()), w
            assert w["minimized"] is False and w["isFullscreen"] is False and w["onActiveSpace"] is True, w
        result["steps"]["2_open_w1_w2"] = {"openW1": st_w1, "openW2": st_w2, "status": st_both, "observer": obs_w1}

        # 3. close-window --id w1 -> w2 remains, observer MUST stay show (effective=1) across 2s reconcile
        st_close1, _ = run_json(ctl_a + ["close-window", "--id", "w1"])
        assert st_close1["ok"] is True and st_close1["windowCount"] == 1 and [w["id"] for w in st_close1["windows"]] == ["w2"], st_close1
        obs.assert_no_event_for(
            2.5,
            lambda e: e.get("bundle") == BUNDLE_A and (e.get("decision") != "show" or e.get("effective") != 1),
            "close w1 leaving w2 open (must remain show)",
        )
        result["steps"]["3_close_w1_keep_w2"] = {
            "fixture": st_close1,
            "observerRetained": obs.events[-1],
            "verifiedStableSeconds": 2.5,
        }

        def minimize_expect_known_home(win_id, label):
            retries = []
            for attempt in range(1, 4):
                st_min, _ = run_json(ctl_a + ["minimize-window", "--id", win_id])
                assert st_min["ok"] is True and st_min["windowCount"] == 1 and st_min["minimizedCount"] == 1, st_min
                assert st_min["windows"][0]["id"] == win_id and st_min["windows"][0]["minimized"] is True, st_min
                ev = obs.wait_for(
                    lambda e: e.get("bundle") == BUNDLE_A and (
                        (e.get("decision") == "show" and e.get("reason") == "minimized_on_known_home")
                        or (e.get("decision") == "unknown" and e.get("reason") == "minimized_home_unknown")
                        or e.get("decision") == "hide"
                    ),
                    label,
                )
                assert ev.get("decision") != "hide", f"unexpected hide on minimize ({label}): {ev}"
                if ev.get("decision") == "show" and ev.get("reason") == "minimized_on_known_home":
                    return st_min, ev, retries
                assert ev.get("effective") == 1, f"lost effective=1 on transient animation timeout: {ev}"
                retries.append({"attempt": attempt, "event": ev})
                st_rec, _ = run_json(ctl_a + ["unminimize-window", "--id", win_id])
                assert st_rec["ok"] is True and st_rec["minimizedCount"] == 0, st_rec
                obs.wait_for(
                    lambda e: e.get("bundle") == BUNDLE_A and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
                    f"{label} recovery unminimize show",
                )
                time.sleep(0.35)
            raise RuntimeError(f"{label} still hit animation AX timeout after retries: {retries}")

        # 4. minimize-window --id w2 -> still show (minimized_on_known_home)
        st_min2, obs_min2, min2_retries = minimize_expect_known_home("w2", "minimize w2 keeps show (minimized_on_known_home)")
        result["steps"]["4_minimize_w2"] = {
            "fixture": st_min2,
            "observer": obs_min2,
            "animationTimeoutRetries": min2_retries,
        }

        # 5. unminimize-window --id w2 -> show (normal_on_current_desktop), then re-minimize to test closing minimized w2
        st_unmin2, _ = run_json(ctl_a + ["unminimize-window", "--id", "w2"])
        assert st_unmin2["ok"] is True and st_unmin2["windowCount"] == 1 and st_unmin2["minimizedCount"] == 0, st_unmin2
        assert st_unmin2["windows"][0]["minimized"] is False, st_unmin2
        obs_unmin2 = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_A and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
            "unminimize w2 returns to normal_on_current_desktop",
        )
        st_remin2, obs_remin2, remin2_retries = minimize_expect_known_home("w2", "re-minimize w2 before final close")
        result["steps"]["5_unminimize_and_reminimize_w2"] = {
            "unminimize": st_unmin2,
            "observerUnminimize": obs_unmin2,
            "reminimize": st_remin2,
            "observerReminimize": obs_remin2,
            "animationTimeoutRetries": remin2_retries,
        }

        # 6. close-window --id w2 -> 0 windows -> hide (no_current_windows)
        st_close2, _ = run_json(ctl_a + ["close-window", "--id", "w2"])
        assert st_close2["ok"] is True and st_close2["pid"] == pid and st_close2["windowCount"] == 0 and st_close2["minimizedCount"] == 0, st_close2
        obs_close2 = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_A and e.get("decision") == "hide" and e.get("reason") == "no_current_windows",
            "close w2 transitions to hide",
        )
        dock_close2 = poll_dock(
            args.inspector, [BUNDLE_A],
            lambda d: dock_matches_calibrated(baseline, d, 1),
            "close w2 unhooked Dock retains calibrated slot",
            settle_reads=2,
        )
        cal_close2 = calibrate_dock_width(baseline, dock_close2, 1)
        assert dock_close2["dockPid"] == base_dock_pid and cal_close2["withinTolerance"], (dock_close2, cal_close2)
        result["steps"]["6_close_w2_zero_windows"] = {"fixture": st_close2, "observer": obs_close2, "dock": dock_close2, "calibration": cal_close2}

        # 7. quit -> hide (no_running_instance), Dock restored
        st_quit, _ = run_json(ctl_a + ["quit"])
        assert st_quit["ok"] is True and st_quit["exited"] is True and st_quit["socketRemoved"] is True, st_quit
        obs_quit = obs.wait_for(
            lambda e: e.get("bundle") == BUNDLE_A and e.get("decision") == "hide" and e.get("reason") == "no_running_instance",
            "multi-window quit no_running_instance",
        )
        dock_quit = poll_dock(
            args.inspector, [BUNDLE_A],
            lambda d: dock_matches_calibrated(baseline, d, 0),
            "multi-window quit restores Dock (calibrated)",
            settle_reads=2,
        )
        cal_quit = calibrate_dock_width(baseline, dock_quit, 0)
        assert dock_quit["dockPid"] == base_dock_pid and cal_quit["withinTolerance"], (dock_quit, cal_quit)
        result["steps"]["7_quit"] = {"fixture": st_quit, "observer": obs_quit, "dock": dock_quit, "calibration": cal_quit}
        result["ok"] = True
    finally:
        obs.stop()
        try:
            run_json(ctl_a + ["quit"], check=False)
        except Exception:
            pass
        result["observerEvents"] = obs.events
    return result


def run_dual_app_scenario(args, baseline):
    ctl_a = [sys.executable, args.ctl, "--app", "ZeroSlotFixture"]
    ctl_b = [sys.executable, args.ctl, "--app", "ZeroSlotFixtureB"]
    obs_a = ObserverStream(args.observer, BUNDLE_A)
    obs_b = ObserverStream(args.observer, BUNDLE_B)
    result = {"steps": {}, "observerAEvents": [], "observerBEvents": []}
    base_dock_pid = baseline["dockPid"]
    base_total = baseline["totalTileCount"]
    base_app = baseline["applicationTileCount"]
    base_width = baseline["axListFrame"]["width"]

    try:
        obs_a.start()
        obs_b.start()

        # 1. Start both independent unpinned apps; open 1 window only in ZeroSlotFixtureB
        st_a, _ = run_json(ctl_a + ["start"])
        st_b, _ = run_json(ctl_b + ["start"])
        assert st_a["ok"] is True and st_a["bundleId"] == BUNDLE_A and st_a["socket"] == SOCK_A and st_a["windowCount"] == 0, st_a
        assert st_b["ok"] is True and st_b["bundleId"] == BUNDLE_B and st_b["socket"] == SOCK_B and st_b["windowCount"] == 0, st_b
        assert st_a["pid"] != st_b["pid"], (st_a, st_b)

        st_b_open, _ = run_json(ctl_b + ["open-window", "--id", "w1"])
        assert st_b_open["ok"] is True and st_b_open["windowCount"] == 1 and st_b_open["id"] == "w1", st_b_open

        ev_a = obs_a.wait_for(
            lambda e: e.get("bundle") == BUNDLE_A and e.get("decision") == "hide" and e.get("reason") == "no_current_windows",
            "dual-app ZeroSlotFixture hide",
        )
        ev_b = obs_b.wait_for(
            lambda e: e.get("bundle") == BUNDLE_B and e.get("decision") == "show" and e.get("reason") == "normal_on_current_desktop",
            "dual-app ZeroSlotFixtureB show",
        )

        dock_both = poll_dock(
            args.inspector, [BUNDLE_A, BUNDLE_B],
            lambda d: dock_matches_calibrated(baseline, d, 2, require_all_slots_present=True),
            "dual-app both slots present in DockTileInspector (calibrated)",
            settle_reads=2,
        )
        cal_both = calibrate_dock_width(baseline, dock_both, 2)
        assert dock_both["dockPid"] == base_dock_pid and cal_both["withinTolerance"], (dock_both, cal_both)
        assert dock_both["bundleSlots"][BUNDLE_A]["slotPresent"] is True, dock_both
        assert dock_both["bundleSlots"][BUNDLE_B]["slotPresent"] is True, dock_both
        idx_a = dock_both["bundleSlots"][BUNDLE_A]["matchedTiles"][0]["index"]
        idx_b = dock_both["bundleSlots"][BUNDLE_B]["matchedTiles"][0]["index"]
        assert idx_a != idx_b, dock_both
        result["steps"]["1_dual_running_divergent_states"] = {
            "fixtureA": st_a,
            "fixtureB": st_b_open,
            "observerA": ev_a,
            "observerB": ev_b,
            "dock": dock_both,
            "calibration": cal_both,
            "widthDeltaFromBaseline": round(dock_both["axListFrame"]["width"] - base_width, 2),
        }

        # 2. Quit both, verify both sockets cleaned and Dock back to baseline
        q_a, _ = run_json(ctl_a + ["quit"])
        q_b, _ = run_json(ctl_b + ["quit"])
        assert q_a["ok"] is True and q_a["exited"] is True and q_a["socketRemoved"] is True, q_a
        assert q_b["ok"] is True and q_b["exited"] is True and q_b["socketRemoved"] is True, q_b
        ev_a_quit = obs_a.wait_for(
            lambda e: e.get("bundle") == BUNDLE_A and e.get("decision") == "hide" and e.get("reason") == "no_running_instance",
            "dual-app ZeroSlotFixture quit",
        )
        ev_b_quit = obs_b.wait_for(
            lambda e: e.get("bundle") == BUNDLE_B and e.get("decision") == "hide" and e.get("reason") == "no_running_instance",
            "dual-app ZeroSlotFixtureB quit",
        )
        dock_restored = poll_dock(
            args.inspector, [BUNDLE_A, BUNDLE_B],
            lambda d: dock_matches_calibrated(baseline, d, 0, expect_slot_present=False, require_all_slots_present=False),
            "dual-app Dock restored (calibrated)",
            settle_reads=2,
        )
        cal_restored = calibrate_dock_width(baseline, dock_restored, 0)
        assert dock_restored["dockPid"] == base_dock_pid and cal_restored["withinTolerance"], (dock_restored, cal_restored)
        result["steps"]["2_quit_both_restored"] = {
            "quitA": q_a,
            "quitB": q_b,
            "observerA": ev_a_quit,
            "observerB": ev_b_quit,
            "dock": dock_restored,
            "calibration": cal_restored,
            "widthDeltaFromBaseline": round(dock_restored["axListFrame"]["width"] - base_width, 2),
        }
        result["ok"] = True
    finally:
        obs_a.stop()
        obs_b.stop()
        for ctl in (ctl_a, ctl_b):
            try:
                run_json(ctl + ["quit"], check=False)
            except Exception:
                pass
        result["observerAEvents"] = obs_a.events
        result["observerBEvents"] = obs_b.events
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--observer", default=DEFAULT_OBSERVER)
    ap.add_argument("--inspector", default=DEFAULT_INSPECTOR)
    ap.add_argument("--ctl", default=DEFAULT_CTL)
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()

    for app_name in ("ZeroSlotFixture", "ZeroSlotFixtureB"):
        run_json([sys.executable, args.ctl, "--app", app_name, "quit"], check=False)

    baseline = poll_dock(
        args.inspector, [BUNDLE_A, BUNDLE_B],
        lambda d: d.get("slotPresent") is False and d.get("matchedTileCount") == 0,
        "initial baseline both fixtures absent",
        timeout=5.0,
        settle_reads=2,
    )

    evidence = {
        "ok": False,
        "observerBinary": args.observer,
        "inspectorBinary": args.inspector,
        "controllerScript": args.ctl,
        "baseline": baseline,
        "scenarios": {},
    }
    try:
        s1 = run_multi_window_scenario(args, baseline)
        evidence["scenarios"]["same_app_multi_window"] = s1
        s2 = run_dual_app_scenario(args, baseline)
        evidence["scenarios"]["dual_independent_apps"] = s2
        evidence["ok"] = bool(s1.get("ok") and s2.get("ok"))
    finally:
        for app_name in ("ZeroSlotFixture", "ZeroSlotFixtureB"):
            try:
                run_json([sys.executable, args.ctl, "--app", app_name, "quit"], check=False)
            except Exception:
                pass
        evidence["socketsAfterCleanup"] = {
            SOCK_A: os.path.lexists(SOCK_A),
            SOCK_B: os.path.lexists(SOCK_B),
        }
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    print(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True))
    clean = not any(evidence["socketsAfterCleanup"].values())
    return 0 if evidence["ok"] and clean else 1


if __name__ == "__main__":
    sys.exit(main())
