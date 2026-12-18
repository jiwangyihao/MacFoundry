# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Read-only selection of recorded Batch 7 real-host evidence.

Read ROOT/TARGET/PACKAGE/{result,receipt}.json, rpc-*.json, host.json and their
referenced PNG captures only. A standalone three-state receipt must retain the
result's identity, exits and lifecycle proof; its label alone is not evidence.
It may retain RPC records in a receipts array. Result and receipt must agree.

visible-effect requires an explicit effectPassed=true AND decoded, distinct
before/after/restored PNG captures with a changed enabled image and exact pixel
restoration. Native RPC capture triplets must establish the same transition.
lifecycle-only includes the legacy effectFailure/exitCode=1 case after clean
teardown. Only visible-effect yields exitCode=0; missing/invalid evidence fails
closed. All evidence paths, including symlinks, must stay inside the run root.
"""
import argparse
from functools import lru_cache
import importlib.util
import json
import math
from pathlib import Path
import re
import sys

BATCH7_MODULES = {
    "Menufela": "com.macfoundry.menufela",
    "TrafficLightsDisabler": "com.macfoundry.traffic-lights-disabler",
    "WindowInverter": "com.macfoundry.window-inverter",
}
BATCH7 = tuple(BATCH7_MODULES)
# Evidence selectors only; never an execution allowlist or a runtime fallback.
EVIDENCE_TARGETS = ("com.apple.TextEdit", "com.apple.Preview")
STATES = ("visible-effect", "lifecycle-only", "no-real-evidence")
HOST_KEYS = ("runID", "bundleId", "pid", "processStart", "windowNumber")


class EvidenceError(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise EvidenceError(reason)


def _zero(value):
    return type(value) is int and value == 0


def _process_start(value):
    if type(value) is int:
        return value > 0
    if type(value) is float:
        return math.isfinite(value) and value > 0
    return isinstance(value, str) and value.startswith("ps:") and bool(value[3:].strip())


def _return_succeeded(response):
    if type(response) is int:
        return _zero(response)
    return (isinstance(response, dict) and _zero(response.get("returnCode"))
            and ("ok" not in response or response["ok"] is True)
            and all(_zero(response[key]) for key in ("exitCode", "unloadReturnCode", "dlcloseReturn")
                    if key in response)
            and all(response.get(key) in (None, "") for key in ("failure", "error", "lastError", "dlcloseError")))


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


def _observed_identity(observation, host):
    expected = {"runID": host["runID"], "bundleId": host["bundleId"],
                "target": host["bundleId"], "targetBundleId": host["bundleId"],
                "pid": host["pid"], "hostPid": host["pid"],
                "processStart": host["processStart"], "hostProcessStart": host["processStart"],
                "windowNumber": host.get("windowNumber")}
    for key, value in expected.items():
        if key not in observation:
            continue
        actual = observation[key]
        if key in ("pid", "hostPid", "windowNumber"):
            _require(type(actual) is int and actual > 0, f"invalid observed {key}")
        elif key in ("processStart", "hostProcessStart"):
            _require(_process_start(actual), f"invalid observed {key}")
        _require(actual == value, f"observed {key} mismatch")


def _host(host, root, target):
    _require(isinstance(host, dict), "missing host identity")
    _require(host.get("runID") == root.name, "host runID mismatch")
    _require(host.get("bundleId") == target, "host target mismatch")
    _require(type(host.get("pid")) is int and host["pid"] > 0, "invalid host pid")
    _require(_process_start(host.get("processStart")), "invalid/missing host processStart")
    _observed_identity(host, host)


def _identity(record, root, target, package, reference=None, require_package=True):
    _require(isinstance(record, dict), "evidence record is not an object")
    _require(record.get("runID") == root.name, "runID mismatch")
    if require_package or "package" in record:
        _require(record.get("package") == package, "package mismatch")
    _require(record.get("moduleId") == BATCH7_MODULES[package], "moduleId mismatch")
    if "target" in record:
        _require(record["target"] == target, "target mismatch")
    _host(record.get("host"), root, target)
    _observed_identity(record, record["host"])
    for key in ("window", "baseline", "after", "restored"):
        if isinstance(record.get(key), dict):
            _observed_identity(record[key], record["host"])
    binary = record.get("binarySHA256")
    _require(isinstance(binary, str) and re.fullmatch(r"[0-9a-fA-F]{64}", binary) is not None,
             "missing/invalid binarySHA256")
    if reference is not None:
        _require(binary == reference["binarySHA256"], "binarySHA256 mismatch")
        for key in HOST_KEYS:
            _require(record["host"].get(key) == reference["host"].get(key), f"host {key} mismatch")


def _response_identity(response, record, target):
    if not isinstance(response, dict):
        return
    if "moduleId" in response:
        _require(response["moduleId"] == record["moduleId"], "response moduleId mismatch")
    _observed_identity(response, record["host"])
    for key in ("returnCode", "exitCode"):
        if key in response:
            _require(_zero(response[key]), f"response {key} is not integer zero")
    if "ok" in response:
        _require(response["ok"] is True, "response ok is not true")
    for key in ("failure", "error", "lastError", "dlcloseError"):
        _require(response.get(key) in (None, ""), f"response {key} records a failure")
    if "instances" in response:
        instances = response["instances"]
        _require(isinstance(instances, list), "invalid response instances")
        for instance in instances:
            _require(isinstance(instance, dict), "invalid response instance")
            _observed_identity(instance, record["host"])


def _verify_initialization(response, record, target):
    """Accept native load/init/probe receipts as well as legacy zero returns."""
    if isinstance(response, dict):
        for key in ("nativePid", "runtimePid"):
            if key in response:
                _require(type(response[key]) is int and response[key] == record["host"]["pid"],
                         f"initialization {key} mismatch")
        for key in ("manifest", "probe"):
            if key in response:
                nested = response[key]
                _require(isinstance(nested, dict), f"invalid initialization {key}")
                _response_identity(nested, record, target)
                if key == "probe" and "modulePid" in nested:
                    _require(type(nested["modulePid"]) is int and nested["modulePid"] == record["host"]["pid"],
                             "initialization probe modulePid mismatch")
        if any(key in response for key in ("loaded", "initReturnCode", "probeReturnCode")):
            _require(response.get("loaded") is True, "initialization loaded is not true")
            for key in ("initReturnCode", "probeReturnCode"):
                _require(_zero(response.get(key)), f"initialization {key} is not integer zero")
            for key in ("unloadReturnCode", "dlcloseReturn"):
                if key in response:
                    _require(_zero(response[key]), f"initialization {key} is not integer zero")
            if "imageMapped" in response:
                _require(response["imageMapped"] is True, "initialization reports an unmapped image")
            return
    _require(_return_succeeded(response), "load_and_init RPC did not return zero")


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
        if "imageMapped" in enabled[0]:
            _require(enabled[0]["imageMapped"] is True, "managed enable reports an unmapped image")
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
        if row["operation"] == "load_and_init":
            _verify_initialization(row.get("response"), record, target)
        elif row["operation"] in ("enable", "configure", "disable"):
            _require(_return_succeeded(row.get("response")), f"{row['operation']} RPC did not return zero")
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
    if "postDlcloseNoloadHandle" in unload:
        _require(unload["postDlcloseNoloadHandle"] is None, "unload reports a remaining image handle")
    return stages


@lru_cache(maxsize=1)
def _png_api():
    path = Path(__file__).resolve().parents[1] / "ScreenshotDiff" / "assert_diff.py"
    spec = importlib.util.spec_from_file_location("mf_batch7_png_reader", path)
    module = importlib.util.module_from_spec(spec)
    previous_bytecode = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous_bytecode
    return module


def _verify_png_triplet(paths, root, cache=None):
    """Validate actual PNG files without attributing them to any package."""
    paths = tuple(_inside(Path(path), root) for path in paths)
    _require(len(paths) == 3 and len(set(paths)) == 3, "three-stage PNG paths are reused")
    identities = set()
    for path in paths:
        _require(path.is_file(), "referenced capture is not a regular file")
        info = path.stat()
        _require(info.st_size > 0, "empty PNG capture")
        identities.add((info.st_dev, info.st_ino))
    _require(len(identities) == 3, "three-stage PNG files are aliases")
    api = _png_api()
    cache = {} if cache is None else cache
    images = []
    for path in paths:
        if path not in cache:
            cache[path] = api.load_png(path, images[0] if images else None)
        images.append(cache[path])
    _require(len({(image.width, image.height) for image in images}) == 1, "three-stage PNG dimensions mismatch")
    proof = api.triplet(*images)
    _require(proof["passed"] is True, "PNG transition/restoration failed: " + "; ".join(proof["failures"]))
    return {"images": [str(path.relative_to(root)) for path in paths], **proof}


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
    cache = {}

    def capture(observation):
        _require(isinstance(observation, dict), "missing three-stage window observation")
        _require(observation.get("runID") == root.name, "window observation runID mismatch")
        _require(type(observation.get("windowNumber")) is int and observation["windowNumber"] == number,
                 "window observation identity mismatch")
        _observed_identity(observation, record["host"])
        _require(isinstance(observation.get("image"), str) and bool(observation["image"]),
                 "missing/invalid PNG image reference")
        image = Path(observation["image"])
        return _inside(image if image.is_absolute() else root / image, root)

    primary = None
    for candidate in records:
        _require(candidate["host"].get("windowNumber") == number, "receipt owned windowNumber mismatch")
        images = [capture(candidate.get(key)) for key in ("baseline", "after", "restored")]
        proof = _verify_png_triplet(images, root, cache)
        if primary is None:
            primary = proof
    _require(not any("captureError" in row for row in stages.values()), "three-stage capture error")
    # Disabled and unloaded are the restored side of the native RPC transition.
    images = [capture(stages[operation].get("window")) for operation in ("disable", "enable", "unload")]
    return {"result": primary, "rpc": _verify_png_triplet(images, root, cache)}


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
        host = None
        if host_path.exists() or host_path.is_symlink():
            host = _read(host_path, root)
            _host(host, root, target)
            for key in HOST_KEYS:
                _require(host.get(key) == record["host"].get(key), f"host.json {key} mismatch")
        rows, report["rpcSources"] = _rpc_records(directory, records, root)
        stages = _verify_rpc(rows, record, root, target, package)
        report.update(lifecyclePassed=True, evidenceState="lifecycle-only",
                      resultExitCode=record["exitCode"], workerExitCode=record["workerExitCode"])
        _require(not any("captureError" in row for row in rows), "recorded capture error")
        _require(host is not None, "missing host.json for visible evidence")
        report["imageEvidence"] = _visible(records, stages, root)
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
