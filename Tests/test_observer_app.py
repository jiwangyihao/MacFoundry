"""Managed App-session behavior: real private UNIX transport, isolated native-child fixtures.
No macOS App, AX target, Dock or service is started by these server tests.
"""
import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'Runtime'))
from ew_framework import app_observer_session as session
from ew_framework import observer_identity as identity
from ew_framework.daemon import ActiveSession, FridaPersistentBackend, HostIdentity, ReconcileDaemon
from ew_framework.admission import AdmissionStore
from ew_framework.launchagent import LaunchAgentManager, ServiceConfig
from ew_framework.policy import ZeroSlotPolicyStore
from ew_framework.probes import DOCK_ZERO_SLOT, ProbeSpec
from Tests.test_ewctl_and_debounce import _make_fake_handle


def record(pid, path, parent=1, start='100.000001'):
    return {'pid': pid, 'ppid': parent, 'uid': os.geteuid(), 'startTime': start, 'executable': str(path)}


class _SessionFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.private = self.base / 'private'
        self.reader_path = self.base / 'Observer.app/Contents/MacOS/space-observer'
        self.reader_path.parent.mkdir(parents=True)
        self.reader_path.write_bytes(b'fixed signed reader fixture')
        self.owner = dict(record(11000, session.MAIN_EXE), signingIdentifier=session.MAIN_ID, cdhash='a'*40)
        self.broker = record(os.getpid(), sys.executable)
        self.reader = record(90001, self.reader_path, os.getpid(), '101.000001')
        self.identities = {11000:self.owner, os.getpid():self.broker, 90001:self.reader}
        self.patchers = [
            patch.object(session, 'PRIVATE', self.private),
            patch.object(session, 'ENDPOINT', self.private/'stream.sock'),
            patch.object(session, 'REGISTRY', self.private/'session.json'),
            patch.object(session, 'READER', self.reader_path),
            patch.object(session, 'process_identity', side_effect=self.info),
            patch.object(identity, 'process_identity', side_effect=self.info),
            patch.object(session, 'watch_identity', return_value=self.broker),
            patch('ew_framework.launchagent.process_identity', side_effect=self.info),
        ]
        for item in self.patchers:item.start()
        session._private()
        self.servers=[]
        self.consumers=[]

    def tearDown(self):
        for backend,handle in self.consumers:
            backend._stop_zero_slot_observer(handle)
        for broker in self.servers:
            broker.stop.set();broker.disconnect()
            if broker.listener:broker.listener.close()
            if broker.worker:broker.worker.join(1)
        for item in reversed(self.patchers):item.stop()
        self.temp.cleanup()

    def info(self, pid):
        if pid not in self.identities:raise identity.IdentityError('process no longer current')
        return dict(self.identities[pid])

    def broker_object(self):
        broker=session._Broker(self.owner)
        broker.reader_identity=dict(self.reader)
        broker.generation=1
        broker.native={'type':'observer_status','pid':90001,'backend':'accessibility','axTrusted':True}
        broker.cache={'com.example.Own':{'bundle':'com.example.Own','decision':'hide','epoch':1,'space':1,
                     'reason':'no_current_windows','effective':0,'sourceGeneration':1,
                     'observedAtUTC':datetime.now(timezone.utc).isoformat()}}
        return broker

    def start_server(self):
        broker=self.broker_object();broker.persist()
        broker.listener=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        broker.listener.bind(str(session.ENDPOINT));os.chmod(session.ENDPOINT,0o600)
        broker.listener.listen(4);broker.listener.settimeout(0.05)
        broker.worker=threading.Thread(target=broker.accept,daemon=True);broker.worker.start()
        self.servers.append(broker)
        return broker

    def ready_status(self):
        """No final owner/status dictionary: consume real private IPC, metrics, writer and manager."""
        self.start_server()
        first=threading.Event()
        class RecordingBackend(FridaPersistentBackend):
            def _apply_observer_record(backend, value, handle, policy):
                super()._apply_observer_record(value,handle,policy)
                if handle.get('observer_census_count',0):first.set()
        cfg=ServiceConfig(repo_root=ROOT,state_dir=self.base/'state',log_dir=self.base/'logs',
                          launch_agents_dir=self.base/'agents').resolved()
        policy=ZeroSlotPolicyStore(cfg.policy_path)
        policy.update(mode='all_running',protect_defaults=True,hide_debounce_ms=0)
        store=AdmissionStore(cfg.store_path);store.env_enable(note='isolated source pipeline test')
        spec=ProbeSpec('test-census',DOCK_ZERO_SLOT,ROOT/'Modules/DockZeroSlot/DockZeroSlotProbe.js','com.apple.dock')
        handle=_make_fake_handle()
        handle['script'].exports_sync.sdk_status=lambda: {'returnCode':0,'nativePid':22559,'runtimePid':22559,
                                                        'data':{'state':'enabled','activeHooks':1,'faultCount':0}}
        backend=RecordingBackend(ROOT)
        self.consumers.append((backend,handle))
        backend._start_zero_slot_observer(self.reader_path,spec,handle,policy)
        self.assertTrue(first.wait(1),'actual subscription did not deliver its first valid census')
        host=HostIdentity('com.apple.dock',22559,os.geteuid(),'100.000001','a'*40,'/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock','com.apple.dock')
        with patch('ew_framework.daemon.process_identity',return_value=self.broker):
            daemon=ReconcileDaemon(store,spec,None,backend,policy_store=policy,status_path=cfg.status_path)
        daemon.active=ActiveSession(host,spec.module_id,DOCK_ZERO_SLOT,'a'*64,'b'*64,'2026-12-15T00:00:00Z',{},handle)
        daemon.last_host=host;daemon._write_status()
        manager=LaunchAgentManager(cfg,launchctl_fn=lambda args,timeout=10:(0,f"state = running\npid = {os.getpid()}\n",''),uid_fn=os.geteuid)
        self.pipeline=(daemon,manager,handle)
        return manager.status()


