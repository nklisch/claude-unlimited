"""Classifies upstream response metadata into explicit Observation types.

Pure, deterministic, no I/O. Takes only response metadata — the status code
and an allowlist of header values the Proxy module extracts — never response
bodies. That is what lets the Daemon forward request and response bodies as
opaque streams while still making Rotation decisions from structured data.

Only a usage snapshot at or above the threshold, or quota exhaustion,
triggers Rotation. A bare rate-limit never does.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional


@dataclass(frozen=True)
class ModelWindow:
    """One model's own weekly allowance on an account, e.g. Fable at 26%.

    Only the provider's usage ENDPOINT reports these (no response header is
    model-scoped), so they arrive from usage_probe, never from real traffic.
    Observed and displayed; routing reads them only through
    ProfileRuntime.blocked_models."""
    name: str                          # the provider's display name, e.g. "Fable"
    percent: float                     # 0-100
    resets_at: Optional[datetime]
    active: bool = False               # provider's "this limit is binding" hint; never routed on


@dataclass(frozen=True)
class LimitResetGrant:
    """One available manual usage-reset grant reported by Anthropic's
    `cedar_ember` block on `/api/oauth/usage?cedar_ember=1&skip_spend=1`.

    Fields are kept dynamic (raw provider strings for `kind`, `label`,
    `clears`, and `unavailable_reason`) rather than a closed enum so any new
    reset type or window Anthropic adds appears in the UI automatically."""
    id: str = ""
    label: str = ""
    kind: Optional[str] = None
    resets_left: int = 0
    resets_total: Optional[int] = None
    clears: tuple[str, ...] = ()
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    paused: bool = False
    usable_now: bool = False
    use_requires_limit: bool = True
    gives_back_weekly: bool = False
    unavailable_reason: Optional[str] = None


@dataclass(frozen=True)
class UsageSnapshot:
    percent: Optional[float]
    resets_at: Optional[datetime]
    confidence: str  # "measured" | "estimated"
    percent_7d: Optional[float] = None  # the unified-7d sibling of `percent`; router.usage_state() weighs it against the switch threshold exactly as it does `percent`
    resets_at_7d: Optional[datetime] = None
    # What the two window slots above represent. Anthropic may report either
    # or both windows, while a codex-kind Profile may report a
    # single window of some other duration (e.g. "weekly"), so the label is
    # carried rather than assumed. None means the Anthropic default of
    # 5h/7d.
    window_label: Optional[str] = None
    window_label_7d: Optional[str] = None
    # Per-model windows. None = this source cannot see them (every real
    # response), so whatever is already known is KEPT; a tuple, even empty,
    # comes from a usage read and replaces it.
    model_windows: Optional[tuple["ModelWindow", ...]] = None
    # Available manual usage-reset grants (`cedar_ember.grants`), from usage
    # endpoint reads only. None = not reported (keep existing); tuple replaces.
    limit_resets: Optional[tuple["LimitResetGrant", ...]] = None
    # True when this snapshot came from a read-only usage endpoint poll
    # (/api/oauth/usage, /wham/usage) rather than a real inference response.
    # A usage read updates quota numbers without claiming inference succeeded,
    # so it must not clear an active cooldown or reset its backoff streak.
    from_usage_endpoint: bool = False


@dataclass(frozen=True)
class QuotaExhausted:
    resets_at: Optional[datetime]
    # Which window the provider rejected: "5h" or "7d" (Anthropic's per-window
    # status headers). None = not reported (the codex backend names none), in
    # which case `resets_at` is all that is known.
    window: Optional[str] = None


@dataclass(frozen=True)
class ShortRateLimit:
    retry_after_seconds: Optional[float]


@dataclass(frozen=True)
class ProviderUnavailable:
    retry_after_seconds: Optional[float]


@dataclass(frozen=True)
class AuthInvalid:
    pass


@dataclass(frozen=True)
class Unknown:
    status_code: int


Observation = UsageSnapshot | QuotaExhausted | ShortRateLimit | ProviderUnavailable | AuthInvalid | Unknown


# The unified rate-limit headers Anthropic returns, and their wire format:
#   anthropic-ratelimit-unified-status: allowed | rejected
#   anthropic-ratelimit-unified-5h-status: allowed | rejected
#   anthropic-ratelimit-unified-5h-reset: 1787191800    Unix epoch seconds, not ISO 8601
#   anthropic-ratelimit-unified-5h-utilization: 0.61    0-1 float, not a remaining/limit pair
#   anthropic-ratelimit-unified-7d-status / -reset / -utilization: same shapes
#   anthropic-ratelimit-unified-reset: 1787191800
#   anthropic-ratelimit-unified-overage-status: allowed | rejected
ALLOWED_HEADERS = (
    "anthropic-ratelimit-unified-status",
    "anthropic-ratelimit-unified-5h-status",
    "anthropic-ratelimit-unified-5h-utilization",
    "anthropic-ratelimit-unified-5h-reset",
    "anthropic-ratelimit-unified-7d-status",
    "anthropic-ratelimit-unified-7d-utilization",
    "anthropic-ratelimit-unified-7d-reset",
    "anthropic-ratelimit-unified-reset",
    "anthropic-ratelimit-unified-overage-status",
    "retry-after",
)


def classify(status_code: int, headers: dict[str, str], now: datetime) -> Observation:
    """headers must already have lowercased keys and be restricted to
    ALLOWED_HEADERS by the caller (the Proxy module); this function does not
    filter them."""

    if status_code == 401:
        return AuthInvalid()

    # 403 is deliberately NOT AuthInvalid. 401 (authentication_error) means
    # the credential is rejected; 403 (permission_error) means the
    # credential is valid but isn't allowed to do this specific thing,
    # usually a model it isn't scoped for. Treating them alike would mark a
    # Profile "needs re-authentication" over a model choice. It falls
    # through to Unknown, which gateway.py relays untouched and may retry
    # once against default_model — see
    # gateway._maybe_retry_with_default_model.

    if status_code == 429:
        # The two windows are checked independently, not as `5h or 7d`: a
        # Profile can have 5h headroom while the weekly cap is what rejected
        # the request. Collapsing them would misclassify quota exhaustion as
        # a bare rate-limit, and the Router would cooldown-and-retry the same
        # Profile instead of rotating away. Each window reports its own reset
        # time.
        status_5h = headers.get("anthropic-ratelimit-unified-5h-status")
        status_7d = headers.get("anthropic-ratelimit-unified-7d-status")
        if status_5h == "rejected":
            resets_at = _parse_reset(headers.get("anthropic-ratelimit-unified-5h-reset"))
            return QuotaExhausted(resets_at=resets_at, window="5h")
        if status_7d == "rejected":
            resets_at = _parse_reset(headers.get("anthropic-ratelimit-unified-7d-reset"))
            return QuotaExhausted(resets_at=resets_at, window="7d")
        retry_after = _parse_float(headers.get("retry-after"))
        return ShortRateLimit(retry_after_seconds=retry_after)

    if status_code == 529 or status_code == 503:
        retry_after = _parse_float(headers.get("retry-after"))
        return ProviderUnavailable(retry_after_seconds=retry_after)

    if 200 <= status_code < 300:
        snapshot = _usage_snapshot_from_headers(headers)
        if snapshot is not None:
            return snapshot

    return Unknown(status_code=status_code)


def _usage_snapshot_from_headers(headers: dict[str, str]) -> Optional[UsageSnapshot]:
    utilization = _parse_float(headers.get("anthropic-ratelimit-unified-5h-utilization"))
    utilization_7d = _parse_float(headers.get("anthropic-ratelimit-unified-7d-utilization"))
    utilization = utilization if utilization is not None and math.isfinite(utilization) and utilization >= 0 else None
    utilization_7d = utilization_7d if utilization_7d is not None and math.isfinite(utilization_7d) and utilization_7d >= 0 else None
    if utilization is None and utilization_7d is None:
        return None
    percent = round(utilization * 100, 2) if utilization is not None else None
    resets_at = _parse_reset(headers.get("anthropic-ratelimit-unified-5h-reset")) if utilization is not None else None
    percent_7d = round(utilization_7d * 100, 2) if utilization_7d is not None else None
    resets_at_7d = _parse_reset(headers.get("anthropic-ratelimit-unified-7d-reset")) if utilization_7d is not None else None

    return UsageSnapshot(percent=percent, resets_at=resets_at, confidence="measured",
                          percent_7d=percent_7d, resets_at_7d=resets_at_7d)


def _parse_float(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _parse_reset(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    # Anthropic sends Unix epoch seconds, so try that first; fall back to
    # ISO 8601 in case another endpoint or version sends that instead.
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
