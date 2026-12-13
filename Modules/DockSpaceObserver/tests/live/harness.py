"""Owned, ordinary AppKit fixtures and narrow Mission Control operations for check.py."""
import contextlib
import json
import os
from pathlib import Path
import plistlib
import select
import shutil
import subprocess as sp
import time
import uuid

HERE = Path(__file__).resolve().parent


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def wait(get, predicate, label, timeout=10):
    end = time.monotonic() + timeout
    while True:
        value = get()
        if predicate(value):
            return value
        require(time.monotonic() < end, f'timed out waiting for {label}')
        time.sleep(.12)


def build(root):
    bundles = []
    tag = uuid.uuid4().hex
    for suffix in ('Target', 'Marker'):
        name = 'SlotCheck' + suffix + tag
        bid = 'local.spaceobserver.' + name
        exe = root / (name + '.app') / 'Contents/MacOS/Fixture'
        exe.parent.mkdir(parents=True)
        with (exe.parent.parent / 'Info.plist').open('wb') as f:
            plistlib.dump(dict(CFBundleExecutable='Fixture', CFBundleIdentifier=bid,
                               CFBundleName=name, CFBundlePackageType='APPL'), f)
        bundles.append((exe, bid))
    ctl = root / 'controls'
    for src, exe in [('fixture.m', bundles[0][0]), ('controls.m', ctl)]:
        sp.run(['xcrun', 'clang', '-fobjc-arc', '-O2', '-framework', 'AppKit', '-framework',
                'ApplicationServices', HERE / src, '-o', exe], check=True, timeout=90)
    shutil.copy2(bundles[0][0], bundles[1][0])
    return ctl, bundles


def stop(p):
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=3)
        except sp.TimeoutExpired:
            p.kill()
            p.wait(timeout=4)


@contextlib.contextmanager
def fixture(exe, bid):
    p = sp.Popen([exe], stdin=sp.PIPE, stdout=sp.PIPE, bufsize=0)

    def line():
        data = bytearray()
        end = time.monotonic() + 6
        while not data.endswith(b'\n'):
            require(select.select([p.stdout], [], [], max(0, end - time.monotonic()))[0],
                    f'{bid}: fixture reply timeout')
            chunk = os.read(p.stdout.fileno(), 4096)
            require(chunk and len(data) < 65536, f'{bid}: fixture closed pipe or oversized reply')
            data.extend(chunk)
        return data

    def ask(op=b'?'):
        p.stdin.write(op)
        reply = json.loads(line())
        require((reply['pid'], reply['bundle']) == (p.pid, bid), 'fixture identity changed')
        return reply['windows']

    try:
        require(line().strip() == b'READY', 'fixture not ready in regular activation policy')
        ask()
        yield p.pid, ask
    finally:
        p.stdin.close()
        try:
            p.wait(timeout=3)
        except sp.TimeoutExpired:
            stop(p)
        p.stdout.close()


def topology():
    # Only use the ordered inventory to identify and guard UI operations. The persisted
    # "Current Space" field can lag after a switch. It is never even read here.
    prefs = plistlib.loads(sp.check_output(['defaults', 'export', 'com.apple.spaces', '-'], timeout=5))
    monitors = [m for m in prefs['SpacesDisplayConfiguration']['Management Data']['Monitors'] if m.get('Spaces')]
    require(len(monitors) == 1, 'need a single desktop inventory')
    spaces = monitors[0]['Spaces']
    ids = [s['ManagedSpaceID'] for s in spaces]
    require(all(s['type'] == 0 for s in spaces) and len(set(ids)) == len(ids) and all(ids),
            'unexpected Space type or identity')
    return ids