class SessionTransportTests(_SessionFixture):

    def test_real_kernel_peer_is_used_not_a_json_pid(self):
        left,right=socket.socketpair()
        try:
            pid,uid=identity.peer_pid_uid(left)
            self.assertEqual((pid,uid),(os.getpid(),os.geteuid()))
            self.assertEqual(identity.peer_identity(left)['pid'],os.getpid())
        finally:left.close();right.close()

    def test_cheap_parent_check_does_not_replace_child_signature_attestation(self):
        cli=record(22000,sys.executable,self.owner['pid'])
        self.identities[cli['pid']]=cli
        host={'pid':self.owner['pid'],'uid':os.geteuid(),'executablePath':str(session.MAIN_EXE),
              'identityVerified':True,'identityStableDuringObservation':True,
              'startSeconds':100,'startMicroseconds':1,'signingIdentifier':session.MAIN_ID,'cdhash':'a'*40}
        with patch.object(session.subprocess,'run',return_value=subprocess.CompletedProcess([],0,json.dumps({'host':host}),'')) as native:
            self.assertEqual(session._parent_app_for_cli(cli['pid'])['pid'],self.owner['pid'])
            native.assert_not_called()
            self.assertEqual(session._owner_for_cli(cli['pid'])['cdhash'],'a'*40)
            self.assertEqual(native.call_count,1)
            host['identityVerified']=False
            native.return_value=subprocess.CompletedProcess([],0,json.dumps({'host':host}),'')
            with self.assertRaises(session.SessionError):session._owner_for_cli(cli['pid'])

    def test_changed_reader_bytes_are_not_accepted_as_the_cached_signed_generation(self):
        self.start_server()
        self.reader_path.write_bytes(b'changed component bytes')
        with self.assertRaises(session.SessionError):session.AppObserverConnection([str(self.reader_path)])

    def test_private_resources_and_actual_snapshot_reconnect(self):
        broker=self.start_server()
        self.assertEqual(stat.S_IMODE(self.private.stat().st_mode),0o700)
        for path in (session.ENDPOINT,session.REGISTRY):self.assertEqual(stat.S_IMODE(path.stat().st_mode),0o600)
        for _ in range(2):
            client=session.AppObserverConnection([str(self.reader_path)])
            try:
                rows=iter(client.stdout)
                self.assertEqual(json.loads(next(rows)),broker.native)
                self.assertEqual(json.loads(next(rows)),broker.cache['com.example.Own'])
                self.assertEqual(client.pid,90001)
                self.assertEqual(client.owner_app['pid'],11000)
                self.assertEqual(client.launch_method,'main_app_session')
                self.assertIsNone(client.observer_returncode)
            finally:client.close()
            self.assertIsNone(broker.reader)  # Consumption never creates or kills a producer.

    def test_json_pid_note_or_executable_cannot_authorize_or_execute(self):
        broker=self.start_server()
        for request in ({'op':'subscribe','pid':os.getpid(),'note':'MacFoundry.app'},
                        {'op':'exec','exe':'/bin/sh','argv':['-c','false']}, {'op':'start'}):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(1);client.connect(str(session.ENDPOINT));client.sendall(json.dumps(request).encode()+b'\n')
                reply=json.loads(client.makefile('rb').readline())
                self.assertFalse(reply['ok'])
        self.assertIsNone(broker.reader)

    def test_subscriber_must_be_actual_current_registered_watch(self):
        self.start_server()
        with patch.object(session,'watch_identity',return_value=record(os.getpid()+1,sys.executable)):
            with self.assertRaises(session.SessionError):session.AppObserverConnection([str(self.reader_path)])

    def test_server_peer_must_match_registered_pid_path_and_start(self):
        self.start_server()
        for key,value in (('pid',123456),('startTime','old'),('executable','/unrelated')):
            fake=dict(self.broker);fake[key]=value
            with patch.object(session,'peer_identity',return_value=fake):
                with self.assertRaises(session.SessionError):session.AppObserverConnection([str(self.reader_path)])

    def test_stale_owner_or_reader_pid_reuse_rejects_before_stream(self):
        broker=self.start_server()
        for pid in (self.owner['pid'],self.reader['pid']):
            old=self.identities[pid];self.identities[pid]=dict(old,startTime='new-instance')
            with self.assertRaises(identity.IdentityError):session.AppObserverConnection([str(self.reader_path)])
            self.identities[pid]=old
        self.assertTrue(broker.native['axTrusted'])

    def test_preflight_true_never_substitutes_for_actual_reader_header(self):
        for value in ({'type':'observer_status','pid':90001,'backend':'windowserver','axTrusted':False},
                      {'type':'observer_status','pid':90002,'backend':'accessibility','axTrusted':True},
                      {'type':'observer_status','pid':90001,'backend':'accessibility','axTrusted':'true'}):
            with self.assertRaises(session.SessionError):session._native_header(json.dumps(value),self.reader)

    def test_unbounded_or_bad_handshake_and_unknown_records_are_rejected(self):
        with self.assertRaises(session.SessionError):session._line(io.BytesIO(b'x'*(session.LIMIT+1)+b'\n'))
        for line in ('{}','{"bundle":"com.example.Own","decision":"execute","epoch":1}'):
            with self.assertRaises(session.SessionError):session._record(line)
        read_fd,write_fd=os.pipe()
        try:
            os.write(write_fd,b'{')
            with os.fdopen(read_fd,'rb',buffering=0) as source:
                with self.assertRaises(session.SessionError):session._pipe_first(source,0.02)
        finally:os.close(write_fd)

    def test_invalid_component_or_interactive_mode_cannot_be_forwarded(self):
        for command in (['/another/executable'],[str(self.reader_path),'--request-accessibility'],
                        [str(self.reader_path),'--exec','/bin/sh']):
            with self.assertRaises(session.SessionError):session.AppObserverConnection(command)

    def test_no_app_caller_can_only_reuse_an_already_valid_session(self):
        manager=session.AppSessionManager(object())
        with patch.object(manager,'_paths'),patch.object(session,'_registration',return_value={'ready':True,'reader':self.reader}), \
             patch.object(session,'_owner_for_cli',side_effect=AssertionError('not needed for verified reuse')), \
             patch.object(session.subprocess,'Popen',side_effect=AssertionError('must not spawn')):
            self.assertTrue(manager.ensure()['ready'])
        with patch.object(manager,'_paths'),patch.object(session,'_registration',side_effect=FileNotFoundError()), \
             patch.object(session,'_parent_app_for_cli',side_effect=session.SessionError('App required')), \
             patch.object(session.subprocess,'Popen') as spawn:
            with self.assertRaisesRegex(session.SessionError,'App required'):manager.ensure()
            spawn.assert_not_called()

    def test_approved_recovery_rechecks_signature_admission_and_owner_even_on_reuse(self):
        self.start_server()
        with patch.object(session, '_require_install'), patch.object(session.AppSessionManager, '_paths'), \
             patch.object(session, '_owner_for_cli', return_value=self.owner) as owner, \
             patch.object(session, '_admitted', return_value=False) as admitted:
            with self.assertRaisesRegex(session.SessionError, 'approvals'):
                session._ensure_approved()
            admitted.return_value = True
            owner.side_effect = session.SessionError('invalid signature')
            with self.assertRaisesRegex(session.SessionError, 'signature'):
                session._ensure_approved()
            owner.side_effect = None
            owner.return_value = dict(self.owner, startTime='101.000001')
            with self.assertRaisesRegex(session.SessionError, 'does not belong'):
                session._ensure_approved()
            owner.return_value = self.owner
            self.assertEqual(session._ensure_approved(), {'ok': True, 'ownerPid': self.owner['pid'],
                             'brokerPid': self.broker['pid'], 'readerPid': self.reader['pid']})

    def test_failed_source_restores_hidden_slots_instead_of_hiding_more(self):
        handle=_make_fake_handle();handle['hidden_set'].add('com.example.Own')
        handle['desired_decisions']={'com.example.Own':('hide','old')}
        backend=FridaPersistentBackend(ROOT)
        with handle['rpc_lock']:backend._observer_unavailable_locked(handle)
        self.assertEqual(handle['hidden_set'],set())
        self.assertEqual(handle['desired_decisions'],{})
        self.assertFalse(handle['observer_alive'])
        self.assertIn(('apply_decision','com.example.Own','show','observer_unavailable'),handle['script'].exports_sync.calls)

    def test_watch_stream_stop_does_not_signal_or_restart_reader(self):
        self.start_server();client=session.AppObserverConnection([str(self.reader_path)])
        with patch.object(session.os,'kill',side_effect=AssertionError('watch must not signal producer')), \
             patch.object(session.subprocess,'Popen',side_effect=AssertionError('watch must not start producer')):
            client.terminate();self.assertEqual(client.wait(0.1),0)

    def test_ready_requires_real_managed_backend_and_native_not_merely_launch(self):
        broker=self.broker_object();broker.persist();manager=session.AppSessionManager(object())
        good=self.ready_status()
        class Manager:
            def status(self):return good
        self.assertIs(manager.wait_ready(Manager(),0.01),good)
        good['daemon']['observer']['axTrusted']=False
        with self.assertRaises(session.SessionError):manager.wait_ready(Manager(),0)

    def test_same_reader_owner_and_dock_from_old_watch_cannot_be_ready(self):
        self.broker_object().persist()
        manager=session.AppSessionManager(object())
        status=self.ready_status()
        class Manager:
            def status(self):return status
        for field,value in (('pid', self.broker['pid']+1), ('uid', os.geteuid()+1),
                            ('startTime', 'old-watch-instance'), ('executable', '/old/interpreter')):
            with self.subTest(field=field):
                status['daemon']['writerIdentity']=dict(self.broker, **{field: value})
                with self.assertRaises(session.SessionError):manager.wait_ready(Manager(),0)
        status['daemon'].pop('writerIdentity')
        with self.assertRaises(session.SessionError):manager.wait_ready(Manager(),0)

    def test_native_age_must_be_present_numeric_and_within_existing_limit(self):
        self.broker_object().persist()
        manager=session.AppSessionManager(object())
        status=self.ready_status()
        class Manager:
            def status(self):return status
        for age in (None, 5001, -1, True, '0', float('nan'), float('inf')):
            with self.subTest(age=age):
                status['daemon']['nativeStatusAgeMs']=age
                with self.assertRaises(session.SessionError):manager.wait_ready(Manager(),0)
        status['daemon'].pop('nativeStatusAgeMs')
        with self.assertRaises(session.SessionError):manager.wait_ready(Manager(),0)
        for age in (0, 5000):
            status['daemon']['nativeStatusAgeMs']=age
            self.assertIs(manager.wait_ready(Manager(),0),status)
        status['launchctl']['loaded']=False
        with self.assertRaises(session.SessionError):manager.wait_ready(Manager(),0)

    def test_first_native_sample_is_not_throttled_by_a_small_monotonic_origin(self):
        self.ready_status()
        daemon,manager,handle=self.pipeline
        for key in ('native_status_checked','native_status','native_status_observed','native_status_utc','native_status_pid'):
            handle.pop(key,None)
        with patch('ew_framework.daemon.time.monotonic',return_value=0.01):
            metrics=daemon.backend.runtime_metrics(daemon.active)
        self.assertEqual(metrics['nativeStatusPid'],22559)
        self.assertEqual(metrics['nativeStatus']['state'],'enabled')
        self.assertEqual(metrics['nativeStatusAgeMs'],0)

    def test_metrics_snapshot_status_and_ready_preserve_actual_connection_owner_and_generation(self):
        status=self.ready_status()
        daemon,manager,handle=self.pipeline
        metrics=daemon.backend.runtime_metrics(daemon.active)
        projected=status['daemon']['observer']
        self.assertEqual(projected['ownerAppPid'],metrics['observerOwnerAppPid'])
        self.assertEqual(projected['ownerAppStart'],metrics['observerOwnerAppStart'])
        self.assertEqual(projected['sourceGeneration'],metrics['observerSourceGeneration'])
        self.assertTrue(projected['connected']);self.assertGreater(projected['censusCount'],0)
        self.assertTrue(status['daemon']['windowStreamReady'])
        session.AppSessionManager(object()).wait_ready(manager,0)
        for change in ({'observer_census_count':0},{'observer_last_census_utc':None},
                       {'observer_last_census_utc':'2000-01-01T00:00:00Z'},
                       {'observer_source_generation':2},{'observer_connected':False},
                       {'observer_owner_app':{}}):
            with self.subTest(change=change):
                before={key:handle.get(key) for key in change};handle.update(change);daemon._write_status()
                with self.assertRaises(session.SessionError):session.AppSessionManager(object()).wait_ready(manager,0)
                handle.update(before)


