"""Compiled native ownership decisions; no Dock attachment or user preferences."""
from pathlib import Path
import json
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r'''
#include "PinnedAppLifecycle.h"
#include <stdio.h>
#include <string.h>
int main(int argc, char **argv) {
    if (argc != 2) return 2;
    MF_PinnedIdentity saved = mf_pin_running(101, 501, 1000);
    MF_PinnedIdentity current = saved;
    bool same_url = true;
    bool hiding = false;
    int native_slots = 0;
    int private_pid = 101;
    if (!strcmp(argv[1], "generation-exit-unload")) {
        MF_PinnedIdentity pin_owner = mf_pin_inactive(501);
        MF_PinnedIdentity successor = mf_pin_running(202, 501, 2000);
        MF_PinnedRestore display = mf_pin_restore(pin_owner, successor, true);
        bool recovery_held = mf_pin_keep_recovery(display, false);
        int successor_slots = 1;
        MF_PinnedRestore cleanup = mf_pin_restore(pin_owner, mf_pin_inactive(501), true);
        int unloaded_slots = recovery_held && cleanup == MF_PIN_RESTORE_OWNED ? 1 : 0;
        printf("{\"recoveryHeldAcrossGeneration\":%s,\"successorSlots\":%d,\"inactiveSlotsAfterUnload\":%d}\n",
            recovery_held ? "true" : "false", successor_slots, unloaded_slots);
        return 0;
    }
    if (!strcmp(argv[1], "missing-private")) {
        private_pid = 0;
        current = mf_pin_running(202, 501, 2000);
        native_slots = 1;
    } else if (!strcmp(argv[1], "new-generation")) {
        current = mf_pin_running(202, 501, 2000);
        native_slots = 1;
    } else if (!strcmp(argv[1], "pid-reuse")) {
        current = mf_pin_running(101, 501, 2000);
        native_slots = 1;
    } else if (!strcmp(argv[1], "same-instance")) {
        native_slots = 0;
    } else if (!strcmp(argv[1], "unknown-old")) {
        saved = mf_pin_unknown(501);
        current = mf_pin_running(202, 501, 2000);
        native_slots = 1;
    } else if (!strcmp(argv[1], "private-without-public")) {
        saved = mf_pin_running(0, 501, 1000);
        current = saved;
        hiding = true;
        native_slots = 1;
    } else if (!strcmp(argv[1], "unknown")) {
        current = mf_pin_running(202, 501, 0);
        hiding = true;
        native_slots = 1;
    } else if (!strcmp(argv[1], "uninstall-inactive")) {
        current = mf_pin_inactive(501);
    } else if (!strcmp(argv[1], "url-mismatch")) {
        current = mf_pin_running(202, 501, 2000);
        same_url = false;
        native_slots = 1;
    } else if (!strcmp(argv[1], "uid-mismatch")) {
        current = mf_pin_running(202, 502, 2000);
        native_slots = 1;
    } else return 2;
    MF_PinnedRestore action = mf_pin_restore(saved, current, same_url);
    bool can_hide = mf_pin_can_hide(current, same_url);
    if (!hiding && action == MF_PIN_RESTORE_OWNED) ++native_slots;
    if (hiding && can_hide) --native_slots;
    printf("{\"releaseOwned\":%s,\"canHide\":%s,\"nativeSlots\":%d,\"privatePid\":%d,\"capturedPid\":%d,\"capturedStart\":%llu,\"currentKnown\":%s}\n",
        action == MF_PIN_RELEASE_OWNED ? "true":"false", can_hide ? "true":"false",
        native_slots, private_pid, saved.pid, (unsigned long long)saved.start_us,
        mf_pin_identity_known(current) ? "true":"false");
    return 0;
}
'''

class PinnedAppLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc") or shutil.which("clang")
        if not compiler:
            raise unittest.SkipTest("A C compiler is required for native ownership boundaries")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        source = Path(cls.tmp.name) / "ownership.c"
        source.write_text(HARNESS)
        cls.exe = Path(cls.tmp.name) / "ownership"
        subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror",
                        "-I", str(ROOT / "Modules/DockZeroSlot"), str(source), "-o", str(cls.exe)],
                       check=True, capture_output=True, text=True, timeout=10)

    def case(self, name):
        result = subprocess.run([str(self.exe), name], check=True, capture_output=True, text=True, timeout=2)
        return json.loads(result.stdout)

    def test_missing_private_pid_uses_captured_real_old_generation(self):
        state = self.case("missing-private")
        self.assertTrue(state["releaseOwned"])
        self.assertEqual(state["nativeSlots"], 1)

    def test_new_pid_and_start_preserve_native_new_tile(self):
        state = self.case("new-generation")
        self.assertTrue(state["releaseOwned"])
        self.assertEqual(state["nativeSlots"], 1)

    def test_pid_reuse_with_changed_start_is_a_new_generation(self):
        state = self.case("pid-reuse")
        self.assertTrue(state["releaseOwned"])
        self.assertEqual(state["nativeSlots"], 1)

    def test_same_instance_restores_owned_tile_without_discarding_it(self):
        state = self.case("same-instance")
        self.assertFalse(state["releaseOwned"])
        self.assertEqual(state["nativeSlots"], 1)

    def test_unknown_identity_cannot_hide_or_release_owned_tile(self):
        state = self.case("unknown")
        self.assertFalse(state["currentKnown"])
        self.assertFalse(state["canHide"])
        self.assertFalse(state["releaseOwned"])
        self.assertEqual(state["nativeSlots"], 1)

    def test_inactive_app_uninstall_restores_the_persistent_tile(self):
        state = self.case("uninstall-inactive")
        self.assertFalse(state["releaseOwned"])
        self.assertEqual(state["nativeSlots"], 1)

    def test_other_bundle_url_is_not_the_owned_instance(self):
        self.assertFalse(self.case("url-mismatch")["releaseOwned"])

    def test_other_uid_is_not_the_owned_instance(self):
        self.assertFalse(self.case("uid-mismatch")["releaseOwned"])

    def test_unknown_old_identity_does_not_authorize_discarding_owned_state(self):
        self.assertFalse(self.case("unknown-old")["releaseOwned"])

    def test_private_pid_cannot_substitute_for_missing_real_identity(self):
        state = self.case("private-without-public")
        self.assertFalse(state["currentKnown"])
        self.assertFalse(state["canHide"])
        self.assertFalse(state["releaseOwned"])
        self.assertEqual(state["nativeSlots"], 1)

    def test_successor_exit_keeps_persistent_pin_recovery_until_module_cleanup(self):
        state = self.case("generation-exit-unload")
        self.assertTrue(state["recoveryHeldAcrossGeneration"])
        self.assertEqual(state["successorSlots"], 1)
        self.assertEqual(state["inactiveSlotsAfterUnload"], 1)

if __name__ == "__main__":
    unittest.main()
