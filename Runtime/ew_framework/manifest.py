"""Declarative module.json (schemaVersion=1) manifest, conflict, and configSchema validation.

Strict fail-closed contract shared by ewctl, ModuleRegistry, and ExtensionWorkbench.app:
- Wildcard or empty target bundle IDs are always rejected.
- Capabilities must come from the explicit SDK v1 allowlist.
- conflictPolicy enforces allow_coexist / exclusive_per_target / exclusive_capability.
- configSchema validates integer (strict, bool rejected), boolean, string, and array
  types with min/max (or minimum/maximum), enum, required, and default bounds.
"""
from copy import deepcopy
import json
import math
from pathlib import Path
import re

from .admission import ValidationError, validate_bundle_id, validate_module_id, validate_sha256

MANIFEST_SCHEMA_VERSION = 1
SUPPORTED_ABI_VERSION = 1

CAPABILITY_BITS = {
    "observe": 1 << 0,
    "hook_readonly": 1 << 1,
    "hook_layout": 1 << 2,
    "hook_window": 1 << 3,
    "config_ipc": 1 << 4,
}

CAPABILITY_ALIASES = {
    "EW_CAP_OBSERVE": "observe",
    "EW_CAP_HOOK_READONLY": "hook_readonly",
    "EW_CAP_HOOK_LAYOUT": "hook_layout",
    "EW_CAP_HOOK_WINDOW": "hook_window",
    "EW_CAP_CONFIG_IPC": "config_ipc",
}

ALLOWED_CAPABILITIES = tuple(CAPABILITY_BITS.keys())
ALLOWED_CONFLICT_POLICIES = (
    "allow_coexist",
    "exclusive_per_target",
    "exclusive_capability",
)
ALLOWED_CONFIG_TYPES = ("integer", "number", "boolean", "string", "array")
ALLOWED_ITEM_TYPES = ("integer", "number", "boolean", "string")

_SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_OS_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,2}$")
_LICENSE_RE = re.compile(r"^[A-Za-z0-9.+_-]{1,64}$")
_CONFIG_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")


class ManifestValidationError(ValidationError):
    """Raised when a module.json manifest or config payload violates schema v1."""


class ManifestConflictError(ValidationError):
    """Raised when a module conflicts with an already installed module under conflictPolicy."""

    def __init__(self, message, conflicts=None):
        super().__init__(message)
        self.conflicts = list(conflicts or [])


def _validate_rel_artifact_path(value, field_name, required_suffix):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ManifestValidationError(f"{field_name} must be a non-empty relative path string")
    if "\x00" in value or "\\" in value:
        raise ManifestValidationError(f"{field_name} contains forbidden path characters: {value!r}")
    p = Path(value)
    if p.is_absolute() or ".." in p.parts:
        raise ManifestValidationError(f"{field_name} must be a safe relative path without '..': {value!r}")
    if not value.endswith(required_suffix):
        raise ManifestValidationError(f"{field_name} must end with {required_suffix!r}: {value!r}")
    return p.as_posix()


def normalize_capability(raw):
    if not isinstance(raw, str) or not raw:
        raise ManifestValidationError(f"Capability must be a non-empty string, got {raw!r}")
    if raw in CAPABILITY_BITS:
        return raw
    if raw in CAPABILITY_ALIASES:
        return CAPABILITY_ALIASES[raw]
    raise ManifestValidationError(
        f"Unsupported capability {raw!r}; allowed: {ALLOWED_CAPABILITIES}"
    )


def capabilities_bitmask(capabilities):
    mask = 0
    for cap in capabilities:
        mask |= CAPABILITY_BITS[normalize_capability(cap)]
    return mask


def _is_finite_number(val):
    return (type(val) is int or type(val) is float) and math.isfinite(val)


def _extract_bound(prop_schema, primary, alias, prop_name, allow_float=False):
    has_p = primary in prop_schema
    has_a = alias in prop_schema
    if has_p and has_a and prop_schema[primary] != prop_schema[alias]:
        raise ManifestValidationError(
            f"configSchema property {prop_name!r} specifies conflicting {primary} and {alias}"
        )
    val = prop_schema[primary] if has_p else (prop_schema[alias] if has_a else None)
    if val is not None:
        if allow_float:
            if not _is_finite_number(val):
                raise ManifestValidationError(
                    f"configSchema property {prop_name!r} bound {primary}/{alias} must be a finite number, got {val!r}"
                )
        elif type(val) is not int:
            raise ManifestValidationError(
                f"configSchema property {prop_name!r} bound {primary}/{alias} must be an integer, got {val!r}"
            )
    return val


