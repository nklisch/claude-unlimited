from datetime import datetime, timedelta, timezone

from claude_unlimited.observation import (
    AuthInvalid,
    ProviderUnavailable,
    QuotaExhausted,
    ShortRateLimit,
    UsageSnapshot,
)
from claude_unlimited.router import (
    PoolSnapshot,
    ProfileRuntime,
    ProfileState,
    RequestFit,
    choose,
    choose_for_new_branch,
    fits,
    has_room,
    model_spent,
    observe,
    reserves_fable,
    recover_expired_cooldowns,
)

NOW = datetime(2026, 8, 20, 0, 0, tzinfo=timezone.utc)


def rt(profile_id, priority=1, automatic=True, state=ProfileState.ELIGIBLE, **kw) -> ProfileRuntime:
    return ProfileRuntime(profile_id=profile_id, priority=priority, switch_threshold=98.0,
                           automatic=automatic, state=state, **kw)


def test_sticky_stays_on_current_profile_while_eligible():
    pool = PoolSnapshot(profiles=[rt("a"), rt("b")], current_profile_id="a")
    decision = choose(pool, NOW)
    assert decision.profile_id == "a"
    assert decision.reason == "sticky"


def test_rotates_away_from_draining_current_profile():
    pool = PoolSnapshot(profiles=[rt("a", priority=1, state=ProfileState.DRAINING), rt("b", priority=2)],
                         current_profile_id="a")
    decision = choose(pool, NOW)
    assert decision.profile_id == "b"
    assert decision.reason == "rotated"


def test_tie_break_by_priority_lower_wins():
    pool = PoolSnapshot(profiles=[rt("a", priority=3), rt("b", priority=1)], current_profile_id=None)
    decision = choose(pool, NOW)
    assert decision.profile_id == "b"


def test_tie_break_by_soonest_reset_within_same_priority():
    soon = NOW + timedelta(hours=1)
    later = NOW + timedelta(hours=5)
    pool = PoolSnapshot(profiles=[
        rt("a", priority=1, resets_at=later),
        rt("b", priority=1, resets_at=soon),
    ], current_profile_id=None)
    decision = choose(pool, NOW)
    assert decision.profile_id == "b"


def test_no_eligible_profile_returns_none_not_a_crash():
    pool = PoolSnapshot(profiles=[
        rt("a", state=ProfileState.EXHAUSTED),
        rt("b", state=ProfileState.DISABLED),
    ], current_profile_id="a")
    decision = choose(pool, NOW)
    assert decision.profile_id is None
    assert decision.reason == "no_eligible_profile"


def test_non_automatic_profile_only_chosen_if_already_current():
    pool = PoolSnapshot(profiles=[rt("a", automatic=False)], current_profile_id=None)
    assert choose(pool, NOW).profile_id is None

    pool2 = PoolSnapshot(profiles=[rt("a", automatic=False)], current_profile_id="a")
    assert choose(pool2, NOW).profile_id == "a"


def test_usage_snapshot_below_threshold_stays_eligible():
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    new_pool = observe(pool, "a", UsageSnapshot(percent=40.0, resets_at=None, confidence="measured"), NOW)
    assert new_pool.profiles[0].state == ProfileState.ELIGIBLE
    assert new_pool.profiles[0].last_usage_percent == 40.0


def test_usage_snapshot_at_or_above_threshold_goes_draining():
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    new_pool = observe(pool, "a", UsageSnapshot(percent=98.0, resets_at=None, confidence="measured"), NOW)
    assert new_pool.profiles[0].state == ProfileState.DRAINING


def test_quota_exhausted_observation_sets_exhausted_state():
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    resets = NOW + timedelta(hours=2)
    new_pool = observe(pool, "a", QuotaExhausted(resets_at=resets), NOW)
    assert new_pool.profiles[0].state == ProfileState.EXHAUSTED
    assert new_pool.profiles[0].resets_at == resets


def test_short_rate_limit_never_produces_exhausted_or_draining():
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    new_pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=5.0), NOW)
    assert new_pool.profiles[0].state == ProfileState.COOLDOWN
    assert new_pool.profiles[0].state not in (ProfileState.EXHAUSTED, ProfileState.DRAINING)


def test_provider_unavailable_is_cooldown_not_quota_rotation():
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    new_pool = observe(pool, "a", ProviderUnavailable(retry_after_seconds=None), NOW)
    assert new_pool.profiles[0].state == ProfileState.COOLDOWN


