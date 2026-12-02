"""Builds the upstream request for a chosen Profile. Pure, no network I/O.

Kept separate from the socket work in upstream.py so it is fully testable
without a real Anthropic connection.

Protocol details this module depends on:
  - Claude Code embeds `metadata.user_id` in the /v1/messages JSON body as a
    STRING that is itself JSON-encoded and contains an `account_uuid` field
    alongside other fields (e.g. a session id) that must be preserved. It is
    not a bare account uuid string.
  - `x-api-key` carries API-key auth; `Authorization: Bearer` carries OAuth
    and the "bearer" auth_mode.
  - `/v1/oauth/token` calls are relayed upstream untouched: the client
    manages its own token refresh and the daemon must not intercept it.

If the nested body shape isn't found, the body is passed through unrewritten
rather than guessed at. Only a body that matches the expected shape but
fails to re-serialize raises.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional

from . import observation
from .config import Profile

ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION_HEADER = "anthropic-version"
# Largest inbound request body forwarded: room for large Claude Code
# conversations and images, still bounded.
MAX_REQUEST_BODY_BYTES = 128 * 1024 * 1024

# Headers stripped from the inbound (client -> daemon) request before
# forwarding upstream. Anything credential-shaped or hop-by-hop.
_STRIPPED_INBOUND_HEADERS = {
    "authorization",
    "x-api-key",
    "host",
    "connection",
    "content-length",  # recomputed after any body rewrite
    "proxy-connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    # The `claude` CLI sends this and Anthropic honors it, so the response
    # body arrives gzip- or brotli-compressed. The bytes are forwarded
    # either way, but usage_tracking.py's copy needs plain SSE text to
    # parse and this daemon has no Brotli decoder (stdlib only), so a
    # compressed response records no usage at all. Dropping the header
    # costs nothing on a loopback proxy and is allowed by spec: the server
    # then defaults to identity encoding.
    "accept-encoding",
}

# Response headers allowed to reach observation.classify(), and nothing
# else: the response-classification path only ever reads headers, never
# bodies. The rate-limit/quota names come from observation.ALLOWED_HEADERS
# so the two lists cannot drift apart.
RESPONSE_HEADER_ALLOWLIST = observation.ALLOWED_HEADERS + ("content-type",)


class AccountUuidRewriteError(ValueError):
    """Raised rather than forwarding a body that failed to rewrite: sending
    a mismatched account_uuid to Anthropic is worse than refusing."""


@dataclass(frozen=True)
class UpstreamRequest:
    url: str
    method: str
    headers: dict
    body: bytes


def resolve_base_url(profile: Profile) -> str:
    if profile.kind == "oauth":
        return ANTHROPIC_DEFAULT_BASE_URL
    return (profile.base_url or ANTHROPIC_DEFAULT_BASE_URL).rstrip("/")


def _is_messages_path(path: str) -> bool:
    return path.rstrip("/").endswith("/v1/messages")


def build_upstream_request(
    profile: Profile,
    credential: str,
    method: str,
    path: str,
    inbound_headers: dict[str, str],
    inbound_body: bytes,
    *,
    claude_effort: Optional[str] = None,
    parsed: Optional[dict] = None,
) -> UpstreamRequest:
    """`claude_effort`, when given, is written to `output_config.effort` on a
    /v1/messages body for oauth- and api-kind Profiles — the Claude side of a
    parity row's reasoning effort. It is the caller's job (gateway) to resolve
    it against the request's model and the per-model support gate
    (openai_models.claude_effort_for), so this module never guesses and stays
    free of a model-catalogue dependency. None = leave the body untouched."""
    if len(inbound_body) > MAX_REQUEST_BODY_BYTES:
        raise ValueError("request body too large to proxy")

    headers = {k: v for k, v in inbound_headers.items() if k.lower() not in _STRIPPED_INBOUND_HEADERS}

    if profile.kind == "oauth":
        headers["Authorization"] = f"Bearer {credential}"
    elif profile.auth_mode == "bearer":
        headers["Authorization"] = f"Bearer {credential}"
    else:
        headers["x-api-key"] = credential

    body = inbound_body
    need_uuid = (profile.kind == "oauth" and bool(profile.account_uuid)
                 and _is_messages_path(path) and bool(inbound_body))
    need_effort = (bool(claude_effort) and profile.kind in ("oauth", "api")
                   and _is_messages_path(path) and bool(inbound_body))
    if need_uuid or need_effort:
        body = _rewrite_messages_body(
            inbound_body,
            account_uuid=profile.account_uuid if need_uuid else None,
            claude_effort=claude_effort if need_effort else None,
            parsed=parsed,
        )

    if body is not inbound_body:
        headers["Content-Length"] = str(len(body))

    base_url = resolve_base_url(profile)
    return UpstreamRequest(url=f"{base_url}{path}", method=method, headers=headers, body=body)


def _rewrite_messages_body(
    body: bytes,
    *,
    account_uuid: Optional[str] = None,
    claude_effort: Optional[str] = None,
    parsed: Optional[dict] = None,
) -> bytes:
    """Apply account_uuid rewrite and/or output_config.effort injection in a
    single JSON pass (reusing `parsed` when the caller already decoded the
    body, and re-serializing at most once — never if nothing changed)."""
    if parsed is None:
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return body
    if not isinstance(parsed, dict):
        return body

    work: Optional[dict] = None
    uuid_rewritten = False

    if account_uuid:
        metadata = parsed.get("metadata")
        user_id_raw = metadata.get("user_id") if isinstance(metadata, dict) else None
        if isinstance(user_id_raw, str):
            try:
                user_id_obj = json.loads(user_id_raw)
            except json.JSONDecodeError:
                user_id_obj = None
            if isinstance(user_id_obj, dict) and "account_uuid" in user_id_obj:
                if user_id_obj["account_uuid"] != account_uuid:
                    work = dict(parsed)
                    meta_copy = dict(metadata)
                    uid_copy = dict(user_id_obj)
                    uid_copy["account_uuid"] = account_uuid
                    try:
                        meta_copy["user_id"] = json.dumps(uid_copy)
                    except (TypeError, ValueError) as exc:
                        raise AccountUuidRewriteError(
                            f"Failed to re-serialize body after account_uuid rewrite: {exc}") from exc
                    work["metadata"] = meta_copy
                    uuid_rewritten = True

    if claude_effort:
        src = work if work is not None else parsed
        existing_oc = src.get("output_config")
        if not (isinstance(existing_oc, dict) and existing_oc.get("effort") == claude_effort):
            if work is None:
                work = dict(parsed)
            oc_copy = dict(existing_oc) if isinstance(existing_oc, dict) else {}
            oc_copy["effort"] = claude_effort
            work["output_config"] = oc_copy

    if work is None:
        return body

    try:
        return json.dumps(work, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        if uuid_rewritten:
            raise AccountUuidRewriteError(
                f"Failed to re-serialize body after account_uuid rewrite: {exc}") from exc
        return body


def _inject_output_effort(body: bytes, effort: str, *, parsed: Optional[dict] = None) -> bytes:
    """Set `output_config.effort` on a Messages request, MERGING into any
    existing output_config (never clobbering a structured-output config). The
    body is passed through untouched if it isn't a JSON object or can't be
    re-serialized — a reasoning-effort nicety must never fail a real request."""
    return _rewrite_messages_body(body, claude_effort=effort, parsed=parsed)


def _rewrite_account_uuid(body: bytes, account_uuid: str, *, parsed: Optional[dict] = None) -> bytes:
    return _rewrite_messages_body(body, account_uuid=account_uuid, parsed=parsed)


def request_model(body: bytes, *, parsed: Optional[dict] = None) -> Optional[str]:
    """The body's top-level "model" field, or None if the body isn't a JSON
    object with a string one. gateway.py uses it to decide whether a
    fallback-to-default-model retry is possible for this request."""
    if parsed is None:
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
    if not isinstance(parsed, dict):
        return None
    model = parsed.get("model")
    return model if isinstance(model, str) else None


def rewrite_model(body: bytes, model: str, *, parsed: Optional[dict] = None) -> bytes:
    """Swaps the body's top-level "model" field for `model`.

    Backs an api-kind Profile's default_model fallback: a request for a
    model that Profile's key has no access to is retried once with the
    Profile's configured default, instead of surfacing a misleading "needs
    re-authentication" (see gateway.py's _maybe_retry_with_default_model)."""
    if parsed is None:
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return body
    if not isinstance(parsed, dict) or "model" not in parsed:
        return body
    work = dict(parsed)
    work["model"] = model
    return json.dumps(work, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def filter_response_headers(headers: dict[str, str]) -> dict[str, str]:
    lower = {k.lower(): v for k, v in headers.items()}
    return {k: lower[k] for k in RESPONSE_HEADER_ALLOWLIST if k in lower}
