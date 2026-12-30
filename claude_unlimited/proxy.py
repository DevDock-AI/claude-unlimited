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
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

from . import activity, observation, responses_backend
from .config import Profile

ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION_HEADER = "anthropic-version"

# Largest request body each kind of Profile's upstream accepts, so the daemon
# rejects exactly what the provider would and nothing it would take.
#   - Anthropic Messages API (oauth, and api Profiles, whose base_url is an
#     Anthropic-compatible endpoint): 32 MB. Anthropic's "Request size
#     limits" table; over it the API answers 413 request_too_large. A
#     gateway's own limit, if lower, is enforced by that gateway and relayed
#     back unchanged.
#   - Codex / OpenAI Responses (codex): 50 MB total payload per request, per
#     OpenAI's image-input requirements. The Anthropic body is translated
#     roughly 1:1 (base64 stays base64), so the inbound size is the measure.
# 1024-based on purpose: "32 MB" is not specified to the byte, and a body that
# slips under this cap but over the real one is refused by the provider with
# its own 413, which is relayed. The reverse (cap below the real limit) is
# what kills sessions, so round up.
MESSAGES_MAX_REQUEST_BYTES = 32 * 1024 * 1024
CODEX_MAX_REQUEST_BYTES = responses_backend.RESPONSES_MAX_REQUEST_BYTES
# Above this the daemon will not even buffer a body (Content-Length is
# refused up front, before a Profile is chosen): 256 MB is Anthropic's largest
# endpoint (the Batch API), so nothing a Profile could take is larger. It is
# deliberately well above the per-Profile limits: ECO compaction can shrink a
# text-heavy body, and the per-Profile check runs on what would actually be
# sent.
MAX_REQUEST_BYTES = 256 * 1024 * 1024

# The status and body Anthropic itself returns for an oversized request:
# HTTP 413, error.type "request_too_large". Claude Code recognises exactly
# this shape and recovers (strips images/documents, compacts) instead of
# ending the session, so it must not be paraphrased.
REQUEST_TOO_LARGE_STATUS = 413
REQUEST_TOO_LARGE_BODY = {
    "type": "error",
    "error": {"type": "request_too_large",
              "message": "Request exceeds the maximum allowed number of bytes."},
}


class RequestTooLarge(ValueError):
    """The inbound body exceeds what this Profile's upstream accepts. A
    ValueError so older `except ValueError` callers still treat it as a
    structurally invalid request; callers that can answer precisely catch
    this first and return REQUEST_TOO_LARGE_STATUS."""


def max_request_bytes(profile: Profile) -> int:
    """The largest request body this Profile's upstream accepts."""
    backend = responses_backend.for_profile(profile)
    return backend.max_request_bytes if backend else MESSAGES_MAX_REQUEST_BYTES


def check_request_size(profile: Profile, body: bytes) -> None:
    """Raises RequestTooLarge if `body` is over this Profile's upstream limit."""
    limit = max_request_bytes(profile)
    if len(body) > limit:
        raise RequestTooLarge(f"request body is {len(body)} bytes; limit is {limit}")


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
    # A browser's or another proxy's credentials are for this daemon, never
    # for a provider.
    "cookie",
    "proxy-authorization",
    # Our own marker (project_attribution.APP_SESSION_HEADER), read here and
    # no provider's business.
    "x-claude-unlimited-session",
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
    # Plain http may be used. Only an API profile's own Base URL qualifies
    # (net_scope); an OAuth request always goes to Anthropic over https.
    allow_http: bool = False


def resolve_base_url(profile: Profile) -> str:
    if profile.kind == "oauth":
        return ANTHROPIC_DEFAULT_BASE_URL
    return (profile.base_url or ANTHROPIC_DEFAULT_BASE_URL).rstrip("/")


