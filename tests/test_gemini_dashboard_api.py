"""Integration tests for Gemini profile lifecycle, bridge, connection test, and settings API."""

from __future__ import annotations

import json
import urllib.request
from unittest.mock import MagicMock

import pytest

from claude_unlimited import (
    codex_state,
    config,
    connection_test,
    daemon,
    openai_bridge,
    profiles as profile_repo,
    secret_store,
)
from claude_unlimited.openai_translate import assemble_message_from_sse


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    tokens: dict[str, str] = {}
    monkeypatch.setattr(secret_store, "set_token", lambda pid, val: tokens.__setitem__(pid, val))
    monkeypatch.setattr(secret_store, "get_token", lambda pid: tokens[pid])
    monkeypatch.setattr(secret_store, "delete_token", lambda pid: tokens.pop(pid, None))
    codex_state.clear()
    openai_bridge.forget_model_substitutions()
    return tokens


def test_gemini_profile_create_update_and_effort_validation(isolated_env):
    p = profile_repo.create_profile(
        name="My Gemini",
        kind="gemini",
        credential="AIza-test-key-99999",
        auth_mode="api_key",
        codex_model="gemini-4-neon",
        codex_reasoning_effort="high",
    )
    assert p.kind == "gemini"
    assert p.auth_mode == "api_key"

    with pytest.raises(profile_repo.ValidationError):
        profile_repo.create_profile(
            name="Bad Effort",
            kind="gemini",
            credential="AIza-test-key-99999",
            auth_mode="api_key",
            codex_reasoning_effort="xhigh",
        )

    with pytest.raises(profile_repo.ValidationError):
        profile_repo.create_profile(
            name="Bad Mode",
            kind="gemini",
            credential="AIza-test-key-99999",
            auth_mode="grok_subscription",
        )


def test_gemini_settings_parity_roundtrip(isolated_env):
    updated = config.update_settings(
        gemini_model_parity=[
            {"claude_model": "claude-opus-5-5", "model": "gemini-4-carbon", "effort": "high"},
        ]
    )
    assert updated.gemini_model_parity == [
        {"claude_model": "claude-opus-5-5", "model": "gemini-4-carbon", "effort": "high"},
    ]
    reloaded = config.load_pool().settings
    assert reloaded.gemini_model_parity == updated.gemini_model_parity

    with pytest.raises(ValueError):
        config.update_settings(
            gemini_model_parity=[
                {"claude_model": "claude-opus-5-5", "model": "gemini-4-carbon", "effort": "xhigh"},
            ]
        )


def test_openai_bridge_runs_gemini_with_alt_sse_and_x_goog_api_key(isolated_env, monkeypatch):
    p = profile_repo.create_profile(
        name="Gemini Live",
        kind="gemini",
        credential="AIza-live-secret-key",
        auth_mode="api_key",
    )
    captured = {}

    class _FakeResp:
        status = 200

        def __init__(self):
            frame = json.dumps({
                "modelVersion": "gemini-4-hydrogen",
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": "Hello from Gemini"}]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 4},
            })
            self._chunks = [f"data: {frame}\n\n".encode("utf-8"), b""]

        def getheaders(self):
            return [("Content-Type", "text/event-stream")]

        def read1(self, _n):
            return self._chunks.pop(0) if self._chunks else b""

    class _FakeConn:
        def __init__(self, host, port, timeout=None):
            captured["host"] = host
            captured["port"] = port

        def request(self, method, target, body=None, headers=None):
            captured["method"] = method
            captured["target"] = target
            captured["body"] = json.loads(body.decode("utf-8"))
            captured["headers"] = dict(headers or {})

        def getresponse(self):
            return _FakeResp()

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr(openai_bridge.http.client, "HTTPSConnection", _FakeConn)

    req_body = json.dumps({
        "model": "claude-sonnet-5-5",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
    }).encode("utf-8")

    result = openai_bridge.run(p, "AIza-live-secret-key", req_body)
    assert result.status == 200
    msg = assemble_message_from_sse(result.body_chunks)
    assert msg["content"] == [{"type": "text", "text": "Hello from Gemini"}]
    assert captured["host"] == "generativelanguage.googleapis.com"
    assert captured["target"] == "/v1beta/models/gemini-4-hydrogen:streamGenerateContent?alt=sse"
    assert captured["headers"]["x-goog-api-key"] == "AIza-live-secret-key"
    assert "AIza-live-secret-key" not in captured["target"]
    assert captured["closed"] is True


