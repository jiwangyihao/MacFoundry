#!/usr/bin/env python3
"""Deterministic controller for ZeroSlotFixture.app over its local UNIX domain socket.

Commands:
  start            Launch ZeroSlotFixture.app (0 windows, non-activating) and wait until ready
  status           Query pid, windowCount, minimizedCount, socket, and windowIds
  open-window      Create one non-activating standard window (orderBack:nil)
  minimize-window  Minimize the latest unminimized window and wait for completion
  close-windows    Close all fixture windows while keeping the process alive
  quit             Cleanly terminate ZeroSlotFixture and confirm process/socket cleanup
"""
import argparse
import errno
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_APP = REPO_ROOT / "build/zero-slot-fixture/ZeroSlotFixture.app"
DEFAULT_SOCKET = "/tmp/ew-zero-slot-fixture.sock"


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False, sort_keys=True), flush=True)


def send_command(sock_path: str, payload: str, timeout: float = 5.0) -> dict:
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


def cmd_start(args) -> int:
    app_path = Path(args.app)
    exe = app_path / "Contents/MacOS/ZeroSlotFixture"
    if not exe.is_file() or not os.access(exe, os.X_OK):
        emit({
            "ok": False,
            "command": "start",
            "error": "fixture_binary_missing",
            "appPath": str(app_path),
            "socket": args.socket,
        })
        return 2

    sock_path = args.socket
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


def cmd_status(args) -> int:
    try:
        resp = send_command(args.socket, "status", timeout=args.timeout)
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
            "socket": args.socket,
            "error": "not_running",
            "errno": getattr(exc, "errno", None),
        })
        return 1


def cmd_simple(args, name: str, payload: str) -> int:
    try:
        resp = send_command(args.socket, payload, timeout=args.timeout)
        emit(resp)
        return 0 if resp.get("ok") else 1
    except OSError as exc:
        emit({
            "ok": False,
            "command": name,
            "socket": args.socket,
            "error": "socket_unreachable",
            "detail": str(exc),
        })
        return 1


def cmd_quit(args) -> int:
    sock_path = args.socket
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

    try:
        send_command(sock_path, "quit", timeout=3.0)
    except OSError:
        pass

    deadline = time.monotonic() + args.timeout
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
                sig_deadline = time.monotonic() + 2.0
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
        "socketRemoved": socket_removed,
        "socket": sock_path,
    })
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic controller for ZeroSlotFixture.app")
    parser.add_argument("--socket", default=DEFAULT_SOCKET, help=f"UNIX socket path (default: {DEFAULT_SOCKET})")
    parser.add_argument("--app", default=str(DEFAULT_APP), help=f"Path to ZeroSlotFixture.app (default: {DEFAULT_APP})")
    parser.add_argument("--timeout", type=float, default=8.0, help="Operation timeout in seconds (default: 8.0)")

    sub = parser.add_subparsers(dest="command", required=True)
    p_start = sub.add_parser("start", help="Launch ZeroSlotFixture.app with 0 windows")
    p_start.add_argument("--title", default=None, help="Default window title prefix")
    p_start.add_argument("--reuse", action="store_true", help="Return existing status if already running")

    sub.add_parser("status", help="Inspect running fixture state")

    p_open = sub.add_parser("open-window", help="Open one non-activating standard window")
    p_open.add_argument("--title", default=None, help="Optional explicit window title")

    sub.add_parser("minimize-window", help="Minimize one open window on current desktop")
    sub.add_parser("close-windows", help="Close all windows while keeping process alive")
    sub.add_parser("quit", help="Gracefully terminate ZeroSlotFixture and remove socket")

    args = parser.parse_args()
    if args.command == "start":
        return cmd_start(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "open-window":
        payload = json.dumps({"cmd": "open-window", "title": args.title}) if args.title else "open-window"
        return cmd_simple(args, "open-window", payload)
    if args.command == "minimize-window":
        return cmd_simple(args, "minimize-window", "minimize-window")
    if args.command == "close-windows":
        return cmd_simple(args, "close-windows", "close-windows")
    if args.command == "quit":
        return cmd_quit(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