def test_a_real_long_retry_after_is_honored_not_clamped_to_60s():
    # Clamping Retry-After to a flat 60s would return a Profile to ELIGIBLE,
    # and let it take another request, before Anthropic's window has closed.
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    new_pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=300.0), NOW)
    assert new_pool.profiles[0].cooldown_until == NOW + timedelta(seconds=300)


def test_absurd_retry_after_is_still_capped_defensively():
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    new_pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=999_999.0), NOW)
    assert new_pool.profiles[0].cooldown_until == NOW + timedelta(seconds=1800)


def test_repeated_failures_with_no_retry_after_escalate_the_cooldown():
    # Anthropic sends no Retry-After on a spend-cap/billing 429, which "keeps
    # failing until access resumes". A flat 30s default would retry a stuck
    # Profile every 30s forever, so the cooldown must escalate instead.
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")

    pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=None), NOW)
    assert pool.profiles[0].cooldown_until == NOW + timedelta(seconds=30)
    assert pool.profiles[0].consecutive_unretryable_failures == 1

    pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=None), NOW)
    assert pool.profiles[0].cooldown_until == NOW + timedelta(seconds=60)
    assert pool.profiles[0].consecutive_unretryable_failures == 2

    pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=None), NOW)
    assert pool.profiles[0].cooldown_until == NOW + timedelta(seconds=120)
    assert pool.profiles[0].consecutive_unretryable_failures == 3

    # A success resets the streak entirely: the Profile works again.
    pool = observe(pool, "a", UsageSnapshot(percent=10.0, resets_at=None, confidence="measured"), NOW)
    assert pool.profiles[0].consecutive_unretryable_failures == 0

    pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=None), NOW)
    assert pool.profiles[0].cooldown_until == NOW + timedelta(seconds=30)  # back to the start, not still escalated


def test_no_retry_after_streak_eventually_hits_the_same_defensive_ceiling():
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    for _ in range(10):
        pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=None), NOW)
    assert pool.profiles[0].cooldown_until == NOW + timedelta(seconds=1800)


def test_a_real_retry_after_resets_the_no_retry_after_streak():
    # A Retry-After header is a trustworthy signal, so it must not inherit an
    # escalated streak built from earlier headerless failures.
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=None), NOW)
    pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=None), NOW)
    assert pool.profiles[0].consecutive_unretryable_failures == 2

    pool = observe(pool, "a", ShortRateLimit(retry_after_seconds=5.0), NOW)
    assert pool.profiles[0].consecutive_unretryable_failures == 0
    assert pool.profiles[0].cooldown_until == NOW + timedelta(seconds=5)


def test_auth_invalid_observation_sets_auth_invalid_state():
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    new_pool = observe(pool, "a", AuthInvalid(), NOW)
    assert new_pool.profiles[0].state == ProfileState.AUTH_INVALID


def test_observe_does_not_mutate_input_snapshot():
    pool = PoolSnapshot(profiles=[rt("a")], current_profile_id="a")
    observe(pool, "a", QuotaExhausted(resets_at=None), NOW)
    assert pool.profiles[0].state == ProfileState.ELIGIBLE


def test_recover_expired_cooldown_returns_to_eligible():
    past = NOW - timedelta(seconds=1)
    pool = PoolSnapshot(profiles=[rt("a", state=ProfileState.COOLDOWN, cooldown_until=past)],
                         current_profile_id="a")
    recovered = recover_expired_cooldowns(pool, NOW)
    assert recovered.profiles[0].state == ProfileState.ELIGIBLE


def test_recover_leaves_unexpired_cooldown_alone():
    future = NOW + timedelta(seconds=30)
    pool = PoolSnapshot(profiles=[rt("a", state=ProfileState.COOLDOWN, cooldown_until=future)],
                         current_profile_id="a")
    recovered = recover_expired_cooldowns(pool, NOW)
    assert recovered.profiles[0].state == ProfileState.COOLDOWN


def test_recover_expired_exhausted_clears_usage_percent():
    past = NOW - timedelta(seconds=1)
    pool = PoolSnapshot(profiles=[rt("a", state=ProfileState.EXHAUSTED, resets_at=past, last_usage_percent=99.0)],
                         current_profile_id="a")
    recovered = recover_expired_cooldowns(pool, NOW)
    assert recovered.profiles[0].state == ProfileState.ELIGIBLE
    assert recovered.profiles[0].last_usage_percent is None


