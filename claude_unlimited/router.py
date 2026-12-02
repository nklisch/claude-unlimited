"""Pure Rotation decision logic. No I/O, no credentials, no network.

choose() picks which Profile should serve the next request. observe() folds
an Observation (see observation.py) into updated per-profile state. Neither
touches an upstream, a keychain, or a clock beyond what is passed in, which
is what keeps them deterministically testable.

Rotation rules:
  - Sticky: stay on the current Profile until either usage window reaches its
    own switch threshold (five-hour or weekly), or it returns quota-exhausted.
  - Never rotate on a bare short rate-limit; that Profile gets a cooldown,
    not a state change away from ELIGIBLE.
  - Order when rotating: Claude subscriptions share one band (the best
    priority among them) and take the soonest reset of the requested model's
    window first (its own weekly window, else the account's weekly reset),
    with priority only breaking ties; api and codex Profiles keep their own
    priority. Stickiness comes first: the order only picks where to go next.
  - A Claude subscription can turn its five-hour check off: its five-hour
    window then neither rotates it away nor orders it.
  - Model room: a request never goes to an account whose usage readback says
    the request's model is spent there while another account has room for it
    (RequestFit.no_room, resolved by the gateway).
  - Fable reservation: a non-Fable request leaves a Claude subscription that
    still has Fable room for another Claude subscription that has spent its
    Fable week, so the shared windows Fable also draws on are kept for Fable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from .observation import (
    AuthInvalid,
    Observation,
    ProviderUnavailable,
    QuotaExhausted,
    ShortRateLimit,
    Unknown,
    UsageSnapshot,
)


class ProfileState(str, Enum):
    ELIGIBLE = "eligible"
    DRAINING = "draining"  # threshold crossed; finish in-flight, no new requests
    EXHAUSTED = "exhausted"  # explicit hard quota
    COOLDOWN = "cooldown"  # short rate-limit or provider-unavailable, temporary
    AUTH_INVALID = "auth_invalid"  # needs user action
    DISABLED = "disabled"  # user turned it off


@dataclass
class ProfileRuntime:
    """Per-Profile state the Router tracks: live and observed, as opposed to
    the configured, persisted claude_unlimited.config.Profile."""

    profile_id: str
    priority: int
    switch_threshold: float
    automatic: bool
    state: ProfileState = ProfileState.ELIGIBLE
    last_usage_percent: Optional[float] = None
    cooldown_until: Optional[datetime] = None
    resets_at: Optional[datetime] = None
    last_usage_percent_7d: Optional[float] = None  # the second (weekly) window
    resets_at_7d: Optional[datetime] = None
    window_label: Optional[str] = None  # None means "assume 5h"; see observation.UsageSnapshot
    window_label_7d: Optional[str] = None  # None means "assume 7d" (Anthropic) or "no second window" (codex); the Dashboard tells them apart by whether last_usage_percent_7d is also None
    # Per-model weekly windows (e.g. Fable), from usage reads only. On an
    # oauth Profile model_spent() reads them; on a codex Profile they are
    # GPT-model availability, which the gateway resolves per request.
    model_usage: tuple = ()
    # Available manual usage-reset grants (`cedar_ember.grants`), display-only.
    limit_resets: tuple = ()
    # Prepaid credits a codex backend reported (issue #6). None = never seen
    # (any non-codex Profile, or one whose backend says nothing about them),
    # which is NOT the same as a reported balance of zero.
    credits_has: Optional[bool] = None
    credits_balance: Optional[float] = None
    # Mirrors Settings.codex_spend_credits for this Profile: may it keep
    # serving on paid credits once its plan window is spent? Plan windows are
    # prepaid, credits are real money per request, so this is off unless the
    # user turned it on.
    may_spend_credits: bool = False
    # Claude model BASE ids whose parity target this codex Profile reports
    # unavailable, precomputed where the parity map and a clock are available
    # (gateway._sync_snapshot). Only says WHICH model families are constrained
    # somewhere in the pool (the gateway's lane activation); whether THIS
    # request can be served is resolved per request into RequestFit.no_room,
    # because two versions of one family can map to different GPT targets.
    blocked_models: frozenset = frozenset()
    credential_seen: Optional[str] = None  # last config.Profile.credential_updated_at this runtime reacted to; see gateway.py's _sync_snapshot
    # Consecutive ShortRateLimit/ProviderUnavailable observations carrying no
    # retry_after_seconds, driving _cooldown_deadline's escalation. Reset to
    # 0 by a successful UsageSnapshot, or by an observation that does carry a
    # retry_after_seconds.
    consecutive_unretryable_failures: int = 0
    weekly_switch_threshold: float = 98.0
    # Claude subscriptions only (the gateway resolves it to True for api and
    # codex Profiles): False leaves the five-hour window out of rotation, for
    # verified accounts with no five-hour cap. Weekly and model limits and the
    # provider's own rejections still apply.
    check_five_hour_limit: bool = True
    # config.Profile.kind (oauth | api | codex). The Fable reservation and the
    # reset-first ordering read it: both act among Claude subscriptions only,
    # and neither moves traffic into a paid key or a GPT-answered account.
    kind: str = "oauth"


@dataclass
class PoolSnapshot:
    profiles: list[ProfileRuntime] = field(default_factory=list)
    current_profile_id: Optional[str] = None


@dataclass(frozen=True)
class RoutingDecision:
    profile_id: Optional[str]
    reason: str  # "sticky" | "rotated" | "no_eligible_profile" | "model_limit_handover" | "model_room_handover" | "model_limit_no_alternative" | "branch_assigned" | "window_handover" | "no_profile_fits_request"


@dataclass(frozen=True)
class RequestFit:
    """What this ONE request needs from an account, decided by the gateway
    (it needs the body, the parity map and the window table — none of which
    this module may read; docs/adr/0009).

    `estimated_tokens` is the conversation's estimated input size on an
    OpenAI backend; `over_capacity` the profile_ids whose backend window it
    exceeds. Only codex Profiles can ever be in that set: Claude Code sizes an
    Anthropic account's window itself.

    `no_room` is the profile_ids whose usage readback says THIS request's
    model is spent there (an oauth model window past its weekly threshold, or
    the GPT target the request resolves to on a codex Profile reported
    unavailable). `bucket` is the request's model family as the provider
    names it ("Fable", "Sonnet", ...), None when unknown or unrestricted;
    rotation also orders Claude subscriptions by that family's own reset
    (rotation_key).

    None (nothing is constrained, no model was read and the body is under the
    cheap byte floor) means "fits everywhere, room everywhere, ordered by each
    account's weekly reset" and costs nothing.

    Per REQUEST, not per snapshot: the facts vary with every body, so they
    cannot live on ProfileRuntime, and they are never a state transition —
    the same account serves every other request."""
    estimated_tokens: int = 0
    over_capacity: frozenset = frozenset()
    no_room: frozenset = frozenset()
    bucket: Optional[str] = None


def fits(p: ProfileRuntime, fit: Optional[RequestFit]) -> bool:
    """Whether this account's backend can hold this request at all."""
    return fit is None or p.profile_id not in fit.over_capacity


