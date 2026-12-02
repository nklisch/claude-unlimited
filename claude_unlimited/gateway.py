"""Ties Router + Observation + Proxy + secret_store into one handle() call.

This is the Proxy module's orchestration layer (see the implementation
review's module list) — the HTTP-server plumbing lives in daemon.py, the
pure decision/transform logic lives in router.py/observation.py/proxy.py,
and the real socket I/O lives in upstream.py. This file is what a real
request handler calls; it's kept separate from daemon.py's BaseHTTPRequestHandler
subclass so it can be tested with a fake `transport` callable instead of a
real HTTPS connection.

Safety rule, structural rather than by convention: this module NEVER forwards a single byte of the upstream
response body before deciding whether to retry on quota-exhaustion. Status
and headers arrive first (see upstream.send's use of http.client, which
reads the header block before any body read); the retry decision is made
right there, before body_chunks is ever iterated. Once the caller starts
draining body_chunks, that response is committed — Gateway will not retry
underneath it.
"""

from __future__ import annotations

import http.client
import itertools
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator, Optional

from . import activity, eco, gpt_windows, speech, connectors, notifications, oauth_credential, oauth_login, openai_bridge, openai_credential, openai_models, openai_observation, openai_translate, project_attribution, project_usage, runtime_state, secret_store, usage_history, usage_probe, usage_tracking
from . import profiles as profile_repo
from .config import Pool, Profile, load_pool
from .observation import AuthInvalid, LimitResetGrant, ModelWindow, ProviderUnavailable, QuotaExhausted, ShortRateLimit, Unknown, UsageSnapshot, classify
from .proxy import build_upstream_request, filter_response_headers, request_model, rewrite_model
from .router import (
    PoolSnapshot,
    ProfileRuntime,
    FABLE_MODEL_ID,
    ProfileState,
    RequestFit,
    RoutingDecision,
    choose,
    choose_for_new_branch,
    fable_bucket,
    fable_spent_subscriptions,
    fits,
    has_room,
    model_spent,
    observe,
    record_credits,
    recover_expired_cooldowns,
    reserves_fable,
    rotation_key,
    primary_spent,
    usage_limited,
    usage_state,
    weekly_spent,
)
from .upstream import (
    MAX_ATTEMPTS,
    RETRY_BACKOFF_SECONDS,
    Trace,
    UpstreamResponse,
    failure_fields,
    provider_request_id,
    retry_after_seconds,
    trace_meta,
    tracing,
)
from .upstream import send_with_retry as real_send

_REAL_OPENAI_BRIDGE_RUN = openai_bridge.run

MAX_ROTATION_ATTEMPTS = 4  # bounded — never loop the whole pool forever on a bad run

# How long an idle branch keeps its account pin. A pin is only a routing
# preference, so outliving Anthropic's prompt cache costs nothing; expiring too
# eagerly would scatter a slow-but-live branch across accounts. Evicted lazily
# at request boundaries (no background task), like session_tokens' prune-on-touch.
BRANCH_PIN_TTL_SECONDS = 3600.0
# Hard ceiling so a long-lived daemon can't accumulate pins without bound;
# oldest-touched is evicted first.
BRANCH_PIN_CAP = 512


def _pin_clock() -> float:
    """The branch-pin store's clock — its own seam, so a test can age pins
    without replacing time.monotonic for every thread in the process."""
    return time.monotonic()


# An agent moved off an unavailable account is logged every time, but the
# desktop notification fires at most this often per source account: one busy
# session can move many agents off the same account within seconds.
BRANCH_MOVE_NOTIFY_INTERVAL_SECONDS = 900.0
# Decision reasons that mean "this request was routed for ONE branch, not by
# the shared rotation pointer". Such a request must never move that pointer or
# fire a "Rotated" notification — the same discipline an explicit --profile pin
# already follows, for the same reason: other concurrent sessions and branches
# are relying on normal rotation at the same moment.
_BRANCH_ROUTED_REASONS = frozenset({"branch_pinned", "subagent_forced", "branch_assigned"})


def _client_label(headers: dict) -> str:
    """A short name for whoever sent this request, for the Activity log.

    Exists because "is the desktop app actually routed through the pool?" was
    only answerable by correlating timestamps by hand. The Claude Code CLI and
    the desktop app both identify themselves in User-Agent; anything else is
    reported as-is, truncated."""
    ua = ""
    for key, value in (headers or {}).items():
        if key.lower() == "user-agent":
            ua = str(value)
            break
    if not ua:
        return "unknown"
    return ua[:60]


def _filter_openai_headers(headers: dict[str, str]) -> dict[str, str]:
    """The codex-kind analogue of proxy.filter_response_headers — restricts
    an OpenAI backend response's headers to openai_observation.py's own
    allowlist before classify() ever sees them, same contract as the
    Anthropic side."""
    lower = {k.lower(): v for k, v in headers.items()}
    return {k: lower[k] for k in openai_observation.ALLOWED_HEADERS if k in lower}

# A Profile is warned about an approaching threshold once per crossing, not
# once per request — this in-memory set is cleared for a Profile the moment
# it leaves ELIGIBLE (rotated/exhausted) or comes back from a reset, so the
# next approach gets its own warning instead of staying silent forever.
_QUOTA_RESET_SOURCE_STATES = (ProfileState.COOLDOWN, ProfileState.EXHAUSTED, ProfileState.DRAINING)
APPROACHING_THRESHOLD_BAND = 5.0  # percentage points below switch_threshold that counts as "approaching"

# Status codes plausibly meaning "this specific model isn't usable with this
# key" for an API-kind Profile — 400 (invalid_request_error, e.g. "model:
# X not found"), 403 (permission_error, key not scoped for this model —
# see observation.py's classify()), 404 (not_found_error). Never touches
# OAuth Profiles or any other status: this is specifically the
# default_model fallback (see Gateway._maybe_retry_with_default_model).
_MODEL_FALLBACK_STATUS_CODES = (400, 403, 404)
# An error body is a few hundred bytes; the cap only stops a misbehaving
# upstream streaming megabytes into memory before the answer goes back.
_MAX_ERROR_BODY_PEEK = 64 * 1024
# Wording that marks a 400 as "the input is too big", not "unknown model".
# Anthropic says "prompt is too long"; local servers (MLX, llama.cpp, vLLM)
# say "exceeds max context window" / "maximum context length".
_CONTEXT_OVERFLOW_MARKERS = (b"too long", b"context window", b"context length",
                             b"maximum context", b"exceeds max", b"exceeds the context")
# Wording that marks a 400 as "no such model". The word "model" alone is not
# enough: "model: field required" or "max_tokens too large for this model"
# are malformed requests, and remembering them would move later requests
# off a model the endpoint serves fine.
_MODEL_REFUSAL_MARKERS = (b"not found", b"unknown model", b"invalid model", b"does not exist",
                          b"not supported", b"no such model", b"unsupported model",
                          b"not available", b"model_not_found")


def _peek_error_body(resp: "UpstreamResponse") -> tuple[bytes, "UpstreamResponse"]:
    """Reads an error response's body and hands back an equivalent response
    that will still yield those same bytes, so the caller can inspect it and
    still forward it unchanged."""
    raw = bytearray()
    chunks = iter(resp.body_chunks)
    for chunk in chunks:
        raw.extend(chunk)
        if len(raw) >= _MAX_ERROR_BODY_PEEK:
            break
    data = bytes(raw)
    # Past the cap the rest is still forwarded, just not inspected.
    rest = itertools.chain([data] if data else [], chunks)
    return data, replace(resp, body_chunks=rest)


def _is_model_refusal(status: int, error_body: bytes) -> bool:
    """Whether this error means "this endpoint does not serve that model"."""
    text = error_body.lower()
    if any(marker in text for marker in _CONTEXT_OVERFLOW_MARKERS):
        return False
    if status in (403, 404):
        # 404 "no such model", 403 "this key may not use that model". Neither
        # ever means the input was too big.
        return True
    # A 400 is also every malformed-request error; only one that names the
    # model AND says it is missing is about the model.
    return b"model" in text and any(marker in text for marker in _MODEL_REFUSAL_MARKERS)


def _force_model_body(profile: "Profile", body: bytes, *, parsed: Optional[dict] = None) -> Optional[bytes]:
    """An api Profile with force_model sends that model on every request,
    whatever the client asked for. None when nothing is forced, or the body
    has no model to replace (token counting, other side calls)."""
    if profile.kind != "api" or not getattr(profile, "force_model", None):
        return None
    requested = request_model(body, parsed=parsed)
    if requested is None or requested == profile.force_model:
        return None
    return rewrite_model(body, profile.force_model, parsed=parsed)


def _restorable_usage_fields(persisted: Optional[dict], now: datetime) -> dict:
    """Turns one profile's entry from runtime_state.load() into
    ProfileRuntime kwargs — only the usage-number fields, never state.
    A window whose resets_at has already passed isn't restored at all
    (showing a stale percentage past its own reset would be actively
    wrong); everything else defensively no-ops on missing/malformed data
    rather than raising — this must never break daemon startup."""
    if not persisted:
        return {}

    def _parse(iso: object) -> Optional[datetime]:
        if not isinstance(iso, str):
            return None
        try:
            parsed = datetime.fromisoformat(iso)
        except ValueError:
            return None
        # A naive timestamp compared with the aware `now` raises TypeError,
        # and this runs at startup. Everything we write is UTC.
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)

    fields: dict = {}
    resets_at = _parse(persisted.get("resets_at"))
    if resets_at is not None and resets_at > now and isinstance(persisted.get("last_usage_percent"), (int, float)):
        fields["last_usage_percent"] = persisted["last_usage_percent"]
        fields["resets_at"] = resets_at
    resets_at_7d = _parse(persisted.get("resets_at_7d"))
    if resets_at_7d is not None and resets_at_7d > now and isinstance(persisted.get("last_usage_percent_7d"), (int, float)):
        fields["last_usage_percent_7d"] = persisted["last_usage_percent_7d"]
        fields["resets_at_7d"] = resets_at_7d
    # Per-model windows, same rule: one past its own reset is dropped.
    windows = []
    for row in persisted.get("model_usage") or ():
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) \
                or isinstance(row.get("percent"), bool) or not isinstance(row.get("percent"), (int, float)):
            continue
        window_reset = _parse(row.get("resets_at"))
        if window_reset is not None and window_reset <= now:
            continue
        windows.append(ModelWindow(name=row["name"], percent=float(row["percent"]),
                                   resets_at=window_reset, active=row.get("active") is True))
    if windows:
        fields["model_usage"] = tuple(windows)
    # Available manual usage-reset grants (`cedar_ember.grants`), dropping any
    # whose validity window has already ended.
    resets = []
    for row in persisted.get("limit_resets") or ():
        if not isinstance(row, dict):
            continue
        left = row.get("resets_left")
        if isinstance(left, bool) or not isinstance(left, int) or left <= 0:
            continue
        ends_at = _parse(row.get("ends_at"))
        if ends_at is not None and ends_at <= now:
            continue
        total = row.get("resets_total")
        total = total if (isinstance(total, int) and not isinstance(total, bool) and total >= 0) else None
        clears = tuple(c.strip() for c in (row.get("clears") or ()) if isinstance(c, str) and c.strip())
        raw_kind = row.get("kind")
        kind = raw_kind.strip() if isinstance(raw_kind, str) and raw_kind.strip() else None
        raw_reason = row.get("unavailable_reason")
        reason = raw_reason.strip() if isinstance(raw_reason, str) and raw_reason.strip() else None
        resets.append(LimitResetGrant(
            id=row.get("id", "").strip() if isinstance(row.get("id"), str) else "",
            label=row.get("label", "").strip() if isinstance(row.get("label"), str) else "",
            kind=kind,
            resets_left=left,
            resets_total=total,
            clears=clears,
            starts_at=_parse(row.get("starts_at")),
            ends_at=ends_at,
            paused=row.get("paused") is True,
            usable_now=row.get("usable_now") is True,
            use_requires_limit=row.get("use_requires_limit") is not False,
            gives_back_weekly=row.get("gives_back_weekly") is True,
            unavailable_reason=reason,
        ))
    if resets:
        fields["limit_resets"] = tuple(resets)
    # Prepaid credits (issue #6). No expiry rule: unlike a usage window, a
    # balance does not refill on a clock, so the last known figure stays the
    # best answer until the backend reports a new one. Restoring it matters —
    # without it a restart shows "credits: unknown" on an account the pool may
    # be about to spend money from.
    if isinstance(persisted.get("credits_has"), bool):
        fields["credits_has"] = persisted["credits_has"]
    balance = persisted.get("credits_balance")
    if isinstance(balance, (int, float)) and not isinstance(balance, bool):
        fields["credits_balance"] = float(balance)
    return fields



def _replace_runtime(rt: ProfileRuntime, **changes) -> ProfileRuntime:
    from dataclasses import replace
    return replace(rt, **changes)


def _eco_mode_of(stats) -> Optional[str]:
    """Which tier produced a saving — a number without its tier cannot be
    compared across a settings change."""
    return getattr(stats, "tier", None)


