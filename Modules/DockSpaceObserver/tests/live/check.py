#!/usr/bin/env python3
"""Live single-display Aqua test. Run: python3 tests/live/check.py --observer build/space-observer

Needs Xcode command-line tools, existing Accessibility trust, and one or two ordinary
Spaces (English/Chinese Mission Control). Keep the desktop idle. No permission prompts,
preference writes or operations on other apps' windows. A sole desktop gets a temporary
neighbor. Evidence is retained in the printed private directory, including on failure.
"""
import argparse
import contextlib
import json
import os
from pathlib import Path
import signal
import subprocess as sp
import sys
import tempfile
import time

from harness import Desktops, build, fixture, require, stop, wait

NORMAL = 'normal_on_current_desktop'
HOME = 'minimized_on_known_home'
AWAY = 'minimized_on_other_desktop'
COLD = 'minimized_home_unknown'


class Stream:
    def __init__(self, proc, reader, bid, cold):
        self.proc = proc
        self.reader = reader
        self.bid = bid
        self.cold = cold
        self.pending = b''
        self.last = None
        self.count = 0

    def drain(self):
        lines = (self.pending + self.reader.read()).split(b'\n')
        self.pending = lines.pop()
        for line in lines:
            row = json.loads(line)
            require(set(row) >= {'bundle', 'space', 'epoch', 'decision', 'effective', 'reason'}
                    and row['bundle'] == self.bid and type(row['epoch']) is int,
                    'malformed or unfiltered observer JSONL')
            if self.cold:
                require(row['decision'] == 'unknown' and row['effective'] is None,
                        f'cold observer published an unjustified slot: {row}')
            self.last = row
            self.count += 1

    def expect(self, case, space, decision, reason, *, epoch=None, after=None):
        # Each assertion needs a new emission, including changes of reason at a fixed slot.
        start = self.count
        end = time.monotonic() + 12
        stable = None
        while time.monotonic() < end:
            self.drain()
            require(self.proc.poll() is None, f'{case}: observer exited ({self.proc.returncode}); see stderr')
            r = self.last
            if (self.count > start and r['space'] == space and r['decision'] == decision
                    and r['reason'] == reason and r['effective'] == {'show': 1, 'hide': 0, 'unknown': None}[decision]
                    and (epoch is None or r['epoch'] == epoch) and (after is None or r['epoch'] > after)):
                if stable is None:
                    stable = time.monotonic()
                if time.monotonic() - stable >= .65:
                    return r
            else:
                stable = None
            time.sleep(.06)
        raise RuntimeError(f'{case}: expected {decision}/{reason} on {space}, epoch={epoch}, after={after}; '
                           f'last={self.last}. Check observer stderr, existing AX access and Space support.')


@contextlib.contextmanager
def observer(executable, bid, evidence, run):
    path = evidence / (run + '.jsonl')
    with path.open('xb', buffering=0) as out, path.open('rb', buffering=0) as reader, \
            (evidence / (run + '.stderr')).open('xb') as err:
        # No fixture truth on argv, stdin, environment or inherited descriptors. The child
        # is the independent observer executable, not AX code running in the fixture.
        p = sp.Popen([executable, '--bundle', bid], stdin=sp.DEVNULL, stdout=out, stderr=err,
                     close_fds=True)
        stream = Stream(p, reader, bid, run.startswith('cold'))
        try:
            yield stream
        finally:
            stop(p)
            stream.drain()