def has_room(p: ProfileRuntime, fit: Optional[RequestFit]) -> bool:
    """Whether this account's usage readback leaves room for this request's
    model. Derived per request and never a state transition: the account
    serves every other model exactly as before."""
    return fit is None or p.profile_id not in fit.no_room


# The bucket the Fable reservation is about, expressed as a model id so
# openai_models' own family resolution names it rather than a second
# hardcoded string: model_bucket_name("claude-fable") == "Fable".
FABLE_MODEL_ID = "claude-fable"


def fable_bucket() -> str:
    from .openai_models import model_bucket_name

    return model_bucket_name(FABLE_MODEL_ID)


def same_bucket(a: Optional[str], b: Optional[str]) -> bool:
    """Bucket names compare case-folded: ours come from a model id, the
    provider's from its display name."""
    return isinstance(a, str) and isinstance(b, str) and a.strip().lower() == b.strip().lower()


def model_spent(p: ProfileRuntime, bucket: Optional[str], now: datetime) -> bool:
    """Whether THIS oauth account's usage readback says `bucket`'s own weekly
    window is spent: a `model_usage` window of that name at or past the
    Profile's weekly switch threshold (it is a weekly window), still running.
    A window past its own resets_at is stale, not spent — the next read
    replaces it, and until then it must not hold an account back.

    No such window (api Profiles, a plan without that limit) reads as NOT
    spent. Codex Profiles report GPT-model availability instead, resolved per
    request by the gateway, so they are never spent here."""
    if not bucket or p.kind == "codex":
        return False
    for window in p.model_usage:
        if same_bucket(getattr(window, "name", None), bucket):
            return _window_spent(window.percent, getattr(window, "resets_at", None),
                                 p.weekly_switch_threshold, now)
    return False


