"""Non-target Dock slot drift calibration helpers for ZeroSlotFixture alignment tests.

Accounts for unrelated transient Dock tiles (such as Continuity AXHandoffDockItem)
entering or leaving macOS Dock during a live test without weakening target-slot
presence, tile-width, observer-decision, or post-quit cleanup checks.
"""

DEFAULT_SLOT_WIDTH_PX = 68.0
DEFAULT_WIDTH_TOLERANCE_PX = 24.0
MIN_TARGET_TILE_WIDTH_PX = 32.0


def dock_other_count(snap):
    return (
        int(snap["totalTileCount"])
        - int(snap.get("matchedTileCount", 0))
        - int(snap.get("minimizedWindowTileCount", 0))
    )


def matched_tiles_settled(snap, expected_target_slots, min_tile_width=MIN_TARGET_TILE_WIDTH_PX):
    matched = snap.get("matchedTiles") or []
    if int(snap.get("matchedTileCount", 0)) != int(expected_target_slots) or len(matched) != int(expected_target_slots):
        return False
    for tile in matched:
        frame = tile.get("frame") or {}
        w = frame.get("width")
        if not isinstance(w, (int, float)) or float(w) < float(min_tile_width):
            return False
    return True


def calibrate_dock_width(
    baseline,
    snap,
    expected_target_slots,
    slot_width=DEFAULT_SLOT_WIDTH_PX,
    tolerance=DEFAULT_WIDTH_TOLERANCE_PX,
):
    base_target = int(baseline.get("matchedTileCount", 0))
    base_min = int(baseline.get("minimizedWindowTileCount", 0))
    base_other = dock_other_count(baseline)
    cur_other = dock_other_count(snap)
    delta_other = cur_other - base_other
    delta_target = int(expected_target_slots) - base_target
    delta_min = int(snap.get("minimizedWindowTileCount", 0)) - base_min
    base_width = float(baseline["axListFrame"]["width"])
    actual_width = float(snap["axListFrame"]["width"])
    expected_width = base_width + (delta_target + delta_other + delta_min) * float(slot_width)
    width_error = round(actual_width - expected_width, 2)
    return {
        "baselineWidth": base_width,
        "actualWidth": actual_width,
        "expectedWidth": round(expected_width, 2),
        "widthErrorPx": width_error,
        "tolerancePx": float(tolerance),
        "slotWidthPx": float(slot_width),
        "baselineOtherCount": base_other,
        "otherCount": cur_other,
        "deltaOther": delta_other,
        "expectedTargetSlots": int(expected_target_slots),
        "deltaTarget": delta_target,
        "deltaMinimized": delta_min,
        "withinTolerance": abs(actual_width - expected_width) <= float(tolerance),
    }


def dock_matches_calibrated(
    baseline,
    snap,
    expected_target_slots,
    expect_slot_present=None,
    require_all_slots_present=None,
    slot_width=DEFAULT_SLOT_WIDTH_PX,
    tolerance=DEFAULT_WIDTH_TOLERANCE_PX,
    min_tile_width=MIN_TARGET_TILE_WIDTH_PX,
):
    if snap.get("dockPid") != baseline.get("dockPid"):
        return False
    want_present = (int(expected_target_slots) > 0) if expect_slot_present is None else bool(expect_slot_present)
    if snap.get("slotPresent") is not want_present:
        return False
    if require_all_slots_present is not None and snap.get("allSlotsPresent") is not bool(require_all_slots_present):
        return False
    if not matched_tiles_settled(snap, expected_target_slots, min_tile_width=min_tile_width):
        return False
    cal = calibrate_dock_width(baseline, snap, expected_target_slots, slot_width=slot_width, tolerance=tolerance)
    return cal["withinTolerance"]
