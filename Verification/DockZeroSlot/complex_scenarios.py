"""Complex desktop verification runners for DockZeroSlot (M4A-1 + M4B-2).

1. verify-complex-nondisruptive: same-app multi-window (open w1+w2, close w1 keep w2,
   minimize w2, close w2 collapse) + dual independent unpinned apps (A & B) under
   --policy-mode all-non-pinned with protected exclusions verified untouched.
2. verify-spaces-fullscreen: cross-Space hide/restore via Mission Control + native
   fullscreen A=show / B=hide inside DockBar, with unconditional try/finally cleanup.
"""
import json
import multiprocessing as mp
from pathlib import Path
import sys
import time

import dock_identity as base
import mc_spaces
from zero_slot_policy import DEFAULT_PROTECTED_BUNDLE_IDS, normalize_observer_decision

FIXTURE_A_APP = "ZeroSlotFixture"
FIXTURE_B_APP = "ZeroSlotFixtureB"
FIXTURE_A_BUNDLE = "com.extensionworkbench.ZeroSlotFixture"
FIXTURE_B_BUNDLE = "com.extensionworkbench.ZeroSlotFixtureB"


def run_fixture_cmd(ctl_path, app_name, action, directory, label, extra_args=(), timeout=20):
    cmd = [sys.executable, str(ctl_path), "--app", app_name, action, *extra_args]
    res = base.command(cmd, directory, label, timeout=timeout)
    base.require(res.returncode == 0,
                 f"{app_name} {action} failed ({res.returncode}): {res.stderr.strip()} {res.stdout.strip()}")
    lines = [ln for ln in res.stdout.strip().splitlines() if ln.strip()]
    return json.loads(lines[-1])


def inspect_dock_bundles(inspector_bin, bundle_ids, directory, label):
    cmd = [str(inspector_bin)]
    for bid in bundle_ids:
        cmd.extend(["--bundle-id", bid])
    cmd.extend(["--summary", "--compact"])
    res = base.command(cmd, directory, label, timeout=5)
    base.require(res.returncode == 0, f"{label}: DockTileInspector exited {res.returncode}: {res.stderr.strip()}")
    return json.loads(res.stdout)


