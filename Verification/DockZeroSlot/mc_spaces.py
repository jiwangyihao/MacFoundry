"""Safe Mission Control desktop Space management for DockZeroSlot live tests.

Adapts the verified Mission Control control pattern from DockSpaceObserver's
live harness using our compiled build/dock-zero-slot/mc-controls binary and an
independent fixture window marker verified via both AppKit (onActiveSpace) and
WindowServer (CGWindowList).
"""
import json
import plistlib
import subprocess as sp
import time


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def wait_until(getter, predicate, label, timeout=10.0, interval=0.15):
    end = time.monotonic() + timeout
    last = None
    while True:
        last = getter()
        if predicate(last):
            return last
        if time.monotonic() >= end:
            raise TimeoutError(f"Timed out waiting for {label}; last={last}")
        time.sleep(interval)


def read_spaces_topology():
    """Return ordered ManagedSpaceIDs of ordinary desktops on the single monitor."""
    prefs = plistlib.loads(sp.check_output(["defaults", "export", "com.apple.spaces", "-"], timeout=5))
    monitors = [m for m in prefs["SpacesDisplayConfiguration"]["Management Data"]["Monitors"] if m.get("Spaces")]
    require(len(monitors) == 1, f"Expected 1 monitor with Spaces, found {len(monitors)}")
    spaces = monitors[0]["Spaces"]
    ordinary = [s["ManagedSpaceID"] for s in spaces if s.get("type") == 0]
    all_ids = [s["ManagedSpaceID"] for s in spaces]
    require(len(set(all_ids)) == len(all_ids) and all(all_ids), f"Unexpected Space IDs: {all_ids}")
    return ordinary, all_ids


def ordinary_topology():
    ordinary, all_ids = read_spaces_topology()
    require(ordinary == all_ids and len(ordinary) >= 1, f"Non-ordinary Space present: ordinary={ordinary} all={all_ids}")
    return ordinary


