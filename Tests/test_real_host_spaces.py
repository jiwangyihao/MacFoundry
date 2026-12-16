# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Deterministic cleanup boundaries; these are not real-Space acceptance results."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Runtime"))
spec = importlib.util.spec_from_file_location("mf_space_cleanup_test_subject", ROOT / "Verification/RealHostAcceptance/spaces.py")
space_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(space_module)


class DesktopMachine:
    pid, effect, control, created = 71, 200, 201, 303

    def __init__(self, original=(101,), timeout_after_add=False, unknown_desktop=False, foreign_window=False):
        self.ids = list(original)
        self.original_active = self.active = self.ids[-1]
        self.overview = False
        self.timeout_after_add = timeout_after_add
        self.unknown_desktop = unknown_desktop
        self.foreign_window = foreign_window
        self.removed = []

    def topology(self):
        return list(self.ids), list(self.ids)

    def wait(self, getter, predicate, _label, **_kwargs):
        value = getter()
        if not predicate(value):
            raise RuntimeError("Synthetic desktop state did not converge")
        return value

    def run(self, argv, **_kwargs):
        argv = list(map(str, argv))
        if argv[0] == "/usr/bin/open":
            self.overview = not self.overview
            result = None
        else:
            op = argv[1]
            if op == "state":
                result = {"overview": self.overview, "count": len(self.ids) if self.overview else 0,
                          "screens": 1, "ordinary": self.overview}
            elif op == "cg":
                number = int(argv[3])
                result = {"inAll": True, "onScreen": number == self.effect or self.active == self.original_active}
            elif op == "choose":
                self.active = self.ids[int(argv[2]) - 1]
                self.overview = False
                result = None
            elif op == "add":
                self.ids.append(self.created)
                if self.unknown_desktop:
                    self.ids.append(404)
                if self.timeout_after_add:
                    raise subprocess.TimeoutExpired(argv, 6)
                result = None
            elif op == "remove":
                index = int(argv[2]) - 1
                if index != len(self.ids) - 1 or self.ids[index] != self.created:
                    raise AssertionError("Attempted to remove an original or unknown desktop")
                self.removed.append(self.ids.pop(index))
                self.active = self.original_active
                result = None
            elif op == "visibleKeys":
                result = [[self.pid, self.effect]]
                if self.active == self.original_active:
                    result.append([self.pid, self.control])
                elif self.foreign_window:
                    result.append([555, 888])
            else:
                raise AssertionError("Unexpected UI operation: " + op)
        return subprocess.CompletedProcess(argv, 0, "" if result is None else json.dumps(result), "")


class RealHostSpaceCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "com.apple.TextEdit").mkdir()

    def verify(self, machine):
        ui = SimpleNamespace(read_spaces_topology=machine.topology, wait_until=machine.wait)
        fake_imports = SimpleNamespace(util=SimpleNamespace(
            spec_from_file_location=lambda *_: SimpleNamespace(loader=SimpleNamespace(exec_module=lambda _: None)),
            module_from_spec=lambda _: ui))
        fake_processes = SimpleNamespace(run=machine.run, SubprocessError=subprocess.SubprocessError)
        with patch.object(space_module, "importlib", fake_imports), \
             patch.object(space_module, "subprocess", fake_processes), \
             patch.object(space_module, "time", SimpleNamespace(sleep=lambda _: None)):
            return space_module.verify_spaces(ROOT, self.root, "com.apple.TextEdit",
                {"pid": machine.pid, "windowNumber": machine.effect, "spaceControlWindowNumber": machine.control},
                lambda: {"metrics": {"windows": [{"windowNumber": machine.effect, "allSpaces": True}]}},
                lambda label: {"image": label + ".png"})

    def proof(self):
        return json.loads((self.root / "com.apple.TextEdit/space-proof.json").read_text())

    def test_restores_original_active_desktop_and_removes_only_its_appended_space(self):
        machine = DesktopMachine(original=(101, 102))
        result = self.verify(machine)
        self.assertEqual(machine.ids, [101, 102])
        self.assertEqual(machine.active, 102)
        self.assertEqual(machine.removed, [303])
        self.assertFalse(machine.overview)
        self.assertTrue(result["restored"])
        self.assertEqual(result["temporaryDesktop"]["effectOnScreen"], True)
        self.assertEqual(result["temporaryDesktop"]["controlOnScreen"], False)

    def test_timeout_after_add_still_recovers_the_exact_created_space(self):
        machine = DesktopMachine(timeout_after_add=True)
        with self.assertRaises(RuntimeError):
            self.verify(machine)
        self.assertEqual(machine.ids, [101])
        self.assertEqual(machine.removed, [303])
        self.assertEqual(machine.active, 101)
        self.assertFalse(machine.overview)
        self.assertTrue(self.proof()["restored"])
        self.assertIsNone(self.proof()["pendingTemporarySpace"])

    def test_unknown_desktop_change_is_preserved_and_overview_is_dismissed(self):
        machine = DesktopMachine(unknown_desktop=True)
        with self.assertRaises(RuntimeError):
            self.verify(machine)
        self.assertEqual(machine.ids, [101, 303, 404])
        self.assertEqual(machine.removed, [])
        self.assertFalse(machine.overview)
        self.assertTrue(self.proof()["unidentifiedSpaceChange"])
        self.assertFalse(self.proof()["restored"])

    def test_unrelated_window_prevents_deletion_without_moving_it(self):
        machine = DesktopMachine(foreign_window=True)
        with self.assertRaises(RuntimeError):
            self.verify(machine)
        self.assertEqual(machine.ids, [101, 303])
        self.assertEqual(machine.removed, [])
        self.assertEqual(machine.active, 101)
        self.assertFalse(machine.overview)
        self.assertEqual(self.proof()["pendingTemporarySpace"], 303)
        self.assertFalse(self.proof()["restored"])


if __name__ == "__main__":
    unittest.main()