def reserves_fable(p: ProfileRuntime, fit: Optional[RequestFit], now: datetime) -> bool:
    """Whether this account should step aside for this request to keep its
    Fable room: a Claude subscription that still has Fable left, and a
    request that is not Fable. Only ever acted on when another Claude
    subscription that has spent its Fable week can take the request
    (fable_spent_subscriptions)."""
    if fit is None or p.kind != "oauth":
        return False
    fable = fable_bucket()
    return not same_bucket(fit.bucket, fable) and not model_spent(p, fable, now)


def fable_spent_subscriptions(candidates: list, now: datetime) -> list:
    """The Claude subscriptions among `candidates` (order kept) whose Fable
    week is spent — where non-Fable work on a Fable-holding Claude account
    goes instead. Never a codex or api account: the reservation must not move
    Claude traffic to a GPT-answered account or a paid key."""
    fable = fable_bucket()
    return [p for p in candidates if p.kind == "oauth" and model_spent(p, fable, now)]


def model_reset_at(p: ProfileRuntime, fit: Optional[RequestFit], now: datetime) -> Optional[datetime]:
    """The future reset timestamp governing THIS request on a Claude OAuth
    account: the requested model family's own weekly window reset when present
    and still in the future (e.g. Fable), else the account's overall weekly
    reset (`resets_at_7d`) when still in the future. None for non-oauth
    accounts or when no future weekly/model reset is known."""
    if p.kind != "oauth":
        return None
    if fit is not None and fit.bucket:
        for window in p.model_usage:
            if same_bucket(getattr(window, "name", None), fit.bucket):
                resets_at = getattr(window, "resets_at", None)
                if resets_at is not None and resets_at > now:
                    return resets_at
    if p.resets_at_7d is not None and p.resets_at_7d > now:
        return p.resets_at_7d
    return None


def _model_reset_sort_key(p: ProfileRuntime, fit: Optional[RequestFit], now: datetime) -> tuple:
    reset_at = model_reset_at(p, fit, now)
    return (0, reset_at) if reset_at is not None else (1, None)


def rotation_key(p: ProfileRuntime, fit: Optional[RequestFit], now: datetime,
                 oauth_band: Optional[int] = None) -> tuple:
    """Rotation ordering key. Among Claude subscriptions (`kind == "oauth"`),
    soonest reset time left for the requested model always comes first, with
    manual `priority` only breaking ties; non-oauth accounts (api, codex) keep
    their own priority band. `oauth_band` is the best priority among the
    Claude subscriptions being ordered: every subscription sorts in that one
    band against the other kinds."""
    band = oauth_band if (p.kind == "oauth" and oauth_band is not None) else p.priority
    return (band, _model_reset_sort_key(p, fit, now), p.priority, _reset_sort_key(p))


