"""Behaviour tests for bounded memory across the proxy hot path, SSE capture,
SQLite aggregate caching, Codex reasoning state, and pooled HTTP workers."""

import json
import threading
import time
import urllib.request

import pytest

import claude_unlimited.daemon as daemon
import claude_unlimited.db as db
import claude_unlimited.gateway as gateway_mod
import claude_unlimited.proxy as proxy_mod
import claude_unlimited.usage_history as usage_history
import claude_unlimited.usage_tracking as usage_tracking
from claude_unlimited import codex_state, placeholder_token
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.upstream import UpstreamResponse


class _FakeConn:
    def close(self):
        pass


class _FakeSecretStore:
    def __init__(self, tokens):
        self.tokens = tokens

    def get_token(self, profile_id):
        return self.tokens[profile_id]


def _fake_sse_response():
    sse = (
        b'event: message_start\n'
        b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-5","usage":{"input_tokens":5,"output_tokens":1}}}\n\n'
        b'event: message_delta\n'
        b'data: {"type":"message_delta","usage":{"input_tokens":5,"output_tokens":9}}\n\n'
        b'event: message_stop\n'
        b'data: {"type":"message_stop"}\n\n'
    )
    return UpstreamResponse(
        status=200,
        headers={"content-type": "text/event-stream"},
        body_chunks=iter([sse]),
        connection=_FakeConn(),
    )


def test_messages_request_body_is_parsed_at_most_once_end_to_end(monkeypatch, tmp_path):
    """A multi-MB /v1/messages request used to be json.loads()'d 5-6 times
    across daemon, gateway, and proxy. Ensure the full request payload is
    decoded at most once and re-serialized at most once even with account_uuid
    rewrite + effort injection."""
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(placeholder_token, "APP_DIR", tmp_path)
    monkeypatch.setattr(placeholder_token, "TOKEN_FILE", tmp_path / "placeholder_token")
    monkeypatch.setattr("claude_unlimited.gateway.secret_store", _FakeSecretStore({"a": "real-tok"}))
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    db.close_this_thread()

    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", account_uuid="target-uuid", automatic=True, enabled=True),
    ]))

    server = daemon.make_server(host="127.0.0.1", port=0)
    captured = []
    daemon._gateway._transport = lambda req: (captured.append(req), _fake_sse_response())[1]
    daemon._gateway._runtime = {}
    daemon._gateway._current_profile_id = None
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    big_payload = json.dumps({
        "model": "claude-sonnet-4-5",
        "stream": True,
        "metadata": {"user_id": json.dumps({"account_uuid": "stale-uuid", "session_id": "sess-1"})},
        "messages": [{"role": "user", "content": [{"type": "text", "text": "x" * 20_000}]}],
    }).encode("utf-8")

    real_loads = json.loads
    real_dumps = json.dumps
    large_loads = 0
    large_dumps = 0

    def counting_loads(s, *a, **k):
        nonlocal large_loads
        if isinstance(s, (bytes, bytearray, str)) and len(s) >= 10_000:
            large_loads += 1
        return real_loads(s, *a, **k)

    def counting_dumps(obj, *a, **k):
        nonlocal large_dumps
        out = real_dumps(obj, *a, **k)
        if len(out) >= 10_000:
            large_dumps += 1
        return out

    monkeypatch.setattr(daemon.json, "loads", counting_loads)
    monkeypatch.setattr(gateway_mod.json, "loads", counting_loads)
    monkeypatch.setattr(proxy_mod.json, "loads", counting_loads)
    monkeypatch.setattr(proxy_mod.json, "dumps", counting_dumps)

    try:
        token = placeholder_token.get_or_create()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/messages",
            data=big_payload,
            method="POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            resp.read()

        assert large_loads == 1
        assert large_dumps == 1
        assert len(captured) == 1
        sent = real_loads(captured[0].body)
        assert real_loads(sent["metadata"]["user_id"])["account_uuid"] == "target-uuid"

        # When account_uuid already matches and no effort override is needed
        # (haiku has no parity reasoning effort), zero re-serializations happen.
        large_loads = 0
        large_dumps = 0
        same_uuid_payload = real_dumps({
            "model": "claude-haiku-4-5",
            "stream": True,
            "metadata": {"user_id": real_dumps({"account_uuid": "target-uuid", "session_id": "sess-1"})},
            "messages": [{"role": "user", "content": [{"type": "text", "text": "y" * 20_000}]}],
        }).encode("utf-8")
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/messages",
            data=same_uuid_payload,
            method="POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req2, timeout=5) as resp:
            assert resp.status == 200
            resp.read()

        assert large_loads == 1
        assert large_dumps == 0
        assert captured[1].body == same_uuid_payload
    finally:
        server.shutdown()
        t.join(timeout=2)
        server.server_close()
        db.close_this_thread()


