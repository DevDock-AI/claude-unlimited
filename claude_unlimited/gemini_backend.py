"""Google Gemini (Google AI Studio) backend helpers: endpoint, headers, and
response classification into the shared Observation union.

Stdlib only; uses `x-goog-api-key` header auth and never passes the API key
in the request URL.
"""

from __future__ import annotations

import math
import re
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


# A 403 about the key or its project as a whole. Checked before the model
# wording: these can name a model too.
_KEY_WIDE_403_MARKERS = (
    "api key", "api_key_", "unregistered callers", "service_disabled", "has not been used in project",
    "consumer_", "billing", "suspended", "denied access", "unauthenticated",
)
_NAMES_A_MODEL = re.compile(r"\bmodels?\b", re.IGNORECASE)


def refuses_only_the_model(status_code: int, error_text: Optional[str]) -> bool:
    """Whether a 403 means "this key may not use that model" rather than a bad
    key. Google answers PERMISSION_DENIED for both; only the text differs, so
    anything that does not name a model counts against the key."""
    text = (error_text or "").lower()
    return (status_code == 403 and bool(_NAMES_A_MODEL.search(text))
            and not any(marker in text for marker in _KEY_WIDE_403_MARKERS))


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
        if refuses_only_the_model(status_code, error_text):
            return Unknown(status_code=status_code)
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