def wait_for_dock_bundles(inspector_bin, bundle_ids, directory, label, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    last = None
    prev_width = None
    stable_hits = 0
    idx = 0
    while True:
        idx += 1
        last = inspect_dock_bundles(inspector_bin, bundle_ids, directory, f"{label}-poll{idx}")
        width = last.get("axListFrame", {}).get("width")
        if predicate(last):
            if prev_width is not None and width == prev_width:
                stable_hits += 1
            else:
                stable_hits = 1
            prev_width = width
            if stable_hits >= 2:
                return last
        else:
            stable_hits = 0
            prev_width = width
        if time.monotonic() >= deadline:
            return last
        time.sleep(0.15)


def bundle_slot_present(dock_obs, bundle_id):
    bs = (dock_obs.get("bundleSlots") or {}).get(bundle_id)
    if isinstance(bs, dict):
        return bs.get("slotPresent") is True
    return dock_obs.get("slotPresent") is True


def apply_with_policy(client, policy, bundle_id, obs_record):
    decision = normalize_observer_decision(obs_record)
    verdict = policy.evaluate(bundle_id, decision, is_pinned=False)
    if verdict.action == "noop":
        return {
            "bundleId": bundle_id,
            "decision": decision,
            "verdict": verdict.reason,
            "allowHide": False,
            "applied": False,
        }
    target_filter = bundle_id if policy.policy_mode == "scoped" else ""
    reply = client.call({
        "cmd": "apply",
        "bundleId": bundle_id,
        "decision": "hide" if verdict.action == "hide" else decision,
        "targetFilter": target_filter,
    })
    return {
        "bundleId": bundle_id,
        "decision": decision,
        "verdict": verdict.reason,
        "allowHide": verdict.allow_hide,
        "applied": True,
        "reply": reply,
    }


def audit_protected_apps(status_reply, policy, baseline_present):
    data = (status_reply or {}).get("data") or {}
    stashed = set(data.get("stashedBundles") or [])
    present = set(data.get("presentAppBundles") or [])
    protected_stashed = sorted(stashed & set(DEFAULT_PROTECTED_BUNDLE_IDS))
    base.require(not protected_stashed, f"Protected bundles were stashed: {protected_stashed}")
    tracked_protected = sorted(set(baseline_present) & set(DEFAULT_PROTECTED_BUNDLE_IDS))
    missing_protected = [b for b in tracked_protected if b not in present]
    base.require(not missing_protected, f"Protected bundles disappeared from DockBar.tiles: {missing_protected}")
    policy_checks = {}
    for bid in tracked_protected:
        v = policy.evaluate(bid, "hide", is_pinned=False)
        base.require(v.allow_hide is False and v.reason == "protected_bundle",
                     f"Policy failed to protect {bid}: {v}")
        policy_checks[bid] = {"allowHide": v.allow_hide, "reason": v.reason, "presentInDockBar": True}
    return {
        "trackedProtectedBundles": tracked_protected,
        "protectedStashed": protected_stashed,
        "policyChecks": policy_checks,
    }


def _calibrated_multi_delta(before_dock, after_dock, expected_target_delta, fallback_slot_w=68.0):
    b_app = before_dock["applicationTileCount"]
    a_app = after_dock["applicationTileCount"]
    b_tot = before_dock.get("totalTileCount", b_app + before_dock.get("minimizedWindowTileCount", 0))
    a_tot = after_dock.get("totalTileCount", a_app + after_dock.get("minimizedWindowTileCount", 0))
    b_match = before_dock["matchedTileCount"]
    a_match = after_dock["matchedTileCount"]
    b_w = float(before_dock["axListFrame"]["width"])
    a_w = float(after_dock["axListFrame"]["width"])
    slot_w = fallback_slot_w
    for d in (before_dock, after_dock):
        mt = d.get("matchedTiles") or []
        if mt and isinstance(mt[0], dict):
            fw = mt[0].get("frame", {}).get("width")
            if isinstance(fw, (int, float)) and fw > 0:
                slot_w = float(fw)
                break
    delta_other_total = (a_tot - a_match) - (b_tot - b_match)
    delta_other_app = (a_app - a_match) - (b_app - b_match)
    raw_delta = a_w - b_w
    calibrated = raw_delta - (delta_other_total * slot_w)
    base.require(a_match - b_match == expected_target_delta,
                 f"matchedTileCount delta {a_match - b_match} != expected {expected_target_delta}")
    return {
        "beforeWidthPx": b_w,
        "afterWidthPx": a_w,
        "rawWidthDeltaPx": round(raw_delta, 2),
        "deltaOtherApps": delta_other_app,
        "deltaOtherTiles": delta_other_total,
        "slotWidthPx": slot_w,
        "calibratedTargetWidthDeltaPx": round(calibrated, 2),
    }


def verify_complex_nondisruptive_metrics(steps, expected_dock_pid, uninstall_info, post_unload_rpc, session_detached, verify_post_unload_rpc):
    req_keys = (
        "step1_a_two_windows", "step2_a_close_w1_keep_w2", "step3_a_minimize_w2_keep",
        "step4_a_close_w2_collapse", "step5_b_open_while_a_collapsed",
        "step6_b_close_both_collapsed", "step7_unload_restores_both",
    )
    for k in req_keys:
        base.require(k in steps and isinstance(steps[k], dict), f"Missing complex step: {k}")
        for dk in ("dockBefore", "dock"):
            if dk in steps[k] and isinstance(steps[k][dk], dict):
                base.require(steps[k][dk].get("dockPid") == expected_dock_pid,
                             f"{k}.{dk}: Dock PID drifted")

    s1 = steps["step1_a_two_windows"]
    base.require(normalize_observer_decision(s1.get("observerA")) == "show", "Step 1 observerA must be show")
    base.require(bundle_slot_present(s1["dock"], FIXTURE_A_BUNDLE), "Step 1 A must be visible with 2 windows")

    s2 = steps["step2_a_close_w1_keep_w2"]
    base.require(s2["fixtureA"].get("windowCount") == 1, "Step 2 A must still have 1 open window (w2)")
    base.require(normalize_observer_decision(s2.get("observerA")) == "show", "Step 2 observerA must stay show")
    base.require(bundle_slot_present(s2["dock"], FIXTURE_A_BUNDLE), "Step 2 A must NOT hide while w2 is still open")

    s3 = steps["step3_a_minimize_w2_keep"]
    base.require(normalize_observer_decision(s3.get("observerA")) == "show", "Step 3 observerA must stay show on minimize")
    base.require(bundle_slot_present(s3["dock"], FIXTURE_A_BUNDLE), "Step 3 A must stay visible while minimized")
    base.require(s3["dock"].get("minimizedWindowTileCount", 0) >= 1, "Step 3 minimized window tile missing")

    s4 = steps["step4_a_close_w2_collapse"]
    base.require(normalize_observer_decision(s4.get("observerA")) == "hide", "Step 4 observerA must be hide")
    base.require(not bundle_slot_present(s4["dock"], FIXTURE_A_BUNDLE), "Step 4 A must collapse to zero slot")
    m4 = _calibrated_multi_delta(s4["dockBefore"], s4["dock"], -1)
    base.require((-m4["calibratedTargetWidthDeltaPx"]) >= 32.0,
                 f"Step 4 A collapse width shrink insufficient: {m4}")

    s5 = steps["step5_b_open_while_a_collapsed"]
    base.require(normalize_observer_decision(s5.get("observerB")) == "show", "Step 5 observerB must be show")
    base.require(not bundle_slot_present(s5["dock"], FIXTURE_A_BUNDLE), "Step 5 A must stay collapsed")
    base.require(bundle_slot_present(s5["dock"], FIXTURE_B_BUNDLE), "Step 5 B must stay visible with 1 window")

    s6 = steps["step6_b_close_both_collapsed"]
    base.require(normalize_observer_decision(s6.get("observerB")) == "hide", "Step 6 observerB must be hide")
    base.require(not bundle_slot_present(s6["dock"], FIXTURE_A_BUNDLE), "Step 6 A must remain collapsed")
    base.require(not bundle_slot_present(s6["dock"], FIXTURE_B_BUNDLE), "Step 6 B must also collapse")
    st6 = (s6.get("status") or {}).get("data") or {}
    base.require(st6.get("stashedCount") == 2
                 and set(st6.get("stashedBundles") or []) == {FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE},
                 f"Step 6 expected both A and B stashed: {st6}")
    m6 = _calibrated_multi_delta(s6["dockBefore"], s6["dock"], -1)
    base.require((-m6["calibratedTargetWidthDeltaPx"]) >= 32.0,
                 f"Step 6 B collapse width shrink insufficient: {m6}")

    s7 = steps["step7_unload_restores_both"]
    base.require(s7["fixtureA"].get("running") is True and s7["fixtureA"].get("windowCount") == 0,
                 "Step 7 A must still be running with 0 windows")
    base.require(s7["fixtureB"].get("running") is True and s7["fixtureB"].get("windowCount") == 0,
                 "Step 7 B must still be running with 0 windows")
    base.require(bundle_slot_present(s7["dock"], FIXTURE_A_BUNDLE)
                 and bundle_slot_present(s7["dock"], FIXTURE_B_BUNDLE),
                 "Step 7 unload must restore BOTH A and B slots")
    base.require(isinstance(uninstall_info, dict) and uninstall_info.get("uninstalled") is True
                 and uninstall_info.get("hooksDetached") is True
                 and uninstall_info.get("dlcloseReturn") == 0
                 and uninstall_info.get("stillResidentAfterDlclose") is False,
                 f"Step 7 uninstall/dlclose incomplete: {uninstall_info}")
    mod_un = (uninstall_info.get("moduleUninstall") or {}).get("data") or {}
    base.require(mod_un.get("restoredCount") == 2 and mod_un.get("stashedRemaining") == 0
                 and mod_un.get("barrierOk") is True,
                 f"Step 7 native uninstall must restore both apps cleanly: {mod_un}")
    m7 = _calibrated_multi_delta(s7["dockBefore"], s7["dock"], +2)
    base.require(m7["calibratedTargetWidthDeltaPx"] >= 64.0,
                 f"Step 7 dual restore width expand insufficient (expected ~+136px): {m7}")
    verify_post_unload_rpc(post_unload_rpc)
    base.require(session_detached is True, "Step 7 session must be detached")

    return {
        "step4ACollapsePx": round(-m4["calibratedTargetWidthDeltaPx"], 2),
        "step6BCollapsePx": round(-m6["calibratedTargetWidthDeltaPx"], 2),
        "step7DualRestorePx": m7["calibratedTargetWidthDeltaPx"],
        "transitions": {"step4": m4, "step6": m6, "step7": m7},
    }


def verify_spaces_fullscreen_metrics(steps, expected_dock_pid, uninstall_info, post_unload_rpc, session_detached, verify_post_unload_rpc):
    for k in (
        "space1_a_on_space_a", "space2_b_collapsed", "space3_return_a_restored",
        "space4_temp_b_removed", "fs1_both_open_on_a", "fs2_a_fullscreen_b_hidden",
        "fs3_exit_fullscreen_both_restored", "fs4_unloaded",
    ):
        base.require(k in steps and isinstance(steps[k], dict), f"Missing space/fullscreen step: {k}")

    sp1 = steps["space1_a_on_space_a"]
    base.require(normalize_observer_decision(sp1.get("observerA")) == "show", "Space 1 observerA must be show")
    base.require(bundle_slot_present(sp1["dock"], FIXTURE_A_BUNDLE), "Space 1 A must be visible on Space A")

    sp2 = steps["space2_b_collapsed"]
    base.require(normalize_observer_decision(sp2.get("observerA")) == "hide", "Space 2 observerA must be hide on Space B")
    base.require(not bundle_slot_present(sp2["dock"], FIXTURE_A_BUNDLE), "Space 2 A must collapse on Space B")
    msp2 = _calibrated_multi_delta(sp2["dockBefore"], sp2["dock"], -1)
    base.require((-msp2["calibratedTargetWidthDeltaPx"]) >= 32.0, f"Space 2 collapse shrink insufficient: {msp2}")

    sp3 = steps["space3_return_a_restored"]
    base.require(normalize_observer_decision(sp3.get("observerA")) == "show", "Space 3 observerA must be show back on Space A")
    base.require(bundle_slot_present(sp3["dock"], FIXTURE_A_BUNDLE), "Space 3 A must auto-restore on Space A")
    msp3 = _calibrated_multi_delta(sp3["dockBefore"], sp3["dock"], +1)
    base.require(msp3["calibratedTargetWidthDeltaPx"] >= 32.0, f"Space 3 restore expand insufficient: {msp3}")

    sp4 = steps["space4_temp_b_removed"]
    base.require(sp4.get("originalTopology") == sp4.get("finalTopology"),
                 f"Space 4 topology not restored: {sp4}")

    fs1 = steps["fs1_both_open_on_a"]
    base.require(normalize_observer_decision(fs1.get("observerA")) == "show"
                 and normalize_observer_decision(fs1.get("observerB")) == "show",
                 "FS 1 both A and B must be show on Space A")
    base.require(bundle_slot_present(fs1["dock"], FIXTURE_A_BUNDLE)
                 and bundle_slot_present(fs1["dock"], FIXTURE_B_BUNDLE),
                 "FS 1 both A and B must be visible on Space A")

    fs2 = steps["fs2_a_fullscreen_b_hidden"]
    base.require(normalize_observer_decision(fs2.get("observerA")) == "show", "FS 2 observerA must be show in fullscreen")
    base.require(normalize_observer_decision(fs2.get("observerB")) == "hide", "FS 2 observerB must be hide in A fullscreen")
    st_fs2 = (fs2.get("status") or {}).get("data") or {}
    present_fs2 = set(st_fs2.get("presentAppBundles") or [])
    stashed_fs2 = set(st_fs2.get("stashedBundles") or [])
    base.require(FIXTURE_A_BUNDLE in present_fs2 and FIXTURE_A_BUNDLE not in stashed_fs2,
                 f"FS 2 A must remain in DockBar.tiles during fullscreen: {st_fs2}")
    base.require(FIXTURE_B_BUNDLE not in present_fs2 and FIXTURE_B_BUNDLE in stashed_fs2,
                 f"FS 2 B must be stashed out of DockBar.tiles during A fullscreen: {st_fs2}")
    base.require(not (stashed_fs2 & set(DEFAULT_PROTECTED_BUNDLE_IDS)),
                 f"FS 2 protected bundle stashed: {stashed_fs2}")

    fs3 = steps["fs3_exit_fullscreen_both_restored"]
    base.require(normalize_observer_decision(fs3.get("observerA")) == "show"
                 and normalize_observer_decision(fs3.get("observerB")) == "show",
                 "FS 3 both A and B must be show after exiting fullscreen")
    base.require(bundle_slot_present(fs3["dock"], FIXTURE_A_BUNDLE)
                 and bundle_slot_present(fs3["dock"], FIXTURE_B_BUNDLE),
                 "FS 3 both A and B must be visible in DockTileInspector after exiting fullscreen")
    st_fs3 = (fs3.get("status") or {}).get("data") or {}
    base.require(st_fs3.get("stashedCount") == 0, f"FS 3 stash must be empty after exiting fullscreen: {st_fs3}")

    fs4 = steps["fs4_unloaded"]
    base.require(fs4.get("finalTopology") == fs4.get("originalTopology"),
                 f"FS 4 final topology drifted: {fs4}")
    base.require(isinstance(uninstall_info, dict) and uninstall_info.get("uninstalled") is True
                 and uninstall_info.get("hooksDetached") is True
                 and uninstall_info.get("dlcloseReturn") == 0
                 and uninstall_info.get("stillResidentAfterDlclose") is False,
                 f"FS 4 uninstall/dlclose incomplete: {uninstall_info}")
    mod_un = (uninstall_info.get("moduleUninstall") or {}).get("data") or {}
    base.require(mod_un.get("stashedRemaining") == 0 and mod_un.get("barrierOk") is True,
                 f"FS 4 native uninstall incomplete: {mod_un}")
    verify_post_unload_rpc(post_unload_rpc)
    base.require(session_detached is True, "FS 4 session must be detached")

    for k in ("space1_a_on_space_a", "space2_b_collapsed", "space3_return_a_restored", "fs1_both_open_on_a", "fs3_exit_fullscreen_both_restored"):
        base.require(steps[k]["dock"].get("dockPid") == expected_dock_pid, f"{k}: Dock PID drifted")

    return {
        "spaceBCollapsePx": round(-msp2["calibratedTargetWidthDeltaPx"], 2),
        "spaceARestorePx": msp3["calibratedTargetWidthDeltaPx"],
        "fullscreenDockBarPresentA": True,
        "fullscreenDockBarStashedB": True,
        "topologyRestored": True,
    }


def _build_all_non_pinned_policy_with_preexisting_excludes(base_policy, status_data):
    present = set((status_data or {}).get("presentAppBundles") or [])
    auto_excluded = sorted(
        b for b in present
        if b and not b.startswith(":no-bundle:")
        and b not in {FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE}
        and b not in DEFAULT_PROTECTED_BUNDLE_IDS
    )
    from zero_slot_policy import ZeroSlotPolicy
    eff_policy = ZeroSlotPolicy(
        policy_mode="all-non-pinned",
        include_bundle_ids=base_policy.include_bundle_ids,
        exclude_bundle_ids=frozenset(set(base_policy.exclude_bundle_ids) | set(auto_excluded)),
        protected_bundle_ids=DEFAULT_PROTECTED_BUNDLE_IDS,
    )
    return eff_policy, auto_excluded


def run_verify_complex_nondisruptive(args, before, source, dylib_path, directory, evidence, dzs_mod):
    dock_pid = before["host"]["pid"]
    observer = None
    started_apps = []
    steps = evidence["complexSteps"] = {}
    try:
        evidence["stage"] = "complex-setup"
        evidence["dockBaselineBeforeFixtures"] = inspect_dock_bundles(
            args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "baseline-before-fixtures"
        )
        # Ensure clean slate for both fixtures.
        for app_name in (FIXTURE_A_APP, FIXTURE_B_APP):
            base.command([sys.executable, str(args.fixture_ctl), "--app", app_name, "quit"],
                         directory, f"pre-quit-{app_name}", timeout=10)
        time.sleep(0.4)

        observer = dzs_mod.SpaceObserverStream(args.space_observer, None, directory)
        observer.start()

        fix_a0 = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "start", directory, "a-start")
        started_apps.append(FIXTURE_A_APP)
        fix_a1 = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "open-window", directory, "a-open-w1", ["--id", "w1"])
        fix_a2 = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "open-window", directory, "a-open-w2", ["--id", "w2"])
        obs_a1 = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0)
        dock_s1 = wait_for_dock_bundles(
            args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step1",
            lambda d: bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
        )
        steps["step1_a_two_windows"] = {"fixtureAStart": fix_a0, "openW1": fix_a1, "openW2": fix_a2, "observerA": obs_a1, "dock": dock_s1}

        evidence["stage"] = "worker"
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe(duplex=True)
        with dzs_mod.short_frida_cache() as cache_info, (directory / "events.jsonl").open("a", buffering=1) as events:
            evidence["cache"] = cache_info
            proc = ctx.Process(
                target=dzs_mod.worker,
                args=(child, before, source.decode(), evidence["challenge"],
                      str(dylib_path), str(directory), cache_info["shortRuntimeCache"],
                      max(args.timeout - 5.0, 15.0)),
            )
            proc.start()
            child.close()
            client = dzs_mod.WorkerClient(proc, parent, args.timeout, events, evidence, cache_info)
            try:
                client.wait_for_kind({"ready"})
                init_status = client.call({"cmd": "status"})
                baseline_present = (init_status.get("data") or {}).get("presentAppBundles") or []
                eff_policy, auto_excluded = _build_all_non_pinned_policy_with_preexisting_excludes(
                    args._policy, init_status.get("data")
                )
                evidence["effectivePolicy"] = eff_policy.to_dict()
                evidence["autoExcludedPreexistingApps"] = auto_excluded
                evidence["protectedAuditInitial"] = audit_protected_apps(init_status, eff_policy, baseline_present)

                # Step 2: close w1 only (w2 remains open) -> A stays show and visible.
                evidence["stage"] = "step2-close-w1"
                fix_s2 = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "close-window", directory, "a-close-w1", ["--id", "w1"])
                time.sleep(0.5)
                obs_s2 = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="show", timeout=6.0)
                app_s2 = apply_with_policy(client, eff_policy, FIXTURE_A_BUNDLE, obs_s2)
                dock_s2 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step2",
                    lambda d: bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
                )
                steps["step2_a_close_w1_keep_w2"] = {"fixtureA": fix_s2, "observerA": obs_s2, "apply": app_s2, "dock": dock_s2}

                # Step 3: minimize w2 -> stays show and visible.
                evidence["stage"] = "step3-minimize-w2"
                fix_s3 = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "minimize-window", directory, "a-min-w2", ["--id", "w2"])
                obs_s3 = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="show",
                                           expected_reason="minimized_on_known_home", timeout=6.0)
                app_s3 = apply_with_policy(client, eff_policy, FIXTURE_A_BUNDLE, obs_s3)
                dock_s3 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step3",
                    lambda d: bundle_slot_present(d, FIXTURE_A_BUNDLE) and d.get("minimizedWindowTileCount", 0) >= 1,
                    timeout=4.0,
                )
                steps["step3_a_minimize_w2_keep"] = {"fixtureA": fix_s3, "observerA": obs_s3, "apply": app_s3, "dock": dock_s3}

                # Step 4: close w2 (0 windows) -> settle minimized tile removal -> collapse A (-68px).
                evidence["stage"] = "step4-close-w2-collapse"
                fix_s4 = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "close-window", directory, "a-close-w2", ["--id", "w2"])
                obs_s4 = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="hide", timeout=6.0)
                dock_pre4 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step4-before",
                    lambda d: bundle_slot_present(d, FIXTURE_A_BUNDLE) and d.get("minimizedWindowTileCount", 0) == 0,
                    timeout=4.0,
                )
                app_s4 = apply_with_policy(client, eff_policy, FIXTURE_A_BUNDLE, obs_s4)
                dock_s4 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step4",
                    lambda d: (not bundle_slot_present(d, FIXTURE_A_BUNDLE)
                               and (-_calibrated_multi_delta(dock_pre4, d, -1)["calibratedTargetWidthDeltaPx"]) >= 32.0),
                    timeout=4.0,
                )
                st_s4 = client.call({"cmd": "status"})
                steps["step4_a_close_w2_collapse"] = {
                    "fixtureA": fix_s4, "observerA": obs_s4, "dockBefore": dock_pre4,
                    "apply": app_s4, "dock": dock_s4, "status": st_s4,
                }

                # Step 5: start B + open w1 while A stays collapsed; audit protected apps untouched.
                evidence["stage"] = "step5-b-open"
                fix_b0 = run_fixture_cmd(args.fixture_ctl, FIXTURE_B_APP, "start", directory, "b-start")
                started_apps.append(FIXTURE_B_APP)
                fix_b1 = run_fixture_cmd(args.fixture_ctl, FIXTURE_B_APP, "open-window", directory, "b-open-w1", ["--id", "w1"])
                obs_b5 = observer.wait_for(FIXTURE_B_BUNDLE, expected_decision="show", timeout=6.0)
                app_b5 = apply_with_policy(client, eff_policy, FIXTURE_B_BUNDLE, obs_b5)
                # Explicitly verify policy blocks hiding every protected app even if fed hide.
                st_s5 = client.call({"cmd": "status"})
                prot_s5 = audit_protected_apps(st_s5, eff_policy, baseline_present)
                dock_s5 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step5",
                    lambda d: (not bundle_slot_present(d, FIXTURE_A_BUNDLE) and bundle_slot_present(d, FIXTURE_B_BUNDLE)),
                    timeout=4.0,
                )
                steps["step5_b_open_while_a_collapsed"] = {
                    "fixtureBStart": fix_b0, "fixtureBOpen": fix_b1, "observerB": obs_b5,
                    "apply": app_b5, "dock": dock_s5, "status": st_s5, "protectedAudit": prot_s5,
                }

                # Step 6: close B window -> B also collapses (stashedCount=2, cumulative -136px).
                evidence["stage"] = "step6-b-close-both-collapsed"
                dock_pre6 = inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step6-before")
                fix_b6 = run_fixture_cmd(args.fixture_ctl, FIXTURE_B_APP, "close-windows", directory, "b-close")
                obs_b6 = observer.wait_for(FIXTURE_B_BUNDLE, expected_decision="hide", timeout=6.0)
                app_b6 = apply_with_policy(client, eff_policy, FIXTURE_B_BUNDLE, obs_b6)
                dock_s6 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step6",
                    lambda d: (not bundle_slot_present(d, FIXTURE_A_BUNDLE)
                               and not bundle_slot_present(d, FIXTURE_B_BUNDLE)
                               and (-_calibrated_multi_delta(dock_pre6, d, -1)["calibratedTargetWidthDeltaPx"]) >= 32.0),
                    timeout=4.0,
                )
                st_s6 = client.call({"cmd": "status"})
                prot_s6 = audit_protected_apps(st_s6, eff_policy, baseline_present)
                steps["step6_b_close_both_collapsed"] = {
                    "fixtureB": fix_b6, "observerB": obs_b6, "dockBefore": dock_pre6,
                    "apply": app_b6, "dock": dock_s6, "status": st_s6, "protectedAudit": prot_s6,
                }

                # Step 7: clean unload -> BOTH A and B restored simultaneously (+136px, stashedRemaining=0).
                evidence["stage"] = "step7-unload"
                dock_pre7 = inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step7-before")
                evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
            except BaseException:
                if "supervision" not in evidence:
                    evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
                raise
            finally:
                proc.close()

        base.require(cache_info.get("runtimeCacheRemoved") is True, "Short runtime cache was not removed")
        fix_a7 = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "status", directory, "a-status-step7")
        fix_b7 = run_fixture_cmd(args.fixture_ctl, FIXTURE_B_APP, "status", directory, "b-status-step7")
        dock_s7 = wait_for_dock_bundles(
            args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "step7",
            lambda d: (bundle_slot_present(d, FIXTURE_A_BUNDLE)
                       and bundle_slot_present(d, FIXTURE_B_BUNDLE)
                       and _calibrated_multi_delta(dock_pre7, d, +2)["calibratedTargetWidthDeltaPx"] >= 64.0),
            timeout=5.0,
        )
        steps["step7_unload_restores_both"] = {
            "fixtureA": fix_a7, "fixtureB": fix_b7, "dockBefore": dock_pre7, "dock": dock_s7,
        }
        wstate = evidence["worker"]
        base.require(not evidence["supervision"]["failure"]
                     and evidence["supervision"]["workerExitCode"] == 0
                     and wstate.get("completed") is True,
                     f"Worker did not complete cleanly: {wstate.get('failure') or evidence['supervision']}")
        evidence["summaryMetrics"] = verify_complex_nondisruptive_metrics(
            steps, dock_pid, wstate.get("uninstallResult"), wstate.get("postUnloadRPC"),
            wstate.get("sessionDetached"), dzs_mod.verify_post_unload_rpc,
        )
    finally:
        if observer is not None:
            observer.stop()
        quit_results = {}
        for app_name in reversed(started_apps):
            try:
                quit_results[app_name] = run_fixture_cmd(args.fixture_ctl, app_name, "quit", directory, f"quit-{app_name}")
            except Exception as err:
                quit_results[app_name] = {"error": f"{type(err).__name__}: {err}"}
        if started_apps:
            evidence["fixturesQuit"] = quit_results
            try:
                evidence["dockAfterFixturesQuit"] = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "after-fixtures-quit",
                    lambda d: (not bundle_slot_present(d, FIXTURE_A_BUNDLE) and not bundle_slot_present(d, FIXTURE_B_BUNDLE)),
                    timeout=4.0,
                )
            except Exception as err:
                evidence["dockAfterFixturesQuitError"] = f"{type(err).__name__}: {err}"


