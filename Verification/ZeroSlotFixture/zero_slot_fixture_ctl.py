#!/usr/bin/env python3
"""Deterministic controller for ZeroSlotFixture.app and ZeroSlotFixtureB.app.

Supports simultaneous control of both independent unpinned test apps via:
  --app ZeroSlotFixture   (default; socket /tmp/ew-zero-slot-fixture.sock)
  --app ZeroSlotFixtureB  (socket /tmp/ew-zero-slot-fixture-b.sock)
  --bundle-path PATH      (or full .app path via --app for backward compatibility)
  --socket PATH           (explicit socket override)

Commands:
  start              Launch fixture app (0 windows, non-activating) and wait until ready
  status             Query pid, bundleId, socket, windowCount, minimizedCount, fullscreenCount, windows
  open-window        Create one non-activating standard window [--id NAME] [--title TITLE]
  close-window       Close a specific named window --id NAME
  minimize-window    Minimize a window [--id NAME] and wait for completion
  unminimize-window  Unminimize a window [--id NAME] and wait for completion
  enter-fullscreen   Transition named window --id NAME into native fullscreen
  exit-fullscreen    Exit native fullscreen for named window --id NAME
  close-windows      Close all fixture windows while keeping the process alive
  quit               Auto-exit any fullscreen window, terminate fixture, and verify cleanup
"""
import argparse
import errno
import json
import os
from pathlib import Path
import plistlib
import signal
import socket
import stat
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[2]
KNOWN_APPS = {
    "ZeroSlotFixture": {
        "bundle_path": REPO_ROOT / "build/zero-slot-fixture/ZeroSlotFixture.app",
        "socket": "/tmp/ew-zero-slot-fixture.sock",
    },
    "ZeroSlotFixtureB": {
        "bundle_path": REPO_ROOT / "build/zero-slot-fixture/ZeroSlotFixtureB.app",
        "socket": "/tmp/ew-zero-slot-fixture-b.sock",
    },
}


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False, sort_keys=True), flush=True)


def resolve_target(args):
    if args.bundle_path:
        app_path = Path(args.bundle_path)
    elif args.app in KNOWN_APPS:
        app_path = KNOWN_APPS[args.app]["bundle_path"]
    else:
        app_path = Path(args.app)

    if args.socket:
        sock_path = args.socket
    elif args.app in KNOWN_APPS:
        sock_path = KNOWN_APPS[args.app]["socket"]
    elif app_path.name == "ZeroSlotFixtureB.app":
        sock_path = KNOWN_APPS["ZeroSlotFixtureB"]["socket"]
    else:
        sock_path = KNOWN_APPS["ZeroSlotFixture"]["socket"]
    return app_path, sock_path


def resolve_executable(app_path: Path) -> Path:
    plist_path = app_path / "Contents/Info.plist"
    if plist_path.is_file():
        try:
            with plist_path.open("rb") as f:
                info = plistlib.load(f)
            exe_name = info.get("CFBundleExecutable")
            if isinstance(exe_name, str) and exe_name:
                return app_path / "Contents/MacOS" / exe_name
        except Exception:
            pass
    return app_path / "Contents/MacOS" / app_path.stem