def choose(pool: PoolSnapshot, now: datetime, fit: Optional[RequestFit] = None,
           exclude: frozenset = frozenset()) -> RoutingDecision:
    """Pick the account for the next request on the pointer in
    `pool.current_profile_id` — the general rotation pointer, or a model
    lane's own (see gateway's lanes). `exclude` is the accounts already tried
    and failed for this request: they are out before the room filter AND
    before the serve-anyway degrade, so a request is never handed straight
    back to the account that just refused it while another could take it."""
    current = _find(pool, pool.current_profile_id)
    eligible = [
        p
        for p in pool.profiles
        if p.state == ProfileState.ELIGIBLE and (p.automatic or p.profile_id == pool.current_profile_id)
        and p.profile_id not in exclude
    ]
    if not eligible:
        return RoutingDecision(profile_id=None, reason="no_eligible_profile")
    # Over capacity is treated like not-ELIGIBLE, NOT like a spent model:
    # a spent model has "serve anyway, the provider says no" as its honest
    # degrade, but a conversation a backend cannot hold has none — the
    # provider's error would be an OpenAI-shaped 400 the client cannot
    # recover from. So nothing below ever lands on an over-capacity account;
    # when no candidate fits, the gateway turns this reason into the one
    # error the client does recover from (prompt too long → compaction).
    candidates = [p for p in eligible if fits(p, fit)]
    if not candidates:
        return RoutingDecision(profile_id=None, reason="no_profile_fits_request")
    oauth_band = min((p.priority for p in candidates if p.kind == "oauth"), default=None)

    def order(p: ProfileRuntime) -> tuple:
        return rotation_key(p, fit, now, oauth_band)

    current_usable = current is not None and any(p.profile_id == current.profile_id for p in candidates)
    roomy = sorted((p for p in candidates if has_room(p, fit)), key=order)
    if not roomy:
        # Degrade honestly. If no account that could serve has room for
        # this model, serving anyway gets the user the provider's own error,
        # which is the truth; refusing locally invents one. The reason is
        # distinct so the Dashboard can say which happened.
        if current_usable:
            return RoutingDecision(profile_id=current.profile_id, reason="model_limit_no_alternative")
        candidates.sort(key=order)
        return RoutingDecision(profile_id=candidates[0].profile_id, reason="model_limit_no_alternative")

    substitutes = fable_spent_subscriptions(roomy, now)

    def settle(p: ProfileRuntime) -> ProfileRuntime:
        # The winner under the ordinary rules first (sticky, else reset-first
        # ordering), THEN the reservation, only ever swapping one Claude
        # subscription for another — so the user's priority between
        # providers and billing kinds stands.
        if substitutes and reserves_fable(p, fit, now):
            return substitutes[0]
        return p

    if current_usable and has_room(current, fit):
        chosen = settle(current)
        if chosen.profile_id == current.profile_id:
            return RoutingDecision(profile_id=current.profile_id, reason="sticky")
        return RoutingDecision(profile_id=chosen.profile_id, reason="model_room_handover")

    chosen = settle(roomy[0])
    # Naming the reason matters: "rotated" reads as "the account ran out", and
    # this account has not — its model's week has, or the conversation
    # outgrew its backend's window.
    reason = "rotated"
    if current is not None and current.state == ProfileState.ELIGIBLE and current.profile_id not in exclude:
        reason = "window_handover" if not fits(current, fit) else "model_limit_handover"
    return RoutingDecision(profile_id=chosen.profile_id, reason=reason)


