"""Owner-approved live Apple Dock Zero-Slot module controller and 5-state verifier.

Reuses frozen Verification/Frida helpers (frida_cache, dock_identity, dock_readonly_hook)
without modifying Verification/Frida/. Connects real space-observer decisions to the
arm64e DockZeroSlotModule dylib inside the live original Apple Dock, with explicit
--owner-opt-in and dual SHA-256 approval gates, independent process supervision,
and bounded emergency recovery (never restarting a healthy Dock).
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing as mp
from multiprocessing.connection import wait
import os
from pathlib import Path
import secrets
import select
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
FRIDA_DIR = ROOT / "Verification/Frida"
if str(FRIDA_DIR) not in sys.path:
    sys.path.insert(0, str(FRIDA_DIR))

import dock_identity as base
from dock_readonly_hook import list_diagnostic_ips, verify_post_unload_rpc
from frida_cache import inspect_extracted_cache, record_inherited_cache, short_frida_cache
import complex_scenarios
import everyday_soak
from zero_slot_policy import (
    DEFAULT_HIDE_DEBOUNCE_MS,
    DEFAULT_PROTECTED_BUNDLE_IDS,
    VALID_POLICY_MODES,
    ZeroSlotPolicy,
    build_policy,
    normalize_observer_decision,
)
OUT = ROOT / "build/dock-zero-slot"
PROBE = Path(__file__).with_name("DockZeroSlotProbe.js")
DEFAULT_DYLIB = OUT / "libew_dock_zero_slot_arm64e.dylib"
DEFAULT_MC_CONTROLS = OUT / "mc-controls"
DEFAULT_SPACE_OBSERVER = ROOT / "build/dock-space-observer/space-observer"
DEFAULT_FIXTURE_CTL = ROOT / "Verification/ZeroSlotFixture/zero_slot_fixture_ctl.py"
DEFAULT_TILE_INSPECTOR = ROOT / "build/zero-slot-fixture/DockTileInspector"
DEFAULT_FIXTURE_BUNDLE = "com.extensionworkbench.ZeroSlotFixture"
COUNTERS = ("attachAttempts", "scriptLoadAttempts", "dlopenAttempts",
            "applyCalls", "statusCalls", "uninstallCalls", "scriptUnloadAttempts", "detachAttempts")


def should_hide_slot(decision, is_pinned, bundle_id, target_filter="", policy=None):
    """Fail-safe policy: only hide when decision=='hide', explicitly unpinned, non-protected, and in-scope."""
    if policy is None:
        policy = ZeroSlotPolicy(
            policy_mode="scoped" if target_filter else "all-non-pinned",
            include_bundle_ids=frozenset({target_filter}) if target_filter else frozenset(),
            exclude_bundle_ids=frozenset(),
            protected_bundle_ids=DEFAULT_PROTECTED_BUNDLE_IDS,
        )
    return policy.evaluate(bundle_id, decision, is_pinned=is_pinned).allow_hide

MIN_SLOT_DELTA_PX = 32.0


def _dock_metrics(dock, label):
    base.require(isinstance(dock, dict), f"{label}: missing dock snapshot")
    app_n = dock.get("applicationTileCount")
    total_n = dock.get("totalTileCount")
    matched_n = dock.get("matchedTileCount")
    if matched_n is None:
        matched_n = 1 if dock.get("slotPresent") is True else 0
    mini_n = dock.get("minimizedWindowTileCount", 0)
    width = dock.get("axListFrame", {}).get("width")
    base.require(isinstance(app_n, int) and app_n >= 0 and isinstance(width, (int, float)) and width > 0,
                 f"{label}: invalid dock metrics app={app_n} width={width}")
    if total_n is None:
        total_n = app_n + mini_n
    base.require(isinstance(total_n, int) and total_n >= app_n,
                 f"{label}: invalid totalTileCount={total_n} vs app={app_n}")
    slot_w = None
    matched_tiles = dock.get("matchedTiles") or []
    if matched_tiles and isinstance(matched_tiles[0], dict):
        fw = matched_tiles[0].get("frame", {}).get("width")
        if isinstance(fw, (int, float)) and fw > 0:
            slot_w = float(fw)
    return {
        "app": app_n,
        "total": total_n,
        "matched": matched_n,
        "otherApp": app_n - matched_n,
        "otherTotal": total_n - matched_n,
        "mini": mini_n,
        "width": float(width),
        "slotWidth": slot_w,
    }


def _calibrated_target_width_delta(before_m, after_m, fallback_slot_width=68.0):
    slot_w = before_m["slotWidth"] or after_m["slotWidth"] or fallback_slot_width
    delta_other_total = after_m["otherTotal"] - before_m["otherTotal"]
    raw_delta = after_m["width"] - before_m["width"]
    return raw_delta - (delta_other_total * slot_w), raw_delta, delta_other_total, slot_w


def _verify_step_transition(step_name, direction, before_dock, after_dock, apply_data=None, fallback_slot_width=68.0):
    """Verify a single hide (-1/-width) or restore (+1/+width) step with drift calibration."""
    bm = _dock_metrics(before_dock, f"{step_name}.before")
    am = _dock_metrics(after_dock, f"{step_name}.after")
    delta_other_app = am["otherApp"] - bm["otherApp"]
    delta_other_total = am["otherTotal"] - bm["otherTotal"]
    delta_mini = am["mini"] - bm["mini"]
    calibrated_delta, raw_delta, _, slot_w = _calibrated_target_width_delta(bm, am, fallback_slot_width)

    # Non-target app count cannot change without a matching change in non-target total count
    # (accounting for minimized window tiles), preventing spoofed app counts.
    if delta_other_total == 0 and delta_mini == 0:
        base.require(delta_other_app == 0,
                     f"{step_name}: inconsistent appTileCount ({bm['app']}->{am['app']}) with unchanged otherTotal")
    base.require(abs(delta_other_total) <= 3,
                 f"{step_name}: excessive concurrent unrelated Dock changes (deltaOtherTotal={delta_other_total})")

    if direction == "hide":
        base.require(before_dock.get("slotPresent") is True and bm["matched"] == 1,
                     f"{step_name}: slot must be present before hide")
        base.require(after_dock.get("slotPresent") is False and am["matched"] == 0,
                     f"{step_name}: slotPresent must collapse to false")
        if isinstance(apply_data, dict):
            base.require(apply_data.get("action") == "hidden" and apply_data.get("changed") is True
                         and apply_data.get("tilesAfter") == apply_data.get("tilesBefore", -999) - 1,
                         f"{step_name}: native module did not remove tile from DockBar.tiles: {apply_data}")
        if delta_other_app == 0 and delta_other_total == 0:
            base.require(am["app"] == bm["app"] - 1,
                         f"{step_name}: applicationTileCount must drop by 1 ({am['app']} != {bm['app'] - 1})")
            base.require((bm["width"] - am["width"]) >= MIN_SLOT_DELTA_PX,
                         f"{step_name}: dockBarWidth must shrink by >= {MIN_SLOT_DELTA_PX}px ({bm['width']}->{am['width']}); opacity-only hiding is invalid")
        else:
            # Concurrent unrelated app/tile changed mid-step: require native DockBar.tiles -1 AND calibrated shrink.
            base.require(isinstance(apply_data, dict)
                         and apply_data.get("tilesAfter") == apply_data.get("tilesBefore", -999) - 1,
                         f"{step_name}: unrelated drift requires native tilesBefore->tilesAfter -1 proof: {apply_data}")
            base.require(am["app"] == bm["app"] - 1 + delta_other_app,
                         f"{step_name}: calibrated appTileCount mismatch ({am['app']} vs {bm['app'] - 1 + delta_other_app})")
            base.require((-calibrated_delta) >= MIN_SLOT_DELTA_PX,
                         f"{step_name}: calibrated width shrink must be >= {MIN_SLOT_DELTA_PX}px (raw={raw_delta}, deltaOtherTotal={delta_other_total}, calibrated={calibrated_delta}); opacity-only hiding is invalid")
    elif direction == "restore":
        base.require(before_dock.get("slotPresent") is False and bm["matched"] == 0,
                     f"{step_name}: slot must be absent before restore")
        base.require(after_dock.get("slotPresent") is True and am["matched"] == 1,
                     f"{step_name}: slotPresent must restore to true")
        if isinstance(apply_data, dict):
            if "restoredCount" in apply_data:
                base.require(apply_data.get("restoredCount", 0) >= 1,
                             f"{step_name}: native uninstall did not restore tile: {apply_data}")
            else:
                base.require(apply_data.get("action") == "restored" and apply_data.get("changed") is True
                             and apply_data.get("tilesAfter") == apply_data.get("tilesBefore", -999) + 1,
                             f"{step_name}: native module did not re-insert tile into DockBar.tiles: {apply_data}")
        if delta_other_app == 0 and delta_other_total == 0:
            base.require(am["app"] == bm["app"] + 1,
                         f"{step_name}: applicationTileCount must grow by 1 ({am['app']} != {bm['app'] + 1})")
            base.require((am["width"] - bm["width"]) >= MIN_SLOT_DELTA_PX,
                         f"{step_name}: dockBarWidth must expand by >= {MIN_SLOT_DELTA_PX}px ({bm['width']}->{am['width']})")
        else:
            base.require(isinstance(apply_data, dict),
                         f"{step_name}: unrelated drift requires native module restore proof")
            base.require(am["app"] == bm["app"] + 1 + delta_other_app,
                         f"{step_name}: calibrated appTileCount mismatch ({am['app']} vs {bm['app'] + 1 + delta_other_app})")
            base.require(calibrated_delta >= MIN_SLOT_DELTA_PX,
                         f"{step_name}: calibrated width expand must be >= {MIN_SLOT_DELTA_PX}px (raw={raw_delta}, deltaOtherTotal={delta_other_total}, calibrated={calibrated_delta})")
    else:
        raise ValueError(f"Unknown direction: {direction}")

    return {
        "beforeAppCount": bm["app"],
        "afterAppCount": am["app"],
        "beforeWidthPx": bm["width"],
        "afterWidthPx": am["width"],
        "rawWidthDeltaPx": round(raw_delta, 2),
        "deltaOtherApps": delta_other_app,
        "deltaOtherTiles": delta_other_total,
        "slotWidthPx": slot_w,
        "calibratedTargetWidthDeltaPx": round(calibrated_delta, 2),
    }


def verify_5_state_transitions(states, expected_dock_pid, uninstall_info, post_unload_rpc, session_detached):
    """Enforce true zero-slot layout collapse and full clean restore across all 5 states."""
    for name in ("state0_before_load", "state1_loaded_collapsed", "state2_window_open_restored",
                 "state3a_minimized_kept", "state3b_closed_collapsed_again", "state4_unloaded_restored"):
        base.require(name in states and isinstance(states[name], dict), f"Missing verification state: {name}")

    s0 = states["state0_before_load"]
    s1 = states["state1_loaded_collapsed"]
    s2 = states["state2_window_open_restored"]
    s3a = states["state3a_minimized_kept"]
    s3b = states["state3b_closed_collapsed_again"]
    s4 = states["state4_unloaded_restored"]

    for name, st in states.items():
        for key in ("dockBefore", "dock"):
            if key in st and isinstance(st[key], dict):
                base.require(st[key].get("dockPid") == expected_dock_pid,
                             f"{name}.{key}: Dock PID drifted ({st[key].get('dockPid')} != {expected_dock_pid})")

    # State 0: 0 windows before load -> space-observer=hide, Dock still holds slot (N0, W0).
    base.require(normalize_observer_decision(s0.get("observer")) == "hide", "State 0 observer must be hide")
    base.require(s0["dock"].get("slotPresent") is True, "State 0 must show slotPresent=true before load")
    m0 = _dock_metrics(s0["dock"], "state0")
    slot_w = m0["slotWidth"] or 68.0

    # State 1: loaded, 0 windows -> TRUE zero-slot collapse.
    base.require(normalize_observer_decision(s1.get("observer")) == "hide", "State 1 observer must be hide")
    t1 = _verify_step_transition(
        "State 1", "hide", s1.get("dockBefore") or s0["dock"], s1["dock"],
        (s1.get("apply") or {}).get("data"), fallback_slot_width=slot_w,
    )

    # State 2: open window -> observer=show, auto-restored.
    base.require(normalize_observer_decision(s2.get("observer")) == "show", "State 2 observer must be show")
    t2 = _verify_step_transition(
        "State 2", "restore", s2.get("dockBefore") or s1["dock"], s2["dock"],
        (s2.get("apply") or {}).get("data"), fallback_slot_width=slot_w,
    )

    # State 3a: minimized window -> observer=show, slotPresent=true, minimized tile present.
    base.require(normalize_observer_decision(s3a.get("observer")) == "show", "State 3a observer must be show")
    base.require(s3a["dock"].get("slotPresent") is True, "State 3a must keep slotPresent=true while minimized")
    base.require(s3a["dock"].get("minimizedWindowTileCount", 0) >= 1,
                 "State 3a must observe at least 1 minimized window tile")

    # State 3b: close windows -> observer=hide, collapsed again.
    base.require(normalize_observer_decision(s3b.get("observer")) == "hide", "State 3b observer must be hide")
    t3b = _verify_step_transition(
        "State 3b", "hide", s3b.get("dockBefore") or s2["dock"], s3b["dock"],
        (s3b.get("apply") or {}).get("data"), fallback_slot_width=slot_w,
    )

    # State 4: clean unload while STILL 0 windows -> immediate restore + clean dlclose + RPC rejected.
    fix4 = s4.get("fixture", {})
    base.require(fix4.get("running") is True and fix4.get("windowCount") == 0,
                 f"State 4 fixture must still be running with 0 windows: {fix4}")
    base.require(isinstance(uninstall_info, dict) and uninstall_info.get("uninstalled") is True
                 and uninstall_info.get("hooksDetached") is True
                 and uninstall_info.get("dlcloseAttempted") is True
                 and uninstall_info.get("dlcloseReturn") == 0
                 and uninstall_info.get("stillResidentAfterDlclose") is False,
                 f"State 4 uninstall/dlclose incomplete: {uninstall_info}")
    mod_un = uninstall_info.get("moduleUninstall", {}).get("data", {})
    base.require(mod_un.get("stashedRemaining") == 0 and mod_un.get("barrierOk") is True,
                 f"State 4 native module uninstall did not clear stash cleanly: {mod_un}")
    t4 = _verify_step_transition(
        "State 4", "restore", s4.get("dockBefore") or s3b["dock"], s4["dock"],
        mod_un, fallback_slot_width=slot_w,
    )
    verify_post_unload_rpc(post_unload_rpc)
    base.require(session_detached is True, "State 4 Frida session must be detached")

    m4 = _dock_metrics(s4["dock"], "state4")
    unrelated_drift = (
        m4["otherApp"] != m0["otherApp"]
        or m4["otherTotal"] != m0["otherTotal"]
        or any(t["deltaOtherApps"] != 0 or t["deltaOtherTiles"] != 0 for t in (t1, t2, t3b, t4))
    )
    return {
        "baselineTileCount": m0["app"],
        "collapsedTileCount": t1["afterAppCount"],
        "baselineWidthPx": m0["width"],
        "state1WidthPx": t1["afterWidthPx"],
        "state1WidthShrinkPx": round(-t1["calibratedTargetWidthDeltaPx"], 2),
        "state2WidthPx": t2["afterWidthPx"],
        "state3bWidthPx": t3b["afterWidthPx"],
        "state3bWidthShrinkPx": round(-t3b["calibratedTargetWidthDeltaPx"], 2),
        "state4WidthPx": t4["afterWidthPx"],
        "state4WidthExpandPx": round(t4["calibratedTargetWidthDeltaPx"], 2),
        "unrelatedDriftDetected": unrelated_drift,
        "transitions": {"state1": t1, "state2": t2, "state3b": t3b, "state4": t4},
    }


class SpaceObserverStream:
    """Continuous space-observer child with optional automatic crash recovery."""
    def __init__(self, binary, bundle_id, directory, auto_restart=False):
        self.binary = Path(binary)
        self.bundle_id = bundle_id
        self.directory = Path(directory)
        self.auto_restart = bool(auto_restart)
        self.log_path = self.directory / "space-observer.ndjson"
        self.stderr_path = self.directory / "space-observer.stderr"
        self.proc = None
        self.latest = {}
        self.history = []
        self._buf = bytearray()
        self.restart_count = 0
        self.restart_events = []

    @property
    def pid(self):
        return self.proc.pid if (self.proc is not None and self.proc.poll() is None) else None

    def _spawn(self):
        args = [str(self.binary)]
        if self.bundle_id:
            args.extend(["--bundle", self.bundle_id])
        self.proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
        )

    def start(self):
        self._buf.clear()
        self._spawn()

    def _close_proc_pipes(self):
        if self.proc is None:
            return ""
        err_text = ""
        if self.proc.stderr:
            try:
                err_text = self.proc.stderr.read().decode("utf-8", errors="replace")
            except Exception:
                err_text = ""
            try:
                if err_text:
                    with self.stderr_path.open("a") as f:
                        f.write(err_text)
            except Exception:
                pass
            try:
                self.proc.stderr.close()
            except Exception:
                pass
        if self.proc.stdout:
            try:
                self.proc.stdout.close()
            except Exception:
                pass
        return err_text

    def _restart_if_needed(self, reason="unexpected_exit"):
        if not self.auto_restart:
            return None
        t0 = time.monotonic()
        old_pid = self.proc.pid if self.proc else None
        old_rc = self.proc.poll() if self.proc else None
        err_text = self._close_proc_pipes()
        self._buf.clear()
        self._spawn()
        new_pid = self.proc.pid
        # Wait briefly for first valid NDJSON record from the restarted observer.
        ready_records = []
        deadline = t0 + 2.0
        while time.monotonic() < deadline:
            recs, eof = self._read_available_once(min(0.1, max(0.0, deadline - time.monotonic())))
            if recs:
                ready_records.extend(recs)
                break
            if eof:
                break
        recovery_ms = round((time.monotonic() - t0) * 1000.0, 2)
        self.restart_count += 1
        ev = {
            "restartIndex": self.restart_count,
            "reason": reason,
            "oldPid": old_pid,
            "oldReturnCode": old_rc,
            "newPid": new_pid,
            "recoveryDurationMs": recovery_ms,
            "firstRecordReceived": bool(ready_records),
            "stderrSnippet": err_text.strip()[:300],
        }
        self.restart_events.append(ev)
        return ready_records

    def _consume_buffered_lines(self):
        records = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                break
            raw_line = bytes(self._buf[:nl + 1])
            del self._buf[:nl + 1]
            line = raw_line.decode("utf-8", errors="replace")
            with self.log_path.open("a") as f:
                f.write(line)
            if not line.strip():
                continue
            rec = json.loads(line)
            self.history.append(rec)
            bid = rec.get("bundle")
            if bid:
                self.latest[bid] = rec
            records.append(rec)
        return records

    def _read_available_once(self, wait_timeout):
        if not self.proc or not self.proc.stdout:
            return [], True
        records = self._consume_buffered_lines()
        fd = self.proc.stdout.fileno()
        ready, _, _ = select.select([fd], [], [], 0.0 if records else max(0.0, wait_timeout))
        if not ready:
            return records, (self.proc.poll() is not None)
        chunk = os.read(fd, 4096)
        if not chunk:
            return records, True
        self._buf.extend(chunk)
        records.extend(self._consume_buffered_lines())
        return records, False

    def drain_events(self, wait_timeout=0.0):
        """Drain newly arrived NDJSON records; auto-restart observer on crash if enabled."""
        if self.proc is None:
            return []
        if self.proc.poll() is not None:
            recs, _ = self._read_available_once(0.0)
            if self.auto_restart:
                restarted = self._restart_if_needed(reason="process_exited")
                if restarted:
                    recs.extend(restarted)
                return recs
            err = self._close_proc_pipes()
            raise RuntimeError(f"space-observer exited early ({self.proc.returncode}): {err.strip()}")
        recs, eof = self._read_available_once(wait_timeout)
        if eof:
            if self.proc.poll() is None:
                try:
                    self.proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
            if self.auto_restart:
                restarted = self._restart_if_needed(reason="stdout_eof")
                if restarted:
                    recs.extend(restarted)
                return recs
            err = self._close_proc_pipes()
            raise RuntimeError(f"space-observer exited early ({self.proc.returncode}): {err.strip()}")
        # Drain any immediately queued extra chunks without blocking.
        while self.proc is not None and self.proc.poll() is None:
            more, eof2 = self._read_available_once(0.0)
            if more:
                recs.extend(more)
                continue
            if eof2 and self.auto_restart:
                restarted = self._restart_if_needed(reason="stdout_eof")
                if restarted:
                    recs.extend(restarted)
            break
        return recs

    def _drain_available(self, wait_timeout):
        return bool(self.drain_events(wait_timeout))

    def wait_for(self, bundle_id, expected_decision=None, expected_reason=None,
                 expected_space=None, exclude_space=None, timeout=6.0):
        deadline = time.monotonic() + timeout
        while True:
            while self._drain_available(0.0):
                pass
            cur = self.latest.get(bundle_id)
            if cur is not None:
                dec_ok = (expected_decision is None or normalize_observer_decision(cur) == expected_decision)
                rsn_ok = (expected_reason is None or cur.get("reason") == expected_reason)
                sp_ok = (expected_space is None or cur.get("space") == expected_space)
                ex_ok = (exclude_space is None or cur.get("space") != exclude_space)
                if dec_ok and rsn_ok and sp_ok and ex_ok:
                    return cur
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(
                    f"space-observer did not reach decision={expected_decision} reason={expected_reason} "
                    f"space={expected_space} exclude_space={exclude_space} for {bundle_id}; latest={cur}"
                )
            if self.proc.poll() is not None and not self.auto_restart:
                err = self._close_proc_pipes()
                raise RuntimeError(f"space-observer exited early ({self.proc.returncode}): {err.strip()}")
            self._drain_available(min(rem, 0.2))

    def stop(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        self._close_proc_pipes()
        self.proc = None
def inspect_dock_tiles(inspector_bin, bundle_id, directory, label):
    res = base.command([inspector_bin, "--bundle-id", bundle_id, "--summary"], directory, label, timeout=5)
    base.require(res.returncode == 0, f"{label}: DockTileInspector exited {res.returncode}: {res.stderr.strip()}")
    return json.loads(res.stdout)


def wait_for_dock_state(inspector_bin, bundle_id, directory, label, predicate, timeout=4.0):
    """Poll DockTileInspector until predicate holds AND axListFrame.width settles across 2 reads."""
    deadline = time.monotonic() + timeout
    last = None
    prev_width = None
    stable_hits = 0
    poll_idx = 0
    while True:
        poll_idx += 1
        last = inspect_dock_tiles(inspector_bin, bundle_id, directory, f"{label}-poll{poll_idx}")
        width = last.get("axListFrame", {}).get("width")
        if predicate(last):
            if prev_width is not None and width == prev_width:
                stable_hits += 1
            else:
                stable_hits = 1
            prev_width = width
            if stable_hits >= 2:
                return last
        else:
            stable_hits = 0
            prev_width = width
        if time.monotonic() >= deadline:
            return last
        time.sleep(0.15)


def run_fixture_ctl(ctl_path, action, directory, label):
    res = base.command([sys.executable, str(ctl_path), action], directory, label, timeout=15)
    base.require(res.returncode == 0, f"fixture {action} failed ({res.returncode}): {res.stderr.strip()} {res.stdout.strip()}")
    return json.loads(res.stdout.strip().splitlines()[-1])


def worker(connection, before, source, challenge, dylib_path, directory, cache, cmd_timeout):
    directory = Path(directory)
    log = (directory / "worker.log").open("a", buffering=1)
    os.dup2(log.fileno(), 1)
    os.dup2(log.fileno(), 2)
    signal.signal(signal.SIGTERM, base.interrupted)
    signal.signal(signal.SIGINT, base.interrupted)
    state = {"stage": "backend-import", "completed": False, "cleanupErrors": [],
             **{name: 0 for name in COUNTERS}}
    session = script = None
    uninstalled = False
    script_unloaded = False

    def emit(kind="state", extra=None):
        payload = {"kind": kind, "state": state}
        if extra:
            payload.update(extra)
        connection.send(payload)

    def stage(name, counter=None):
        state["stage"] = name
        if counter:
            state[counter] += 1
        emit()

    try:
        os.environ["XDG_CACHE_HOME"] = cache
        state["runtimeCache"] = cache
        import frida
        base.require(frida.__version__ == "17.27.5", "Expected pinned Frida 17.27.5")
        state["backendVersion"] = frida.__version__
        state["immediatelyBeforeAttach"] = base.preflight(directory, "immediately-before-attach")
        base.require(base.same_host(before, state["immediatelyBeforeAttach"])
                     and base.same_policy(before, state["immediatelyBeforeAttach"]),
                     "Host identity or security policy changed before attach")
        stage("attach", "attachAttempts")
        session = frida.get_local_device().attach(before["host"]["pid"])
        extracted = inspect_extracted_cache(cache)
        state["extractedCache"] = extracted
        emit()
        stage("create-script")
        script = session.create_script(source, name="ew-dock-zero-slot", runtime="qjs")
        messages = []
        script.on("message", lambda message, data: messages.append(message))
        stage("script-load", "scriptLoadAttempts")
        script.load()
        post_load = inspect_extracted_cache(cache)
        if post_load["extractedDylibPath"] or not extracted["extractedDylibPath"]:
            state["extractedCache"] = post_load
            emit()
        stage("load-and-probe", "dlopenAttempts")
        probe_res = script.exports_sync.load_and_probe(dylib_path, challenge)
        state["loadAndProbe"] = probe_res
        base.require(probe_res.get("loaded") is True, f"arm64e module dlopen failed: {probe_res.get('dlerror')}")
        base.require(probe_res.get("nativePid") == before["host"]["pid"]
                     and probe_res.get("runtimePid") == before["host"]["pid"]
                     and probe_res.get("nativeUid") == before["host"]["uid"]
                     and probe_res.get("executable") == base.DOCK,
                     "Host identity mismatch inside DockZeroSlotProbe")
        base.require(probe_res.get("hookInstalled") is True, "Layout observer hook did not install")
        mod = probe_res.get("moduleProbe") or {}
        base.require(probe_res.get("moduleProbeReturnCode") == 0 and mod.get("dockBarFound") is True
                     and mod.get("challenge") == challenge
                     and mod.get("modulePid") == before["host"]["pid"]
                     and mod.get("moduleUid") == before["host"]["uid"]
                     and Path(mod.get("dliFname", "")).resolve() == Path(dylib_path).resolve(),
                     f"Native DockZeroSlotModule probe verification failed: {probe_res}")
        state["stage"] = "ready"
        emit("ready")

        deadline = time.monotonic() + cmd_timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Worker command loop deadline exceeded")
            if not connection.poll(min(rem, 0.5)):
                continue
            req = connection.recv()
            cmd = req.get("cmd")
            if cmd == "apply":
                state["stage"] = "apply-decision"
                state["applyCalls"] += 1
                res = script.exports_sync.apply_decision(
                    req["bundleId"], req["decision"], req.get("targetFilter", "")
                )
                emit("reply", {"ok": True, "reply": res})
            elif cmd == "drop-dead":
                state["stage"] = "drop-dead"
                res = script.exports_sync.drop_dead(req["bundleId"])
                emit("reply", {"ok": True, "reply": res})
            elif cmd == "status":
                state["stage"] = "status"
                state["statusCalls"] += 1
                res = script.exports_sync.status()
                emit("reply", {"ok": True, "reply": res})
            elif cmd == "uninstall-and-detach":
                stage("uninstall", "uninstallCalls")
                un_res = script.exports_sync.uninstall()
                state["uninstallResult"] = un_res
                uninstalled = True
                stage("script-unload", "scriptUnloadAttempts")
                script.unload()
                script_unloaded = True
                stage("post-unload-rpc")
                try:
                    script.exports_sync.status()
                except frida.InvalidOperationError as error:
                    state["postUnloadRPC"] = {"rejected": True, "error": str(error)}
                else:
                    state["postUnloadRPC"] = {"rejected": False, "error": None}
                verify_post_unload_rpc(state["postUnloadRPC"])
                state["scriptMessages"] = messages
                stage("detach", "detachAttempts")
                session.detach()
                base.require(session.is_detached, "Session did not detach")
                state["sessionDetached"] = True
                session = None
                state["completed"] = True
                break
            else:
                raise RuntimeError(f"Unknown worker command: {cmd}")
    except (Exception, KeyboardInterrupt) as error:
        state["failure"] = {"stage": state["stage"], "type": type(error).__name__, "message": str(error)}
    finally:
        if script is not None and not uninstalled and not script_unloaded:
            try:
                stage("cleanup-uninstall", "uninstallCalls")
                state["cleanupUninstall"] = script.exports_sync.uninstall()
                uninstalled = True
            except Exception as error:
                state["cleanupErrors"].append(f"uninstall: {error}")
        if script is not None and not script_unloaded:
            try:
                stage("cleanup-unload", "scriptUnloadAttempts")
                script.unload()
                state["cleanupUnloaded"] = True
            except Exception as error:
                state["cleanupErrors"].append(f"unload: {error}")
        if session is not None:
            try:
                stage("cleanup-detach", "detachAttempts")
                session.detach()
                state["sessionDetached"] = bool(session.is_detached)
            except Exception as error:
                state["cleanupErrors"].append(f"detach: {error}")
        if state["cleanupErrors"]:
            state["completed"] = False
        emit("result")
        connection.close()
        log.close()
    raise SystemExit(0 if state["completed"] else 1)


class WorkerClient:
    """Parent-side monotonic-deadline IPC controller for the spawned Frida worker."""
    def __init__(self, process, connection, timeout, events_file, evidence, cache_info):
        self.process = process
        self.conn = connection
        self.deadline = time.monotonic() + timeout
        self.events = events_file
        self.evidence = evidence
        self.cache_info = cache_info
        self.pipe_open = True
        self.failure = None

    def _record(self, event):
        self.events.write(json.dumps(event) + "\n")
        st = event.get("state")
        if isinstance(st, dict):
            self.evidence["worker"] = st
            if st.get("extractedCache") is not None:
                self.cache_info["extracted"] = st["extractedCache"]

    def wait_for_kind(self, want_kinds):
        while True:
            rem = self.deadline - time.monotonic()
            if rem <= 0:
                self.failure = "worker deadline exceeded"
                raise TimeoutError(self.failure)
            ready = wait(([self.conn] if self.pipe_open else []) + [self.process.sentinel], rem)
            if not ready:
                self.failure = "worker deadline exceeded"
                raise TimeoutError(self.failure)
            if self.pipe_open and self.conn in ready:
                try:
                    ev = self.conn.recv()
                except EOFError:
                    self.pipe_open = False
                else:
                    self._record(ev)
                    if ev.get("kind") in want_kinds:
                        return ev
                    if ev.get("kind") == "result":
                        raise RuntimeError(f"Worker exited early: {ev.get('state', {}).get('failure')}")
            if self.process.sentinel in ready:
                while self.pipe_open and self.conn.poll():
                    try:
                        ev = self.conn.recv()
                    except EOFError:
                        self.pipe_open = False
                    else:
                        self._record(ev)
                        if ev.get("kind") in want_kinds:
                            return ev
                raise RuntimeError(f"Worker exited (code={self.process.exitcode}): {self.evidence['worker'].get('failure')}")

    def call(self, payload):
        self.conn.send(payload)
        ev = self.wait_for_kind({"reply"})
        return ev.get("reply")

    def finish_and_reap(self, request_uninstall=True):
        actions = []
        try:
            if request_uninstall and self.pipe_open and self.process.is_alive():
                try:
                    self.conn.send({"cmd": "uninstall-and-detach"})
                    self.wait_for_kind({"result"})
                except Exception as err:
                    if self.failure is None:
                        self.failure = str(err)
        finally:
            if self.failure is None:
                self.process.join(timeout=3)
            if self.process.is_alive():
                actions.append("SIGINT")
                try:
                    os.kill(self.process.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
                self.process.join(timeout=3)
            if self.process.is_alive():
                actions.append("SIGTERM")
                self.process.terminate()
                self.process.join(timeout=1)
            if self.process.is_alive():
                actions.append("SIGKILL")
                self.process.kill()
                self.process.join(timeout=1)
            while self.pipe_open and self.conn.poll():
                try:
                    self._record(self.conn.recv())
                except EOFError:
                    self.pipe_open = False
            self.conn.close()
        return {
            "failure": self.failure,
            "workerExitCode": self.process.exitcode,
            "workerReaped": self.process.exitcode is not None,
            "workerStopActions": actions,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-opt-in", action="store_true", help="Owner explicitly enables this DockZeroSlot run")
    parser.add_argument("--approve-probe-sha256", help="Approve exact DockZeroSlotProbe.js SHA-256")
    parser.add_argument("--approve-dylib-sha256", help="Approve exact libew_dock_zero_slot_arm64e.dylib SHA-256")
    parser.add_argument("--probe-path", type=Path, default=PROBE)
    parser.add_argument("--dylib-path", type=Path, default=DEFAULT_DYLIB)
    parser.add_argument("--target-bundle-id", default=DEFAULT_FIXTURE_BUNDLE,
                        help="Scoped single-bundle target (legacy; used in verify-5-states or scoped mode)")
    parser.add_argument("--policy-mode", choices=VALID_POLICY_MODES, default=None,
                        help="Filter scope: scoped (include list) or all-non-pinned (minus protected & excludes)")
    parser.add_argument("--include-bundle-id", action="append", default=[],
                        help="Bundle ID eligible under scoped policy (repeatable)")
    parser.add_argument("--exclude-bundle-id", action="append", default=[],
                        help="Bundle ID explicitly excluded from hiding (repeatable; beats include)")
    parser.add_argument("--policy-file", type=Path, default=None,
                        help="Optional JSON policy file (policyMode, includeBundleIds, excludeBundleIds)")
    parser.add_argument("--mode",
                        choices=(
                            "verify-5-states",
                            "verify-complex-nondisruptive",
                            "verify-spaces-fullscreen",
                            "verify-everyday-edges",
                            "verify-soak",
                            "apply-once",
                        ),
                        default="verify-5-states")
    parser.add_argument("--hide-debounce-ms", type=float, default=DEFAULT_HIDE_DEBOUNCE_MS,
                        help="Asymmetric hide debounce in ms (default: 250; show/unknown always 0ms)")
    parser.add_argument("--soak-seconds", type=float, default=60.0,
                        help="Soak duration in seconds for --mode verify-soak (default: 60)")
    parser.add_argument("--space-observer", type=Path, default=DEFAULT_SPACE_OBSERVER)
    parser.add_argument("--fixture-ctl", type=Path, default=DEFAULT_FIXTURE_CTL)
    parser.add_argument("--tile-inspector", type=Path, default=DEFAULT_TILE_INSPECTOR)
    parser.add_argument("--mc-controls", type=Path, default=DEFAULT_MC_CONTROLS)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--output-dir", type=Path, default=OUT)
    args = parser.parse_args()
    if not 0 < args.timeout <= 600:
        parser.error("timeout must be between 0 (exclusive) and 600 seconds")
    if not 0.0 <= args.hide_debounce_ms <= 5000.0:
        parser.error("hide-debounce-ms must be between 0 and 5000")
    if not 5.0 <= args.soak_seconds <= 600.0:
        parser.error("soak-seconds must be between 5 and 600")
    if args.mode == "verify-soak" and args.timeout < args.soak_seconds + 45.0:
        args.timeout = min(600.0, args.soak_seconds + 60.0)
    signal.signal(signal.SIGTERM, base.interrupted)

    default_pmode = (
        "all-non-pinned"
        if args.mode in (
            "verify-complex-nondisruptive",
            "verify-spaces-fullscreen",
            "verify-everyday-edges",
            "verify-soak",
        )
        else "scoped"
    )
    includes = list(args.include_bundle_id)
    if args.target_bundle_id and (args.policy_mode or default_pmode) == "scoped" and not includes and not args.policy_file:
        includes.append(args.target_bundle_id)
    policy = build_policy(
        policy_mode=args.policy_mode,
        include_bundle_ids=includes,
        exclude_bundle_ids=args.exclude_bundle_id,
        policy_file=args.policy_file,
        default_mode=default_pmode,
    )
    args._policy = policy
    output_dir = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = Path(tempfile.mkdtemp(prefix=f"dock-zero-slot-{stamp}-", dir=output_dir))

    probe_path = args.probe_path.resolve()
    source = probe_path.read_bytes()
    probe_digest = hashlib.sha256(source).hexdigest()
    dylib_path = args.dylib_path.resolve()
    dylib_exists = dylib_path.is_file()
    dylib_digest = hashlib.sha256(dylib_path.read_bytes()).hexdigest() if dylib_exists else None

    evidence = {
        "schemaVersion": 1,
        "kind": "owner-approved-dock-zero-slot-verification",
        "mode": args.mode,
        "completed": False,
        "probePath": str(probe_path),
        "probeSHA256": probe_digest,
        "dylibPath": str(dylib_path),
        "dylibSHA256": dylib_digest,
        "targetBundleId": args.target_bundle_id,
        "policy": policy.to_dict(),
        "hideDebounceMs": args.hide_debounce_ms,
        "challenge": secrets.token_hex(32),
        "probeApproved": args.approve_probe_sha256 == probe_digest,
        "dylibApproved": bool(dylib_digest) and args.approve_dylib_sha256 == dylib_digest,
        "target": "com.apple.dock",
        "stage": "diagnostic-approval",
        "cache": record_inherited_cache(),
        "worker": {name: 0 for name in COUNTERS},
        "states": {},
        "recovery": {"attempted": False},
        "productionAdmissionAssessed": False,
    }
    before = None
    ips_before = None
    observer = None
    fixture_started = False
    try:
        base.require(args.owner_opt_in, "Owner opt-in is required")
        base.require(args.approve_probe_sha256 == probe_digest, "Exact DockZeroSlotProbe.js SHA-256 approval is required")
        base.require(dylib_exists, f"Approved arm64e dylib not found: {dylib_path}")
        base.require(args.approve_dylib_sha256 == dylib_digest, "Exact arm64e dylib SHA-256 approval is required")
        base.require(args.space_observer.is_file(), f"space-observer binary not found: {args.space_observer}")
        if args.mode == "verify-5-states":
            base.require(args.target_bundle_id == DEFAULT_FIXTURE_BUNDLE,
                         f"verify-5-states must target {DEFAULT_FIXTURE_BUNDLE} to protect user apps")
            base.require(args.fixture_ctl.is_file(), f"zero_slot_fixture_ctl.py not found: {args.fixture_ctl}")
            base.require(args.tile_inspector.is_file(), f"DockTileInspector not found: {args.tile_inspector}")
        elif args.mode in ("verify-complex-nondisruptive", "verify-spaces-fullscreen", "verify-everyday-edges", "verify-soak"):
            base.require(policy.policy_mode == "all-non-pinned",
                         f"{args.mode} requires --policy-mode all-non-pinned")
            base.require(args.fixture_ctl.is_file(), f"zero_slot_fixture_ctl.py not found: {args.fixture_ctl}")
            base.require(args.tile_inspector.is_file(), f"DockTileInspector not found: {args.tile_inspector}")
            if args.mode == "verify-spaces-fullscreen":
                base.require(args.mc_controls.is_file(), f"mc-controls binary not found: {args.mc_controls}")
        ips_before = list_diagnostic_ips()
        evidence["ipsBefore"] = ips_before
        evidence["stage"] = "preflight"
        before = evidence["before"] = base.preflight(directory, "before")
        base.require(base.environment_enabled(before), "Debugging environment is not explicitly enabled or is unknown")
        boot = base.command(["/usr/sbin/sysctl", "-n", "kern.bootargs"], directory, "bootargs-before")
        base.require(boot.returncode == 0, "Cannot read effective boot arguments")
        evidence["bootargsBefore"] = boot.stdout.strip()
        evidence["stage"] = "health-before"
        baseline_health = evidence["healthBefore"] = base.health(directory, before, "health-before")
        base.require(baseline_health["responsive"] is True, "Dock must be responsive before test")
        evidence["stage"] = "task-port-query"
        query = base.command([base.OUT / "TaskPortProbe", before["host"]["pid"]], directory, "task-port-query")
        qres = evidence["taskPortQuery"] = json.loads(query.stdout)
        base.require(query.returncode == 0 and qres.get("taskPortAcquired") is True
                     and qres.get("machResult") == 0 and qres.get("portReleaseResult") == 0
                     and qres.get("sameDockProcessAfterQuery") is True,
                     "Dock task port was not acquired and released cleanly")

        dock_pid = before["host"]["pid"]
        bundle_id = args.target_bundle_id

        if args.mode == "verify-5-states":
            evidence["stage"] = "state0-setup"
            evidence["dockBaselineBeforeFixture"] = inspect_dock_tiles(
                args.tile_inspector, bundle_id, directory, "baseline-before-fixture"
            )
            fix0 = run_fixture_ctl(args.fixture_ctl, "start", directory, "fixture-start")
            fixture_started = True
            observer = SpaceObserverStream(args.space_observer, bundle_id, directory)
            observer.start()
            obs0 = observer.wait_for(bundle_id, expected_decision="hide", timeout=6.0)
            dock0 = wait_for_dock_state(
                args.tile_inspector, bundle_id, directory, "state0",
                lambda d: d.get("slotPresent") is True, timeout=4.0,
            )
            evidence["states"]["state0_before_load"] = {
                "fixture": fix0, "observer": obs0, "dock": dock0,
            }
            slot_w0 = _dock_metrics(dock0, "state0")["slotWidth"] or 68.0

            evidence["stage"] = "worker"
            ctx = mp.get_context("spawn")
            parent, child = ctx.Pipe(duplex=True)
            with short_frida_cache() as cache_info, (directory / "events.jsonl").open("a", buffering=1) as events:
                evidence["cache"] = cache_info
                proc = ctx.Process(
                    target=worker,
                    args=(child, before, source.decode(), evidence["challenge"],
                          str(dylib_path), str(directory), cache_info["shortRuntimeCache"],
                          max(args.timeout - 5.0, 10.0)),
                )
                proc.start()
                child.close()
                client = WorkerClient(proc, parent, args.timeout, events, evidence, cache_info)
                try:
                    client.wait_for_kind({"ready"})

                    # State 1: apply hide (0 windows) -> verify true zero-slot collapse.
                    evidence["stage"] = "state1-collapse"
                    obs1 = observer.wait_for(bundle_id, expected_decision="hide", timeout=4.0)
                    dec1 = normalize_observer_decision(obs1)
                    dock_pre1 = inspect_dock_tiles(args.tile_inspector, bundle_id, directory, "state1-before")
                    m_pre1 = _dock_metrics(dock_pre1, "state1-before")
                    apply1 = client.call({"cmd": "apply", "bundleId": bundle_id, "decision": dec1, "targetFilter": bundle_id})
                    dock1 = wait_for_dock_state(
                        args.tile_inspector, bundle_id, directory, "state1",
                        lambda d: (d.get("slotPresent") is False
                                   and (-_calibrated_target_width_delta(m_pre1, _dock_metrics(d, "state1-poll"), slot_w0)[0]) >= MIN_SLOT_DELTA_PX),
                        timeout=4.0,
                    )
                    health1 = base.health(directory, before, "health-state1")
                    evidence["states"]["state1_loaded_collapsed"] = {
                        "observer": obs1, "dockBefore": dock_pre1, "apply": apply1, "dock": dock1, "health": health1,
                    }

                    # State 2: open window -> observer=show -> automatic restore.
                    evidence["stage"] = "state2-open-window"
                    fix2 = run_fixture_ctl(args.fixture_ctl, "open-window", directory, "fixture-open")
                    obs2 = observer.wait_for(bundle_id, expected_decision="show", timeout=6.0)
                    dec2 = normalize_observer_decision(obs2)
                    dock_pre2 = inspect_dock_tiles(args.tile_inspector, bundle_id, directory, "state2-before")
                    m_pre2 = _dock_metrics(dock_pre2, "state2-before")
                    apply2 = client.call({"cmd": "apply", "bundleId": bundle_id, "decision": dec2, "targetFilter": bundle_id})
                    dock2 = wait_for_dock_state(
                        args.tile_inspector, bundle_id, directory, "state2",
                        lambda d: (d.get("slotPresent") is True
                                   and _calibrated_target_width_delta(m_pre2, _dock_metrics(d, "state2-poll"), slot_w0)[0] >= MIN_SLOT_DELTA_PX),
                        timeout=4.0,
                    )
                    evidence["states"]["state2_window_open_restored"] = {
                        "fixture": fix2, "observer": obs2, "dockBefore": dock_pre2, "apply": apply2, "dock": dock2,
                    }

                    # State 3a: minimize window -> observer=show -> stays visible.
                    evidence["stage"] = "state3a-minimize"
                    fix3a = run_fixture_ctl(args.fixture_ctl, "minimize-window", directory, "fixture-minimize")
                    obs3a = observer.wait_for(bundle_id, expected_decision="show",
                                              expected_reason="minimized_on_known_home", timeout=6.0)
                    dec3a = normalize_observer_decision(obs3a)
                    apply3a = client.call({"cmd": "apply", "bundleId": bundle_id, "decision": dec3a, "targetFilter": bundle_id})
                    dock3a = wait_for_dock_state(
                        args.tile_inspector, bundle_id, directory, "state3a",
                        lambda d: (d.get("slotPresent") is True
                                   and d.get("minimizedWindowTileCount", 0) >= 1),
                        timeout=4.0,
                    )
                    evidence["states"]["state3a_minimized_kept"] = {
                        "fixture": fix3a, "observer": obs3a, "apply": apply3a, "dock": dock3a,
                    }

                    # State 3b: close windows -> settle minimized tile removal -> apply hide -> collapses again.
                    evidence["stage"] = "state3b-close-windows"
                    fix3b = run_fixture_ctl(args.fixture_ctl, "close-windows", directory, "fixture-close")
                    obs3b = observer.wait_for(bundle_id, expected_decision="hide", timeout=6.0)
                    dec3b = normalize_observer_decision(obs3b)
                    dock_pre3b = wait_for_dock_state(
                        args.tile_inspector, bundle_id, directory, "state3b-before",
                        lambda d: (d.get("slotPresent") is True and d.get("minimizedWindowTileCount", 0) == 0),
                        timeout=4.0,
                    )
                    m_pre3b = _dock_metrics(dock_pre3b, "state3b-before")
                    apply3b = client.call({"cmd": "apply", "bundleId": bundle_id, "decision": dec3b, "targetFilter": bundle_id})
                    dock3b = wait_for_dock_state(
                        args.tile_inspector, bundle_id, directory, "state3b",
                        lambda d: (d.get("slotPresent") is False
                                   and (-_calibrated_target_width_delta(m_pre3b, _dock_metrics(d, "state3b-poll"), slot_w0)[0]) >= MIN_SLOT_DELTA_PX),
                        timeout=4.0,
                    )
                    evidence["states"]["state3b_closed_collapsed_again"] = {
                        "fixture": fix3b, "observer": obs3b, "dockBefore": dock_pre3b, "apply": apply3b, "dock": dock3b,
                    }

                    # State 4: clean unload + detach while fixture STILL has 0 windows.
                    evidence["stage"] = "state4-unload"
                    dock_pre4 = inspect_dock_tiles(args.tile_inspector, bundle_id, directory, "state4-before")
                    m_pre4 = _dock_metrics(dock_pre4, "state4-before")
                    evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
                except BaseException:
                    if "supervision" not in evidence:
                        evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
                    raise
                finally:
                    proc.close()

            base.require(cache_info.get("runtimeCacheRemoved") is True, "Short runtime cache was not removed")
            fix4 = run_fixture_ctl(args.fixture_ctl, "status", directory, "fixture-status-state4")
            dock4 = wait_for_dock_state(
                args.tile_inspector, bundle_id, directory, "state4",
                lambda d: (d.get("slotPresent") is True
                           and _calibrated_target_width_delta(m_pre4, _dock_metrics(d, "state4-poll"), slot_w0)[0] >= MIN_SLOT_DELTA_PX),
                timeout=4.0,
            )
            evidence["states"]["state4_unloaded_restored"] = {
                "fixture": fix4, "dockBefore": dock_pre4, "dock": dock4,
            }
            wstate = evidence["worker"]
            base.require(not evidence["supervision"]["failure"]
                         and evidence["supervision"]["workerExitCode"] == 0
                         and wstate.get("completed") is True,
                         f"Worker did not complete cleanly: {wstate.get('failure') or evidence['supervision']}")
            evidence["summaryMetrics"] = verify_5_state_transitions(
                evidence["states"], dock_pid,
                wstate.get("uninstallResult"), wstate.get("postUnloadRPC"), wstate.get("sessionDetached"),
            )
        elif args.mode == "verify-complex-nondisruptive":
            complex_scenarios.run_verify_complex_nondisruptive(
                args, before, source, dylib_path, directory, evidence, sys.modules[__name__],
            )
        elif args.mode == "verify-spaces-fullscreen":
            complex_scenarios.run_verify_spaces_fullscreen(
                args, before, source, dylib_path, directory, evidence, sys.modules[__name__],
            )
        elif args.mode == "verify-everyday-edges":
            everyday_soak.run_verify_everyday_edges(
                args, before, source, dylib_path, directory, evidence, sys.modules[__name__],
            )
        elif args.mode == "verify-soak":
            everyday_soak.run_verify_soak(
                args, before, source, dylib_path, directory, evidence, sys.modules[__name__],
            )
        else:
            # apply-once mode: observes via space-observer, enforces ZeroSlotPolicy, applies, then cleanly unloads.
            obs_filter = bundle_id if (policy.policy_mode == "scoped" and len(policy.include_bundle_ids) == 1) else None
            observer = SpaceObserverStream(args.space_observer, obs_filter, directory)
            observer.start()
            time.sleep(0.6)
            while observer._drain_available(0.05):
                pass
            ctx = mp.get_context("spawn")
            parent, child = ctx.Pipe(duplex=True)
            with short_frida_cache() as cache_info, (directory / "events.jsonl").open("a", buffering=1) as events:
                evidence["cache"] = cache_info
                proc = ctx.Process(
                    target=worker,
                    args=(child, before, source.decode(), evidence["challenge"],
                          str(dylib_path), str(directory), cache_info["shortRuntimeCache"],
                          max(args.timeout - 5.0, 10.0)),
                )
                proc.start()
                child.close()
                client = WorkerClient(proc, parent, args.timeout, events, evidence, cache_info)
                try:
                    client.wait_for_kind({"ready"})
                    applied = []
                    for bid, rec in sorted(observer.latest.items()):
                        applied.append(complex_scenarios.apply_with_policy(client, policy, bid, rec))
                    evidence["applyOnce"] = applied
                    evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
                except BaseException:
                    if "supervision" not in evidence:
                        evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
                    raise
                finally:
                    proc.close()
            base.require(cache_info.get("runtimeCacheRemoved") is True, "Short runtime cache was not removed")
    except (Exception, KeyboardInterrupt) as error:
        evidence["failure"] = {"stage": evidence["stage"], "type": type(error).__name__, "message": str(error)}
    finally:
        if observer is not None:
            observer.stop()
        if fixture_started:
            try:
                evidence["fixtureQuit"] = run_fixture_ctl(args.fixture_ctl, "quit", directory, "fixture-quit")
                evidence["dockAfterFixtureQuit"] = wait_for_dock_state(
                    args.tile_inspector, args.target_bundle_id, directory, "after-fixture-quit",
                    lambda d: d.get("slotPresent") is False, timeout=4.0,
                )
            except Exception as quit_err:
                evidence["fixtureQuitError"] = f"{type(quit_err).__name__}: {quit_err}"
        if ips_before is not None:
            ips_after = list_diagnostic_ips()
            evidence["ipsAfter"] = ips_after
            evidence["newIpsReports"] = sorted(set(ips_after) - set(ips_before))
        if before is not None:
            try:
                evidence["after"] = after = base.preflight(directory, "after")
                evidence["sameDockProcessThroughout"] = base.same_host(before, after)
                evidence["securityPolicyUnchanged"] = base.same_policy(before, after)
                boot = base.command(["/usr/sbin/sysctl", "-n", "kern.bootargs"], directory, "bootargs-after")
                evidence["bootargsAfter"] = boot.stdout.strip()
                evidence["bootargsUnchanged"] = boot.returncode == 0 and boot.stdout.strip() == evidence.get("bootargsBefore")
                evidence["healthAfter"] = base.health(directory, after, "health-after")
                if base.restart_needed(before, after, evidence["healthAfter"], evidence["worker"]["attachAttempts"]):
                    evidence["recovery"] = {"attempted": True, "reason": "Original Dock no longer responds to bounded AX query"}
                    base.require(base.same_host(before, base.preflight(directory, "before-recovery")),
                                 "Dock changed before recovery; do not signal replacement")
                    restore = base.command(["/bin/kill", "-TERM", str(before["host"]["pid"])], directory, "emergency-dock-recovery", timeout=4)
                    evidence["recovery"]["exitCode"] = restore.returncode
                    evidence["recovery"]["after"] = base.preflight(directory, "after-recovery")
                elif evidence["worker"]["attachAttempts"] > 0 and evidence["healthAfter"]["responsive"] is not True:
                    evidence["recovery"]["reason"] = "Health unknown; do not kill a possibly healthy Dock"
                if "failure" not in evidence:
                    base.require(evidence["sameDockProcessThroughout"], "Dock exited or restarted during verification")
                    base.require(evidence["securityPolicyUnchanged"] and evidence["bootargsUnchanged"],
                                 "Security state changed during verification")
                    base.require(evidence["healthAfter"]["responsive"] is True and not evidence["recovery"]["attempted"],
                                 "Dock was not healthy after detach")
                    base.require(not evidence.get("newIpsReports"),
                                 f"New diagnostic crash reports appeared: {evidence.get('newIpsReports')}")
                    evidence["completed"] = True
            except (Exception, KeyboardInterrupt) as error:
                evidence["finalObservationError"] = {"type": type(error).__name__, "message": str(error)}
                evidence["completed"] = False
                if evidence["worker"]["attachAttempts"] > 0 and "after" not in evidence:
                    try:
                        discovery = json.loads((directory / "after.stdout").read_text())
                        if discovery.get("host", {}).get("matchingProcesses") == 0:
                            evidence["recovery"] = {"attempted": True, "reason": "Dock absent after instrumentation", "action": "background-launch-system-Dock"}
                            restored = base.command(["/usr/bin/open", "-g", "/System/Library/CoreServices/Dock.app"], directory, "emergency-dock-launch", timeout=4)
                            evidence["recovery"]["exitCode"] = restored.returncode
                            evidence["recovery"]["after"] = base.preflight(directory, "after-recovery")
                    except (Exception, KeyboardInterrupt) as recovery_error:
                        evidence["recovery"]["error"] = {"type": type(recovery_error).__name__, "message": str(recovery_error)}
        destination = directory / "evidence.json"
        destination.write_text(json.dumps(evidence, indent=2) + "\n")
        print(json.dumps({"evidenceFile": str(destination), **evidence}, indent=2), flush=True)
    return 0 if evidence["completed"] else 1


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
