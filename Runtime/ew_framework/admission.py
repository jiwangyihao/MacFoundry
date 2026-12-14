"""Two-gate owner admission and persistent approval/revocation store.

Gate 1: explicit owner environment opt-in (env_opt_in), default False, never
inferred from SIP, Accessibility, or preflight observations.
Gate 2: explicit module code version (module_id + code_sha256) bound to one
explicit target bundle identifier (wildcards and empty targets rejected).
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

SCHEMA_VERSION = 1
PRIMARY_STORE_ENV = "MF_STATE_PATH"
DEFAULT_STORE_ENV = "EW_STATE_PATH"
DEFAULT_STORE_PATH = Path.home() / ".config" / "ExtensionWorkbench" / "admission.json"
ALLOWED_MODULE_KINDS = ("identity_probe", "read_only_hook_probe", "native_dylib_probe", "dock_zero_slot")

_MODULE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class ValidationError(ValueError):
    """Raised when a module ID, bundle ID, SHA-256 digest, or kind is invalid."""


class StoreCorruptionError(RuntimeError):
    """Raised when the persisted admission store is malformed or tampered."""


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_store_path():
    override = os.environ.get(PRIMARY_STORE_ENV, "").strip() or os.environ.get(DEFAULT_STORE_ENV, "").strip()
    return Path(override) if override else DEFAULT_STORE_PATH


def validate_module_id(module_id):
    if not isinstance(module_id, str) or not _MODULE_ID_RE.match(module_id) or ".." in module_id:
        raise ValidationError(f"Invalid module_id: {module_id!r}")
    return module_id


def validate_bundle_id(bundle_id):
    if not isinstance(bundle_id, str) or len(bundle_id) > 255 or not _BUNDLE_ID_RE.match(bundle_id):
        raise ValidationError(f"Invalid explicit target_bundle_id (wildcards/empty rejected): {bundle_id!r}")
    return bundle_id


def validate_sha256(digest):
    if not isinstance(digest, str) or not _SHA256_RE.match(digest):
        raise ValidationError(f"Invalid SHA-256 hex digest: {digest!r}")
    return digest.lower()


def validate_module_kind(kind):
    if not isinstance(kind, str) or kind not in ALLOWED_MODULE_KINDS:
        raise ValidationError(f"Unsupported module_kind: {kind!r}; expected one of {ALLOWED_MODULE_KINDS}")
    return kind


def sha256_file(path):
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Module artifact not found or not a regular file: {target}")
    hasher = hashlib.sha256()
    with target.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def approval_key(module_id, target_bundle_id):
    return f"{module_id}::{target_bundle_id}"


@dataclass(frozen=True)
class AdmissionDecision:
    allowed: bool
    code: str
    reason: str
    gate1_env_opt_in: bool
    gate2_module_approved: bool
    store_corrupt: bool
    module_id: str
    target_bundle_id: str
    actual_sha256: str
    approved_sha256: str
    approval_status: str
    store_path: str

    def to_dict(self):
        return {
            "allowed": self.allowed,
            "code": self.code,
            "reason": self.reason,
            "gate1EnvOptIn": self.gate1_env_opt_in,
            "gate2ModuleApproved": self.gate2_module_approved,
            "storeCorrupt": self.store_corrupt,
            "moduleId": self.module_id or None,
            "targetBundleId": self.target_bundle_id or None,
            "actualSha256": self.actual_sha256 or None,
            "approvedSha256": self.approved_sha256 or None,
            "approvalStatus": self.approval_status or None,
            "storePath": self.store_path,
        }


def _empty_state():
    return {
        "schemaVersion": SCHEMA_VERSION,
        "env_opt_in": False,
        "env_updated_at": None,
        "env_note": None,
        "approvals": {},
    }


def _validate_store_payload(payload):
    if not isinstance(payload, dict):
        raise StoreCorruptionError("Admission store root must be a JSON object")
    if type(payload.get("schemaVersion")) is not int or payload["schemaVersion"] != SCHEMA_VERSION:
        raise StoreCorruptionError(f"Unsupported schemaVersion: {payload.get('schemaVersion')!r}")
    if type(payload.get("env_opt_in")) is not bool:
        raise StoreCorruptionError("env_opt_in must be a strict JSON boolean")
    approvals = payload.get("approvals")
    if not isinstance(approvals, dict):
        raise StoreCorruptionError("approvals must be a JSON object")
    normalized = {}
    for key, entry in approvals.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            raise StoreCorruptionError(f"Malformed approval entry for key {key!r}")
        try:
            mid = validate_module_id(entry.get("module_id"))
            tid = validate_bundle_id(entry.get("target_bundle_id"))
            digest = validate_sha256(entry.get("code_sha256"))
            kind = validate_module_kind(entry.get("module_kind"))
        except ValidationError as exc:
            raise StoreCorruptionError(f"Invalid approval record {key!r}: {exc}") from exc
        if key != approval_key(mid, tid):
            raise StoreCorruptionError(f"Approval key mismatch: {key!r} != {approval_key(mid, tid)!r}")
        status = entry.get("status")
        if status not in ("approved", "revoked"):
            raise StoreCorruptionError(f"Invalid approval status for {key!r}: {status!r}")
        normalized[key] = {
            "module_id": mid,
            "target_bundle_id": tid,
            "code_sha256": digest,
            "module_kind": kind,
            "status": status,
            "approved_at": entry.get("approved_at"),
            "revoked_at": entry.get("revoked_at"),
            "note": entry.get("note"),
        }
    return {
        "schemaVersion": SCHEMA_VERSION,
        "env_opt_in": payload["env_opt_in"],
        "env_updated_at": payload.get("env_updated_at"),
        "env_note": payload.get("env_note"),
        "approvals": normalized,
    }


class AdmissionStore:
    """Persistent two-gate admission ledger with strict fail-closed validation."""

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else default_store_path()

    def load_raw(self):
        if not self.path.exists():
            return _empty_state()
        if not self.path.is_file():
            raise StoreCorruptionError(f"Admission store path is not a regular file: {self.path}")
        try:
            raw = self.path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StoreCorruptionError(f"Failed to read/parse admission store: {exc}") from exc
        return _validate_store_payload(payload)

    def _save_atomic(self, data):
        validated = _validate_store_payload(data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".admission-", suffix=".tmp", dir=str(self.path.parent))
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

    def env_enable(self, note=None):
        data = self.load_raw()
        data["env_opt_in"] = True
        data["env_updated_at"] = utc_now()
        data["env_note"] = note
        self._save_atomic(data)
        return self.status()

    def env_disable(self, note=None):
        data = self.load_raw()
        data["env_opt_in"] = False
        data["env_updated_at"] = utc_now()
        data["env_note"] = note
        self._save_atomic(data)
        return self.status()

    def approve_module(self, module_id, target_bundle_id, code_sha256=None, module_path=None, module_kind="identity_probe", note=None):
        data = self.load_raw()
        mid = validate_module_id(module_id)
        tid = validate_bundle_id(target_bundle_id)
        kind = validate_module_kind(module_kind)
        if code_sha256 is None and module_path is None:
            raise ValidationError("Either code_sha256 or module_path is required to approve a module")
        computed = sha256_file(module_path) if module_path is not None else None
        provided = validate_sha256(code_sha256) if code_sha256 is not None else None
        if computed is not None and provided is not None and computed != provided:
            raise ValidationError(f"Provided sha256 ({provided}) does not match file sha256 ({computed})")
        digest = computed if computed is not None else provided
        record = {
            "module_id": mid,
            "target_bundle_id": tid,
            "code_sha256": digest,
            "module_kind": kind,
            "status": "approved",
            "approved_at": utc_now(),
            "revoked_at": None,
            "note": note,
        }
        data["approvals"][approval_key(mid, tid)] = record
        self._save_atomic(data)
        return dict(record)

    def revoke_module(self, module_id, target_bundle_id=None, all_targets=False, note=None):
        data = self.load_raw()
        mid = validate_module_id(module_id)
        if all_targets:
            if target_bundle_id is not None:
                raise ValidationError("Cannot combine target_bundle_id with all_targets=True")
            keys = [k for k, v in data["approvals"].items() if v["module_id"] == mid]
        else:
            tid = validate_bundle_id(target_bundle_id)
            key = approval_key(mid, tid)
            keys = [key] if key in data["approvals"] else []
        revoked = []
        now = utc_now()
        for key in sorted(keys):
            entry = data["approvals"][key]
            entry["status"] = "revoked"
            entry["revoked_at"] = now
            if note is not None:
                entry["note"] = note
            revoked.append(dict(entry))
        if revoked:
            self._save_atomic(data)
        return {"revokedCount": len(revoked), "revoked": revoked}

    def status(self):
        exists = self.path.exists()
        try:
            data = self.load_raw()
        except StoreCorruptionError as exc:
            return {
                "schemaVersion": None,
                "storePath": str(self.path),
                "exists": exists,
                "corrupt": True,
                "error": str(exc),
                "env_opt_in": False,
                "env_updated_at": None,
                "env_note": None,
                "approvals": [],
            }
        entries = [dict(data["approvals"][k]) for k in sorted(data["approvals"])]
        return {
            "schemaVersion": data["schemaVersion"],
            "storePath": str(self.path),
            "exists": exists,
            "corrupt": False,
            "error": None,
            "env_opt_in": data["env_opt_in"],
            "env_updated_at": data["env_updated_at"],
            "env_note": data["env_note"],
            "approvals": entries,
        }

    def evaluate(self, module_id, target_bundle_id, code_sha256=None, module_path=None):
        store_str = str(self.path)
        try:
            data = self.load_raw()
        except StoreCorruptionError as exc:
            return AdmissionDecision(
                allowed=False, code="store_corrupt", reason=str(exc),
                gate1_env_opt_in=False, gate2_module_approved=False, store_corrupt=True,
                module_id=str(module_id or ""), target_bundle_id=str(target_bundle_id or ""),
                actual_sha256="", approved_sha256="", approval_status="", store_path=store_str,
            )
        gate1_ok = data["env_opt_in"] is True
        try:
            mid = validate_module_id(module_id)
            tid = validate_bundle_id(target_bundle_id)
        except ValidationError as exc:
            return AdmissionDecision(
                allowed=False, code="invalid_request", reason=str(exc),
                gate1_env_opt_in=gate1_ok, gate2_module_approved=False, store_corrupt=False,
                module_id=str(module_id or ""), target_bundle_id=str(target_bundle_id or ""),
                actual_sha256="", approved_sha256="", approval_status="", store_path=store_str,
            )
        if code_sha256 is None and module_path is None:
            return AdmissionDecision(
                allowed=False, code="invalid_request", reason="Either code_sha256 or module_path is required",
                gate1_env_opt_in=gate1_ok, gate2_module_approved=False, store_corrupt=False,
                module_id=mid, target_bundle_id=tid,
                actual_sha256="", approved_sha256="", approval_status="", store_path=store_str,
            )
        computed = None
        if module_path is not None:
            try:
                computed = sha256_file(module_path)
            except OSError as exc:
                return AdmissionDecision(
                    allowed=False, code="module_file_unreadable", reason=str(exc),
                    gate1_env_opt_in=gate1_ok, gate2_module_approved=False, store_corrupt=False,
                    module_id=mid, target_bundle_id=tid,
                    actual_sha256="", approved_sha256="", approval_status="", store_path=store_str,
                )
        provided = None
        if code_sha256 is not None:
            try:
                provided = validate_sha256(code_sha256)
            except ValidationError as exc:
                return AdmissionDecision(
                    allowed=False, code="invalid_request", reason=str(exc),
                    gate1_env_opt_in=gate1_ok, gate2_module_approved=False, store_corrupt=False,
                    module_id=mid, target_bundle_id=tid,
                    actual_sha256=computed or "", approved_sha256="", approval_status="", store_path=store_str,
                )
        if computed is not None and provided is not None and computed != provided:
            return AdmissionDecision(
                allowed=False, code="sha256_mismatch",
                reason=f"Module file sha256 ({computed}) disagrees with requested sha256 ({provided})",
                gate1_env_opt_in=gate1_ok, gate2_module_approved=False, store_corrupt=False,
                module_id=mid, target_bundle_id=tid,
                actual_sha256=computed, approved_sha256="", approval_status="", store_path=store_str,
            )
        actual_sha = computed if computed is not None else provided
        entry = data["approvals"].get(approval_key(mid, tid))
        approved_sha = entry["code_sha256"] if entry else ""
        approval_status = entry["status"] if entry else "missing"
        gate2_ok = False
        gate2_code = "module_not_approved"
        gate2_reason = f"No approval record for module {mid} targeting {tid}"
        if entry is not None:
            if entry["status"] == "revoked":
                gate2_code = "module_revoked"
                gate2_reason = f"Approval for module {mid} targeting {tid} has been revoked"
            elif entry["code_sha256"] != actual_sha:
                gate2_code = "sha256_mismatch"
                gate2_reason = f"Module {mid} code_sha256 drift: actual {actual_sha} != approved {entry['code_sha256']}"
            else:
                gate2_ok = True
                gate2_code = "approved"
                gate2_reason = "Module version and target host approved"
        if not gate1_ok:
            return AdmissionDecision(
                allowed=False, code="env_not_opted_in",
                reason=f"Gate 1 denied: owner env_opt_in is False (Gate 2 status: {gate2_code})",
                gate1_env_opt_in=False, gate2_module_approved=gate2_ok, store_corrupt=False,
                module_id=mid, target_bundle_id=tid,
                actual_sha256=actual_sha, approved_sha256=approved_sha, approval_status=approval_status,
                store_path=store_str,
            )
        if not gate2_ok:
            return AdmissionDecision(
                allowed=False, code=gate2_code, reason=gate2_reason,
                gate1_env_opt_in=True, gate2_module_approved=False, store_corrupt=False,
                module_id=mid, target_bundle_id=tid,
                actual_sha256=actual_sha, approved_sha256=approved_sha, approval_status=approval_status,
                store_path=store_str,
            )
        return AdmissionDecision(
            allowed=True, code="allowed", reason="Both Gate 1 (env_opt_in) and Gate 2 (module/version/target) satisfied",
            gate1_env_opt_in=True, gate2_module_approved=True, store_corrupt=False,
            module_id=mid, target_bundle_id=tid,
            actual_sha256=actual_sha, approved_sha256=approved_sha, approval_status=approval_status,
            store_path=store_str,
        )
