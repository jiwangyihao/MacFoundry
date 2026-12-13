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
import time
from typing import Optional

VALID_POLICY_MODES = ("scoped", "all-non-pinned")
DEFAULT_HIDE_DEBOUNCE_MS = 250.0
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


@dataclass(frozen=True)
class DebounceAction:
    bundle_id: str
    decision: str
    action: str  # 'hide_now' | 'pending_hide' | 'restore_now' | 'cancelled_hide' | 'noop'
    cancelled_pending: bool = False
    due_at: Optional[float] = None


class AsymmetricHideDebouncer:
    """Asymmetric fail-safe debouncer: delay hide, execute show/unknown in 0ms.

    - decision == 'hide': waits hide_debounce_ms before emitting 'hide_now'; any
      'show' or 'unknown' (e.g. Cmd+H) received before deadline immediately
      cancels the pending hide with 0 hideOps and zero Dock flicker.
    - decision == 'show' or 'unknown': 0ms immediate effect; restores immediately
      if currently hidden, and cancels any queued hide immediately.
    """

    def __init__(self, hide_debounce_ms=DEFAULT_HIDE_DEBOUNCE_MS, clock=time.monotonic):
        if hide_debounce_ms is None or float(hide_debounce_ms) < 0.0:
            raise ValueError(f"hide_debounce_ms must be >= 0, got {hide_debounce_ms!r}")
        self.hide_debounce_ms = float(hide_debounce_ms)
        self._clock = clock
        self._pending = {}  # bundle_id -> due monotonic timestamp
        self._hidden = set()
        self.cancelled_hides = 0
        self.deferred_hides = 0
        self.committed_hides = 0
        self.immediate_restores = 0
        self.unknown_fail_safe_events = 0
    def _now(self, now):
        return float(self._clock() if now is None else now)

    def feed(self, bundle_id, decision, now=None):
        t = self._now(now)
        norm = decision if decision in ("hide", "show", "unknown") else "unknown"
        if norm == "unknown":
            self.unknown_fail_safe_events += 1

        if norm == "hide":
            if bundle_id in self._hidden:
                return DebounceAction(bundle_id, "hide", "noop", False, None)
            if self.hide_debounce_ms == 0.0:
                self._pending.pop(bundle_id, None)
                self._hidden.add(bundle_id)
                self.committed_hides += 1
                return DebounceAction(bundle_id, "hide", "hide_now", False, t)
            if bundle_id in self._pending:
                due = self._pending[bundle_id]
                if t >= due:
                    del self._pending[bundle_id]
                    self._hidden.add(bundle_id)
                    self.committed_hides += 1
                    return DebounceAction(bundle_id, "hide", "hide_now", False, due)
                return DebounceAction(bundle_id, "hide", "pending_hide", False, due)
            due = t + (self.hide_debounce_ms / 1000.0)
            self._pending[bundle_id] = due
            return DebounceAction(bundle_id, "hide", "pending_hide", False, due)

        # show or unknown -> 0ms immediate: cancel pending hide and restore immediately if hidden.
        cancelled = bundle_id in self._pending
        if cancelled:
            del self._pending[bundle_id]
            self.cancelled_hides += 1
        if bundle_id in self._hidden:
            self._hidden.discard(bundle_id)
            self.immediate_restores += 1
            return DebounceAction(bundle_id, norm, "restore_now", cancelled, None)
        if cancelled:
            return DebounceAction(bundle_id, norm, "cancelled_hide", True, None)
        return DebounceAction(bundle_id, norm, "noop", False, None)

    def flush_due(self, now=None):
        t = self._now(now)
        due_items = sorted((due, bid) for bid, due in self._pending.items() if t >= due)
        actions = []
        for due, bid in due_items:
            del self._pending[bid]
            self._hidden.add(bid)
            self.committed_hides += 1
            actions.append(DebounceAction(bid, "hide", "hide_now", False, due))
        return actions

    def defer_pending(self, bundle_id, now=None):
        """Slide an active pending hide deadline forward by hide_debounce_ms while an onscreen window is still seen."""
        if bundle_id not in self._pending:
            return False
        t = self._now(now)
        self._pending[bundle_id] = t + (self.hide_debounce_ms / 1000.0)
        self.deferred_hides += 1
        return True

    def next_due_in(self, now=None):
        if not self._pending:
            return None
        t = self._now(now)
        return max(0.0, min(self._pending.values()) - t)

    def is_pending(self, bundle_id):
        return bundle_id in self._pending

    def is_hidden(self, bundle_id):
        return bundle_id in self._hidden

    def mark_hidden(self, bundle_id):
        self._pending.pop(bundle_id, None)
        self._hidden.add(bundle_id)

    def mark_visible(self, bundle_id):
        self._pending.pop(bundle_id, None)
        self._hidden.discard(bundle_id)

    def forget(self, bundle_id):
        """Forget pending/hidden state for an exited application."""
        self._pending.pop(bundle_id, None)
        self._hidden.discard(bundle_id)

    def sync_hidden(self, stashed_bundles):
        self._hidden = set(stashed_bundles or ())
        for bid in list(self._pending):
            if bid in self._hidden:
                del self._pending[bid]

    def stats(self):
        return {
            "hideDebounceMs": self.hide_debounce_ms,
            "pendingCount": len(self._pending),
            "pendingBundles": sorted(self._pending),
            "hiddenCount": len(self._hidden),
            "hiddenBundles": sorted(self._hidden),
            "cancelledHides": self.cancelled_hides,
            "deferredHides": self.deferred_hides,
            "committedHides": self.committed_hides,
            "immediateRestores": self.immediate_restores,
            "unknownFailSafeEvents": self.unknown_fail_safe_events,
        }
