"""Weekly-only Anthropic readings, entirely offline."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from claude_unlimited import daemon, observation, usage_probe
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.router import PoolSnapshot, ProfileRuntime, ProfileState, observe

NOW = datetime(2026, 9, 15, tzinfo=timezone.utc)
RESET = "2026-09-22T14:00:00+00:00"
MODEL = {"kind": "weekly_scoped", "percent": 26, "resets_at": RESET,
         "scope": {"model": {"display_name": "Fable"}}}


@pytest.mark.parametrize("body", [
    {"seven_day": {"utilization": 23, "resets_at": RESET}, "limits": [MODEL]},
    {"limits": [{"kind": "weekly_all", "percent": 23, "resets_at": RESET}, MODEL]},
])
def test_weekly_only_fetch_and_classify(monkeypatch, body):
    monkeypatch.setattr(usage_probe, "_get", lambda *_: (200, None, body))
    result = usage_probe.fetch_anthropic_usage("synthetic")
    snapshot = observation.classify(200, result.headers, NOW)
    assert isinstance(snapshot, observation.UsageSnapshot)
    assert snapshot.percent is None and snapshot.resets_at is None
    assert snapshot.percent_7d == 23 and snapshot.resets_at_7d == datetime.fromisoformat(RESET)
    assert result.model_windows == (observation.ModelWindow("Fable", 26, datetime.fromisoformat(RESET)),)


@pytest.mark.parametrize("body", [
    {}, {"limits": [MODEL]}, {"seven_day": {"utilization": "10"}},
    {"limits": [{"kind": "weekly_all", "percent": float("nan")}]},
    {"limits": [{"kind": "weekly_all", "percent": -1}]},
])
def test_no_readable_account_window_is_a_failure(body, tmp_path):
    headers = usage_probe.anthropic_usage_headers(body)
    assert headers is None
    scheduler = usage_probe.Scheduler(clock=lambda: 1000, state_file=tmp_path / "state.json")
    scheduler.record("a", "anthropic", usage_probe.ProbeResult(status=200, headers=headers))
    assert scheduler._loaded()["profiles"]["a"]["kind"] == "failure"


def test_weekly_zero_is_a_reading_and_bad_headers_are_not():
    headers = usage_probe.anthropic_usage_headers({"seven_day": {"utilization": 0}})
    snapshot = observation.classify(200, headers, NOW)
    assert isinstance(snapshot, observation.UsageSnapshot)
    assert snapshot.percent is None and snapshot.percent_7d == 0
    assert isinstance(observation.classify(200, {"anthropic-ratelimit-unified-7d-utilization": "nan"}, NOW),
                      observation.Unknown)


def test_current_valid_weekly_row_takes_precedence_over_legacy():
    headers = usage_probe.anthropic_usage_headers({
        "seven_day": {"utilization": 12}, "limits": [{"kind": "weekly_all", "percent": 34}]})
    assert observation.classify(200, headers, NOW).percent_7d == 34


@pytest.mark.parametrize("window, reset", [("5h", NOW + timedelta(hours=1)),
                                          ("7d", NOW + timedelta(days=1)),
                                          ("5h", None)])
def test_omitted_window_keeps_a_quota_hold(window, reset):
    profile = ProfileRuntime(profile_id="a", priority=1, switch_threshold=98, automatic=True)
    pool = observe(PoolSnapshot([profile]), "a", observation.QuotaExhausted(reset, window), NOW)
    reading = (observation.UsageSnapshot(None, None, "measured", percent_7d=20)
               if window == "5h" else observation.UsageSnapshot(20, None, "measured"))
    after = observe(pool, "a", reading, NOW).profiles[0]
    assert after.state == ProfileState.DRAINING
    assert (after.last_usage_percent if window == "5h" else after.last_usage_percent_7d) == 100


def test_expired_omitted_window_does_not_hold_and_toggle_still_applies():
    profile = ProfileRuntime(profile_id="a", priority=1, switch_threshold=98, automatic=True,
                             last_usage_percent=100, resets_at=NOW - timedelta(seconds=1))
    reading = observation.UsageSnapshot(None, None, "measured", percent_7d=20)
    after = observe(PoolSnapshot([profile]), "a", reading, NOW).profiles[0]
    assert after.last_usage_percent is None and after.state == ProfileState.ELIGIBLE
    profile.resets_at = NOW + timedelta(hours=1)
    profile.check_five_hour_limit = False
    after = observe(PoolSnapshot([profile]), "a", reading, NOW).profiles[0]
    assert after.last_usage_percent == 100 and after.state == ProfileState.ELIGIBLE


def test_reported_window_replaces_previous_hold_and_weekly_can_drain():
    profile = ProfileRuntime(profile_id="a", priority=1, switch_threshold=98, automatic=True,
                             last_usage_percent=100, resets_at=NOW + timedelta(hours=1))
    reading = observation.UsageSnapshot(20, None, "measured", percent_7d=99,
                                        resets_at_7d=NOW + timedelta(days=1))
    after = observe(PoolSnapshot([profile]), "a", reading, NOW).profiles[0]
    assert after.last_usage_percent == 20 and after.state == ProfileState.DRAINING
    reading = observation.UsageSnapshot(None, None, "measured", percent_7d=10)
    after = observe(PoolSnapshot([after]), "a", reading, NOW).profiles[0]
    assert after.state == ProfileState.ELIGIBLE


def test_weekly_only_tick_updates_dashboard_and_clears_persisted_failure(monkeypatch, tmp_path):
    from claude_unlimited import config, profiles, runtime_state

    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(runtime_state, "RUNTIME_STATE_FILE", tmp_path / "runtime.json")
    profile = Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)
    save_pool(Pool(profiles=[profile]))
    gateway = Gateway(transport=lambda req: None)
    monkeypatch.setattr(daemon, "_gateway", gateway)
    monkeypatch.setattr(profiles.secret_store, "get_token", lambda _: "synthetic")
    monkeypatch.setattr(gateway, "_maybe_refresh_credential", lambda _profile, token: token)
    monkeypatch.setattr(usage_probe, "_get", lambda *_: (200, None, {
        "limits": [{"kind": "weekly_all", "percent": 23, "resets_at": RESET}, MODEL]}))
    clock = 1_800_000_000.0
    path = tmp_path / "probe.json"
    path.write_text(json.dumps({"profiles": {"a": {"kind": "failure", "streak": 93,
                                                    "not_before": clock - 1}},
                                "providers": {}, "last_polled_at": {}}))
    scheduler = usage_probe.Scheduler(clock=lambda: clock, state_file=path)
    monkeypatch.setattr(daemon, "_usage_probe", scheduler)
    daemon._run_usage_probe_tick()
    runtime = gateway.runtime_snapshot()["a"]
    public = daemon._profile_to_public_dict(profile, runtime)
    assert public["usage_5h_percent"] is None
    assert public["usage_7d_percent"] == 23
    assert public["usage_7d_resets_at"] == RESET
    assert public["model_usage"] == [{"name": "Fable", "percent": 26,
                                      "resets_at": RESET, "active": False}]
    state = json.loads(path.read_text())
    assert "a" not in state["profiles"] and state["last_polled_at"]["a"] == clock
    assert scheduler.due([usage_probe.Candidate("a", "anthropic")]) == []