class _ReaderProcess:
    def __init__(self,pid,identities,path,header_ax=True,crash=False):
        self.pid=pid;self.identities=identities;self.stop=threading.Event();self.go=threading.Event();self.rc=None
        self.stdout,self._write=os.pipe();self.stdout=os.fdopen(self.stdout,'rb',buffering=0);self.stderr=None
        identities[pid]=record(pid,path,os.getpid(),f'{pid}.000001')
        def run():
            try:
                self.go.wait(1)
                header={'type':'observer_status','pid':pid,'backend':'accessibility' if header_ax else 'windowserver','axTrusted':header_ax}
                os.write(self._write,json.dumps(header).encode()+b'\n')
                os.write(self._write,json.dumps({'bundle':'com.example.Own','decision':'show','reason':'normal_on_current_desktop','epoch':1,'space':1,'effective':1}).encode()+b'\n')
                if not crash:self.stop.wait(2)
            finally:
                self.rc=1 if crash else -15;identities.pop(pid,None);os.close(self._write)
        self.thread=threading.Thread(target=run,daemon=True);self.thread.start()
    def poll(self):return self.rc
    def wait(self,timeout=None):
        self.thread.join(timeout)
        if self.thread.is_alive():raise subprocess.TimeoutExpired('fixed reader fixture',timeout)
        return self.rc
    def terminate(self):self.stop.set();self.go.set()
    def kill(self):self.terminate()


