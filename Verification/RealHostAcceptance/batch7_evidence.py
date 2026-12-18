# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Read-only selection of recorded Batch 7 real-host evidence.

Read ROOT/TARGET/PACKAGE/{result,receipt}.json and rpc-*.json only. A standalone
three-state receipt must retain the result's identity, exits and lifecycle proof;
its label alone is not evidence. It may retain RPC records in a receipts array.
If both result and receipt exist, their identity and lifecycle claims must agree.

visible-effect means an explicit recorded effectPassed=true with matching
baseline/after/restored and enable/disable/unload window observations. This reader
does not infer visual success from exitCode=0, decode images or create evidence.
lifecycle-only includes the legacy effectFailure/exitCode=1 case after clean
teardown. Only visible-effect yields exitCode=0; all missing/invalid evidence fails
closed. All paths, including symlinks, must stay inside the supplied run root.
"""
import argparse
import json
from pathlib import Path
import re

BATCH7_MODULES = {
    "Menufela": "com.macfoundry.menufela",
    "TrafficLightsDisabler": "com.macfoundry.traffic-lights-disabler",
    "WindowInverter": "com.macfoundry.window-inverter",
}
BATCH7 = tuple(BATCH7_MODULES)
# Evidence selectors only; never an execution allowlist or a runtime fallback.
EVIDENCE_TARGETS = ("com.apple.TextEdit", "com.apple.Preview", "com.apple.Terminal", "com.apple.finder")
STATES = ("visible-effect", "lifecycle-only", "no-real-evidence")
HOST_KEYS = ("runID", "bundleId", "pid", "processStart")


class EvidenceError(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise EvidenceError(reason)


def _zero(value):
    return type(value) is int and value == 0


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _constant(value):
    raise EvidenceError(f"non-finite JSON value: {value}")


def _inside(path, root):
    resolved = path.resolve(strict=True)
    _require(resolved.is_relative_to(root), f"evidence path escapes run root: {path.name}")
    return resolved


def _read(path, root):
    source = _inside(path, root)
    _require(source.is_file(), f"evidence is not a regular file: {path.name}")
    value = json.loads(source.read_text(encoding="utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    _require(isinstance(value, dict), f"evidence is not an object: {path.name}")
    return value


def _host(host, root, target):
    _require(isinstance(host, dict), "missing host identity")
    _require(host.get("runID") == root.name, "host runID mismatch")
    _require(host.get("bundleId") == target, "host target mismatch")
    _require(type(host.get("pid")) is int and host["pid"] > 0, "invalid host pid")
    _require(isinstance(host.get("processStart"), str) and bool(host["processStart"].strip()),
             "missing host processStart")


def _identity(record, root, target, package, reference=None, require_package=True):
    _require(isinstance(record, dict), "evidence record is not an object")
    _require(record.get("runID") == root.name, "runID mismatch")
    if require_package or "package" in record:
        _require(record.get("package") == package, "package mismatch")
    _require(record.get("moduleId") == BATCH7_MODULES[package], "moduleId mismatch")
    if "target" in record:
        _require(record["target"] == target, "target mismatch")
    _host(record.get("host"), root, target)
    binary = record.get("binarySHA256")
    _require(isinstance(binary, str) and re.fullmatch(r"[0-9a-fA-F]{64}", binary) is not None,
             "missing/invalid binarySHA256")
    if reference is not None:
        _require(binary == reference["binarySHA256"], "binarySHA256 mismatch")
        for key in HOST_KEYS:
            _require(record["host"][key] == reference["host"][key], f"host {key} mismatch")


def _response_identity(response, record, target):
    if not isinstance(response, dict):
        return
    for key, expected in (("moduleId", record["moduleId"]), ("targetBundleId", target),
                          ("hostPid", record["host"]["pid"])):
        if key in response:
            _require(type(response[key]) is type(expected) and response[key] == expected,
                     f"response {key} mismatch")


def _lifecycle(record, target):
    _require(record.get("lifecyclePassed") is True, "lifecyclePassed is not true")
    code = record.get("exitCode")
    _require(type(code) is int and code in (0, 1), "missing/unsuccessful result exitCode")
    effect_failure = record.get("effectFailure")
    _require(effect_failure is None or isinstance(effect_failure, str), "invalid effectFailure")
    _require(code == 0 or bool(effect_failure), "nonzero result exitCode without effect-only failure")
    _require(_zero(record.get("workerExitCode")), "missing/unsuccessful workerExitCode")
    _require(record.get("failure") in (None, ""), "result records a failure")
    _require(record.get("retainedForCleanup") is None or record["retainedForCleanup"] is False,
             "image retained for cleanup or cleanup state invalid")
    if "evidenceState" in record:
        _require(record["evidenceState"] in STATES, "unknown evidenceState")
        _require(record["evidenceState"] != "no-real-evidence", "receipt records no real evidence")
    # Legacy results carry managed snapshots in addition to the native RPCs.
    if "steps" in record:
        steps = record["steps"]
        _require(isinstance(steps, list) and all(isinstance(step, dict) for step in steps), "invalid steps")
        enabled = [step.get("response") for step in steps if step.get("operation") == "enable"]
        unloaded = [step.get("response") for step in steps if step.get("operation") == "disable-and-unload"]
        _require(len(enabled) == len(unloaded) == 1, "missing/ambiguous managed lifecycle steps")
        _require([step["operation"] for step in steps if step.get("operation") in ("enable", "disable-and-unload")]
                 == ["enable", "disable-and-unload"], "managed lifecycle steps out of order")
        for response in (enabled[0], unloaded[0]):
            _require(isinstance(response, dict) and response.get("ok") is True, "managed step did not succeed")
            _response_identity(response, record, target)
        _require(enabled[0].get("state") == "active", "managed enable is not active")
        _require(unloaded[0].get("imageMapped") is False, "managed teardown did not confirm unmapped image")


def _rpc_records(directory, records, root):
    paths = sorted(directory.glob("rpc-*.json"))
    embedded = [record["receipts"] for record in records if "receipts" in record]
    _require(all(isinstance(rows, list) for rows in embedded), "invalid receipts array")
    if paths:
        rows = [_read(path, root) for path in paths]
        _require(all(value == rows for value in embedded), "embedded/file RPC receipts mismatch")
        return rows, [str(path.relative_to(root)) for path in paths]
    # Self-contained receipts may preserve the very same native RPC rows.
    _require(bool(embedded), "missing enable/disable/unload RPC receipts")
    _require(all(rows == embedded[0] for rows in embedded), "conflicting embedded RPC receipts")
    return embedded[0], []


def _verify_rpc(rows, record, root, target, package):
    stages = {}
    order = []
    for row in rows:
        _identity(row, root, target, package, reference=record, require_package=False)
        _require(isinstance(row.get("operation"), str), "missing RPC operation")
        _response_identity(row.get("response"), record, target)
        if row["operation"] in ("load_and_init", "enable", "configure", "disable"):
            _require(_zero(row.get("response")), f"{row['operation']} RPC did not return zero")
        if row["operation"] in ("enable", "disable", "unload"):
            operation = row["operation"]
            _require(operation not in stages, f"ambiguous {operation} receipt")
            stages[operation] = row
            order.append(operation)
    _require(order == ["enable", "disable", "unload"], "missing/out-of-order three-stage RPC receipts")
    unload = stages["unload"].get("response")
    _require(isinstance(unload, dict), "missing real unload response")
    for key in ("uninstalled", "dlcloseAttempted"):
        _require(unload.get(key) is True, f"unload {key} is not true")
    for key in ("unloadReturnCode", "dlcloseReturn"):
        _require(_zero(unload.get(key)), f"unload {key} is not integer zero")
    _require(unload.get("stillResidentAfterDlclose") is False, "image still resident or unmapping unobserved")
    if "imageMapped" in unload:
        _require(unload["imageMapped"] is False, "unload reports a mapped image")
    return stages


def _visible(records, stages, root):
    _require(all(_zero(record["exitCode"]) and not record.get("effectFailure") for record in records),
             "visible effect failed or result exitCode is nonzero")
    _require(all(record.get("evidenceState") != "lifecycle-only" for record in records),
             "receipt records lifecycle-only")
    effects = [record["effectPassed"] for record in records if "effectPassed" in record]
    _require(bool(effects) and all(value is True for value in effects), "no explicit successful visible-effect record")
    record = records[0]
    number = record["host"].get("windowNumber")
    _require(type(number) is int and number > 0, "missing owned windowNumber for visible effect")
    observations = []
    for candidate in records:
        _require(candidate["host"].get("windowNumber") == number, "receipt owned windowNumber mismatch")
        observations.extend(candidate.get(key) for key in ("baseline", "after", "restored"))
    observations.extend(row.get("window") for row in stages.values())
    _require(not any("captureError" in row for row in stages.values()), "three-stage capture error")
    for observation in observations:
        _require(isinstance(observation, dict), "missing three-stage window observation")
        _require(observation.get("runID") == root.name, "window observation runID mismatch")
        _require(type(observation.get("windowNumber")) is int and observation["windowNumber"] == number,
                 "window observation identity mismatch")
        if "image" in observation:
            _require(isinstance(observation["image"], str) and bool(observation["image"]), "invalid image path")
            image = Path(observation["image"])
            _require(_inside(image if image.is_absolute() else root / image, root).is_file(),
                     "referenced capture is not a regular file")


def select_package(root, target, package):
    """Return a report, never execute a host operation or publish a file."""
    report = {"runID": root.name, "target": target, "package": package,
              "evidenceState": "no-real-evidence", "lifecyclePassed": False,
              "effectPassed": False, "exitCode": 1, "sources": [], "rpcSources": [], "reasons": []}
    try:
        _require(package in BATCH7_MODULES, "not a Batch 7 evidence package")
        _require(target in EVIDENCE_TARGETS, "unsupported evidence target")
        directory = root / target / package
        _inside(directory, root)
        paths = [directory / name for name in ("result.json", "receipt.json")
                 if (directory / name).exists() or (directory / name).is_symlink()]
        _require(bool(paths), "missing result.json/receipt.json")
        report["sources"] = [str(path.relative_to(root)) for path in paths]
        records = [_read(path, root) for path in paths]
        record = records[0]
        for candidate in records:
            _identity(candidate, root, target, package, reference=record)
            _lifecycle(candidate, target)
            for key in ("exitCode", "workerExitCode", "lifecyclePassed", "effectFailure"):
                _require(candidate.get(key) == record.get(key), f"conflicting result/receipt {key}")
        host_path = root / target / "host.json"
        if host_path.exists() or host_path.is_symlink():
            host = _read(host_path, root)
            _host(host, root, target)
            for key in HOST_KEYS:
                _require(host[key] == record["host"][key], f"host.json {key} mismatch")
        rows, report["rpcSources"] = _rpc_records(directory, records, root)
        stages = _verify_rpc(rows, record, root, target, package)
        report.update(lifecyclePassed=True, evidenceState="lifecycle-only",
                      resultExitCode=record["exitCode"], workerExitCode=record["workerExitCode"])
        _require(not any("captureError" in row for row in rows), "recorded capture error")
        _visible(records, stages, root)
        report.update(evidenceState="visible-effect", effectPassed=True, exitCode=0)
    except (EvidenceError, OSError, ValueError, UnicodeError) as error:
        report["reasons"].append(str(error))
    return report


def select_batch7(root, target, package=None):
    root = Path(root).resolve()
    packages = BATCH7 if package is None else (package,)
    results = [select_package(root, target, name) for name in packages]
    return {"runID": root.name, "target": target, "mode": "batch7", "readOnly": True,
            "results": results, "exitCode": int(any(row["exitCode"] for row in results))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, prog="run.py batch7")
    parser.add_argument("root", type=Path)
    parser.add_argument("target", choices=EVIDENCE_TARGETS)
    parser.add_argument("package", nargs="?", choices=BATCH7)
    args = parser.parse_args(argv)
    report = select_batch7(args.root, args.target, args.package)
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return report["exitCode"]
