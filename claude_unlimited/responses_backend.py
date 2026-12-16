"""What every OpenAI-Responses-speaking Profile kind has in common, and the one
place where each kind's own details live.

Codex (ChatGPT / OpenAI) and Grok (xAI) both take the Responses API wire
format that openai_translate.py already speaks, so the bridge, the gateway
and the routing code serve both with one code path. What differs is data:
the endpoint, the request headers, how a login is refreshed, which model a
Claude model maps to, and how big that model's context window is. Without
this table that data is a `kind == "codex"` test at every site that needs it,
and a third kind means finding all of them.

`BACKENDS` is keyed by Profile kind, which is also the connector registry's
key (connectors.py marks these kinds `responses_backend=True`). A kind that is
not here is not a Responses-API kind: oauth and api Profiles are proxied
byte-for-byte and never reach any of it.

Behaviour that is genuinely one provider's — Codex's prepaid credits and
per-model buckets, serving the `codex` CLI — stays under that provider's own
name rather than being generalised here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from . import gemini_backend, gemini_models, gpt_windows, openai_login, openai_models, openai_observation, wire_formats
from .observation import Observation

RESPONSES_MAX_REQUEST_BYTES = 50 * 1024 * 1024  # OpenAI's image-input limit; xAI's is unverified, so the same one


def _classify_openai(status_code: int, headers: dict, now, *, error_text=None,
                     period_end=None) -> Observation:
    """The default classifier: OpenAI's rules, which read headers only. The
    extra keywords exist so every backend answers the same call shape; a kind
    that reads its error body (Gemini does) supplies its own classifier."""
    return openai_observation.classify(status_code, headers, now)


@dataclass(frozen=True)
class ResponsesBackend:
    kind: str
    provider: str                 # as shown in messages: "OpenAI"
    login_command: str            # the CLI command that adds/re-authenticates one: "add-codex-account"
    subscription_auth_mode: str   # the Profile.auth_mode of a subscription login
    subscription_url: str         # full /responses URL a subscription login talks to
    api_base_url: str             # default base URL of an api_key Profile of this kind
    usage_provider: str           # usage_probe's provider id for the read-only usage endpoint
    parity_setting: str           # the Settings field holding this kind's editable model map
    # (credential, *, is_subscription, ids, turn_state, turn_index) -> headers
    build_headers: Callable[..., dict]
    # credential -> openai_login.RefreshedTokens; raises OpenAILoginError
    refresh: Callable
    # (requested_claude_model, *, override_model, override_reasoning_effort, parity) -> OpenAIModelTarget
    map_model: Callable
    normalize_parity: Callable
    fallback_models: Callable[[str], list]
    # (model, auth_mode, base_url) -> gpt_windows.WindowInfo
    window_for: Callable
    # (profile, parity) -> the capacity guard's tightest window for the profile
    profile_windows: Callable
    max_request_bytes: int = RESPONSES_MAX_REQUEST_BYTES
    default_wire_format: str = wire_formats.OPENAI_RESPONSES
    # (status, allowlisted lowercase headers, now, *, error_text, period_end) -> Observation.
    # A backend's own error shapes are what say whether an account is spent,
    # rate-limited or rejected, so each kind classifies its own.
    classify: Callable[..., Observation] = _classify_openai


def _codex_headers(cred, *, is_subscription, ids=None, turn_state=None, turn_index=None) -> dict:
    from . import openai_bridge   # the Codex header rules live beside the bridge; lazy, it imports this module

    return openai_bridge._build_headers(cred, is_subscription=is_subscription, ids=ids, turn_state=turn_state)


def _codex_refresh(cred):
    # Through the module attribute at call time, so a test (or a future
    # caller) replacing openai_login.refresh_access_token still takes effect.
    return openai_login.refresh_access_token(cred.refresh_token)


BACKENDS: dict[str, ResponsesBackend] = {
    "codex": ResponsesBackend(
        kind="codex",
        provider="OpenAI",
        login_command="add-codex-account",
        subscription_auth_mode="chatgpt_subscription",
        subscription_url="https://chatgpt.com/backend-api/codex/responses",
        api_base_url="https://api.openai.com/v1",
        usage_provider="openai",
        parity_setting="model_parity",
        build_headers=_codex_headers,
        refresh=_codex_refresh,
        map_model=openai_models.map_model,
        normalize_parity=openai_models.normalize_parity,
        fallback_models=openai_models.fallback_models,
        window_for=gpt_windows.window_for,
        profile_windows=openai_models.codex_profile_windows,
    ),
    "gemini": ResponsesBackend(
        kind="gemini",
        provider="Google",
        login_command="",
        subscription_auth_mode="",
        subscription_url="",
        api_base_url=gemini_backend.API_BASE_URL,
        usage_provider="gemini",
        parity_setting="gemini_model_parity",
        build_headers=gemini_backend.build_headers,
        refresh=gemini_backend.refresh,
        map_model=gemini_models.map_model,
        normalize_parity=gemini_models.normalize_parity,
        fallback_models=gemini_models.fallback_models,
        window_for=gemini_models.window_for,
        profile_windows=gemini_models.profile_windows,
        classify=gemini_backend.classify,
        default_wire_format=wire_formats.GEMINI_GENERATE_CONTENT,
    ),
}


def for_kind(kind: Optional[str]) -> Optional[ResponsesBackend]:
    """The backend a Profile kind is served by, or None for a kind that is not
    a Responses-API kind (oauth, api)."""
    return BACKENDS.get(kind) if kind else None


def get(kind: str) -> ResponsesBackend:
    try:
        return BACKENDS[kind]
    except KeyError:
        raise ValueError(f"{kind!r} is not a Responses-API kind; must be one of {tuple(BACKENDS)}.") from None


def for_profile(profile) -> Optional[ResponsesBackend]:
    return for_kind(getattr(profile, "kind", None))


def parity_for(backend: ResponsesBackend, settings):
    """The raw editable model map this backend reads from Settings."""
    return getattr(settings, backend.parity_setting, None)
