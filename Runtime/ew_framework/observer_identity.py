"""Kernel identity for the fixed MacFoundry App, component and LaunchAgent (MPL-2.0)."""
import ctypes
from functools import lru_cache
import os
import re
import socket
import struct
import subprocess
import sys

WATCH_LABEL = 'com.macfoundry.dock-watch'


class IdentityError(RuntimeError):
    pass


class _BSDInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in (
        'flags', 'status', 'xstatus', 'pid', 'ppid', 'uid', 'gid', 'ruid', 'rgid', 'svuid', 'svgid', 'reserved',
    )] + [('comm', ctypes.c_char * 16), ('name', ctypes.c_char * 32)] + [
        (name, ctypes.c_uint32) for name in ('nfiles', 'pgid', 'jobc', 'tdev', 'tpgid')
    ] + [('nice', ctypes.c_int32), ('start_sec', ctypes.c_uint64), ('start_usec', ctypes.c_uint64)]


@lru_cache(maxsize=1)
def _libproc():
    lib = ctypes.CDLL('/usr/lib/libproc.dylib')
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    return lib


def process_identity(pid):
    if sys.platform != 'darwin':
        raise IdentityError('App-owned observation requires the native macOS identity API')
    if type(pid) is not int or pid <= 0:
        raise IdentityError('Invalid process identity')
    info, path = _BSDInfo(), ctypes.create_string_buffer(4096)
    lib = _libproc()
    if lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)) != ctypes.sizeof(info):
        raise IdentityError(f'Process {pid} no longer has an observable start identity')
    if info.pid != pid or lib.proc_pidpath(pid, path, len(path)) <= 0:
        raise IdentityError(f'Process {pid} executable identity is unavailable')
    return {'pid': pid, 'ppid': int(info.ppid), 'uid': int(info.uid),
            'startTime': f'{info.start_sec}.{info.start_usec:06d}', 'executable': os.fsdecode(path.value)}


def same_identity(left, right):
    return isinstance(left, dict) and isinstance(right, dict) and all(
        left.get(key) == right.get(key) for key in ('pid', 'uid', 'startTime', 'executable')
    )


def require_live(record):
    if not isinstance(record, dict) or not same_identity(record, process_identity(record.get('pid'))):
        raise IdentityError('Registered process PID/UID/path/start is no longer current')
    return record


def peer_pid_uid(conn):
    if sys.platform == 'darwin':
        # sys/un.h: SOL_LOCAL=0, LOCAL_PEERPID=2. No PID is accepted from JSON.
        pid = struct.unpack('=i', conn.getsockopt(0, 2, struct.calcsize('=i')))[0]
        if hasattr(conn, 'getpeereid'):
            uid, _ = conn.getpeereid()
        else:
            uid_value, gid_value = ctypes.c_uint(), ctypes.c_uint()
            libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
            libc.getpeereid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
            if libc.getpeereid(conn.fileno(), ctypes.byref(uid_value), ctypes.byref(gid_value)) != 0:
                raise IdentityError('Cannot read UNIX peer credentials')
            uid = uid_value.value
        return pid, uid
    if hasattr(socket, 'SO_PEERCRED'):
        pid, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
        return pid, uid
    raise IdentityError('Kernel UNIX peer identity is unavailable')


def peer_identity(conn):
    pid, uid = peer_pid_uid(conn)
    actual = process_identity(pid)
    if actual['uid'] != uid or uid != os.geteuid():
        raise IdentityError('UNIX peer UID does not match its real process or this user')
    return actual


def watch_identity():
    result = subprocess.run(['/bin/launchctl', 'print', f'gui/{os.geteuid()}/{WATCH_LABEL}'],
                            capture_output=True, text=True, timeout=2)
    match = re.search(r'^\s*pid = (\d+)\s*$', result.stdout, re.M)
    if result.returncode or not match:
        return None
    record = process_identity(int(match.group(1)))
    if record['uid'] != os.geteuid():
        raise IdentityError('Registered own watch belongs to a different UID')
    return record
