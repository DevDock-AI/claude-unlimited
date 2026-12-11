"""Google Gemini (Google AI Studio) backend helpers: endpoint, headers, and
response classification into the shared Observation union.

Stdlib only; uses `x-goog-api-key` header auth and never passes the API key
in the request URL.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Optional

from . import openai_credential, openai_login
from .observation import (
    AuthInvalid,
    Observation,
    ProviderUnavailable,
    ShortRateLimit,
    Unknown,
)

API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

_AUTH_ERROR_MARKERS = (
    "api_key_invalid",
    "api key not valid",
    "api key expired",
    "invalid api key",
    "permission_denied",
    "unauthenticated",
)


def build_headers(
    cred: openai_credential.StoredOpenAICredential,
    *,
    is_subscription: bool = False,
    ids=None,
    turn_state=None,
    turn_index: Optional[int] = None,
) -> dict[str, str]:
    """Request headers for Gemini generateContent / streamGenerateContent."""
    return {
        "x-goog-api-key": cred.access_token,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }


def refresh(cred: openai_credential.StoredOpenAICredential) -> "openai_login.RefreshedTokens":
    """Gemini API-key profiles do not use OAuth refresh."""
    raise openai_login.OpenAILoginError("Gemini API key profiles do not use OAuth refresh.")


def _number(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def classify(
    status_code: int,
    headers: dict,
    now: datetime,
    *,
    error_text: Optional[str] = None,
    period_end: Optional[datetime] = None,
) -> Observation:
    """Classify a Gemini HTTP response into an Observation."""
    text = (error_text or "").lower()
    if status_code == 401:
        return AuthInvalid()
    if status_code == 403:
        if not text or any(marker in text for marker in _AUTH_ERROR_MARKERS) or "api key" in text:
            return AuthInvalid()
        return Unknown(status_code=status_code)
    if status_code == 400 and any(
        marker in text for marker in ("api_key_invalid", "api key not valid", "api key expired")
    ):
        return AuthInvalid()
    if status_code == 429:
        return ShortRateLimit(retry_after_seconds=_number(headers.get("retry-after")))
    if status_code in (500, 502, 503, 504, 529):
        return ProviderUnavailable(retry_after_seconds=_number(headers.get("retry-after")))
    return Unknown(status_code=status_code)