class Experiment:
    def __init__(self, ds, pid, ask, bid, exe, evidence, report):
        self.ds, self.pid, self.ask = ds, pid, ask
        self.bid, self.exe, self.evidence, self.report = bid, exe, evidence, report
        self.numbers = {}

    def open(self, key):
        n = self.ask(key.encode())[key]['id']
        require(n > 0 and n not in self.numbers.values(), 'wrong or reused fixture window number')
        self.numbers[key] = n

    def truth(self, desk, layout):
        self.ds.confirm(desk)

        def sample():
            windows = self.ask()
            require(windows.keys() == layout.keys(), 'unexpected owned fixture window set')
            for k, w in windows.items():
                require(w['id'] == self.numbers[k] and w['collectionBehavior'] == 0,
                        'owned window number or ordinary collection behavior changed')
                home, mini = layout[k]
                cg = self.ds.call('cg', self.pid, w['id'])
                if (w['minimized'] is not mini or cg['inAll'] is not True
                        or cg['onScreen'] is not (home == desk and not mini)
                        or (not mini and w['onActive'] is not (desk == home))):
                    return None
            return windows

        # For minimized windows, home is witnessed while normal and confirmed by unchanged
        # window number and direct miniaturization command, not inferred from disappearance.
        return wait(sample, lambda s: s is not None, f'owned windows/WindowServer on {desk}: {layout}')

    def check(self, stream, case, desk, layout, decision, reason, **generation):
        self.truth(desk, layout)
        row = stream.expect(case, self.ds.ids[desk], decision, reason, **generation)
        windows = self.truth(desk, layout)
        self.report(case=case, desk=desk, pid=self.pid, windows=windows, homeAndMinimized=layout,
                    decision=row, observerPID=stream.proc.pid, emission=stream.count)
        return row['epoch']

    def run(self):
        self.open('1')
        a_normal = {'1': ('A', False)}
        a_mini = {'1': ('A', True)}
        split = {**a_mini, '2': ('B', False)}
        both_mini = {**a_mini, '2': ('B', True)}
        self.truth('A', a_normal)
        with observer(self.exe, self.bid, self.evidence, 'warm') as s:
            a = self.check(s, 'normal_A', 'A', a_normal, 'show', NORMAL)
            self.ask(b'm')
            self.check(s, 'minimized_A_same_epoch', 'A', a_mini, 'show', HOME, epoch=a)
            self.ds.go('B')
            b = self.check(s, 'minimized_A_away', 'B', a_mini, 'hide', AWAY, after=a)
            self.open('2')
            self.check(s, 'identical_titles_split', 'B', split, 'show', NORMAL, epoch=b)
            self.ask(b'n')
            self.check(s, 'both_identical_minimized', 'B', both_mini, 'show', HOME, epoch=b)
            self.ask(b's')
            self.check(s, 'restored_second_only', 'B', split, 'show', NORMAL, epoch=b)
            self.ask(b'b')
            wait(lambda: self.ds.call('cg', self.pid, self.numbers['2']),
                 lambda cg: cg['inAll'] is False, 'closed B window gone from WindowServer')
            self.check(s, 'closed_only_local_B', 'B', a_mini, 'hide', AWAY, epoch=b)
            self.ds.go('A')
            self.check(s, 'return_A_still_minimized', 'A', a_mini, 'show', HOME, after=b)

        for desk in ('A', 'B'):
            if desk == 'B':
                self.ds.go('B')
            self.truth(desk, a_mini)
            with observer(self.exe, self.bid, self.evidence, 'cold-' + desk) as s:
                self.check(s, 'cold_minimized_on_' + desk, desk, a_mini, 'unknown', COLD)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--observer', required=True, type=Path)
    args = ap.parse_args()
    exe = args.observer.resolve(strict=True)
    require(exe.is_file() and os.access(exe, os.X_OK), '--observer must be an executable file')
    require(sys.platform == 'darwin' and os.getuid() and os.geteuid(), 'requires ordinary macOS user')
    evidence = Path(tempfile.mkdtemp(prefix='space-observer-evidence-'))
    print(f'Evidence: {evidence}', flush=True)

    def interrupted(sig, frame):
        raise KeyboardInterrupt(f'signal {sig}')

    signal.signal(signal.SIGTERM, interrupted)
    with (evidence / 'cases.jsonl').open('x', buffering=1) as log:
        def report(**event):
            line = json.dumps(event, sort_keys=True)
            print(line, file=log)
            print(line, flush=True)

        try:
            with tempfile.TemporaryDirectory(prefix='space-observer-fixtures-') as tmp:
                ctl, (target, marker) = build(Path(tmp))
                ds = Desktops(ctl, report)
                with fixture(*marker) as (mpid, m), fixture(*target) as (pid, ask):
                    ds.marker(mpid, m, [mpid, pid])
                    try:
                        ds.setup()
                        Experiment(ds, pid, ask, target[1], exe, evidence, report).run()
                    except BaseException as exc:
                        report(event='interruptedCase', error=str(exc) or type(exc).__name__)
                        raise
                    finally:
                        ds.cleanup()
            report(result='PASS', evidence=str(evidence))
            return 0
        except (Exception, KeyboardInterrupt) as exc:
            report(result='FAIL', error=str(exc) or type(exc).__name__, evidence=str(evidence))
            return 1


if __name__ == '__main__':
    sys.exit(main())