class DesktopSpaceManager:
    """Creates/selects a temporary Space B and guarantees cleanup back to Space A."""
    def __init__(self, mc_ctl, marker_getter, excluded_pids=()):
        self.ctl = str(mc_ctl)
        self.marker_getter = marker_getter
        self.exclude = set(excluded_pids)
        self.orig = ordinary_topology()
        require(len(self.orig) in (1, 2), f"Requires 1 or 2 ordinary desktops at start; found {self.orig}")
        state = self.call("state")
        self.dock_pid = state["dockPID"]
        require(state["screens"] == 1 and not state["overview"] and self.dock_pid > 0,
                f"Must start outside Mission Control on 1 display with Dock running: {state}")
        self.ids = {}
        self.created = None
        self.add_acknowledged = False
        self.events = []

    def call(self, *args):
        return json.loads(sp.check_output([self.ctl, *map(str, args)], timeout=6))

    def action(self, *args):
        sp.run([self.ctl, *map(str, args)], check=True, timeout=6)

    def marker_on_active_space(self):
        pid, win_num, on_active, minimized = self.marker_getter()
        require(pid > 0 and win_num > 0 and not minimized,
                f"Marker window invalid or minimized: pid={pid} win={win_num} mini={minimized}")
        cg = self.call("cg", pid, win_num)
        require(cg.get("inAll") is True, f"WindowServer cannot see marker window ({pid}, {win_num})")
        return on_active if cg.get("onScreen") is on_active else None

    def confirm(self, desk):
        want_here = (desk == "A")
        wait_until(self.marker_on_active_space, lambda h: h is want_here, f"marker on Space {desk}", timeout=8.0)
        state = self.call("state")
        require(state["screens"] == 1 and not state["overview"] and state["dockPID"] == self.dock_pid,
                f"Display, Mission Control, or Dock PID changed: {state}")

    def open_overview(self):
        if not self.call("state")["overview"]:
            sp.run(["open", "-a", "Mission Control"], timeout=5, check=True)
        st = wait_until(lambda: self.call("state"), lambda s: s["overview"] and s["count"], "Mission Control overview", timeout=8.0)
        require(st["screens"] == 1 and st["ordinary"], f"Unsupported Mission Control state: {st}")
        return st["count"]

    def select_space_id(self, sid):
        count = self.open_overview()
        ids = ordinary_topology()
        require(len(ids) == count and sid in ids, f"Desktop inventory {ids} disagrees with overview count {count}")
        self.action("choose", ids.index(sid) + 1)
        wait_until(lambda: self.call("state"), lambda s: not s["overview"], "Mission Control dismissal", timeout=8.0)
        time.sleep(0.5)

    def go(self, desk):
        self.select_space_id(self.ids[desk])
        self.confirm(desk)
        self.events.append({"event": "go", "desk": desk, "spaceId": self.ids[desk]})

    def setup_temp_space(self):
        self.confirm("A")
        require(self.open_overview() == len(self.orig) and ordinary_topology() == self.orig,
                "Desktop inventory changed before setup")
        if len(self.orig) == 1:
            self.ids["A"] = self.orig[0]
            self.action("add")
            self.add_acknowledged = True
            ids = wait_until(ordinary_topology, lambda xs: len(xs) == 2 and xs[:1] == self.orig, "new Space B ID", timeout=8.0)
            self.ids["B"] = self.created = ids[1]
            wait_until(lambda: self.call("state"), lambda s: s["count"] == 2, "Space B thumbnail", timeout=8.0)
        else:
            self.select_space_id(self.orig[0])
            here = wait_until(self.marker_on_active_space, lambda h: h is not None, "marker Space match", timeout=6.0)
            a, b = self.orig if here else list(reversed(self.orig))
            self.ids.update(A=a, B=b)
        self.go("B")
        self.go("A")
        self.events.append({"event": "setup", "ids": dict(self.ids), "created": self.created, "orig": list(self.orig)})
        return dict(self.ids)

    def visible_keys(self):
        return {tuple(p) for p in self.call("visibleKeys") if p[0] not in self.exclude}

    def restore_to_a(self):
        st = self.call("state")
        if st["overview"]:
            sp.run(["open", "-a", "Mission Control"], timeout=5, check=True)
            wait_until(lambda: self.call("state"), lambda s: not s["overview"], "Mission Control dismissal", timeout=8.0)
        if not self.call("state")["overview"] and self.marker_on_active_space() is True:
            self.confirm("A")
            return
        for sid in dict.fromkeys([self.ids.get("A"), *self.orig]):
            if sid is not None and sid in ordinary_topology():
                self.select_space_id(sid)
                if self.marker_on_active_space() is True:
                    self.confirm("A")
                    return
        raise RuntimeError("Unable to return to original Space A verified by marker")

    def cleanup(self):
        try:
            if self.add_acknowledged and self.created is None:
                ids = ordinary_topology()
                if len(ids) == 2 and ids[:1] == self.orig:
                    self.ids["B"] = self.created = ids[1]
            if self.created is not None:
                expected = self.orig + [self.created]
                require(ordinary_topology() == expected, f"Topology changed before remove: expected {expected}")
                self.go("B")
                other = self.visible_keys()
                self.go("A")
                require(not (other - self.visible_keys()), "Unrelated visible windows unique to Space B; refusing to delete")
                require(self.open_overview() == 2 and ordinary_topology() == expected, "Cannot verify temp Space B before delete")
                self.action("remove", 2)
                wait_until(ordinary_topology, lambda xs: xs == self.orig, "temp Space B removal", timeout=8.0)
                wait_until(lambda: self.call("state"), lambda s: not s["overview"] or s["count"] == 1, "Space B thumbnail removal", timeout=8.0)
                self.events.append({"event": "removed_temp_space", "removed": self.created, "restoredTopology": list(self.orig)})
                self.created = None
        finally:
            self.restore_to_a()
        final_topo = ordinary_topology()
        require(final_topo == self.orig, f"Original Space topology not restored: {final_topo} != {self.orig}")
        return {"originalTopology": list(self.orig), "finalTopology": final_topo, "events": list(self.events)}
