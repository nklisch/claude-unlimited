"""Tests for Anthropic `cedar_ember` manual usage-reset grant parsing,
persistence, /api/profiles serialization, and dynamic support for future reset
types and cleared windows."""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

import claude_unlimited.daemon as daemon
import claude_unlimited.gateway as gateway_module
import claude_unlimited.usage_probe as usage_probe
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.observation import LimitResetGrant, UsageSnapshot
from claude_unlimited.router import PoolSnapshot, ProfileRuntime, observe


def test_anthropic_limit_resets_parses_known_and_future_dynamic_grant_kinds():
    future = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()
    body = {
        "cedar_ember": {
            "eligible": True,
            "grants": [
                {
                    "id": "grant-session-1",
                    "label": "",
                    "type": "session",
                    "resets_total": 2,
                    "resets_left": 1,
                    "ends_at": future,
                    "clears": ["five_hour"],
                    "paused": False,
                    "usable_now": True,
                    "use_requires_limit": True,
                    "gives_back_weekly": False,
                    "unavailable_reason": None,
                },
                {
                    # Future unknown grant type + custom label + unknown window name
                    "id": "grant-promo-99",
                    "label": "Holiday Fable Refill",
                    "type": "fable_promo",
                    "resets_total": 3,
                    "resets_left": 2,
                    "ends_at": future,
                    "clears": ["seven_day_overage_included", "seven_day_custom_future"],
                    "paused": False,
                    "usable_now": False,
                    "use_requires_limit": True,
                    "gives_back_weekly": True,
                    "unavailable_reason": "needs_limit",
                },
                {
                    # Exhausted grant (resets_left == 0) is omitted
                    "id": "grant-spent",
                    "type": "weekly",
                    "resets_total": 1,
                    "resets_left": 0,
                },
            ],
        }
    }
    grants = usage_probe.anthropic_limit_resets(body)
    assert grants is not None and len(grants) == 2

    g0, g1 = grants
    assert g0.id == "grant-session-1"
    assert g0.kind == "session"
    assert g0.resets_left == 1 and g0.resets_total == 2
    assert g0.clears == ("five_hour",)
    assert g0.usable_now is True

    assert g1.id == "grant-promo-99"
    assert g1.label == "Holiday Fable Refill"
    assert g1.kind == "fable_promo"
    assert g1.resets_left == 2 and g1.resets_total == 3
    assert g1.clears == ("seven_day_overage_included", "seven_day_custom_future")
    assert g1.gives_back_weekly is True
    assert g1.unavailable_reason == "needs_limit"


def test_anthropic_limit_resets_handles_missing_and_ineligible():
    assert usage_probe.anthropic_limit_resets({"five_hour": {"utilization": 10}}) is None
    assert usage_probe.anthropic_limit_resets({"cedar_ember": {"eligible": False, "grants": [{"resets_left": 2}]}}) == ()
    assert usage_probe.anthropic_limit_resets({"cedar_ember": None}) == ()


def test_real_response_snapshot_keeps_existing_limit_resets():
    now = datetime(2026, 11, 29, 19, 0, tzinfo=timezone.utc)
    grant = LimitResetGrant(id="g1", kind="weekly", resets_left=1, clears=("seven_day",))
    pool = PoolSnapshot(profiles=[
        ProfileRuntime(profile_id="a", priority=1, switch_threshold=98.0, automatic=True, limit_resets=(grant,)),
    ])
    # Real inference response carries limit_resets=None -> must preserve grant.
    kept = observe(pool, "a", UsageSnapshot(percent=20.0, resets_at=None, confidence="measured"), now)
    assert kept.profiles[0].limit_resets == (grant,)

    # Usage endpoint read carrying empty tuple clears spent grants.
    cleared = observe(kept, "a", UsageSnapshot(percent=20.0, resets_at=None, confidence="measured", limit_resets=()), now)
    assert cleared.profiles[0].limit_resets == ()


