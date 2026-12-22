"""Tests for claude_unlimited.gemini_backend."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from claude_unlimited import gemini_backend, openai_credential, openai_login
from claude_unlimited.observation import AuthInvalid, ProviderUnavailable, ShortRateLimit, Unknown


def test_build_headers_uses_x_goog_api_key():
    cred = openai_credential.StoredOpenAICredential(
        access_token="AIza-test-key-12345", refresh_token=None, account_id=None
    )
    headers = gemini_backend.build_headers(cred)
    assert headers["x-goog-api-key"] == "AIza-test-key-12345"
    assert headers["Content-Type"] == "application/json"
    assert headers["Accept"] == "text/event-stream"
    assert "Authorization" not in headers


def test_refresh_raises_openai_login_error():
    cred = openai_credential.StoredOpenAICredential(
        access_token="AIza-test-key-12345", refresh_token=None, account_id=None
    )
    with pytest.raises(openai_login.OpenAILoginError):
        gemini_backend.refresh(cred)


def test_classify_maps_status_codes_to_observations():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    assert isinstance(gemini_backend.classify(200, {}, now), Unknown)
    assert isinstance(gemini_backend.classify(401, {}, now), AuthInvalid)
    assert isinstance(
        gemini_backend.classify(403, {}, now, error_text='{"error":{"status":"PERMISSION_DENIED"}}'),
        AuthInvalid,
    )
    assert isinstance(
        gemini_backend.classify(400, {}, now, error_text='{"error":{"message":"API key not valid"}}'),
        AuthInvalid,
    )
    rl = gemini_backend.classify(429, {"retry-after": "12"}, now)
    assert isinstance(rl, ShortRateLimit)
    assert rl.retry_after_seconds == 12.0

    unavail = gemini_backend.classify(503, {"retry-after": "5"}, now)
    assert isinstance(unavail, ProviderUnavailable)
    assert unavail.retry_after_seconds == 5.0
    assert isinstance(gemini_backend.classify(529, {}, now), ProviderUnavailable)
    assert isinstance(gemini_backend.classify(500, {}, now), ProviderUnavailable)