def goes_past_anthropic(profile: Profile) -> bool:
    """An api Profile whose Base URL is another company's or the user's own
    server, so what Claude Code puts into a request for Anthropic is of no
    use there."""
    if profile.kind != "api" or not profile.base_url:
        return False
    host = (urlsplit(profile.base_url).hostname or "").lower()
    return host != "anthropic.com" and not host.endswith(".anthropic.com")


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
) -> UpstreamRequest:
    """`claude_effort`, when given, is written to `output_config.effort` on a
    /v1/messages body for oauth- and api-kind Profiles — the Claude side of a
    parity row's reasoning effort. It is the caller's job (gateway) to resolve
    it against the request's model and the per-model support gate
    (openai_models.claude_effort_for), so this module never guesses and stays
    free of a model-catalogue dependency. None = leave the body untouched."""
    check_request_size(profile, inbound_body)

    headers = {k: v for k, v in inbound_headers.items() if k.lower() not in _STRIPPED_INBOUND_HEADERS}

    if profile.kind == "oauth":
        headers["Authorization"] = f"Bearer {credential}"
    elif profile.auth_mode == "bearer":
        headers["Authorization"] = f"Bearer {credential}"
    else:
        headers["x-api-key"] = credential

    body = inbound_body
    if urlsplit(resolve_base_url(profile)).hostname == "api.anthropic.com" and _is_messages_path(path):
        body = _drop_unsigned_thinking(body)
    if profile.kind == "oauth" and profile.account_uuid and _is_messages_path(path) and inbound_body:
        body = _rewrite_account_uuid(body, profile.account_uuid)
    if goes_past_anthropic(profile):
        body = _drop_account_and_device_id(body)
    if claude_effort and profile.kind in ("oauth", "api") and _is_messages_path(path) and body:
        body = _inject_output_effort(body, claude_effort)
    cap = getattr(profile, "max_output_tokens", None)
    if cap and profile.kind == "api" and _is_messages_path(path) and body:
        body = _cap_max_tokens(body, cap)

    if body is not inbound_body:
        headers["Content-Length"] = str(len(body))

    base_url = resolve_base_url(profile)
    url = f"{base_url}{path}"
    # The request target is client input. Without a leading "/" it joins onto
    # the host ("@evil.example/..." or ".evil.example/...") and the account's
    # credential would be sent there.
    base, joined = urlsplit(base_url), urlsplit(url)
    if not path.startswith("/") or (joined.scheme, joined.hostname, joined.port) != (base.scheme, base.hostname,
                                                                                     base.port):
        activity.record("error", "Request refused: target outside the Profile's host", meta=repr(path[:200]))
        raise ValueError("the request target must be a path on the Profile's own host")
    return UpstreamRequest(url=url, method=method, headers=headers, body=body,
                           allow_http=profile.kind == "api")


def _inject_output_effort(body: bytes, effort: str) -> bytes:
    """Set `output_config.effort` on a Messages request, MERGING into any
    existing output_config (never clobbering a structured-output config). The
    body is passed through untouched if it isn't a JSON object or can't be
    re-serialized — a reasoning-effort nicety must never fail a real request."""
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    if not isinstance(parsed, dict):
        return body
    output_config = parsed.get("output_config")
    if not isinstance(output_config, dict):
        output_config = {}
    output_config["effort"] = effort
    parsed["output_config"] = output_config
    try:
        return json.dumps(parsed).encode("utf-8")
    except (TypeError, ValueError):
        return body


# The smallest thinking budget_tokens the Messages API accepts.
_MIN_THINKING_BUDGET = 1024


def _cap_max_tokens(body: bytes, cap: int) -> bytes:
    """Lower a Messages request's max_tokens to an api Profile's
    max_output_tokens. Thinking is counted in max_tokens, so its budget is
    lowered to half of the new value, which leaves the other half for the
    answer; when that is under the API's minimum, thinking is left out. A
    body that already asks for no more, or is not a JSON object, is returned
    as it came."""
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    if not isinstance(parsed, dict):
        return body
    requested = parsed.get("max_tokens")
    if isinstance(requested, bool) or not isinstance(requested, int) or requested <= cap:
        return body
    parsed["max_tokens"] = cap
    thinking = parsed.get("thinking")
    budget = thinking.get("budget_tokens") if isinstance(thinking, dict) else None
    if isinstance(budget, int) and not isinstance(budget, bool) and budget > cap // 2:
        if cap // 2 >= _MIN_THINKING_BUDGET:
            thinking["budget_tokens"] = cap // 2
        else:
            del parsed["thinking"]
    return json.dumps(parsed).encode("utf-8")