def test_limit_resets_persist_across_restart_and_serialize_on_api_profiles(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    monkeypatch.setattr("claude_unlimited.gateway.usage_history.USAGE_HISTORY_FILE", tmp_path / "usage_history.jsonl")

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    now = datetime.now(timezone.utc)
    future = now + timedelta(days=5)
    expired = now - timedelta(hours=1)

    gw = Gateway()
    monkeypatch.setattr(daemon, "_gateway", gw)
    gw.runtime_snapshot()

    daemon._record_ping(
        Profile(id="a", name="A", kind="oauth"),
        {
            "status": 200,
            "headers": {
                "anthropic-ratelimit-unified-7d-utilization": "0.4",
                "anthropic-ratelimit-unified-7d-reset": str(int(future.timestamp())),
            },
        },
        limit_resets=(
            LimitResetGrant(
                id="g-live",
                label="Promo Weekly",
                kind="promo_weekly",
                resets_left=2,
                resets_total=2,
                clears=("seven_day", "seven_day_future_model"),
                ends_at=future,
                usable_now=True,
                gives_back_weekly=True,
            ),
            LimitResetGrant(
                id="g-expired",
                kind="session",
                resets_left=1,
                ends_at=expired,
            ),
        ),
        from_usage_endpoint=True,
    )

    # Fresh Gateway restores persisted live grant and drops the expired one.
    gw2 = Gateway()
    snap = gw2.runtime_snapshot()["a"]
    assert len(snap.limit_resets) == 1
    assert snap.limit_resets[0].id == "g-live"
    assert snap.limit_resets[0].kind == "promo_weekly"
    assert snap.limit_resets[0].clears == ("seven_day", "seven_day_future_model")

    # Serialized /api/profiles payload carries the dynamic grant fields cleanly.
    serialized = daemon._profile_to_public_dict(
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        snap,
        {},
        False,
    )
    assert len(serialized["limit_resets"]) == 1
    row = serialized["limit_resets"][0]
    assert row["label"] == "Promo Weekly"
    assert row["kind"] == "promo_weekly"
    assert row["resets_left"] == 2
    assert row["resets_total"] == 2
    assert row["clears"] == ["seven_day", "seven_day_future_model"]
    assert row["usable_now"] is True
    assert row["gives_back_weekly"] is True


class _FakeResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_apply_anthropic_limit_reset_sends_cedar_ember_payload_and_parses_outcomes(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append((req.full_url, req.get_method(), dict(req.header_items()), json.loads(req.data.decode("utf-8")), timeout))
        return _FakeResponse(200, {
            "result": "reset",
            "resets_left": 0,
            "cleared": ["five_hour", "seven_day"],
            "weekly_resets_at": "2026-12-06T00:00:00Z",
        })

    monkeypatch.setattr(usage_probe, "_urlopen", fake_urlopen)
    res = usage_probe.apply_anthropic_limit_reset(
        "fake-access-token",
        org_uuid="org-1234-abcd",
        grant_id="grant_session_1",
        request_id="req-fixed-1",
    )
    assert res.ok is True
    assert res.status == 200
    assert res.result == "reset"
    assert res.resets_left == 0
    assert res.cleared == ("five_hour", "seven_day")
    assert res.weekly_resets_at == "2026-12-06T00:00:00Z"

    assert len(seen) == 1
    url, method, headers, payload, timeout = seen[0]
    assert url == "https://api.anthropic.com/api/organizations/org-1234-abcd/reset_rate_limits"
    assert method == "POST"
    assert payload == {"program": "cedar_ember", "grant_id": "grant_session_1", "request_id": "req-fixed-1"}
    lower_headers = {k.lower(): v for k, v in headers.items()}
    assert lower_headers["authorization"] == "Bearer fake-access-token"
    assert lower_headers["anthropic-beta"] == usage_probe.ANTHROPIC_OAUTH_BETA
    assert lower_headers["content-type"] == "application/json"
    assert timeout == usage_probe.LIMIT_RESET_TIMEOUT_SECONDS


def test_apply_anthropic_limit_reset_handles_non_reset_outcomes_and_validation(monkeypatch):
    import io
    import urllib.error

    # Malformed ids fail before touching the network seam.
    def fail_urlopen(*_args, **_kwargs):
        raise AssertionError("_urlopen must not be called on invalid inputs")

    monkeypatch.setattr(usage_probe, "_urlopen", fail_urlopen)
    with pytest.raises(ValueError):
        usage_probe.apply_anthropic_limit_reset("tok", org_uuid="../bad", grant_id="g1")
    with pytest.raises(ValueError):
        usage_probe.apply_anthropic_limit_reset("tok", org_uuid="org-1", grant_id="BAD GRANT!")

    # Structured not_limited 200 response
    monkeypatch.setattr(
        usage_probe,
        "_urlopen",
        lambda req, timeout=None: _FakeResponse(200, {"result": "not_limited", "reason": "not_limited", "resets_left": 1}),
    )
    r_not_limited = usage_probe.apply_anthropic_limit_reset("tok", org_uuid="org-1", grant_id="g1")
    assert r_not_limited.ok is False
    assert r_not_limited.result == "not_limited"
    assert r_not_limited.resets_left == 1

    # HTTP 429 -> rate_limited
    def err_429(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(usage_probe, "_urlopen", err_429)
    r_429 = usage_probe.apply_anthropic_limit_reset("tok", org_uuid="org-1", grant_id="g1")
    assert r_429.ok is False and r_429.status == 429 and r_429.result == "rate_limited"

    # HTTP 403 -> auth_error
    def err_403(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {},
            io.BytesIO(json.dumps({"error": {"message": "missing scope"}}).encode("utf-8")),
        )

    monkeypatch.setattr(usage_probe, "_urlopen", err_403)
    r_403 = usage_probe.apply_anthropic_limit_reset("tok", org_uuid="org-1", grant_id="g1")
    assert r_403.ok is False and r_403.status == 403 and r_403.result == "auth_error"
    assert r_403.message == "missing scope"


def test_daemon_limit_reset_route_requires_confirmation_and_refreshes_profile(monkeypatch, tmp_path):
    import http.client
    import threading
    from http.server import HTTPServer

    from claude_unlimited.anthropic_oauth import AccountProfile

    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    monkeypatch.setattr("claude_unlimited.gateway.usage_history.USAGE_HISTORY_FILE", tmp_path / "usage_history.jsonl")

    oauth_profile = Profile(id="p-oauth", name="Claude A", kind="oauth", account_uuid="acct-1", priority=1, automatic=True, enabled=True)
    api_profile = Profile(id="p-api", name="API Key", kind="api", priority=2, automatic=True, enabled=True)
    save_pool(Pool(profiles=[oauth_profile, api_profile]))

    gw = Gateway()
    monkeypatch.setattr(daemon, "_gateway", gw)
    gw.runtime_snapshot()
    monkeypatch.setattr(daemon.profile_repo.secret_store, "get_token", lambda pid: "fake-token" if pid == "p-oauth" else "sk-ant-key")
    monkeypatch.setattr(gw, "_maybe_refresh_credential", lambda profile, stored: stored)
    daemon._ORG_UUID_CACHE.clear()

    org_lookups = []
    def fake_fetch_profile(access_token):
        org_lookups.append(access_token)
        return AccountProfile(
            account_uuid="acct-1",
            email="a@example.com",
            display_name="A",
            org_uuid="org-uuid-99",
            org_name="Org",
            has_claude_max=True,
            has_claude_pro=False,
        )

    monkeypatch.setattr(daemon.anthropic_oauth, "fetch_account_profile", fake_fetch_profile)

    upstream_calls = []
    def fake_urlopen(req, timeout=None):
        upstream_calls.append((req.get_method(), req.full_url, req.data))
        if req.get_method() == "POST":
            return _FakeResponse(200, {"result": "reset", "resets_left": 0, "cleared": ["five_hour"]})
        # Follow-up read-only usage refresh
        return _FakeResponse(200, {
            "five_hour": {"utilization": 0.0, "resets_at": "2026-12-01T00:00:00Z"},
            "seven_day": {"utilization": 12.0, "resets_at": "2026-12-06T00:00:00Z"},
            "cedar_ember": {"eligible": True, "grants": []},
        })

    monkeypatch.setattr(usage_probe, "_urlopen", fake_urlopen)

    server = HTTPServer(("127.0.0.1", 0), daemon._DashboardHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        def post(path: str, body: dict):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                path,
                body=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": daemon._CSRF_TOKEN},
            )
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
            return resp.status, data

        # 1. Missing confirmation is refused before touching Anthropic.
        status, data = post("/api/profiles/p-oauth/limit-reset", {"grant_id": "grant-1"})
        assert status == 400 and data["error"] == "confirmation_required"
        assert upstream_calls == [] and org_lookups == []

        # 2. confirmed: false is also refused.
        status, data = post("/api/profiles/p-oauth/limit-reset", {"grant_id": "grant-1", "confirmed": False})
        assert status == 400 and data["error"] == "confirmation_required"
        assert upstream_calls == []

        # 3. Non-OAuth profile is refused.
        status, data = post("/api/profiles/p-api/limit-reset", {"grant_id": "grant-1", "confirmed": True})
        assert status == 400 and data["error"] == "unsupported_profile"
        assert upstream_calls == []

        # 4. Confirmed OAuth request applies reset and refreshes profile usage.
        status, data = post("/api/profiles/p-oauth/limit-reset", {"grant_id": "grant-1", "confirmed": True})
        assert status == 200
        assert data["ok"] is True
        assert data["result"] == "reset"
        assert data["cleared"] == ["five_hour"]
        assert data["profile"]["usage_5h_percent"] == 0.0
        assert data["profile"]["limit_resets"] == []
        assert len(org_lookups) == 1
        assert [m for m, _, _ in upstream_calls] == ["POST", "GET"]

        # 5. Second call reuses cached org_uuid without another /api/oauth/profile lookup.
        status, data = post("/api/profiles/p-oauth/limit-reset", {"grant_id": "grant-2", "confirmed": True})
        assert status == 200
        assert len(org_lookups) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_limit_reset_locales_complete():
    import pathlib

    locales_dir = pathlib.Path(__file__).resolve().parent.parent / "claude_unlimited" / "locales"
    en = json.loads((locales_dir / "en.json").read_text(encoding="utf-8"))
    required = {k for k in en if "limit_reset" in k}
    assert "modal.limit_reset.confirm_btn" in required
    assert "profile.limit_reset_apply_btn" in required
    for lang in ("de", "es", "ro"):
        loc = json.loads((locales_dir / f"{lang}.json").read_text(encoding="utf-8"))
        missing = required - set(loc.keys())
        assert not missing, f"{lang}.json missing keys: {missing}"