def test_connection_test_supports_gemini_profile(isolated_env, monkeypatch):
    p = profile_repo.create_profile(
        name="Gemini Probe",
        kind="gemini",
        credential="AIza-probe-key-12345",
        auth_mode="api_key",
    )
    connection_test._last_test_at.clear()
    fake_result = openai_bridge.OpenAIBridgeResult(
        status=200,
        headers={"content-type": "text/event-stream"},
        body_chunks=iter([b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"]),
    )
    mock_run = MagicMock(return_value=fake_result)
    monkeypatch.setattr(openai_bridge, "run", mock_run)

    res = connection_test.test_connection(p.id)
    assert res["ok"] is True
    assert res["status"] == 200
    assert mock_run.called


def test_daemon_gemini_model_map_endpoint(isolated_env):
    server = daemon._DaemonHTTPServer(("127.0.0.1", 0), daemon._DashboardHandler)
    port = server.server_address[1]
    import threading

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/gemini/model-map") as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
        assert len(data["mapping"]) == 4
        assert data["reasoning_efforts"] == ["low", "medium", "high"]
        ids = [m["id"] for m in data["selectable_models"]]
        assert "gemini-4-carbon" in ids
        assert "gemini-2.5-flash" not in ids      # deprecated upstream
    finally:
        server.shutdown()
        server.server_close()


def test_the_gateway_serves_gemini_from_its_own_parity_not_the_codex_one(isolated_env, monkeypatch):
    """The parity a request is served from is the backend's own setting.

    Regression: both gateway call sites passed settings.model_parity, so with a
    saved Codex row for the requested Claude model the Gemini request would be
    sent to Google carrying a gpt-* model id.
    """
    from claude_unlimited.gateway import Gateway

    profile_repo.create_profile(
        name="Gemini Live",
        kind="gemini",
        credential="AIza-live-secret-key",
        auth_mode="api_key",
    )
    config.update_settings(
        model_parity=[{"claude_model": "claude-sonnet-5-5", "model": "gpt-5.6-sol"}],
        gemini_model_parity=[{"claude_model": "claude-sonnet-5-5", "model": "gemini-4-carbon",
                              "effort": "high"}],
    )
    captured = {}

    class _FakeResp:
        status = 200

        def __init__(self):
            frame = json.dumps({
                "modelVersion": "gemini-4-carbon",
                "candidates": [{"content": {"role": "model", "parts": [{"text": "hi"}]},
                                "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1},
            })
            self._chunks = [f"data: {frame}\n\n".encode("utf-8"), b""]

        def getheaders(self):
            return [("Content-Type", "text/event-stream")]

        def read1(self, _n):
            return self._chunks.pop(0) if self._chunks else b""

    class _FakeConn:
        def __init__(self, host, port, timeout=None):
            pass

        def request(self, method, target, body=None, headers=None):
            captured["target"] = target
            captured["body"] = json.loads(body.decode("utf-8"))

        def getresponse(self):
            return _FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(openai_bridge.http.client, "HTTPSConnection", _FakeConn)

    body = json.dumps({"model": "claude-sonnet-5-5", "max_tokens": 32,
                       "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
    result = Gateway().handle("POST", "/v1/messages", {}, body)
    assert result.status == 200, result
    assert "gemini-4-carbon" in captured["target"]
    assert "gpt-" not in captured["target"]
    # generateContent carries the model in the URL, not the body; what matters
    # is that no Codex id leaked into either.
    assert "gpt-" not in json.dumps(captured["body"])


def test_a_token_budget_covers_a_gemini_key_not_only_kind_api(isolated_env):
    """A per-token key must respect its own budget, whatever its kind is."""
    from claude_unlimited import gateway as gateway_module

    profile_repo.create_profile(
        name="Gemini budgeted",
        kind="gemini",
        credential="AIza-budget-key-12345",
        auth_mode="api_key",
        token_threshold=1000,
    )
    assert gateway_module._bills_per_token(config.load_pool().profiles[0]) is True


def test_a_gemini_key_reaches_the_router_as_a_per_token_key(isolated_env):
    """router.py never sees a Profile, so the gateway has to carry the fact
    across as per_token. Without it distribute mode weighed the key like a
    subscription with a full week left, which is the bug the reviewer measured
    at 0.595 against 0.1 for an api key."""
    from claude_unlimited.gateway import Gateway

    created = profile_repo.create_profile(name="Gemini key", kind="gemini",
                                          credential="AIza-per-token-key-12345", auth_mode="api_key")
    gw = Gateway()
    for _ in range(3):          # _sync_snapshot rebuilds the runtime every tick
        gw.runtime_snapshot()
        assert gw._runtime[created.id].per_token is True


def test_a_claude_subscription_is_not_per_token_despite_its_default_auth_mode(isolated_env):
    # Profile.auth_mode defaults to "api_key" for every kind, so reading it
    # would mark every Claude subscription per-token and flatten its weight.
    from claude_unlimited.gateway import Gateway

    created = profile_repo.create_profile(name="Claude", kind="oauth", credential="tok-long-enough",
                                          account_uuid="u1")
    gw = Gateway()
    gw.runtime_snapshot()
    assert gw._runtime[created.id].per_token is False