class Desktops:
    def __init__(self, ctl, report):
        self.ctl = ctl
        self.report = report
        self.orig = topology()
        require(len(self.orig) in (1, 2), 'runner requires one or two ordinary desktops')
        state = self.call('state')
        self.dock = state['dockPID']
        require(state['screens'] == 1 and not state['overview'] and self.dock > 0,
                'start outside Mission Control on a single display with Dock running')
        self.ids = {}
        self.created = None
        self.add_acknowledged = False

    def call(self, *args):
        return json.loads(sp.check_output([self.ctl, *map(str, args)], timeout=6))

    def action(self, *args):
        sp.run([self.ctl, *map(str, args)], check=True, timeout=6)

    def marker(self, pid, ask, excluded):
        self.ask_marker = ask
        self.marker_pid = pid
        self.exclude = set(excluded)
        self.marker_id = ask(b'1')['1']['id']
        require(self.marker_id > 0, 'marker has no real window number')
        self.confirm('A')

    def marker_here(self):
        w = self.ask_marker()['1']
        require(w['id'] == self.marker_id and not w['minimized'] and w['collectionBehavior'] == 0,
                'A marker lost its identity or ordinary Space behavior')
        cg = self.call('cg', self.marker_pid, self.marker_id)
        require(cg['inAll'] is True, 'cannot verify marker identity with WindowServer')
        return w['onActive'] if cg['onScreen'] is w['onActive'] else None

    def confirm(self, desk):
        wait(self.marker_here, lambda here: here is (desk == 'A'), f'independent marker for {desk}')
        state = self.call('state')
        require(state['screens'] == 1 and not state['overview'] and state['dockPID'] == self.dock,
                'display, overview or Dock process changed')

    def overview(self):
        if not self.call('state')['overview']:
            sp.run(['open', '-a', 'Mission Control'], timeout=5, check=True)
        s = wait(lambda: self.call('state'), lambda s: s['overview'] and s['count'], 'Mission Control thumbnails')
        require(s['screens'] == 1 and s['ordinary'], 'unsupported desktop type, display or Mission Control language')
        return s['count']

    def select(self, sid):
        count = self.overview()
        ids = topology()
        require(len(ids) == count and sid in ids, 'desktop inventory disagrees with live thumbnails')
        self.action('choose', ids.index(sid) + 1)
        wait(lambda: self.call('state'), lambda s: not s['overview'], 'Mission Control dismissal')
        time.sleep(.5)  # Let the native transition settle before inspecting its marker.

    def go(self, desk):
        self.select(self.ids[desk])
        self.confirm(desk)

    def setup(self):
        require(self.overview() == len(self.orig) and topology() == self.orig, 'desktop inventory changed')
        if len(self.orig) == 1:
            self.ids['A'] = self.orig[0]
            self.action('add')
            self.add_acknowledged = True
            ids = wait(topology, lambda ids: len(ids) == 2 and ids[:1] == self.orig, 'new desktop ID')
            self.ids['B'] = self.created = ids[1]
            wait(lambda: self.call('state'), lambda s: s['count'] == 2, 'new desktop thumbnail')
        else:
            self.select(self.orig[0])
            here = wait(self.marker_here, lambda here: here is not None, 'matching AppKit/WindowServer marker')
            a, b = self.orig if here else reversed(self.orig)
            self.ids.update(A=a, B=b)
        self.go('B')  # Verify both assignments independently before starting the experiment.
        self.go('A')
        self.report(event='setup', ids=self.ids, created=self.created, dockPID=self.dock,
                    markerPID=self.marker_pid, markerWindow=self.marker_id)

    def visible_keys(self):
        return {tuple(p) for p in self.call('visibleKeys') if p[0] not in self.exclude}

    def restore(self):
        if self.call('state')['overview']:
            # Toggle our Mission Control session closed even on unsupported UI languages.
            # Unlike a global Escape/click this does not send input to a user's app.
            sp.run(['open', '-a', 'Mission Control'], timeout=5, check=True)
            wait(lambda: self.call('state'), lambda s: not s['overview'], 'Mission Control dismissal')
        if not self.call('state')['overview'] and self.marker_here() is True:
            self.confirm('A')
            return
        # Marker trumps any saved index if setup failed partway through.
        for sid in dict.fromkeys([self.ids.get('A'), *self.orig]):
            if sid is not None and sid in topology():
                self.select(sid)
                if self.marker_here() is True:
                    self.confirm('A')
                    return
        raise RuntimeError('unable to return to original desktop verified by marker')

    def cleanup(self):
        try:
            if self.add_acknowledged and self.created is None:
                # Interrupt after successful AXPress but before its new ID was recorded.
                ids = topology()
                if len(ids) == 2 and ids[:1] == self.orig:
                    self.ids['B'] = self.created = ids[1]
            if self.created is not None:
                expected = self.orig + [self.created]
                require(topology() == expected, 'desktop topology changed: refusing to delete')
                self.go('B')
                other = self.visible_keys()
                self.go('A')
                require(not (other - self.visible_keys()), 'unrelated visible windows unique to B: refusing to delete')
                require(self.overview() == 2 and topology() == expected, 'cannot identify temporary desktop: refusing to delete')
                self.action('remove', 2)
                wait(topology, lambda ids: ids == self.orig, 'identified temporary desktop removal')
                wait(lambda: self.call('state'), lambda s: not s['overview'] or s['count'] == 1, 'thumbnail removal')
        finally:
            self.restore()
        require(topology() == self.orig, 'original desktop inventory not restored')
        self.report(event='cleanup', originalIDs=self.orig, removed=self.created, originalMarkerVerified=True,
                    dockPID=self.dock)