def _eco_compact(body: bytes, tier: str, *, parsed: Optional[dict] = None,
                 parsed_out: Optional[list] = None) -> tuple[bytes, "eco.CompactionStats"]:
    """Compact tool output before the request leaves the daemon.

    Fails open at every step (invariant 5): a body that will not parse, a
    filter that raises, or a result that will not re-serialise all return the
    ORIGINAL bytes. ECO must never be the reason a request fails.

    Called once per handle(), not per rotation attempt: a failover re-sends
    from the original body, and compacting an already-compacted body is how
    markers stack up.
    """
    if tier == "off" or not body:
        return body, eco.CompactionStats()
    if parsed is None:
        try:
            parsed = json.loads(body)
        except (ValueError, TypeError):
            return body, eco.CompactionStats()
    try:
        new_body, stats = eco.compact_request(parsed, tier)
    except Exception:
        return body, eco.CompactionStats()
    if not stats.touched:
        return body, stats
    object.__setattr__(stats, "tier", tier)
    try:
        # Compact separators and real UTF-8: the defaults inflate non-ASCII to
        # \uXXXX escapes and add a byte per key/element, which made the body
        # grow for any conversation with diacritics or emoji.
        encoded = json.dumps(new_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        return body, eco.CompactionStats()
    if len(encoded) >= len(body):
        # Invariant 3 at the WIRE level, not just per tool result: if the
        # re-serialised body is not smaller, send the original and claim
        # nothing. A reported saving must be a real one.
        return body, eco.CompactionStats()
    if parsed_out is not None and isinstance(new_body, dict):
        parsed_out[:] = [new_body]
    return encoded, stats


def _speech_apply(body: bytes, stats: "eco.CompactionStats", level: str, *,
                  parsed: Optional[dict] = None,
                  parsed_out: Optional[list] = None) -> tuple[bytes, "eco.CompactionStats"]:
    """Primitive speech: add its instruction to an agent turn's system prompt.

    Fails open exactly like ECO — a body that will not parse or re-serialise
    goes out untouched. The level rides on the stats object, like ECO's tier,
    so the usage row records which replies were written under it."""
    if level == "off" or not body:
        return body, stats
    try:
        obj = parsed if parsed is not None else json.loads(body)
        new_body, added = speech.apply(obj, level)
        if not added:
            return body, stats
        encoded = json.dumps(new_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError):
        return body, stats
    # CompactionStats() is a shared-looking default; never tag that instance.
    if not stats.touched:
        stats = eco.CompactionStats()
    object.__setattr__(stats, "speech", level)
    if parsed_out is not None and isinstance(new_body, dict):
        parsed_out[:] = [new_body]
    return encoded, stats


def _drop_empty_text_blocks(body: bytes, *, parsed: Optional[dict] = None,
                            parsed_out: Optional[list] = None) -> bytes:
    """Remove empty text blocks from a request before it is forwarded.

    Anthropic rejects a request carrying one outright — `400 messages: text
    content blocks must be non-empty` — and a client re-sends its whole
    conversation every turn, so ONE empty block recorded in a session's
    history breaks every later request in that session, on every account.
    That is not a hypothetical: the Codex bridge used to emit one whenever a
    reply went straight to a tool call, and the sessions it wrote could not be
    continued afterwards even though nothing was wrong with the account.

    Fixing the producer cannot repair a transcript already on disk, so the
    request path drops them here. A message left with no content at all is
    dropped with them — it can only have been an empty block on its own,
    never a tool_use or tool_result, so nothing that must stay paired is
    touched. Fails open like every other rewrite: a body that will not parse
    goes out exactly as it came in.
    """
    if not body:
        return body
    if parsed is None:
        try:
            parsed = json.loads(body)
        except (ValueError, TypeError):
            return body
    if not isinstance(parsed, dict):
        return body

    def keep(block) -> bool:
        return not (isinstance(block, dict) and block.get("type") == "text"
                    and not (block.get("text") or "").strip())

    changed = False
    new_messages = None
    messages = parsed.get("messages")
    if isinstance(messages, list):
        kept_messages = []
        for message in messages:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                kept = [b for b in content if keep(b)]
                if len(kept) != len(content):
                    changed = True
                    if not kept:
                        continue  # the whole message was one empty block
                    message = {**message, "content": kept}
            kept_messages.append(message)
        if changed:
            new_messages = kept_messages

    # The system prompt is rejected the same way, and is rebuilt every turn by
    # ECO and primitive speech, so it can pick one up too.
    new_system = None
    system = parsed.get("system")
    if isinstance(system, list):
        kept_system = [b for b in system if keep(b)]
        if len(kept_system) != len(system):
            changed = True
            new_system = kept_system

    if not changed:
        return body
    updated = dict(parsed)
    if new_messages is not None:
        updated["messages"] = new_messages
    if new_system is not None:
        updated["system"] = new_system
    try:
        encoded = json.dumps(updated, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError):
        return body
    if parsed_out is not None:
        parsed_out[:] = [updated]
    return encoded


def _codex_5h_percent(headers: dict) -> Optional[float]:
    """The primary (5h) window percentage a Codex response reported."""
    value = {k.lower(): v for k, v in (headers or {}).items()}.get("x-codex-primary-used-percent")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _speech_level_of(stats) -> Optional[str]:
    return getattr(stats, "speech", None)


def _parsed_request(body: bytes) -> Optional[dict]:
    """The inbound Anthropic request body as a dict, or None when there is
    nothing usable. A conversation body can be megabytes, so callers share
    ONE parse rather than each doing their own."""
    if not body:
        return None
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _requested_model(parsed: Optional[dict]) -> Optional[str]:
    """The model the CLIENT asked for. A codex-kind Profile answers with the
    OpenAI model that actually ran (gpt-6-astra), which on its own cannot be
    told apart from a request that asked for Opus — so this is the only
    record of what the mapping started from."""
    model = (parsed or {}).get("model")
    return model if isinstance(model, str) else None


def _client_wants_streaming(parsed: Optional[dict]) -> bool:
    """Whether the inbound Anthropic request asked for an SSE response.

    Follows the Anthropic API: streaming only when `stream` is true. A body
    WITHOUT the field is a non-streaming call — that is how the Anthropic SDK
    sends `messages.create()` when streaming is not requested, and it is
    exactly how Claude Code's auto-mode safety classifier calls. Treating an
    absent field as streaming sent that classifier an SSE body it could not
    parse, and every Edit/Bash in auto mode on a Codex account failed with
    "claude-sonnet-5 is temporarily unavailable". Only an unparsable body is
    still treated as streaming, so a malformed request never buffers a whole
    response in memory."""
    if not parsed:
        return True
    return parsed.get("stream") is True


def _restorable_state_fields(persisted: Optional[dict], now: datetime) -> dict:
    """State worth carrying across a restart, so the Dashboard looks the same
    the moment the daemon comes back rather than claiming every Profile is
    healthy until something proves otherwise.

    Only states that are still true survive:

      * AUTH_INVALID persists. A rejected credential does not repair itself by
        restarting, and it clears the moment the credential is actually
        replaced (see _sync_snapshot's credential_refreshed branch).
      * COOLDOWN persists only while its own deadline is still in the future.
      * Everything else is re-derived. ELIGIBLE/DRAINING follow from the usage
        numbers that are restored alongside, EXHAUSTED from a token budget
        that is recomputed anyway, and DISABLED from configuration.

    Never raises: a malformed or missing entry means "nothing to restore",
    exactly like a first run."""
    if not persisted:
        return {}
    fields: dict = {}
    for label_key in ("window_label", "window_label_7d"):
        value = persisted.get(label_key)
        if isinstance(value, str) and value:
            fields[label_key] = value

    state = persisted.get("state")
    if state == ProfileState.AUTH_INVALID.value:
        fields["state"] = ProfileState.AUTH_INVALID
    elif state == ProfileState.COOLDOWN.value:
        raw = persisted.get("cooldown_until")
        try:
            deadline = datetime.fromisoformat(raw) if isinstance(raw, str) else None
        except ValueError:
            deadline = None
        if deadline is not None and deadline > now:
            fields["state"] = ProfileState.COOLDOWN
            fields["cooldown_until"] = deadline
    return fields


@dataclass
class BranchPin:
    """Which account one conversation branch is bound to, and when it was last
    used (for TTL/LRU eviction). agent_id/parent_agent_id are carried for the
    Dashboard's session tree only — routing keys on the map key, not these."""

    profile_id: str
    last_touch: float  # time.monotonic()
    created_at: float
    agent_id: str
    parent_agent_id: Optional[str] = None


def _blocked_models_for(profile: Profile, model_usage, settings, now: datetime) -> frozenset:
    """Which Claude models this codex Profile cannot serve right now.

    OpenAI reports availability keyed by the GPT model id (`gpt-6-astra`),
    while routing is asked about a CLAUDE id. Resolving one to the other needs
    the parity list and the model catalogue — file I/O — so it happens here,
    where both are already in hand, and router.py gets a plain set.

    Only the models the pool actually advertises are resolved: the in-force
    parity rows ARE the set Claude Code's picker offers for a codex-served
    session, so they are the ids that can arrive. A model outside that set
    falls through as unblocked, which is the safe direction — the provider's
    own error is better than idling an account on a guess.

    Returns an empty set for anything that is not a codex Profile, and for a
    codex Profile whose backend reported nothing."""
    if profile.kind != "codex" or not model_usage:
        return frozenset()
    unavailable = set()
    for window in model_usage:
        if window.percent < 100:
            continue
        # A bucket past its own available_at is stale, not blocking — the same
        # rule model_spent() applies to Anthropic's windows.
        resets_at = getattr(window, "resets_at", None)
        if resets_at is not None and now >= resets_at:
            continue
        unavailable.add(window.name.strip().lower())
    if not unavailable:
        return frozenset()

    from .model_catalogue import base_id
    from . import openai_models

    blocked = set()
    try:
        rows = openai_models.normalize_parity(getattr(settings, "model_parity", None))
    except Exception:
        return frozenset()   # a broken parity list must not block every model
    for row in rows:
        claude_model = row.get("claude_model")
        if not isinstance(claude_model, str) or not claude_model:
            continue
        try:
            target = openai_models.map_model(
                claude_model,
                override_model=profile.codex_model,
                override_reasoning_effort=profile.codex_reasoning_effort,
                parity=rows)
        except Exception:
            continue
        if target.model and target.model.strip().lower() in unavailable:
            blocked.add(base_id(claude_model).lower())
    return frozenset(blocked)


@dataclass(frozen=True)
class RequestGuard:
    """The per-request capacity guard's verdict for ONE request (docs/adr
    0009): the pure `fit` router.py filters on, plus what the gateway needs
    to explain it — each codex Profile's resolved window for this request's
    model. None (see _request_guard) means the body is under the byte floor
    and nothing was sized."""
    fit: RequestFit
    windows: dict  # profile_id -> gpt_windows.WindowInfo, codex Profiles only


def _request_guard(body: bytes, parsed: Optional[dict], pool: Pool) -> Optional[RequestGuard]:
    """Which codex Profiles cannot hold this conversation.

    Stage 1 is free: a body under gpt_windows.CERTAINLY_FITS_BYTES cannot
    exceed any codex budget, so the common case parses nothing and returns
    None — which is also the answer for a pool with no codex Profile, and
    for anything that is not a /v1/messages turn (the caller's check).
    Stage 2 reuses the shared parse when the caller already has one, and
    parses otherwise; an unparsable body is sized from its bytes alone,
    which only ever over-estimates and so only ever excludes codex.

    Never raises, and never puts an oauth/api Profile in the set: Claude Code
    sizes those windows itself. Any failure here degrades to "not sized" —
    today's behaviour — rather than blocking Anthropic traffic."""
    if len(body) < gpt_windows.CERTAINLY_FITS_BYTES:
        return None
    codex = [p for p in pool.profiles if p.kind == "codex" and p.enabled]
    if not codex:
        return None
    try:
        if parsed is None:
            parsed = _parsed_request(body)
        estimate = gpt_windows.estimate_input_tokens(body, parsed)
        requested = _requested_model(parsed)
        try:
            rows = openai_models.normalize_parity(getattr(pool.settings, "model_parity", None))
        except Exception:
            rows = None
        windows: dict = {}
        over = set()
        for profile in codex:
            try:
                target = openai_models.map_model(
                    requested, override_model=profile.codex_model,
                    override_reasoning_effort=profile.codex_reasoning_effort, parity=rows)
                model = target.model
            except Exception:
                model = profile.codex_model  # unknown → assumed at the floor
            info = gpt_windows.window_for(model, getattr(profile, "auth_mode", None),
                                          getattr(profile, "base_url", None))
            windows[profile.id] = info
            if estimate > info.budget:
                over.add(profile.id)
        return RequestGuard(fit=RequestFit(estimated_tokens=estimate, over_capacity=frozenset(over)),
                            windows=windows)
    except Exception:
        return None


# The top-level "model" field at the very start of the body, which is where
# the Anthropic SDK (and so Claude Code) serialises it. Anchored at the start
# so a nested "model" key (metadata, a tool input) can never be taken for it;
# anything else falls back to the request's one shared parse.
_MODEL_PREFIX = re.compile(rb'^\s*\{\s*"model"\s*:\s*"([^"\\]{1,200})"')


def _requested_model_cheaply(body: bytes, parsed: Optional[dict]) -> Optional[str]:
    """The model this request asks for, at the least cost available: the
    shared parse when one was already made, else a peek at the first 4 KB.
    None when neither tells; Gateway.handle then reads it from the shared
    parse, which the rest of the request reuses, so the body is still parsed
    at most once. Model lanes only ask for it while some account's readback
    has a model spent, so an unconstrained pool pays nothing."""
    if parsed is not None:
        return _requested_model(parsed)
    if not body:
        return None
    match = _MODEL_PREFIX.match(body[:4096])
    if match:
        try:
            return match.group(1).decode("utf-8")
        except UnicodeDecodeError:
            pass
    return None


def _codex_targets(pool: Pool, requested_model: str) -> dict:
    """profile_id -> the GPT model this request resolves to on each enabled
    codex Profile (its parity row, its own override, or the default target).
    Availability is judged against THIS, not against the model family: two
    versions of one family can map to different GPT targets, and an unlisted
    model can still land on a blocked default. Outside the gateway lock — it
    can read the model catalogue."""
    codex = [p for p in pool.profiles if p.kind == "codex" and p.enabled]
    if not codex:
        return {}
    try:
        rows = openai_models.normalize_parity(getattr(pool.settings, "model_parity", None))
    except Exception:
        rows = None
    targets = {}
    for profile in codex:
        try:
            target = openai_models.map_model(
                requested_model, override_model=profile.codex_model,
                override_reasoning_effort=profile.codex_reasoning_effort, parity=rows)
        except Exception:
            continue
        if isinstance(target.model, str) and target.model.strip():
            targets[profile.id] = target.model.strip().lower()
    return targets


def _gpt_target_unavailable(rt: ProfileRuntime, target: str, now: datetime) -> bool:
    """Whether this codex Profile's readback says `target` is unavailable
    right now. A window past its own available_at is stale, not blocking."""
    for window in rt.model_usage:
        name = getattr(window, "name", None)
        if not isinstance(name, str) or name.strip().lower() != target:
            continue
        resets_at = getattr(window, "resets_at", None)
        return window.percent >= 100 and (resets_at is None or now < resets_at)
    return False


def _no_room(runtimes, bucket: Optional[str], codex_targets: dict, now: datetime) -> frozenset:
    """The accounts whose usage readback says this request's model is spent
    there: an oauth model window for its family past the weekly threshold, or
    the GPT target it resolves to on a codex Profile reported unavailable. A
    bridge-side substitute model does not count as room — the readback is the
    source of truth, and with nowhere else to go the request is served anyway."""
    out = set()
    for rt in runtimes:
        if rt.kind == "codex":
            target = codex_targets.get(rt.profile_id)
            if target and _gpt_target_unavailable(rt, target, now):
                out.add(rt.profile_id)
        elif bucket and model_spent(rt, bucket, now):
            out.add(rt.profile_id)
    return frozenset(out)


def _constraining_families(runtimes, now: datetime) -> frozenset:
    """Model families (lower-cased bucket names) that some enabled account's
    readback has spent. While a family is in here its requests route in their
    own lane; when nothing is, every request routes exactly as it always did
    and no body is read for its model."""
    out = set()
    for rt in runtimes:
        if rt.state == ProfileState.DISABLED:
            continue
        if rt.kind == "codex":
            for base in rt.blocked_models:
                bucket = openai_models.model_bucket_name(base)
                if bucket:
                    out.add(bucket.lower())
            continue
        for window in rt.model_usage:
            name = getattr(window, "name", None)
            if isinstance(name, str) and name.strip() and model_spent(rt, name, now):
                out.add(name.strip().lower())
    return frozenset(out)


def _lane_label(lane: str) -> str:
    """"fable" -> "Fable", the way the provider titles the bucket."""
    return lane[:1].upper() + lane[1:]


@dataclass(frozen=True)
class _Route:
    """Where ONE request routed from, for the pointer it may move afterwards.
    `lane` is its model lane (a lower-cased family), None for the general
    lane; `start_id` the pointer it started from; `is_turn` whether it is a
    real POST /v1/messages, the only kind that may set a lane's affinity."""
    lane: Optional[str] = None
    start_id: Optional[str] = None
    is_turn: bool = False


def _may_spend_credits(p: Profile, settings) -> bool:
    """Whether this Profile is allowed to keep serving on prepaid credits.
    Codex-only: no other backend reports a credit balance, and mirroring the
    setting onto an oauth or api Profile would let a future change read a
    permission that can never legitimately apply to it."""
    return bool(p.kind == "codex" and getattr(settings, "codex_spend_credits", False))


MESSAGE_ALL_EXHAUSTED = "Claude Unlimited — all profiles are out of capacity."

def _out_of_capacity(rt, now: Optional[datetime] = None) -> bool:
    """Whether this Profile has no capacity left, as opposed to being
    unusable for some other reason.

    EXHAUSTED and DRAINING say so outright. A COOLDOWN does not: it covers
    both a provider rate-limit and a provider that could not be reached at
    all, and "we could not connect" must never be reported to the user as
    "you are out of quota". The account's own usage is what tells them apart —
    a cooldown on an account sitting at its switch threshold (in either the
    five-hour or the weekly window) is its quota running out; a cooldown at 3%
    is the network.
    """
    if rt.state in (ProfileState.EXHAUSTED, ProfileState.DRAINING):
        return True
    return (rt.state == ProfileState.COOLDOWN
            and usage_limited(rt, now if now is not None else datetime.now(timezone.utc)))


def _failure_summary(exc: BaseException) -> str:
    """A network failure for the Activity log and the client: the error TYPE and
    how many attempts were made — never the error's message, which can carry
    URLs or request details."""
    attempts = getattr(exc, "upstream_attempts", 1)
    return f"{type(exc).__name__} after {attempts} attempt{'s' if attempts != 1 else ''}"


def _approaching_usage(rt, now: datetime):
    """The running usage window closest to its own threshold, if near it."""
    windows = []
    if primary_spent(rt, now, rt.switch_threshold - APPROACHING_THRESHOLD_BAND):
        windows.append((rt.window_label or "5h", rt.last_usage_percent, rt.switch_threshold))
    if weekly_spent(rt, now, rt.weekly_switch_threshold - APPROACHING_THRESHOLD_BAND):
        windows.append((rt.window_label_7d or "weekly", rt.last_usage_percent_7d, rt.weekly_switch_threshold))
    return min(windows, key=lambda w: w[2] - w[1]) if windows else None


def _return_time(rt, now: datetime) -> Optional[datetime]:
    """When this out-of-capacity Profile can serve again: the latest of the
    deadlines that actually hold it — a cooldown's end, and the reset of each
    usage window that is spent. A healthy window's reset holds nothing, so it
    is not waited for. With no spent window to point at (a hold whose numbers
    are gone), its own earliest deadline stands in. None = unknown."""
    holding = []
    if rt.state == ProfileState.COOLDOWN and rt.cooldown_until is not None:
        holding.append(rt.cooldown_until)
    if rt.resets_at is not None and primary_spent(rt, now):
        holding.append(rt.resets_at)
    if rt.resets_at_7d is not None and weekly_spent(rt, now):
        holding.append(rt.resets_at_7d)
    if holding:
        return max(holding)
    own = [d for d in (rt.resets_at, rt.cooldown_until) if d is not None]
    return min(own) if own else None


def _capacity_exhaustion(snapshot, pool) -> tuple[bool, Optional[datetime]]:
    """(every usable Profile is out of capacity, when the first one returns).

    "Usable" means enabled: a Profile the user switched off is not part of the
    pool's capacity, so a pool of one enabled account that hits its limit is
    exhausted even with three disabled ones beside it.
    """
    now = datetime.now(timezone.utc)
    enabled = {p.id for p in pool.profiles if p.enabled}
    runtimes = [rt for rt in snapshot.profiles if rt.profile_id in enabled]
    if not runtimes or not all(_out_of_capacity(rt, now) for rt in runtimes):
        return False, None
    deadlines = [d for d in (_return_time(rt, now) for rt in runtimes) if d is not None]
    return True, min(deadlines) if deadlines else None


def _exhaustion_message(resets_at: Optional[datetime]) -> str:
    if resets_at is None:
        return MESSAGE_ALL_EXHAUSTED
    return f"{MESSAGE_ALL_EXHAUSTED} The first one resets at {resets_at.astimezone():%H:%M}."


@dataclass(frozen=True)
class GatewayResult:
    status: int
    headers: dict
    body_chunks: Optional[Iterator[bytes]]
    profile_id: Optional[str]
    error: Optional[str] = None
    # The sentence to show the user, when the gateway knows something more
    # specific than the error code's stock wording (e.g. when capacity comes
    # back). None means "use the stock message for `error`".
    error_detail: Optional[str] = None


class Gateway:
    """Holds the live Rotation state for the running daemon process. One
    instance per daemon.

    _USED_NOW_GRACE_SECONDS: how long a Profile keeps showing as "Used now"
    on the Dashboard after its last request finished — see in_flight_ids()'s
    docstring for why this exists at all (a quick call can complete faster
    than the Dashboard polls). Deliberately session-length, not
    request-length: the intent is "this Profile is what an active session
    is currently using," not "a request literally completed within the
    last few seconds" — a real gap between individual API calls in an
    ongoing conversation (thinking time, a long tool call, someone reading
    a response) is normal and must not flicker the indicator off. It
    clears sooner than this if a real rotation switch moves the shared
    pointer away from this Profile first — see handle()'s
    `self._last_active.pop(previous_profile_id, None)`.

    Rotation STATE itself (ELIGIBLE/DRAINING/EXHAUSTED/COOLDOWN/AUTH_INVALID)
    is intentionally NOT persisted across a restart — see router.py's module
    docstring: no claimed per-session affinity, request-boundary global Pool
    state only, and every enabled Profile genuinely deserves a fresh try
    after a restart, same as it always has. What IS persisted (via
    runtime_state.py) is just the last-observed usage numbers and which
    Profile was current — display-only data the Dashboard would otherwise
    show as a blank "not yet observed" wall after every restart/update/
    service bounce, even though the real quota window hasn't actually
    reset. A number whose reset time has already passed by load time is
    dropped, not restored — see _sync_snapshot()."""

    _USED_NOW_GRACE_SECONDS = 900.0  # 15 minutes — see the class docstring
    # Upper bound on how long a single in-flight request can keep a Profile
    # "Used now". A request can legitimately be in flight for a long time: each
    # upstream attempt may wait the full 15-minute socket timeout, up to three
    # attempts are made on the same account, and a provider Retry-After of up
    # to 15 minutes is waited out between them (upstream.send_with_retry) —
    # three 900s attempts plus two 900s waits is 75 minutes, before any
    # response body even starts to stream. Anything still marked in-flight past
    # this is a leaked/hung slot (a client that walked away, an upstream that
    # never closed), so stop counting it rather than pinning the indicator —
    # and the idle check — on forever. It must stay above that worst case, or a
    # busy account would be declared idle mid-request.
    _IN_FLIGHT_MAX_SECONDS = 5400.0  # 90 minutes
    _REFRESH_CHECK_COOLDOWN_SECONDS = 60.0
    # Recovery attempts on a Profile that is ALREADY needs-re-auth get their
    # own, much longer interval.
    #
    # They used to share the 60s one, which meant a stuck account asked the
    # token endpoint to refresh a dead credential 1,440 times a day. That is
    # what earned the 429s, and it fed itself: rate limited -> still
    # AUTH_INVALID -> ask again in 60s. A preventive refresh (token genuinely
    # near expiry) stays responsive; a recovery poll does not need to be, and
    # ten minutes still self-heals long before anyone notices.
    _REAUTH_RECOVERY_COOLDOWN_SECONDS = 600.0
    # A 429 from the OAuth token endpoint means back off hard. Retrying a
    # rate-limited endpoint every 60s only re-triggers the same limiter and
    # never lets it clear.
    _RATE_LIMIT_BACKOFF_SECONDS = 900.0
    # Each further consecutive rate-limited refresh doubles the wait, up to
    # this ceiling. A flat interval never lets a persistently rate-limited
    # endpoint recover: it just keeps arriving at the same rate forever.
    _RATE_LIMIT_BACKOFF_CEILING_SECONDS = 6 * 60 * 60.0
    # After this many consecutive rate-limited refreshes, say so once — the
    # endpoint has been refusing for hours and a re-authentication is probably
    # needed. It does NOT stop trying.
    #
    # It used to. That was a deadlock: the streak is only cleared by a
    # SUCCESSFUL refresh, and the give-up check returned before ever attempting
    # one, so nothing could clear it and no retry ever happened. The only exits
    # were a manual re-auth or a daemon restart — which meant a daemon left
    # running, exactly as intended, was the case that could never recover. An
    # account sat given-up for seven hours and then expired.
    #
    # The escalating backoff is the real protection: at the ceiling this is at
    # most four attempts a day, which is not noise against anyone's limiter.
    _RATE_LIMITED_REFRESHES_BEFORE_WARNING = 6

    def __init__(self, transport: Callable = real_send):
        self._lock = threading.Lock()
        self._runtime: dict[str, ProfileRuntime] = {}
        self._current_profile_id: Optional[str] = None
        self._transport = transport
        self._warned_approaching: set[str] = set()
        # True once "everything is out of capacity" has been announced, so the
        # next thousand rejected requests do not each write an Activity line
        # and fire a notification. Cleared the moment any Profile can serve
        # again (see _note_capacity_back).
        self._exhaustion_announced = False
        # Profile ids with a request genuinely in flight right now — a
        # request is only ever added here once it's actually being served
        # (transport call started) and removed once that Profile's response
        # is fully drained or the client disconnects (see
        # _wrap_with_in_flight_clear). Backs the Dashboard's "Used now"
        # indicator; unlike current_profile_id (one shared rotation
        # pointer), more than one Profile can legitimately be in here at
        # once — e.g. two concurrent `claude-unlimited code --profile`
        # terminals pinned to different Profiles.
        self._in_flight: set[str] = set()
        # Per-branch account pins: {(lineage_session_id, agent_id): BranchPin}.
        # A "branch" is one conversation thread — a session's main agent, or
        # one of its subagents (project_attribution.branch_key). Pinning keeps
        # a branch on the account that already holds its prompt cache, while
        # DIFFERENT branches of the same session can sit on different accounts
        # (that's the point: several subscriptions serving one session at once,
        # each with a warm cache). Lives here rather than in router.py because
        # it is mutable cross-request state with a clock and a lock — exactly
        # what that module's purity contract excludes.
        self._branch_pins: dict[tuple, BranchPin] = {}
        self._branch_move_notified_at: dict[str, float] = {}
        # Epoch seconds of each Profile's last usage reading, from any source
        # (real traffic or usage_probe) — so a background check can skip an
        # account real traffic already refreshed.
        self._usage_observed_at: dict[str, float] = {}
        # Monotonic time each Profile's current in-flight streak began. A
        # request that never drains — a client that abandons the stream, or an
        # upstream connection that hangs open — would otherwise leave its
        # Profile in _in_flight forever, pinning "Used now" and wedging the
        # idle check (both symptoms actually observed: a Profile stuck "Used
        # now" 20+ minutes after its last request, long past the grace window).
        # in_flight_ids() ignores an entry older than _IN_FLIGHT_MAX_SECONDS so
        # such a slot self-heals; no legitimate single request runs that long.
        # "Take over" — held until another Take Over or until the Profile
        # stops being ELIGIBLE (see _manual_choice). It covers every model
        # except Fable; "Take over Fable" moves the Fable lane instead.
        self._manual_profile_id: Optional[str] = None
        # One credential-check worker at a time (see _schedule_credential_checks).
        self._credential_check_running = False
        self._in_flight_since: dict[str, float] = {}
        # (profile_id, model family) pairs whose spent model has already been
        # noted in Activity for a request served there ANYWAY — a pin that is
        # honoured (--profile, forced-in-subagents) or a pool with
        # nowhere else to go. A pinned session retries on every turn; one line
        # per account per spent model is information, one per request is a
        # flood. Forgotten the moment that model is no longer spent there, so
        # the next week gets its own line.
        self._model_limit_noted: set = set()
        # Model lanes: {lower-cased family: profile_id}. While some account's
        # readback has a family spent, that family's requests keep their own
        # sticky pointer here, so Fable can sit on the account with Fable
        # room while everything else stays on _current_profile_id. In memory
        # only: after a restart a lane is seeded again from the readback.
        self._lane_profile_ids: dict[str, str] = {}
        # Lanes that have actually served a turn since they were seeded. A
        # lane is seeded for every spent family at once (so the first request
        # after a split cannot strand Fable's cache); only the ones in use are
        # worth showing on the Dashboard.
        self._lane_served: set = set()
        # GPT ids the capacity guard has already said it is ASSUMING a window
        # for (not in gpt_windows' table). One Activity line per id per
        # daemon run; the preview shows the assumption for as long as it holds.
        self._window_assumed_noted: set = set()
        # When the guard last answered "prompt is too long" for a given
        # session/pin key -> monotonic time. Claude Code compacts and retries
        # on that answer, so one Activity line per key per interval is the
        # information; one per request would be the flood the exhaustion
        # announcement above already avoids.
        self._capacity_noted_at: dict = {}
        # Profiles that took a 429 their ACCOUNT-level windows cannot explain,
        # so a per-model limit is the likely cause and the usage endpoint is
        # worth re-reading now instead of at the next 5-10 minute tick.
        # profile_id -> monotonic time the re-read was asked for; the entry
        # stays after draining so the cap below can see it.
        # Models an api Profile's endpoint answered "not found" for, and the
        # default_model that worked instead. Without this every request to a
        # single-model endpoint (a local model server, a one-deployment
        # gateway) pays the same 404 and retry again — the answer is already
        # known after the first one. profile_id -> set of rejected model names.
        self._models_rejected_by: dict[tuple, set] = {}
        self._usage_recheck_requested: dict[str, float] = {}
        self._usage_recheck_pending: set = set()
        # Set when a re-read should not wait for the next probe tick; the
        # daemon's probe loop waits on it instead of sleeping blind.
        self.usage_recheck_wakeup = threading.Event()
        # Last time (monotonic) each Profile's in-flight request finished.
        # Without this, "Used now" is only ever true for the literal
        # duration of one request/response cycle — for a quick non-streaming
        # call that can be well under the Dashboard's 1s poll interval, so
        # the indicator would flicker on and off between ticks and often
        # never be observed at all. Holding it visible for
        # _USED_NOW_GRACE_SECONDS (a session-length window, not a request-
        # length one — see the class docstring) after the last completion
        # makes it represent "this is the Profile the current session is
        # using" rather than "a request happened to be running a moment
        # ago."
        self._last_active: dict[str, float] = {}
        # Per-Profile throttle for _maybe_check_oauth_credential — maps
        # profile id to the monotonic time before which another refresh
        # attempt must not be made. That method does a real secret_store
        # fetch and, when due, a real network call to Anthropic's token
        # endpoint, so it must not run on every single _sync_snapshot call
        # (every Dashboard poll tick, ~1/s); a 429 response pushes this
        # deadline out much further than a normal attempt does (see
        # _RATE_LIMIT_BACKOFF_SECONDS). See that method's own docstring for
        # what it's actually for.
        self._refresh_check_not_before: dict[str, float] = {}
        # Consecutive rate-limited refreshes per Profile, driving the
        # escalating backoff and the give-up threshold above.
        self._refresh_rate_limited_streak: dict[str, int] = {}
        # Guards the check-then-act on the two dicts above, and marks which
        # Profiles have a refresh in flight. Its own lock, not self._lock:
        # _maybe_refresh_credential runs OUTSIDE self._lock (the request path)
        # while _maybe_check_oauth_credential runs inside it (the sync path),
        # so self._lock cannot serialise them — and holding self._lock across
        # a network call would stall every request anyway.
        self._refresh_lock = threading.Lock()
        self._refresh_in_progress: set = set()
        persisted = runtime_state.load()
        self._persisted_profiles: dict = persisted["profiles"]
        self._current_profile_id = persisted["current_profile_id"]

    def _sync_snapshot(self, pool: Pool) -> PoolSnapshot:
        """Folds the persisted Pool (source of truth for config: priority,
        threshold, enabled, automatic) into the live runtime state (source of
        truth for observed state: ELIGIBLE/DRAINING/etc), adding new Profiles
        and dropping deleted ones, never losing observed state for a Profile
        that still exists just because its config changed."""

        live_ids = {p.id for p in pool.profiles}
        self._runtime = {pid: rt for pid, rt in self._runtime.items() if pid in live_ids}

        # An API-kind Profile has no session-% concept the way OAuth's
        # switch_threshold does (there's no Anthropic rate-limit header to
        # read), so token_threshold is its analogue: a hard, absolute
        # lifetime-token-count cap instead of a percentage of a window
        # Anthropic reports. Only computed when at least one Profile
        # actually uses it, and as a SQL aggregate: this runs on every
        # routing decision and on every Dashboard poll, and the version that
        # built an object per stored event made both scale with the size of
        # the user's whole history.
        tokens_by_profile = None
        if any(p.kind == "api" and p.token_threshold for p in pool.profiles):
            tokens_by_profile = usage_history.totals_by_profile()

        def _over_token_budget(p: Profile) -> bool:
            if p.kind != "api" or not p.token_threshold or tokens_by_profile is None:
                return False
            return tokens_by_profile.get(p.id, {}).get("tokens", 0) >= p.token_threshold

        for p in pool.profiles:
            if p.id not in self._runtime:
                state = ProfileState.ELIGIBLE if p.enabled else ProfileState.DISABLED
                if state == ProfileState.ELIGIBLE and _over_token_budget(p):
                    # EXHAUSTED, not DRAINING — DRAINING's status_word
                    # ("near threshold") is right for OAuth's soft,
                    # percentage-based crossing but actively wrong for a
                    # hard, user-set token cap that's already been passed;
                    # EXHAUSTED's own state comment already calls it out as
                    # exactly this: "explicit hard quota".
                    state = ProfileState.EXHAUSTED
                    self._notify_token_budget_exhausted(p, tokens_by_profile, pool)
                persisted = self._persisted_profiles.get(p.id)
                now_utc = datetime.now(timezone.utc)
                # Carry any rate-limit refresh backoff across the restart BEFORE
                # anything below can trigger a refresh (the ELIGIBLE preventive
                # check at the end of this branch, or a later recovery poll for
                # an AUTH_INVALID Profile) — otherwise a rate-limited account
                # re-pokes the token endpoint the instant the daemon comes back.
                self._restore_refresh_backoff(p.id, persisted, now_utc)
                restored = {
                    **_restorable_usage_fields(persisted, now=now_utc),
                    **_restorable_state_fields(persisted, now=now_utc),
                }
                # Configuration always wins over a restored state: a Profile
                # disabled while the daemon was down must come back disabled.
                if state == ProfileState.DISABLED:
                    restored.pop("state", None)
                    restored.pop("cooldown_until", None)
                restored_state = restored.pop("state", state)
                restored_rt = ProfileRuntime(
                    profile_id=p.id, priority=p.priority, switch_threshold=p.switch_threshold,
                    weekly_switch_threshold=p.weekly_switch_threshold,
                    check_five_hour_limit=(p.kind != "oauth" or p.check_five_hour_limit),
                    automatic=p.automatic,
                    state=restored_state,
                    credential_seen=p.credential_updated_at,
                    may_spend_credits=_may_spend_credits(p, pool.settings),
                    blocked_models=_blocked_models_for(
                        p, restored.get("model_usage", ()), pool.settings, now_utc),
                    kind=p.kind,
                    **restored,
                )
                if restored_rt.state == ProfileState.ELIGIBLE:
                    # DRAINING is not persisted; it is re-derived from the usage
                    # numbers restored alongside. Without this a restart
                    # reopened every account until its next reading — and one
                    # whose five-hour window had reset in the meantime looked
                    # fine even with its weekly window still full (a window past
                    # its own reset is not restored at all, a running one is).
                    restored_rt = _replace_runtime(restored_rt, state=usage_state(restored_rt, now_utc))
                self._runtime[p.id] = restored_rt
                state = restored_rt.state
                # A Profile this Gateway has just seen for the first time may
                # already be near its real expiry (e.g. right after a restart).
                # The check itself runs in _run_due_credential_checks, OUTSIDE
                # this lock — see that method — so this tick only notes it.

            else:
                rt = self._runtime[p.id]
                thresholds_changed = (rt.switch_threshold != p.switch_threshold
                                      or rt.weekly_switch_threshold != p.weekly_switch_threshold
                                      or rt.check_five_hour_limit != (p.kind != "oauth" or p.check_five_hour_limit))
                rt = _replace_runtime(rt, switch_threshold=p.switch_threshold,
                                      weekly_switch_threshold=p.weekly_switch_threshold,
                                      check_five_hour_limit=(p.kind != "oauth" or p.check_five_hour_limit))
                now_utc = datetime.now(timezone.utc)
                new_state = rt.state
                credential_refreshed = (
                    p.credential_updated_at is not None and p.credential_updated_at != rt.credential_seen
                )
                if credential_refreshed:
                    # A replaced credential is a fresh start: drop any
                    # rate-limit backoff and the given-up state, so a
                    # re-authenticated Profile is retried immediately rather
                    # than waiting out a window earned by the old token.
                    self._refresh_rate_limited_streak.pop(p.id, None)
                    self._refresh_check_not_before.pop(p.id, None)
                if not p.enabled:
                    new_state = ProfileState.DISABLED
                elif rt.state == ProfileState.DISABLED and p.enabled:
                    new_state = ProfileState.ELIGIBLE
                elif rt.state == ProfileState.AUTH_INVALID and credential_refreshed:
                    # A stuck AUTH_INVALID Profile is filtered out of choose()'s
                    # candidates and has no time-based recovery (unlike
                    # COOLDOWN/EXHAUSTED) — without this, re-authenticating an
                    # already-registered Profile (CLI `login`, "Import current
                    # login", or re-pasting a token) would never actually clear
                    # the "needs re-auth" status until a manual disable/enable
                    # toggle or a full daemon restart, even though the real
                    # credential behind it is now valid.
                    new_state = ProfileState.ELIGIBLE
                    self._queue_recovered_usage_read(p.id)
                elif (rt.state == ProfileState.DRAINING and p.kind in ("oauth", "codex")
                        and not usage_limited(rt, now_utc)):
                    # Raising either threshold can reopen an account now, but
                    # only when neither of its running windows still holds it.
                    new_state = ProfileState.ELIGIBLE
                elif (rt.state == ProfileState.EXHAUSTED and p.kind == "api"
                        and p.token_threshold and not _over_token_budget(p)):
                    # Same idea for a token-budget-triggered EXHAUSTED —
                    # raising token_threshold above the current lifetime
                    # usage recovers it immediately.
                    new_state = ProfileState.ELIGIBLE
                # An AUTH_INVALID Profile that self-recovered via its
                # refresh_token is already ELIGIBLE in self._runtime by now:
                # _run_due_credential_checks applied it before this sync, so
                # `rt.state` above carries it. That work used to happen right
                # here, which meant a keychain fork and a token-refresh
                # NETWORK CALL while this lock was held — every Dashboard and
                # widget poll then queued behind it, for 20-45s on a loaded
                # machine, and the widget fell back to its loading state.
                may_spend_credits = _may_spend_credits(p, pool.settings)
                if new_state in (ProfileState.DRAINING, ProfileState.EXHAUSTED) and may_spend_credits and rt.credits_has:
                    # Turning "spend credits" on must take effect now, not at
                    # the next request: an account parked as spent is exactly
                    # the one the user just bought credits for.
                    new_state = ProfileState.ELIGIBLE
                elif (new_state == ProfileState.ELIGIBLE and not may_spend_credits
                        and p.kind in ("oauth", "codex")
                        and (thresholds_changed or p.kind == "codex")
                        and usage_limited(rt, now_utc)):
                    # Lowering either threshold takes effect on this sync.
                    # Codex also rechecks when credit spending is turned off.
                    new_state = ProfileState.DRAINING
                if new_state not in (ProfileState.DISABLED, ProfileState.AUTH_INVALID) and _over_token_budget(p):
                    # No resets_at (there's no time window here) — stays
                    # EXHAUSTED, same as force_active()'s reasoning for
                    # other states, until a real user action clears it:
                    # raising the budget, disabling then re-enabling, or
                    # Take Over. Only notify on the actual crossing, not
                    # every sync while it stays over budget.
                    if new_state != ProfileState.EXHAUSTED:
                        self._notify_token_budget_exhausted(p, tokens_by_profile, pool)
                    new_state = ProfileState.EXHAUSTED
                self._runtime[p.id] = ProfileRuntime(
                    profile_id=p.id, priority=p.priority, switch_threshold=p.switch_threshold,
                    weekly_switch_threshold=p.weekly_switch_threshold,
                    check_five_hour_limit=(p.kind != "oauth" or p.check_five_hour_limit),
                    automatic=p.automatic, state=new_state,
                    last_usage_percent=rt.last_usage_percent, cooldown_until=rt.cooldown_until,
                    resets_at=rt.resets_at,
                    last_usage_percent_7d=rt.last_usage_percent_7d, resets_at_7d=rt.resets_at_7d,
                    window_label=rt.window_label, window_label_7d=rt.window_label_7d,
                    model_usage=rt.model_usage,   # rebuilt every poll tick; dropping it erased every read
                    limit_resets=rt.limit_resets,
                    credential_seen=p.credential_updated_at,
                    # Must be carried over: this reconstruction runs on every
                    # _sync_snapshot call (roughly every Dashboard poll tick, not
                    # only on a real observation). Rebuilding without it resets
                    # the escalating-backoff streak within about a second of it
                    # being incremented, defeating router.py's no-Retry-After
                    # design (see _cooldown_deadline's own docstring) in
                    # practice any time the Dashboard was open. The exact class
                    # of bug the "Background API retry safety" standing rule
                    # exists to catch, found here by inspection rather than by
                    # a second live incident.
                    consecutive_unretryable_failures=rt.consecutive_unretryable_failures,
                    # Same rebuild trap as model_usage above: credits are
                    # observed, not configured, so leaving them out would
                    # blank the balance on the next Dashboard poll.
                    credits_has=rt.credits_has, credits_balance=rt.credits_balance,
                    may_spend_credits=may_spend_credits,
                    # Recomputed rather than carried: it depends on the parity
                    # list and on the clock (a bucket expires), both of which
                    # can change between ticks. Leaving it out of THIS
                    # constructor is the trap that has already dropped
                    # model_usage and the credit balance.
                    blocked_models=_blocked_models_for(
                        p, rt.model_usage, pool.settings, datetime.now(timezone.utc)),
                    # Configuration, re-read every tick like priority and
                    # switch_threshold. Same rebuild trap as everything above:
                    # left out, the Fable reservation and the reset-first
                    # ordering would stop seeing which accounts are Claude
                    # subscriptions.
                    kind=p.kind,
                )
        if self._current_profile_id not in live_ids:
            self._current_profile_id = None
        now_utc = datetime.now(timezone.utc)
        if self._model_limit_noted:
            # A spent-model note is forgotten the moment that model is no
            # longer spent on the account, so the NEXT spent week gets its own
            # line — and a deleted Profile's note goes with it.
            self._model_limit_noted = {
                (pid, family) for pid, family in self._model_limit_noted
                if pid in self._runtime and (
                    model_spent(self._runtime[pid], family, now_utc)
                    or (self._runtime[pid].kind == "codex" and self._runtime[pid].blocked_models))}
        if self._lane_profile_ids:
            # A lane is dropped when its account is gone or turned off, or
            # once its family is no longer spent anywhere AND it sits on the
            # general pointer's account — the lanes have converged. A lane on
            # another account outlives the constraint on purpose: after the
            # Fable week resets, Fable stays where its cache is warm until
            # that account stops serving it.
            enabled = {p.id for p in pool.profiles if p.enabled}
            constraining = _constraining_families(self._runtime.values(), now_utc)
            for lane, pid in list(self._lane_profile_ids.items()):
                if pid not in enabled or (lane not in constraining and pid == self._current_profile_id):
                    del self._lane_profile_ids[lane]
                    self._lane_served.discard(lane)
        # A pin naming a Profile that has been deleted (or turned off) is dead
        # weight that would otherwise be re-checked on every request until its
        # TTL; drop it here, where the persisted Pool is already in hand, so
        # those branches simply get re-assigned on their next request.
        if self._branch_pins:
            usable = {p.id for p in pool.profiles if p.enabled}
            for key in [k for k, pin in self._branch_pins.items() if pin.profile_id not in usable]:
                del self._branch_pins[key]
        return PoolSnapshot(profiles=list(self._runtime.values()), current_profile_id=self._current_profile_id)

    @staticmethod
    def _notify_token_budget_exhausted(p: Profile, tokens_by_profile: Optional[dict], pool: Pool) -> None:
        """Fires exactly once per crossing (caller only calls this the
        moment new_state is about to become EXHAUSTED, not on every sync
        while it stays there) — same "needs_attention" category
        AUTH_INVALID already uses, since both mean "this Profile needs a
        real user action before it'll be picked again"."""
        used = tokens_by_profile.get(p.id, {}).get("tokens", 0) if tokens_by_profile else 0
        activity.record("error", f"{p.name} hit its token budget",
                         meta=f"{used}/{p.token_threshold} tokens — excluded from rotation")
        notifications.notify_if_enabled(
            "needs_attention", "Claude Unlimited",
            f"{p.name} hit its token budget ({used}/{p.token_threshold}) — excluded from rotation.", pool.settings)

    def handle(self, method: str, path: str, headers: dict, body: bytes,
               forced_profile_id: Optional[str] = None,
               distribute: bool = False,
               parsed_request: Optional[dict] = None,
               _parsed_attempted: bool = False) -> GatewayResult:
        """forced_profile_id (see session_tokens.py) pins this ONE request
        to exactly that Profile — set by a `claude-unlimited code --profile`
        terminal session, and scoped to it alone: unlike force_active()
        ("Take over", a Dashboard-wide sticky override), this never touches
        self._current_profile_id or fires a "Rotated" notification, since
        other concurrent sessions' own rotation must stay exactly as it
        was. A forced request that can't be served returns a clear error
        instead of silently trying a different Profile — silently
        substituting a different account is exactly what pinning is for
        avoiding."""
        now = datetime.now(timezone.utc)
        attempted: set[str] = set()
        previous_profile_id = self._current_profile_id
        is_subagent = project_attribution.is_subagent(headers)
        # Which conversation branch is this? None for anything that isn't
        # identifiable Claude Code traffic, which then routes exactly as before.
        # Identifying it JSON-parses the whole body (a conversation can be
        # megabytes), so it is only done when a per-branch mode can apply at
        # all. Checked against a fresh read outside the lock; a setting toggled
        # between here and the decision simply applies from the next request.
        app_pinned = self._app_pinned(headers)
        pool_now = load_pool()
        branch_modes = app_pinned or self._branch_modes_apply(pool_now, distribute, is_subagent)
        # ONE parse of the body per request, shared across branch detection,
        # capacity guard, model lanes, ECO/speech/empty-block checks, model
        # inspection, and upstream request building (or Codex translation).
        # The daemon usually hands in its own parse of a /v1/messages body.
        # _parsed_request() is called ONLY for branch/guard routing (which
        # tests instrument directly); everything else lazily parses through
        # _ensure_pipeline_parsed() at most once when no routing parse ran.
        parsed_ready = (parsed_request is not None) or _parsed_attempted

        def _ensure_routing_parsed() -> Optional[dict]:
            nonlocal parsed_request, parsed_ready
            if not parsed_ready:
                parsed_request = _parsed_request(body)
                parsed_ready = True
            return parsed_request

        def _ensure_pipeline_parsed() -> Optional[dict]:
            nonlocal parsed_request, parsed_ready
            if not parsed_ready:
                if body:
                    try:
                        obj = json.loads(body)
                        parsed_request = obj if isinstance(obj, dict) else None
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        parsed_request = None
                parsed_ready = True
            return parsed_request

        if branch_modes:
            _ensure_routing_parsed()
        branch = project_attribution.branch_key(headers, body, parsed_request) if branch_modes else None
        # The capacity guard (docs/adr/0009), once per request and only for a
        # real turn: the same bytes go out on every rotation attempt, and the
        # estimate is computed on the pre-ECO body, which is the larger one
        # (conservative). Almost always None — see _request_guard.
        is_turn = method == "POST" and path.rstrip("/").endswith("/v1/messages")
        if is_turn and len(body) >= gpt_windows.CERTAINLY_FITS_BYTES and any(
                p.kind == "codex" and p.enabled for p in pool_now.profiles):
            _ensure_routing_parsed()
        guard = _request_guard(body, parsed_request, pool_now) if is_turn else None
        fit = guard.fit if guard is not None else None
        if guard is not None:
            self._note_assumed_windows(pool_now, guard)
        # Model lanes: the requested model matters only while some account's
        # readback has a model spent, or a lane still holds affinity (or the
        # body was parsed anyway). Read outside the lock: a full parse of a
        # large conversation must not stall routing.
        requested_model: Optional[str] = None
        codex_targets: dict = {}
        if parsed_request is not None or self._model_lanes_may_apply(now):
            requested_model = _requested_model_cheaply(body, parsed_request)
            if requested_model is None and body and not parsed_ready:
                # The peek missed: take the model from the request's one
                # shared parse, which the pipeline below reuses.
                requested_model = _requested_model(_ensure_pipeline_parsed())
            if requested_model:
                codex_targets = _codex_targets(pool_now, requested_model)
        bucket = openai_models.model_bucket_name(requested_model)
        route = _Route(is_turn=is_turn)
        branch_moves: list[tuple[str, str, str]] = []
        # One diagnostics Trace per request (see upstream.Trace): its locally
        # generated id is on every Activity line about this request, across
        # same-account retries and account failover.
        trace = Trace(request_id=secrets.token_hex(4))
        # What this request last failed with, after all the retries an account
        # got, so that when no other Profile can take it the answer is that
        # failure — not a misleading "no eligible Profile". At most one of the
        # two is set, whichever came last:
        #   last_network_failure — (profile name, the error), a transport failure;
        #   held — a transient HTTP answer (429 rate limit, 500/502/503/504/529)
        #          kept aside with its small body so the connection could be
        #          closed while another account is tried; relayed if none can.
        last_network_failure: Optional[tuple] = None
        held: Optional[dict] = None
        # Why the request is leaving an account, until the next account is
        # chosen and the move can be logged with it.
        fallback_note: Optional[dict] = None
        parent_agent_id = project_attribution.parent_agent_id_from_headers(headers)
        # Pins are only CREATED for real message traffic — token counting and
        # other ancillary calls never populate the prompt cache, so pinning on
        # them would just burn map slots. Lookups still apply to every path so
        # a branch's side calls ride its existing pin.
        may_create_pin = method == "POST" and path.rstrip("/").endswith("/v1/messages")

        # ECO compacts the body ONCE for this request; every rotation attempt
        # then sends the same compacted bytes. Default tier is "off", in which
        # case this is a no-op returning the original object.
        eco_body: Optional[bytes] = None
        eco_parsed: Optional[dict] = None
        eco_stats = eco.CompactionStats()

        for _ in range(MAX_ROTATION_ATTEMPTS):
            # An earlier attempt may have spent minutes in upstream retries;
            # routing (and any cooldown recorded below) uses the time it is now.
            now = datetime.now(timezone.utc)
            # The Profile a pinned request is held to: the pin itself, or —
            # for a subagent — the "Forced in subagents" Profile.
            held_to = forced_profile_id
            with self._lock:
                pool = load_pool()
                snapshot = self._sync_snapshot(pool)
                pre_recovery_states = {rt.profile_id: rt.state for rt in snapshot.profiles}
                snapshot = recover_expired_cooldowns(snapshot, now)
                self._runtime = {rt.profile_id: rt for rt in snapshot.profiles}
                snapshot = self._maybe_return_to_preferred(pool, snapshot)
                route_fit, lane = fit, None
                if requested_model is not None:
                    route_fit, lane = self._model_facts(snapshot, now, fit, bucket, codex_targets, branch)
                start_id = self._current_profile_id
                if lane is not None:
                    start_id = self._lane_profile_ids.get(lane) or self._current_profile_id
                    # The lane routes from its own pointer; the general
                    # pointer is not this request's to move.
                    snapshot = PoolSnapshot(profiles=snapshot.profiles, current_profile_id=start_id)
                route = _Route(lane=lane, start_id=start_id, is_turn=is_turn)
                route_branch = branch + (lane,) if (branch is not None and lane is not None) else branch
                if forced_profile_id is not None:
                    # An explicit --profile pin outranks everything: it must
                    # never be silently substituted, not even by a branch pin.
                    # One deliberate exception: a subagent goes to the Profile
                    # marked "Forced in subagents", when there is one. That flag
                    # is the more specific choice — "orchestrate on this
                    # account, run the workers on that one" — and it is taken
                    # just as strictly as the pin: if that Profile cannot
                    # serve, the subagent fails; it is never rerouted. A
                    # DISABLED holder counts as no holder: subagents then
                    # follow the pin, as they do when nothing is flagged.
                    subagent_target = self._forced_subagent_profile(pool) if is_subagent else None
                    if subagent_target is not None:
                        held_to = subagent_target.id
                    decision = self._forced_decision(pool, held_to, now, route_fit)
                else:
                    decision = self._branch_decision(
                        pool, snapshot, now, route_branch, is_subagent, parent_agent_id,
                        attempted, distribute, may_create_pin, moves=branch_moves,
                        app_pinned=app_pinned, fit=route_fit, lane=lane)
            branch_routed = decision.reason in _BRANCH_ROUTED_REASONS
            for from_id, to_id, why in branch_moves:
                self._record_branch_move(pool, from_id, to_id, why)
            branch_moves.clear()
            if decision.reason == "model_limit_no_alternative" and decision.profile_id is not None:
                self._note_model_limit_served_anyway(pool, decision.profile_id, route_fit,
                                                     "no other account has room for it — served anyway")

            for rt in snapshot.profiles:
                if pre_recovery_states.get(rt.profile_id) in _QUOTA_RESET_SOURCE_STATES and rt.state == ProfileState.ELIGIBLE:
                    self._warned_approaching.discard(rt.profile_id)
                    name = self._profile_name(pool, rt.profile_id)
                    activity.record("rotation", f"{name} quota reset — eligible again")
                    notifications.notify_if_enabled("quota_reset", "Claude Unlimited",
                                                      f"{name} is available again.", pool.settings)

            if decision.reason == "no_profile_fits_request" and guard is not None:
                # Capacity exists; no account that may take this request can
                # HOLD it. Not a 503 (Claude Code would hold for ten minutes
                # and retry the same body) but the one error it recovers
                # from: an Anthropic-shaped prompt-too-long, on which it
                # compacts and re-sends — to the same pinned account, or to
                # whichever one the smaller conversation then fits.
                return self._prompt_too_long_result(pool, snapshot, guard, headers, branch,
                                                    held_to)

            if decision.profile_id is None or decision.profile_id in attempted:
                if forced_profile_id is not None:
                    activity.record("error", "Pinned Profile unavailable — request rejected",
                                     meta=trace_meta(rid=trace.request_id, model=trace.model,
                                                     elapsed_s=trace.elapsed(), action="final_rejection",
                                                     reason=decision.reason, profile_id=held_to,
                                                     client=_client_label(headers)))
                    return GatewayResult(status=503, headers={}, body_chunks=None, profile_id=None,
                                          error=decision.reason)
                failed = self._failed_request_result(trace, held, last_network_failure)
                if failed is not None:
                    return failed
                if attempted:
                    activity.record("error", "Request rejected — no account left to try",
                                     meta=trace_meta(rid=trace.request_id, model=trace.model,
                                                     elapsed_s=trace.elapsed(), action="final_rejection",
                                                     reason="no_eligible_account_left", tried=len(attempted)))
                exhausted, resets_at = _capacity_exhaustion(snapshot, pool)
                # Said ONCE per outage, not once per request: a client that
                # retries in a loop used to write an Activity line and raise a
                # notification every time, burying the one line that mattered.
                if not self._exhaustion_announced:
                    self._exhaustion_announced = True
                    if exhausted:
                        text = "All Profiles are out of capacity — requests rejected"
                        note = _exhaustion_message(resets_at)
                    else:
                        text = "No eligible Profile available — requests rejected"
                        note = "No eligible Profile is available — requests are being rejected."
                    activity.record("error", text,
                                     meta=f"last active was {previous_profile_id}, "
                                          f"client={_client_label(headers)}")
                    notifications.notify_if_enabled("needs_attention", "Claude Unlimited", note,
                                                      pool.settings)
                error_headers = {}
                if exhausted and resets_at is not None:
                    # Seconds until the earliest window reopens, so a client
                    # that honours Retry-After waits for real capacity instead
                    # of hammering a daemon that has none.
                    wait = int((resets_at - datetime.now(timezone.utc)).total_seconds())
                    if wait > 0:
                        error_headers["retry-after"] = str(wait)
                return GatewayResult(status=503, headers=error_headers, body_chunks=None, profile_id=None,
                                      error=("all_profiles_exhausted" if exhausted else "no_eligible_profile"),
                                      error_detail=_exhaustion_message(resets_at) if exhausted else None)

            profile = pool.get(decision.profile_id)
            attempted.add(profile.id)
            if fallback_note is not None:
                activity.record("rotation", f"Request moved {fallback_note['from_profile']} → {profile.name}",
                                 meta=trace_meta(rid=trace.request_id, model=trace.model, elapsed_s=trace.elapsed(),
                                                 action="fallback", to_profile=profile.name,
                                                 to_profile_id=profile.id, **fallback_note))
                fallback_note = None
            if self._exhaustion_announced:
                # Capacity is back. Said once, and it re-arms the outage
                # announcement for next time.
                self._exhaustion_announced = False
                activity.record("rotation", f"Capacity is back — {profile.name} is serving again")

            # GET /v1/models is what Claude Code builds its `/model` picker
            # from. A connector whose real backend isn't Anthropic-shaped
            # answers it locally (see connectors.models_listing); everything
            # else falls through and relays upstream exactly as before, so
            # a Claude Profile keeps serving Anthropic's own live list.
            if method == "GET" and path.startswith("/v1/models"):
                listing = connectors.models_listing(profile.kind, pool.settings.model_parity)
                if listing is not None:
                    return self._models_listing_response(profile, path, listing)

            # The credential read gets the same same-account retry the upstream
            # request gets (2s, then 4s): a secret store that hiccups once says
            # nothing about the account, and no request has been sent yet. The
            # waits are outside the gateway lock and change no state; only when
            # every read has failed does the cooldown below apply.
            credential = None
            store_failure: Optional[BaseException] = None
            for read_attempt in range(1, MAX_ATTEMPTS + 1):
                try:
                    credential = secret_store.get_token(profile.id)
                except Exception as exc:
                    store_failure = exc
                    if read_attempt == MAX_ATTEMPTS:
                        break
                    wait = RETRY_BACKOFF_SECONDS[read_attempt - 1]
                    # Class and numeric errno only; the Trace is not on this
                    # profile yet, so the account fields are given explicitly.
                    activity.record(
                        "error",
                        f"{profile.name} — credential store unavailable ({type(exc).__name__}); retrying the "
                        f"same account in {wait:.0f}s (attempt {read_attempt + 1} of {MAX_ATTEMPTS}; "
                        f"account not cooled down)",
                        meta=trace_meta(rid=trace.request_id, profile=profile.name[:60], profile_id=profile.id,
                                        elapsed_s=trace.elapsed(), action="retry_same_account",
                                        reason="credential_store_unavailable", account_cooled_down=False,
                                        attempt=read_attempt, max_attempts=MAX_ATTEMPTS, backoff_s=wait,
                                        **failure_fields(exc)))
                    time.sleep(wait)
                    continue
                store_failure = None
                if read_attempt > 1:
                    activity.record(
                        "session",
                        f"{profile.name} — credential store recovered on retry "
                        f"(attempt {read_attempt} of {MAX_ATTEMPTS})",
                        meta=trace_meta(rid=trace.request_id, profile=profile.name[:60], profile_id=profile.id,
                                        elapsed_s=trace.elapsed(), action="recovered_same_account",
                                        reason="credential_store_unavailable", account_cooled_down=False,
                                        attempt=read_attempt, max_attempts=MAX_ATTEMPTS))
                break
            if store_failure is not None:
                exc = store_failure
                # NOT QuotaExhausted, which this used to report. A credential
                # store that will not answer is transient — a locked Keychain,
                # a daemon started before first unlock — and says nothing about
                # this account's quota. QuotaExhausted(resets_at=None) has no
                # deadline, and recover_expired_cooldowns() only recovers an
                # EXHAUSTED Profile that HAS one, so a Keychain locked for ten
                # seconds took a perfectly healthy account out of rotation
                # until the next daemon restart, showing "exhausted" as the
                # reason. ProviderUnavailable cools it down for a bounded
                # time and lets it come back on its own.
                now = datetime.now(timezone.utc)   # the cooldown starts from the time it is now
                with self._lock:
                    self._observe(profile.id, ProviderUnavailable(retry_after_seconds=None), now)
                # Logged by exception class and numeric errno only: the message
                # and anything the secret store printed stay out of the log.
                activity.record("error", f"{profile.name} — credential store unavailable; account cooled down",
                                 meta=trace_meta(rid=trace.request_id, profile=profile.name[:60],
                                                 profile_id=profile.id, elapsed_s=trace.elapsed(),
                                                 action="account_cooldown", reason="credential_store_unavailable",
                                                 account_cooled_down=True,
                                                 attempts=read_attempt, max_attempts=MAX_ATTEMPTS,
                                                 cooldown_s=self._cooldown_seconds(profile.id, now),
                                                 **failure_fields(exc)))
                continue

            # Compact before the kind branch: oauth, api and codex all send the
            # same tool output, so a setting that only reached two of the three
            # would report savings that depend on which account happened to
            # serve you.
            if eco_body is None:
                is_messages = path.rstrip("/").endswith("/v1/messages")
                eco_tier = getattr(pool.settings, "eco_tier", "off")
                speech_level = getattr(pool.settings, "speech_level", "off")
                if body and (is_messages or eco_tier != "off"):
                    _ensure_pipeline_parsed()
                eco_parsed = parsed_request
                updated_holder: list = []
                eco_body, eco_stats = _eco_compact(body, eco_tier, parsed=eco_parsed,
                                                   parsed_out=updated_holder)
                if updated_holder:
                    eco_parsed = updated_holder.pop()
                # Same place and same reason: every account kind gets it.
                if is_messages:
                    eco_body, eco_stats = _speech_apply(eco_body, eco_stats, speech_level,
                                                        parsed=eco_parsed,
                                                        parsed_out=updated_holder)
                    if updated_holder:
                        eco_parsed = updated_holder.pop()
                    # Last, so nothing above can reintroduce one.
                    eco_body = _drop_empty_text_blocks(eco_body, parsed=eco_parsed,
                                                       parsed_out=updated_holder)
                    if updated_holder:
                        eco_parsed = updated_holder.pop()

            if profile.kind == "codex":
                result = self._handle_codex(profile, credential, method, path, headers, eco_body, now,
                                             forced_profile_id, previous_profile_id, pool,
                                             branch_routed=branch_routed, eco_stats=eco_stats,
                                             reason=decision.reason, route=route,
                                             parsed_request=eco_parsed)
                if result is not None:
                    return result
                continue  # this attempt failed in a rotate-away way — try the next eligible Profile

            if profile.kind == "oauth":
                credential = self._maybe_refresh_credential(profile, credential)

            # The Claude side of a parity row's reasoning effort: gated to what
            # the requested model actually accepts (None otherwise), so a bad
            # row can never 400 a real request. Only oauth/api /v1/messages
            # bodies are touched, inside build_upstream_request.
            # This endpoint already refused the requested model once: send the
            # Profile's default straight away rather than paying the same 404
            # and retry on every request.
            if body and not parsed_ready:
                _ensure_pipeline_parsed()
                if eco_parsed is None and eco_body is body:
                    eco_parsed = parsed_request
            attempt_body = eco_body
            attempt_parsed = eco_parsed
            forced = _force_model_body(profile, attempt_body, parsed=attempt_parsed)
            if forced is not None:
                attempt_body = forced
                if attempt_parsed is not None:
                    attempt_parsed = {**attempt_parsed, "model": profile.force_model}
            known_bad = self._default_model_body(profile, attempt_body, parsed=attempt_parsed)
            if known_bad is not None:
                attempt_body = known_bad
                if attempt_parsed is not None:
                    attempt_parsed = {**attempt_parsed, "model": profile.default_model}
            requested_model = request_model(attempt_body, parsed=attempt_parsed)
            trace.start_account(profile.id, profile.name, requested_model)
            claude_effort = openai_models.claude_effort_for(requested_model, pool.settings.model_parity)
            try:
                upstream_req = build_upstream_request(profile, credential, method, path, headers, attempt_body,
                                                      claude_effort=claude_effort, parsed=attempt_parsed)
            except ValueError as err:
                # A structurally invalid inbound request (e.g. over the body
                # size cap) — no Profile can serve this; retrying the next
                # one would just repeat the same ValueError until the loop
                # gives up with a misleading "no eligible profile" error.
                # Fail the request itself, immediately. Logged by exception
                # class and size only, never the error's text or the body.
                activity.record("error", f"{profile.name} — request rejected before sending",
                                 meta=trace.meta(action="final_rejection", reason="bad_request",
                                                 error=type(err).__name__, body_bytes=len(attempt_body or body)))
                return GatewayResult(status=400, headers={}, body_chunks=None, profile_id=None,
                                      error="bad_request")

            # "in flight" from here until either this attempt is abandoned
            # (cleared explicitly below, at every exit that doesn't hand a
            # body back to the caller) or the response body this Profile
            # served is fully drained/closed (cleared by the generator
            # wrapper further down) — backs the Dashboard's "Used now"
            # indicator, which can legitimately be true for MORE than one
            # Profile at once (concurrent `claude-unlimited code --profile`
            # sessions each pinned to a different one).
            with self._lock:
                self._in_flight.add(profile.id)
                self._in_flight_since.setdefault(profile.id, time.monotonic())

            try:
                with tracing(trace):
                    resp: UpstreamResponse = self._transport(upstream_req)
            except (OSError, http.client.HTTPException) as exc:
                # http.client.HTTPException is NOT an OSError, so catching
                # only OSError missed a whole real class of transport failure:
                # BadStatusLine and IncompleteRead from a proxy or middlebox
                # returning a malformed response. Those escaped handle()
                # entirely — the client got a dropped connection with no HTTP
                # status, and the Profile's in-flight slot leaked, which pins
                # "Used now" on forever and wedges the idle check the updater
                # waits for.
                #
                # Real network failure reaching this Profile's upstream
                # (timeout, DNS, connection refused, TLS) — not a quota
                # problem. Same handling as a 503/529 ProviderUnavailable
                # response: brief cooldown, try the next eligible Profile.
                # Previously unhandled here, this could crash the request
                # thread with no HTTP response at all (daemon.py's proxy
                # handler has no guard around Gateway.handle() either).
                # One lock for both: _observe read-modify-writes self._runtime,
                # so doing it unlocked let a concurrent request's completed
                # observation be overwritten by this thread's stale snapshot —
                # silently reviving a Profile another thread had just learned
                # was out of quota.
                #
                # The transport has already retried this Profile (see
                # upstream.send_with_retry) — that is why the cooldown starts
                # only now, and from the CURRENT time: the attempts may have
                # taken minutes, and a cooldown counted from when the request
                # began could already be over.
                now = datetime.now(timezone.utc)
                with self._lock:
                    self._mark_profile_idle(profile.id)
                    self._observe(profile.id, ProviderUnavailable(retry_after_seconds=None), now)
                failure = (profile.name, exc)
                gave_up = dict(account_cooled_down=True, cooldown_s=self._cooldown_seconds(profile.id, now),
                               attempts=getattr(exc, "upstream_attempts", None) or trace.attempts or None,
                               max_attempts=MAX_ATTEMPTS if trace.attempts else None,
                               give_up=trace.give_up, **failure_fields(exc))
                if forced_profile_id is not None:
                    # No other Profile to fall back to when pinned — fail
                    # the request clearly instead of a pointless immediate
                    # retry of the same unreachable upstream.
                    activity.record("error", f"{profile.name} — could not reach upstream",
                                     meta=trace.meta(action="pinned_no_fallback", **gave_up))
                    return self._network_failure_result(*failure, pinned=True)
                last_network_failure, held = failure, None
                fallback_note = dict(from_profile=profile.name, from_profile_id=profile.id,
                                     reason="unreachable_after_retries", **failure_fields(exc))
                activity.record("error", f"{profile.name} — could not reach upstream",
                                 meta=trace.meta(action="cooldown_and_fallback", **gave_up))
                continue
            except BaseException:
                # Anything else is a bug, and should surface as one — but not
                # while silently leaking this Profile's in-flight slot, which
                # nothing else would ever clear.
                with self._lock:
                    self._mark_profile_idle(profile.id)
                raise

            now = datetime.now(timezone.utc)   # the attempt(s) above may have taken minutes
            observation = classify(resp.status, filter_response_headers(resp.headers), now)
            if resp.status in (500, 502, 504) and isinstance(observation, Unknown):
                # classify() has no class for these. By here the transport has
                # already retried them, so treat them as it treats 503/529: the
                # provider is unavailable, cool the account down, and let the
                # request move on (without a state change choose() would simply
                # pick this account again).
                observation = ProviderUnavailable(retry_after_seconds=retry_after_seconds(resp.headers))

            if (profile.kind == "api" and profile.default_model
                    and isinstance(observation, Unknown) and observation.status_code in _MODEL_FALLBACK_STATUS_CODES):
                # Read the (small) error body to tell "model not found" from
                # everything else a 400 can mean. A "prompt is too long" 400
                # used to be taken for a model refusal: it retried with the
                # default model, logged "<model> unavailable", and remembered
                # the model as refused — which, with a forced model, would move
                # every later request off it for good after one large prompt.
                try:
                    error_body, resp = _peek_error_body(resp)
                except (OSError, http.client.HTTPException):
                    # The connection dropped while the error body was read —
                    # the same failure as one before the headers: release
                    # the slot, cool the Profile down, rotate (or fail, when
                    # pinned) exactly as the network-error branch above does.
                    resp.connection.close()
                    now = datetime.now(timezone.utc)
                    with self._lock:
                        self._mark_profile_idle(profile.id)
                        self._observe(profile.id, ProviderUnavailable(retry_after_seconds=None), now)
                    if forced_profile_id is not None:
                        activity.record("error", f"{profile.name} — could not reach upstream",
                                         meta="pinned profile, not rotating")
                        return GatewayResult(status=503, headers={}, body_chunks=None, profile_id=None,
                                              error="upstream_unreachable")
                    activity.record("error", f"{profile.name} — could not reach upstream",
                                     meta="network error, rotating to next eligible profile")
                    continue
                if _is_model_refusal(observation.status_code, error_body):
                    self._remember_rejected_model(profile, request_model(attempt_body, parsed=attempt_parsed))
                    retried = self._maybe_retry_with_default_model(
                        profile, credential, method, path, headers, attempt_body, now,
                        parity=pool.settings.model_parity, parsed=attempt_parsed)
                    if retried is not None:
                        resp.connection.close()  # the first attempt's response is being discarded
                        resp, observation = retried

            if resp.status == 403 and isinstance(observation, Unknown):
                # An unrecovered HTTP 403 (e.g. an ended/suspended subscription
                # or revoked permission) must not leave the account ELIGIBLE and
                # trap traffic on it while healthy accounts exist. Cool it down
                # with escalating backoff (never AUTH_INVALID: refreshing a valid
                # OAuth token on an ended subscription succeeds and would
                # oscillate it back to ELIGIBLE) and fail over to the next
                # eligible account, still relaying this exact 403 if none can
                # take it.
                observation = ProviderUnavailable(retry_after_seconds=retry_after_seconds(resp.headers))

            old_rt = self._runtime.get(profile.id)
            old_state = old_rt.state if old_rt is not None else None
            with self._lock:
                self._observe(profile.id, observation, now)
            self._maybe_request_usage_recheck(profile.id, observation)
            new_rt = self._runtime.get(profile.id)
            self._persist()

            if isinstance(observation, AuthInvalid) and old_state != ProfileState.AUTH_INVALID:
                activity.record("error", f"{profile.name} needs re-authentication", meta="credential rejected")
                notifications.notify_if_enabled("needs_attention", "Claude Unlimited",
                                                  f"{profile.name} needs re-authentication.", pool.settings)

            if isinstance(observation, UsageSnapshot) and new_rt is not None and new_rt.state == ProfileState.ELIGIBLE:
                approaching = _approaching_usage(new_rt, datetime.now(timezone.utc))
                near_threshold = approaching is not None
                if near_threshold and profile.id not in self._warned_approaching:
                    self._warned_approaching.add(profile.id)
                    notifications.notify_if_enabled(
                        "approaching_threshold", "Claude Unlimited",
                        f"{profile.name} is approaching its {approaching[0]} switch threshold "
                        f"({approaching[1]:.0f}% / {approaching[2]:.0f}%).", pool.settings)
                elif not near_threshold:
                    self._warned_approaching.discard(profile.id)

            relay_logged = False   # set once this attempt's failed answer has its own line
            if isinstance(observation, QuotaExhausted):
                # The quota reason, on the same trace as any retries before it.
                quota = dict(reason="quota_exhausted", window=observation.window, status=resp.status,
                             provider_request_id=provider_request_id(resp.headers),
                             resets_at=observation.resets_at.isoformat() if observation.resets_at else None,
                             account_state=new_rt.state.value if new_rt is not None else None,
                             attempts=trace.attempts or None)
                if forced_profile_id is not None:
                    # No other Profile to fall back to when pinned — relay
                    # Anthropic's real quota-exhausted response as-is
                    # instead of rotating away from the one Profile the
                    # user explicitly chose for this terminal.
                    activity.record("rotation", f"{profile.name} hit its quota",
                                     meta=trace.meta(action="pinned_no_fallback", **quota))
                    relay_logged = True
                else:
                    # Headers/status only have arrived so far — no body
                    # byte has reached the caller yet. Safe to retry on the
                    # next profile.
                    with self._lock:
                        self._mark_profile_idle(profile.id)
                    resp.connection.close()
                    fallback_note = dict(from_profile=profile.name, from_profile_id=profile.id, **quota)
                    activity.record("rotation", f"{profile.name} hit its quota",
                                     meta=trace.meta(action="switch_account", **quota))
                    continue

            if isinstance(observation, (ShortRateLimit, ProviderUnavailable)):
                # A transient HTTP answer that is still here means the transport
                # has retried it (429 that is only a rate limit, 500, 502, 503,
                # 504, 529) and the account is now cooled down by _observe.
                answer = dict(status=resp.status, provider_request_id=provider_request_id(resp.headers),
                              account_cooled_down=True, cooldown_s=self._cooldown_seconds(profile.id, now),
                              attempts=trace.attempts or None, max_attempts=MAX_ATTEMPTS if trace.attempts else None,
                              give_up=trace.give_up)
                if forced_profile_id is not None:
                    activity.record("error", f"{profile.name} — HTTP {resp.status}; pinned profile, relaying the provider's answer",
                                     meta=trace.meta(action="pinned_no_fallback", **answer))
                    relay_logged = True
                else:
                    activity.record("error", f"{profile.name} — HTTP {resp.status} after {trace.attempts or 1} "
                                              f"attempt{'s' if (trace.attempts or 1) != 1 else ''}; account cooled down",
                                     meta=trace.meta(action="cooldown_and_fallback", **answer))
                    # Another account gets the request. This answer is kept
                    # aside (its body is an error message: bounded, never a
                    # stream) so this connection is closed now, not held open
                    # while the next account is tried, and so it can still be
                    # relayed if no other account can take the request.
                    try:
                        error_body, peeked = _peek_error_body(resp)
                    except (OSError, http.client.HTTPException) as peek_exc:
                        resp.connection.close()
                        with self._lock:
                            self._mark_profile_idle(profile.id)
                        last_network_failure, held = (profile.name, peek_exc), None
                        fallback_note = dict(from_profile=profile.name, from_profile_id=profile.id,
                                             reason="error_body_unreadable", status=resp.status,
                                             **failure_fields(peek_exc))
                        continue
                    if len(error_body) < _MAX_ERROR_BODY_PEEK:
                        resp.connection.close()
                        with self._lock:
                            self._mark_profile_idle(profile.id)
                        held = dict(profile_id=profile.id, profile_name=profile.name, status=resp.status,
                                    headers=resp.headers, body=error_body,
                                    provider_request_id=provider_request_id(resp.headers))
                        last_network_failure = None
                        fallback_note = dict(from_profile=profile.name, from_profile_id=profile.id,
                                             reason=("permission_denied" if resp.status == 403
                                                     else "transient_http_after_retries"),
                                             status=resp.status,
                                             provider_request_id=held["provider_request_id"])
                        continue
                    resp = peeked   # too large to set aside: relay it as it is, below
                    relay_logged = True

            if forced_profile_id is None and not branch_routed and resp.status < 400:
                # A pinned session's requests must never move the shared
                # rotation pointer or fire a "Rotated" notification — other
                # concurrent terminals may be relying on normal rotation at
                # the exact same time (see handle()'s docstring). The same
                # holds for a branch-routed request (a subagent on its own
                # account): it speaks for ONE branch, not for the pool.
                self._commit_route(pool, profile, decision.reason, route, previous_profile_id, resp.status)

            if resp.status >= 400 and not relay_logged:
                # An error answer going back to the client with no line of its
                # own yet: a permanent 400/403/404, an auth rejection, any other
                # status. Normal successes stay quiet. Status and ids only —
                # the body is not read to describe it.
                activity.record("error", f"{profile.name} — HTTP {resp.status}; relaying the provider's answer",
                                 meta=trace.meta(action="final_relay",
                                                 reason="auth_rejected" if isinstance(observation, AuthInvalid)
                                                 else "http_error",
                                                 status=resp.status,
                                                 provider_request_id=provider_request_id(resp.headers),
                                                 attempts=trace.attempts or None,
                                                 max_attempts=MAX_ATTEMPTS if trace.attempts else None))

            project_id = None
            try:
                session_id = project_attribution.session_id_from_headers(headers)
                if session_id:
                    project_id = project_attribution.resolve_project(session_id)
                    if project_id:
                        project_usage.record_request(project_id)
            except Exception:
                project_id = None  # best-effort attribution — must never affect a real request

            sent_bytes = len(attempt_body or body)
            body_chunks = self._wrap_with_usage_capture(resp.body_chunks, resp.headers, profile.id, project_id,
                                                         eco_stats=eco_stats,
                                                         sent_bytes=sent_bytes)
            body_chunks = self._wrap_with_in_flight_clear(body_chunks, profile.id)
            return GatewayResult(status=resp.status, headers=resp.headers, body_chunks=body_chunks,
                                  profile_id=profile.id)

        failed = self._failed_request_result(trace, held, last_network_failure)
        if failed is not None:
            return failed
        activity.record("error", "Rotation attempts exhausted without a usable Profile")
        notifications.notify_if_enabled("needs_attention", "Claude Unlimited",
                                          "Rotation attempts exhausted — no usable Profile was found.", pool.settings)
        return GatewayResult(status=503, headers={}, body_chunks=None, profile_id=None,
                              error="rotation_attempts_exhausted")

    def _maybe_check_oauth_credential(self, p: Profile, rt: ProfileRuntime) -> Optional[ProfileState]:
        """Runs at most once every _REFRESH_CHECK_COOLDOWN_SECONDS per
        Profile, called from every _sync_snapshot — i.e. every Dashboard
        poll tick AND the daemon's own periodic background thread (see
        daemon.py), NOT just when a live proxy request happens to route
        to this exact Profile.

        Without this, _maybe_refresh_credential's proactive refresh only
        ever fires from inside handle(), which only runs for a Profile
        choose() actually selected — a Profile that's ELIGIBLE but simply
        idle (not picked this rotation, or nobody sent any request at all
        for a while) can sail past its access token's real expiry with
        zero refresh attempts, then get a genuine 401 the next time it
        IS picked... and a Profile that's already AUTH_INVALID is by
        definition never selected by choose() again, so it could never
        even reach that per-request refresh path to begin with — a stuck
        Profile had no way back except a full manual re-auth, even when
        its refresh_token alone would have worked fine. Sitting on the
        non-current side of rotation for longer than the access token's TTL
        is enough to strand a Profile this way.

        Returns ProfileState.ELIGIBLE if this call just recovered an
        AUTH_INVALID Profile (caller should transition it). Returns None
        for every other outcome — not oauth, not due for a check yet,
        healthy and nowhere near expiry, or a refresh that was attempted
        but failed (a genuinely dead/revoked refresh_token correctly
        stays AUTH_INVALID; this never fakes a recovery)."""
        if p.kind != "oauth" or rt.state == ProfileState.DISABLED:
            return None
        if not self._refresh_attempt_due(p.id):
            # Checked BEFORE the secret_store read, not after. The read forks
            # the `security` CLI on macOS, and this method runs for every
            # oauth Profile on every _sync_snapshot — i.e. every ~1s Dashboard
            # poll — while the gateway lock every request also needs is held.
            # The throttle used to live only inside _try_refresh, so it gated
            # the network call but not the subprocess, which is exactly what
            # this field's own docstring says must not happen.
            return None
        try:
            stored = secret_store.get_token(p.id)
        except Exception:
            return None
        cred = oauth_credential.decode(stored)
        if not cred.refresh_token:
            return None
        was_auth_invalid = rt.state == ProfileState.AUTH_INVALID
        if not was_auth_invalid and not oauth_credential.is_expiring_soon(cred):
            return None  # healthy and not close to expiry — nothing to do yet
        # An AUTH_INVALID Profile's access token already proved itself dead
        # via a real 401 — worth trying the refresh_token unconditionally,
        # regardless of what its stored expires_at claims (that's exactly
        # is_expiring_soon's gate, which only makes sense for the
        # preventive/not-yet-broken case). _try_refresh still owns the
        # shared throttle either way — see its own docstring for why that
        # must never be bypassed.
        try:
            refreshed = self._try_refresh(
                p.id, cred.refresh_token,
                cooldown=self._REAUTH_RECOVERY_COOLDOWN_SECONDS if was_auth_invalid else None)
        except oauth_login.OAuthLoginError as exc:
            if was_auth_invalid:
                activity.record("error", f"{p.name} — automatic recovery attempt failed", meta=str(exc)[:200])
            return None
        if refreshed is None:
            return None  # still within the shared backoff window — not due yet
        try:
            profile_repo.update_credential(
                p.id, refreshed.access_token,
                refresh_token=refreshed.refresh_token or cred.refresh_token,
                expires_at=refreshed.expires_at,
            )
        except Exception:
            return None
        if was_auth_invalid:
            activity.record("rotation", f"{p.name} — token refreshed automatically, back online")
            return ProfileState.ELIGIBLE
        return None

    def _maybe_check_codex_credential(self, p: Profile, rt: ProfileRuntime) -> Optional[ProfileState]:
        """The codex-kind counterpart of _maybe_check_oauth_credential.

        It exists because the oauth version starts `if p.kind != "oauth"`, so
        for a while a codex Profile had NO route out of AUTH_INVALID at all:
        choose() never picks an AUTH_INVALID Profile, the per-request refresh
        in openai_bridge only ever runs for a Profile that WAS picked, and
        AUTH_INVALID is one of the few states restored across a daemon
        restart. One transient 401 stranded an account holding a perfectly
        good refresh_token until someone re-authenticated it by hand — while
        the identical situation on an oauth Profile healed itself. The rule
        this broke is that a behaviour verified on one Profile kind is
        verified on none.

        Deliberately delegates to openai_bridge.refresh_now() rather than
        calling openai_login itself, so this path and the per-request path
        share one backoff clock — see that function's docstring."""
        if p.kind != "codex" or rt.state == ProfileState.DISABLED:
            return None
        if p.auth_mode != "chatgpt_subscription":
            return None  # a raw OpenAI API key has no refresh token to try
        if not openai_bridge.refresh_attempt_due(p.id):
            return None  # before the keychain read, same reasoning as above
        try:
            cred = openai_credential.decode(secret_store.get_token(p.id))
        except Exception:
            return None
        if not cred.refresh_token:
            return None
        was_auth_invalid = rt.state == ProfileState.AUTH_INVALID
        # Same asymmetry as the oauth path: an AUTH_INVALID access token has
        # already proved itself dead via a real 401, so it is worth trying the
        # refresh_token regardless of what its stored expiry claims.
        if not was_auth_invalid and not openai_credential.is_expiring_soon(cred.access_token):
            return None
        try:
            refreshed = openai_bridge.refresh_now(p.id, cred)
        except Exception:
            refreshed = None
        if refreshed is None:
            # Throttled, or a genuinely dead refresh_token. Either way this
            # never fakes a recovery — a revoked grant correctly stays
            # AUTH_INVALID until the person re-authenticates.
            return None
        if was_auth_invalid:
            activity.record("rotation", f"{p.name} — token refreshed automatically, back online")
            return ProfileState.ELIGIBLE
        return None

    def _handle_codex(self, profile: Profile, credential: str, method: str, path: str, headers: dict,
                       body: bytes, now: datetime, forced_profile_id: Optional[str],
                       previous_profile_id: Optional[str], pool: Pool,
                       branch_routed: bool = False,
                       eco_stats: Optional["eco.CompactionStats"] = None,
                       reason: str = "", route: Optional[_Route] = None,
                       parsed_request: Optional[dict] = None) -> Optional["GatewayResult"]:
        """The codex-kind analogue of handle()'s main oauth/api body — kept
        as a separate method rather than inlined in the same branch,
        because openai_bridge.run() owns its own HTTP call and response
        translation entirely (it is not a thin build-request/send pair the
        rest of handle()'s shared plumbing can operate on unmodified the
        way an UpstreamResponse can). Mirrors the surrounding loop's own
        contract: returns a GatewayResult to end the request (success or a
        pinned-Profile failure), or None to mean "this attempt failed in a
        way that should rotate to the next eligible Profile" — the caller
        does the actual `continue`.

        Only /v1/messages is bridged for real; every other path a real
        Claude Code session hits (count_tokens, models list, ...) has no
        faithful OpenAI equivalent to translate to, so those get a
        lightweight local answer instead of being mistranslated."""
        if path != "/v1/messages":
            return self._codex_non_messages_response(profile, path, body)

        with self._lock:
            self._in_flight.add(profile.id)
            self._in_flight_since.setdefault(profile.id, time.monotonic())

        try:
            branch = (project_attribution.branch_key(headers, body, parsed_request)
                      if parsed_request is not None
                      else project_attribution.branch_key(headers, body))
            ctx = openai_bridge.ConversationContext(
                claude_session_id=branch[0] if branch else None,
                agent_id=(branch[1] if branch and branch[1] != project_attribution.MAIN_BRANCH
                          else None),
                parent_agent_id=project_attribution.parent_agent_id_from_headers(headers))
            if openai_bridge.run is _REAL_OPENAI_BRIDGE_RUN:
                result = openai_bridge.run(profile, credential, body,
                                           parity=pool.settings.model_parity,
                                           context=ctx,
                                           parsed_body=parsed_request)
            else:
                result = openai_bridge.run(profile, credential, body,
                                           parity=pool.settings.model_parity,
                                           context=openai_bridge.ConversationContext(
                                               claude_session_id=ctx.claude_session_id,
                                               agent_id=ctx.agent_id,
                                               parent_agent_id=ctx.parent_agent_id))
        except openai_bridge.OpenAIBridgeError as exc:
            with self._lock:  # same atomicity reasoning as the Anthropic path
                self._mark_profile_idle(profile.id)
                self._observe(profile.id, ProviderUnavailable(retry_after_seconds=None), now)
            if forced_profile_id is not None:
                activity.record("error", f"{profile.name} — could not reach OpenAI",
                                 meta=f"pinned profile, not rotating ({exc})")
                return GatewayResult(status=503, headers={}, body_chunks=None, profile_id=None,
                                      error="upstream_unreachable")
            activity.record("error", f"{profile.name} — could not reach OpenAI",
                             meta=f"network error, rotating to next eligible profile ({exc})")
            return None
        except BaseException:
            # Same reasoning as the Anthropic path: an unexpected failure must
            # still surface, but not while leaking this Profile's in-flight
            # slot, which nothing else clears.
            with self._lock:
                self._mark_profile_idle(profile.id)
            raise

        codex_headers = _filter_openai_headers(result.headers)
        observation = openai_observation.classify(result.status, codex_headers, now)
        if result.status == 403 and isinstance(observation, Unknown):
            observation = ProviderUnavailable(retry_after_seconds=retry_after_seconds(result.headers))
        # Credits ride along on both 200s and 429s and never decide a state on
        # their own, so they are recorded before the observation is folded in:
        # the QuotaExhausted branch in router._apply reads credits_has to
        # decide whether this account can still serve (issue #6).
        credits = openai_observation.parse_credits(codex_headers)
        if credits is not None:
            with self._lock:
                self._record_credits(profile.id, credits)

        old_rt = self._runtime.get(profile.id)
        old_state = old_rt.state if old_rt is not None else None
        with self._lock:
            self._observe(profile.id, observation, now)
        self._maybe_request_usage_recheck(profile.id, observation)
        new_rt = self._runtime.get(profile.id)
        self._persist()

        if isinstance(observation, AuthInvalid) and old_state != ProfileState.AUTH_INVALID:
            activity.record("error", f"{profile.name} needs re-authentication", meta="credential rejected")
            notifications.notify_if_enabled("needs_attention", "Claude Unlimited",
                                              f"{profile.name} needs re-authentication.", pool.settings)

        if isinstance(observation, UsageSnapshot) and new_rt is not None and new_rt.state == ProfileState.ELIGIBLE:
            approaching = _approaching_usage(new_rt, datetime.now(timezone.utc))
            near_threshold = approaching is not None
            if near_threshold and profile.id not in self._warned_approaching:
                self._warned_approaching.add(profile.id)
                notifications.notify_if_enabled(
                    "approaching_threshold", "Claude Unlimited",
                    f"{profile.name} is approaching its {approaching[0]} switch threshold "
                    f"({approaching[1]:.0f}% / {approaching[2]:.0f}%).", pool.settings)
            elif not near_threshold:
                self._warned_approaching.discard(profile.id)

        if isinstance(observation, QuotaExhausted):
            if forced_profile_id is not None:
                activity.record("rotation", f"{profile.name} hit its quota",
                                 meta="pinned profile — returning the real response, not rotating")
            else:
                with self._lock:
                    self._mark_profile_idle(profile.id)
                activity.record("rotation", f"{profile.name} hit its quota", meta="rotating to next eligible profile")
                return None

        if result.status == 403 and isinstance(observation, ProviderUnavailable) and forced_profile_id is None:
            with self._lock:
                has_alternative = any(
                    rt.state == ProfileState.ELIGIBLE and rt.automatic and rt.profile_id != profile.id
                    for rt in self._runtime.values()
                )
                if has_alternative:
                    self._mark_profile_idle(profile.id)
            if has_alternative:
                activity.record("error", f"{profile.name} — HTTP 403; account cooled down",
                                 meta="rotating to next eligible profile")
                return None

        # Same rule as the oauth/api path: a pinned OR branch-routed request
        # speaks for one terminal/branch, never for the shared pointer. And an
        # HTTP error must never move the sticky rotation pointer, or a model
        # lane's, onto a failing account.
        if forced_profile_id is None and not branch_routed and result.status < 400:
            self._commit_route(pool, profile, reason, route or _Route(), previous_profile_id, result.status)

        project_id = None
        try:
            session_id = project_attribution.session_id_from_headers(headers)
            if session_id:
                project_id = project_attribution.resolve_project(session_id)
                if project_id:
                    project_usage.record_request(project_id)
        except Exception:
            project_id = None

        # Deliberately NOT result.headers here — those are OpenAI's own raw
        # response headers (Cloudflare ray/cookies, x-codex-* quota
        # telemetry, etc.), already consumed above for rotation/observation
        # purposes but never meant to reach the client: Claude Code expects
        # an Anthropic-shaped response, and leaking a different provider's
        # infrastructure headers through would be a real, visible tell,
        # not just noise. Every codex-kind response is translated SSE
        # (openai_translate.ResponseTranslator's whole job), so this is
        # always the same clean content-type — nothing upstream-specific
        # to preserve.
        # A non-2xx result carries a single plain-JSON error object
        # (openai_bridge.run()'s _error_chunks()), never SSE — only a real
        # 200 is actually the translated event stream.
        content_type = "text/event-stream; charset=utf-8" if result.status < 300 else "application/json"
        client_headers = {"content-type": content_type}
        # One parse of the inbound body, shared by both readers below: what the
        # client asked for (recorded beside the OpenAI model that actually ran)
        # and whether it wants SSE back.
        parsed_body = parsed_request if parsed_request is not None else _parsed_request(body)
        body_chunks = self._wrap_with_usage_capture(result.body_chunks, client_headers, profile.id, project_id,
                                                     requested_model=_requested_model(parsed_body),
                                                     eco_stats=eco_stats, sent_bytes=len(body),
                                                     quota_5h_percent=_codex_5h_percent(result.headers))
        body_chunks = self._wrap_with_in_flight_clear(body_chunks, profile.id)

        # The upstream Responses call is always streamed, but the client
        # decides how it wants the answer back. A client that asked for
        # stream:false cannot parse an SSE body and reads the whole model as
        # unavailable — which is how Claude Code's auto-mode safety
        # classifier (a non-streaming call) ends up blocking tools that need
        # a safety decision.
        if result.status < 300 and not _client_wants_streaming(parsed_body):
            message = openai_translate.assemble_message_from_sse(body_chunks)
            payload = json.dumps(message).encode("utf-8")
            client_headers = {"content-type": "application/json"}
            # A stream that began 200 and then failed still has to be reported
            # as a failure to a non-streaming client; answering 200 with an
            # empty message is what made a failed turn look like a model that
            # simply said nothing.
            status = 502 if message.get("type") == "error" else result.status
            if status != result.status:
                activity.record("error", f"{profile.name} — upstream response failed",
                                meta=str((message.get("error") or {}).get("message", ""))[:200])
            return GatewayResult(status=status, headers=client_headers,
                                  body_chunks=iter([payload]), profile_id=profile.id)

        return GatewayResult(status=result.status, headers=client_headers, body_chunks=body_chunks,
                              profile_id=profile.id)

    @staticmethod
    def _models_listing_response(profile: Profile, path: str, listing: list) -> "GatewayResult":
        """Anthropic's own /v1/models wire shape, answered locally for a
        connector that has no Anthropic-compatible backend to relay to.
        Handles both the list and the /v1/models/{id} retrieve form, since
        the client SDK calls each."""
        import json as _json

        def entry(model_id: str, display_name: str) -> dict:
            return {"type": "model", "id": model_id, "display_name": display_name,
                    "created_at": "2025-01-01T00:00:00Z"}

        requested_id = path[len("/v1/models/"):].strip("/") if path.startswith("/v1/models/") else ""
        if requested_id:
            match = next(((i, n) for i, n in listing if i == requested_id), None)
            if match is None:
                payload = _json.dumps({"type": "error", "error": {
                    "type": "not_found_error", "message": f"model {requested_id!r} not found"}}).encode("utf-8")
                return GatewayResult(status=404, headers={"content-type": "application/json"},
                                      body_chunks=iter([payload]), profile_id=profile.id)
            payload = _json.dumps(entry(*match)).encode("utf-8")
        else:
            data = [entry(i, n) for i, n in listing]
            payload = _json.dumps({
                "data": data, "has_more": False,
                "first_id": data[0]["id"] if data else None,
                "last_id": data[-1]["id"] if data else None,
            }).encode("utf-8")
        return GatewayResult(status=200, headers={"content-type": "application/json"},
                              body_chunks=iter([payload]), profile_id=profile.id)

    @staticmethod
    def _codex_non_messages_response(profile: Profile, path: str, body: bytes) -> "GatewayResult":
        """A codex-kind Profile has no real Anthropic-compatible backend to
        relay these to — answer locally rather than mistranslate. Claude
        Code calls count_tokens before a real turn fairly often; a rough
        chars/4 heuristic (openly approximate, never billed against — this
        daemon does not charge for it) is far better than erroring on
        every single message this Profile serves."""
        if path == "/v1/messages/count_tokens":
            import json as _json
            try:
                parsed = _json.loads(body) if body else {}
            except _json.JSONDecodeError:
                parsed = {}
            text_len = len(_json.dumps(parsed.get("messages", []))) + len(str(parsed.get("system", "")))
            estimate = max(1, text_len // 4)
            payload = _json.dumps({"input_tokens": estimate}).encode("utf-8")
            return GatewayResult(status=200, headers={"content-type": "application/json"},
                                  body_chunks=iter([payload]), profile_id=profile.id)
        payload = b'{"type":"error","error":{"type":"not_found_error","message":"Not supported for a codex Profile."}}'
        return GatewayResult(status=404, headers={"content-type": "application/json"},
                              body_chunks=iter([payload]), profile_id=profile.id)

    def _restore_refresh_backoff(self, profile_id: str, persisted: Optional[dict],
                                  now_utc: datetime) -> None:
        """Carry a rate-limit refresh backoff across a restart. The needs-re-auth
        STATE already survives a restart (see _restorable_state_fields); the
        "backed off — don't re-poke the token endpoint until T" timer did not,
        because it lives on the monotonic clock, which every process starts
        fresh. So a rate-limited account re-hit the endpoint the instant the
        daemon came back, and frequent restarts (auto-update, a crash loop)
        could keep it rate-limited indefinitely — the same failure mode as
        repeated manual restarts.

        The deadline is persisted as WALL-CLOCK time (monotonic is meaningless
        in another process) and converted back to this process's monotonic clock
        here. Never raises: a malformed or missing entry restores nothing,
        exactly like a first run."""
        if not persisted:
            return
        streak = persisted.get("refresh_rate_limited_streak")
        if isinstance(streak, int) and streak > 0:
            # Restore the streak even when the deadline has already elapsed, so
            # the NEXT rate-limited refresh keeps escalating from where it left
            # off rather than restarting the backoff at its base interval.
            self._refresh_rate_limited_streak[profile_id] = streak
        raw = persisted.get("refresh_backoff_until")
        if isinstance(raw, str) and raw:
            try:
                remaining = (datetime.fromisoformat(raw) - now_utc).total_seconds()
            except (ValueError, TypeError):
                return
            if remaining > 0:
                self._refresh_check_not_before[profile_id] = time.monotonic() + remaining

    def _refresh_attempt_due(self, profile_id: str) -> bool:
        """Whether a refresh attempt for this Profile could do anything right
        now — the same conditions _try_refresh checks before acting.

        Exists so callers can skip the expensive preamble (a keychain read per
        Profile per sync tick) rather than discovering the answer after paying
        for it. _try_refresh still re-checks, since it is what sets the clock
        and is reachable by other paths; this is a cheap pre-filter, never the
        authority."""
        not_before = self._refresh_check_not_before.get(profile_id)
        return not_before is None or time.monotonic() >= not_before

    def _try_refresh(self, profile_id: str, refresh_token: str, *,
                      cooldown: Optional[float] = None) -> Optional["oauth_login.LoginTokens"]:
        """The ONE place that actually calls oauth_login.refresh_access_token
        — shared by _maybe_refresh_credential (the per-request path, called
        from inside handle() for whichever Profile choose() just picked) and
        _maybe_check_oauth_credential (the sync-driven path, covering idle
        and AUTH_INVALID Profiles) specifically so they share ONE per-Profile
        backoff clock (self._refresh_check_not_before), not two independent
        ones.

        This is load-bearing. With independent clocks, one path can take a
        429 and the other retries the same Profile moments later, unaware.
        Whichever path hits a 429 first must block BOTH until the backoff
        clears. Returns None (not an exception) when still within the
        backoff window — that is a normal, silent "not due yet" outcome,
        never logged as a failure by either caller. Raises
        oauth_login.OAuthLoginError, unchanged, for a real (non-throttled)
        failure so each caller can decide how to log/react to that."""
        now = time.monotonic()
        # Claim the slot atomically. Anthropic ROTATES the refresh token on
        # use, so two threads refreshing the same Profile at once send the same
        # token: one succeeds and consumes it, the other replays a token that
        # no longer exists. That earns 429s from the token endpoint and can
        # invalidate the grant outright — which is exactly how an account that
        # was refreshing fine ends up needing a manual re-auth.
        #
        # The check and the write have to happen together. Reading not_before,
        # deciding, and then writing it is a check-then-act that both threads
        # can pass.
        with self._refresh_lock:
            if profile_id in self._refresh_in_progress:
                return None   # another thread is already refreshing this one
            not_before = self._refresh_check_not_before.get(profile_id)
            if not_before is not None and now < not_before:
                return None
            self._refresh_check_not_before[profile_id] = now + (
                cooldown if cooldown is not None else self._REFRESH_CHECK_COOLDOWN_SECONDS)
            self._refresh_in_progress.add(profile_id)
        try:
            tokens = oauth_login.refresh_access_token(refresh_token)
        except oauth_login.OAuthLoginError as exc:
            if exc.status_code == 429:
                # Anthropic's own rate limiter, not a dead credential —
                # retrying this every _REFRESH_CHECK_COOLDOWN_SECONDS (60s)
                # never let the window actually clear, since each attempt
                # is itself another strike against the same limiter. Back
                # off much further before ANY path tries this Profile again.
                streak = self._refresh_rate_limited_streak.get(profile_id, 0) + 1
                self._refresh_rate_limited_streak[profile_id] = streak
                wait = min(self._RATE_LIMIT_BACKOFF_SECONDS * (2 ** (streak - 1)),
                            self._RATE_LIMIT_BACKOFF_CEILING_SECONDS)
                self._refresh_check_not_before[profile_id] = now + wait
                if streak == self._RATE_LIMITED_REFRESHES_BEFORE_WARNING:
                    # Once, on the crossing — not on every attempt after it,
                    # which would fill the Activity log with the same line.
                    activity.record(
                        "error", "Automatic token refresh keeps being rate limited",
                        meta=(f"{profile_id}: {streak} times in a row. Still retrying, now every "
                              f"{int(self._RATE_LIMIT_BACKOFF_CEILING_SECONDS // 3600)}h — "
                              "`claude-unlimited reauth` recovers it immediately."))
            raise
        finally:
            with self._refresh_lock:
                self._refresh_in_progress.discard(profile_id)
        self._refresh_rate_limited_streak.pop(profile_id, None)
        return tokens

    def _maybe_refresh_credential(self, profile: Profile, stored: str) -> str:
        """Proactively refreshes an OAuth Profile's access token before it's
        used, if it's within oauth_credential.EXPIRING_SOON_BUFFER_MS of its
        known expiry (or already past it) and a refresh_token is on hand.
        Without this, every OAuth Profile eventually goes stale and needs a
        full manual re-auth no matter how "healthy" it looked a moment ago —
        the access token itself has a real, usually short, expiry, and
        nothing else refreshes it — so a Profile can look healthy and still
        fail on its very next request.

        Always returns the actual bare access token to use — NEVER the raw
        `stored` string as-is, which for a Profile using the new blob shape
        (anything with a refresh_token) is a JSON object, not a token; using
        it directly as the Bearer credential would send Anthropic garbage.

        A silent no-op for a Profile with no known expiry (covers every
        Profile that predates this feature, and any manually pasted token,
        which never has a refresh_token at all), if still within
        _try_refresh's shared backoff window, or if the refresh itself
        fails — that falls through to sending the possibly-stale but still
        real access token exactly as before this existed, so a real 401
        still correctly lands the Profile on AUTH_INVALID rather than this
        method blocking the request pipeline on a refresh failure."""
        cred = oauth_credential.decode(stored)
        if not cred.refresh_token or not oauth_credential.is_expiring_soon(cred):
            return cred.access_token
        try:
            refreshed = self._try_refresh(profile.id, cred.refresh_token)
        except oauth_login.OAuthLoginError as exc:
            # Previously silent — a Profile could sit here failing to
            # refresh every single request with zero trace anywhere,
            # indistinguishable from "nothing tried." Now visible in
            # Activity so it is visible rather than inferred from
            # request timing again.
            activity.record("error", f"{profile.name} — proactive token refresh failed",
                             meta=str(exc)[:200])
            return cred.access_token
        if refreshed is None:
            return cred.access_token  # still within the shared backoff window — not due yet
        try:
            profile_repo.update_credential(
                profile.id, refreshed.access_token,
                refresh_token=refreshed.refresh_token or cred.refresh_token,
                expires_at=refreshed.expires_at,
            )
        except Exception as exc:
            # Anthropic ROTATES the refresh token on every refresh: the one we
            # just spent is now dead server-side. If persisting the replacement
            # fails we are left holding an invalidated token, every future
            # refresh fails with invalid_grant, and the Profile ends up needing
            # a full manual re-auth. This used to be a bare `pass`, so the one
            # failure that causes exactly that left no trace anywhere and had
            # to be inferred. This request still succeeds on the
            # token we just got — but say so loudly, because it is the last
            # one that will work.
            activity.record("error", f"{profile.name} — could not save refreshed credential",
                             meta=f"re-auth will be required: {str(exc)[:160]}")
            notifications.notify_if_enabled(
                "needs_attention", "Claude Unlimited",
                f"{profile.name}: could not save its refreshed login — it will need re-authentication.",
                load_pool().settings)
        return refreshed.access_token

    def force_active(self, profile_id: str) -> bool:
        """The Dashboard's "Take over" action: immediately makes this
        Profile the active one for the next request, bypassing normal
        priority/threshold/rotation selection. Resets its live state to
        ELIGIBLE regardless of what it was (DRAINING past its threshold,
        EXHAUSTED, COOLDOWN, even AUTH_INVALID) — the whole point of a
        deliberate manual override is to try it right now anyway; the very
        next real request is the honest test of whether it's actually
        usable, and a stale state that doesn't reflect reality just gets
        re-observed correctly from that real response.

        Returns False without doing anything for a disabled Profile
        (respects that as explicit user intent — a "Take over" action
        implicitly re-enabling it would be surprising) or one that no
        longer exists. True on success."""
        with self._lock:
            pool = load_pool()
            profile = pool.get(profile_id)
            if profile is None or not profile.enabled:
                return False
            snapshot = self._sync_snapshot(pool)
            self._runtime = {rt.profile_id: rt for rt in snapshot.profiles}
            rt = self._runtime.get(profile_id)
            if rt is None:
                return False
            self._runtime[profile_id] = replace(rt, state=ProfileState.ELIGIBLE,
                                                  cooldown_until=None, resets_at=None)
            previous_profile_id = self._current_profile_id
            self._current_profile_id = profile_id
            # Hold it against concurrent traffic. The shared pointer alone is
            # not enough: with hundreds of requests in flight, ones that had
            # already picked another account finish and set the pointer back,
            # so a Take Over during a burst flapped between accounts within
            # the same second. The override stands until the user takes over
            # something else, or this Profile stops being usable.
            self._manual_profile_id = profile_id
            # "Take over" moves every model except Fable, which has its own
            # button. Fable keeps the account it was on — a lane is seeded
            # there when it has none — so taking over other models never drags
            # Fable, and its prompt cache, along.
            fable = fable_bucket().lower()
            if previous_profile_id and previous_profile_id != profile_id:
                self._lane_profile_ids.setdefault(fable, previous_profile_id)
            fable_id = self._lane_profile_ids.get(fable)
            # Take Over is an explicit "I'm on THIS one now" — clear the
            # profile it moved away from so it doesn't keep showing "Used now"
            # for the rest of its grace window (in_flight_ids()), exactly as a
            # rotation switch does (handle()'s _last_active.pop). A profile with
            # a request GENUINELY still in flight (another pinned terminal)
            # stays lit via self._in_flight — this only drops the idle grace.
            if previous_profile_id and previous_profile_id != profile_id:
                self._last_active.pop(previous_profile_id, None)
        self._persist()
        meta = "overrides rotation/threshold"
        if fable_id is not None and fable_id != profile_id:
            meta += f"; {fable_bucket()} stays on {self._profile_name(pool, fable_id)}"
        activity.record("rotation", f"{profile.name} manually taken over", meta=meta)
        return True

    def take_over_fable(self, profile_id: str) -> Optional[str]:
        """The Dashboard's "Take over Fable": switch Fable to this Profile now;
        every other model stays where it is. A switch, not a pin: the Fable
        lane's pointer moves here, and from then on Fable routes as it always
        does — it stays while this account is usable and has Fable room, and
        falls to the next account with room once it runs out. None on
        success, else why it was refused, in words the Dashboard shows.

        Refused when the readback already says this account has spent its
        Fable week: the switch would fall straight through. Otherwise the live
        state is reset to ELIGIBLE exactly as "Take over" does — a deliberate
        switch is tried right now, and the next real response says whether
        the account is usable."""
        label = fable_bucket()
        family = label.lower()
        now = datetime.now(timezone.utc)
        with self._lock:
            pool = load_pool()
            profile = pool.get(profile_id)
            if profile is None:
                return "No profile with that id."
            if not profile.enabled:
                return "Enable this Profile first — Take over doesn't re-enable it."
            snapshot = self._sync_snapshot(pool)
            self._runtime = {rt.profile_id: rt for rt in snapshot.profiles}
            rt = self._runtime.get(profile_id)
            if rt is None:
                return "No profile with that id."
            if profile_id in _no_room([rt], label, _codex_targets(pool, FABLE_MODEL_ID), now):
                return f"{profile.name} has spent its {label} week."
            self._runtime[profile_id] = replace(rt, state=ProfileState.ELIGIBLE,
                                                  cooldown_until=None, resets_at=None)
            self._lane_profile_ids[family] = profile_id
            self._lane_served.add(family)
        activity.record("rotation", f"{profile.name} manually taken over for {label}",
                         meta=f"{label} requests go here until it runs out; other models stay where they are")
        return None

    _MAX_REJECTED_MODELS = 64

    @staticmethod
    def _rejection_key(profile: Profile) -> tuple:
        # Keyed by the endpoint too: pointing the Profile at another server
        # must not carry over what the old one refused.
        return (profile.id, profile.base_url or "")

    def _remember_rejected_model(self, profile: Profile, model: Optional[str]) -> None:
        """This endpoint does not serve `model`. Bounded, and in memory only:
        a restart re-learns it with one 404, and an endpoint that gains the
        model back is not held to an answer it gave last week."""
        if not model:
            return
        with self._lock:
            known = self._models_rejected_by.setdefault(self._rejection_key(profile), set())
            if len(known) < self._MAX_REJECTED_MODELS:
                known.add(model)

    def _default_model_body(self, profile: Profile, body: bytes, *,
                            parsed: Optional[dict] = None) -> Optional[bytes]:
        """The body rewritten to the Profile's default_model, when this
        endpoint has already refused the model the client asked for. None
        when there is nothing known to act on — a multi-model gateway keeps
        serving whatever it is asked for."""
        if profile.kind != "api" or not profile.default_model:
            return None
        requested = request_model(body, parsed=parsed)
        if requested is None or requested == profile.default_model:
            return None
        with self._lock:
            known = self._models_rejected_by.get(self._rejection_key(profile))
        if not known or requested not in known:
            return None
        return rewrite_model(body, profile.default_model, parsed=parsed)

    def _maybe_retry_with_default_model(self, profile: Profile, credential: str, method: str, path: str,
                                          headers: dict, body: bytes, now: datetime, *, parity=None,
                                          parsed: Optional[dict] = None):
        """Retries ONCE against profile.default_model instead of whatever
        model the client actually asked for — called only when the first
        attempt already failed with a status in _MODEL_FALLBACK_STATUS_CODES
        (see handle()). A real scenario this fixes: running `/model` in a
        Claude Code session routed through an API-kind Profile whose key
        doesn't have that model — before this, the failure got surfaced (or,
        pre the classify() 401/403 fix, actively mis-surfaced as "needs
        re-authentication") instead of just falling back to the model that
        Profile was actually configured for.

        Returns None (nothing to retry) when the body has no "model" field,
        or when it already IS default_model — retrying with an identical
        body would just reproduce the exact same failure. On a network
        error during the retry itself, also returns None (caller keeps the
        original failed response/observation — a second network failure is
        not this method's problem to solve)."""
        requested_model = request_model(body, parsed=parsed)
        if requested_model is None or requested_model == profile.default_model:
            return None
        retry_body = rewrite_model(body, profile.default_model, parsed=parsed)
        retry_parsed = ({**parsed, "model": profile.default_model}
                        if isinstance(parsed, dict) and "model" in parsed else None)
        # Effort must match the model we're NOW sending (default_model), not the
        # one that failed — carrying the original's effort could push a value
        # default_model rejects (e.g. onto a Haiku-class default). Rebuilt from
        # the original body so build_upstream_request injects the right one.
        retry_effort = openai_models.claude_effort_for(profile.default_model, parity)
        try:
            retry_req = build_upstream_request(profile, credential, method, path, headers, retry_body,
                                               claude_effort=retry_effort, parsed=retry_parsed)
        except ValueError:
            return None
        try:
            retry_resp = self._transport(retry_req)
        except (OSError, http.client.HTTPException):
            return None
        retry_observation = classify(retry_resp.status, filter_response_headers(retry_resp.headers), now)
        activity.record("config", f"{profile.name} — retried with its default model",
                         meta=f"{requested_model} unavailable, used {profile.default_model} instead")
        return retry_resp, retry_observation

    def _announce_rotation(self, pool: Pool, previous_profile_id: str, profile: Profile, reason: str) -> None:
        """The Activity line and notification for a pointer move. Named by
        cause: "Rotated" reads as "the account ran out", which is wrong for
        an account that only spent its Fable week and asked to be left."""
        prev_name = self._profile_name(pool, previous_profile_id)
        if reason == "window_handover":
            activity.record("rotation", f"{prev_name} cannot hold this conversation — handed over to {profile.name}",
                             meta="the account is not out of quota; the conversation outgrew its backend's window")
            notifications.notify_if_enabled("rotated", "Claude Unlimited",
                                              f"{prev_name} cannot hold this conversation — handed over to {profile.name}.",
                                              pool.settings)
            return
        if reason == "model_room_handover":
            fable = fable_bucket()
            activity.record("rotation", f"Other models moved {prev_name} → {profile.name} — saving {prev_name}'s {fable} room",
                             meta=f"{prev_name} still has {fable} left and {profile.name} has spent its {fable} week; "
                                  f"{fable} requests stay where they have room")
            notifications.notify_if_enabled("rotated", "Claude Unlimited",
                                              f"Other models moved {prev_name} → {profile.name} to save {prev_name}'s {fable} room.",
                                              pool.settings)
            return
        if reason == "model_limit_handover":
            activity.record("rotation", f"{prev_name} has no room for this model — handed over to {profile.name}",
                             meta="the account is not out of quota; this model's own weekly limit is")
            notifications.notify_if_enabled("rotated", "Claude Unlimited",
                                              f"{prev_name} has no room for this model — handed over to {profile.name}.",
                                              pool.settings)
            return
        activity.record("rotation", f"Rotated {prev_name} → {profile.name}")
        notifications.notify_if_enabled("rotated", "Claude Unlimited",
                                          f"Rotated {prev_name} → {profile.name}.", pool.settings)

    def _note_model_limit_served_anyway(self, pool: Pool, profile_id: str,
                                        fit: Optional[RequestFit], how: str) -> None:
        """One Activity line per (account, model family) for a request served
        on an account whose readback says its model is spent there ANYWAY — a
        pin that is honoured, or a pool with nowhere else to go.
        _sync_snapshot forgets the note once that model is no longer spent
        there. Safe with or without self._lock: it only touches the noted set
        and writes Activity."""
        if fit is None or profile_id not in fit.no_room:
            return
        family = (fit.bucket or "this model").lower()
        if (profile_id, family) in self._model_limit_noted:
            return
        self._model_limit_noted.add((profile_id, family))
        label = _lane_label(fit.bucket) if fit.bucket else "this model"
        activity.record("rotation", f"{self._profile_name(pool, profile_id)} has spent its {label} weekly limit",
                         meta=how)

    def _commit_route(self, pool: Pool, profile: Profile, reason: str, route: _Route,
                      previous_profile_id: Optional[str], status: int) -> None:
        """Move the pointer this request routed on — ONE policy for the
        Anthropic and the Codex response paths. Call WITHOUT self._lock held.

        A general request moves the shared rotation pointer exactly as it
        always has. A model-lane request moves only its lane, never the
        general pointer, and only on a successful real turn: a count_tokens
        call or an error the client sees says nothing about where this
        model's conversation lives."""
        if route.lane is None:
            with self._lock:
                self._current_profile_id = profile.id
            self._persist()
            if previous_profile_id is not None and previous_profile_id != profile.id:
                self._announce_rotation(pool, previous_profile_id, profile, reason)
                # A real rotation switch clears the PREVIOUS Profile's
                # "Used now" immediately rather than leaving it to
                # linger for the rest of _USED_NOW_GRACE_SECONDS — the
                # whole point of that grace window is to survive short
                # gaps BETWEEN requests on the same still-in-use
                # Profile, not to keep showing a Profile as active
                # after rotation has genuinely moved on from it. Safe
                # even if some other pinned session is concurrently
                # using previous_profile_id too: that session's own
                # in-flight marking (self._in_flight, not
                # self._last_active) is untouched by this, so
                # in_flight_ids() still reports it correctly.
                with self._lock:
                    self._last_active.pop(previous_profile_id, None)
            return
        if not route.is_turn or status >= 400:
            return
        with self._lock:
            pointer = self._lane_profile_ids.get(route.lane)
            if pointer is not None and route.start_id is not None and pointer != route.start_id:
                # The lane moved while this request was in flight — "Take
                # over Fable", or another request that moved it first. A
                # request routed from the old pointer must not set it back.
                return
            before = pointer or route.start_id
            self._lane_profile_ids[route.lane] = profile.id
            self._lane_served.add(route.lane)
            before_rt = self._runtime.get(before) if before else None
        if before is not None and before != profile.id:
            self._announce_lane_move(pool, route.lane, before, before_rt, profile, reason)

    def _announce_lane_move(self, pool: Pool, lane: str, from_id: str,
                            from_rt: Optional[ProfileRuntime], profile: Profile, reason: str) -> None:
        """"Fable requests moved B → A", named by cause. The general pointer
        did not move, so this is not a "Rotated" line."""
        label = _lane_label(lane)
        from_name = self._profile_name(pool, from_id)
        usable = from_rt is not None and from_rt.state == ProfileState.ELIGIBLE
        if reason == "manual_override":
            cause = "Take over"
        elif usable and reason == "model_room_handover":
            cause = f"saving {from_name}'s {fable_bucket()} room"
        elif usable and reason == "window_handover":
            cause = f"the conversation outgrew {from_name}'s window"
        elif usable and reason == "model_limit_handover":
            cause = f"{from_name} has spent its {label} weekly limit"
        else:
            cause = f"{from_name} stopped being available"
        activity.record("rotation", f"{label} requests moved {from_name} → {profile.name}",
                         meta=f"{cause}; other models stay where they are")
        notifications.notify_if_enabled("rotated", "Claude Unlimited",
                                          f"{label} requests moved {from_name} → {profile.name}.", pool.settings)

    def _model_lanes_may_apply(self, now: datetime) -> bool:
        """Cheap pre-check, before any body is read: is any model spent
        anywhere, or does a lane still hold affinity? Authoritative routing
        re-checks under the lock on every attempt."""
        with self._lock:
            if self._lane_profile_ids:
                return True
            runtimes = list(self._runtime.values())
        for rt in runtimes:
            if rt.state == ProfileState.DISABLED:
                continue
            if rt.kind == "codex":
                # The raw availability rows, not blocked_models: that set is
                # only recomputed on the next sync, and a usage read that has
                # just arrived must apply to the very next request.
                if any(_gpt_target_unavailable(rt, str(getattr(w, "name", "")).strip().lower(), now)
                       for w in rt.model_usage):
                    return True
            elif any(model_spent(rt, getattr(w, "name", None), now) for w in rt.model_usage):
                return True
        return False

    def _model_facts(self, snapshot: PoolSnapshot, now: datetime, fit: Optional[RequestFit],
                     bucket: Optional[str], codex_targets: dict,
                     branch: Optional[tuple]) -> tuple:
        """Caller holds self._lock. This request's RequestFit with the
        per-model facts folded in, and the model lane it routes in (None =
        the general lane).

        A family whose model is spent somewhere and has no lane yet is SEEDED
        with the general pointer first — whichever request arrives first. If a
        Sonnet turn arrives first and moves the general pointer to a
        Fable-spent account, the Fable lane still starts from the account
        Fable last ran on, with its cache."""
        constraining = _constraining_families(snapshot.profiles, now)
        if self._current_profile_id is not None:
            for family in constraining:
                self._lane_profile_ids.setdefault(family, self._current_profile_id)
        family = bucket.lower() if bucket else None
        lane = None
        if family is not None and (family in constraining or family in self._lane_profile_ids
                                   or (branch is not None and branch + (family,) in self._branch_pins)):
            lane = family
        model_fit = RequestFit(
            estimated_tokens=fit.estimated_tokens if fit is not None else 0,
            over_capacity=fit.over_capacity if fit is not None else frozenset(),
            no_room=_no_room(snapshot.profiles, bucket, codex_targets, now),
            bucket=bucket)
        return model_fit, lane

    def model_lanes(self) -> list[dict]:
        """For the Dashboard: model lanes sitting on a different account than
        the general pointer — "Fable requests are served by A" while the
        current account is B. A lane on the current account says nothing new
        and is left out."""
        with self._lock:
            current = self._current_profile_id
            return [{"bucket": _lane_label(lane), "profile_id": pid}
                    for lane, pid in sorted(self._lane_profile_ids.items())
                    if pid != current and lane in self._lane_served]

    def _forced_decision(self, pool: Pool, forced_profile_id: str,
                         now: Optional[datetime] = None,
                         fit: Optional[RequestFit] = None) -> RoutingDecision:
        """Routing for a `forced_profile_id` request (see handle()) — always
        picks exactly that Profile, bypassing priority/threshold ranking the
        same way force_active() does, EXCEPT for AUTH_INVALID: force_active()
        is a one-shot manual click where "try it anyway, the next response
        is the honest test" is the right call, but a forced session hits
        this on every single request for as long as it's pinned (session
        tokens live up to session_tokens.SESSION_TOKEN_TTL) — retrying a
        credential already known to be dead on every request would just
        waste a round trip and surface a raw upstream 401 instead of one
        clear local message. Caller must already hold self._lock and have
        refreshed self._runtime from a current snapshot."""
        profile = pool.get(forced_profile_id)
        if profile is None:
            return RoutingDecision(profile_id=None, reason="forced_profile_missing")
        if not profile.enabled:
            return RoutingDecision(profile_id=None, reason="forced_profile_disabled")
        rt = self._runtime.get(forced_profile_id)
        if rt is not None and rt.state == ProfileState.AUTH_INVALID:
            return RoutingDecision(profile_id=None, reason="forced_profile_needs_reauth")
        if rt is not None and not fits(rt, fit):
            # Still honoured — never substituted — but a request known to
            # overflow this account's window buys nothing by being sent: the
            # backend's error would be one the client cannot recover from.
            # handle() answers "prompt is too long" instead, the session
            # compacts, and stays on the account it was pinned to.
            return RoutingDecision(profile_id=None, reason="no_profile_fits_request")
        if rt is not None and not has_room(rt, fit):
            # The pin is HONOURED — never silently substituted, which is the
            # whole point of pinning. The user simply gets the provider's own
            # limit error for that model, and one Activity line so it is not a
            # mystery why a pinned session started failing.
            self._note_model_limit_served_anyway(pool, forced_profile_id, fit,
                                                 "pinned session (cu code --profile) — served anyway, not rotated")
        return RoutingDecision(profile_id=forced_profile_id, reason="forced")

    def _note_assumed_windows(self, pool: Pool, guard: "RequestGuard") -> None:
        """One Activity line per GPT id the guard had to ASSUME a window for,
        so an id missing from gpt_windows' table is never a silent guess.
        Safe without self._lock: a set add and an Activity write."""
        for profile_id, info in guard.windows.items():
            if not info.assumed or info.model in self._window_assumed_noted:
                continue
            self._window_assumed_noted.add(info.model)
            activity.record("config", f"{self._profile_name(pool, profile_id)} — assuming a {info.window:,}-token "
                                      f"window for {info.model}",
                             meta=f"{info.model} is not in gpt_windows.py ({info.backend} backend); "
                                  f"add it there and re-run scripts/check_gpt_windows.py")

    # Re-announce the same session's "prompt is too long" at most this often.
    _CAPACITY_NOTE_INTERVAL_SECONDS = 600.0

    def _prompt_too_long_result(self, pool: Pool, snapshot: PoolSnapshot, guard: "RequestGuard",
                                headers: dict, branch: Optional[tuple],
                                forced_profile_id: Optional[str]) -> GatewayResult:
        """The guard's terminal answer: HTTP 400 in Anthropic's own error
        envelope, wording byte-exact to what Claude Code's reactive
        compaction parses (gpt_windows.prompt_too_long_message). The limit
        quoted is the largest budget among the accounts this request was
        allowed to use, so the client compacts by a real gap."""
        if forced_profile_id is not None:
            considered = [forced_profile_id]
        elif self._manual_profile_id is not None and self._manual_profile_id in guard.windows:
            considered = [self._manual_profile_id]
        else:
            considered = [rt.profile_id for rt in snapshot.profiles
                          if rt.state == ProfileState.ELIGIBLE and rt.profile_id in guard.windows]
        budgets = [guard.windows[pid].budget for pid in considered if pid in guard.windows]
        if not budgets:
            budgets = [info.budget for info in guard.windows.values()] or [gpt_windows.MIN_BUDGET]
        maximum = max(budgets)
        estimate = guard.fit.estimated_tokens
        message = gpt_windows.prompt_too_long_message(estimate, maximum)

        key = (forced_profile_id, branch)
        last = self._capacity_noted_at.get(key)
        if last is None or _pin_clock() - last >= self._CAPACITY_NOTE_INTERVAL_SECONDS:
            cutoff = _pin_clock() - self._CAPACITY_NOTE_INTERVAL_SECONDS
            self._capacity_noted_at = {k: v for k, v in self._capacity_noted_at.items() if v > cutoff}
            self._capacity_noted_at[key] = _pin_clock()
            names = ", ".join(self._profile_name(pool, pid) for pid in considered) or "no account"
            how = ("pinned session (cu code --profile) — not rotated" if forced_profile_id is not None
                   else "Take over — not rotated" if self._manual_profile_id is not None
                   else "no eligible account can hold it")
            activity.record("rotation", f"Conversation exceeds {names}'s window — asked Claude Code to compact",
                             meta=f"~{estimate:,} estimated tokens > {maximum:,}; {how}; "
                                  f"client={_client_label(headers)}")
        return GatewayResult(status=400, headers={}, body_chunks=None, profile_id=None,
                              error="request_exceeds_every_window", error_detail=message)

    def _persist(self) -> None:
        """Best-effort snapshot of the Dashboard-visible runtime fields to
        disk (runtime_state.py) — never allowed to affect a real request,
        so any failure here is swallowed, not raised."""
        with self._lock:
            current_profile_id = self._current_profile_id
            # A rate-limit refresh backoff is worth carrying across a restart —
            # see _restore_refresh_backoff. The deadline lives on the monotonic
            # clock, so translate it to wall-clock here; only a Profile with an
            # active rate-limited streak is persisted, so the ordinary 60s
            # refresh throttle never leaks into the persisted state.
            now_monotonic = time.monotonic()
            now_utc = datetime.now(timezone.utc)
            backoff: dict[str, tuple] = {}
            for pid in self._runtime:
                streak = self._refresh_rate_limited_streak.get(pid, 0)
                until = None
                if streak > 0:
                    not_before = self._refresh_check_not_before.get(pid)
                    if not_before is not None and not_before - now_monotonic > 0:
                        until = (now_utc + timedelta(seconds=not_before - now_monotonic)).isoformat()
                backoff[pid] = (until, streak if streak > 0 else None)
            profiles = {
                pid: {
                    "last_usage_percent": rt.last_usage_percent,
                    "resets_at": rt.resets_at.isoformat() if rt.resets_at else None,
                    "last_usage_percent_7d": rt.last_usage_percent_7d,
                    "resets_at_7d": rt.resets_at_7d.isoformat() if rt.resets_at_7d else None,
                    "window_label": rt.window_label,
                    "window_label_7d": rt.window_label_7d,
                    "model_usage": [
                        {"name": w.name, "percent": w.percent,
                         "resets_at": w.resets_at.isoformat() if w.resets_at else None,
                         "active": w.active}
                        for w in rt.model_usage
                    ],
                    "limit_resets": [
                        {
                            "id": g.id,
                            "label": g.label,
                            "kind": g.kind,
                            "resets_left": g.resets_left,
                            "resets_total": g.resets_total,
                            "clears": list(g.clears),
                            "starts_at": g.starts_at.isoformat() if g.starts_at else None,
                            "ends_at": g.ends_at.isoformat() if g.ends_at else None,
                            "paused": g.paused,
                            "usable_now": g.usable_now,
                            "use_requires_limit": g.use_requires_limit,
                            "gives_back_weekly": g.gives_back_weekly,
                            "unavailable_reason": g.unavailable_reason,
                        }
                        for g in rt.limit_resets
                    ],
                    # Restored so a restart doesn't silently present a Profile
                    # as healthy when it is not. See _restorable_state_fields
                    # for which states survive and which are re-derived.
                    "state": rt.state.value if hasattr(rt.state, "value") else str(rt.state),
                    "cooldown_until": rt.cooldown_until.isoformat() if rt.cooldown_until else None,
                    # See _restore_refresh_backoff: keeps a rate-limited account
                    # from re-poking the token endpoint the moment the daemon
                    # restarts.
                    "refresh_backoff_until": backoff[pid][0],
                    "refresh_rate_limited_streak": backoff[pid][1],
                    "credits_has": rt.credits_has,
                    "credits_balance": rt.credits_balance,
                }
                for pid, rt in self._runtime.items()
            }
        try:
            runtime_state.save(current_profile_id, profiles)
        except Exception:
            pass

    @staticmethod
    def _wrap_with_usage_capture(chunks, resp_headers: dict, profile_id: str, project_id: Optional[str],
                                  requested_model: Optional[str] = None,
                                  eco_stats: Optional["eco.CompactionStats"] = None,
                                  sent_bytes: int = 0,
                                  quota_5h_percent: Optional[float] = None):
        """Tees the response body through UsageCapture (see its module
        docstring for the safety invariant: every byte forwarded exactly
        unchanged) and records one usage_history event as soon as the
        capture has what it needs.

        Recording lives in a `finally`, not directly after the `yield from` —
        verified as a real, live bug: the real `claude` CLI routinely closes
        its socket right after it has parsed what it needs, before the
        daemon's write loop finishes draining this generator. That raises
        BrokenPipeError/ConnectionResetError in daemon.py's write loop, which
        catches it and returns — abandoning this generator without ever
        reaching code placed directly after `yield from`, even though
        parsing (a side effect of pulling each chunk, which already
        happened) had already captured a complete model+usage. Confirmed via
        a real captured request: project attribution recorded 12 real
        requests while usage_history recorded 0, because project attribution
        happens before any bytes are streamed while this happens after.
        `finally` runs on that same abandonment too — CPython closes a
        garbage-collected generator by throwing GeneratorExit into it at its
        suspension point, which unwinds through `finally` normally — so this
        now records real capability actually used, not just the lucky case
        where a client happens to keep reading until the literal last byte."""
        if chunks is None:
            return chunks
        content_type = {k.lower(): v for k, v in resp_headers.items()}.get("content-type")
        capture = usage_tracking.UsageCapture()

        def generator():
            try:
                yield from capture.wrap(chunks, content_type)
            finally:
                if capture.model and capture.usage:
                    try:
                        # Savings land on the SAME row as the token counts, so
                        # "what did ECO save" is answerable per request rather
                        # than as a floating total. Tokens are calibrated from
                        # what this very request was billed; bytes are exact.
                        saved = eco_stats.bytes_saved if eco_stats else 0
                        billed = (int(capture.usage.get("input_tokens") or 0)
                                  + int(capture.usage.get("cache_creation_input_tokens") or 0)
                                  + int(capture.usage.get("cache_read_input_tokens") or 0))
                        usage_history.record(
                            profile_id, project_id, capture.model, capture.usage,
                            requested_model=requested_model,
                            eco_bytes_saved=saved or None,
                            eco_tokens_saved=usage_history.calibrated_tokens_saved(
                                saved, sent_bytes, billed) if saved else None,
                            eco_mode=_eco_mode_of(eco_stats) if saved else None,
                            speech_mode=_speech_level_of(eco_stats),
                            quota_5h_percent=quota_5h_percent)
                    except Exception:
                        pass  # usage history is best-effort — must never affect a real request

        return generator()

    # ---- branch pinning (call with self._lock held) ------------------------

    def _live_pin(self, key: tuple, attempted: set,
                  snapshot: Optional[PoolSnapshot] = None, now: Optional[datetime] = None,
                  fit: Optional[RequestFit] = None, keep_for_policy: bool = False) -> Optional[str]:
        """The account this branch is pinned to, if that pin is still usable:
        not expired, the Profile still ELIGIBLE, not already tried and failed
        on this request, and — when another account would actually take it —
        neither out of room for this request's model nor a Claude account
        holding Fable room a non-Fable branch should leave. Anything else is
        treated as no pin, so the caller re-assigns (and the re-assignment
        overwrites the stale one) — which is how the pin MOVES rather than the
        one request being diverted: the work and its prompt cache stay
        together on the new account.

        `keep_for_policy` keeps a pin that exists for an explicit reason (a
        subagent on the "Forced in subagents" Profile) through the model-room
        and reservation rules: that choice is honoured the way a --profile pin
        is."""
        pin = self._branch_pins.get(key)
        if pin is None:
            return None
        if _pin_clock() - pin.last_touch >= BRANCH_PIN_TTL_SECONDS:
            del self._branch_pins[key]  # lazy expiry, at the request boundary
            return None
        if pin.profile_id in attempted:
            return None
        runtime = self._runtime.get(pin.profile_id)
        if runtime is None or runtime.state != ProfileState.ELIGIBLE:
            return None
        if not fits(runtime, fit):
            # Unconditionally, unlike the model-room case below: staying is a
            # guaranteed failure, so the pin moves for good. If nowhere else
            # can hold it either, the fallthrough answers "prompt too long".
            return None
        if (now is not None and snapshot is not None and not keep_for_policy
                and (not has_room(runtime, fit)
                     or (reserves_fable(runtime, fit, now)
                         and fable_spent_subscriptions(snapshot.profiles, now)))):
            # Only give the pin up when the assignment that would follow
            # actually lands somewhere better — judged by the SAME filters
            # that assignment uses (eligible, automatic, not tried, fits, has
            # room). Moving to an account that has no more room, or across
            # into a GPT-answered or paid account to save Fable room, would
            # cost the branch its warm cache and change nothing.
            target = choose_for_new_branch(snapshot, now, self._branch_counts(),
                                           exclude=frozenset(attempted), fit=fit).profile_id
            target_rt = self._runtime.get(target) if target else None
            if target_rt is not None and target != pin.profile_id and has_room(target_rt, fit):
                if not has_room(runtime, fit) or fable_spent_subscriptions([target_rt], now):
                    return None
        pin.last_touch = _pin_clock()
        return pin.profile_id

    def _remember_pin(self, key: tuple, profile_id: str, parent_agent_id: Optional[str]) -> None:
        now = _pin_clock()
        existing = self._branch_pins.get(key)
        if existing is not None:
            if existing.profile_id != profile_id:
                # "On this account for 42m" must not count the time the agent
                # spent on the account it just failed over from.
                existing.created_at = now
            existing.profile_id = profile_id
            existing.last_touch = now
            return
        if len(self._branch_pins) >= BRANCH_PIN_CAP:
            oldest = min(self._branch_pins, key=lambda k: self._branch_pins[k].last_touch)
            del self._branch_pins[oldest]
        self._branch_pins[key] = BranchPin(profile_id=profile_id, last_touch=now, created_at=now,
                                            agent_id=key[1], parent_agent_id=parent_agent_id)

    def _branch_counts(self) -> dict:
        """Live pins per Profile — the selector's least-loaded tie-break, so
        two equally-utilized accounts alternate instead of both taking every
        branch."""
        # A branch can hold a model-lane pin beside its general one (key
        # `branch + (family,)`): count each (session, agent) once per account,
        # so a Fable main agent with its side calls on the same account is
        # one agent there, not two.
        seen: dict = {}
        cutoff = _pin_clock() - BRANCH_PIN_TTL_SECONDS
        for key, pin in self._branch_pins.items():
            if pin.last_touch > cutoff:
                seen.setdefault(pin.profile_id, set()).add(key[:2])
        return {profile_id: len(branches) for profile_id, branches in seen.items()}

    def _forced_subagent_profile(self, pool: Pool):
        """The Profile flagged 'always use for subagents', if any is enabled.
        config.save_pool guarantees at most one."""
        return next((p for p in pool.profiles
                     if getattr(p, "forced_for_subagents", False) and p.enabled), None)

    def _branch_modes_apply(self, pool: Pool, distribute: bool, is_subagent: bool) -> bool:
        """Whether any per-branch routing mode could route this request — the
        same conditions _branch_decision() checks before falling through."""
        return bool(distribute or pool.settings.distribute_sessions_default
                    or (is_subagent and self._forced_subagent_profile(pool) is not None))

    @staticmethod
    def _app_pinned(headers: dict) -> bool:
        """The caller named its own branch (APP_SESSION_HEADER): route it per
        branch — one account per worker, kept while that account is usable."""
        return project_attribution.app_session_id(headers) is not None

    # How long the whole pool must have been idle before the rotation pointer
    # is allowed to move back to a higher-priority account (issue #4). Long
    # enough that no session is plausibly mid-task: moving back throws away a
    # warm prompt cache, which is the reason choose() is sticky in the first
    # place, so the return must cost a session nothing.
    _RETURN_TO_PREFERRED_IDLE_SECONDS = 600.0  # 10 minutes

    def _maybe_return_to_preferred(self, pool: Pool, snapshot: PoolSnapshot) -> PoolSnapshot:
        """Issue #4: after a failover the pool stays on the fallback for as
        long as it works, even once the preferred account's window has reset,
        because choose() is sticky while the current Profile is ELIGIBLE. That
        stickiness is deliberate — it protects the prompt cache and, with
        branch pinning, keeps live agents where they are — so the return is
        opt-in, off by default, and only ever happens on an idle pool.

        Caller holds self._lock. Returns the snapshot to route on; the only
        thing it ever changes is the rotation POINTER, which choose() then
        re-sorts by priority. It moves no branch pin: a pinned branch keeps
        its own account until that account stops serving it, unchanged.
        """
        if not pool.settings.return_to_preferred:
            return snapshot
        # "Take over" is an explicit, standing user choice — it outranks a
        # preference the user set once, the same way it outranks rotation.
        if self._manual_profile_id is not None:
            return snapshot
        current_id = snapshot.current_profile_id
        if current_id is None:
            return snapshot
        current = next((rt for rt in snapshot.profiles if rt.profile_id == current_id), None)
        candidates = [rt for rt in snapshot.profiles
                      if rt.state == ProfileState.ELIGIBLE and rt.automatic]
        if not candidates:
            return snapshot
        now = datetime.now(timezone.utc)
        oauth_band = min((rt.priority for rt in candidates if rt.kind == "oauth"), default=None)
        preferred = min(candidates, key=lambda rt: rotation_key(rt, None, now, oauth_band))
        if preferred.profile_id == current_id:
            return snapshot
        # Only ever move UP the rotation order. If the pool is on the fallback
        # because the preferred account is spent, the preferred one is not a
        # candidate at all and this does nothing; if the current account is
        # simply the higher-priority one already, there is nothing to return
        # to.
        if current is not None and rotation_key(preferred, None, now, oauth_band) >= rotation_key(current, None, now, oauth_band):
            return snapshot
        idle_for = self._seconds_since_last_activity_locked()
        if idle_for is not None and idle_for < self._RETURN_TO_PREFERRED_IDLE_SECONDS:
            return snapshot
        self._current_profile_id = None
        name = self._profile_name(pool, preferred.profile_id)
        activity.record("rotation", f"returning to {name}",
                         meta="higher-priority account is available again and the pool is idle")
        return PoolSnapshot(profiles=snapshot.profiles, current_profile_id=None)

    def _manual_choice(self, pool: Pool, snapshot: PoolSnapshot, now: datetime,
                       fit: Optional[RequestFit] = None,
                       exclude: frozenset = frozenset(),
                       lane: Optional[str] = None) -> RoutingDecision:
        """Global (non-branch) routing: a standing "Take over" wins over the
        rotation pointer while its Profile is still ELIGIBLE; otherwise this is
        the unchanged sticky choose(). Cleared as soon as that Profile stops
        being usable, so a manual override can never strand the pool.

        "Take over" covers every model except Fable, which has its own switch
        ("Take over Fable" moves the Fable lane's pointer, see
        take_over_fable): a Fable request in its lane routes automatically.
        A model the taken-over account's readback says is spent there falls
        to the next account with room, as a switch would — that request only;
        the take over stands for everything else.

        The take over is HELD, not just a pointer move, for two reasons that
        would otherwise undo it at once: requests already in flight finish
        and set the pointer back, and the Fable reservation moves other
        models off an account with Fable room."""
        manual = self._manual_profile_id
        if manual is not None and lane != fable_bucket().lower():
            chosen = next((rt for rt in snapshot.profiles if rt.profile_id == manual), None)
            if chosen is not None and chosen.state == ProfileState.ELIGIBLE:
                if not has_room(chosen, fit):
                    return choose(snapshot, now, fit, exclude=exclude)
                if not fits(chosen, fit):
                    # Honoured, not substituted — but not sent either (see
                    # _forced_decision): the client is asked to compact.
                    return RoutingDecision(profile_id=None, reason="no_profile_fits_request")
                return RoutingDecision(profile_id=manual, reason="manual_override")
            self._manual_profile_id = None
        return choose(snapshot, now, fit, exclude=exclude)

    def _record_branch_move(self, pool: Pool, from_id: str, to_id: str, why: str = "unavailable") -> None:
        """A pinned agent had to leave its account: it stopped being eligible,
        failed this request, has no room for its model (`why ==
        "model_limit"`), or holds Fable room a non-Fable branch moves off
        (`why == "model_room"`). Branch-routed traffic never moves the shared
        pointer (see _BRANCH_ROUTED_REASONS), so without this a pool running
        entirely per branch would never log or announce a switch at all.
        Call WITHOUT self._lock held — activity and notifications do I/O."""
        from_name, to_name = self._profile_name(pool, from_id), self._profile_name(pool, to_id)
        cause = (f"{from_name} has spent this model's weekly limit" if why == "model_limit"
                 else f"saving {from_name}'s {fable_bucket()} room" if why == "model_room"
                 else f"the conversation outgrew {from_name}'s window" if why == "outgrew_window"
                 else f"{from_name} stopped being available")
        activity.record("rotation", f"Agent moved {from_name} → {to_name}", meta=cause)
        with self._lock:
            last = self._branch_move_notified_at.get(from_id)
            due = last is None or _pin_clock() - last >= BRANCH_MOVE_NOTIFY_INTERVAL_SECONDS
            if due:
                self._branch_move_notified_at[from_id] = _pin_clock()
        if due:
            notifications.notify_if_enabled("rotated", "Claude Unlimited",
                                              f"Agents moving {from_name} → {to_name}.", pool.settings)

    def _branch_decision(self, pool: Pool, snapshot: PoolSnapshot, now: datetime, key: Optional[tuple],
                         is_subagent: bool, parent_agent_id: Optional[str], attempted: set,
                         distribute: bool, may_create_pin: bool,
                         moves: Optional[list] = None, app_pinned: bool = False,
                         fit: Optional[RequestFit] = None,
                         lane: Optional[str] = None) -> RoutingDecision:
        """Routing for per-branch modes, in precedence order. Falls through to
        the unchanged global sticky `choose()` whenever neither mode applies —
        so a non-Claude-Code client, or an unidentifiable request, behaves
        exactly as it did before this feature existed."""
        # `distribute_sessions_default` makes every session behave as if it had
        # been launched with --distribute. OR-ed, never assigned: the setting
        # can only turn distribution on, so a session that asked for it still
        # gets it while the setting is off. Read per request (the pool is
        # already loaded), so toggling it takes effect without a restart.
        distribute = distribute or pool.settings.distribute_sessions_default
        forced_profile = self._forced_subagent_profile(pool) if is_subagent else None
        if key is None or not (distribute or app_pinned or forced_profile is not None):
            return self._manual_choice(pool, snapshot, now, fit, exclude=frozenset(attempted), lane=lane)

        def held_by_forced(pin_key: tuple) -> bool:
            pin = self._branch_pins.get(pin_key)
            return forced_profile is not None and pin is not None and pin.profile_id == forced_profile.id

        pinned = self._live_pin(key, attempted, snapshot, now, fit, keep_for_policy=held_by_forced(key))
        if pinned is not None:
            # Same account as last turn -> its prompt cache is still warm.
            return RoutingDecision(profile_id=pinned, reason="branch_pinned")
        if len(key) > 2 and key not in self._branch_pins:
            # A model lane this branch has not used yet starts from the
            # branch's own pin when that account can take it: the first Fable
            # turn after a split stays where the conversation already is.
            seeded = self._live_pin(key[:2], attempted, snapshot, now, fit,
                                    keep_for_policy=held_by_forced(key[:2]))
            if seeded is not None:
                if may_create_pin:
                    general = self._branch_pins.get(key[:2])
                    self._remember_pin(key, seeded, general.parent_agent_id if general else parent_agent_id)
                return RoutingDecision(profile_id=seeded, reason="branch_pinned")
        # A pin that is still in the map here is live but unusable (its
        # Profile isn't ELIGIBLE, or failed this request): re-assigning it is a
        # move, reported through `moves`. Expired pins were already dropped.
        prior = self._branch_pins.get(key)
        if prior is None and len(key) > 2:
            # A lane this branch has not pinned yet moves FROM the branch's
            # own account, and that is the move worth reporting.
            prior = self._branch_pins.get(key[:2])

        def _note_move(to_id: Optional[str]) -> None:
            if moves is not None and may_create_pin and prior is not None and to_id and to_id != prior.profile_id:
                prior_rt = self._runtime.get(prior.profile_id)
                usable = prior_rt is not None and prior_rt.state == ProfileState.ELIGIBLE
                if usable and not fits(prior_rt, fit):
                    why = "outgrew_window"
                elif usable and not has_room(prior_rt, fit):
                    why = "model_limit"
                elif usable and reserves_fable(prior_rt, fit, now):
                    why = "model_room"
                else:
                    why = "unavailable"
                moves.append((prior.profile_id, to_id, why))

        # Needs an account. A subagent prefers the forced Profile; otherwise
        # (including when that Profile is unavailable — the specified
        # fallback) branches spread across eligible accounts.
        if forced_profile is not None and forced_profile.id not in attempted:
            runtime = self._runtime.get(forced_profile.id)
            # "Forced in subagents" is an explicit user choice, honoured the
            # same way a --profile pin is: it falls back only when that
            # account cannot serve AT ALL. A spent model on it is not that —
            # the pin is kept, with one Activity line saying so. A
            # conversation its backend cannot hold IS that: the flag
            # documents "falls back when unavailable", so the branch spreads
            # across the accounts that can take it instead.
            if runtime is not None and runtime.state == ProfileState.ELIGIBLE and fits(runtime, fit):
                if not has_room(runtime, fit):
                    self._note_model_limit_served_anyway(pool, forced_profile.id, fit,
                                                         "forced in subagents — served anyway, not rotated")
                _note_move(forced_profile.id)
                if may_create_pin:
                    self._remember_pin(key, forced_profile.id, parent_agent_id)
                return RoutingDecision(profile_id=forced_profile.id, reason="subagent_forced")

        decision = choose_for_new_branch(snapshot, now, self._branch_counts(),
                                          exclude=frozenset(attempted), fit=fit)
        _note_move(decision.profile_id)
        if decision.profile_id is not None and may_create_pin:
            self._remember_pin(key, decision.profile_id, parent_agent_id)
        return decision

    # Polling gives up to ~10 minutes of staleness, during
    # which requests for a spent model keep landing on the account that cannot
    # serve them. A 429 is the event that says "the data is already wrong".
    #
    # One read per Profile per BASE_INTERVAL_SECONDS: the whole point is to
    # replace a scheduled read, not to add one, and an account that is being
    # rate-limited is the last one to hammer with extra requests.
    _USAGE_RECHECK_MIN_INTERVAL = usage_probe.BASE_INTERVAL_SECONDS

    def _request_usage_recheck(self, profile_id: str) -> bool:
        """Ask for ONE out-of-band usage read. Caller holds no lock.

        Records a request; the daemon's existing probe tick performs it, so
        usage_probe's provider pause, per-Profile backoff and persistence all
        still apply — this only lets the read happen sooner. Returns whether
        the request was accepted, for the tests."""
        now = time.monotonic()
        with self._lock:
            last = self._usage_recheck_requested.get(profile_id)
            if last is not None and now - last < self._USAGE_RECHECK_MIN_INTERVAL:
                return False
            self._usage_recheck_requested[profile_id] = now
            self._usage_recheck_pending.add(profile_id)
            return True

    def _queue_recovered_usage_read(self, profile_id: str) -> None:
        """Caller holds self._lock. A Profile just came back from needs
        re-auth — a manual re-auth, an imported or re-pasted login, or a
        refresh_token recovery. Its usage numbers are whatever it had before
        it broke (often none), so read them now rather than at the next
        scheduled read, and wake the probe loop so "now" is seconds, not the
        30s tick. Not rate-capped like a 429 re-read: a new credential is a
        fresh start, and this happens once per recovery. The probe's provider
        pause and per-Profile backoff still apply."""
        self._usage_recheck_requested[profile_id] = time.monotonic()
        self._usage_recheck_pending.add(profile_id)
        self.usage_recheck_wakeup.set()

    def take_usage_recheck_requests(self) -> set:
        """Drains the pending set for the probe tick. Draining does NOT reset
        the rate-limit clock: a request that was honoured still counts against
        the next one."""
        with self._lock:
            pending = set(self._usage_recheck_pending)
            self._usage_recheck_pending.clear()
            return pending

    def _maybe_request_usage_recheck(self, profile_id: str, observation) -> None:
        """A 429 whose account-level windows are both comfortably below the
        switch threshold is not an account running out — it is something the
        account-level numbers cannot see, and a per-model limit is the likely
        candidate.

        Deliberately narrow: a 429 on an account that IS near its threshold is
        explained by the numbers we already have, and re-reading would tell us
        nothing we do not know."""
        if not isinstance(observation, ShortRateLimit):
            return
        rt = self._runtime.get(profile_id)
        if rt is None:
            return
        if _approaching_usage(rt, datetime.now(timezone.utc)) is not None:
            return   # the account-level numbers already explain this
        self._request_usage_recheck(profile_id)

    def usage_observed_at(self) -> dict:
        """Profile id -> epoch seconds of its last usage reading."""
        with self._lock:
            return dict(self._usage_observed_at)

    def live_agent_counts(self) -> dict:
        """Live branch pins per Profile id, for the Dashboard: how many agents
        (main agents and subagents) each account is serving right now. Needed
        because branch-routed traffic never moves current_profile_id."""
        with self._lock:
            return self._branch_counts()

    def agents_on_account_seconds(self) -> dict:
        """Profile id -> seconds since the longest-serving live agent was
        assigned to it. "Serving for 42m" in the widget: how long this account
        has had agents on it without a break, not how long one request ran.
        Accounts with no live pin are absent."""
        now = _pin_clock()
        cutoff = now - BRANCH_PIN_TTL_SECONDS
        out: dict = {}
        with self._lock:
            for pin in self._branch_pins.values():
                if pin.last_touch > cutoff:
                    age = max(now - pin.created_at, 0.0)
                    out[pin.profile_id] = max(out.get(pin.profile_id, 0.0), age)
        return out

    def branch_pins(self) -> list[dict]:
        """Read-only view for the Dashboard: which branches are pinned where."""
        cutoff = _pin_clock() - BRANCH_PIN_TTL_SECONDS
        with self._lock:
            return [
                {"session_id": key[0], "agent_id": pin.agent_id,
                 "parent_agent_id": pin.parent_agent_id, "profile_id": pin.profile_id,
                 "lane": _lane_label(key[2]) if len(key) > 2 else None}
                for key, pin in self._branch_pins.items() if pin.last_touch > cutoff
            ]

    def _cooldown_seconds(self, profile_id: str, now: datetime) -> Optional[int]:
        """Seconds left on this Profile's cooldown, or None when it is not in
        one. A plain read (the same as the `new_rt` reads in handle())."""
        rt = self._runtime.get(profile_id)
        if rt is None or rt.state != ProfileState.COOLDOWN or rt.cooldown_until is None:
            return None
        return max(0, round((rt.cooldown_until - now).total_seconds()))

    def _failed_request_result(self, trace: Trace, held: Optional[dict],
                               last_network_failure: Optional[tuple]) -> Optional[GatewayResult]:
        """The answer for a request that no account could take after a
        transient failure, or None when it did not fail that way (the caller
        then reports capacity as it always did). The real failure is what the
        client hears — the provider's own final answer, or the network
        failure — never quota or no-profile wording that would mislead."""
        if held is not None:
            activity.record("error", f"{held['profile_name']} — no other account could take the request; "
                                      f"relaying its HTTP {held['status']} answer",
                             meta=trace_meta(rid=trace.request_id, model=trace.model, elapsed_s=trace.elapsed(),
                                             action="final_relay", reason="transient_http_no_alternative",
                                             profile=held["profile_name"], profile_id=held["profile_id"],
                                             status=held["status"], provider_request_id=held["provider_request_id"]))
            body = held["body"]
            return GatewayResult(status=held["status"], headers=held["headers"],
                                  body_chunks=iter([body]) if body else iter(()), profile_id=held["profile_id"])
        if last_network_failure is not None:
            name, exc = last_network_failure
            activity.record("error", f"{name} — no other account could take the request; returning the network failure",
                             meta=trace_meta(rid=trace.request_id, model=trace.model, elapsed_s=trace.elapsed(),
                                             action="final_rejection", reason="unreachable_no_alternative",
                                             profile=name, **failure_fields(exc)))
            return self._network_failure_result(name, exc, pinned=False)
        return None

    @staticmethod
    def _network_failure_result(profile_name: str, exc: BaseException, pinned: bool) -> GatewayResult:
        """The 503 for a request whose upstream could not be reached even after
        retries and with nowhere else to go: names the real failure instead of
        the quota / no-eligible-Profile wording that would mislead."""
        if pinned:
            detail = f"[claude-unlimited] Could not reach Anthropic for the Profile this session is pinned to ({_failure_summary(exc)})."
        else:
            detail = (f"[claude-unlimited] Could not reach Anthropic through {profile_name} "
                      f"({_failure_summary(exc)}), and no other Profile could take the request.")
        return GatewayResult(status=503, headers={}, body_chunks=None, profile_id=None,
                              error="upstream_unreachable", error_detail=detail)

    def _mark_profile_idle(self, profile_id: str) -> None:
        """Moves a Profile out of `_in_flight` and starts its "Used now"
        grace period — call with `self._lock` held. Centralized so every
        exit path (forced-return, rotate-and-continue, or a fully-drained
        response) records the same last-active timestamp; a call site that
        only did `self._in_flight.discard(...)` would make that Profile's
        "Used now" pill vanish instantly instead of fading out like the
        others."""
        self._in_flight.discard(profile_id)
        self._in_flight_since.pop(profile_id, None)
        self._last_active[profile_id] = time.monotonic()

    def _wrap_with_in_flight_clear(self, chunks, profile_id: str):
        """Clears profile_id from self._in_flight once its response is
        fully drained — or, via the same `finally`-under-GeneratorExit
        mechanism _wrap_with_usage_capture relies on (see its own
        docstring), as soon as the client disconnects mid-stream instead of
        staying marked "in use" forever."""
        if chunks is None:
            with self._lock:
                self._mark_profile_idle(profile_id)
            return chunks

        def generator():
            try:
                yield from chunks
            finally:
                with self._lock:
                    self._mark_profile_idle(profile_id)

        return generator()

    def seconds_since_last_activity(self) -> Optional[float]:
        """How long since any Profile last served a request, or None if this
        process has served none yet. Counts a request that is in flight right
        now as zero."""
        with self._lock:
            return self._seconds_since_last_activity_locked()

    def _seconds_since_last_activity_locked(self) -> Optional[float]:
        """The body of seconds_since_last_activity, for callers that already
        hold self._lock — it is a plain Lock, not an RLock, so re-entering it
        from inside the routing critical section would deadlock."""
        now = time.monotonic()
        # A slot older than the cap is a leaked/hung request, not live use;
        # ignore it here too so it can't wedge is_idle (and the updater)
        # forever — the same bound in_flight_ids() applies.
        if any(now - self._in_flight_since.get(pid, now) < self._IN_FLIGHT_MAX_SECONDS
               for pid in self._in_flight):
            return 0.0
        if not self._last_active:
            return None
        return max(0.0, now - max(self._last_active.values()))

    def is_idle(self, minimum_idle_seconds: float) -> bool:
        """True when nothing has used the pool for at least that long.

        Used to hold back anything disruptive — installing an update, then
        restarting — until it cannot interrupt a live Claude Code session.
        A daemon that has served nothing since starting counts as idle."""
        idle_for = self.seconds_since_last_activity()
        return idle_for is None or idle_for >= minimum_idle_seconds

    def serving_now_ids(self) -> set[str]:
        """Profile ids with a request literally open right now.

        in_flight_ids() deliberately also reports a Profile that finished
        within _USED_NOW_GRACE_SECONDS, because the Dashboard's "Used now"
        light must not flicker between polls. That grace makes it useless as
        an "is the pool busy" signal for a script (issue #3), so this is the
        unsmoothed view: live slots only, still bounded by
        _IN_FLIGHT_MAX_SECONDS so a leaked slot cannot pin it forever."""
        now = time.monotonic()
        with self._lock:
            return {pid for pid in self._in_flight
                    if now - self._in_flight_since.get(pid, now) < self._IN_FLIGHT_MAX_SECONDS}

    def in_flight_ids(self) -> set[str]:
        """Profile ids to show as "Used now" — either a request is
        literally being served right now (see self._in_flight's own
        docstring), or one finished within the last _USED_NOW_GRACE_SECONDS.
        The grace period exists because a quick non-streaming call can
        complete well inside the Dashboard's poll interval, making the
        indicator otherwise flicker on and off between ticks (or be missed
        entirely) instead of being reliably visible for a moment after real
        usage."""
        now = time.monotonic()
        with self._lock:
            recent = {pid for pid, ts in self._last_active.items()
                      if now - ts < self._USED_NOW_GRACE_SECONDS}
            # A slot older than the cap is a leaked/hung request, not live use;
            # drop it so it can't pin "Used now" (and is_idle) indefinitely.
            live = {pid for pid in self._in_flight
                    if now - self._in_flight_since.get(pid, now) < self._IN_FLIGHT_MAX_SECONDS}
            return live | recent

    def runtime_snapshot(self) -> dict[str, ProfileRuntime]:
        """Read-only view of live per-Profile Rotation state, synced against
        the current Pool first — safe to call anytime (e.g. from the
        Dashboard's GET /api/profiles), not just from inside handle()."""

        pool = load_pool()
        # Off the caller's thread entirely: these read the keychain (a
        # subprocess on macOS) and can make a token-refresh network call, and
        # a Dashboard or widget poll must never wait for either. A recovered
        # Profile shows up on the next poll, a second later.
        self._schedule_credential_checks(pool)
        with self._lock:
            snapshot = self._sync_snapshot(pool)
            self._runtime = {rt.profile_id: rt for rt in snapshot.profiles}
            return dict(self._runtime)

    def _schedule_credential_checks(self, pool: Pool) -> None:
        """Runs run_credential_checks_now() on a background thread, at most one
        at a time. Never raises into the caller."""
        with self._lock:
            if self._credential_check_running:
                return
            self._credential_check_running = True

        def worker():
            try:
                self.run_credential_checks_now(pool)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._credential_check_running = False

        try:
            threading.Thread(target=worker, daemon=True, name="credential-checks").start()
        except Exception:
            with self._lock:
                self._credential_check_running = False

    def wait_for_credential_checks(self, timeout: float = 5.0) -> bool:
        """Blocks until the background credential-check worker is idle. For
        tests and for a caller that wants the effect before reading state;
        nothing in the request path waits."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._credential_check_running:
                    return True
            time.sleep(0.01)
        return False

    def run_credential_checks_now(self, pool: Optional[Pool] = None) -> None:
        """The proactive/recovery credential refreshes, with NO lock held.

        The gateway lock stays free while the keychain and the provider's token
        endpoint are talked to: holding it across those made every Dashboard
        and widget poll queue behind a refresh (20-45s on a loaded machine).
        Each check has its own per-Profile throttle, so this is a cheap no-op
        on almost every tick.
        """
        pool = pool if pool is not None else load_pool()
        for p in pool.profiles:
            with self._lock:
                rt = self._runtime.get(p.id)
            if rt is None:
                if not p.enabled:
                    continue
                # First sync for this Profile: the preventive check still runs
                # now (a restored Profile can already be near its real
                # expiry), exactly as it did when this lived in _sync_snapshot.
                # ELIGIBLE here only enables the preventive path, never the
                # unconditional recovery one.
                rt = ProfileRuntime(profile_id=p.id, priority=p.priority,
                                    switch_threshold=p.switch_threshold, automatic=p.automatic,
                                    weekly_switch_threshold=p.weekly_switch_threshold,
                                    check_five_hour_limit=(p.kind != "oauth" or p.check_five_hour_limit),
                                    state=ProfileState.ELIGIBLE, kind=p.kind)
            if rt.state == ProfileState.DISABLED or not p.enabled:
                continue
            recovered = None
            try:
                if p.kind == "oauth":
                    recovered = self._maybe_check_oauth_credential(p, rt)
                elif p.kind == "codex":
                    recovered = self._maybe_check_codex_credential(p, rt)
            except Exception:
                recovered = None   # a credential check must never break a poll
            if recovered != ProfileState.ELIGIBLE:
                continue
            with self._lock:
                current = self._runtime.get(p.id)
                if current is not None and current.state == ProfileState.AUTH_INVALID:
                    self._runtime[p.id] = _replace_runtime(current, state=ProfileState.ELIGIBLE)
                    self._queue_recovered_usage_read(p.id)

    @staticmethod
    def _profile_name(pool: Pool, profile_id: str) -> str:
        p = pool.get(profile_id)
        return p.name if p is not None else profile_id

    def _record_credits(self, profile_id: str, credits) -> None:
        """Caller holds self._lock. See router.record_credits."""
        snapshot = PoolSnapshot(profiles=list(self._runtime.values()),
                                current_profile_id=self._current_profile_id)
        updated = record_credits(snapshot, profile_id, credits.has_credits, credits.balance)
        self._runtime = {rt.profile_id: rt for rt in updated.profiles}

    def _observe(self, profile_id: str, observation, now: datetime) -> None:
        snapshot = PoolSnapshot(profiles=list(self._runtime.values()), current_profile_id=self._current_profile_id)
        updated = observe(snapshot, profile_id, observation, now)
        self._runtime = {rt.profile_id: rt for rt in updated.profiles}
        if isinstance(observation, UsageSnapshot):
            self._usage_observed_at[profile_id] = time.time()
