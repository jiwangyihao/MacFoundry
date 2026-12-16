"""Fail-safe persistent Zero-Slot policy and protected bundle exclusion store.

Controls which unpinned applications may be hidden when space-observer reports
decision="hide". Built-in protected bundles (Finder, Dock, Terminal, WeChat,
Edge, Tern, iTerm2, System Settings) are never hidden while protect_defaults=True.
A corrupt policy file fails closed (zero hides allowed).
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

from .admission import ValidationError, validate_bundle_id

POLICY_SCHEMA_VERSION = 1
PRIMARY_POLICY_ENV = "MF_POLICY_PATH"
DEFAULT_POLICY_ENV = "EW_POLICY_PATH"
DEFAULT_POLICY_PATH = Path.home() / ".config" / "MacFoundry" / "zero_slot_policy.json"
ALLOWED_POLICY_MODES = ("all_non_pinned", "all_running", "scoped")
DEFAULT_HIDE_DEBOUNCE_MS = 250
MIN_HIDE_DEBOUNCE_MS = 0
MAX_HIDE_DEBOUNCE_MS = 5000

DEFAULT_PROTECTED_BUNDLE_IDS = (
    "com.apple.finder",
    "com.apple.dock",
    "com.apple.Terminal",
    "com.tencent.xinWeChat",
    "com.microsoft.edgemac",
    "com.tern.Tern",
    "com.tern.app",
    "so.stencil.tern",
    "com.googlecode.iterm2",
    "com.apple.systempreferences",
    "com.apple.SystemSettings",
)


class PolicyCorruptionError(RuntimeError):
    """Raised when the persisted zero-slot policy JSON is malformed or invalid."""


def _utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_policy_path():
    override = os.environ.get(PRIMARY_POLICY_ENV, "").strip() or os.environ.get(DEFAULT_POLICY_ENV, "").strip()
    return Path(override) if override else DEFAULT_POLICY_PATH


def _default_policy_state():
    return {
        "schemaVersion": POLICY_SCHEMA_VERSION,
        "mode": "all_non_pinned",
        "protect_defaults": True,
        "hide_debounce_ms": DEFAULT_HIDE_DEBOUNCE_MS,
        "exclude_bundles": [],
        "include_bundles": [],
        "updated_at": None,
    }


def _validate_bundle_list(value, field_name):
    if not isinstance(value, list):
        raise PolicyCorruptionError(f"{field_name} must be a JSON array")
    out = []
    for item in value:
        try:
            bid = validate_bundle_id(item)
        except ValidationError as exc:
            raise PolicyCorruptionError(f"Invalid bundle ID in {field_name}: {exc}") from exc
        if bid not in out:
            out.append(bid)
    return sorted(out)

def _validate_hide_debounce_ms(value, for_store=True):
    err_cls = PolicyCorruptionError if for_store else ValidationError
    if type(value) is not int or value < MIN_HIDE_DEBOUNCE_MS or value > MAX_HIDE_DEBOUNCE_MS:
        raise err_cls(
            f"hide_debounce_ms must be an integer in [{MIN_HIDE_DEBOUNCE_MS}, {MAX_HIDE_DEBOUNCE_MS}], got {value!r}"
        )
    return value


def _validate_policy_payload(payload):
    if not isinstance(payload, dict):
        raise PolicyCorruptionError("Policy store root must be a JSON object")
    if type(payload.get("schemaVersion")) is not int or payload["schemaVersion"] != POLICY_SCHEMA_VERSION:
        raise PolicyCorruptionError(f"Unsupported policy schemaVersion: {payload.get('schemaVersion')!r}")
    mode = payload.get("mode")
    if not isinstance(mode, str) or mode not in ALLOWED_POLICY_MODES:
        raise PolicyCorruptionError(f"Unsupported policy mode: {mode!r}")
    if type(payload.get("protect_defaults")) is not bool:
        raise PolicyCorruptionError("protect_defaults must be a strict JSON boolean")
    raw_debounce = payload.get("hide_debounce_ms", DEFAULT_HIDE_DEBOUNCE_MS)
    debounce_ms = _validate_hide_debounce_ms(raw_debounce, for_store=True)
    excludes = _validate_bundle_list(payload.get("exclude_bundles"), "exclude_bundles")
    includes = _validate_bundle_list(payload.get("include_bundles"), "include_bundles")
    return {
        "schemaVersion": POLICY_SCHEMA_VERSION,
        "mode": mode,
        "protect_defaults": payload["protect_defaults"],
        "hide_debounce_ms": debounce_ms,
        "exclude_bundles": excludes,
        "include_bundles": includes,
        "updated_at": payload.get("updated_at"),
    }


@dataclass(frozen=True)
class PolicyDecision:
    allow_hide: bool
    code: str
    reason: str
    bundle_id: str
    observer_decision: str
    mode: str
    store_corrupt: bool

    def to_dict(self):
        return {
            "allowHide": self.allow_hide,
            "code": self.code,
            "reason": self.reason,
            "bundleId": self.bundle_id or None,
            "observerDecision": self.observer_decision or None,
            "mode": self.mode or None,
            "storeCorrupt": self.store_corrupt,
        }


class ZeroSlotPolicyStore:
    """Atomic 0600 persistent Zero-Slot filtering policy with fail-closed validation."""

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else default_policy_path()

    def load_raw(self):
        if not self.path.exists():
            return _default_policy_state()
        if not self.path.is_file():
            raise PolicyCorruptionError(f"Policy path is not a regular file: {self.path}")
        try:
            raw = self.path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PolicyCorruptionError(f"Failed to read/parse policy store: {exc}") from exc
        return _validate_policy_payload(payload)

    def _save_atomic(self, data):
        validated = _validate_policy_payload(data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".policy-", suffix=".tmp", dir=str(self.path.parent))
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(validated, indent=2, sort_keys=True) + chr(10))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def status(self):
        exists = self.path.exists()
        try:
            data = self.load_raw()
        except PolicyCorruptionError as exc:
            return {
                "schemaVersion": None,
                "policyPath": str(self.path),
                "exists": exists,
                "corrupt": True,
                "error": str(exc),
                "mode": None,
                "protect_defaults": True,
                "hide_debounce_ms": DEFAULT_HIDE_DEBOUNCE_MS,
                "default_protected_bundles": list(DEFAULT_PROTECTED_BUNDLE_IDS),
                "exclude_bundles": [],
                "include_bundles": [],
                "effective_exclude_bundles": sorted(DEFAULT_PROTECTED_BUNDLE_IDS),
                "updated_at": None,
            }
        effective_ex = set(data["exclude_bundles"])
        if data["protect_defaults"]:
            effective_ex.update(DEFAULT_PROTECTED_BUNDLE_IDS)
        return {
            "schemaVersion": data["schemaVersion"],
            "policyPath": str(self.path),
            "exists": exists,
            "corrupt": False,
            "error": None,
            "mode": data["mode"],
            "protect_defaults": data["protect_defaults"],
            "hide_debounce_ms": data["hide_debounce_ms"],
            "default_protected_bundles": list(DEFAULT_PROTECTED_BUNDLE_IDS),
            "exclude_bundles": list(data["exclude_bundles"]),
            "include_bundles": list(data["include_bundles"]),
            "effective_exclude_bundles": sorted(effective_ex),
            "updated_at": data["updated_at"],
        }

    def update(
        self,
        mode=None,
        protect_defaults=None,
        hide_debounce_ms=None,
        add_exclude=None,
        remove_exclude=None,
        add_include=None,
        remove_include=None,
        reset=False,
    ):
        data = _default_policy_state() if reset else self.load_raw()
        if mode is not None:
            if not isinstance(mode, str) or mode not in ALLOWED_POLICY_MODES:
                raise ValidationError(f"Unsupported policy mode: {mode!r}; expected one of {ALLOWED_POLICY_MODES}")
            data["mode"] = mode
        if protect_defaults is not None:
            if type(protect_defaults) is not bool:
                raise ValidationError("protect_defaults must be a boolean")
            data["protect_defaults"] = protect_defaults
        if hide_debounce_ms is not None:
            data["hide_debounce_ms"] = _validate_hide_debounce_ms(hide_debounce_ms, for_store=False)
        excludes = set(data["exclude_bundles"])
        includes = set(data["include_bundles"])
        for bid in (add_exclude or []):
            excludes.add(validate_bundle_id(bid))
        for bid in (remove_exclude or []):
            excludes.discard(validate_bundle_id(bid))
        for bid in (add_include or []):
            includes.add(validate_bundle_id(bid))
        for bid in (remove_include or []):
            includes.discard(validate_bundle_id(bid))
        data["exclude_bundles"] = sorted(excludes)
        data["include_bundles"] = sorted(includes)
        data["updated_at"] = _utc_now()
        self._save_atomic(data)
        return self.status()

    def evaluate_bundle(self, bundle_id, observer_decision):
        obs = observer_decision if observer_decision in ("hide", "show", "unknown") else "unknown"
        try:
            data = self.load_raw()
        except PolicyCorruptionError as exc:
            return PolicyDecision(
                allow_hide=False, code="policy_store_corrupt", reason=str(exc),
                bundle_id=str(bundle_id or ""), observer_decision=obs, mode="", store_corrupt=True,
            )
        mode = data["mode"]
        try:
            bid = validate_bundle_id(bundle_id)
        except ValidationError as exc:
            return PolicyDecision(
                allow_hide=False, code="invalid_bundle_id", reason=str(exc),
                bundle_id=str(bundle_id or ""), observer_decision=obs, mode=mode, store_corrupt=False,
            )
        if obs != "hide":
            return PolicyDecision(
                allow_hide=False, code=f"observer_{obs}", reason=f"Observer decision is {obs}; never hide",
                bundle_id=bid, observer_decision=obs, mode=mode, store_corrupt=False,
            )
        if data["protect_defaults"] and bid in DEFAULT_PROTECTED_BUNDLE_IDS:
            return PolicyDecision(
                allow_hide=False, code="protected_default", reason=f"{bid} is in DEFAULT_PROTECTED_BUNDLE_IDS",
                bundle_id=bid, observer_decision=obs, mode=mode, store_corrupt=False,
            )
        if bid in data["exclude_bundles"]:
            return PolicyDecision(
                allow_hide=False, code="excluded_by_user", reason=f"{bid} is in user exclude_bundles",
                bundle_id=bid, observer_decision=obs, mode=mode, store_corrupt=False,
            )
        if mode == "scoped":
            if bid not in data["include_bundles"]:
                return PolicyDecision(
                    allow_hide=False, code="not_in_scoped_include", reason=f"{bid} is not in scoped include_bundles",
                    bundle_id=bid, observer_decision=obs, mode=mode, store_corrupt=False,
                )
            return PolicyDecision(
                allow_hide=True, code="allowed_scoped", reason=f"{bid} explicitly included under scoped policy",
                bundle_id=bid, observer_decision=obs, mode=mode, store_corrupt=False,
            )
        return PolicyDecision(
            allow_hide=True, code=f"allowed_{mode}", reason=f"{bid} permitted under {mode} policy",
            bundle_id=bid, observer_decision=obs, mode=mode, store_corrupt=False,
        )