def test_usage_capture_drains_crlf_sse_and_caps_undelimited_streams():
    crlf_sse = (
        b'event: message_start\r\n'
        b'data: {"type":"message_start","message":{"model":"claude-haiku-4-5","usage":{"input_tokens":12,"output_tokens":1}}}\r\n\r\n'
        + (b'event: content_block_delta\r\ndata: {"type":"content_block_delta","delta":{"text":"' + b"a" * 512 + b'"}}\r\n\r\n') * 200
        + b'event: message_delta\r\n'
        b'data: {"type":"message_delta","usage":{"input_tokens":12,"output_tokens":34}}\r\n\r\n'
    )
    capture = usage_tracking.UsageCapture()
    max_buf = 0
    out = bytearray()
    for i in range(0, len(crlf_sse), 137):
        chunk = crlf_sse[i:i + 137]
        for yielded in capture.wrap(iter([chunk]), "text/event-stream"):
            out.extend(yielded)
        max_buf = max(max_buf, len(capture._sse_buffer))

    # Full-stream check (wrap clears buffer in finally; also check mid-stream bound).
    capture2 = usage_tracking.UsageCapture()
    chunks = [crlf_sse[i:i + 137] for i in range(0, len(crlf_sse), 137)]
    gen = capture2.wrap(iter(chunks), "text/event-stream")
    forwarded = bytearray()
    for c in gen:
        forwarded.extend(c)
        assert len(capture2._sse_buffer) < 4096
    assert bytes(forwarded) == crlf_sse
    assert capture2.model == "claude-haiku-4-5"
    assert capture2.usage == {"input_tokens": 12, "output_tokens": 34}
    assert capture2._sse_buffer == b""

    # Undelimited stream exceeding cap must not buffer unboundedly and still
    # recover on the next real \n\n delimiter.
    capture3 = usage_tracking.UsageCapture()
    giant = [b"data: " + b"z" * 200_000 for _ in range(10)] + [
        b'\n\nevent: message_delta\ndata: {"type":"message_delta","usage":{"input_tokens":3,"output_tokens":4}}\n\n'
    ]
    forwarded3 = bytearray()
    for c in capture3.wrap(iter(giant), "text/event-stream"):
        forwarded3.extend(c)
        assert len(capture3._sse_buffer) <= usage_tracking._SSE_BUFFER_CAP_BYTES
    assert bytes(forwarded3) == b"".join(giant)
    assert capture3.usage == {"input_tokens": 3, "output_tokens": 4}


def test_usage_history_aggregate_cache_avoids_rescanning_and_stays_exact(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    db.close_this_thread()
    usage_history._clear_aggregate_caches()

    usage_history.record("p1", "-proj-a", "claude-sonnet-4-5", {"input_tokens": 100, "output_tokens": 20})

    real_query = db.query
    queries = []

    def tracking_query(sql, params=()):
        queries.append(sql)
        return real_query(sql, params)

    monkeypatch.setattr(db, "query", tracking_query)
    try:
        # First call warms each cache once.
        t1 = usage_history.totals_by_profile()
        p1 = usage_history.totals_by_project()
        l1 = usage_history.latest_by_profile()
        assert len(queries) == 3

        # Repeated polls hit cache with zero SQL queries.
        for _ in range(10):
            assert usage_history.totals_by_profile() == t1
            assert usage_history.totals_by_project() == p1
            assert usage_history.latest_by_profile() == l1
        assert len(queries) == 3

        # record() updates warm caches incrementally — still zero SQL rescans.
        usage_history.record("p1", "-proj-a", "claude-haiku-4-5", {"input_tokens": 50, "output_tokens": 10})
        assert usage_history.totals_by_profile()["p1"]["tokens"] == 180
        assert usage_history.totals_by_project()["-proj-a"]["tokens"] == 180
        assert usage_history.latest_by_profile()["p1"]["model"] == "claude-haiku-4-5"
        assert len(queries) == 3

        # Exact match against fresh pure computation.
        events = usage_history.list_events()
        assert usage_history.totals_by_profile() == usage_history.usage_by_profile(events)
        assert usage_history.totals_by_project() == usage_history.tokens_by_project(events)
        assert usage_history.latest_by_profile() == usage_history.last_use_by_profile(events)

        # Direct SQL write outside record() invalidates via write_generation().
        before_q = len(queries)
        db.execute(
            "INSERT INTO usage_event (ts, profile_id, model, input_tokens, output_tokens) VALUES (?, ?, ?, ?, ?)",
            ("2099-01-01T00:00:00+00:00", "p1", "direct-sql-model", 7, 3),
        )
        assert usage_history.totals_by_profile()["p1"]["tokens"] == 190
        assert usage_history.latest_by_profile()["p1"]["model"] == "direct-sql-model"
        assert len(queries) > before_q

        # reset() empties everything.
        usage_history.reset()
        assert usage_history.totals_by_profile() == {}
        assert usage_history.totals_by_project() == {}
        assert usage_history.latest_by_profile() == {}
    finally:
        db.close_this_thread()
        usage_history._clear_aggregate_caches()


def test_codex_state_evicts_expired_reasoning_on_write(monkeypatch):
    codex_state.clear()
    now = [1000.0]
    monkeypatch.setattr(codex_state.time, "monotonic", lambda: now[0])
    try:
        big = [{"type": "reasoning", "encrypted_content": "a" * 1000}]
        codex_state.remember_reasoning("p1", "m1", ["call:old"], big)
        assert codex_state._reasoning_bytes == 1000

        now[0] += codex_state.REASONING_TTL_SECONDS + 10.0
        codex_state.remember_reasoning("p1", "m1", ["call:new"], [{"type": "reasoning", "encrypted_content": "b" * 100}])
        assert codex_state.reasoning_for("p1", "m1", ["call:old"]) == []
        assert len(codex_state.reasoning_for("p1", "m1", ["call:new"])) == 1
        assert codex_state._reasoning_bytes == 100
    finally:
        codex_state.clear()


def test_pooled_server_reuses_worker_threads_without_blocking_concurrent_requests():
    server = daemon.make_server(host="127.0.0.1", port=0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # 25 sequential /health calls should reuse a single worker thread
        # rather than spawning 25 OS threads.
        for _ in range(25):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
                assert resp.status == 200
        assert server._request_pool._seq <= 4

        # Concurrent requests must still run in parallel (no single-worker bottleneck).
        started = threading.Barrier(4)
        results = []

        def hit():
            started.wait(timeout=3)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
                results.append(resp.status)

        workers = [threading.Thread(target=hit) for _ in range(4)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=5)
        assert results == [200] * 4
    finally:
        server.shutdown()
        t.join(timeout=2)
        server.server_close()