def choose_for_new_branch(pool: PoolSnapshot, now: datetime,
                          branch_counts: Optional[dict] = None,
                          exclude: frozenset = frozenset(),
                          fit: Optional[RequestFit] = None) -> RoutingDecision:
    """Pick the account for a NEW conversation branch (a session's main agent
    or one of its subagents) — used only by distribute-mode routing.

    Unlike choose(), this is deliberately NOT sticky and NOT "first by
    priority": its job is to spread branches so one account isn't drained
    while another sits idle. Ordering, in force:

      1. fewest branches currently pinned to it (`branch_counts`) — the
         spreading rule, and it has to come FIRST. Any other leading key
         (priority, utilization) is the same for every branch of a session,
         so every branch would pick the same winner and "each subagent gets
         its own account" would quietly become "all of them share one".
         Count-first makes the assignment round-robin: each account takes a
         branch before any account takes a second.
      2. priority band — decides the order WITHIN a round, so the user's
         preference still says who is used first, second, third. Claude
         subscriptions share one band, as in choose().
      3. soonest reset of the requested model's window, among Claude
         subscriptions (`model_reset_at`), then priority.
      4. least-utilized first (`last_usage_percent`) — accounts are limited
         by usage windows, not request count. A profile with no observation
         yet, or with its five-hour check off, sorts as 0.0, so a fresh
         account is preferred over a part-spent one at the same priority.
      5. `_reset_sort_key` — the same last resort choose() uses.

    Then the same Fable reservation choose() applies: a winner that is a
    Claude subscription with Fable room gives a non-Fable branch to the best
    Fable-spent Claude subscription by this same ordering.

    A depleted account can't be pulled in by this: candidates are ELIGIBLE
    only, so exhausted, draining and cooling-down accounts are already out.

    `branch_counts` is passed IN (derived by Gateway from its pin map) rather
    than read here: this module stays pure — no I/O, no clock, no mutable
    cross-request state — so it remains deterministically testable.

    Candidates must be ELIGIBLE and `automatic`: a manual-only Profile is
    never auto-assigned to a branch (that's what `automatic` means), which is
    a deliberate difference from choose()'s current-pointer exception.
    `exclude` carries the ids already tried and failed for this request, so
    failover picks a genuinely different account. `fit` (see RequestFit)
    rules out the accounts whose backend cannot hold this conversation, the
    same way choose() does."""
    counts = branch_counts or {}
    eligible = [
        p
        for p in pool.profiles
        if p.state == ProfileState.ELIGIBLE and p.automatic and p.profile_id not in exclude
    ]
    if not eligible:
        return RoutingDecision(profile_id=None, reason="no_eligible_profile")
    candidates = [p for p in eligible if fits(p, fit)]
    if not candidates:
        return RoutingDecision(profile_id=None, reason="no_profile_fits_request")
    # Placing a new branch on an account with no room for its model would
    # simply bounce it on the next request. If no account has room, place it
    # anyway and let the provider answer.
    roomy = [p for p in candidates if has_room(p, fit)] or candidates
    oauth_band = min((p.priority for p in roomy if p.kind == "oauth"), default=None)
    roomy.sort(key=lambda p: (
        counts.get(p.profile_id, 0),
        oauth_band if (p.kind == "oauth" and oauth_band is not None) else p.priority,
        _model_reset_sort_key(p, fit, now),
        p.priority,
        p.last_usage_percent if p.check_five_hour_limit and p.last_usage_percent is not None else 0.0,
        _reset_sort_key(p),
        p.profile_id,  # final tie-break so equal candidates order deterministically
    ))
    chosen = roomy[0]
    if reserves_fable(chosen, fit, now):
        substitutes = fable_spent_subscriptions(roomy, now)
        if substitutes:
            chosen = substitutes[0]
    return RoutingDecision(profile_id=chosen.profile_id, reason="branch_assigned")



def observe(pool: PoolSnapshot, profile_id: str, observation: Observation, now: datetime) -> PoolSnapshot:
    """Returns a NEW PoolSnapshot (the input is not mutated) with
    profile_id's runtime state folded in per the observation. Callers own
    persisting it."""

    new_profiles = []
    for p in pool.profiles:
        if p.profile_id != profile_id:
            new_profiles.append(p)
            continue
        new_profiles.append(_apply(p, observation, now))
    return PoolSnapshot(profiles=new_profiles, current_profile_id=pool.current_profile_id)