def run_verify_spaces_fullscreen(args, before, source, dylib_path, directory, evidence, dzs_mod):
    dock_pid = before["host"]["pid"]
    observer = None
    desktops = None
    started_apps = []
    a_in_fullscreen = False
    orig_topo = mc_spaces.ordinary_topology()
    evidence["initialSpaceTopology"] = orig_topo
    steps = evidence["spaceFullscreenSteps"] = {}
    try:
        evidence["stage"] = "space-fs-setup"
        for app_name in (FIXTURE_A_APP, FIXTURE_B_APP):
            base.command([sys.executable, str(args.fixture_ctl), "--app", app_name, "quit"],
                         directory, f"pre-quit-{app_name}", timeout=10)
        time.sleep(0.4)

        observer = dzs_mod.SpaceObserverStream(args.space_observer, None, directory)
        observer.start()

        fix_a0 = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "start", directory, "a-start")
        started_apps.append(FIXTURE_A_APP)
        fix_a1 = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "open-window", directory, "a-open-w1", ["--id", "w1"])
        a_pid = fix_a0["pid"]

        def marker_getter():
            st = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "status", directory, "marker-status")
            wins = [w for w in (st.get("windows") or []) if w.get("id") == "w1"]
            base.require(len(wins) == 1, f"Marker window w1 missing: {st}")
            w = wins[0]
            return st["pid"], int(w["windowNumber"]), bool(w["onActiveSpace"]), bool(w["minimized"])

        desktops = mc_spaces.DesktopSpaceManager(args.mc_controls, marker_getter, excluded_pids=[a_pid])
        space_ids = desktops.setup_temp_space()
        space_a_id = space_ids["A"]
        space_b_id = space_ids["B"]
        evidence["spaceIds"] = space_ids

        obs_sp1 = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="show", expected_space=space_a_id, timeout=8.0)
        dock_sp1 = wait_for_dock_bundles(
            args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "space1",
            lambda d: bundle_slot_present(d, FIXTURE_A_BUNDLE), timeout=4.0,
        )
        steps["space1_a_on_space_a"] = {"fixtureA": fix_a1, "observerA": obs_sp1, "dock": dock_sp1}

        evidence["stage"] = "worker"
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe(duplex=True)
        with dzs_mod.short_frida_cache() as cache_info, (directory / "events.jsonl").open("a", buffering=1) as events:
            evidence["cache"] = cache_info
            proc = ctx.Process(
                target=dzs_mod.worker,
                args=(child, before, source.decode(), evidence["challenge"],
                      str(dylib_path), str(directory), cache_info["shortRuntimeCache"],
                      max(args.timeout - 5.0, 20.0)),
            )
            proc.start()
            child.close()
            client = dzs_mod.WorkerClient(proc, parent, args.timeout, events, evidence, cache_info)
            try:
                client.wait_for_kind({"ready"})
                init_status = client.call({"cmd": "status"})
                baseline_present = (init_status.get("data") or {}).get("presentAppBundles") or []
                eff_policy, auto_excluded = _build_all_non_pinned_policy_with_preexisting_excludes(
                    args._policy, init_status.get("data")
                )
                evidence["effectivePolicy"] = eff_policy.to_dict()
                evidence["autoExcludedPreexistingApps"] = auto_excluded
                evidence["protectedAuditInitial"] = audit_protected_apps(init_status, eff_policy, baseline_present)

                # Cross-Space Part 2: switch to temp Space B -> A has 0 windows here -> collapse A.
                evidence["stage"] = "space2-switch-b-collapse"
                desktops.go("B")
                obs_sp2 = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="hide", expected_space=space_b_id, timeout=8.0)
                dock_pre_sp2 = inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "space2-before")
                app_sp2 = apply_with_policy(client, eff_policy, FIXTURE_A_BUNDLE, obs_sp2)
                dock_sp2 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "space2",
                    lambda d: (not bundle_slot_present(d, FIXTURE_A_BUNDLE)
                               and (-_calibrated_multi_delta(dock_pre_sp2, d, -1)["calibratedTargetWidthDeltaPx"]) >= 32.0),
                    timeout=4.0,
                )
                st_sp2 = client.call({"cmd": "status"})
                steps["space2_b_collapsed"] = {
                    "observerA": obs_sp2, "dockBefore": dock_pre_sp2, "apply": app_sp2,
                    "dock": dock_sp2, "status": st_sp2,
                }

                # Cross-Space Part 3: return to Space A -> A is show -> auto-restore A.
                evidence["stage"] = "space3-return-a-restore"
                desktops.go("A")
                obs_sp3 = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="show", expected_space=space_a_id, timeout=8.0)
                dock_pre_sp3 = inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "space3-before")
                app_sp3 = apply_with_policy(client, eff_policy, FIXTURE_A_BUNDLE, obs_sp3)
                dock_sp3 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "space3",
                    lambda d: (bundle_slot_present(d, FIXTURE_A_BUNDLE)
                               and _calibrated_multi_delta(dock_pre_sp3, d, +1)["calibratedTargetWidthDeltaPx"] >= 32.0),
                    timeout=4.0,
                )
                st_sp3 = client.call({"cmd": "status"})
                steps["space3_return_a_restored"] = {
                    "observerA": obs_sp3, "dockBefore": dock_pre_sp3, "apply": app_sp3,
                    "dock": dock_sp3, "status": st_sp3,
                }

                # Cross-Space Part 4: remove temporary Space B before fullscreen test.
                evidence["stage"] = "space4-remove-temp-b"
                steps["space4_temp_b_removed"] = desktops.cleanup()
                desktops = None

                # Fullscreen Part 1: open B window w1 on Space A (both A and B show).
                evidence["stage"] = "fs1-open-b"
                fix_b0 = run_fixture_cmd(args.fixture_ctl, FIXTURE_B_APP, "start", directory, "b-start")
                started_apps.append(FIXTURE_B_APP)
                fix_b1 = run_fixture_cmd(args.fixture_ctl, FIXTURE_B_APP, "open-window", directory, "b-open-w1", ["--id", "w1"])
                obs_fs1_a = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="show", expected_space=space_a_id, timeout=8.0)
                obs_fs1_b = observer.wait_for(FIXTURE_B_BUNDLE, expected_decision="show", expected_space=space_a_id, timeout=8.0)
                dock_fs1 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "fs1",
                    lambda d: (bundle_slot_present(d, FIXTURE_A_BUNDLE) and bundle_slot_present(d, FIXTURE_B_BUNDLE)),
                    timeout=4.0,
                )
                steps["fs1_both_open_on_a"] = {
                    "fixtureBStart": fix_b0, "fixtureBOpen": fix_b1,
                    "observerA": obs_fs1_a, "observerB": obs_fs1_b, "dock": dock_fs1,
                }

                # Fullscreen Part 2: A enters native fullscreen -> A=show, B=hide -> hide ONLY B in DockBar.
                evidence["stage"] = "fs2-enter-fullscreen"
                fs_enter = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "enter-fullscreen", directory, "a-enter-fs", ["--id", "w1"], timeout=25)
                a_in_fullscreen = True
                obs_fs2_a = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="show", exclude_space=space_a_id, timeout=10.0)
                fs_space_id = obs_fs2_a.get("space")
                obs_fs2_b = observer.wait_for(FIXTURE_B_BUNDLE, expected_decision="hide", expected_space=fs_space_id, timeout=10.0)
                app_fs2_a = apply_with_policy(client, eff_policy, FIXTURE_A_BUNDLE, obs_fs2_a)
                app_fs2_b = apply_with_policy(client, eff_policy, FIXTURE_B_BUNDLE, obs_fs2_b)
                time.sleep(0.4)
                st_fs2 = client.call({"cmd": "status"})
                prot_fs2 = audit_protected_apps(st_fs2, eff_policy, baseline_present)
                # Honest raw AX observation during fullscreen (Dock auto-hides in fullscreen Spaces).
                try:
                    fs2_ax = inspect_dock_bundles(args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "fs2-ax-raw")
                except Exception as ax_err:
                    fs2_ax = {"error": f"{type(ax_err).__name__}: {ax_err}"}
                steps["fs2_a_fullscreen_b_hidden"] = {
                    "enterFullscreen": fs_enter,
                    "fullscreenSpaceId": fs_space_id,
                    "observerA": obs_fs2_a,
                    "observerB": obs_fs2_b,
                    "applyA": app_fs2_a,
                    "applyB": app_fs2_b,
                    "status": st_fs2,
                    "protectedAudit": prot_fs2,
                    "fullscreenAxObservation": fs2_ax,
                }

                # Fullscreen Part 3: A exits native fullscreen -> back on Space A -> B auto-restores.
                evidence["stage"] = "fs3-exit-fullscreen"
                fs_exit = run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "exit-fullscreen", directory, "a-exit-fs", ["--id", "w1"], timeout=25)
                a_in_fullscreen = False
                obs_fs3_a = observer.wait_for(FIXTURE_A_BUNDLE, expected_decision="show", expected_space=space_a_id, timeout=10.0)
                obs_fs3_b = observer.wait_for(FIXTURE_B_BUNDLE, expected_decision="show", expected_space=space_a_id, timeout=10.0)
                app_fs3_a = apply_with_policy(client, eff_policy, FIXTURE_A_BUNDLE, obs_fs3_a)
                app_fs3_b = apply_with_policy(client, eff_policy, FIXTURE_B_BUNDLE, obs_fs3_b)
                dock_fs3 = wait_for_dock_bundles(
                    args.tile_inspector, [FIXTURE_A_BUNDLE, FIXTURE_B_BUNDLE], directory, "fs3",
                    lambda d: (bundle_slot_present(d, FIXTURE_A_BUNDLE) and bundle_slot_present(d, FIXTURE_B_BUNDLE)),
                    timeout=5.0,
                )
                st_fs3 = client.call({"cmd": "status"})
                prot_fs3 = audit_protected_apps(st_fs3, eff_policy, baseline_present)
                steps["fs3_exit_fullscreen_both_restored"] = {
                    "exitFullscreen": fs_exit, "observerA": obs_fs3_a, "observerB": obs_fs3_b,
                    "applyA": app_fs3_a, "applyB": app_fs3_b, "dock": dock_fs3,
                    "status": st_fs3, "protectedAudit": prot_fs3,
                }

                # Fullscreen Part 4: unload & detach cleanly.
                evidence["stage"] = "fs4-unload"
                evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
            except BaseException:
                if "supervision" not in evidence:
                    evidence["supervision"] = client.finish_and_reap(request_uninstall=True)
                raise
            finally:
                proc.close()

        base.require(cache_info.get("runtimeCacheRemoved") is True, "Short runtime cache was not removed")
        final_topo, _ = mc_spaces.wait_until(
            mc_spaces.read_spaces_topology,
            lambda pair: pair[0] == pair[1] and pair[0] == orig_topo,
            "original desktop topology after fullscreen exit",
            timeout=5.0,
        )
        steps["fs4_unloaded"] = {"originalTopology": orig_topo, "finalTopology": final_topo}
        wstate = evidence["worker"]
        base.require(not evidence["supervision"]["failure"]
                     and evidence["supervision"]["workerExitCode"] == 0
                     and wstate.get("completed") is True,
                     f"Worker did not complete cleanly: {wstate.get('failure') or evidence['supervision']}")
        evidence["summaryMetrics"] = verify_spaces_fullscreen_metrics(
            steps, dock_pid, wstate.get("uninstallResult"), wstate.get("postUnloadRPC"),
            wstate.get("sessionDetached"), dzs_mod.verify_post_unload_rpc,
        )
    finally:
        if a_in_fullscreen:
            try:
                run_fixture_cmd(args.fixture_ctl, FIXTURE_A_APP, "exit-fullscreen", directory, "cleanup-exit-fs", ["--id", "w1"], timeout=20)
            except Exception as err:
                evidence["cleanupExitFullscreenError"] = f"{type(err).__name__}: {err}"
        if desktops is not None:
            try:
                evidence["cleanupDesktops"] = desktops.cleanup()
            except Exception as err:
                evidence["cleanupDesktopsError"] = f"{type(err).__name__}: {err}"
        if observer is not None:
            observer.stop()
        quit_results = {}
        for app_name in reversed(started_apps):
            try:
                quit_results[app_name] = run_fixture_cmd(args.fixture_ctl, app_name, "quit", directory, f"quit-{app_name}", timeout=20)
            except Exception as err:
                quit_results[app_name] = {"error": f"{type(err).__name__}: {err}"}
        if started_apps:
            evidence["fixturesQuit"] = quit_results
        try:
            final_ord, _ = mc_spaces.wait_until(
                mc_spaces.read_spaces_topology,
                lambda pair: pair[0] == pair[1],
                "ephemeral fullscreen Space teardown",
                timeout=5.0,
            )
            evidence["finalSpaceTopology"] = final_ord
        except Exception as err:
            evidence["finalSpaceTopologyError"] = f"{type(err).__name__}: {err}"
