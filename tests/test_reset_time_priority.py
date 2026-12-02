"""Tests for reset-time-first priority on Claude OAuth subscriptions (both Fable
and non-Fable models)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import claude_unlimited.gateway as gateway_module
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.observation import ModelWindow
from claude_unlimited.router import (
    PoolSnapshot,
    ProfileRuntime,
    ProfileState,
    RequestFit,
    choose,
    choose_for_new_branch,
    model_reset_at,
)
from claude_unlimited.upstream import UpstreamResponse

NOW = datetime(2026, 11, 26, 21, 0, tzinfo=timezone.utc)


class _FakeConnection:
    def close(self):
        pass


class _FakeSecretStore:
    def __init__(self, tokens):
        self.tokens = tokens

    def get_token(self, profile_id):
        return self.tokens[profile_id]


def _fake_response(status: int, headers=None, body: bytes = b"ok"):
    return UpstreamResponse(
        status=status,
        headers=headers or {},
        body_chunks=iter([body]),
        connection=_FakeConnection(),
    )


@pytest.fixture
def pool_env(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    monkeypatch.setattr("claude_unlimited.gateway.usage_history.USAGE_HISTORY_FILE", tmp_path / "usage_history.jsonl")
    monkeypatch.setattr(gateway_module, "secret_store", _FakeSecretStore({
        "cur": "tok-cur",
        "six_days": "tok-six",
        "one_day": "tok-one",
        "fable_soon": "tok-fsoon",
        "fable_late": "tok-flate",
    }))
    return tmp_path


def _oauth(pid, *, priority=1, state=ProfileState.ELIGIBLE, resets_at_7d=None,
           fable_pct=None, fable_reset=None, automatic=True):
    windows = ()
    if fable_pct is not None:
        windows = (ModelWindow(name="Fable", percent=fable_pct, resets_at=fable_reset),)
    return ProfileRuntime(
        profile_id=pid,
        priority=priority,
        switch_threshold=98.0,
        weekly_switch_threshold=98.0,
        automatic=automatic,
        state=state,
        resets_at_7d=resets_at_7d,
        model_usage=windows,
        kind="oauth",
    )


def test_non_fable_failover_picks_one_day_left_over_six_days_left_regardless_of_manual_priority():
    """Even when the 6-day account has manual priority 1 and the 1-day account
    has manual priority 13, failing over picks the 1-day account first."""
    pool = PoolSnapshot(
        profiles=[
            _oauth("cur", priority=1, state=ProfileState.DRAINING, resets_at_7d=NOW + timedelta(hours=2)),
            _oauth("six_days", priority=2, resets_at_7d=NOW + timedelta(days=6)),
            _oauth("one_day", priority=13, resets_at_7d=NOW + timedelta(days=1)),
        ],
        current_profile_id="cur",
    )
    fit = RequestFit(bucket="Opus")
    decision = choose(pool, NOW, fit)
    assert decision.profile_id == "one_day"
    assert decision.reason == "rotated"


def test_fable_and_non_fable_pick_independently_by_reset_time_and_room():
    """Account A has 1 day left overall but is at its Fable limit (100%).
    Account B has 6 days left with Fable room; Account C has 2 days left with
    Fable room and lower manual priority.
    - Non-Fable picks A (1 day left, Fable spent).
    - Fable skips A (no room) and picks C (2 days left) over B (6 days left)."""
    a = _oauth("a", priority=13, resets_at_7d=NOW + timedelta(days=1),
               fable_pct=100.0, fable_reset=NOW + timedelta(days=1))
    b = _oauth("b", priority=1, resets_at_7d=NOW + timedelta(days=6),
               fable_pct=20.0, fable_reset=NOW + timedelta(days=6))
    c = _oauth("c", priority=10, resets_at_7d=NOW + timedelta(days=2),
               fable_pct=10.0, fable_reset=NOW + timedelta(days=2))
    pool = PoolSnapshot(profiles=[a, b, c], current_profile_id=None)

    non_fable_fit = RequestFit(bucket="Opus")
    assert choose(pool, NOW, non_fable_fit).profile_id == "a"

    fable_fit = RequestFit(no_room=frozenset({"a"}), bucket="Fable")
    assert choose(pool, NOW, fable_fit).profile_id == "c"


def test_model_specific_reset_time_governs_fable_while_weekly_reset_governs_other_models():
    """When Fable's reset timestamp differs from the overall 7d reset on the
    same accounts, Fable sorts by Fable's reset and Opus sorts by 7d reset."""
    a = _oauth("a", priority=1, resets_at_7d=NOW + timedelta(days=1),
               fable_pct=20.0, fable_reset=NOW + timedelta(days=5))
    b = _oauth("b", priority=5, resets_at_7d=NOW + timedelta(days=6),
               fable_pct=20.0, fable_reset=NOW + timedelta(days=2))
    pool = PoolSnapshot(profiles=[a, b], current_profile_id=None)

    assert model_reset_at(a, RequestFit(bucket="Fable"), NOW) == NOW + timedelta(days=5)
    assert model_reset_at(b, RequestFit(bucket="Fable"), NOW) == NOW + timedelta(days=2)
    assert model_reset_at(a, RequestFit(bucket="Opus"), NOW) == NOW + timedelta(days=1)
    assert model_reset_at(b, RequestFit(bucket="Opus"), NOW) == NOW + timedelta(days=6)

    assert choose(pool, NOW, RequestFit(bucket="Fable")).profile_id == "b"
    assert choose(pool, NOW, RequestFit(bucket="Opus")).profile_id == "a"


