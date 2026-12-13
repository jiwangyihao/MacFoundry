"""Configurable DockZeroSlot policy engine with mandatory protected-app exclusions.

Precedence (highest to lowest):
1. Missing / synthetic ':no-bundle:' IDs -> never hide.
2. DEFAULT_PROTECTED_BUNDLE_IDS (Finder, Dock, Terminal, WeChat, Edge, TeRN, iTerm2,
   System Settings) -> NEVER hide under any mode, include list, or policy file.
3. User exclude_bundle_ids (blacklist) -> overrides user include_bundle_ids and all-non-pinned.
4. Pinned or unknown-pin tiles (is_pinned is not False) -> never hide.
5. Fail-safe observer decision: anything other than 'hide' ('show', 'unknown', invalid) -> never hide.
6. Policy mode:
   - 'scoped': only bundle IDs explicitly listed in include_bundle_ids may hide.
   - 'all-non-pinned': any remaining unpinned running bundle ID may hide.
"""
from dataclasses import dataclass
import json
from pathlib import Path

VALID_POLICY_MODES = ("scoped", "all-non-pinned")

# Core daily/system applications that must never be hidden by DockZeroSlot.
DEFAULT_PROTECTED_BUNDLE_IDS = frozenset({
    "com.apple.finder",
    "com.apple.dock",
    "com.apple.Terminal",
    "com.tencent.xinWeChat",
    "com.microsoft.edgemac",
    "so.stencil.tern",
    "com.tern.Tern",
    "com.tern.app",
    "com.googlecode.iterm2",
    "com.apple.systempreferences",
    "com.apple.SystemSettings",
})


def normalize_observer_decision(record):
    """Fail-safe normalization: only exact 'hide'/'show'/'unknown' accepted; else 'unknown'."""
    if not isinstance(record, dict):
        return "unknown"
    decision = record.get("decision")
    if decision in ("hide", "show", "unknown"):
        return decision
    return "unknown"


@dataclass(frozen=True)
class PolicyVerdict:
    bundle_id: str
    decision: str
    allow_hide: bool
    action: str  # 'hide' | 'restore' | 'noop'
    reason: str


@dataclass(frozen=True)
class ZeroSlotPolicy:
    policy_mode: str = "scoped"
    include_bundle_ids: frozenset = frozenset()
    exclude_bundle_ids: frozenset = frozenset()
    protected_bundle_ids: frozenset = DEFAULT_PROTECTED_BUNDLE_IDS

    def __post_init__(self):
        if self.policy_mode not in VALID_POLICY_MODES:
            raise ValueError(f"Invalid policy_mode: {self.policy_mode!r}; expected one of {VALID_POLICY_MODES}")
        # Always enforce the immutable core protected set.
        missing = DEFAULT_PROTECTED_BUNDLE_IDS - set(self.protected_bundle_ids)
        if missing:
            raise ValueError(f"Protected bundle IDs cannot be removed: {sorted(missing)}")

    def is_protected(self, bundle_id):
        return bool(bundle_id) and bundle_id in self.protected_bundle_ids

    def is_excluded(self, bundle_id):
        return bool(bundle_id) and (bundle_id in self.protected_bundle_ids or bundle_id in self.exclude_bundle_ids)

    def is_eligible_bundle(self, bundle_id):
        if not bundle_id or bundle_id.startswith(":no-bundle:"):
            return False
        if self.is_excluded(bundle_id):
            return False
        if self.policy_mode == "scoped":
            return bundle_id in self.include_bundle_ids
        return True

    def evaluate(self, bundle_id, decision, is_pinned=False):
        norm = decision if decision in ("hide", "show", "unknown") else "unknown"
        if not bundle_id or bundle_id.startswith(":no-bundle:"):
            return PolicyVerdict(bundle_id or "", norm, False, "noop", "no_bundle_id")
        if bundle_id in self.protected_bundle_ids:
            return PolicyVerdict(bundle_id, norm, False, "noop", "protected_bundle")
        if bundle_id in self.exclude_bundle_ids:
            return PolicyVerdict(bundle_id, norm, False, "noop", "user_excluded")
        if is_pinned is not False:
            return PolicyVerdict(bundle_id, norm, False, "noop", "pinned_or_unknown_pin")
        if self.policy_mode == "scoped" and bundle_id not in self.include_bundle_ids:
            return PolicyVerdict(bundle_id, norm, False, "noop", "outside_scoped_include")
        if norm == "hide":
            return PolicyVerdict(bundle_id, norm, True, "hide", "eligible_hide")
        if norm == "show":
            return PolicyVerdict(bundle_id, norm, False, "restore", "observer_show")
        return PolicyVerdict(bundle_id, norm, False, "restore", "fail_safe_unknown")

    def to_dict(self):
        return {
            "policyMode": self.policy_mode,
            "includeBundleIds": sorted(self.include_bundle_ids),
            "excludeBundleIds": sorted(self.exclude_bundle_ids),
            "protectedBundleIds": sorted(self.protected_bundle_ids),
        }


def _string_list(data, *keys):
    for key in keys:
        if key in data:
            val = data[key]
            if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                raise ValueError(f"Policy field '{key}' must be a list of non-empty strings")
            return [x.strip() for x in val]
    return []


def load_policy_file(path):
    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, dict):
        raise ValueError("Policy file root must be a JSON object")
    mode = raw.get("policyMode", raw.get("policy_mode"))
    if mode is not None and mode not in VALID_POLICY_MODES:
        raise ValueError(f"Invalid policyMode in {path}: {mode!r}")
    return {
        "policy_mode": mode,
        "include_bundle_ids": _string_list(raw, "includeBundleIds", "include_bundle_ids"),
        "exclude_bundle_ids": _string_list(raw, "excludeBundleIds", "exclude_bundle_ids"),
    }


def build_policy(
    policy_mode=None,
    include_bundle_ids=(),
    exclude_bundle_ids=(),
    policy_file=None,
    default_mode="scoped",
):
    file_cfg = load_policy_file(policy_file) if policy_file else {}
    effective_mode = policy_mode or file_cfg.get("policy_mode") or default_mode
    includes = set(file_cfg.get("include_bundle_ids", ()))
    excludes = set(file_cfg.get("exclude_bundle_ids", ()))
    for item in include_bundle_ids or ():
        if item and item.strip():
            includes.add(item.strip())
    for item in exclude_bundle_ids or ():
        if item and item.strip():
            excludes.add(item.strip())
    return ZeroSlotPolicy(
        policy_mode=effective_mode,
        include_bundle_ids=frozenset(includes),
        exclude_bundle_ids=frozenset(excludes),
        protected_bundle_ids=DEFAULT_PROTECTED_BUNDLE_IDS,
    )
