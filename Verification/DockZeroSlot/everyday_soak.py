"""Everyday app edge-case & 60s soak verification runners for DockZeroSlot (M5A-1).

1. DebouncedSlotController: real-time event loop binding SpaceObserverStream,
   ZeroSlotPolicy, AsymmetricHideDebouncer (default 250ms hide / 0ms show+unknown),
   and the DockZeroSlot Frida worker.
2. verify-everyday-edges: Cmd+H unknown zero-false-hide, 8x60ms rapid debounce
   zero-flicker + sustained collapse, hidden-state quit/relaunch dead-slot cleanup,
   and real Apple TextEdit end-to-end hide/Cmd+H/unload-restore/clean-quit.
3. verify-soak: 60s continuous mixed-edge soak on live Apple Dock with ~30s
   space-observer SIGKILL auto-recovery (<2s) and 5s RSS/CPU/AX/Dock PID telemetry.
"""
import json
import multiprocessing as mp
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import dock_identity as base
import complex_scenarios as cs
from zero_slot_policy import (
    AsymmetricHideDebouncer,
    DEFAULT_PROTECTED_BUNDLE_IDS,
    ZeroSlotPolicy,
    normalize_observer_decision,
)

FIXTURE_A_APP = cs.FIXTURE_A_APP
FIXTURE_A_BUNDLE = cs.FIXTURE_A_BUNDLE
TEXTEDIT_BUNDLE = "com.apple.TextEdit"
TEXTEDIT_APP = "/System/Applications/TextEdit.app"
MIN_SLOT_DELTA_PX = 32.0


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def wait_pid_exit(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


def sample_process_metrics(pid):
    if not isinstance(pid, int) or pid <= 0:
        return {"pid": pid, "alive": False, "rssKB": None, "rssMB": None, "cpuPct": None}
    try:
        res = subprocess.run(
            ["/bin/ps", "-o", "rss=,%cpu=", "-p", str(pid)],
            capture_output=True, text=True, timeout=3,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {"pid": pid, "alive": False, "rssKB": None, "rssMB": None, "cpuPct": None}
        parts = res.stdout.strip().split()
        rss_kb = int(parts[0])
        cpu_pct = float(parts[1])
        return {
            "pid": pid,
            "alive": True,
            "rssKB": rss_kb,
            "rssMB": round(rss_kb / 1024.0, 2),
            "cpuPct": round(cpu_pct, 2),
        }
    except Exception as err:
        return {"pid": pid, "alive": False, "rssKB": None, "rssMB": None, "cpuPct": None, "error": str(err)}


def textedit_pids():
    res = subprocess.run(["/usr/bin/pgrep", "-x", "TextEdit"], capture_output=True, text=True, timeout=5)
    if res.returncode != 0 or not res.stdout.strip():
        return []
    out = []
    for tok in res.stdout.strip().splitlines():
        tok = tok.strip()
        if tok.isdigit():
            out.append(int(tok))
    return out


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

guard CommandLine.arguments.count >= 3 else { emit(["ok": false, "error": "usage"]) }
let action = CommandLine.arguments[1]
let bundleId = CommandLine.arguments[2]
let apps = NSRunningApplication.runningApplications(withBundleIdentifier: bundleId)

if action == "status" {
    if apps.isEmpty { emit(["ok": true, "running": false, "bundleId": bundleId, "pids": []]) }
    let app = apps[0]
    var axWins = -1
    if AXIsProcessTrusted() {
        let el = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(el, 1.0)
        if let arr = axAttr(el, kAXWindowsAttribute) as? [AXUIElement] { axWins = arr.count }
    }
    emit([
        "ok": true, "running": true, "bundleId": bundleId,
        "pid": Int(app.processIdentifier), "pids": apps.map { Int($0.processIdentifier) },
        "isHidden": app.isHidden, "isActive": app.isActive, "axWindowCount": axWins,
    ])
}

guard let app = apps.first else { emit(["ok": false, "running": false, "error": "not_running"]) }
let pid = Int(app.processIdentifier)

if action == "hide" {
    let called = app.hide()
    let deadline = Date().addingTimeInterval(2.5)
    while !app.isHidden && Date() < deadline { RunLoop.current.run(until: Date().addingTimeInterval(0.04)) }
    emit(["ok": app.isHidden, "action": "hide", "called": called, "pid": pid, "isHidden": app.isHidden])
}
if action == "unhide" {
    let called = app.unhide()
    let deadline = Date().addingTimeInterval(2.5)
    while app.isHidden && Date() < deadline { RunLoop.current.run(until: Date().addingTimeInterval(0.04)) }
    emit(["ok": !app.isHidden, "action": "unhide", "called": called, "pid": pid, "isHidden": app.isHidden])
}
if action == "close-windows" {
    guard AXIsProcessTrusted() else { emit(["ok": false, "action": "close-windows", "error": "ax_not_trusted"]) }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, 1.0)
    let wins = (axAttr(axApp, kAXWindowsAttribute) as? [AXUIElement]) ?? []
    var pressed = 0
    for w in wins {
        if let btn = axAttr(w, kAXCloseButtonAttribute) {
            if AXUIElementPerformAction(btn as! AXUIElement, kAXPressAction as CFString) == .success { pressed += 1 }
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
    while !app.isTerminated && Date() < deadline { RunLoop.current.run(until: Date().addingTimeInterval(0.05)) }
    emit(["ok": app.isTerminated, "action": "terminate", "called": called, "pid": pid, "terminated": app.isTerminated])
}
emit(["ok": false, "error": "unknown_action"])
'''


def _textedit_helper(action, directory, label, timeout=15.0):
    res = subprocess.run(
        ["/usr/bin/swift", "-", action, TEXTEDIT_BUNDLE],
        input=SWIFT_APP_HELPER, text=True, capture_output=True, timeout=timeout,
    )
    (Path(directory) / f"{label}.stdout").write_text(res.stdout)
    (Path(directory) / f"{label}.stderr").write_text(res.stderr)
    base.require(res.returncode == 0, f"TextEdit swift helper({action}) exited {res.returncode}: {res.stderr.strip()}")
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    base.require(bool(lines), f"TextEdit swift helper({action}) produced empty output")
    return json.loads(lines[-1])


def launch_textedit_with_doc(directory):
    base.require(not textedit_pids(), "TextEdit is already running; refusing to disturb user session")
    tmp_txt = Path(directory) / "textedit-edge-probe.txt"
    tmp_txt.write_text("ExtensionWorkbench DockZeroSlot M5A-1 TextEdit edge probe\n")
    res = base.command(["/usr/bin/open", "-gj", "-a", TEXTEDIT_APP, str(tmp_txt)], directory, "textedit-launch", timeout=10)
    base.require(res.returncode == 0, f"open -gj TextEdit failed: {res.stderr.strip()}")
    deadline = time.monotonic() + 6.0
    st = None
    while time.monotonic() < deadline:
        st = _textedit_helper("status", directory, "textedit-wait-run")
        if st.get("running") is True:
            break
        time.sleep(0.15)
    base.require(isinstance(st, dict) and st.get("running") is True, f"TextEdit did not start: {st}")
    un = _textedit_helper("unhide", directory, "textedit-initial-unhide")
    base.require(un.get("ok") is True, f"TextEdit initial unhide failed: {un}")
    deadline2 = time.monotonic() + 5.0
    while time.monotonic() < deadline2:
        st = _textedit_helper("status", directory, "textedit-wait-win")
        if st.get("axWindowCount", 0) >= 1:
            break
        time.sleep(0.15)
    base.require(st.get("axWindowCount", 0) >= 1, f"TextEdit expected >=1 window, got: {st}")
    return {"pids": st["pids"], "pid": st["pid"], "windowCount": st["axWindowCount"], "tempFile": str(tmp_txt)}


def textedit_set_visible(visible, directory, label):
    action = "unhide" if visible else "hide"
    res = _textedit_helper(action, directory, label)
    base.require(res.get("ok") is True, f"TextEdit {action} failed: {res}")
    return res


def textedit_close_all_windows(directory):
    res = _textedit_helper("close-windows", directory, "textedit-close-all")
    base.require(res.get("ok") is True and res.get("remainingWindows") == 0,
                 f"TextEdit close-windows failed: {res}")
    return res


def textedit_quit_clean(directory, launched_pids):
    if textedit_pids():
        try:
            _textedit_helper("terminate", directory, "textedit-terminate")
        except Exception:
            pass
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and textedit_pids():
        time.sleep(0.1)
    for pid in launched_pids or ():
        if pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    deadline2 = time.monotonic() + 2.0
    while time.monotonic() < deadline2 and textedit_pids():
        time.sleep(0.1)
    tmp_txt = Path(directory) / "textedit-edge-probe.txt"
    try:
        if tmp_txt.exists():
            tmp_txt.unlink()
    except Exception:
        pass
    remaining = textedit_pids()
    return {"exited": not remaining, "remainingPids": remaining}

_WS_PROBE_STATE = None


def onscreen_window_bundles():
    """Return bundle IDs with >=1 onscreen layer-0 alpha>0 >=1x1px window on the current Space (~0.7ms)."""
    global _WS_PROBE_STATE
    if sys.platform != "darwin":
        return set()
    try:
        if _WS_PROBE_STATE is None:
            import ctypes
            import plistlib

            class _CGPoint(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

            class _CGSize(ctypes.Structure):
                _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

            class _CGRect(ctypes.Structure):
                _fields_ = [("origin", _CGPoint), ("size", _CGSize)]

            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            libproc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
            cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
            cg.CGRectMakeWithDictionaryRepresentation.argtypes = [ctypes.c_void_p, ctypes.POINTER(_CGRect)]
            cg.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool
            cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
            cf.CFArrayGetCount.restype = ctypes.c_long
            cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
            cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
            cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            cf.CFDictionaryGetValue.restype = ctypes.c_void_p
            cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
            cf.CFNumberGetValue.restype = ctypes.c_bool
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            libproc.proc_pidpath.restype = ctypes.c_int
            _WS_PROBE_STATE = {
                "ctypes": ctypes,
                "plistlib": plistlib,
                "CGRect": _CGRect,
                "cg": cg,
                "cf": cf,
                "libproc": libproc,
                "kLayer": ctypes.c_void_p.in_dll(cg, "kCGWindowLayer"),
                "kAlpha": ctypes.c_void_p.in_dll(cg, "kCGWindowAlpha"),
                "kBounds": ctypes.c_void_p.in_dll(cg, "kCGWindowBounds"),
                "kOwnerPID": ctypes.c_void_p.in_dll(cg, "kCGWindowOwnerPID"),
                "pathCache": {},
            }
        st = _WS_PROBE_STATE
        ctypes = st["ctypes"]
        cg, cf, libproc = st["cg"], st["cf"], st["libproc"]
        arr = cg.CGWindowListCopyWindowInfo(1 | 16, 0)  # OnScreenOnly | ExcludeDesktopElements
        if not arr:
            return set()
        out = set()
        try:
            cnt = cf.CFArrayGetCount(arr)
            for i in range(cnt):
                d = cf.CFArrayGetValueAtIndex(arr, i)
                lv = cf.CFDictionaryGetValue(d, st["kLayer"])
                av = cf.CFDictionaryGetValue(d, st["kAlpha"])
                bv = cf.CFDictionaryGetValue(d, st["kBounds"])
                pv = cf.CFDictionaryGetValue(d, st["kOwnerPID"])
                if not (lv and av and bv and pv):
                    continue
                layer = ctypes.c_int32(0)
                alpha = ctypes.c_double(0.0)
                pid = ctypes.c_int32(0)
                rect = st["CGRect"]()
                if not cf.CFNumberGetValue(lv, 3, ctypes.byref(layer)) or layer.value != 0:
                    continue
                if not cf.CFNumberGetValue(av, 13, ctypes.byref(alpha)) or alpha.value <= 0.0:
                    continue
                if not cg.CGRectMakeWithDictionaryRepresentation(bv, ctypes.byref(rect)):
                    continue
                if rect.size.width < 1.0 or rect.size.height < 1.0:
                    continue
                if not cf.CFNumberGetValue(pv, 3, ctypes.byref(pid)) or pid.value <= 0:
                    continue
                buf = ctypes.create_string_buffer(4096)
                n = libproc.proc_pidpath(int(pid.value), buf, 4096)
                if n <= 0:
                    continue
                path = buf.value.decode("utf-8", errors="replace")
                cache = st["pathCache"]
                if path in cache:
                    bid = cache[path]
                else:
                    bid = None
                    for parent in Path(path).parents:
                        if parent.suffix == ".app":
                            pl = parent / "Contents/Info.plist"
                            if pl.is_file():
                                try:
                                    with pl.open("rb") as f:
                                        bid = st["plistlib"].load(f).get("CFBundleIdentifier")
                                except Exception:
                                    bid = None
                            break
                    cache[path] = bid
                if bid:
                    out.add(bid)
        finally:
            cf.CFRelease(arr)
        return out
    except Exception:
        return set()


class DebouncedSlotController:
    """Event-driven controller enforcing ZeroSlotPolicy + AsymmetricHideDebouncer."""

    def __init__(self, client, observer, policy, debouncer, onscreen_bundles_probe=onscreen_window_bundles):
        self.client = client
        self.observer = observer
        self.policy = policy
        self.debouncer = debouncer
        self._onscreen_probe = onscreen_bundles_probe
        self._last_probe_at = 0.0
        self.hide_calls = 0
        self.restore_calls = 0
        self.drop_calls = 0
        self.protected_blocked = 0
        self.events_processed = 0
        self.live_probe_cancels = 0

    def _apply_hide(self, bundle_id):
        target_filter = bundle_id if self.policy.policy_mode == "scoped" else ""
        reply = self.client.call({
            "cmd": "apply",
            "bundleId": bundle_id,
            "decision": "hide",
            "targetFilter": target_filter,
        })
        self.hide_calls += 1
        data = (reply or {}).get("data") or {}
        if data.get("action") in ("hidden", "already_hidden"):
            self.debouncer.mark_hidden(bundle_id)
        else:
            self.debouncer.mark_visible(bundle_id)
        return reply

    def _apply_restore(self, bundle_id, decision):
        target_filter = bundle_id if self.policy.policy_mode == "scoped" else ""
        reply = self.client.call({
            "cmd": "apply",
            "bundleId": bundle_id,
            "decision": decision,
            "targetFilter": target_filter,
        })
        self.restore_calls += 1
        self.debouncer.mark_visible(bundle_id)
        return reply

    def _cancel_pending_if_onscreen(self, force=False):
        """While any hide is pending, verify live WindowServer onscreen presence and slide the debounce deadline."""
        if self._onscreen_probe is None or self.debouncer.next_due_in() is None:
            return 0
        now = time.monotonic()
        if not force and (now - self._last_probe_at) < 0.020:
            return 0
        self._last_probe_at = now
        live = self._onscreen_probe() or ()
        deferred = 0
        for bid in list(self.debouncer._pending):
            if bid in live:
                if self.debouncer.defer_pending(bid):
                    deferred += 1
                    self.live_probe_cancels += 1
        return deferred

    def process_record(self, rec):
        bid = rec.get("bundle")
        if not bid:
            return None
        self.events_processed += 1
        reason = rec.get("reason", "")
        decision = normalize_observer_decision(rec)
        if reason == "no_running_instance":
            was_tracked = self.debouncer.is_hidden(bid) or self.debouncer.is_pending(bid)
            self.debouncer.forget(bid)
            if was_tracked or self.policy.is_eligible_bundle(bid):
                self.drop_calls += 1
                return self.client.call({"cmd": "drop-dead", "bundleId": bid})
            return None

        verdict = self.policy.evaluate(bid, decision, is_pinned=False)
        if verdict.action == "noop":
            if verdict.reason == "protected_bundle" and decision == "hide":
                self.protected_blocked += 1
            return None

        act = self.debouncer.feed(bid, verdict.decision)
        if act.action == "hide_now":
            return self._apply_hide(bid)
        if act.action == "restore_now":
            return self._apply_restore(bid, verdict.decision)
        return None

    def flush_due(self):
        if self.debouncer.next_due_in() == 0.0:
            self._cancel_pending_if_onscreen(force=True)
        replies = []
        for act in self.debouncer.flush_due():
            verdict = self.policy.evaluate(act.bundle_id, "hide", is_pinned=False)
            if verdict.allow_hide:
                replies.append(self._apply_hide(act.bundle_id))
            else:
                self.debouncer.mark_visible(act.bundle_id)
        return replies

    def pump(self, duration_s=0.0, stop_when=None, tick_hook=None):
        end = time.monotonic() + max(0.0, duration_s)
        while True:
            if stop_when is not None and stop_when():
                return True
            now = time.monotonic()
            rem = end - now
            due_in = self.debouncer.next_due_in(now)
            wait_s = min(rem, 0.020 if due_in is not None else 0.05)
            if due_in is not None:
                wait_s = min(wait_s, due_in)
            wait_s = max(0.0, wait_s)
            records = self.observer.drain_events(wait_timeout=wait_s)
            for rec in records:
                self.process_record(rec)
            self._cancel_pending_if_onscreen(force=False)
            self.flush_due()
            if tick_hook is not None:
                tick_hook()
            if stop_when is not None and stop_when():
                return True
            if time.monotonic() >= end:
                return False
    def wait_for_observer(self, bundle_id, expected_decision=None, expected_reason=None,
                          timeout=6.0, tick_hook=None):
        def _matched():
            cur = self.observer.latest.get(bundle_id)
            if cur is None:
                return False
            if expected_decision is not None and normalize_observer_decision(cur) != expected_decision:
                return False
            if expected_reason is not None and cur.get("reason") != expected_reason:
                return False
            return True

        ok = self.pump(duration_s=timeout, stop_when=_matched, tick_hook=tick_hook)
        cur = self.observer.latest.get(bundle_id)
        if not ok:
            raise TimeoutError(
                f"Timed out waiting for observer {bundle_id} decision={expected_decision} "
                f"reason={expected_reason}; latest={cur}"
            )
        return cur

    def run_fixture_and_pump(self, ctl_path, app_name, action, directory, label,
                             extra_args=(), timeout=25.0, tick_hook=None):
        cmd = [sys.executable, str(ctl_path), "--app", app_name, action, *extra_args]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                proc.kill()
                proc.wait(timeout=2)
                raise TimeoutError(f"{app_name} {action} timed out after {timeout}s")
            self.pump(duration_s=0.025, tick_hook=tick_hook)
        stdout, stderr = proc.communicate(timeout=5)
        (Path(directory) / f"{label}.stdout").write_text(stdout)
        (Path(directory) / f"{label}.stderr").write_text(stderr)
        base.require(proc.returncode == 0,
                     f"{app_name} {action} failed ({proc.returncode}): {stderr.strip()} {stdout.strip()}")
        lines = [ln for ln in stdout.strip().splitlines() if ln.strip()]
        return json.loads(lines[-1])

    def stats(self):
        return {
            "eventsProcessed": self.events_processed,
            "hideCalls": self.hide_calls,
            "restoreCalls": self.restore_calls,
            "dropCalls": self.drop_calls,
            "protectedBlocked": self.protected_blocked,
            "liveProbeCancels": self.live_probe_cancels,
            "observerRestarts": self.observer.restart_count,
            "debouncer": self.debouncer.stats(),
        }


def _build_policy_for_everyday(base_policy, status_data, keep_eligible):
    present = set((status_data or {}).get("presentAppBundles") or [])
    keep = set(keep_eligible)
    auto_excluded = sorted(
        b for b in present
        if b and not b.startswith(":no-bundle:")
        and b not in keep
        and b not in DEFAULT_PROTECTED_BUNDLE_IDS
    )
    eff_policy = ZeroSlotPolicy(
        policy_mode="all-non-pinned",
        include_bundle_ids=base_policy.include_bundle_ids,
        exclude_bundle_ids=frozenset(set(base_policy.exclude_bundle_ids) | set(auto_excluded)),
        protected_bundle_ids=DEFAULT_PROTECTED_BUNDLE_IDS,
    )
    return eff_policy, auto_excluded


def verify_everyday_edges_metrics(steps, expected_dock_pid, uninstall_info, post_unload_rpc,
                                  session_detached, verify_post_unload_rpc):
    req = (
        "edge1_cmd_h_zero_false_hide",
        "edge2_rapid_debounce_zero_flicker",
        "edge3_hidden_quit_and_relaunch",
        "edge4_real_textedit",
    )
    for k in req:
        base.require(k in steps and isinstance(steps[k], dict), f"Missing everyday-edge step: {k}")

    # Edge 1: Cmd+H -> unknown -> 0 hideOps delta, slotPresent=true throughout.
    e1 = steps["edge1_cmd_h_zero_false_hide"]
    base.require(normalize_observer_decision(e1.get("observerHidden")) == "unknown",
                 f"Edge 1 expected unknown on Cmd+H: {e1.get('observerHidden')}")
    base.require(cs.bundle_slot_present(e1["dockHidden"], FIXTURE_A_BUNDLE),
                 "Edge 1 Cmd+H caused false hide (slotPresent!=true)")
    base.require(e1["hideOpsDeltaDuringCmdH"] == 0,
                 f"Edge 1 hideOps increased during Cmd+H: {e1['hideOpsDeltaDuringCmdH']}")
    base.require(normalize_observer_decision(e1.get("observerUnhidden")) == "show",
                 "Edge 1 expected show after unhide-app")
    base.require(cs.bundle_slot_present(e1["dockUnhidden"], FIXTURE_A_BUNDLE),
                 "Edge 1 slot must remain visible after unhide-app")

    # Edge 2: 8x60ms rapid close->open under 250ms debounce -> 0 hideOps delta, then >400ms collapse.
    e2 = steps["edge2_rapid_debounce_zero_flicker"]
    base.require(e2.get("rapidCycleCount", 0) >= 8, f"Edge 2 expected >=8 rapid cycles: {e2}")
    base.require(e2.get("hideOpsDeltaDuringRapid") == 0,
                 f"Edge 2 rapid oscillation leaked hideOps: {e2.get('hideOpsDeltaDuringRapid')}")
    base.require(cs.bundle_slot_present(e2["dockAfterRapid"], FIXTURE_A_BUNDLE),
                 "Edge 2 slot flickered/disappeared during rapid oscillation")
    base.require(not cs.bundle_slot_present(e2["dockCollapsed"], FIXTURE_A_BUNDLE),
                 "Edge 2 sustained close did not collapse slot")
    m2 = cs._calibrated_multi_delta(e2["dockBeforeCollapse"], e2["dockCollapsed"], -1)
    base.require((-m2["calibratedTargetWidthDeltaPx"]) >= MIN_SLOT_DELTA_PX,
                 f"Edge 2 collapse shrink insufficient: {m2}")

    # Edge 3: quit while hidden -> dead slot auto-dropped (dropOps>=1, stashedCount==0), relaunch & re-collapse.
    e3 = steps["edge3_hidden_quit_and_relaunch"]
    base.require(e3.get("dropOpsDelta", 0) >= 1, f"Edge 3 dead slot was not dropped: {e3}")
    st_q = (e3.get("statusAfterQuit") or {}).get("data") or {}
    base.require(st_q.get("stashedCount") == 0, f"Edge 3 stashedCount != 0 after quit: {st_q}")
    base.require(not cs.bundle_slot_present(e3["dockAfterQuit"], FIXTURE_A_BUNDLE),
                 "Edge 3 dead tile must not appear in Dock after quit")
    base.require(e3.get("oldPid") != e3.get("newPid") and isinstance(e3.get("newPid"), int),
                 f"Edge 3 relaunch PID did not change: old={e3.get('oldPid')} new={e3.get('newPid')}")
    base.require(cs.bundle_slot_present(e3["dockRelaunched"], FIXTURE_A_BUNDLE),
                 "Edge 3 relaunched fixture slot not visible")
    base.require(not cs.bundle_slot_present(e3["dockRecollapsed"], FIXTURE_A_BUNDLE),
                 "Edge 3 relaunched fixture did not collapse again")
    m3 = cs._calibrated_multi_delta(e3["dockBeforeRecollapse"], e3["dockRecollapsed"], -1)
    base.require((-m3["calibratedTargetWidthDeltaPx"]) >= MIN_SLOT_DELTA_PX,
                 f"Edge 3 re-collapse shrink insufficient: {m3}")

    # Edge 4: real Apple TextEdit open -> Cmd+H (unknown, zero false hide) -> 0 windows collapse -> unload restore.
    e4 = steps["edge4_real_textedit"]
    base.require(cs.bundle_slot_present(e4["dockOpen"], TEXTEDIT_BUNDLE),
                 "Edge 4 TextEdit slot not visible with open document")
    base.require(normalize_observer_decision(e4.get("observerCmdH")) == "unknown",
                 f"Edge 4 TextEdit Cmd+H must emit unknown: {e4.get('observerCmdH')}")
    base.require(e4.get("hideOpsDeltaDuringCmdH") == 0,
                 f"Edge 4 TextEdit Cmd+H leaked hideOps: {e4.get('hideOpsDeltaDuringCmdH')}")
    base.require(cs.bundle_slot_present(e4["dockCmdH"], TEXTEDIT_BUNDLE),
                 "Edge 4 TextEdit Cmd+H caused false hide")
    base.require(not cs.bundle_slot_present(e4["dockCollapsed"], TEXTEDIT_BUNDLE),
                 "Edge 4 TextEdit 0-window did not collapse")
    m4_col = cs._calibrated_multi_delta(e4["dockBeforeCollapse"], e4["dockCollapsed"], -1)
    base.require((-m4_col["calibratedTargetWidthDeltaPx"]) >= MIN_SLOT_DELTA_PX,
                 f"Edge 4 TextEdit collapse shrink insufficient: {m4_col}")
    base.require(cs.bundle_slot_present(e4["dockAfterUnload"], TEXTEDIT_BUNDLE),
                 "Edge 4 TextEdit slot did not restore on clean unload")
    m4_res = cs._calibrated_multi_delta(e4["dockBeforeUnload"], e4["dockAfterUnload"], +1)
    base.require(m4_res["calibratedTargetWidthDeltaPx"] >= MIN_SLOT_DELTA_PX,
                 f"Edge 4 TextEdit unload restore expand insufficient: {m4_res}")
    base.require(isinstance(uninstall_info, dict) and uninstall_info.get("uninstalled") is True
                 and uninstall_info.get("hooksDetached") is True
                 and uninstall_info.get("dlcloseReturn") == 0
                 and uninstall_info.get("stillResidentAfterDlclose") is False,
                 f"Edge 4 uninstall/dlclose incomplete: {uninstall_info}")
    mod_un = (uninstall_info.get("moduleUninstall") or {}).get("data") or {}
    base.require(mod_un.get("restoredCount", 0) >= 1 and mod_un.get("stashedRemaining") == 0
                 and mod_un.get("barrierOk") is True,
                 f"Edge 4 native uninstall incomplete: {mod_un}")
    verify_post_unload_rpc(post_unload_rpc)
    base.require(session_detached is True, "Edge 4 session must be detached")

    for name, dock in (
        ("edge1.dockHidden", e1["dockHidden"]),
        ("edge2.dockCollapsed", e2["dockCollapsed"]),
        ("edge3.dockRecollapsed", e3["dockRecollapsed"]),
        ("edge4.dockCollapsed", e4["dockCollapsed"]),
        ("edge4.dockAfterUnload", e4["dockAfterUnload"]),
    ):
        base.require(dock.get("dockPid") == expected_dock_pid, f"{name}: Dock PID drifted")

    return {
        "edge1CmdHZeroFalseHide": True,
        "edge2RapidHideOpsDelta": e2["hideOpsDeltaDuringRapid"],
        "edge2CollapsePx": round(-m2["calibratedTargetWidthDeltaPx"], 2),
        "edge3DropOpsDelta": e3["dropOpsDelta"],
        "edge3RecollapsePx": round(-m3["calibratedTargetWidthDeltaPx"], 2),
        "edge4TextEditCmdHZeroFalseHide": True,
        "edge4TextEditCollapsePx": round(-m4_col["calibratedTargetWidthDeltaPx"], 2),
        "edge4TextEditUnloadRestorePx": m4_res["calibratedTargetWidthDeltaPx"],
    }


def run_verify_everyday_edges(args, before, source, dylib_path, directory, evidence, dzs_mod):
    dock_pid = before["host"]["pid"]
    observer = None
    fixture_running = False
    launched_textedit_pids = []
    steps = evidence["everydayEdgeSteps"] = {}
    try:
        evidence["stage"] = "everyday-precheck"
        base.require(not textedit_pids(), "TextEdit must not be running before verify-everyday-edges")
        base.command([sys.executable, str(args.fixture_ctl), "--app", FIXTURE_A_APP, "quit"],
                     directory, "pre-quit-a", timeout=10)
        time.sleep(0.3)
        baseline_dock = cs.inspect_dock_bundles(
            args.tile_inspector, [FIXTURE_A_BUNDLE, TEXTEDIT_BUNDLE], directory, "baseline-dock"
        )
        evidence["dockBaseline"] = baseline_dock
        base.require(not cs.bundle_slot_present(baseline_dock, TEXTEDIT_BUNDLE),
                     "TextEdit appears pinned or running in Dock baseline; aborting")

        observer = dzs_mod.SpaceObserverStream(args.space_observer, None, directory)
        observer.start()
        time.sleep(0.4)

        evidence["stage"] = "worker"
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe(duplex=True)
        with dzs_mod.short_frida_cache() as cache_info, (directory / "events.jsonl").open("a", buffering=1) as events:
            evidence["cache"] = cache_info
            proc = ctx.Process(
                target=dzs_mod.worker,
                args=(child, before, source.decode(), evidence["challenge"],
                      str(dylib_path), str(directory), cache_info["shortRuntimeCache"],
                      max(args.timeout - 5.0, 20.0)),
            )
            proc.start()
            child.close()
            client = dzs_mod.WorkerClient(proc, parent, args.timeout, events, evidence, cache_info)
            try:
                client.wait_for_kind({"ready"})
                init_status = client.call({"cmd": "status"})
                baseline_present = (init_status.get("data") or {}).get("presentAppBundles") or []
                eff_policy, auto_excluded = _build_policy_for_everyday(
                    args._policy, init_status.get("data"), {FIXTURE_A_BUNDLE, TEXTEDIT_BUNDLE}
                )
                evidence["effectivePolicy"] = eff_policy.to_dict()
                evidence["autoExcludedPreexistingApps"] = auto_excluded
                evidence["protectedAuditInitial"] = cs.audit_protected_apps(init_status, eff_policy, baseline_present)

                debouncer = AsymmetricHideDebouncer(hide_debounce_ms=args.hide_debounce_ms)
                ctrl = DebouncedSlotController(client, observer, eff_policy, debouncer)
                ctrl.pump(duration_s=0.2)

                # ------------------------------------------------------------------
                # Edge 1: Cmd+H hidden app -> space-observer=unknown -> 0 false hide
                # ------------------------------------------------------------------
                evidence["stage"] = "edge1-cmd-h"
                fix_start = ctrl.run_fixture_and_pump(args.fixture_ctl, FIXTURE_A_APP, "start", directory, "e1-start")
                fixture_running = True
                fix_open = ctrl.run_fixture_and_pump(
                    args.fixture_ctl, FIXTURE_A_APP, "open-window", directory, "e1-open-w1", ["--id", "w1"]
                )
                obs_e1_open = ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0)
                dock_e1_open = cs.wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e1-open",
                    lambda d: cs.bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
                )
                st_e1_before = client.call({"cmd": "status"})
                hide_ops_e1_before = (st_e1_before.get("data") or {}).get("hideOps", 0)

                fix_hide = ctrl.run_fixture_and_pump(args.fixture_ctl, FIXTURE_A_APP, "hide-app", directory, "e1-hide-app")
                obs_e1_hidden = ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="unknown", timeout=6.0)
                # Wait strictly longer than hide_debounce_ms to prove unknown never schedules hide.
                ctrl.pump(duration_s=max(0.45, (args.hide_debounce_ms / 1000.0) + 0.2))
                st_e1_hidden = client.call({"cmd": "status"})
                hide_ops_e1_after = (st_e1_hidden.get("data") or {}).get("hideOps", 0)
                prot_e1 = cs.audit_protected_apps(st_e1_hidden, eff_policy, baseline_present)
                dock_e1_hidden = cs.inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e1-hidden")

                fix_unhide = ctrl.run_fixture_and_pump(args.fixture_ctl, FIXTURE_A_APP, "unhide-app", directory, "e1-unhide-app")
                obs_e1_unhidden = ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0)
                dock_e1_unhidden = cs.wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e1-unhidden",
                    lambda d: cs.bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
                )
                steps["edge1_cmd_h_zero_false_hide"] = {
                    "start": fix_start, "open": fix_open, "hideApp": fix_hide, "unhideApp": fix_unhide,
                    "observerOpen": obs_e1_open, "observerHidden": obs_e1_hidden, "observerUnhidden": obs_e1_unhidden,
                    "dockOpen": dock_e1_open, "dockHidden": dock_e1_hidden, "dockUnhidden": dock_e1_unhidden,
                    "statusBefore": st_e1_before, "statusHidden": st_e1_hidden,
                    "hideOpsDeltaDuringCmdH": hide_ops_e1_after - hide_ops_e1_before,
                    "protectedAudit": prot_e1,
                }

                # ------------------------------------------------------------------
                # Edge 2: 8x60ms rapid close->open under 250ms debounce -> 0 hideOps
                #         then sustained close >400ms -> collapse -68px
                # ------------------------------------------------------------------
                evidence["stage"] = "edge2-rapid-debounce"
                st_e2_before = client.call({"cmd": "status"})
                hide_ops_e2_before = (st_e2_before.get("data") or {}).get("hideOps", 0)
                deb_before = debouncer.stats()

                rapid_res = ctrl.run_fixture_and_pump(
                    args.fixture_ctl, FIXTURE_A_APP, "rapid-cycle", directory, "e2-rapid-8x60ms",
                    ["--count", "8", "--interval-ms", "60", "--id", "w1"], timeout=25.0,
                )
                ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=4.0)
                st_e2_after_rapid = client.call({"cmd": "status"})
                hide_ops_e2_after_rapid = (st_e2_after_rapid.get("data") or {}).get("hideOps", 0)
                dock_e2_after_rapid = cs.inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e2-after-rapid")

                # Sustained close >400ms -> debounce fires -> true collapse.
                dock_e2_pre = cs.inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e2-before-collapse")
                fix_e2_close = ctrl.run_fixture_and_pump(
                    args.fixture_ctl, FIXTURE_A_APP, "close-window", directory, "e2-close-w1", ["--id", "w1"]
                )
                obs_e2_hide = ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="hide", timeout=6.0)
                ctrl.pump(
                    duration_s=max(1.5, (args.hide_debounce_ms / 1000.0) + 1.0),
                    stop_when=lambda: debouncer.is_hidden(FIXTURE_A_BUNDLE),
                )
                dock_e2_col = cs.wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e2-collapsed",
                    lambda d: not cs.bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
                )
                st_e2_col = client.call({"cmd": "status"})
                steps["edge2_rapid_debounce_zero_flicker"] = {
                    "rapidCycle": rapid_res,
                    "rapidCycleCount": len(rapid_res.get("cycles") or []),
                    "debouncerBefore": deb_before,
                    "debouncerAfter": debouncer.stats(),
                    "statusBefore": st_e2_before, "statusAfterRapid": st_e2_after_rapid, "statusCollapsed": st_e2_col,
                    "hideOpsDeltaDuringRapid": hide_ops_e2_after_rapid - hide_ops_e2_before,
                    "dockAfterRapid": dock_e2_after_rapid,
                    "closeWindow": fix_e2_close, "observerHide": obs_e2_hide,
                    "dockBeforeCollapse": dock_e2_pre, "dockCollapsed": dock_e2_col,
                }

                # ------------------------------------------------------------------
                # Edge 3: Hidden-state quit -> C auto-prune (dropOps>=1, stashed=0)
                #         -> relaunch (new PID) -> open -> close -> re-collapse
                # ------------------------------------------------------------------
                evidence["stage"] = "edge3-hidden-quit-relaunch"
                old_pid = fix_start["pid"]
                drop_ops_before = (st_e2_col.get("data") or {}).get("dropOps", 0)
                # Quit directly while stashed without calling controller drop-dead first,
                # so status() directly proves DockZeroSlotModule.c kill(pid,0)!=0 auto-prune.
                fix_e3_quit = cs.run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "quit", directory, "e3-quit-hidden")
                fixture_running = False
                base.require(wait_pid_exit(old_pid, timeout=5.0), f"Fixture PID {old_pid} did not exit")
                time.sleep(0.15)
                st_e3_after_quit = client.call({"cmd": "status"})
                drop_ops_after = (st_e3_after_quit.get("data") or {}).get("dropOps", 0)
                debouncer.forget(FIXTURE_A_BUNDLE)
                ctrl.pump(duration_s=0.25)
                dock_e3_after_quit = cs.inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e3-after-quit")

                # Relaunch Fixture A (new PID), open 1 window, verify visible, then close & re-collapse.
                fix_e3_relaunch = ctrl.run_fixture_and_pump(args.fixture_ctl, FIXTURE_A_APP, "start", directory, "e3-relaunch")
                fixture_running = True
                new_pid = fix_e3_relaunch["pid"]
                fix_e3_open = ctrl.run_fixture_and_pump(
                    args.fixture_ctl, FIXTURE_A_APP, "open-window", directory, "e3-relaunch-open", ["--id", "w1"]
                )
                obs_e3_show = ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0)
                dock_e3_relaunched = cs.wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e3-relaunched",
                    lambda d: cs.bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
                )
                dock_e3_pre_col = cs.inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e3-before-recollapse")
                fix_e3_close = ctrl.run_fixture_and_pump(
                    args.fixture_ctl, FIXTURE_A_APP, "close-window", directory, "e3-relaunch-close", ["--id", "w1"]
                )
                obs_e3_hide = ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="hide", timeout=6.0)
                ctrl.pump(
                    duration_s=max(1.5, (args.hide_debounce_ms / 1000.0) + 1.0),
                    stop_when=lambda: debouncer.is_hidden(FIXTURE_A_BUNDLE),
                )
                dock_e3_recol = cs.wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "e3-recollapsed",
                    lambda d: not cs.bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
                )
                st_e3_recol = client.call({"cmd": "status"})
                steps["edge3_hidden_quit_and_relaunch"] = {
                    "oldPid": old_pid, "newPid": new_pid,
                    "quitHidden": fix_e3_quit, "statusAfterQuit": st_e3_after_quit,
                    "dropOpsBefore": drop_ops_before, "dropOpsAfter": drop_ops_after,
                    "dropOpsDelta": drop_ops_after - drop_ops_before,
                    "dockAfterQuit": dock_e3_after_quit,
                    "relaunch": fix_e3_relaunch, "relaunchOpen": fix_e3_open,
                    "observerShow": obs_e3_show, "dockRelaunched": dock_e3_relaunched,
                    "relaunchClose": fix_e3_close, "observerHide": obs_e3_hide,
                    "dockBeforeRecollapse": dock_e3_pre_col, "dockRecollapsed": dock_e3_recol,
                    "statusRecollapsed": st_e3_recol,
                }

                # Quit Fixture A cleanly before Edge 4 so Edge 4 isolates real Apple TextEdit.
                cs.run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "quit", directory, "e3-final-quit")
                fixture_running = False
                wait_pid_exit(new_pid, timeout=5.0)
                debouncer.forget(FIXTURE_A_BUNDLE)
                ctrl.pump(duration_s=0.3)
                client.call({"cmd": "status"})

                # ------------------------------------------------------------------
                # Edge 4: Real Apple TextEdit (open -> Cmd+H unknown -> unhide ->
                #         0 windows collapse -> clean unload restores TextEdit slot)
                # ------------------------------------------------------------------
                evidence["stage"] = "edge4-real-textedit"
                te_launch = launch_textedit_with_doc(directory)
                launched_textedit_pids = list(te_launch["pids"])
                te_pid = te_launch["pid"]
                obs_te_open = ctrl.wait_for_observer(TEXTEDIT_BUNDLE, expected_decision="show", timeout=8.0)
                dock_te_open = cs.wait_for_dock_bundles(
                    args.tile_inspector, [TEXTEDIT_BUNDLE], directory, "e4-te-open",
                    lambda d: cs.bundle_slot_present(d, TEXTEDIT_BUNDLE), timeout=5.0,
                )
                st_te_before = client.call({"cmd": "status"})
                hide_ops_te_before = (st_te_before.get("data") or {}).get("hideOps", 0)

                te_hide_res = textedit_set_visible(False, directory, "e4-te-cmd-h")
                obs_te_cmd_h = ctrl.wait_for_observer(TEXTEDIT_BUNDLE, expected_decision="unknown", timeout=6.0)
                ctrl.pump(duration_s=max(0.45, (args.hide_debounce_ms / 1000.0) + 0.2))
                st_te_cmd_h = client.call({"cmd": "status"})
                hide_ops_te_cmd_h = (st_te_cmd_h.get("data") or {}).get("hideOps", 0)
                prot_te_cmd_h = cs.audit_protected_apps(st_te_cmd_h, eff_policy, baseline_present)
                dock_te_cmd_h = cs.inspect_dock_bundles(args.tile_inspector, [TEXTEDIT_BUNDLE], directory, "e4-te-cmd-h")

                te_unhide_res = textedit_set_visible(True, directory, "e4-te-unhide")
                obs_te_unhide = ctrl.wait_for_observer(TEXTEDIT_BUNDLE, expected_decision="show", timeout=6.0)
                dock_te_unhide = cs.wait_for_dock_bundles(
                    args.tile_inspector, [TEXTEDIT_BUNDLE], directory, "e4-te-unhide",
                    lambda d: cs.bundle_slot_present(d, TEXTEDIT_BUNDLE), timeout=4.0,
                )

                dock_te_pre_col = cs.inspect_dock_bundles(args.tile_inspector, [TEXTEDIT_BUNDLE], directory, "e4-te-before-col")
                te_close_res = textedit_close_all_windows(directory)
                base.require(pid_alive(te_pid), f"TextEdit PID {te_pid} exited unexpectedly after closing windows")
                obs_te_hide = ctrl.wait_for_observer(TEXTEDIT_BUNDLE, expected_decision="hide", timeout=6.0)
                ctrl.pump(
                    duration_s=max(1.5, (args.hide_debounce_ms / 1000.0) + 1.0),
                    stop_when=lambda: debouncer.is_hidden(TEXTEDIT_BUNDLE),
                )
                dock_te_col = cs.wait_for_dock_bundles(
                    args.tile_inspector, [TEXTEDIT_BUNDLE], directory, "e4-te-collapsed",
                    lambda d: not cs.bundle_slot_present(d, TEXTEDIT_BUNDLE), timeout=4.0,
                )
                st_te_col = client.call({"cmd": "status"})
                prot_te_col = cs.audit_protected_apps(st_te_col, eff_policy, baseline_present)
                evidence["controllerStats"] = ctrl.stats()

                # Clean unload while TextEdit is still alive with 0 windows -> immediate restore!
                evidence["stage"] = "edge4-unload"
                dock_te_pre_un = cs.inspect_dock_bundles(args.tile_inspector, [TEXTEDIT_BUNDLE], directory, "e4-te-before-unload")
                evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
            except BaseException:
                if "supervision" not in evidence:
                    evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
                raise
            finally:
                proc.close()

        base.require(cache_info.get("runtimeCacheRemoved") is True, "Short runtime cache was not removed")
        base.require(pid_alive(te_pid), f"TextEdit PID {te_pid} was not running after unload")
        dock_te_after_un = cs.wait_for_dock_bundles(
            args.tile_inspector, [TEXTEDIT_BUNDLE], directory, "e4-te-after-unload",
            lambda d: cs.bundle_slot_present(d, TEXTEDIT_BUNDLE), timeout=4.0,
        )
        steps["edge4_real_textedit"] = {
            "launch": te_launch, "cmdH": te_hide_res, "unhide": te_unhide_res, "closeAll": te_close_res,
            "observerOpen": obs_te_open, "observerCmdH": obs_te_cmd_h,
            "observerUnhide": obs_te_unhide, "observerHide": obs_te_hide,
            "dockOpen": dock_te_open, "dockCmdH": dock_te_cmd_h, "dockUnhide": dock_te_unhide,
            "dockBeforeCollapse": dock_te_pre_col, "dockCollapsed": dock_te_col,
            "dockBeforeUnload": dock_te_pre_un, "dockAfterUnload": dock_te_after_un,
            "statusBefore": st_te_before, "statusCmdH": st_te_cmd_h, "statusCollapsed": st_te_col,
            "hideOpsDeltaDuringCmdH": hide_ops_te_cmd_h - hide_ops_te_before,
            "protectedAuditCmdH": prot_te_cmd_h, "protectedAuditCollapsed": prot_te_col,
        }
        wstate = evidence["worker"]
        base.require(not evidence["supervision"]["failure"]
                     and evidence["supervision"]["workerExitCode"] == 0
                     and wstate.get("completed") is True,
                     f"Worker did not complete cleanly: {wstate.get('failure') or evidence['supervision']}")
        evidence["summaryMetrics"] = verify_everyday_edges_metrics(
            steps, dock_pid,
            wstate.get("uninstallResult"), wstate.get("postUnloadRPC"), wstate.get("sessionDetached"),
            dzs_mod.verify_post_unload_rpc,
        )
    finally:
        if observer is not None:
            observer.stop()
        if launched_textedit_pids or textedit_pids():
            try:
                te_quit = textedit_quit_clean(directory, launched_textedit_pids)
                evidence["texteditQuit"] = te_quit
                if te_quit.get("exited"):
                    evidence["dockAfterTextEditQuit"] = cs.wait_for_dock_bundles(
                        args.tile_inspector, [TEXTEDIT_BUNDLE], directory, "after-te-quit",
                        lambda d: not cs.bundle_slot_present(d, TEXTEDIT_BUNDLE), timeout=4.0,
                    )
            except Exception as err:
                evidence["texteditQuitError"] = f"{type(err).__name__}: {err}"
        if fixture_running:
            try:
                evidence["fixtureQuit"] = cs.run_fixture_cmd(
                    args.fixture_ctl, FIXTURE_A_APP, "quit", directory, "cleanup-quit-a"
                )
            except Exception as err:
                evidence["fixtureQuitError"] = f"{type(err).__name__}: {err}"


def _summarize_process_curve(samples, key):
    rss_vals = []
    cpu_vals = []
    timed_rss = []
    for s in samples:
        entry = s.get(key) or {}
        r = entry.get("rssMB")
        c = entry.get("cpuPct")
        if isinstance(r, (int, float)):
            rss_vals.append(float(r))
            timed_rss.append((float(s.get("elapsedSec", 0.0)), float(r)))
        if isinstance(c, (int, float)):
            cpu_vals.append(float(c))
    if not rss_vals:
        return {
            "startRssMB": None, "peakRssMB": None, "endRssMB": None,
            "lastHalfNetGrowthMB": None, "avgCpuPct": None, "peakCpuPct": None,
        }
    total_span = timed_rss[-1][0] - timed_rss[0][0] if len(timed_rss) >= 2 else 0.0
    cutoff = timed_rss[-1][0] - min(30.0, total_span / 2.0)
    half_start_rss = rss_vals[0]
    for t, r in timed_rss:
        if t >= cutoff:
            half_start_rss = r
            break
    return {
        "startRssMB": round(rss_vals[0], 2),
        "peakRssMB": round(max(rss_vals), 2),
        "endRssMB": round(rss_vals[-1], 2),
        "lastHalfNetGrowthMB": round(rss_vals[-1] - half_start_rss, 2),
        "avgCpuPct": round(sum(cpu_vals) / len(cpu_vals), 2) if cpu_vals else None,
        "peakCpuPct": round(max(cpu_vals), 2) if cpu_vals else None,
    }


def verify_soak_metrics(soak_data, expected_dock_pid, soak_seconds, uninstall_info,
                        post_unload_rpc, session_detached, verify_post_unload_rpc,
                        max_rss_growth_mb=30.0, max_observer_recovery_ms=2000.0):
    samples = soak_data.get("samples") or []
    min_samples = max(3, int(soak_seconds // 5))
    base.require(len(samples) >= min_samples,
                 f"Insufficient soak telemetry samples: {len(samples)} < {min_samples}")
    duration = float(soak_data.get("durationSec", 0.0))
    base.require(duration >= soak_seconds * 0.95,
                 f"Soak duration too short: {duration:.2f}s < {soak_seconds * 0.95:.2f}s")

    ax_failures = []
    for idx, s in enumerate(samples):
        dock = s.get("dock") or {}
        base.require(dock.get("pid") == expected_dock_pid,
                     f"Sample {idx}: Dock PID changed ({dock.get('pid')} != {expected_dock_pid})")
        if dock.get("axResponsive") is not True or dock.get("axError", -1) != 0:
            ax_failures.append({"sample": idx, "dock": dock})
        base.require(not (dock.get("protectedStashed") or []),
                     f"Sample {idx}: protected apps stashed: {dock.get('protectedStashed')}")
    base.require(not ax_failures, f"AX responsiveness dropped during soak: {ax_failures}")

    restarts = soak_data.get("observerRestartEvents") or []
    base.require(len(restarts) >= 1, "Soak must verify >=1 space-observer SIGKILL auto-recovery")
    max_rec_ms = 0.0
    for r in restarts:
        rec_ms = float(r.get("recoveryDurationMs", 999999.0))
        max_rec_ms = max(max_rec_ms, rec_ms)
        base.require(rec_ms <= max_observer_recovery_ms,
                     f"Observer recovery exceeded {max_observer_recovery_ms}ms: {r}")
        base.require(r.get("newPid") and r.get("newPid") != r.get("oldPid"),
                     f"Observer restart did not spawn a new PID: {r}")
    base.require(soak_data.get("postRecoveryVerified") is True,
                 "Soak did not verify live Dock control after space-observer recovery")

    curves = {
        k: _summarize_process_curve(samples, k)
        for k in ("controller", "worker", "spaceObserver", "dock")
    }
    for k, c in curves.items():
        growth = c.get("lastHalfNetGrowthMB")
        if growth is not None:
            base.require(growth < max_rss_growth_mb,
                         f"Soak RSS growth exceeded {max_rss_growth_mb}MB for {k}: {c}")

    base.require(isinstance(uninstall_info, dict) and uninstall_info.get("uninstalled") is True
                 and uninstall_info.get("hooksDetached") is True
                 and uninstall_info.get("dlcloseReturn") == 0
                 and uninstall_info.get("stillResidentAfterDlclose") is False,
                 f"Soak uninstall/dlclose incomplete: {uninstall_info}")
    mod_un = (uninstall_info.get("moduleUninstall") or {}).get("data") or {}
    base.require(mod_un.get("stashedRemaining") == 0 and mod_un.get("barrierOk") is True,
                 f"Soak native uninstall incomplete: {mod_un}")
    base.require(mod_un.get("hideOps", 0) >= 2 and mod_un.get("dropOps", 0) >= 1,
                 f"Soak did not exercise expected hide/drop ops: {mod_un}")
    verify_post_unload_rpc(post_unload_rpc)
    base.require(session_detached is True, "Soak session must be detached")

    return {
        "durationSec": round(duration, 2),
        "sampleCount": len(samples),
        "axResponseRatePct": 100.0,
        "observerRestartCount": len(restarts),
        "maxObserverRecoveryMs": round(max_rec_ms, 2),
        "hideOps": mod_un.get("hideOps", 0),
        "restoreOps": mod_un.get("restoreOps", 0),
        "dropOps": mod_un.get("dropOps", 0),
        "roundsCompleted": len(soak_data.get("rounds") or []),
        "curves": curves,
    }


def run_verify_soak(args, before, source, dylib_path, directory, evidence, dzs_mod):
    dock_pid = before["host"]["pid"]
    soak_seconds = float(args.soak_seconds)
    observer = None
    fixture_running = False
    soak_data = evidence["soak"] = {
        "targetSeconds": soak_seconds,
        "samples": [],
        "rounds": [],
        "observerRestartEvents": [],
        "postRecoveryVerified": False,
    }
    try:
        evidence["stage"] = "soak-setup"
        base.command([sys.executable, str(args.fixture_ctl), "--app", FIXTURE_A_APP, "quit"],
                     directory, "soak-pre-quit-a", timeout=10)
        time.sleep(0.3)
        observer = dzs_mod.SpaceObserverStream(args.space_observer, None, directory, auto_restart=True)
        observer.start()
        time.sleep(0.4)

        evidence["stage"] = "worker"
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe(duplex=True)
        with dzs_mod.short_frida_cache() as cache_info, (directory / "events.jsonl").open("a", buffering=1) as events:
            evidence["cache"] = cache_info
            proc = ctx.Process(
                target=dzs_mod.worker,
                args=(child, before, source.decode(), evidence["challenge"],
                      str(dylib_path), str(directory), cache_info["shortRuntimeCache"],
                      max(args.timeout - 5.0, soak_seconds + 40.0)),
            )
            proc.start()
            child.close()
            client = dzs_mod.WorkerClient(proc, parent, max(args.timeout, soak_seconds + 45.0), events, evidence, cache_info)
            try:
                client.wait_for_kind({"ready"})
                init_status = client.call({"cmd": "status"})
                baseline_present = (init_status.get("data") or {}).get("presentAppBundles") or []
                eff_policy, auto_excluded = _build_policy_for_everyday(
                    args._policy, init_status.get("data"), {FIXTURE_A_BUNDLE}
                )
                evidence["effectivePolicy"] = eff_policy.to_dict()
                evidence["autoExcludedPreexistingApps"] = auto_excluded
                evidence["protectedAuditInitial"] = cs.audit_protected_apps(init_status, eff_policy, baseline_present)

                debouncer = AsymmetricHideDebouncer(hide_debounce_ms=args.hide_debounce_ms)
                ctrl = DebouncedSlotController(client, observer, eff_policy, debouncer)
                soak_start = time.monotonic()
                next_sample_at = soak_start
                sample_idx = 0

                def take_sample(force=False):
                    nonlocal next_sample_at, sample_idx
                    now = time.monotonic()
                    if not force and now < next_sample_at:
                        return
                    sample_idx += 1
                    next_sample_at = max(now + 5.0, next_sample_at + 5.0)
                    st = client.call({"cmd": "status"})
                    st_data = (st or {}).get("data") or {}
                    stashed = set(st_data.get("stashedBundles") or [])
                    prot_stashed = sorted(stashed & set(DEFAULT_PROTECTED_BUNDLE_IDS))
                    h = base.health(directory, before, f"soak-health-{sample_idx}")
                    dock_m = sample_process_metrics(dock_pid)
                    dock_m.update({
                        "axResponsive": h.get("responsive") is True,
                        "axError": h.get("axError"),
                        "stashedCount": st_data.get("stashedCount"),
                        "hideOps": st_data.get("hideOps"),
                        "restoreOps": st_data.get("restoreOps"),
                        "dropOps": st_data.get("dropOps"),
                        "tileCount": st_data.get("tileCount"),
                        "protectedStashed": prot_stashed,
                    })
                    obs_m = sample_process_metrics(observer.pid)
                    obs_m["restartCount"] = observer.restart_count
                    soak_data["samples"].append({
                        "sample": sample_idx,
                        "elapsedSec": round(now - soak_start, 2),
                        "controller": sample_process_metrics(os.getpid()),
                        "worker": sample_process_metrics(proc.pid),
                        "spaceObserver": obs_m,
                        "dock": dock_m,
                    })

                def ensure_fixture_started(tag):
                    nonlocal fixture_running
                    if not fixture_running:
                        r = ctrl.run_fixture_and_pump(
                            args.fixture_ctl, FIXTURE_A_APP, "start", directory, f"soak-start-{tag}",
                            tick_hook=take_sample,
                        )
                        fixture_running = True
                        return r
                    return None

                take_sample(force=True)
                evidence["stage"] = "soak-running"
                kill_at = soak_seconds * 0.5
                observer_killed = False
                round_idx = 0
                next_round_at = soak_start

                while True:
                    now = time.monotonic()
                    elapsed = now - soak_start
                    take_sample()

                    # Active fault injection at ~30s (50%): SIGKILL space-observer only.
                    if not observer_killed and elapsed >= kill_at:
                        observer_killed = True
                        evidence["stage"] = "soak-observer-sigkill"
                        old_obs_pid = observer.pid
                        base.require(isinstance(old_obs_pid, int) and old_obs_pid > 0,
                                     "space-observer PID missing before SIGKILL test")
                        pre_restarts = observer.restart_count
                        t_kill = time.monotonic()
                        os.kill(old_obs_pid, signal.SIGKILL)
                        # Pump immediately so SpaceObserverStream reaps the dead child and respawns.
                        recovered = ctrl.pump(
                            duration_s=2.5,
                            stop_when=lambda: observer.restart_count > pre_restarts and observer.pid not in (None, old_obs_pid),
                        )
                        wall_rec_ms = round((time.monotonic() - t_kill) * 1000.0, 2)
                        take_sample()
                        base.require(recovered and wall_rec_ms <= 2000.0,
                                     f"space-observer did not auto-recover within 2s (wall={wall_rec_ms}ms, events={observer.restart_events})")
                        ensure_fixture_started("post-recovery")
                        ctrl.run_fixture_and_pump(
                            args.fixture_ctl, FIXTURE_A_APP, "open-window", directory, "soak-rec-open", ["--id", "w1"],
                            tick_hook=take_sample,
                        )
                        ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0, tick_hook=take_sample)
                        dock_rec_open = cs.wait_for_dock_bundles(
                            args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "soak-rec-open",
                            lambda d: cs.bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
                        )
                        ctrl.run_fixture_and_pump(
                            args.fixture_ctl, FIXTURE_A_APP, "close-window", directory, "soak-rec-close", ["--id", "w1"],
                            tick_hook=take_sample,
                        )
                        ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="hide", timeout=6.0, tick_hook=take_sample)
                        ctrl.pump(
                            duration_s=max(1.5, (args.hide_debounce_ms / 1000.0) + 1.0),
                            stop_when=lambda: debouncer.is_hidden(FIXTURE_A_BUNDLE),
                            tick_hook=take_sample,
                        )
                        dock_rec_col = cs.wait_for_dock_bundles(
                            args.tile_inspector, [FIXTURE_A_BUNDLE], directory, "soak-rec-col",
                            lambda d: not cs.bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
                        )
                        base.require(cs.bundle_slot_present(dock_rec_open, FIXTURE_A_BUNDLE)
                                     and not cs.bundle_slot_present(dock_rec_col, FIXTURE_A_BUNDLE),
                                     "Post-recovery Dock control failed to show/collapse")
                        soak_data["postRecoveryVerified"] = True
                        soak_data["sigkillInjection"] = {
                            "elapsedSec": round(elapsed, 2),
                            "killedPid": old_obs_pid,
                            "newPid": observer.pid,
                            "wallRecoveryMs": wall_rec_ms,
                        }
                        evidence["stage"] = "soak-running"

                    if elapsed >= soak_seconds:
                        break

                    if now >= next_round_at and (soak_seconds - elapsed) >= 6.0:
                        round_idx += 1
                        next_round_at = now + 10.0
                        r_info = {"round": round_idx, "elapsedSec": round(elapsed, 2)}
                        kind = (round_idx - 1) % 3
                        if kind == 0:
                            # Round A: open -> minimize -> unminimize -> close (collapse) -> open (0ms restore)
                            r_info["kind"] = "open-min-close-restore"
                            ensure_fixture_started(f"r{round_idx}")
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "open-window", directory, f"soak-r{round_idx}-open", ["--id", "w1"],
                                tick_hook=take_sample,
                            )
                            ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0, tick_hook=take_sample)
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "minimize-window", directory, f"soak-r{round_idx}-min", ["--id", "w1"],
                                tick_hook=take_sample,
                            )
                            ctrl.pump(duration_s=0.3, tick_hook=take_sample)
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "close-window", directory, f"soak-r{round_idx}-close", ["--id", "w1"],
                                tick_hook=take_sample,
                            )
                            ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="hide", timeout=6.0, tick_hook=take_sample)
                            ctrl.pump(
                                duration_s=max(1.5, (args.hide_debounce_ms / 1000.0) + 1.0),
                                stop_when=lambda: debouncer.is_hidden(FIXTURE_A_BUNDLE),
                                tick_hook=take_sample,
                            )
                            r_info["collapsed"] = debouncer.is_hidden(FIXTURE_A_BUNDLE)
                        elif kind == 1:
                            # Round B: open -> Cmd+H (unknown, 0 false hide) -> unhide -> 4x60ms rapid debounce -> close
                            r_info["kind"] = "cmd-h-and-rapid-debounce"
                            ensure_fixture_started(f"r{round_idx}")
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "open-window", directory, f"soak-r{round_idx}-open", ["--id", "w1"],
                                tick_hook=take_sample,
                            )
                            ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0, tick_hook=take_sample)
                            h0 = (client.call({"cmd": "status"}).get("data") or {}).get("hideOps", 0)
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "hide-app", directory, f"soak-r{round_idx}-hide",
                                tick_hook=take_sample,
                            )
                            ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="unknown", timeout=6.0, tick_hook=take_sample)
                            ctrl.pump(duration_s=0.35, tick_hook=take_sample)
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "unhide-app", directory, f"soak-r{round_idx}-unhide",
                                tick_hook=take_sample,
                            )
                            ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0, tick_hook=take_sample)
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "rapid-cycle", directory, f"soak-r{round_idx}-rapid",
                                ["--count", "4", "--interval-ms", "60", "--id", "w1"], tick_hook=take_sample,
                            )
                            ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=4.0, tick_hook=take_sample)
                            h1 = (client.call({"cmd": "status"}).get("data") or {}).get("hideOps", 0)
                            base.require(h1 == h0, f"Soak round {round_idx} Cmd+H/rapid leaked hideOps ({h0}->{h1})")
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "close-window", directory, f"soak-r{round_idx}-close", ["--id", "w1"],
                                tick_hook=take_sample,
                            )
                            ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="hide", timeout=6.0, tick_hook=take_sample)
                            ctrl.pump(
                                duration_s=max(1.5, (args.hide_debounce_ms / 1000.0) + 1.0),
                                stop_when=lambda: debouncer.is_hidden(FIXTURE_A_BUNDLE),
                                tick_hook=take_sample,
                            )
                            r_info["hideOpsDeltaDuringEdge"] = h1 - h0
                            r_info["collapsed"] = debouncer.is_hidden(FIXTURE_A_BUNDLE)
                        else:
                            # Round C: hidden-state quit -> dead-slot drop -> relaunch -> open -> close
                            r_info["kind"] = "hidden-quit-and-relaunch"
                            if not fixture_running:
                                ensure_fixture_started(f"r{round_idx}-pre")
                                ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="hide", timeout=6.0, tick_hook=take_sample)
                                ctrl.pump(duration_s=max(1.5, (args.hide_debounce_ms / 1000.0) + 1.0), stop_when=lambda: debouncer.is_hidden(FIXTURE_A_BUNDLE), tick_hook=take_sample)
                            d0 = (client.call({"cmd": "status"}).get("data") or {}).get("dropOps", 0)
                            q_res = cs.run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "quit", directory, f"soak-r{round_idx}-quit")
                            fixture_running = False
                            if q_res.get("pid"):
                                wait_pid_exit(q_res["pid"], timeout=4.0)
                            time.sleep(0.15)
                            st_q = client.call({"cmd": "status"})
                            d1 = (st_q.get("data") or {}).get("dropOps", 0)
                            debouncer.forget(FIXTURE_A_BUNDLE)
                            ctrl.pump(duration_s=0.2, tick_hook=take_sample)
                            ensure_fixture_started(f"r{round_idx}-re")
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "open-window", directory, f"soak-r{round_idx}-open", ["--id", "w1"],
                                tick_hook=take_sample,
                            )
                            ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0, tick_hook=take_sample)
                            ctrl.run_fixture_and_pump(
                                args.fixture_ctl, FIXTURE_A_APP, "close-window", directory, f"soak-r{round_idx}-close", ["--id", "w1"],
                                tick_hook=take_sample,
                            )
                            ctrl.wait_for_observer(FIXTURE_A_BUNDLE, expected_decision="hide", timeout=6.0, tick_hook=take_sample)
                            ctrl.pump(
                                duration_s=max(1.5, (args.hide_debounce_ms / 1000.0) + 1.0),
                                stop_when=lambda: debouncer.is_hidden(FIXTURE_A_BUNDLE),
                                tick_hook=take_sample,
                            )
                            r_info["dropOpsDelta"] = d1 - d0
                            r_info["collapsed"] = debouncer.is_hidden(FIXTURE_A_BUNDLE)
                        soak_data["rounds"].append(r_info)
                    else:
                        ctrl.pump(duration_s=min(0.25, max(0.05, soak_seconds - elapsed)), tick_hook=take_sample)

                take_sample(force=True)
                soak_data["durationSec"] = round(time.monotonic() - soak_start, 2)
                soak_data["observerRestartEvents"] = list(observer.restart_events)
                evidence["controllerStats"] = ctrl.stats()
                evidence["stage"] = "soak-unload"
                evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
            except BaseException:
                if "supervision" not in evidence:
                    evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
                raise
            finally:
                proc.close()

        base.require(cache_info.get("runtimeCacheRemoved") is True, "Short runtime cache was not removed")
        wstate = evidence["worker"]
        base.require(not evidence["supervision"]["failure"]
                     and evidence["supervision"]["workerExitCode"] == 0
                     and wstate.get("completed") is True,
                     f"Soak worker did not complete cleanly: {wstate.get('failure') or evidence['supervision']}")
        evidence["summaryMetrics"] = verify_soak_metrics(
            soak_data, dock_pid, soak_seconds,
            wstate.get("uninstallResult"), wstate.get("postUnloadRPC"), wstate.get("sessionDetached"),
            dzs_mod.verify_post_unload_rpc,
        )
    finally:
        if observer is not None:
            observer.stop()
        if fixture_running:
            try:
                evidence["fixtureQuit"] = cs.run_fixture_cmd(
                    args.fixture_ctl, FIXTURE_A_APP, "quit", directory, "soak-final-quit"
                )
            except Exception as err:
                evidence["fixtureQuitError"] = f"{type(err).__name__}: {err}"