def send_command(sock_path: str, payload: str, timeout: float = 10.0) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_path)
        s.sendall((payload + "\n").encode("utf-8"))
        chunks = []
        while True:
            data = s.recv(4096)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError("empty response from ZeroSlotFixture")
    return json.loads(raw.splitlines()[0])


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def cmd_start(args, app_path: Path, sock_path: str) -> int:
    exe = resolve_executable(app_path)
    if not exe.is_file() or not os.access(exe, os.X_OK):
        emit({
            "ok": False,
            "command": "start",
            "error": "fixture_binary_missing",
            "appPath": str(app_path),
            "executable": str(exe),
            "socket": sock_path,
        })
        return 2

    if os.path.lexists(sock_path):
        st = os.lstat(sock_path)
        if not stat.S_ISSOCK(st.st_mode):
            emit({"ok": False, "command": "start", "error": "path_not_socket", "socket": sock_path})
            return 2
        try:
            existing = send_command(sock_path, "status", timeout=1.5)
            if args.reuse:
                existing["command"] = "start"
                existing["alreadyRunning"] = True
                existing["appPath"] = str(app_path)
                emit(existing)
                return 0
            emit({
                "ok": False,
                "command": "start",
                "error": "already_running",
                "pid": existing.get("pid"),
                "socket": sock_path,
            })
            return 1
        except OSError:
            try:
                os.unlink(sock_path)
            except FileNotFoundError:
                pass

    argv = [str(exe), "--socket", sock_path]
    if args.title:
        argv.extend(["--title", args.title])

    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )

    deadline = time.monotonic() + args.timeout
    last_err = None
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            emit({
                "ok": False,
                "command": "start",
                "error": "process_exited_early",
                "exitCode": rc,
                "socket": sock_path,
            })
            return 1
        if os.path.exists(sock_path):
            try:
                resp = send_command(sock_path, "status", timeout=2.0)
                if resp.get("ok") and resp.get("pid") == proc.pid:
                    resp["command"] = "start"
                    resp["appPath"] = str(app_path)
                    emit(resp)
                    return 0
            except OSError as exc:
                last_err = str(exc)
        time.sleep(0.05)

    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
    emit({
        "ok": False,
        "command": "start",
        "error": "startup_timeout",
        "detail": last_err,
        "socket": sock_path,
    })
    return 1


def cmd_status(args, sock_path: str) -> int:
    try:
        resp = send_command(sock_path, "status", timeout=args.timeout)
        emit(resp)
        return 0 if resp.get("ok") else 1
    except OSError as exc:
        emit({
            "ok": False,
            "command": "status",
            "running": False,
            "pid": None,
            "windowCount": 0,
            "minimizedCount": 0,
            "fullscreenCount": 0,
            "windows": [],
            "socket": sock_path,
            "error": "not_running",
            "errno": getattr(exc, "errno", None),
        })
        return 1


def cmd_json(args, sock_path: str, name: str, body: dict) -> int:
    try:
        resp = send_command(sock_path, json.dumps(body, ensure_ascii=False), timeout=args.timeout)
        emit(resp)
        return 0 if resp.get("ok") else 1
    except OSError as exc:
        emit({
            "ok": False,
            "command": name,
            "socket": sock_path,
            "error": "socket_unreachable",
            "detail": str(exc),
        })
        return 1


def cmd_quit(args, sock_path: str) -> int:
    pid = None
    try:
        st = send_command(sock_path, "status", timeout=2.0)
        pid = st.get("pid")
    except OSError as exc:
        if os.path.lexists(sock_path) and stat.S_ISSOCK(os.lstat(sock_path).st_mode):
            try:
                os.unlink(sock_path)
            except FileNotFoundError:
                pass
        emit({
            "ok": True,
            "command": "quit",
            "alreadyStopped": True,
            "pid": None,
            "exited": True,
            "socketRemoved": not os.path.lexists(sock_path),
            "socket": sock_path,
            "detail": str(exc) if getattr(exc, "errno", None) != errno.ENOENT else "no_socket",
        })
        return 0

    exited_fs_count = 0
    try:
        qresp = send_command(sock_path, "quit", timeout=max(args.timeout, 12.0))
        exited_fs_count = qresp.get("exitedFullscreenCount", 0)
    except OSError:
        pass

    deadline = time.monotonic() + max(args.timeout, 8.0)
    exited = False
    if isinstance(pid, int) and pid > 0:
        while time.monotonic() < deadline:
            if not pid_alive(pid):
                exited = True
                break
            time.sleep(0.05)
        if not exited:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                exited = True
            if not exited:
                sig_deadline = time.monotonic() + 3.0
                while time.monotonic() < sig_deadline:
                    if not pid_alive(pid):
                        exited = True
                        break
                    time.sleep(0.05)
    else:
        exited = True

    if exited and os.path.lexists(sock_path) and stat.S_ISSOCK(os.lstat(sock_path).st_mode):
        try:
            os.unlink(sock_path)
        except FileNotFoundError:
            pass

    socket_removed = not os.path.lexists(sock_path)
    ok = exited and socket_removed
    emit({
        "ok": ok,
        "command": "quit",
        "pid": pid,
        "exited": exited,
        "exitedFullscreenCount": exited_fs_count,
        "socketRemoved": socket_removed,
        "socket": sock_path,
    })
    return 0 if ok else 1