def _validate_value_against_prop(key, value, prop_schema):
    ptype = prop_schema["type"]
    if ptype == "integer":
        if type(value) is not int:
            raise ManifestValidationError(
                f"Config key {key!r} must be an integer (booleans/floats rejected), got {type(value).__name__}"
            )
        lo = prop_schema.get("minimum")
        hi = prop_schema.get("maximum")
        if lo is not None and value < lo:
            raise ManifestValidationError(f"Config key {key!r}={value} is below minimum {lo}")
        if hi is not None and value > hi:
            raise ManifestValidationError(f"Config key {key!r}={value} exceeds maximum {hi}")
    elif ptype == "number":
        if not _is_finite_number(value):
            raise ManifestValidationError(
                f"Config key {key!r} must be a finite number (booleans rejected), got {type(value).__name__}"
            )
        lo = prop_schema.get("minimum")
        hi = prop_schema.get("maximum")
        if lo is not None and value < lo:
            raise ManifestValidationError(f"Config key {key!r}={value} is below minimum {lo}")
        if hi is not None and value > hi:
            raise ManifestValidationError(f"Config key {key!r}={value} exceeds maximum {hi}")
    elif ptype == "boolean":
        if type(value) is not bool:
            raise ManifestValidationError(f"Config key {key!r} must be a boolean, got {type(value).__name__}")
    elif ptype == "string":
        if not isinstance(value, str):
            raise ManifestValidationError(f"Config key {key!r} must be a string, got {type(value).__name__}")
        min_len = prop_schema.get("minLength")
        max_len = prop_schema.get("maxLength")
        if min_len is not None and len(value) < min_len:
            raise ManifestValidationError(f"Config key {key!r} length {len(value)} < minLength {min_len}")
        if max_len is not None and len(value) > max_len:
            raise ManifestValidationError(f"Config key {key!r} length {len(value)} > maxLength {max_len}")
    elif ptype == "array":
        if not isinstance(value, list):
            raise ManifestValidationError(f"Config key {key!r} must be an array, got {type(value).__name__}")
        min_items = prop_schema.get("minItems")
        max_items = prop_schema.get("maxItems")
        if min_items is not None and len(value) < min_items:
            raise ManifestValidationError(f"Config key {key!r} has {len(value)} items (< minItems {min_items})")
        if max_items is not None and len(value) > max_items:
            raise ManifestValidationError(f"Config key {key!r} has {len(value)} items (> maxItems {max_items})")
        items_spec = prop_schema.get("items")
        if items_spec is not None:
            itype = items_spec["type"]
            item_enum = items_spec.get("enum")
            for idx, item in enumerate(value):
                if itype == "integer" and type(item) is not int:
                    raise ManifestValidationError(f"Config key {key!r}[{idx}] must be integer")
                if itype == "number" and not _is_finite_number(item):
                    raise ManifestValidationError(f"Config key {key!r}[{idx}] must be finite number")
                if itype == "boolean" and type(item) is not bool:
                    raise ManifestValidationError(f"Config key {key!r}[{idx}] must be boolean")
                if itype == "string" and not isinstance(item, str):
                    raise ManifestValidationError(f"Config key {key!r}[{idx}] must be string")
                if item_enum is not None and item not in item_enum:
                    raise ManifestValidationError(
                        f"Config key {key!r}[{idx}]={item!r} not in allowed enum {item_enum!r}"
                    )
    else:
        raise ManifestValidationError(f"Unsupported configSchema type {ptype!r} for {key!r}")

    enum_vals = prop_schema.get("enum")
    if enum_vals is not None and value not in enum_vals:
        raise ManifestValidationError(f"Config key {key!r}={value!r} not in allowed enum {enum_vals!r}")
    return deepcopy(value)