def _apply(p: ProfileRuntime, observation: Observation, now: datetime) -> ProfileRuntime:
    if isinstance(observation, UsageSnapshot):
        percent, resets_at = observation.percent, observation.resets_at
        window_label = observation.window_label
        if (percent is None and p.last_usage_percent is not None
                and _window_running(p.resets_at, now)):
            percent, resets_at, window_label = p.last_usage_percent, p.resets_at, p.window_label
        percent_7d, resets_at_7d = observation.percent_7d, observation.resets_at_7d
        window_label_7d = observation.window_label_7d
        if (percent_7d is None and p.last_usage_percent_7d is not None
                and p.resets_at_7d is not None and now < p.resets_at_7d):
            # This snapshot says nothing about the weekly window (a response
            # without its headers, a usage read that left it out). That is
            # absence, not a reset: a weekly limit still inside its own
            # window stays known, or the next snapshot would reopen a
            # spent account. It lapses by itself at its own reset time (one
            # with no known reset time could never lapse, so is not kept).
            percent_7d, resets_at_7d = p.last_usage_percent_7d, p.resets_at_7d
            if window_label_7d is None:
                window_label_7d = p.window_label_7d
        # A real response carries no per-model windows (model_windows None):
        # keep the last usage read's, or every request would erase them.
        model_usage = p.model_usage if observation.model_windows is None else tuple(observation.model_windows)
        limit_resets = p.limit_resets if observation.limit_resets is None else tuple(observation.limit_resets)
        # A read-only usage endpoint poll reports quota numbers, NOT that
        # inference works: keep an active cooldown and its failure streak
        # intact until the cooldown expires (still transitioning to DRAINING
        # if a usage window is spent).
        keep_cooldown = (
            observation.from_usage_endpoint
            and p.state == ProfileState.COOLDOWN
            and p.cooldown_until is not None
            and now < p.cooldown_until
        )
        updated = _replace(p, last_usage_percent=percent, resets_at=resets_at,
                            last_usage_percent_7d=percent_7d, resets_at_7d=resets_at_7d,
                            window_label=window_label, window_label_7d=window_label_7d,
                            model_usage=model_usage,
                            limit_resets=limit_resets,
                            consecutive_unretryable_failures=(
                                p.consecutive_unretryable_failures if keep_cooldown else 0
                            ))
        # Each window has its own threshold; the credit exception applies to either.
        next_state = usage_state(updated, now)
        if keep_cooldown and next_state == ProfileState.ELIGIBLE:
            next_state = ProfileState.COOLDOWN
        return _replace(updated, state=next_state)

    if isinstance(observation, QuotaExhausted):
        # The rejection is recorded on the window that was rejected, so what
        # holds the account is always visible in the window numbers (and so
        # recover_expired_cooldowns() can tell a real hold from an unrelated
        # healthy window's reset):
        #   * weekly ("7d"): the weekly fields only. The five-hour numbers are
        #     left exactly as they were — the weekly deadline must not be
        #     written over them. With no reset time reported there is nothing
        #     to record, and the account is held by its state alone.
        #   * five-hour, or a backend that does not say which (codex): the
        #     first window, spent until the reported reset.
        if observation.window == "7d":
            changes = {}
            if observation.resets_at is not None:
                changes = dict(last_usage_percent_7d=100.0, resets_at_7d=observation.resets_at)
        else:
            changes = dict(resets_at=observation.resets_at, last_usage_percent=100.0)
        if _credits_can_serve(p):
            # The plan window is spent, but this Profile has prepaid credits
            # and the user has opted into spending them. The account can
            # still serve, so marking it EXHAUSTED would idle an account that
            # works. The reset is still recorded: when the window refills we
            # want the number, and spend_on_credits() below is what the UI
            # reads to say the requests are being paid for.
            return _replace(p, state=ProfileState.ELIGIBLE, **changes)
        return _replace(p, state=ProfileState.EXHAUSTED, **changes)

    if isinstance(observation, ShortRateLimit):
        streak = _next_unretryable_streak(p, observation.retry_after_seconds)
        cooldown_until = _cooldown_deadline(now, observation.retry_after_seconds, streak)
        return _replace(p, state=ProfileState.COOLDOWN, cooldown_until=cooldown_until,
                         consecutive_unretryable_failures=streak)

    if isinstance(observation, ProviderUnavailable):
        # Availability failover is a separate policy, not quota Rotation.
        # This module only marks a cooldown; whether that cooldown causes a
        # routing change is a Proxy-layer decision.
        streak = _next_unretryable_streak(p, observation.retry_after_seconds)
        cooldown_until = _cooldown_deadline(now, observation.retry_after_seconds, streak)
        return _replace(p, state=ProfileState.COOLDOWN, cooldown_until=cooldown_until,
                         consecutive_unretryable_failures=streak)

    if isinstance(observation, AuthInvalid):
        return _replace(p, state=ProfileState.AUTH_INVALID)

    if isinstance(observation, Unknown):
        return p

    return p