def test_known_reset_beats_unknown_reset_and_manual_priority_breaks_ties():
    """An account whose weekly window expires in 1 day is spent before a fresh
    account with no weekly reset yet; identical reset times fall back to manual
    priority."""
    fresh = _oauth("fresh", priority=1, resets_at_7d=None)
    expiring = _oauth("expiring", priority=9, resets_at_7d=NOW + timedelta(days=1))
    assert choose(PoolSnapshot(profiles=[fresh, expiring]), NOW, RequestFit(bucket="Sonnet")).profile_id == "expiring"

    same = NOW + timedelta(days=2)
    t1 = _oauth("t1", priority=4, resets_at_7d=same)
    t2 = _oauth("t2", priority=2, resets_at_7d=same)
    assert choose(PoolSnapshot(profiles=[t1, t2]), NOW, RequestFit(bucket="Sonnet")).profile_id == "t2"


def test_sticky_current_account_is_not_interrupted_until_failover():
    """Reset-time priority applies on failover/selection; an already-active
    eligible account stays sticky to preserve its prompt cache."""
    pool = PoolSnapshot(
        profiles=[
            _oauth("six_days", priority=1, resets_at_7d=NOW + timedelta(days=6)),
            _oauth("one_day", priority=2, resets_at_7d=NOW + timedelta(days=1)),
        ],
        current_profile_id="six_days",
    )
    decision = choose(pool, NOW, RequestFit(bucket="Opus"))
    assert decision.profile_id == "six_days"
    assert decision.reason == "sticky"


def test_non_fable_fable_reservation_picks_soonest_reset_among_fable_spent_accounts():
    """When reserving Fable room on an account that still has Fable left,
    non-Fable traffic goes to the Fable-spent account with the soonest reset,
    not the lowest manual priority."""
    fable_holder = _oauth("holder", priority=1, resets_at_7d=NOW + timedelta(hours=12),
                          fable_pct=10.0, fable_reset=NOW + timedelta(hours=12))
    spent_six = _oauth("spent_six", priority=2, resets_at_7d=NOW + timedelta(days=6),
                       fable_pct=100.0, fable_reset=NOW + timedelta(days=6))
    spent_one = _oauth("spent_one", priority=13, resets_at_7d=NOW + timedelta(days=1),
                       fable_pct=100.0, fable_reset=NOW + timedelta(days=1))
    pool = PoolSnapshot(profiles=[fable_holder, spent_six, spent_one], current_profile_id="holder")
    decision = choose(pool, NOW, RequestFit(bucket="Opus"))
    assert decision.profile_id == "spent_one"
    assert decision.reason == "model_room_handover"