def validate_config_schema(raw_schema):
    """Validate and normalize the supported JSON Schema subset for module configSchema."""
    if raw_schema is None:
        return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    if not isinstance(raw_schema, dict):
        raise ManifestValidationError("configSchema must be a JSON object")
    if not raw_schema:
        return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}

    schema_type = raw_schema.get("type", "object")
    if schema_type != "object":
        raise ManifestValidationError(f"configSchema root type must be 'object', got {schema_type!r}")

    addl = raw_schema.get("additionalProperties", False)
    if type(addl) is not bool:
        raise ManifestValidationError("configSchema.additionalProperties must be a boolean")

    raw_props = raw_schema.get("properties", {})
    if not isinstance(raw_props, dict):
        raise ManifestValidationError("configSchema.properties must be an object")

    norm_props = {}
    for key, spec in raw_props.items():
        if not isinstance(key, str) or not _CONFIG_KEY_RE.match(key):
            raise ManifestValidationError(f"Invalid configSchema property name: {key!r}")
        if not isinstance(spec, dict):
            raise ManifestValidationError(f"configSchema property {key!r} must be an object")
        ptype = spec.get("type")
        if ptype not in ALLOWED_CONFIG_TYPES:
            raise ManifestValidationError(
                f"configSchema property {key!r} has unsupported type {ptype!r}; allowed: {ALLOWED_CONFIG_TYPES}"
            )
        norm = {"type": ptype}
        if "description" in spec:
            if not isinstance(spec["description"], str):
                raise ManifestValidationError(f"configSchema property {key!r}.description must be a string")
            norm["description"] = spec["description"]

        if ptype in ("integer", "number"):
            allow_f = ptype == "number"
            lo = _extract_bound(spec, "minimum", "min", key, allow_float=allow_f)
            hi = _extract_bound(spec, "maximum", "max", key, allow_float=allow_f)
            if lo is not None and hi is not None and lo > hi:
                raise ManifestValidationError(f"configSchema property {key!r} has min {lo} > max {hi}")
            if lo is not None:
                norm["minimum"] = lo
            if hi is not None:
                norm["maximum"] = hi
        elif ptype == "string":
            lo = _extract_bound(spec, "minLength", "min", key)
            hi = _extract_bound(spec, "maxLength", "max", key)
            if lo is not None and lo < 0:
                raise ManifestValidationError(f"configSchema property {key!r} minLength cannot be negative")
            if lo is not None and hi is not None and lo > hi:
                raise ManifestValidationError(f"configSchema property {key!r} minLength {lo} > maxLength {hi}")
            if lo is not None:
                norm["minLength"] = lo
            if hi is not None:
                norm["maxLength"] = hi
        elif ptype == "array":
            lo = _extract_bound(spec, "minItems", "min", key)
            hi = _extract_bound(spec, "maxItems", "max", key)
            if lo is not None and lo < 0:
                raise ManifestValidationError(f"configSchema property {key!r} minItems cannot be negative")
            if lo is not None and hi is not None and lo > hi:
                raise ManifestValidationError(f"configSchema property {key!r} minItems {lo} > maxItems {hi}")
            if lo is not None:
                norm["minItems"] = lo
            if hi is not None:
                norm["maxItems"] = hi
            if "items" in spec:
                items_spec = spec["items"]
                if not isinstance(items_spec, dict) or items_spec.get("type") not in ALLOWED_ITEM_TYPES:
                    raise ManifestValidationError(
                        f"configSchema property {key!r}.items must specify type in {ALLOWED_ITEM_TYPES}"
                    )
                norm_items = {"type": items_spec["type"]}
                if "enum" in items_spec:
                    if not isinstance(items_spec["enum"], list) or not items_spec["enum"]:
                        raise ManifestValidationError(f"configSchema property {key!r}.items.enum must be a non-empty list")
                    norm_items["enum"] = deepcopy(items_spec["enum"])
                norm["items"] = norm_items

        if "enum" in spec:
            ev = spec["enum"]
            if not isinstance(ev, list) or not ev:
                raise ManifestValidationError(f"configSchema property {key!r}.enum must be a non-empty list")
            norm["enum"] = deepcopy(ev)
            for candidate in ev:
                _validate_value_against_prop(key, candidate, {k: v for k, v in norm.items() if k != "enum"})

        if "default" in spec:
            norm["default"] = _validate_value_against_prop(key, spec["default"], norm)

        norm_props[key] = norm

    raw_req = raw_schema.get("required", [])
    if not isinstance(raw_req, list) or not all(isinstance(k, str) for k in raw_req):
        raise ManifestValidationError("configSchema.required must be a list of property name strings")
    for req_key in raw_req:
        if req_key not in norm_props:
            raise ManifestValidationError(f"configSchema.required references undefined property {req_key!r}")

    return {
        "type": "object",
        "properties": norm_props,
        "required": list(dict.fromkeys(raw_req)),
        "additionalProperties": addl,
    }


def schema_defaults(config_schema):
    norm = validate_config_schema(config_schema)
    return {
        key: deepcopy(spec["default"])
        for key, spec in norm["properties"].items()
        if "default" in spec
    }