# ---------------------------------------------------------------------------
# Issue #2 (reworked) — "leave this profile when its Fable limit is spent".
#
# Per profile, off by default. While the resolved switch is on and the Fable
# bucket is spent, the WHOLE session leaves the account — every model — and
# the account is not a candidate until the bucket resets. Derived per request,
# never written into `state`.
# ---------------------------------------------------------------------------

def _rt_with_fable(pid, priority, percent, *, threshold=98.0, resets_at=None,
                   state=None, kind="oauth"):
    from claude_unlimited.observation import ModelWindow

    rt = ProfileRuntime(profile_id=pid, priority=priority, switch_threshold=50.0,
                        weekly_switch_threshold=threshold,
                        automatic=True, state=state or ProfileState.ELIGIBLE, kind=kind)
    rt.model_usage = (ModelWindow(name="Fable", percent=percent, resets_at=resets_at),)
    return rt


LATER = datetime(2030, 1, 1, tzinfo=timezone.utc)
EARLIER = datetime(2020, 1, 1, tzinfo=timezone.utc)
NOW_ = datetime(2026, 9, 20, tzinfo=timezone.utc)


def _req(bucket, *no_room) -> RequestFit:
    """One request's model facts, as the gateway resolves them."""
    return RequestFit(no_room=frozenset(no_room), bucket=bucket)


def test_model_spent_reads_that_familys_window_only():
    spent = _rt_with_fable("a", 1, 100.0, resets_at=LATER)
    assert model_spent(spent, "Fable", NOW_) is True
    # Not a state change: the account itself is fine.
    assert spent.state == ProfileState.ELIGIBLE
    assert model_spent(spent, "Opus", NOW_) is False, "a different model's bucket is not Fable"
    # The provider's display name is matched case-insensitively.
    assert model_spent(spent, "fable", NOW_) is True


def test_a_model_window_uses_the_weekly_threshold_not_the_five_hour_one():
    """It is a weekly window. _rt_with_fable sets the five-hour threshold to
    50 on purpose: 60% Fable is below the weekly 98 and so not spent."""
    assert model_spent(_rt_with_fable("a", 1, 60.0, resets_at=LATER), "Fable", NOW_) is False
    assert model_spent(_rt_with_fable("a", 1, 97.9, resets_at=LATER), "Fable", NOW_) is False
    assert model_spent(_rt_with_fable("a", 1, 98.0, resets_at=LATER), "Fable", NOW_) is True
    assert model_spent(_rt_with_fable("a", 1, 99.0, threshold=100.0, resets_at=LATER), "Fable", NOW_) is False


def test_an_account_with_no_bucket_or_a_stale_one_is_never_spent():
    """A window past its own reset has refilled; holding the account back on
    it would idle capacity that exists. An api account reports no buckets."""
    assert model_spent(_rt_with_fable("a", 1, 100.0, resets_at=EARLIER), "Fable", NOW_) is False
    plain = ProfileRuntime(profile_id="b", priority=2, switch_threshold=98.0, automatic=True, kind="api")
    assert model_spent(plain, "Fable", NOW_) is False


def test_a_codex_account_is_never_spent_by_window_name():
    """Codex reports availability by GPT id; whether THIS request can be served
    there is resolved per request by the gateway into RequestFit.no_room."""
    codex = _rt_with_fable("c", 1, 100.0, resets_at=LATER, kind="codex")
    assert model_spent(codex, "Fable", NOW_) is False


def test_no_room_keeps_a_model_off_an_account_and_nothing_else():
    a = _rt_with_fable("a", 1, 10.0, resets_at=LATER)
    assert has_room(a, None) and has_room(a, _req("Fable"))
    assert not has_room(a, _req("Fable", "a"))
    assert a.state == ProfileState.ELIGIBLE


# --- the owner's case: A has Fable room, B has spent its Fable week ---------

def _split_pool(current):
    return PoolSnapshot(profiles=[_rt_with_fable("a", 1, 20.0, resets_at=LATER),
                                  _rt_with_fable("b", 2, 100.0, resets_at=LATER)],
                        current_profile_id=current)


def test_fable_goes_to_the_account_with_fable_room():
    assert choose(_split_pool("a"), NOW_, _req("Fable", "b")).profile_id == "a"
    assert choose(_split_pool("a"), NOW_, _req("Fable", "b")).reason == "sticky"
    # Starting from the Fable-spent account, Fable moves — named by cause.
    decision = choose(_split_pool("b"), NOW_, _req("Fable", "b"))
    assert (decision.profile_id, decision.reason) == ("a", "model_limit_handover")