def record_credits(pool: PoolSnapshot, profile_id: str,
                   has_credits: bool, balance: Optional[float]) -> PoolSnapshot:
    """Folds a credit report into one Profile's runtime, returning a NEW
    snapshot. Separate from observe() because credits are not an Observation:
    they ride along on both successful and rate-limited responses and never
    decide a state on their own (see openai_observation.Credits).

    A None balance keeps the last known number: the backend sometimes sends
    `has-credits` without one, and forgetting the figure would blank the
    Dashboard between requests."""
    new_profiles = []
    for p in pool.profiles:
        if p.profile_id != profile_id:
            new_profiles.append(p)
            continue
        new_profiles.append(_replace(
            p,
            credits_has=has_credits,
            credits_balance=p.credits_balance if balance is None else balance,
        ))
    return PoolSnapshot(profiles=new_profiles, current_profile_id=pool.current_profile_id)


def _credits_can_serve(p: ProfileRuntime) -> bool:
    """True when this Profile may keep serving on prepaid credits: the user
    opted in AND the backend last told us there are credits. Unknown
    (credits_has None) is not permission."""
    return bool(p.may_spend_credits and p.credits_has)


def spending_on_credits(p: ProfileRuntime, now: Optional[datetime] = None) -> bool:
    """True when this Profile is being served from paid credits rather than
    its plan window — i.e. a window (the five-hour or the weekly one) is at or
    past the point where it would otherwise have stopped. What the Dashboard,
    the HUD and /api/profiles show so nobody spends money without seeing it.

    `now` is optional only so the Dashboard's existing one-argument call keeps
    working; it falls back to the wall clock."""
    if not _credits_can_serve(p):
        return False
    return usage_limited(p, now if now is not None else datetime.now(timezone.utc))


def _window_running(resets_at: Optional[datetime], now: datetime) -> bool:
    """Whether a window with this reset time is still inside its period. No
    reset time at all counts as running: there is nothing to say it ended."""
    return resets_at is None or now < resets_at


def _window_spent(percent: Optional[float], resets_at: Optional[datetime],
                  threshold: float, now: datetime) -> bool:
    """One usage window at or past the switch threshold and not yet reset. A
    reading past its own reset is stale, not spent — the same rule
    model_spent() applies to a model window."""
    return percent is not None and percent >= threshold and _window_running(resets_at, now)


def primary_spent(p: ProfileRuntime, now: datetime, threshold: Optional[float] = None) -> bool:
    """Whether the first (five-hour) usage window is at or past the threshold
    and still running."""
    return p.check_five_hour_limit and _window_spent(p.last_usage_percent, p.resets_at,
                         p.switch_threshold if threshold is None else threshold, now)


def weekly_spent(p: ProfileRuntime, now: datetime, threshold: Optional[float] = None) -> bool:
    """Whether the weekly (second) usage window is at or past the threshold
    and still running."""
    return _window_spent(p.last_usage_percent_7d, p.resets_at_7d,
                         p.weekly_switch_threshold if threshold is None else threshold, now)


def usage_limited(p: ProfileRuntime, now: datetime, threshold: Optional[float] = None) -> bool:
    """Whether EITHER running usage window has reached its own switch threshold.
    Each window ends at its OWN reset: the
    five-hour window resetting does not reopen an account whose weekly window
    is still full, and the other way round. `threshold` defaults to the
    two configured values; an explicit override applies to both windows."""
    return primary_spent(p, now, threshold) or weekly_spent(p, now, threshold)


def usage_state(p: ProfileRuntime, now: datetime) -> ProfileState:
    """The state the usage windows alone imply: DRAINING while either window is
    spent, else ELIGIBLE — except that a credit-funded account is not draining
    towards unavailability, so the switch threshold (which exists to leave plan
    headroom) does not apply to it. Same reasoning as the QuotaExhausted
    branch of _apply."""
    if usage_limited(p, now) and not _credits_can_serve(p):
        return ProfileState.DRAINING
    return ProfileState.ELIGIBLE