def validate_config(config, config_schema, default_config=None, apply_defaults=True):
    """Validate a module config dict against normalized configSchema (strict fail-closed)."""
    norm_schema = validate_config_schema(config_schema)
    if not isinstance(config, dict):
        raise ManifestValidationError("Module config must be a JSON object")

    merged = {}
    if apply_defaults:
        merged.update(schema_defaults(norm_schema))
        if default_config is not None:
            if not isinstance(default_config, dict):
                raise ManifestValidationError("defaultConfig must be a JSON object")
            merged.update(deepcopy(default_config))
    merged.update(deepcopy(config))

    props = norm_schema["properties"]
    addl = norm_schema["additionalProperties"]
    validated = {}

    for key, val in merged.items():
        if key not in props:
            if not addl:
                raise ManifestValidationError(
                    f"Unknown config key {key!r} (additionalProperties=false; allowed: {sorted(props)})"
                )
            validated[key] = deepcopy(val)
            continue
        validated[key] = _validate_value_against_prop(key, val, props[key])

    for req_key in norm_schema["required"]:
        if req_key not in validated:
            raise ManifestValidationError(f"Missing required config key {req_key!r}")

    return validated


def validate_manifest(payload):
    """Validate and normalize a declarative module.json (schemaVersion=1) payload."""
    if not isinstance(payload, dict):
        raise ManifestValidationError("module.json root must be a JSON object")

    schema_ver = payload.get("schemaVersion")
    if type(schema_ver) is not int or schema_ver != MANIFEST_SCHEMA_VERSION:
        raise ManifestValidationError(
            f"Unsupported module.json schemaVersion: {schema_ver!r} (expected {MANIFEST_SCHEMA_VERSION})"
        )

    abi_ver = payload.get("abiVersion")
    if type(abi_ver) is not int or abi_ver != SUPPORTED_ABI_VERSION:
        raise ManifestValidationError(
            f"Unsupported abiVersion: {abi_ver!r} (expected {SUPPORTED_ABI_VERSION})"
        )

    module_id = validate_module_id(payload.get("id"))

    name = payload.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 128:
        raise ManifestValidationError("name must be a non-empty string (1..128 chars)")
    name = name.strip()

    version = payload.get("version")
    if not isinstance(version, str) or not _SEMVER_RE.match(version):
        raise ManifestValidationError(f"version must be valid SemVer (e.g. '0.1.0'), got {version!r}")

    lic = payload.get("license")
    if not isinstance(lic, str) or not _LICENSE_RE.match(lic):
        raise ManifestValidationError(f"license must be a valid SPDX identifier (e.g. 'MPL-2.0'), got {lic!r}")

    entry_dylib = _validate_rel_artifact_path(payload.get("entryDylib"), "entryDylib", ".dylib")
    entry_probe = None
    if payload.get("entryProbe") is not None:
        entry_probe = _validate_rel_artifact_path(payload.get("entryProbe"), "entryProbe", ".js")

    raw_targets = payload.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ManifestValidationError("targets must be a non-empty list of {bundleId, minOsVersion} objects")
    norm_targets = []
    seen_targets = set()
    for idx, entry in enumerate(raw_targets):
        if not isinstance(entry, dict):
            raise ManifestValidationError(f"targets[{idx}] must be an object with bundleId and minOsVersion")
        bid = validate_bundle_id(entry.get("bundleId"))
        if bid in seen_targets:
            raise ManifestValidationError(f"Duplicate target bundleId in targets: {bid!r}")
        seen_targets.add(bid)
        min_os = entry.get("minOsVersion")
        if not isinstance(min_os, str) or not _OS_VERSION_RE.match(min_os):
            raise ManifestValidationError(
                f"targets[{idx}].minOsVersion must be a macOS version string like '14.0', got {min_os!r}"
            )
        norm_targets.append({"bundleId": bid, "minOsVersion": min_os})

    raw_caps = payload.get("capabilities")
    if not isinstance(raw_caps, list) or not raw_caps:
        raise ManifestValidationError("capabilities must be a non-empty list of allowed SDK v1 capabilities")
    norm_caps = []
    seen_caps = set()
    for cap in raw_caps:
        c = normalize_capability(cap)
        if c in seen_caps:
            raise ManifestValidationError(f"Duplicate capability in manifest: {c!r}")
        seen_caps.add(c)
        norm_caps.append(c)

    conflict_policy = payload.get("conflictPolicy")
    if not isinstance(conflict_policy, str) or conflict_policy not in ALLOWED_CONFLICT_POLICIES:
        raise ManifestValidationError(
            f"Invalid conflictPolicy {conflict_policy!r}; expected one of {ALLOWED_CONFLICT_POLICIES}"
        )

    config_schema = validate_config_schema(payload.get("configSchema"))
    raw_default_cfg = payload.get("defaultConfig")
    if raw_default_cfg is None:
        default_config = validate_config({}, config_schema, apply_defaults=True)
    else:
        default_config = validate_config(raw_default_cfg, config_schema, apply_defaults=True)

    result = {
        "schemaVersion": MANIFEST_SCHEMA_VERSION,
        "id": module_id,
        "name": name,
        "version": version,
        "license": lic,
        "abiVersion": SUPPORTED_ABI_VERSION,
        "entryDylib": entry_dylib,
        "entryProbe": entry_probe,
        "targets": norm_targets,
        "capabilities": norm_caps,
        "capabilitiesBitmask": capabilities_bitmask(norm_caps),
        "conflictPolicy": conflict_policy,
        "configSchema": config_schema,
        "defaultConfig": default_config,
    }
    if payload.get("native") is not None:
        native = payload["native"]
        if not isinstance(native, dict):
            raise ManifestValidationError("native must be an object containing binarySHA256")
        result["native"] = {"binarySHA256": validate_sha256(native.get("binarySHA256"))}
    for opt_key in ("description", "author", "homepage"):
        if payload.get(opt_key) is not None:
            val = payload[opt_key]
            if not isinstance(val, str) or len(val) > 512:
                raise ManifestValidationError(f"{opt_key} must be a string (<= 512 chars)")
            result[opt_key] = val.strip()
    return result