def test_other_models_go_to_the_fable_spent_account_to_save_fable_room():
    """Priority alone would keep Sonnet on A, spending the shared five-hour
    and weekly room that A's Fable also needs."""
    decision = choose(_split_pool("a"), NOW_, _req("Sonnet"))
    assert (decision.profile_id, decision.reason) == ("b", "model_room_handover")
    assert choose(_split_pool("b"), NOW_, _req("Sonnet")).reason == "sticky"
    assert choose(_split_pool(None), NOW_, _req("Haiku")).profile_id == "b"
    # A model the family table does not know is not Fable either.
    assert choose(_split_pool(None), NOW_, _req(None)).profile_id == "b"


def test_nothing_is_reserved_while_no_claude_account_has_spent_fable():
    pool = PoolSnapshot(profiles=[_rt_with_fable("a", 1, 20.0, resets_at=LATER),
                                  _rt_with_fable("b", 2, 30.0, resets_at=LATER)],
                        current_profile_id="a")
    assert choose(pool, NOW_, _req("Sonnet")).reason == "sticky"
    # And with no model facts at all, routing is exactly what it always was.
    assert choose(_split_pool("a"), NOW_, None).reason == "sticky"


def test_the_reservation_never_crosses_into_a_paid_or_gpt_answered_account():
    """Review finding: sorting by "reserved" first would put a paid key or a
    ChatGPT account at priority 2 ahead of the Claude account at priority 3.
    The winner is picked by the ordinary rules, then swapped only for another
    Claude subscription."""
    for kind in ("api", "codex"):
        middle = ProfileRuntime(profile_id="m", priority=2, switch_threshold=98.0, automatic=True, kind=kind)
        pool = PoolSnapshot(profiles=[_rt_with_fable("a", 1, 20.0, resets_at=LATER), middle,
                                      _rt_with_fable("b", 3, 100.0, resets_at=LATER)],
                            current_profile_id=None)
        assert choose(pool, NOW_, _req("Sonnet")).profile_id == "b", kind
        # With no Fable-spent Claude account to swap with, priority stands.
        no_swap = PoolSnapshot(profiles=[_rt_with_fable("a", 1, 20.0, resets_at=LATER), middle])
        assert choose(no_swap, NOW_, _req("Sonnet")).profile_id == "a", kind
        # A non-Claude winner is never reserved.
        first = PoolSnapshot(profiles=[ProfileRuntime(profile_id="m", priority=1, switch_threshold=98.0,
                                                      automatic=True, kind=kind),
                                       _rt_with_fable("b", 2, 100.0, resets_at=LATER)])
        assert choose(first, NOW_, _req("Sonnet")).profile_id == "m", kind


def test_fable_itself_is_never_moved_off_an_account_to_save_fable_room():
    assert reserves_fable(_rt_with_fable("a", 1, 20.0, resets_at=LATER), _req("Fable"), NOW_) is False
    assert reserves_fable(_rt_with_fable("a", 1, 20.0, resets_at=LATER), _req("Opus"), NOW_) is True
    assert reserves_fable(_rt_with_fable("a", 1, 100.0, resets_at=LATER), _req("Opus"), NOW_) is False


def test_with_no_room_anywhere_the_request_is_served_anyway():
    """Degrade honestly: refusing locally invents an error; going ahead gets
    the user the provider's own."""
    pool = PoolSnapshot(profiles=[_rt_with_fable("a", 1, 100.0, resets_at=LATER),
                                  _rt_with_fable("b", 2, 100.0, resets_at=LATER)],
                        current_profile_id="b")
    decision = choose(pool, NOW_, _req("Fable", "a", "b"))
    assert (decision.profile_id, decision.reason) == ("b", "model_limit_no_alternative")
    fresh = PoolSnapshot(profiles=pool.profiles, current_profile_id=None)
    assert choose(fresh, NOW_, _req("Fable", "a", "b")).profile_id == "a"
    # ...and a new branch is still placed rather than refused.
    assert choose_for_new_branch(fresh, NOW_, {}, fit=_req("Fable", "a", "b")).profile_id is not None


def test_an_account_already_tried_is_out_before_the_serve_anyway_degrade():
    """Review finding: B's readback may be stale and B could serve. A account
    that just refused this request must not be handed it straight back."""
    pool = PoolSnapshot(profiles=[_rt_with_fable("a", 1, 20.0, resets_at=LATER),
                                  _rt_with_fable("b", 2, 100.0, resets_at=LATER)],
                        current_profile_id="a")
    decision = choose(pool, NOW_, _req("Fable", "a", "b"), exclude=frozenset({"a"}))
    assert (decision.profile_id, decision.reason) == ("b", "model_limit_no_alternative")
    assert choose(pool, NOW_, _req("Fable"), exclude=frozenset({"a", "b"})).reason == "no_eligible_profile"