def _rewrite_account_uuid(body: bytes, account_uuid: str) -> bytes:
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        # Not JSON, so nothing to rewrite. Deliberately not an error: some
        # requests have no body worth touching.
        return body

    if not isinstance(parsed, dict):
        return body

    metadata = parsed.get("metadata")
    if not isinstance(metadata, dict):
        return body

    user_id_raw = metadata.get("user_id")
    if not isinstance(user_id_raw, str):
        # Shape doesn't match the expected one; pass through unrewritten
        # rather than guessing (see module docstring).
        return body

    try:
        user_id_obj = json.loads(user_id_raw)
    except json.JSONDecodeError:
        return body

    if not isinstance(user_id_obj, dict) or "account_uuid" not in user_id_obj:
        return body

    # Preserve every other field in the nested object (e.g. a session id);
    # only the account_uuid value changes.
    user_id_obj["account_uuid"] = account_uuid
    try:
        metadata["user_id"] = json.dumps(user_id_obj)
        return json.dumps(parsed).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise AccountUuidRewriteError(f"Failed to re-serialize body after account_uuid rewrite: {exc}") from exc


def _drop_account_and_device_id(body: bytes) -> bytes:
    """`metadata.user_id` without `account_uuid` and `device_id`. Claude Code
    puts them there for Anthropic; another provider could link requests to one
    account or machine with them. The session id is random and stays. Any other
    form of user_id is passed on as it came."""
    if b"account_uuid" not in body and b"device_id" not in body:
        return body
    try:
        parsed = json.loads(body)
        user_id = json.loads(parsed["metadata"]["user_id"])
    except (ValueError, KeyError, TypeError, RecursionError):
        return body
    if not isinstance(user_id, dict) or not {"account_uuid", "device_id"} & user_id.keys():
        return body
    parsed["metadata"]["user_id"] = json.dumps({k: v for k, v in user_id.items() if k not in ("account_uuid", "device_id")})
    return json.dumps(parsed).encode("utf-8")


def request_model(body: bytes) -> Optional[str]:
    """The body's top-level "model" field, or None if the body isn't a JSON
    object with a string one. gateway.py uses it to decide whether a
    fallback-to-default-model retry is possible for this request."""
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    model = parsed.get("model")
    return model if isinstance(model, str) else None


def rewrite_model(body: bytes, model: str) -> bytes:
    """Swaps the body's top-level "model" field for `model`.

    Backs an api-kind Profile's default_model fallback: a request for a
    model that Profile's key has no access to is retried once with the
    Profile's configured default, instead of surfacing a misleading "needs
    re-authentication" (see gateway.py's _maybe_retry_with_default_model)."""
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    if not isinstance(parsed, dict) or "model" not in parsed:
        return body
    parsed["model"] = model
    return json.dumps(parsed).encode("utf-8")


def filter_response_headers(headers: dict[str, str]) -> dict[str, str]:
    lower = {k.lower(): v for k, v in headers.items()}
    return {k: lower[k] for k in RESPONSE_HEADER_ALLOWLIST if k in lower}


def _drop_unsigned_thinking(body: bytes) -> bytes:
    """Remove thinking blocks without a signature from the history.

    An Anthropic-compatible endpoint can answer with thinking it does not
    sign. The client replays it, and once the session moves to a Claude
    account Anthropic refuses the whole request over it, on every turn. It
    takes no block without a signature, so nothing usable is lost, not even in
    an active tool turn. A signature that is there is opaque and stays (see
    retry_without_rejected_thinking).

    A message with nothing else in it goes too. Fails open: a body that will
    not parse, or has no such block, goes out exactly as it came in."""
    if b'"thinking"' not in body:
        return body
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    messages = parsed.get("messages") if isinstance(parsed, dict) else None
    if not isinstance(messages, list):
        return body

    changed = False
    kept_messages = []
    for i, message in enumerate(messages):
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            kept = [b for b in content if not (isinstance(b, dict) and b.get("type") == "thinking"
                                               and not b.get("signature"))]
            if len(kept) != len(content):
                changed = True
                if not kept:
                    # Anthropic also refuses a system message that a user message follows directly.
                    around = kept_messages[-1:] + messages[i + 1:i + 2]
                    if [m.get("role") for m in around if isinstance(m, dict)] != ["system", "user"]:
                        continue
                    kept = [{"type": "text", "text": "(no answer)"}]
                message = {**message, "content": kept}
        kept_messages.append(message)
    if not changed:
        return body
    parsed["messages"] = kept_messages
    return json.dumps(parsed).encode("utf-8")