def load_manifest_file(path):
    target = Path(path)
    if not target.is_file():
        raise ManifestValidationError(f"module.json not found: {target}")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestValidationError(f"Failed to parse module.json ({target}): {exc}") from exc
    return validate_manifest(raw)


def check_manifest_conflicts(candidate_manifest, existing_manifests, *, ignore_module_id=None):
    """Check candidate manifest against installed manifests under conflictPolicy rules.

    Returns a list of structured conflict dicts (empty list when compatible).
    """
    cand = validate_manifest(candidate_manifest)
    cand_targets = {t["bundleId"] for t in cand["targets"]}
    cand_caps = set(cand["capabilities"])
    cand_policy = cand["conflictPolicy"]
    conflicts = []

    for other_raw in existing_manifests:
        other = validate_manifest(other_raw)
        if ignore_module_id is not None and other["id"] == ignore_module_id:
            continue
        if other["id"] == cand["id"]:
            continue
        other_targets = {t["bundleId"] for t in other["targets"]}
        shared_targets = sorted(cand_targets & other_targets)
        if not shared_targets:
            continue
        other_policy = other["conflictPolicy"]
        if cand_policy == "exclusive_per_target" or other_policy == "exclusive_per_target":
            conflicts.append({
                "code": "exclusive_per_target",
                "candidateId": cand["id"],
                "existingId": other["id"],
                "candidatePolicy": cand_policy,
                "existingPolicy": other_policy,
                "sharedTargets": shared_targets,
                "sharedCapabilities": sorted(cand_caps & set(other["capabilities"])),
                "reason": (
                    f"Module {cand['id']!r} conflicts with installed module {other['id']!r} "
                    f"on target(s) {shared_targets} (exclusive_per_target)"
                ),
            })
            continue
        if cand_policy == "exclusive_capability" or other_policy == "exclusive_capability":
            shared_caps = sorted(cand_caps & set(other["capabilities"]))
            if shared_caps:
                conflicts.append({
                    "code": "exclusive_capability",
                    "candidateId": cand["id"],
                    "existingId": other["id"],
                    "candidatePolicy": cand_policy,
                    "existingPolicy": other_policy,
                    "sharedTargets": shared_targets,
                    "sharedCapabilities": shared_caps,
                    "reason": (
                        f"Module {cand['id']!r} conflicts with installed module {other['id']!r} "
                        f"on target(s) {shared_targets} for capability(ies) {shared_caps} "
                        f"(exclusive_capability)"
                    ),
                })
    return conflicts


def assert_no_manifest_conflicts(candidate_manifest, existing_manifests, *, ignore_module_id=None):
    conflicts = check_manifest_conflicts(
        candidate_manifest,
        existing_manifests,
        ignore_module_id=ignore_module_id,
    )
    if conflicts:
        reasons = "; ".join(c["reason"] for c in conflicts)
        raise ManifestConflictError(f"Module conflict policy violation: {reasons}", conflicts=conflicts)
    return []