def test_a_spent_account_takes_its_model_again_once_a_read_shows_room():
    """Nothing is written into `state`, so a fresh usage read is all it takes."""
    from claude_unlimited.observation import ModelWindow, UsageSnapshot

    pool = _split_pool("b")
    refreshed = observe(pool, "b", UsageSnapshot(
        percent=10.0, resets_at=LATER, confidence="measured",
        model_windows=(ModelWindow(name="Fable", percent=5.0, resets_at=LATER),)), NOW_)
    assert model_spent(refreshed.profiles[1], "Fable", NOW_) is False
    # A real response carries no model windows and must not erase the read.
    kept = observe(pool, "b", UsageSnapshot(percent=10.0, resets_at=LATER, confidence="measured"), NOW_)
    assert model_spent(kept.profiles[1], "Fable", NOW_) is True


def test_an_exhausted_account_is_not_revived_by_the_room_rule():
    """Room is ANDed onto the ordinary ELIGIBLE filter, never a replacement."""
    pool = PoolSnapshot(profiles=[_rt_with_fable("a", 1, 10.0, resets_at=LATER, state=ProfileState.EXHAUSTED),
                                  _rt_with_fable("b", 2, 100.0, resets_at=LATER)],
                        current_profile_id="a")
    decision = choose(pool, NOW_, _req("Fable", "b"))
    assert (decision.profile_id, decision.reason) == ("b", "model_limit_no_alternative")


def test_a_new_branch_takes_room_and_the_reservation_after_its_own_ordering():
    pool = PoolSnapshot(profiles=[_rt_with_fable("a", 1, 20.0, resets_at=LATER),
                                  _rt_with_fable("b", 2, 100.0, resets_at=LATER)])
    # Count-first would give A the branch (no pins yet)…
    assert choose_for_new_branch(pool, NOW_, {"b": 3}, fit=_req("Fable", "b")).profile_id == "a"
    # …but a non-Fable branch leaves A's Fable room alone.
    assert choose_for_new_branch(pool, NOW_, {"b": 3}, fit=_req("Sonnet")).profile_id == "b"
    # Without model facts it spreads exactly as before.
    assert choose_for_new_branch(pool, NOW_, {"b": 3}).profile_id == "a"


# --- the per-request capacity fit (docs/adr/0009) ---------------------------

def _over(*ids, tokens=300_000) -> RequestFit:
    return RequestFit(estimated_tokens=tokens, over_capacity=frozenset(ids))


def test_no_fit_means_fits_everywhere_and_changes_nothing():
    pool = PoolSnapshot(profiles=[rt("c"), rt("a", priority=2)], current_profile_id="c")
    assert fits(rt("c"), None)
    assert choose(pool, NOW, None) == choose(pool, NOW)
    assert choose(pool, NOW, RequestFit()).profile_id == "c"


def test_the_sticky_current_is_not_sticky_when_it_cannot_hold_the_request():
    """The account is fine for every smaller conversation; this one moves,
    and the reason says why rather than "rotated" (which reads as ran out)."""
    pool = PoolSnapshot(profiles=[rt("c", priority=1), rt("a", priority=2)], current_profile_id="c")
    decision = choose(pool, NOW, _over("c"))
    assert (decision.profile_id, decision.reason) == ("a", "window_handover")


def test_an_over_capacity_account_is_never_chosen_even_by_priority():
    pool = PoolSnapshot(profiles=[rt("c", priority=1), rt("a", priority=2)], current_profile_id=None)
    decision = choose(pool, NOW, _over("c"))
    assert (decision.profile_id, decision.reason) == ("a", "rotated")


def test_when_nothing_fits_the_reason_is_distinct_from_no_eligible_profile():
    """Capacity exists — the gateway turns this into the prompt-too-long
    the client compacts on, NOT the 503 it would hold ten minutes for."""
    pool = PoolSnapshot(profiles=[rt("c"), rt("d")], current_profile_id="c")
    decision = choose(pool, NOW, _over("c", "d"))
    assert (decision.profile_id, decision.reason) == (None, "no_profile_fits_request")
    empty = PoolSnapshot(profiles=[rt("c", state=ProfileState.EXHAUSTED)], current_profile_id=None)
    assert choose(empty, NOW, _over("c")).reason == "no_eligible_profile"