def cmd_rapid_cycle(args, sock_path: str) -> int:
    if args.count < 1 or args.interval_ms < 0:
        emit({"ok": False, "command": "rapid-cycle", "error": "invalid_parameters", "count": args.count, "intervalMs": args.interval_ms})
        return 2
    win_id = args.win_id
    try:
        initial = send_command(sock_path, "status", timeout=args.timeout)
    except OSError as exc:
        emit({"ok": False, "command": "rapid-cycle", "socket": sock_path, "error": "socket_unreachable", "detail": str(exc)})
        return 1
    if not initial.get("ok"):
        emit({"ok": False, "command": "rapid-cycle", "socket": sock_path, "error": "status_failed", "initial": initial})
        return 1

    pid = initial["pid"]
    bundle_id = initial.get("bundleId", "")
    existing_ids = {w.get("id") for w in initial.get("windows", [])}
    opened_initial = False
    if win_id not in existing_ids:
        open_init = send_command(sock_path, json.dumps({"cmd": "open-window", "id": win_id}), timeout=args.timeout)
        if not open_init.get("ok"):
            emit({"ok": False, "command": "rapid-cycle", "error": "initial_open_failed", "detail": open_init})
            return 1
        opened_initial = True

    cycles = []
    t_total = time.monotonic()
    interval_s = args.interval_ms / 1000.0
    try:
        for i in range(1, args.count + 1):
            t0 = time.monotonic()
            c_resp = send_command(sock_path, json.dumps({"cmd": "close-window", "id": win_id}), timeout=args.timeout)
            if not c_resp.get("ok") or c_resp.get("pid") != pid:
                emit({"ok": False, "command": "rapid-cycle", "cycle": i, "error": "close_failed", "response": c_resp})
                return 1
            if interval_s > 0:
                time.sleep(interval_s)
            o_resp = send_command(sock_path, json.dumps({"cmd": "open-window", "id": win_id}), timeout=args.timeout)
            if not o_resp.get("ok") or o_resp.get("pid") != pid:
                emit({"ok": False, "command": "rapid-cycle", "cycle": i, "error": "open_failed", "response": o_resp})
                return 1
            cycles.append({
                "cycle": i,
                "closedWindowNumber": c_resp.get("windowNumber"),
                "openedWindowNumber": o_resp.get("windowNumber"),
                "cycleMs": round((time.monotonic() - t0) * 1000.0, 2),
            })
            if i < args.count and interval_s > 0:
                time.sleep(interval_s)
        final_status = send_command(sock_path, "status", timeout=args.timeout)
    except OSError as exc:
        emit({"ok": False, "command": "rapid-cycle", "socket": sock_path, "error": "cycle_socket_error", "detail": str(exc), "cycles": cycles})
        return 1

    ok = bool(final_status.get("ok") and final_status.get("pid") == pid and final_status.get("windowCount", 0) >= 1)
    emit({
        "ok": ok,
        "command": "rapid-cycle",
        "pid": pid,
        "bundleId": bundle_id,
        "socket": sock_path,
        "id": win_id,
        "count": args.count,
        "intervalMs": args.interval_ms,
        "openedInitial": opened_initial,
        "totalElapsedMs": round((time.monotonic() - t_total) * 1000.0, 2),
        "cycles": cycles,
        "finalStatus": final_status,
    })
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic controller for ZeroSlotFixture / ZeroSlotFixtureB")
    parser.add_argument("--app", default="ZeroSlotFixture", help="Named app (ZeroSlotFixture|ZeroSlotFixtureB) or .app path")
    parser.add_argument("--bundle-path", default=None, help="Explicit path to .app bundle (overrides --app path)")
    parser.add_argument("--socket", default=None, help="Explicit UNIX socket path override")
    parser.add_argument("--timeout", type=float, default=10.0, help="Operation timeout in seconds (default: 10.0)")

    sub = parser.add_subparsers(dest="command", required=True)
    p_start = sub.add_parser("start", help="Launch fixture app with 0 windows")
    p_start.add_argument("--title", default=None, help="Default window title prefix")
    p_start.add_argument("--reuse", action="store_true", help="Return existing status if already running")

    sub.add_parser("status", help="Inspect running fixture state")

    p_open = sub.add_parser("open-window", help="Open one non-activating standard window")
    p_open.add_argument("--id", dest="win_id", default=None, help="Named window ID (default: w1, then w2...)")
    p_open.add_argument("--title", default=None, help="Optional explicit window title")
    p_open.add_argument("--kind", choices=("standard", "auxiliary", "offscreen", "invisible"), default="standard", help="Actual AppKit window kind for visibility edge cases")

    p_close = sub.add_parser("close-window", help="Close a single named window")
    p_close.add_argument("--id", dest="win_id", required=True, help="Window ID to close")

    p_min = sub.add_parser("minimize-window", help="Minimize one window on current desktop")
    p_min.add_argument("--id", dest="win_id", default=None, help="Optional window ID to minimize")

    p_unmin = sub.add_parser("unminimize-window", help="Unminimize one window on current desktop")
    p_unmin.add_argument("--id", dest="win_id", default=None, help="Optional window ID to unminimize")

    p_fs_in = sub.add_parser("enter-fullscreen", help="Transition a named window into native fullscreen")
    p_fs_in.add_argument("--id", dest="win_id", required=True, help="Window ID to enter fullscreen")

    p_fs_out = sub.add_parser("exit-fullscreen", help="Exit native fullscreen for a named window")
    p_fs_out.add_argument("--id", dest="win_id", required=True, help="Window ID to exit fullscreen")

    sub.add_parser("close-windows", help="Close all windows while keeping process alive")
    sub.add_parser("hide-app", help="Hide the fixture application (Cmd+H / [NSApp hide:nil])")
    sub.add_parser("unhide-app", help="Unhide the fixture application without activation")
    p_cycle = sub.add_parser("rapid-cycle", help="Rapidly oscillate close-window -> open-window in one process")
    p_cycle.add_argument("--count", type=int, default=5, help="Number of close->open cycles (default: 5)")
    p_cycle.add_argument("--interval-ms", type=int, default=80, help="Delay in ms between close and open (default: 80)")
    p_cycle.add_argument("--id", dest="win_id", default="w1", help="Window ID to cycle (default: w1)")
    sub.add_parser("quit", help="Gracefully exit fullscreen, terminate fixture, and remove socket")

    args = parser.parse_args()
    app_path, sock_path = resolve_target(args)

    if args.command == "start":
        return cmd_start(args, app_path, sock_path)
    if args.command == "status":
        return cmd_status(args, sock_path)
    if args.command == "open-window":
        body = {"cmd": "open-window"}
        if args.win_id:
            body["id"] = args.win_id
        if args.title:
            body["title"] = args.title
        if args.kind != "standard":
            body["kind"] = args.kind
        return cmd_json(args, sock_path, "open-window", body)
    if args.command == "close-window":
        return cmd_json(args, sock_path, "close-window", {"cmd": "close-window", "id": args.win_id})
    if args.command == "minimize-window":
        body = {"cmd": "minimize-window"}
        if args.win_id:
            body["id"] = args.win_id
        return cmd_json(args, sock_path, "minimize-window", body)
    if args.command == "unminimize-window":
        body = {"cmd": "unminimize-window"}
        if args.win_id:
            body["id"] = args.win_id
        return cmd_json(args, sock_path, "unminimize-window", body)
    if args.command == "enter-fullscreen":
        return cmd_json(args, sock_path, "enter-fullscreen", {"cmd": "enter-fullscreen", "id": args.win_id})
    if args.command == "exit-fullscreen":
        return cmd_json(args, sock_path, "exit-fullscreen", {"cmd": "exit-fullscreen", "id": args.win_id})
    if args.command == "close-windows":
        return cmd_json(args, sock_path, "close-windows", {"cmd": "close-windows"})
    if args.command == "hide-app":
        return cmd_json(args, sock_path, "hide-app", {"cmd": "hide-app"})
    if args.command == "unhide-app":
        return cmd_json(args, sock_path, "unhide-app", {"cmd": "unhide-app"})
    if args.command == "rapid-cycle":
        return cmd_rapid_cycle(args, sock_path)
    if args.command == "quit":
        return cmd_quit(args, sock_path)
    return 2


if __name__ == "__main__":
    sys.exit(main())
