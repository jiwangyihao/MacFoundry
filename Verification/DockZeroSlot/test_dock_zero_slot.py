"""Deterministic boundary tests for DockZeroSlot (never attaches to or restarts Dock)."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import dock_zero_slot as dzs


def _dock(dock_pid, present, app_n, total_n, width, mini=0, slot_w=68.0):
    return {
        "dockPid": dock_pid,
        "slotPresent": present,
        "matchedTileCount": 1 if present else 0,
        "matchedTiles": ([{"frame": {"width": slot_w}}] if present else []),
        "applicationTileCount": app_n,
        "totalTileCount": total_n,
        "minimizedWindowTileCount": mini,
        "axListFrame": {"width": width},
    }


def make_valid_5_states(dock_pid=719, n0=13, total0=16, w0=1066.0, w_collapsed=998.0):
    d0 = _dock(dock_pid, True, n0, total0, w0)
    d1 = _dock(dock_pid, False, n0 - 1, total0 - 1, w_collapsed)
    d2 = _dock(dock_pid, True, n0, total0, w0)
    d3a = _dock(dock_pid, True, n0, total0 + 1, w0 + 68.0, mini=1)
    d3b_pre = _dock(dock_pid, True, n0, total0, w0)
    d3b = _dock(dock_pid, False, n0 - 1, total0 - 1, w_collapsed)
    d4 = _dock(dock_pid, True, n0, total0, w0)
    return {
        "state0_before_load": {"observer": {"decision": "hide", "reason": "no_current_windows"}, "dock": d0},
        "state1_loaded_collapsed": {
            "observer": {"decision": "hide", "reason": "no_current_windows"},
            "dockBefore": copy.deepcopy(d0),
            "apply": {"returnCode": 0, "data": {"action": "hidden", "changed": True, "tilesBefore": total0, "tilesAfter": total0 - 1}},
            "dock": d1,
        },
        "state2_window_open_restored": {
            "observer": {"decision": "show", "reason": "normal_on_current_desktop"},
            "dockBefore": copy.deepcopy(d1),
            "apply": {"returnCode": 0, "data": {"action": "restored", "changed": True, "tilesBefore": total0 - 1, "tilesAfter": total0}},
            "dock": d2,
        },
        "state3a_minimized_kept": {
            "observer": {"decision": "show", "reason": "minimized_on_known_home"},
            "dock": d3a,
        },
        "state3b_closed_collapsed_again": {
            "observer": {"decision": "hide", "reason": "no_current_windows"},
            "dockBefore": d3b_pre,
            "apply": {"returnCode": 0, "data": {"action": "hidden", "changed": True, "tilesBefore": total0, "tilesAfter": total0 - 1}},
            "dock": d3b,
        },
        "state4_unloaded_restored": {
            "fixture": {"running": True, "windowCount": 0},
            "dockBefore": copy.deepcopy(d3b),
            "dock": d4,
        },
    }


def valid_uninstall():
    return {
        "uninstalled": True,
        "hooksDetached": True,
        "dlcloseAttempted": True,
        "dlcloseReturn": 0,
        "stillResidentAfterDlclose": False,
        "moduleUninstall": {"returnCode": 0, "data": {"restoredCount": 1, "stashedRemaining": 0, "barrierOk": True}},
    }


class FailSafePolicyBoundaries(unittest.TestCase):
    def test_unknown_show_pinned_and_out_of_scope_never_hide(self):
        # Only decision=='hide' + explicitly unpinned + in-scope may hide.
        self.assertTrue(dzs.should_hide_slot("hide", False, "com.example.App", ""))
        self.assertTrue(dzs.should_hide_slot("hide", False, "com.extensionworkbench.ZeroSlotFixture",
                                             "com.extensionworkbench.ZeroSlotFixture"))
        for case, args in (
            ("show_unpinned", ("show", False, "com.example.App", "")),
            ("unknown_unpinned", ("unknown", False, "com.example.App", "")),
            ("none_decision", (None, False, "com.example.App", "")),
            ("garbage_decision", ("maybe", False, "com.example.App", "")),
            ("pinned_hide", ("hide", True, "com.microsoft.edgemac", "")),
            ("unknown_pinned_state", ("hide", None, "com.microsoft.edgemac", "")),
            ("out_of_scope_wechat", ("hide", False, "com.tencent.xinWeChat", "com.extensionworkbench.ZeroSlotFixture")),
            ("empty_bundle", ("hide", False, "", "")),
        ):
            with self.subTest(case=case):
                self.assertFalse(dzs.should_hide_slot(*args))

    def test_normalize_observer_decision_fails_safe_to_unknown(self):
        self.assertEqual(dzs.normalize_observer_decision({"decision": "hide"}), "hide")
        self.assertEqual(dzs.normalize_observer_decision({"decision": "show"}), "show")
        self.assertEqual(dzs.normalize_observer_decision({"decision": "unknown"}), "unknown")
        for bad in (None, {}, {"decision": ""}, {"decision": "unexpected"}, "hide"):
            with self.subTest(bad=bad):
                self.assertEqual(dzs.normalize_observer_decision(bad), "unknown")


class ApprovalGateBoundaries(unittest.TestCase):
    def test_missing_opt_in_wrong_sha_or_missing_dylib_never_attaches_and_isolates_output(self):
        script = Path(dzs.__file__).resolve()
        probe_sha = hashlib.sha256(dzs.PROBE.read_bytes()).hexdigest()
        before_out = sorted(p.name for p in dzs.OUT.iterdir()) if dzs.OUT.exists() else []
        with tempfile.TemporaryDirectory() as tmpdir:
            dummy_dylib = Path(tmpdir) / "dummy_arm64e.dylib"
            dummy_dylib.write_bytes(b"placeholder")
            dummy_sha = hashlib.sha256(dummy_dylib.read_bytes()).hexdigest()
            missing_dylib = Path(tmpdir) / "missing.dylib"
            cases = [
                ("no_opt_in", ["--approve-probe-sha256", probe_sha, "--approve-dylib-sha256", dummy_sha, "--dylib-path", str(dummy_dylib)]),
                ("wrong_probe_sha", ["--owner-opt-in", "--approve-probe-sha256", "0" * 64, "--approve-dylib-sha256", dummy_sha, "--dylib-path", str(dummy_dylib)]),
                ("wrong_dylib_sha", ["--owner-opt-in", "--approve-probe-sha256", probe_sha, "--approve-dylib-sha256", "1" * 64, "--dylib-path", str(dummy_dylib)]),
                ("missing_dylib", ["--owner-opt-in", "--approve-probe-sha256", probe_sha, "--approve-dylib-sha256", dummy_sha, "--dylib-path", str(missing_dylib)]),
                ("wrong_target_in_5_state", ["--owner-opt-in", "--approve-probe-sha256", probe_sha, "--approve-dylib-sha256", dummy_sha, "--dylib-path", str(dummy_dylib), "--target-bundle-id", "com.tencent.xinWeChat"]),
            ]
            for name, arguments in cases:
                with self.subTest(case=name):
                    out_dir = Path(tmpdir) / name
                    res = subprocess.run(
                        [sys.executable, str(script), "--output-dir", str(out_dir), *arguments],
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(res.returncode, 1, res.stderr)
                    evidence = json.loads(res.stdout)
                    self.assertTrue(Path(evidence["evidenceFile"]).resolve().is_relative_to(out_dir.resolve()))
                    self.assertFalse(evidence["completed"])
                    self.assertEqual(evidence["failure"]["stage"], "diagnostic-approval")
                    self.assertEqual(evidence["worker"]["attachAttempts"], 0)
                    self.assertEqual(evidence["worker"]["scriptLoadAttempts"], 0)
                    self.assertEqual(evidence["worker"]["dlopenAttempts"], 0)
                    self.assertFalse(evidence["recovery"]["attempted"])
                    self.assertNotIn("before", evidence)
        after_out = sorted(p.name for p in dzs.OUT.iterdir()) if dzs.OUT.exists() else []
        self.assertEqual(after_out, before_out)


class FiveStateAndUnloadBoundaries(unittest.TestCase):
    def test_valid_5_state_true_collapse_and_unload_restore_passes(self):
        metrics = dzs.verify_5_state_transitions(
            make_valid_5_states(), 719, valid_uninstall(),
            {"rejected": True, "error": "script has been destroyed"}, True,
        )
        self.assertEqual(metrics["baselineTileCount"], 13)
        self.assertEqual(metrics["collapsedTileCount"], 12)
        self.assertEqual(metrics["state1WidthShrinkPx"], 68.0)
        self.assertEqual(metrics["state3bWidthShrinkPx"], 68.0)

    def test_opacity_only_fake_hide_and_incomplete_unload_must_fail(self):
        # 1. Opacity-only hide leaves width == W0 -> MUST FAIL.
        s = make_valid_5_states()
        s["state1_loaded_collapsed"]["dock"]["axListFrame"]["width"] = 1066.0
        with self.assertRaises(RuntimeError):
            dzs.verify_5_state_transitions(s, 719, valid_uninstall(), {"rejected": True}, True)

        # 2. State 1 fails to remove slot or reduce tileCount -> MUST FAIL.
        s = make_valid_5_states()
        s["state1_loaded_collapsed"]["dock"]["applicationTileCount"] = 13
        with self.assertRaises(RuntimeError):
            dzs.verify_5_state_transitions(s, 719, valid_uninstall(), {"rejected": True}, True)

        # 3. State 4 unload fails to restore slot while still 0 windows -> MUST FAIL.
        s = make_valid_5_states()
        s["state4_unloaded_restored"]["dock"]["slotPresent"] = False
        with self.assertRaises(RuntimeError):
            dzs.verify_5_state_transitions(s, 719, valid_uninstall(), {"rejected": True}, True)

        # 4. Dock PID changed (restarted) -> MUST FAIL.
        s = make_valid_5_states()
        s["state3b_closed_collapsed_again"]["dock"]["dockPid"] = 999
        with self.assertRaises(RuntimeError):
            dzs.verify_5_state_transitions(s, 719, valid_uninstall(), {"rejected": True}, True)

        # 5. Unload left hooks attached, dylib resident, stash non-empty, or post-unload RPC alive -> MUST FAIL.
        for name, un_patch, rpc, detached in (
            ("hooks_not_detached", {"hooksDetached": False}, {"rejected": True}, True),
            ("dylib_still_resident", {"stillResidentAfterDlclose": True}, {"rejected": True}, True),
            ("stash_remaining", {"moduleUninstall": {"data": {"stashedRemaining": 1, "barrierOk": True}}}, {"rejected": True}, True),
            ("rpc_not_rejected", {}, {"rejected": False}, True),
            ("session_not_detached", {}, {"rejected": True}, False),
        ):
            with self.subTest(case=name), self.assertRaises(RuntimeError):
                un = copy.deepcopy(valid_uninstall())
                un.update(un_patch)
                dzs.verify_5_state_transitions(make_valid_5_states(), 719, un, rpc, detached)

    def test_unrelated_app_drift_across_steps_passes_while_opacity_only_still_fails(self):
        # Reproduces M17 join scenario: an unrelated background app adds +1 slot (+68px)
        # between State 3a and State 3b. Real collapse + State 4 restore must PASS.
        s = make_valid_5_states(n0=13, total0=17, w0=1134.0, w_collapsed=1066.0)
        # Unrelated app appeared before State 3b hide: dockBefore is 14 apps / 18 tiles / 1202px,
        # real hide drops it to 13 apps / 17 tiles / 1134px, and State 4 unload restores to 14 / 18 / 1202px.
        s["state3b_closed_collapsed_again"]["dockBefore"] = _dock(719, True, 14, 18, 1202.0)
        s["state3b_closed_collapsed_again"]["apply"]["data"] = {
            "action": "hidden", "changed": True, "tilesBefore": 18, "tilesAfter": 17,
        }
        s["state3b_closed_collapsed_again"]["dock"] = _dock(719, False, 13, 17, 1134.0)
        s["state4_unloaded_restored"]["dockBefore"] = _dock(719, False, 13, 17, 1134.0)
        s["state4_unloaded_restored"]["dock"] = _dock(719, True, 14, 18, 1202.0)

        metrics = dzs.verify_5_state_transitions(
            s, 719, valid_uninstall(), {"rejected": True, "error": "script has been destroyed"}, True,
        )
        self.assertTrue(metrics["unrelatedDriftDetected"])
        self.assertEqual(metrics["state3bWidthShrinkPx"], 68.0)
        self.assertEqual(metrics["state4WidthExpandPx"], 68.0)

        # Also test intra-step drift (+1 unrelated app entering mid-State 3b): real collapse
        # keeps raw width flat (1134 -> 1134) while calibrated shrink is still -68px -> PASS.
        intra = copy.deepcopy(s)
        intra["state3b_closed_collapsed_again"]["dockBefore"] = _dock(719, True, 13, 17, 1134.0)
        intra_metrics = dzs.verify_5_state_transitions(
            intra, 719, valid_uninstall(), {"rejected": True, "error": "script has been destroyed"}, True,
        )
        self.assertTrue(intra_metrics["unrelatedDriftDetected"])
        self.assertEqual(intra_metrics["state3bWidthShrinkPx"], 68.0)

        # Under the exact same +1 unrelated app drift, an opacity-only fake hide in State 3b
        # (width stays 1202px instead of collapsing to 1134px) MUST STILL FAIL.
        fake_opacity = copy.deepcopy(s)
        fake_opacity["state3b_closed_collapsed_again"]["dock"] = _dock(719, False, 13, 17, 1202.0)
        with self.assertRaises(RuntimeError):
            dzs.verify_5_state_transitions(fake_opacity, 719, valid_uninstall(), {"rejected": True}, True)

        # Under intra-step drift, if native DockBar.tiles did not decrement by 1, MUST STILL FAIL.
        fake_native = copy.deepcopy(intra)
        fake_native["state3b_closed_collapsed_again"]["apply"]["data"]["tilesAfter"] = 18
        with self.assertRaises(RuntimeError):
            dzs.verify_5_state_transitions(fake_native, 719, valid_uninstall(), {"rejected": True}, True)

        # Under drift, if State 4 unload fails to expand width by >= 32px, MUST STILL FAIL.
        fake_restore = copy.deepcopy(s)
        fake_restore["state4_unloaded_restored"]["dock"] = _dock(719, True, 14, 18, 1134.0)
        with self.assertRaises(RuntimeError):
            dzs.verify_5_state_transitions(fake_restore, 719, valid_uninstall(), {"rejected": True}, True)



def _graceful_worker(conn):
    import time
    req = conn.recv()
    assert req.get("cmd") == "uninstall-and-detach"
    conn.send({"kind": "result", "state": {"completed": True}})
    conn.close()
    time.sleep(0.08)
    raise SystemExit(0)


class WorkerReapBoundaries(unittest.TestCase):
    def test_finish_and_reap_joins_graceful_exit_without_spurious_sigint(self):
        import io
        import multiprocessing as mp
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe(duplex=True)
        proc = ctx.Process(target=_graceful_worker, args=(child,))
        proc.start()
        child.close()
        evidence = {"worker": {}}
        client = dzs.WorkerClient(proc, parent, 5.0, io.StringIO(), evidence, {})
        sup = client.finish_and_reap(request_uninstall=True)
        proc.close()
        self.assertIsNone(sup["failure"])
        self.assertEqual(sup["workerExitCode"], 0)
        self.assertTrue(sup["workerReaped"])
        self.assertEqual(sup["workerStopActions"], [])
        self.assertTrue(evidence["worker"]["completed"])


class PolicyEngineAndMultiAppBoundaries(unittest.TestCase):
    def test_protected_apps_never_hide_under_all_non_pinned_or_include_override(self):
        import zero_slot_policy as zp
        required_protected = {
            "com.apple.finder", "com.apple.dock", "com.apple.Terminal",
            "com.tencent.xinWeChat", "com.microsoft.edgemac",
            "so.stencil.tern", "com.tern.Tern", "com.tern.app",
            "com.googlecode.iterm2", "com.apple.systempreferences", "com.apple.SystemSettings",
        }
        self.assertTrue(required_protected.issubset(zp.DEFAULT_PROTECTED_BUNDLE_IDS))
        policy_all = zp.build_policy(
            policy_mode="all-non-pinned",
            include_bundle_ids=sorted(required_protected),
        )
        policy_scoped = zp.build_policy(
            policy_mode="scoped",
            include_bundle_ids=sorted(required_protected),
        )
        for mode_name, pol in (("all-non-pinned", policy_all), ("scoped", policy_scoped)):
            for bid in sorted(required_protected):
                with self.subTest(mode=mode_name, bundle=bid):
                    v = pol.evaluate(bid, "hide", is_pinned=False)
                    self.assertFalse(v.allow_hide)
                    self.assertEqual(v.action, "noop")
                    self.assertEqual(v.reason, "protected_bundle")
                    self.assertFalse(dzs.should_hide_slot("hide", False, bid, "", policy=pol))

    def test_blacklist_beats_whitelist_and_policy_file_merges_safely(self):
        import zero_slot_policy as zp
        with tempfile.TemporaryDirectory() as tmpdir:
            pfile = Path(tmpdir) / "policy.json"
            pfile.write_text(json.dumps({
                "policyMode": "scoped",
                "includeBundleIds": ["com.example.AppA", "com.example.AppB", "com.tencent.xinWeChat"],
                "excludeBundleIds": ["com.example.AppB"],
            }))
            pol_scoped = zp.build_policy(policy_file=pfile)
            self.assertTrue(pol_scoped.evaluate("com.example.AppA", "hide", is_pinned=False).allow_hide)
            self.assertFalse(pol_scoped.evaluate("com.example.AppB", "hide", is_pinned=False).allow_hide)
            self.assertEqual(pol_scoped.evaluate("com.example.AppB", "hide", is_pinned=False).reason, "user_excluded")
            self.assertFalse(pol_scoped.evaluate("com.example.AppC", "hide", is_pinned=False).allow_hide)
            self.assertEqual(pol_scoped.evaluate("com.example.AppC", "hide", is_pinned=False).reason, "outside_scoped_include")
            self.assertFalse(pol_scoped.evaluate("com.tencent.xinWeChat", "hide", is_pinned=False).allow_hide)
            # CLI override to all-non-pinned + extra exclude.
            pol_all = zp.build_policy(
                policy_mode="all-non-pinned",
                exclude_bundle_ids=["com.example.AppD"],
                policy_file=pfile,
            )
            self.assertTrue(pol_all.evaluate("com.example.AppC", "hide", is_pinned=False).allow_hide)
            self.assertFalse(pol_all.evaluate("com.example.AppB", "hide", is_pinned=False).allow_hide)
            self.assertFalse(pol_all.evaluate("com.example.AppD", "hide", is_pinned=False).allow_hide)
            self.assertFalse(pol_all.evaluate("com.example.AppC", "show", is_pinned=False).allow_hide)
            self.assertFalse(pol_all.evaluate("com.example.AppC", "unknown", is_pinned=False).allow_hide)
            self.assertFalse(pol_all.evaluate("com.example.AppC", "hide", is_pinned=True).allow_hide)
            self.assertFalse(pol_all.evaluate(":no-bundle:????", "hide", is_pinned=False).allow_hide)

    def test_multi_app_unload_and_spaces_fullscreen_verifiers(self):
        import complex_scenarios as cs
        a_bid, b_bid = cs.FIXTURE_A_BUNDLE, cs.FIXTURE_B_BUNDLE

        def mdock(a_present, b_present, app_n, total_n, width, mini=0):
            matched = int(a_present) + int(b_present)
            return {
                "dockPid": 719,
                "applicationTileCount": app_n,
                "totalTileCount": total_n,
                "minimizedWindowTileCount": mini,
                "matchedTileCount": matched,
                "matchedTiles": [{"frame": {"width": 68.0}}] * matched,
                "axListFrame": {"width": width},
                "bundleSlots": {
                    a_bid: {"slotPresent": a_present, "matchedTileCount": int(a_present)},
                    b_bid: {"slotPresent": b_present, "matchedTileCount": int(b_present)},
                },
            }

        steps = {
            "step1_a_two_windows": {"observerA": {"decision": "show"}, "dock": mdock(True, False, 14, 17, 1134.0)},
            "step2_a_close_w1_keep_w2": {"fixtureA": {"windowCount": 1}, "observerA": {"decision": "show"}, "dock": mdock(True, False, 14, 17, 1134.0)},
            "step3_a_minimize_w2_keep": {"observerA": {"decision": "show"}, "dock": mdock(True, False, 14, 18, 1202.0, mini=1)},
            "step4_a_close_w2_collapse": {
                "observerA": {"decision": "hide"},
                "dockBefore": mdock(True, False, 14, 17, 1134.0),
                "dock": mdock(False, False, 13, 16, 1066.0),
            },
            "step5_b_open_while_a_collapsed": {"observerB": {"decision": "show"}, "dock": mdock(False, True, 14, 17, 1134.0)},
            "step6_b_close_both_collapsed": {
                "observerB": {"decision": "hide"},
                "dockBefore": mdock(False, True, 14, 17, 1134.0),
                "dock": mdock(False, False, 13, 16, 1066.0),
                "status": {"data": {"stashedCount": 2, "stashedBundles": [a_bid, b_bid]}},
            },
            "step7_unload_restores_both": {
                "fixtureA": {"running": True, "windowCount": 0},
                "fixtureB": {"running": True, "windowCount": 0},
                "dockBefore": mdock(False, False, 13, 16, 1066.0),
                "dock": mdock(True, True, 15, 18, 1202.0),
            },
        }
        un_dual = copy.deepcopy(valid_uninstall())
        un_dual["moduleUninstall"]["data"]["restoredCount"] = 2
        m = cs.verify_complex_nondisruptive_metrics(
            steps, 719, un_dual, {"rejected": True, "error": "script has been destroyed"}, True, dzs.verify_post_unload_rpc,
        )
        self.assertEqual(m["step4ACollapsePx"], 68.0)
        self.assertEqual(m["step6BCollapsePx"], 68.0)
        self.assertEqual(m["step7DualRestorePx"], 136.0)

        # Partial restore (only 1 of 2 apps restored on unload) MUST FAIL.
        bad_restore = copy.deepcopy(steps)
        bad_restore["step7_unload_restores_both"]["dock"] = mdock(True, False, 14, 17, 1134.0)
        with self.assertRaises(RuntimeError):
            cs.verify_complex_nondisruptive_metrics(bad_restore, 719, un_dual, {"rejected": True}, True, dzs.verify_post_unload_rpc)

        # Fullscreen + Cross-Space verifier check.
        sp_steps = {
            "space1_a_on_space_a": {"observerA": {"decision": "show"}, "dock": mdock(True, False, 14, 17, 1134.0)},
            "space2_b_collapsed": {
                "observerA": {"decision": "hide"},
                "dockBefore": mdock(True, False, 14, 17, 1134.0),
                "dock": mdock(False, False, 13, 16, 1066.0),
            },
            "space3_return_a_restored": {
                "observerA": {"decision": "show"},
                "dockBefore": mdock(False, False, 13, 16, 1066.0),
                "dock": mdock(True, False, 14, 17, 1134.0),
            },
            "space4_temp_b_removed": {"originalTopology": [1], "finalTopology": [1]},
            "fs1_both_open_on_a": {
                "observerA": {"decision": "show"}, "observerB": {"decision": "show"},
                "dock": mdock(True, True, 15, 18, 1202.0),
            },
            "fs2_a_fullscreen_b_hidden": {
                "observerA": {"decision": "show"}, "observerB": {"decision": "hide"},
                "status": {"data": {"presentAppBundles": ["com.apple.finder", "com.tencent.xinWeChat", a_bid], "stashedBundles": [b_bid]}},
            },
            "fs3_exit_fullscreen_both_restored": {
                "observerA": {"decision": "show"}, "observerB": {"decision": "show"},
                "dock": mdock(True, True, 15, 18, 1202.0),
                "status": {"data": {"stashedCount": 0, "stashedBundles": []}},
            },
            "fs4_unloaded": {"originalTopology": [1], "finalTopology": [1]},
        }
        un_fs = copy.deepcopy(valid_uninstall())
        un_fs["moduleUninstall"]["data"]["restoredCount"] = 0
        sm = cs.verify_spaces_fullscreen_metrics(
            sp_steps, 719, un_fs, {"rejected": True, "error": "script has been destroyed"}, True, dzs.verify_post_unload_rpc,
        )
        self.assertTrue(sm["fullscreenDockBarPresentA"] and sm["fullscreenDockBarStashedB"])

        # If WeChat were stashed or topology drifted during fullscreen -> MUST FAIL.
        bad_fs = copy.deepcopy(sp_steps)
        bad_fs["fs2_a_fullscreen_b_hidden"]["status"]["data"]["stashedBundles"] = [b_bid, "com.tencent.xinWeChat"]
        with self.assertRaises(RuntimeError):
            cs.verify_spaces_fullscreen_metrics(bad_fs, 719, un_fs, {"rejected": True}, True, dzs.verify_post_unload_rpc)
        bad_topo = copy.deepcopy(sp_steps)
        bad_topo["fs4_unloaded"]["finalTopology"] = [1, 2]
        with self.assertRaises(RuntimeError):
            cs.verify_spaces_fullscreen_metrics(bad_topo, 719, un_fs, {"rejected": True}, True, dzs.verify_post_unload_rpc)


class DebouncerAndSoakBoundaries(unittest.TestCase):
    def test_asymmetric_debouncer_cancels_rapid_oscillation_and_commits_after_250ms(self):
        import zero_slot_policy as zp
        now = [100.0]
        deb = zp.AsymmetricHideDebouncer(hide_debounce_ms=250.0, clock=lambda: now[0])
        bid = "com.extensionworkbench.ZeroSlotFixture"

        # 8 rapid 60ms hide->show oscillations (<250ms) MUST emit 0 hide_now.
        for _ in range(8):
            a_hide = deb.feed(bid, "hide")
            self.assertEqual(a_hide.action, "pending_hide")
            self.assertTrue(deb.is_pending(bid))
            now[0] += 0.060
            self.assertEqual(deb.flush_due(), [])
            a_show = deb.feed(bid, "show")
            self.assertEqual(a_show.action, "cancelled_hide")
            self.assertTrue(a_show.cancelled_pending)
            self.assertFalse(deb.is_pending(bid))
            self.assertFalse(deb.is_hidden(bid))
            now[0] += 0.040
        self.assertEqual(deb.cancelled_hides, 8)
        self.assertEqual(deb.committed_hides, 0)

        # Sustained hide: still pending at 249ms, commits at 250ms.
        a0 = deb.feed(bid, "hide")
        self.assertEqual(a0.action, "pending_hide")
        now[0] += 0.249
        self.assertEqual(deb.flush_due(), [])
        self.assertFalse(deb.is_hidden(bid))
        now[0] += 0.002
        due = deb.flush_due()
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0].action, "hide_now")
        self.assertEqual(due[0].bundle_id, bid)
        self.assertTrue(deb.is_hidden(bid))
        self.assertEqual(deb.committed_hides, 1)

    def test_show_and_cmd_h_unknown_restore_immediately_in_0ms_and_never_hide(self):
        import zero_slot_policy as zp
        now = [50.0]
        deb = zp.AsymmetricHideDebouncer(hide_debounce_ms=250.0, clock=lambda: now[0])
        bid = "com.apple.TextEdit"

        # Unknown (Cmd+H) while visible never schedules hide even after >400ms.
        a_u = deb.feed(bid, "unknown")
        self.assertEqual(a_u.action, "noop")
        now[0] += 0.5
        self.assertEqual(deb.flush_due(), [])
        self.assertFalse(deb.is_hidden(bid))

        # Unknown (Cmd+H) during pending hide cancels in 0ms with 0 hideOps.
        deb.feed(bid, "hide")
        now[0] += 0.100
        a_cancel = deb.feed(bid, "unknown")
        self.assertEqual(a_cancel.action, "cancelled_hide")
        self.assertTrue(a_cancel.cancelled_pending)
        now[0] += 0.5
        self.assertEqual(deb.flush_due(), [])
        self.assertEqual(deb.committed_hides, 0)

        # Already hidden -> show restores in 0ms (no clock advance).
        deb.feed(bid, "hide")
        now[0] += 0.260
        self.assertEqual(len(deb.flush_due()), 1)
        self.assertTrue(deb.is_hidden(bid))
        a_res = deb.feed(bid, "show")
        self.assertEqual(a_res.action, "restore_now")
        self.assertFalse(deb.is_hidden(bid))

        # Already hidden -> unknown (Cmd+H / census unreadable) ALSO restores in 0ms.
        deb.feed(bid, "hide")
        now[0] += 0.260
        deb.flush_due()
        self.assertTrue(deb.is_hidden(bid))
        a_res_u = deb.feed(bid, "unknown")
        self.assertEqual(a_res_u.action, "restore_now")
        self.assertFalse(deb.is_hidden(bid))
        self.assertEqual(deb.immediate_restores, 2)

        # App exit forget() clears pending/hidden cleanly without false restore.
        deb.feed(bid, "hide")
        deb.forget(bid)
        now[0] += 0.5
        self.assertEqual(deb.flush_due(), [])
        self.assertFalse(deb.is_hidden(bid))
        self.assertFalse(deb.is_pending(bid))

    def test_everyday_edges_and_soak_verifier_boundaries(self):
        import everyday_soak as es
        a_bid, te_bid = es.FIXTURE_A_BUNDLE, es.TEXTEDIT_BUNDLE

        def sdock(bid, present, app_n, total_n, width):
            return {
                "dockPid": 14477,
                "applicationTileCount": app_n,
                "totalTileCount": total_n,
                "minimizedWindowTileCount": 0,
                "matchedTileCount": int(present),
                "matchedTiles": ([{"frame": {"width": 68.0}}] if present else []),
                "axListFrame": {"width": width},
                "bundleSlots": {bid: {"slotPresent": present, "matchedTileCount": int(present)}},
            }

        edge_steps = {
            "edge1_cmd_h_zero_false_hide": {
                "observerHidden": {"decision": "unknown"},
                "dockHidden": sdock(a_bid, True, 11, 14, 930.0),
                "hideOpsDeltaDuringCmdH": 0,
                "observerUnhidden": {"decision": "show"},
                "dockUnhidden": sdock(a_bid, True, 11, 14, 930.0),
            },
            "edge2_rapid_debounce_zero_flicker": {
                "rapidCycleCount": 8,
                "hideOpsDeltaDuringRapid": 0,
                "dockAfterRapid": sdock(a_bid, True, 11, 14, 930.0),
                "dockBeforeCollapse": sdock(a_bid, True, 11, 14, 930.0),
                "dockCollapsed": sdock(a_bid, False, 10, 13, 862.0),
            },
            "edge3_hidden_quit_and_relaunch": {
                "oldPid": 50001, "newPid": 50099,
                "dropOpsDelta": 1,
                "statusAfterQuit": {"data": {"stashedCount": 0, "dropOps": 1}},
                "dockAfterQuit": sdock(a_bid, False, 10, 13, 862.0),
                "dockRelaunched": sdock(a_bid, True, 11, 14, 930.0),
                "dockBeforeRecollapse": sdock(a_bid, True, 11, 14, 930.0),
                "dockRecollapsed": sdock(a_bid, False, 10, 13, 862.0),
            },
            "edge4_real_textedit": {
                "dockOpen": sdock(te_bid, True, 11, 14, 930.0),
                "observerCmdH": {"decision": "unknown"},
                "hideOpsDeltaDuringCmdH": 0,
                "dockCmdH": sdock(te_bid, True, 11, 14, 930.0),
                "dockBeforeCollapse": sdock(te_bid, True, 11, 14, 930.0),
                "dockCollapsed": sdock(te_bid, False, 10, 13, 862.0),
                "dockBeforeUnload": sdock(te_bid, False, 10, 13, 862.0),
                "dockAfterUnload": sdock(te_bid, True, 11, 14, 930.0),
            },
        }
        m = es.verify_everyday_edges_metrics(
            edge_steps, 14477, valid_uninstall(), {"rejected": True}, True, dzs.verify_post_unload_rpc,
        )
        self.assertEqual(m["edge2RapidHideOpsDelta"], 0)
        self.assertEqual(m["edge4TextEditCollapsePx"], 68.0)
        self.assertEqual(m["edge4TextEditUnloadRestorePx"], 68.0)

        # Cmd+H leak, rapid flicker, missing dead-slot drop, or TextEdit false hide MUST FAIL.
        for name, mutate in (
            ("cmd_h_leaked_hide", lambda s: s["edge1_cmd_h_zero_false_hide"].__setitem__("hideOpsDeltaDuringCmdH", 1)),
            ("rapid_leaked_hide", lambda s: s["edge2_rapid_debounce_zero_flicker"].__setitem__("hideOpsDeltaDuringRapid", 1)),
            ("dead_slot_not_dropped", lambda s: s["edge3_hidden_quit_and_relaunch"].__setitem__("dropOpsDelta", 0)),
            ("textedit_cmd_h_hidden", lambda s: s["edge4_real_textedit"].__setitem__("dockCmdH", sdock(te_bid, False, 10, 13, 862.0))),
        ):
            with self.subTest(case=name), self.assertRaises(RuntimeError):
                bad = copy.deepcopy(edge_steps)
                mutate(bad)
                es.verify_everyday_edges_metrics(bad, 14477, valid_uninstall(), {"rejected": True}, True, dzs.verify_post_unload_rpc)

        # Soak verifier checks.
        samples = [
            {
                "sample": i + 1, "elapsedSec": float(i * 5),
                "controller": {"pid": 100, "rssMB": 28.0 + i * 0.1, "cpuPct": 0.5},
                "worker": {"pid": 101, "rssMB": 32.0 + i * 0.1, "cpuPct": 0.8},
                "spaceObserver": {"pid": 200 if i < 6 else 201, "rssMB": 14.0, "cpuPct": 0.3, "restartCount": 0 if i < 6 else 1},
                "dock": {"pid": 14477, "rssMB": 72.0 + i * 0.1, "cpuPct": 1.0, "axResponsive": True, "axError": 0, "protectedStashed": []},
            }
            for i in range(13)
        ]
        soak = {
            "durationSec": 60.2,
            "samples": samples,
            "rounds": [{"round": r} for r in range(1, 6)],
            "observerRestartEvents": [{"oldPid": 200, "newPid": 201, "recoveryDurationMs": 320.5}],
            "postRecoveryVerified": True,
        }
        un_soak = copy.deepcopy(valid_uninstall())
        un_soak["moduleUninstall"]["data"].update({"restoredCount": 0, "hideOps": 5, "restoreOps": 3, "dropOps": 2})
        sm = es.verify_soak_metrics(soak, 14477, 60.0, un_soak, {"rejected": True}, True, dzs.verify_post_unload_rpc)
        self.assertEqual(sm["observerRestartCount"], 1)
        self.assertEqual(sm["axResponseRatePct"], 100.0)

        for name, mutate in (
            ("no_observer_restart", lambda s: s["observerRestartEvents"].clear()),
            ("slow_observer_recovery", lambda s: s["observerRestartEvents"][0].__setitem__("recoveryDurationMs", 2500.0)),
            ("ax_error", lambda s: s["samples"][4]["dock"].__setitem__("axError", -25204)),
            ("dock_pid_changed", lambda s: s["samples"][5]["dock"].__setitem__("pid", 99999)),
            ("rss_leak", lambda s: s["samples"][-1]["dock"].__setitem__("rssMB", 120.0)),
            ("protected_stashed", lambda s: s["samples"][2]["dock"].__setitem__("protectedStashed", ["com.tencent.xinWeChat"])),
        ):
            with self.subTest(case=name), self.assertRaises(RuntimeError):
                bad = copy.deepcopy(soak)
                mutate(bad)
                es.verify_soak_metrics(bad, 14477, 60.0, un_soak, {"rejected": True}, True, dzs.verify_post_unload_rpc)

    def test_debounced_controller_cancels_aliased_hide_via_live_onscreen_probe(self):
        import everyday_soak as es
        import zero_slot_policy as zp

        bid = "com.extensionworkbench.ZeroSlotFixture"
        now = [200.0]
        live = [set([bid])]

        class _FakeClient:
            def __init__(self):
                self.calls = []

            def call(self, payload):
                self.calls.append(payload)
                return {"data": {"action": "hidden" if payload.get("decision") == "hide" else "restored"}}

        class _FakeObserver:
            restart_count = 0
            latest = {}

            def drain_events(self, wait_timeout=0.0):
                return []

        pol = zp.build_policy(policy_mode="all-non-pinned")
        deb = zp.AsymmetricHideDebouncer(hide_debounce_ms=250.0, clock=lambda: now[0])
        cli = _FakeClient()
        ctrl = es.DebouncedSlotController(cli, _FakeObserver(), pol, deb, onscreen_bundles_probe=lambda: set(live[0]))

        # Observer emitted hide (aliased during rapid cycle or close animation), while window is still onscreen.
        ctrl.process_record({"bundle": bid, "decision": "hide", "reason": "no_current_windows"})
        self.assertTrue(deb.is_pending(bid))
        now[0] += 0.260
        ctrl.flush_due()
        self.assertEqual(ctrl.hide_calls, 0)
        self.assertEqual(ctrl.live_probe_cancels, 1)
        self.assertEqual(deb.deferred_hides, 1)
        self.assertTrue(deb.is_pending(bid))
        self.assertFalse(deb.is_hidden(bid))

        # Once onscreen window disappears (no second observer hide needed), commits after full 250ms silence.
        live[0] = set()
        now[0] += 0.200
        ctrl.flush_due()
        self.assertEqual(ctrl.hide_calls, 0)
        now[0] += 0.060
        ctrl.flush_due()
        self.assertEqual(ctrl.hide_calls, 1)
        self.assertTrue(deb.is_hidden(bid))

        # If show arrives while deferred, cleanly cancels with 0 extra hideOps.
        ctrl.process_record({"bundle": bid, "decision": "show", "reason": "normal_on_current_desktop"})
        live[0] = {bid}
        ctrl.process_record({"bundle": bid, "decision": "hide", "reason": "no_current_windows"})
        now[0] += 0.260
        ctrl.flush_due()
        self.assertEqual(ctrl.hide_calls, 1)
        ctrl.process_record({"bundle": bid, "decision": "show", "reason": "normal_on_current_desktop"})
        self.assertEqual(deb.cancelled_hides, 1)
        self.assertFalse(deb.is_pending(bid))

if __name__ == "__main__":
    unittest.main()