class ProducerLifecycleTests(_SessionFixture):
    def exercise(self,first_ax=True,crash=False):
        broker=session._Broker(self.owner);made=[];published=threading.Event();original_first=session._pipe_first
        def spawn(command,**kwargs):
            pid=90001+len(made);child=_ReaderProcess(pid,self.identities,self.reader_path,first_ax if not made else True,crash and not made);made.append(child);return child
        def handshake(stream,timeout):
            next(child for child in made if child.stdout is stream).go.set()
            return original_first(stream,timeout)
        original_persist=broker.persist
        def persist():
            original_persist()
            if (broker.native is not None and (not crash or broker.generation>=2)) or broker.error:published.set()
        broker.persist=persist
        with patch.object(session,'_admitted',return_value=True), \
             patch.object(session.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
             patch.object(session.subprocess,'Popen',side_effect=spawn),patch.object(session,'_pipe_first',side_effect=handshake):
            worker=threading.Thread(target=broker.produce,daemon=True);worker.start()
            try:
                if crash:
                    # The first exit publication is not readiness of the replacement.
                    deadline=time.monotonic()+1
                    while broker.generation<2 and time.monotonic()<deadline:published.wait(0.02);published.clear()
                else:self.assertTrue(published.wait(1))
                if first_ax:
                    self.assertIsNotNone(broker.native)
                    self.assertTrue(broker.native['axTrusted'])
                    self.assertEqual(broker.reader_identity['pid'],90002 if crash else 90001)
                else:
                    worker.join(1)
                    self.assertIsNone(broker.native);self.assertTrue(broker.stop.is_set());self.assertEqual(len(made),1)
            finally:
                broker.stop.set();broker.stop_reader();worker.join(1)
                for child in made:child.terminate();child.wait(1)
            self.assertFalse(worker.is_alive())
        return broker,made

    def test_reader_crash_restarts_only_fixed_component_and_publishes_new_identity(self):
        broker,made=self.exercise(crash=True)
        self.assertGreaterEqual(broker.generation,2);self.assertEqual(len(made),2)

    def test_actual_reader_ax_false_is_not_promoted_and_does_not_loop(self):
        self.exercise(first_ax=False)


if __name__=='__main__':unittest.main()