def test_the_fable_reservation_applies_after_reset_first_ordering():
    """Reset-first ordering picks the account to rotate to, then the Fable
    reservation swaps a non-Fable request off a subscription that still has
    Fable: the account with Fable left and the soonest reset is kept for
    Fable, and a Fable request still takes it first."""
    holder = _oauth("holder", priority=1, resets_at_7d=NOW + timedelta(hours=12),
                    fable_pct=10.0, fable_reset=NOW + timedelta(hours=12))
    spent = _oauth("spent", priority=2, resets_at_7d=NOW + timedelta(days=6),
                   fable_pct=100.0, fable_reset=NOW + timedelta(days=6))
    pool = PoolSnapshot(profiles=[holder, spent], current_profile_id=None)
    assert choose(pool, NOW, RequestFit(bucket="Opus")).profile_id == "spent"
    fable = RequestFit(no_room=frozenset({"spent"}), bucket="Fable")
    assert choose(pool, NOW, fable).profile_id == "holder"


def test_codex_and_api_priority_bands_are_preserved():
    """Reset-time ordering is Claude OAuth only: a higher-priority codex or api
    account stays ahead of Claude, while Claude accounts still order by reset
    time among themselves."""
    for kind in ("codex", "api"):
        non_claude = ProfileRuntime(profile_id="other", priority=1, switch_threshold=98.0,
                                    automatic=True, kind=kind)
        claude_soon = _oauth("soon", priority=5, resets_at_7d=NOW + timedelta(days=1))
        claude_late = _oauth("late", priority=2, resets_at_7d=NOW + timedelta(days=6))
        pool = PoolSnapshot(profiles=[non_claude, claude_late, claude_soon])
        assert choose(pool, NOW, RequestFit(bucket="Opus")).profile_id == "other"

        # When Claude is ahead of non_claude, soonest Claude wins over later Claude.
        non_claude_low = ProfileRuntime(profile_id="other", priority=3, switch_threshold=98.0,
                                        automatic=True, kind=kind)
        pool2 = PoolSnapshot(profiles=[non_claude_low, claude_late, claude_soon])
        assert choose(pool2, NOW, RequestFit(bucket="Opus")).profile_id == "soon"


def test_new_branch_selection_also_prefers_soonest_reset_within_same_load():
    pool = PoolSnapshot(profiles=[
        _oauth("six_days", priority=1, resets_at_7d=NOW + timedelta(days=6)),
        _oauth("one_day", priority=9, resets_at_7d=NOW + timedelta(days=1)),
    ])
    assert choose_for_new_branch(pool, NOW, {}, fit=RequestFit(bucket="Opus")).profile_id == "one_day"


def test_gateway_failover_routes_to_soonest_reset_account_end_to_end(pool_env):
    """End-to-end through Gateway: when the active account fails over, Opus
    routes to the 1-day-left account even though the 6-day-left account has a
    higher manual priority."""
    save_pool(Pool(profiles=[
        Profile(id="cur", name="Current", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="six_days", name="SixDays", kind="oauth", priority=2, automatic=True, enabled=True),
        Profile(id="one_day", name="OneDay", kind="oauth", priority=13, automatic=True, enabled=True),
    ]))
    now_utc = datetime.now(timezone.utc)

    def transport(req):
        if req.headers.get("Authorization") == "Bearer tok-cur":
            return _fake_response(429, headers={"retry-after": "1800"}, body=b'{"error":"rate_limit"}')
        return _fake_response(200, body=b'{"id":"ok"}')

    gw = Gateway(transport=transport)
    gw.runtime_snapshot()
    with gw._lock:
        gw._current_profile_id = "cur"
        gw._runtime["six_days"] = _oauth("six_days", priority=2, resets_at_7d=now_utc + timedelta(days=6))
        gw._runtime["one_day"] = _oauth("one_day", priority=13, resets_at_7d=now_utc + timedelta(days=1))

    res = gw.handle("POST", "/v1/messages", {}, json.dumps({"model": "claude-opus-5-5", "messages": []}).encode())
    assert res.status == 200
    assert res.profile_id == "one_day"
