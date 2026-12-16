# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Append one temporary ordinary Space, observe only owned windows, then remove it."""
import importlib.util
import json
from pathlib import Path
import subprocess
import time

from ew_framework.ipc import atomic_write_json


def verify_spaces(repo, root, target, host, query_status, capture):
    spec = importlib.util.spec_from_file_location("mf_existing_space_ui", Path(repo) / "Verification/DockZeroSlot/mc_spaces.py")
    ui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ui)
    binary = Path(root) / "SpaceControls"
    pid, effect = host["pid"], host["windowNumber"]
    control = host["spaceControlWindowNumber"]
    if control == effect:
        raise RuntimeError("Space control must be a separate owned document window")
    report = {"runID": Path(root).name, "target": target, "pid": pid,
              "effectWindow": effect, "controlWindow": control}
    original = created = original_active = None
    add_requested = False
    failure = None

    def call(*args):
        completed = subprocess.run([str(binary), *map(str, args)], capture_output=True, text=True, timeout=6)
        if completed.returncode:
            raise RuntimeError(f"Mission Control {args[0]} failed ({completed.returncode}): {completed.stderr.strip()}")
        return json.loads(completed.stdout) if completed.stdout.strip() else None

    def topology():
        ordinary, all_ids = ui.read_spaces_topology()
        if ordinary != all_ids:
            raise RuntimeError("Existing public Space controls cannot safely index fullscreen desktops; no Space was removed")
        return ordinary

    def overview():
        state = call("state")
        if not state["overview"]:
            subprocess.run(["/usr/bin/open", "-a", "Mission Control"], check=True, timeout=5)
        state = ui.wait_until(lambda: call("state"), lambda value: value["overview"] and value["count"], "owned Space overview", timeout=6)
        if state["screens"] != 1 or not state["ordinary"]:
            raise RuntimeError("Public Mission Control controls require one display and ordinary desktop buttons")
        return state

    def select(sid):
        state = overview()
        ids = topology()
        if len(ids) != state["count"] or sid not in ids:
            raise RuntimeError("Space inventory changed; refusing an unidentified desktop action")
        call("choose", ids.index(sid) + 1)
        ui.wait_until(lambda: call("state"), lambda value: not value["overview"], "Space selection", timeout=6)
        time.sleep(0.25)

    def on_screen(number):
        value = call("cg", pid, number)
        if value.get("inAll") is not True:
            raise RuntimeError("An owned window disappeared during the Space case")
        return value.get("onScreen")

    def unrelated_visible_keys():
        return {tuple(value) for value in call("visibleKeys") if value[0] != pid}

    try:
        original = topology()
        if not original or not on_screen(control):
            raise RuntimeError("Owned control document must start on the current desktop")
        report["originalTopology"] = original
        for sid in original:
            if len(original) > 1:
                select(sid)
            if on_screen(control):
                original_active = sid
                break
        if original_active is None:
            raise RuntimeError("Cannot identify the original desktop from the owned control document")
        before = overview()
        if before["count"] != len(original) or topology() != original:
            raise RuntimeError("Desktop inventory changed before appending the temporary Space")
        add_requested = True
        report["spaceAddRequested"] = True
        atomic_write_json(Path(root) / target / "space-proof.json", report)
        call("add")
        report["spaceAddAcknowledged"] = True
        atomic_write_json(Path(root) / target / "space-proof.json", report)
        ids = ui.wait_until(topology, lambda value: len(value) == len(original) + 1 and value[:-1] == original,
                            "new isolated desktop", timeout=6)
        created = ids[-1]
        report["createdSpace"] = created
        select(created)
        ui.wait_until(lambda: on_screen(control), lambda value: value is False, "owned control off original desktop", timeout=6)
        ui.wait_until(lambda: on_screen(effect), lambda value: value is True, "real effect window visible on temporary desktop", timeout=6)
        state = query_status()
        row = next((value for value in state.get("metrics", {}).get("windows", []) if value.get("windowNumber") == effect), None)
        if not row or not row.get("allSpaces"):
            raise AssertionError("The actual SDK window did not retain all-Spaces behavior")
        report["temporaryDesktop"] = {"controlOnScreen": False, "effectOnScreen": True,
                                       "sdkWindow": row, "image": capture("all-spaces-temporary")}
        select(original_active)
        ui.wait_until(lambda: on_screen(control), lambda value: value is True, "owned original desktop restored", timeout=6)
        report["originalDesktop"] = {"controlOnScreen": True, "effectOnScreen": on_screen(effect),
                                      "image": capture("all-spaces-original")}
    except (RuntimeError, AssertionError, ValueError, subprocess.SubprocessError) as error:
        failure = error
        report["failure"] = str(error)
    finally:
        try:
            if add_requested and created is None:
                current = topology()
                if len(current) == len(original) + 1 and current[:-1] == original:
                    created = current[-1]
                elif current != original:
                    report["unidentifiedSpaceChange"] = True
                    raise RuntimeError("Cannot attribute a changed desktop after the add action; no unknown Space was removed")
            if created is not None:
                if topology() != [*original, created]:
                    raise RuntimeError("Space topology changed; preserving unknown desktops")
                select(created)
                other = unrelated_visible_keys()
                select(original_active)
                if other - unrelated_visible_keys():
                    raise RuntimeError("An unrelated window exists only on the temporary desktop; it was not removed")
                state = overview()
                if state["count"] != len(original) + 1 or topology() != [*original, created]:
                    raise RuntimeError("Cannot identify the exact appended desktop for removal")
                call("remove", len(original) + 1)
                ui.wait_until(topology, lambda value: value == original, "temporary desktop removal", timeout=6)
                report["removedCreatedSpace"] = created
                created = None
        except (RuntimeError, ValueError, subprocess.SubprocessError) as error:
            report["cleanupFailure"] = str(error)
            failure = failure or error
        # Dismiss our overview and restore the original view even when deletion
        # was correctly refused because another desktop/window appeared.
        try:
            if call("state")["overview"]:
                subprocess.run(["/usr/bin/open", "-a", "Mission Control"], check=True, timeout=5)
                ui.wait_until(lambda: call("state"), lambda value: not value["overview"], "overview dismissal", timeout=6)
            if original_active is not None and not on_screen(control):
                select(original_active)
            report["finalTopology"] = topology()
            report["restored"] = created is None and report["finalTopology"] == original and on_screen(control)
        except (RuntimeError, ValueError, subprocess.SubprocessError) as error:
            report["viewRestoreFailure"] = str(error)
            failure = failure or error
        report["pendingTemporarySpace"] = created
        atomic_write_json(Path(root) / target / "space-proof.json", report)
    if failure:
        raise RuntimeError("Real Space case failed; inspect space-proof.json: " + str(failure))
    return report
