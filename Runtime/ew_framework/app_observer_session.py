"""App-owned fixed observer session; explicit enable or approved recovery only (MPL-2.0).

No AX calls occur in Python. Startup uses an inherited anonymous pipe;
public IPC cannot start code.
"""
from contextlib import contextmanager
import fcntl
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import select
import signal
import socket
import stat
import subprocess
import sys
import threading
import time

from .admission import AdmissionStore
from .ipc import MAX_UNIX_SOCK_BYTES, atomic_write_json, read_json_file
from .launchagent import NATIVE_STATUS_MAX_AGE_MS, window_stream_ready
from .observer_identity import IdentityError, peer_identity, process_identity, require_live, same_identity, watch_identity

RUNTIME = Path.home() / '.local/share/MacFoundry/runtime'
STATE = Path.home() / '.config/MacFoundry'
MAIN_EXE = Path('/Applications/MacFoundry.app/Contents/MacOS/MacFoundry')
MAIN_ID = 'com.macfoundry.Manager'
READER = RUNTIME / 'build/dock-space-observer/MacFoundry Observer.app/Contents/MacOS/space-observer'
PRIVATE = STATE / 'app-observer'
ENDPOINT = PRIVATE / 'stream.sock'
REGISTRY = PRIVATE / 'session.json'
LIMIT = 65536
TIMEOUT = 6.0