def recover_expired_cooldowns(pool: PoolSnapshot, now: datetime) -> PoolSnapshot:
    """Moves any COOLDOWN/EXHAUSTED/DRAINING profile whose deadline has passed
    back to ELIGIBLE. Call this before choose() on each request boundary.

    Each usage window is cleared at its OWN reset, and the account only
    reopens once no running window is still at the switch threshold: the
    five-hour window resetting does not reopen an account whose weekly window
    is still full (it stays as it is until the weekly reset), and the other
    way round. Another window's reset still being ahead holds nothing back —
    only a window that is actually spent does, and a rejection (see _apply)
    is recorded as exactly that. An expired cooldown reopens the account the
    same way — the cooldown ending says nothing about the quota."""

    new_profiles = []
    for p in pool.profiles:
        if p.state == ProfileState.COOLDOWN and p.cooldown_until is not None and now >= p.cooldown_until:
            cooled = _replace(p, cooldown_until=None)
            new_profiles.append(_replace(cooled, state=usage_state(cooled, now)))
            continue
        if p.state in (ProfileState.EXHAUSTED, ProfileState.DRAINING):
            primary_reset = p.resets_at is not None and now >= p.resets_at
            weekly_reset = p.resets_at_7d is not None and now >= p.resets_at_7d
            if primary_reset or weekly_reset:
                q = p
                if primary_reset:
                    q = _replace(q, resets_at=None, last_usage_percent=None)
                if weekly_reset:
                    q = _replace(q, resets_at_7d=None, last_usage_percent_7d=None)
                if usage_state(q, now) is ProfileState.ELIGIBLE:
                    q = _replace(q, state=ProfileState.ELIGIBLE)
                new_profiles.append(q)
                continue
        new_profiles.append(p)
    return PoolSnapshot(profiles=new_profiles, current_profile_id=pool.current_profile_id)


def _find(pool: PoolSnapshot, profile_id: Optional[str]) -> Optional[ProfileRuntime]:
    if profile_id is None:
        return None
    return next((p for p in pool.profiles if p.profile_id == profile_id), None)


def _reset_sort_key(p: ProfileRuntime) -> tuple:
    # Profiles with a known, sooner reset are preferred (spend the one that's
    # about to refill anyway); profiles with no reset info sort last within
    # their priority band, not first.
    return (0, p.resets_at) if p.check_five_hour_limit and p.resets_at is not None else (1, None)


def _next_unretryable_streak(p: ProfileRuntime, retry_after_seconds: Optional[float]) -> int:
    """The streak value _cooldown_deadline escalates against for this
    observation. Zero whenever the server sent a real retry_after_seconds,
    since that is a trustworthy signal to honor as-is; it only climbs for a
    429/503 with no Retry-After at all."""
    return 0 if retry_after_seconds is not None else p.consecutive_unretryable_failures + 1


def _cooldown_deadline(now: datetime, retry_after_seconds: Optional[float], unretryable_streak: int = 0):
    from datetime import timedelta

    if retry_after_seconds is not None:
        # Honor the server's requested backoff in full. Truncating it would
        # return the Profile to ELIGIBLE before the server's window closes
        # and walk straight back into the same rate limit. With several
        # Profiles in the pool a long cooldown costs nothing: rotation
        # prefers another one meanwhile. The ceiling is only a defensive cap
        # against an absurd header value.
        return now + timedelta(seconds=min(retry_after_seconds, 1800.0))
    # No Retry-After at all. Per Anthropic's docs this is what a
    # spend-cap/billing 429 looks like — it keeps failing until access
    # resumes — rather than a short blip. A flat default would retry a
    # spend-capped Profile at the same interval indefinitely, so back off
    # exponentially from 30s, doubling per consecutive unretryable failure
    # and capped at the same 1800s ceiling. A transient blip self-heals in
    # the first step or two; a stuck Profile reaches the ceiling in about
    # six failures.
    escalated = 30.0 * (2 ** max(0, unretryable_streak - 1))
    return now + timedelta(seconds=min(escalated, 1800.0))


def _replace(p: ProfileRuntime, **changes) -> ProfileRuntime:
    from dataclasses import replace

    return replace(p, **changes)
