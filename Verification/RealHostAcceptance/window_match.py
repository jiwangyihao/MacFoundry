# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Pure AX/WindowServer data matching; no process, GUI or host operations."""
import argparse
import json
import math
import os
from pathlib import Path
import sys
import tempfile

AXES = (("x", "X"), ("y", "Y"), ("width", "Width"), ("height", "Height"))
TOLERANCE = 2.0


def _integer(value):
    return type(value) is int


def _number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _geometry_errors(value, keys, prefix):
    if not isinstance(value, dict):
        return [prefix + ":UNOBSERVED"]
    errors = []
    for key in keys:
        if not _number(value.get(key)):
            errors.append(prefix + "." + key + ":missing_or_nonfinite")
        elif key.lower() in ("width", "height") and value[key] <= 0:
            errors.append(prefix + "." + key + ":nonpositive")
    return errors


def assess_observation(observation):
    """Preserve the original PID/layer/<2 geometry/unique-row selection rules."""
    if not isinstance(observation, dict):
        return {"status": "INVALID_OBSERVATION", "rejectionReasons": ["observation:not_object"],
                "observation": observation, "candidates": [], "matchingWindowNumbers": [],
                "geometryMatchCount": 0, "selectedWindowNumber": None}
    pid = observation.get("expectedPID")
    expected = observation.get("expectedAXGeometry")
    global_errors = []
    if not _integer(pid) or pid <= 0:
        global_errors.append("expectedPID:missing_or_invalid")
    global_errors.extend(_geometry_errors(expected, [a for a, _ in AXES], "AXGeometry"))
    rows = observation.get("candidates")
    if not isinstance(rows, list):
        global_errors.append("candidates:UNOBSERVED")
        rows = []
    decisions, matches = [], []
    for index, row in enumerate(rows):
        reasons, deltas = list(global_errors), {}
        if not isinstance(row, dict):
            reasons.append("candidate:not_object")
        else:
            owner = row.get("ownerPID")
            if not _integer(owner):
                reasons.append("ownerPID:missing_or_invalid")
            elif owner != pid:
                reasons.append("ownerPID:mismatch")
            layer = row.get("layer")
            if not _integer(layer):
                reasons.append("layer:missing_or_invalid")
            elif layer != 0:
                reasons.append("layer:not_zero")
            number = row.get("windowNumber")
            if not _integer(number) or number <= 0:
                reasons.append("windowNumber:missing_or_invalid")
            bounds = row.get("bounds")
            bound_errors = _geometry_errors(bounds, [b for _, b in AXES], "bounds")
            reasons.extend(bound_errors)
            if not global_errors and not bound_errors:
                for axis, key in AXES:
                    delta = abs(bounds[key] - expected[axis])
                    deltas[axis] = delta
                    if delta >= TOLERANCE:
                        reasons.append(axis + ":delta_not_lt_2")
            if not reasons:
                matches.append(number)
        decisions.append({"index": index, "observed": row, "rejectionReasons": reasons,
                          "absoluteGeometryDeltas": deltas})
    if global_errors:
        status, errors = "INVALID_OBSERVATION", global_errors
    elif not matches:
        status, errors = "NO_MATCH", ["no_candidates" if not rows else "no_matching_candidate"]
    elif len(matches) != 1:
        status, errors = "AMBIGUOUS_MATCH", ["matching_candidate_count_not_one"]
    else:
        status, errors = "MATCHED", []
    return {"status": status, "rejectionReasons": errors, "observation": observation,
            "candidates": decisions, "matchingWindowNumbers": matches,
            "geometryMatchCount": len(matches),
            "selectedWindowNumber": matches[0] if status == "MATCHED" else None}


def _json_safe(value):
    # Non-finite observed values remain explicit invalid values, never zero.
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def write_report(path, report):
    """Publish the full decision before the caller refuses or captures a window."""
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".window-match-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(_json_safe(report), output, indent=2, sort_keys=True, allow_nan=False)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observation", type=Path)
    parser.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    try:
        with args.observation.open() as source:
            observation = json.load(source)
    except json.JSONDecodeError as error:
        report = {"status": "INVALID_OBSERVATION", "rejectionReasons": ["input:invalid_json"],
                  "inputError": str(error), "geometryMatchCount": 0, "selectedWindowNumber": None}
    else:
        report = assess_observation(observation)
    write_report(args.report, report)
    summary = {key: report[key] for key in ("status", "geometryMatchCount", "selectedWindowNumber")}
    print(json.dumps(summary, sort_keys=True))
    return 0 if report["status"] == "MATCHED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