class SessionError(RuntimeError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


def _private():
    PRIVATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = PRIVATE.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise SessionError('App observer directory is not private and owned')
    if len(os.fsencode(ENDPOINT)) > MAX_UNIX_SOCK_BYTES:
        raise SessionError('Private App observer socket exceeds the Darwin path limit')


@contextmanager
def _lock(name, timeout=TIMEOUT):
    _private()
    fd = os.open(PRIVATE / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(fd).st_uid != os.geteuid():
            raise SessionError('Session lock has a different owner')
        os.fchmod(fd, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SessionError('App observer session operation is still in progress')
                threading.Event().wait(0.03)
        yield
    finally:
        os.close(fd)


def _parent_app_for_cli(pid):
    cli = process_identity(pid)
    owner = process_identity(cli['ppid'])
    if cli['uid'] != os.geteuid() or owner['uid'] != os.geteuid() or owner['executable'] != str(MAIN_EXE):
        raise SessionError('An existing signed MacFoundry App must issue explicit enable')
    return owner


def _owner_for_cli(pid):
    owner = _parent_app_for_cli(pid)
    result = subprocess.run([str(RUNTIME / 'build/ew-preflight'), MAIN_ID],
                            capture_output=True, text=True, timeout=3)
    try:
        host = json.loads(result.stdout)['host']
    except (ValueError, KeyError, TypeError) as exc:
        raise SessionError('Cannot verify the real App parent signature') from exc
    expected_start = f"{host.get('startSeconds')}.{int(host.get('startMicroseconds', -1)):06d}"
    if (result.returncode or host.get('identityVerified') is not True or
            host.get('identityStableDuringObservation') is not True or host.get('pid') != owner['pid'] or
            host.get('uid') != owner['uid'] or host.get('executablePath') != str(MAIN_EXE) or
            expected_start != owner['startTime'] or host.get('signingIdentifier') != MAIN_ID or not host.get('cdhash')):
        raise SessionError('Actual CLI parent is not the installed signed MacFoundry App')
    require_live(owner)
    owner = dict(owner, signingIdentifier=MAIN_ID, cdhash=host['cdhash'])
    return owner


def _native_header(line, child):
    try:
        value = json.loads(line)
    except (ValueError, TypeError) as exc:
        raise SessionError('Observer component startup is not JSON') from exc
    if (not isinstance(value, dict) or value.get('type') != 'observer_status' or
            value.get('pid') != child['pid'] or value.get('backend') != 'accessibility' or value.get('axTrusted') is not True):
        raise SessionError('The actual App-child reader is not AX-ready', {'nativeStartup': value})
    return value


def _record(line):
    value = json.loads(line)
    if (not isinstance(value, dict) or not isinstance(value.get('bundle'), str) or
            not 0 < len(value['bundle']) <= 512 or value.get('decision') not in ('hide', 'show', 'unknown') or
            type(value.get('epoch')) is not int):
        raise SessionError('Invalid native window record')
    return value

def valid_window_census(value):
    return (isinstance(value, dict) and isinstance(value.get('bundle'), str) and bool(value['bundle']) and
            type(value.get('epoch')) is int and value.get('decision') in ('hide', 'show') and
            type(value.get('effective')) in (int, bool) and value['effective'] in (0, 1) and
            value.get('reason') != 'no_running_instance')


def _pipe_first(stream, timeout):
    pending = bytearray()
    deadline = time.monotonic() + timeout
    while b'\n' not in pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
            raise SessionError('Private component handshake timed out')
        chunk = os.read(stream.fileno(), 4096)
        if not chunk:
            raise SessionError('Private component exited before its handshake')
        pending.extend(chunk)
        if len(pending) > LIMIT:
            raise SessionError('Private component handshake exceeds its bound')
    line, _, rest = pending.partition(b'\n')
    return bytes(line), bytes(rest)


def _admitted():
    from .launchagent import ServiceConfig
    config = ServiceConfig(repo_root=RUNTIME).resolved()
    store = AdmissionStore(config.store_path)
    return (store.status().get('env_opt_in') is True and
            store.evaluate(config.module_id, config.target_bundle_id, module_path=config.module_path).allowed and
            store.evaluate(config.dylib_module_id, config.target_bundle_id, module_path=config.dylib_path).allowed)


def _line(stream):
    line = stream.readline(LIMIT + 1)
    if not line or len(line) > LIMIT or not line.endswith(b'\n'):
        raise SessionError('Session message missing, incomplete, or oversized')
    return line


def _send(conn, value):
    raw = json.dumps(value, separators=(',', ':')).encode() + b'\n'
    if len(raw) > LIMIT:
        raise SessionError('Session message exceeds its bound')
    conn.sendall(raw)


def _validate(meta, ready=True):
    if not isinstance(meta, dict) or meta.get('schemaVersion') != 1:
        raise SessionError('Missing or malformed App observer registration')
    for name in ('owner', 'broker'):
        record = meta.get(name)
        require_live(record)
        if record['uid'] != os.geteuid():
            raise SessionError('App session UID mismatch')
    if meta['owner']['executable'] != str(MAIN_EXE) or meta['owner'].get('signingIdentifier') != MAIN_ID:
        raise SessionError('Registered owner is not the fixed MacFoundry App')
    if ready:
        if meta.get('ready') is not True:
            raise SessionError('App observer is not ready', {'session': meta})
        reader = require_live(meta.get('reader'))
        if (reader['uid'] != os.geteuid() or reader['executable'] != str(READER) or
                reader['ppid'] != meta['broker']['pid'] or
                hashlib.sha256(READER.read_bytes()).hexdigest() != meta.get('readerSha256')):
            raise SessionError('Registered reader identity no longer matches the fixed component')
        _native_header(json.dumps(meta.get('native')), reader)
    return meta


def _registration(ready=True):
    _private()
    info = REGISTRY.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise SessionError('App session registration is not a private regular file')
    return _validate(read_json_file(REGISTRY), ready)


def ready_session_token():
    try:
        meta = _registration(ready=True)
    except Exception:
        return None
    broker = meta.get('broker') if isinstance(meta, dict) else None
    if not isinstance(broker, dict):
        return None
    pid = broker.get('pid')
    start_time = broker.get('startTime')
    if pid is None or not start_time:
        return None
    return (pid, start_time, meta.get('generation'))


def _connect(meta, op):
    info = ENDPOINT.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise SessionError('App session endpoint is not private')
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(2)
        conn.connect(str(ENDPOINT))
        if not same_identity(peer_identity(conn), meta['broker']):
            raise SessionError('Kernel peer does not match registered broker PID/UID/path/start')
        _send(conn, {'op': op})
        return conn
    except BaseException:
        conn.close()
        raise


class AppSessionManager:
    def __init__(self, config):
        self.config = config

    def _paths(self):
        if (self.config.repo_root.resolve() != RUNTIME.resolve() or self.config.state_dir.resolve() != STATE.resolve() or
                self.config.space_observer_path.resolve() != READER.resolve() or
                self.config.label != 'com.macfoundry.dock-watch' or self.config.target_bundle_id != 'com.apple.dock' or
                Path(__file__).resolve() != RUNTIME / 'Runtime/ew_framework/app_observer_session.py'):
            raise SessionError('App observation is limited to this installed product and fixed component')

    def ensure(self):
        self._paths()
        with _lock('control.lock'):
            try:
                return _registration()
            except (OSError, ValueError, IdentityError, SessionError):
                pass
            owner = _parent_app_for_cli(os.getpid())
            # A live unready broker is never duplicated.
            try:
                old = _registration(ready=False)
            except (OSError, ValueError, IdentityError, SessionError):
                old = None
            if old:
                raise SessionError('Existing App session is not ready; normal disable must stop it first', {'session': old})
            read_fd, write_fd = os.pipe()
            error_fd = os.open(PRIVATE / 'broker.stderr', os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            child = None
            try:
                child = subprocess.Popen([sys.executable, '-m', 'ew_framework.app_observer_session', '--bootstrap-fd', str(read_fd)],
                                         pass_fds=(read_fd,), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=error_fd, bufsize=0)
                os.close(read_fd); read_fd = None
                os.write(write_fd, b'{"op":"bootstrap"}\n');os.close(write_fd);write_fd = None
                line, _ = _pipe_first(child.stdout, TIMEOUT)
                result = json.loads(line)
                if result.get('ok') is not True:
                    raise SessionError(result.get('error', 'App component did not become ready'), result.get('details'))
                meta = _registration()
                if (meta['broker']['pid'] != child.pid or not same_identity(meta['owner'], owner)):
                    raise SessionError('Startup registration does not match this real App-child launch')
                child.stdout.close()
                return meta
            except BaseException:
                if child is not None and child.poll() is None:
                    child.terminate()
                    child.wait(timeout=4)
                raise
            finally:
                for fd in (read_fd, write_fd, error_fd):
                    if fd is not None:os.close(fd)

    def stop(self, timeout=4):
        # The existing admission Gate 1 also stops the App-owned session for ordinary CLI disable.
        try:
            meta = _registration(ready=False)
        except FileNotFoundError:
            return {'stopped': True}
        except (IdentityError, SessionError, ValueError) as exc:
            return {'stopped': False, 'error': str(exc)}
        try:
            owner = _parent_app_for_cli(os.getpid())
        except (IdentityError, SessionError):
            owner = None
        if owner:
            conn = _connect(meta, 'stop')
            try:
                with conn.makefile('rb') as stream:reply = json.loads(_line(stream))
                if reply.get('ok') is not True:raise SessionError('App session refused normal stop')
            finally:conn.close()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:require_live(meta['broker'])
            except IdentityError:return {'stopped': True}
            threading.Event().wait(0.04)
        return {'stopped': False, 'error': 'App session has not stopped normally', 'broker': meta['broker']}

    def wait_ready(self, manager, timeout):
        deadline = time.monotonic() + timeout
        while True:
            meta = _registration()
            status = manager.status();daemon = status.get('daemon') or {};observer = daemon.get('observer') or {}
            current_watch = daemon.get('watchIdentity')
            launchctl = status.get('launchctl') or {}
            age = daemon.get('nativeStatusAgeMs')
            if (window_stream_ready(daemon, current_watch) and
                    launchctl.get('loaded') and launchctl.get('pid') == current_watch['pid'] and
                    observer.get('pid') == meta['reader']['pid'] and observer.get('startTime') == meta['reader']['startTime'] and
                    observer.get('ownerAppPid') == meta['owner']['pid'] and observer.get('ownerAppStart') == meta['owner']['startTime'] and
                    observer.get('brokerPid') == meta['broker']['pid'] and observer.get('brokerStart') == meta['broker']['startTime'] and
                    observer.get('sourceGeneration') == meta['generation']):
                return status
            if time.monotonic() >= deadline:
                raise SessionError('Watch did not confirm the real managed reader/native readiness', {
                    'observer': observer, 'watchIdentity': current_watch,
                    'writerIdentity': daemon.get('writerIdentity'), 'nativeStatusAgeMs': age})
            threading.Event().wait(0.1)


class AppObserverConnection:
    launch_method = 'main_app_session'
    observer_returncode = None

    def __init__(self, command):
        if Path(command[0]).resolve() != READER.resolve() or (command[1:] and (len(command) != 3 or command[1] != '--bundle')):
            raise SessionError('Only the fixed product observer and its existing bundle filter are supported')
        self._filter = command[2] if len(command) == 3 else None
        self._closed = threading.Event();self.returncode = None;self.stderr = None
        self._close_lock = threading.Lock();self._wire = None
        meta = _registration()
        self._socket = _connect(meta, 'subscribe')
        try:
            self._wire = self._socket.makefile('rb')
            hello = json.loads(_line(self._wire))
            if hello.get('ok') is not True:raise SessionError(hello.get('error', 'App stream unavailable'))
            self.session = _validate(hello.get('session'))
            if not same_identity(peer_identity(self._socket), self.session['broker']):
                raise SessionError('Stream peer changed identity')
            self.pid = self.session['reader']['pid'];self.start_time = self.session['reader']['startTime']
            self.generation = self.session['generation']
            self.owner_app = self.session['owner'];self.broker = self.session['broker']
            self.stdout = self._records()
            self._socket.settimeout(None)
        except BaseException:
            self.close()
            raise

    def _records(self):
        try:
            while not self._closed.is_set():
                line = _line(self._wire)
                value = json.loads(line)
                if value.get('type') == 'observer_status':
                    _native_header(line, self.session['reader'])
                elif self._filter and value.get('bundle') != self._filter:
                    continue
                else:
                    value = _record(line)
                    if value.get('sourceGeneration') != self.generation:
                        raise SessionError('Window census belongs to a different reader generation')
                yield line.decode('utf-8')
        finally:
            self._closed.set()

    def poll(self):
        return 0 if self._closed.is_set() else None

    def wait(self, timeout=None):
        if not self._closed.wait(timeout):raise subprocess.TimeoutExpired('App observer subscription', timeout)
        return 0

    def close(self):
        with self._close_lock:
            self._closed.set()
            try:self._socket.shutdown(socket.SHUT_RDWR)
            except OSError:pass
            self._socket.close()
            if self._wire is not None:
                self._wire.close()
                self._wire = None

    terminate = close
    kill = close


class _Broker:
    def __init__(self, owner):
        self.owner = owner;self.identity = process_identity(os.getpid())
        self.stop = threading.Event();self.lock = threading.RLock();self.reader = None;self.reader_identity = None
        self.reader_stop_lock = threading.RLock()
        self.native = None;self.error = None;self.cache = {};self.epoch = None;self.generation = 0
        self.subscriber = None;self.listener = None;self.worker = None;self.reader_worker = None
        self.first = threading.Event();self.handlers = threading.BoundedSemaphore(4)
        self.reader_sha256 = hashlib.sha256(READER.read_bytes()).hexdigest()

    def meta(self):
        return {'schemaVersion': 1, 'ready': self.native is not None, 'owner': self.owner, 'broker': self.identity,
                'reader': self.reader_identity, 'readerSha256': self.reader_sha256,
                'native': self.native, 'generation': self.generation, 'error': self.error}

    def persist(self):
        atomic_write_json(REGISTRY, self.meta())

    def disconnect(self):
        with self.lock:
            if self.subscriber:
                conn, work = self.subscriber;self.subscriber = None
                try:conn.shutdown(socket.SHUT_RDWR)
                except OSError:pass
                conn.close()
                try:work.put_nowait(None)
                except queue.Full:pass

    def stop_reader(self):
        with self.reader_stop_lock:
            child, identity = self.reader, self.reader_identity
            if child is None:return
            if child.poll() is None:
                if identity:
                    if identity['uid'] != os.geteuid() or identity['executable'] != str(READER):
                        raise SessionError('Created child changed executable; no signal sent')
                    try:require_live(identity)
                    except IdentityError:
                        if child.poll() is None:raise
                if child.poll() is None:
                    child.terminate()
                    try:child.wait(timeout=2.5)
                    except subprocess.TimeoutExpired:
                        if identity:require_live(identity)
                        child.kill();child.wait(timeout=2)
            for stream in (child.stdout, child.stderr):
                if stream is not None:stream.close()
            self.reader = None

    def produce(self):
        failures = 0
        while not self.stop.is_set():
            try:
                if not _admitted():
                    self.stop.set()
                    raise SessionError('Explicit observer admission is no longer enabled')
                subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(READER.parents[2])],
                               check=True, capture_output=True, timeout=3)
                error_fd = os.open(PRIVATE / 'reader.stderr', os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
                try:
                    child = subprocess.Popen([str(READER)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                             stderr=error_fd, bufsize=0)
                finally:
                    os.close(error_fd)
                self.reader = child;self.reader_identity = process_identity(child.pid)
                if (self.reader_identity['ppid'] != os.getpid() or self.reader_identity['uid'] != os.geteuid() or
                        self.reader_identity['executable'] != str(READER)):
                    raise SessionError('Created reader identity does not match this broker child')
                line, rest = _pipe_first(child.stdout, 3)
                header = _native_header(line, self.reader_identity)
                with self.lock:
                    self.native=header;self.error=None;self.cache.clear();self.epoch=None;self.generation+=1;self.persist()
                self.first.set();failures=0;pending=bytearray(rest)
                while not self.stop.is_set():
                    while b'\n' in pending:
                        raw, _, tail=pending.partition(b'\n');pending=bytearray(tail)
                        if len(raw)>LIMIT:raise SessionError('Native record exceeds its bound')
                        record=_record(raw)
                        record['sourceGeneration'] = self.generation
                        record['observedAtUTC'] = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
                        with self.lock:
                            if self.epoch != record['epoch']:self.cache.clear();self.epoch=record['epoch']
                            if len(self.cache)>=4096 and record['bundle'] not in self.cache:raise SessionError('Native roster exceeds its bound')
                            self.cache[record['bundle']]=record
                            if self.subscriber:
                                try:self.subscriber[1].put_nowait(record)
                                except queue.Full:self.disconnect()
                    data=child.stdout.read(4096)
                    if not data:break
                    pending.extend(data)
                    if len(pending)>LIMIT:raise SessionError('Native record line exceeds its bound')
                if not self.stop.is_set():raise SessionError('Actual reader exited; restarting its App-owned component')
            except Exception as exc:
                with self.lock:
                    self.native=None;self.error=str(exc);self.cache.clear();self.disconnect();self.persist()
                self.first.set()
                if isinstance(exc, SessionError) and exc.details.get('nativeStartup') is not None:
                    self.stop.set()
            finally:
                try:self.stop_reader()
                except Exception as exc:self.error=str(exc);self.stop.set()
            if not self.stop.is_set():
                failures+=1;self.stop.wait(min(2.0,0.2*(2**min(failures,4))))

    def writer(self, conn, work):
        try:
            while not self.stop.is_set():
                try:value=work.get(timeout=0.2)
                except queue.Empty:
                    if select.select([conn],[],[],0)[0] and not conn.recv(1,socket.MSG_PEEK):break
                    continue
                if value is None:break
                _send(conn,value)
        except (OSError,SessionError):pass
        finally:
            conn.close()
            with self.lock:
                if self.subscriber and self.subscriber[0] is conn:self.subscriber=None

    def handle(self, conn):
        retained=False
        try:
            conn.settimeout(1.5);peer=peer_identity(conn)
            with conn.makefile('rb') as stream:req=json.loads(_line(stream))
            if not isinstance(req,dict) or set(req)!={'op'}:raise SessionError('Only fixed session operations are allowed')
            op=req['op']
            if op=='subscribe':
                registered=watch_identity()
                if registered is None or not same_identity(peer,registered):raise SessionError('Subscriber is not the real registered own watch PID/UID/path/start')
                with self.lock:
                    if self.native is None:raise SessionError('Actual reader is not ready',{'error':self.error})
                    self.disconnect();work=queue.Queue(maxsize=8192)
                    work.put({'ok':True,'session':self.meta()});work.put(self.native)
                    for value in self.cache.values():work.put(value)
                    self.subscriber=(conn,work);retained=True
                threading.Thread(target=self.writer,args=(conn,work),daemon=True).start()
            elif op in ('status','stop'):
                _owner_for_cli(peer['pid'])
                _send(conn,{'ok':True,'session':self.meta()})
                if op=='stop':self.stop.set()
            else:raise SessionError('Unsupported session operation')
        except Exception as exc:
            try:_send(conn,{'ok':False,'error':str(exc)})
            except (OSError,SessionError):pass
        finally:
            if not retained:conn.close()
            self.handlers.release()

    def accept(self):
        while not self.stop.is_set():
            try:conn,_=self.listener.accept()
            except socket.timeout:continue
            except OSError:break
            if not self.handlers.acquire(blocking=False):conn.close();continue
            threading.Thread(target=self.handle,args=(conn,),daemon=True).start()

    def run(self, ready):
        with _lock('session.lock',timeout=0):
            self.listener=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            if ENDPOINT.exists():ENDPOINT.unlink()
            self.listener.bind(str(ENDPOINT));os.chmod(ENDPOINT,0o600);self.listener.listen(4);self.listener.settimeout(0.2)
            self.worker=threading.Thread(target=self.accept,daemon=True);self.worker.start()
            self.reader_worker=threading.Thread(target=self.produce,daemon=True);self.reader_worker.start()
            try:
                if not self.first.wait(TIMEOUT-1):raise SessionError('Fixed component did not produce a bounded startup result')
                with self.lock:
                    if self.native is None:raise SessionError('Actual reader is not ready',{'error':self.error})
                    ready({'ok':True,'session':self.meta()})
                while not self.stop.wait(1.0):
                    try:require_live(self.owner)
                    except IdentityError:self.stop.set();break
                    if AdmissionStore(STATE/'admission.json').status().get('env_opt_in') is not True:self.stop.set();break
            finally:
                self.stop.set();self.disconnect();self.stop_reader()
                self.listener.close();self.worker.join(timeout=1);self.reader_worker.join(timeout=3)
                try:
                    old=read_json_file(REGISTRY)
                    if old and same_identity(old.get('broker'),self.identity):REGISTRY.unlink()
                except FileNotFoundError:pass
                if ENDPOINT.exists():ENDPOINT.unlink()


def _require_install():
    if os.geteuid()==0 or Path(__file__).resolve()!=RUNTIME/'Runtime/ew_framework/app_observer_session.py':
        raise SessionError('Only the installed ordinary-user product may host observation')


def _ensure_approved():
    from .launchagent import ServiceConfig
    _require_install()
    owner = _owner_for_cli(os.getpid())
    if not _admitted():
        raise SessionError('Existing environment and module approvals are required')
    meta = AppSessionManager(ServiceConfig(repo_root=RUNTIME).resolved()).ensure()
    if not same_identity(meta['owner'], owner) or meta['owner'].get('cdhash') != owner['cdhash']:
        raise SessionError('Ready observer does not belong to this signed Manager')
    return {'ok': True, 'ownerPid': owner['pid'], 'brokerPid': meta['broker']['pid'],
            'readerPid': meta['reader']['pid']}


def _serve(fd):
    _require_install()
    parent=process_identity(os.getppid());owner=_owner_for_cli(parent['pid'])
    if not stat.S_ISFIFO(os.fstat(fd).st_mode):raise SessionError('Startup requires the inherited private parent pipe')
    with os.fdopen(fd,'rb',buffering=0) as source:
        line, _ = _pipe_first(source, 2)
        if json.loads(line) != {'op':'bootstrap'}:
            raise SessionError('Missing private App-enable startup context')
    require_live(parent)
    if not _admitted():raise SessionError('Only explicit approved enable may create the App session')
    broker=_Broker(owner)
    for name in (signal.SIGTERM,signal.SIGINT):signal.signal(name,lambda *_:broker.stop.set())
    responded=False
    def ready(value):
        nonlocal responded
        print(json.dumps(value,separators=(',',':')),flush=True);responded=True;sys.stdout.close()
    try:broker.run(ready)
    except Exception as exc:
        if not responded:print(json.dumps({'ok':False,'error':str(exc),'details':getattr(exc,'details',{})}),flush=True)
        raise


if __name__=='__main__':
    if sys.argv[1:] == ['--ensure-approved']:
        try:
            result = _ensure_approved()
        except (SessionError, IdentityError, OSError, ValueError, subprocess.SubprocessError) as exc:
            result = {'ok': False, 'error': str(exc)[:512]}
        print(json.dumps(result, separators=(',', ':')), flush=True)
        raise SystemExit(0 if result['ok'] else 1)
    if len(sys.argv)!=3 or sys.argv[1]!='--bootstrap-fd':
        raise SystemExit('Internal fixed-component entry requires its inherited App-enable pipe')
    _serve(int(sys.argv[2]))