def retry_without_rejected_thinking(
    req: UpstreamRequest, status: int, error_body: bytes,
) -> Optional[UpstreamRequest]:
    """Build a request-only recovery after an exact Anthropic signature rejection.

    Signatures are opaque; their length or encoding cannot identify their
    producer. Never preemptively rewrite them. After Anthropic explicitly
    rejects a historical block, omit thinking from completed turns only
    (the documented optional history boundary). Active thinking and redacted
    blocks must round-trip unchanged, including during tool-use turns.
    Nothing is converted into visible text, and no saved history is edited.
    The caller may send this ONCE, before relaying any response to the client;
    it must not recursively apply recovery to a second rejection.
    """
    parts = urlsplit(req.url)
    if (status != 400 or req.method.upper() != "POST"
            or parts.scheme != "https" or parts.hostname != "api.anthropic.com"
            or parts.path.rstrip("/") != "/v1/messages"
            or len(error_body) > 65536):
        return None
    try:
        error = json.loads(error_body)
        parsed = json.loads(req.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(error, dict) or not isinstance(parsed, dict):
        return None
    detail = error.get("error")
    if (error.get("type") != "error" or not isinstance(detail, dict)
            or detail.get("type") != "invalid_request_error"):
        return None
    message = detail.get("message")
    if not isinstance(message, str):
        return None
    # Accept only the concrete field-addressed error, never an arbitrary 400
    # mentioning thinking/signatures or a tool/schema error with similar text.
    match = re.fullmatch(
        r"messages\.(\d{1,9})\.content\.(\d{1,9}): Invalid [`']?signature[`']? in [`']?thinking[`']? block\.?",
        message,
    )
    if match is None:
        return None
    model = parsed.get("model")
    messages = parsed.get("messages")
    if (not isinstance(model, str) or not model.startswith("claude-")
            or not isinstance(messages, list)):
        return None
    message_index, block_index = map(int, match.groups())
    if message_index >= len(messages):
        return None
    target = messages[message_index]
    if not isinstance(target, dict) or target.get("role") != "assistant":
        return None
    content = target.get("content")
    if not isinstance(content, list) or block_index >= len(content):
        return None
    block = content[block_index]
    if (not isinstance(block, dict) or block.get("type") != "thinking"
            or not isinstance(block.get("signature"), str) or not block["signature"]):
        return None
    # A later user message without tool results closes the old assistant turn.
    # Tool-result messages continue the same turn and do not permit omission.
    def begins_new_turn(item):
        if not isinstance(item, dict) or item.get("role") != "user":
            return False
        value = item.get("content")
        if isinstance(value, str):
            return bool(value.strip())
        return (isinstance(value, list) and bool(value)
                and all(isinstance(b, dict) and b.get("type") != "tool_result" for b in value))

    boundaries = [i for i, item in enumerate(messages) if begins_new_turn(item)]
    if not boundaries or message_index >= boundaries[-1]:
        return None
    boundary = boundaries[-1]
    # Removing the prefix could invalidate preserved thinking in the active
    # turn. Refuse rather than alter that turn or break a signed tool loop.
    for item in messages[boundary:]:
        if isinstance(item, dict) and isinstance(item.get("content"), list):
            if any(isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking")
                   for b in item["content"]):
                return None
    for item in messages[:boundary]:
        if not isinstance(item, dict) or item.get("role") != "assistant":
            continue
        blocks = item.get("content")
        if not isinstance(blocks, list):
            continue
        remaining = [b for b in blocks if not (isinstance(b, dict)
                     and b.get("type") in ("thinking", "redacted_thinking"))]
        if len(remaining) == len(blocks):
            continue
        # Do not invent a replacement message or drop a whole turn when a
        # historical message consists entirely of thinking.
        if not remaining:
            return None
        item["content"] = remaining
    body = json.dumps(parsed).encode("utf-8")
    headers = {k: v for k, v in req.headers.items() if k.lower() != "content-length"}
    headers["Content-Length"] = str(len(body))
    return UpstreamRequest(url=req.url, method=req.method, headers=headers, body=body)
