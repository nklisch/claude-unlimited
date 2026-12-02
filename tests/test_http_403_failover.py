"""Regression tests for HTTP 403 cooldown + failover, non-pinning on HTTP errors,
and preserving active cooldowns across read-only usage endpoint probes."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import claude_unlimited.activity as activity
import claude_unlimited.daemon as daemon
import claude_unlimited.gateway as gateway_module
import claude_unlimited.router as router_module
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.observation import ModelWindow, ProviderUnavailable, ShortRateLimit, UsageSnapshot
from claude_unlimited.openai_bridge import OpenAIBridgeResult
from claude_unlimited.router import PoolSnapshot, ProfileRuntime, ProfileState, observe
from claude_unlimited.upstream import UpstreamResponse


class _FakeSecretStore:
    def __init__(self, tokens):
        self.tokens = tokens

    def get_token(self, profile_id):
        return self.tokens[profile_id]


@pytest.fixture
def pool_env(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    monkeypatch.setattr("claude_unlimited.gateway.usage_history.USAGE_HISTORY_FILE", tmp_path / "usage_history.jsonl")
    monkeypatch.setattr(gateway_module, "secret_store", _FakeSecretStore({
        "a": "tok-a",
        "b": "tok-b",
        "c": "tok-c",
        "dead": "tok-dead",
        "good": "tok-good",
        "only": "tok-only",
        "api1": "tok-api1",
    }))
    return tmp_path


class _FakeConnection:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _fake_response(status: int, headers=None, body: bytes = b"ok"):
    return UpstreamResponse(
        status=status,
        headers=headers or {},
        body_chunks=iter([body]),
        connection=_FakeConnection(),
    )


def _body(result) -> bytes:
    return b"".join(result.body_chunks) if result.body_chunks is not None else b""


def test_oauth_403_cools_down_and_fails_over_to_healthy_account(pool_env):
    """An OAuth account whose subscription ended returns HTTP 403. The proxy
    must cool it down, fail over on the same request to a healthy account, and
    never pin current_profile_id to the 403 account."""
    save_pool(Pool(profiles=[
        Profile(id="dead", name="ended@example.com", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="good", name="healthy@example.com", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    seen = []

    def transport(req):
        seen.append(req.headers.get("Authorization"))
        if req.headers.get("Authorization") == "Bearer tok-dead":
            return _fake_response(403, body=b'{"error":{"type":"permission_error","message":"no active subscription"}}')
        return _fake_response(200, body=b'{"id":"msg_ok"}')

    gw = Gateway(transport=transport)
    first = gw.handle("POST", "/v1/messages", {}, b'{"model":"claude-opus-5-5","messages":[]}')
    assert first.status == 200
    assert first.profile_id == "good"
    assert _body(first) == b'{"id":"msg_ok"}'
    assert seen == ["Bearer tok-dead", "Bearer tok-good"]

    snap = gw.runtime_snapshot()
    assert snap["dead"].state == ProfileState.COOLDOWN
    assert snap["dead"].state != ProfileState.AUTH_INVALID
    assert snap["dead"].cooldown_until is not None
    assert gw._current_profile_id == "good"

    # Follow-up requests stay sticky on the healthy account and never retry dead.
    second = gw.handle("POST", "/v1/messages", {}, b'{"model":"claude-opus-5-5","messages":[]}')
    assert second.status == 200
    assert second.profile_id == "good"
    assert seen == ["Bearer tok-dead", "Bearer tok-good", "Bearer tok-good"]


def test_403_breaks_take_over_and_routes_around_failed_account(pool_env):
    """Even when a user previously clicked Take Over on an account, once it
    starts returning 403 it enters cooldown, clears the takeover, and fails
    over to another eligible account on the same request."""
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    def transport(req):
        if req.headers.get("Authorization") == "Bearer tok-a":
            return _fake_response(403, body=b'{"error":{"type":"permission_error"}}')
        return _fake_response(200, body=b"ok-b")

    gw = Gateway(transport=transport)
    assert gw.force_active("a") is True

    result = gw.handle("POST", "/v1/messages", {}, b'{"model":"claude-opus-5-5","messages":[]}')
    assert result.status == 200
    assert result.profile_id == "b"
    assert gw._current_profile_id == "b"
    assert gw._manual_profile_id is None
    assert gw.runtime_snapshot()["a"].state == ProfileState.COOLDOWN


def test_403_with_no_alternative_relays_provider_body_without_pinning(pool_env):
    """When no other eligible account exists, the provider's exact 403 body is
    relayed honestly, the account is cooled down (not AUTH_INVALID), and
    current_profile_id is not moved onto it."""
    save_pool(Pool(profiles=[
        Profile(id="only", name="Only", kind="oauth", priority=1, automatic=True, enabled=True),
    ]))
    err = b'{"error":{"type":"permission_error","message":"subscription ended"}}'
    calls = []

    def transport(req):
        calls.append(req.headers.get("Authorization"))
        return _fake_response(403, body=err)

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b'{"model":"claude-opus-5-5","messages":[]}')
    assert result.status == 403
    assert result.profile_id == "only"
    assert _body(result) == err
    assert len(calls) == 1
    assert gw._current_profile_id is None
    assert gw.runtime_snapshot()["only"].state == ProfileState.COOLDOWN


def test_403_on_pinned_profile_does_not_substitute_another_account(pool_env):
    """An explicit --profile pin must still relay the pinned profile's 403
    rather than silently switching accounts, while cooling it down for
    unpinned traffic."""
    save_pool(Pool(profiles=[
        Profile(id="dead", name="Dead", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="good", name="Good", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    seen = []

    def transport(req):
        seen.append(req.headers.get("Authorization"))
        if req.headers.get("Authorization") == "Bearer tok-dead":
            return _fake_response(403, body=b'{"error":{"type":"permission_error"}}')
        return _fake_response(200, body=b"ok")

    gw = Gateway(transport=transport)
    pinned = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="dead")
    assert pinned.status == 403
    assert pinned.profile_id == "dead"
    assert seen == ["Bearer tok-dead"]
    assert gw.runtime_snapshot()["dead"].state == ProfileState.COOLDOWN

    # Unpinned traffic immediately routes around it.
    unpinned = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert unpinned.status == 200
    assert unpinned.profile_id == "good"


def test_api_profile_403_tries_default_model_first_then_fails_over_if_still_403(pool_env):
    """An API profile with default_model still gets its default_model retry
    first; only an unrecovered 403 cools it down and fails over."""
    save_pool(Pool(profiles=[
        Profile(id="api1", name="API1", kind="api", priority=1, automatic=True, enabled=True,
                default_model="claude-haiku-4-5"),
        Profile(id="good", name="Good", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    calls = []

    def transport(req):
        model = json.loads(req.body)["model"]
        auth = req.headers.get("x-api-key") or req.headers.get("Authorization")
        calls.append((auth, model))
        if auth == "tok-api1":
            return _fake_response(403, body=b'{"error":{"type":"permission_error"}}')
        return _fake_response(200, body=b"ok-good")

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {},
                       json.dumps({"model": "claude-opus-5", "messages": []}).encode())
    assert result.status == 200
    assert result.profile_id == "good"
    assert calls == [
        ("tok-api1", "claude-opus-5"),
        ("tok-api1", "claude-haiku-4-5"),
        ("Bearer tok-good", "claude-opus-5"),
    ]
    assert gw.runtime_snapshot()["api1"].state == ProfileState.COOLDOWN


def test_http_error_never_moves_current_profile_pointer(pool_env):
    """A 400 or 401 on a newly chosen profile must not move _current_profile_id
    onto a failing account."""
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: _fake_response(401, body=b'{"error":"bad"}'))
    res = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert res.status == 401
    assert gw._current_profile_id is None


def test_usage_endpoint_probe_does_not_clear_active_cooldown_or_streak(pool_env, monkeypatch):
    """A 200 from the read-only /api/oauth/usage probe updates usage figures
    but must not clear an active COOLDOWN from inference 429/403/5xx or reset
    consecutive_unretryable_failures."""
    now = datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc)
    pool = PoolSnapshot(profiles=[
        ProfileRuntime(profile_id="a", priority=1, switch_threshold=98.0, automatic=True),
    ])

    # Inference 403/503/429 cools the account down with streak=1 (30s).
    pool = observe(pool, "a", ProviderUnavailable(retry_after_seconds=None), now)
    assert pool.profiles[0].state == ProfileState.COOLDOWN
    assert pool.profiles[0].consecutive_unretryable_failures == 1
    deadline = pool.profiles[0].cooldown_until
    assert deadline == now + timedelta(seconds=30)

    # 10s later, usage_probe reads 52% weekly + Fable 100% from /api/oauth/usage.
    probe_snap = UsageSnapshot(
        percent=10.0,
        resets_at=now + timedelta(hours=4),
        confidence="measured",
        percent_7d=52.0,
        resets_at_7d=now + timedelta(days=5),
        model_windows=(ModelWindow(name="Fable", percent=100.0, resets_at=now + timedelta(days=5), active=True),),
        from_usage_endpoint=True,
    )
    pool = observe(pool, "a", probe_snap, now + timedelta(seconds=10))
    rt = pool.profiles[0]
    assert rt.state == ProfileState.COOLDOWN
    assert rt.cooldown_until == deadline
    assert rt.consecutive_unretryable_failures == 1
    assert rt.last_usage_percent_7d == 52.0
    assert len(rt.model_usage) == 1

    # Also verify via daemon._record_ping(..., from_usage_endpoint=True)
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: _fake_response(200))
    monkeypatch.setattr(daemon, "_gateway", gw)
    gw.runtime_snapshot()
    with gw._lock:
        gw._observe("a", ShortRateLimit(retry_after_seconds=1800.0), datetime.now(timezone.utc))
    assert gw.runtime_snapshot()["a"].state == ProfileState.COOLDOWN

    daemon._record_ping(
        Profile(id="a", name="A", kind="oauth"),
        {"status": 200, "headers": {
            "anthropic-ratelimit-unified-7d-utilization": "0.52",
            "anthropic-ratelimit-unified-7d-reset": str(int((datetime.now(timezone.utc) + timedelta(days=5)).timestamp())),
        }},
        from_usage_endpoint=True,
    )
    after = gw.runtime_snapshot()["a"]
    assert after.state == ProfileState.COOLDOWN
    assert after.last_usage_percent_7d == 52.0


def test_codex_403_cools_down_and_fails_over(pool_env, monkeypatch):
    """A Codex profile returning HTTP 403 cools down and fails over to another
    eligible profile, while still relaying 403 when it is the only profile."""
    save_pool(Pool(profiles=[
        Profile(id="c", name="Codex", kind="codex", priority=1, automatic=True, enabled=True,
                auth_mode="chatgpt_subscription"),
        Profile(id="a", name="Anthropic", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    def fake_run(profile, credential, body, timeout=120, parity=None, context=None, **kwargs):
        return OpenAIBridgeResult(status=403, headers={}, body_chunks=iter([b'{"error":"subscription_expired"}']))

    monkeypatch.setattr(gateway_module.openai_bridge, "run", fake_run)
    gw = Gateway(transport=lambda req: _fake_response(200, body=b"ok-anthropic"))
    result = gw.handle("POST", "/v1/messages", {}, b'{"model":"claude-opus-5-5","messages":[]}')
    assert result.status == 200
    assert result.profile_id == "a"
    assert gw._current_profile_id == "a"
    assert gw.runtime_snapshot()["c"].state == ProfileState.COOLDOWN


def test_403_on_fable_lane_fails_over_without_repeating_dead_account(pool_env):
    """When Fable falls back from a 429 account onto a higher-priority 403
    account, it must cool down the 403 account and continue to the next healthy
    account on the same request instead of pinning Fable to the 403 account."""
    save_pool(Pool(profiles=[
        Profile(id="a", name="RateLimited", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="dead", name="EndedSub", kind="oauth", priority=2, automatic=True, enabled=True),
        Profile(id="good", name="Healthy", kind="oauth", priority=3, automatic=True, enabled=True),
    ]))
    seen = []

    def transport(req):
        auth = req.headers.get("Authorization")
        seen.append(auth)
        if auth == "Bearer tok-a":
            return _fake_response(429, headers={"retry-after": "1800"}, body=b'{"error":"rate_limit"}')
        if auth == "Bearer tok-dead":
            return _fake_response(403, body=b'{"error":{"type":"permission_error"}}')
        return _fake_response(200, body=b"ok-fable")

    gw = Gateway(transport=transport)
    fable_body = json.dumps({"model": "claude-fable-5-2", "messages": []}).encode()
    res = gw.handle("POST", "/v1/messages", {}, fable_body)
    assert res.status == 200
    assert res.profile_id == "good"
    assert seen == ["Bearer tok-a", "Bearer tok-dead", "Bearer tok-good"]
    assert gw.runtime_snapshot()["a"].state == ProfileState.COOLDOWN
    assert gw.runtime_snapshot()["dead"].state == ProfileState.COOLDOWN

    # Next Fable request goes straight to good.
    res2 = gw.handle("POST", "/v1/messages", {}, fable_body)
    assert res2.status == 200
    assert res2.profile_id == "good"
    assert seen == ["Bearer tok-a", "Bearer tok-dead", "Bearer tok-good", "Bearer tok-good"]