def test_over_capacity_is_not_a_spent_model_style_serve_anyway_degrade():
    """A spent model has "serve anyway, the provider says no" as its honest
    degrade; an overflow has none (the backend's 400 is one the client cannot
    recover from). So the no-alternative path never lands on an over-capacity
    account, current or otherwise."""
    pool = PoolSnapshot(profiles=[rt("c"), rt("a", priority=2)], current_profile_id="c")
    over_and_spent = RequestFit(over_capacity=frozenset({"c"}), no_room=frozenset({"c"}), bucket="Fable")
    assert choose(pool, NOW, over_and_spent).profile_id == "a"
    both_spent = RequestFit(over_capacity=frozenset({"c"}), no_room=frozenset({"c", "a"}), bucket="Fable")
    decision = choose(pool, NOW, both_spent)
    assert (decision.profile_id, decision.reason) == ("a", "model_limit_no_alternative")


def test_a_manual_only_current_over_capacity_hands_over_to_an_automatic_one():
    pool = PoolSnapshot(profiles=[rt("c", automatic=False), rt("a", priority=2)], current_profile_id="c")
    assert choose(pool, NOW, _over("c")).profile_id == "a"


def test_a_new_branch_never_lands_on_an_over_capacity_account():
    pool = PoolSnapshot(profiles=[rt("c", priority=1), rt("a", priority=2)])
    decision = choose_for_new_branch(pool, NOW, {}, fit=_over("c"))
    assert (decision.profile_id, decision.reason) == ("a", "branch_assigned")
    nothing = choose_for_new_branch(pool, NOW, {}, fit=_over("c", "a"))
    assert (nothing.profile_id, nothing.reason) == (None, "no_profile_fits_request")
    assert choose_for_new_branch(pool, NOW, {}, exclude=frozenset({"c", "a"}), fit=_over("c")).reason \
        == "no_eligible_profile"


def test_a_new_branch_prefers_a_fitting_account_with_room_over_one_without():
    """Both filters compose: fit first (hard), then room (soft)."""
    pool = PoolSnapshot(profiles=[rt("c", priority=1), rt("a", priority=2), rt("b", priority=3)])
    fit = RequestFit(over_capacity=frozenset({"c"}), no_room=frozenset({"a"}), bucket="Fable")
    assert choose_for_new_branch(pool, NOW, {}, fit=fit).profile_id == "b"


def test_ignored_five_hour_usage_keeps_account_eligible_but_weekly_still_drains():
    from claude_unlimited.router import primary_spent
    later = NOW + timedelta(hours=2)
    pool = PoolSnapshot([rt("a", check_five_hour_limit=False), rt("b")], current_profile_id="a")
    reading = UsageSnapshot(confidence="measured", percent=100.0, resets_at=later, percent_7d=20.0, resets_at_7d=later)
    pool = observe(pool, "a", reading, NOW)
    pool = observe(pool, "b", reading, NOW)
    assert pool.profiles[0].state == ProfileState.ELIGIBLE
    assert not primary_spent(pool.profiles[0], NOW, 90)
    assert pool.profiles[1].state == ProfileState.DRAINING
    assert choose(pool, NOW).profile_id == "a"
    pool = observe(pool, "a", UsageSnapshot(confidence="measured", percent=100.0, resets_at=later,
                                            percent_7d=100.0, resets_at_7d=later), NOW)
    assert pool.profiles[0].state == ProfileState.DRAINING


def test_ignored_five_hour_check_preserves_model_limit_and_provider_failures():
    from claude_unlimited.observation import ModelWindow
    later = NOW + timedelta(hours=2)
    pool = PoolSnapshot([rt("a", check_five_hour_limit=False)])
    pool = observe(pool, "a", UsageSnapshot(confidence="measured", percent=100.0, resets_at=later,
                        model_windows=(ModelWindow(name="Fable", percent=100.0, resets_at=later),)), NOW)
    assert model_spent(pool.profiles[0], "Fable", NOW)
    rejected = observe(pool, "a", QuotaExhausted(resets_at=later), NOW)
    assert rejected.profiles[0].state == ProfileState.EXHAUSTED
    assert choose(rejected, NOW).profile_id is None
    limited = observe(pool, "a", ShortRateLimit(retry_after_seconds=60), NOW)
    assert limited.profiles[0].state == ProfileState.COOLDOWN
    assert choose(limited, NOW).profile_id is None
