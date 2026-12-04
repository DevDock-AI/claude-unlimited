"""The Responses-API backend registry: what it says about each kind, and that
Codex's own behaviour comes out of it unchanged."""
from claude_unlimited import connectors, openai_bridge, openai_credential, openai_login, responses_backend
from claude_unlimited.config import Profile
from claude_unlimited.proxy import CODEX_MAX_REQUEST_BYTES, MESSAGES_MAX_REQUEST_BYTES, max_request_bytes


def test_registry_and_connector_flag_name_the_same_kinds():
    flagged = {k for k, spec in connectors.CONNECTORS.items() if spec.responses_backend}
    assert flagged == set(responses_backend.BACKENDS)


def test_only_responses_kinds_have_a_backend():
    assert responses_backend.for_kind("oauth") is None
    assert responses_backend.for_kind("api") is None
    assert responses_backend.for_kind(None) is None
    assert responses_backend.for_profile(Profile(id="x", name="X", kind="codex")).kind == "codex"
    try:
        responses_backend.get("oauth")
    except ValueError:
        pass
    else:
        raise AssertionError("get() must refuse a kind that is not a Responses-API kind")


def test_request_size_limit_comes_from_the_backend():
    assert max_request_bytes(Profile(id="c", name="C", kind="codex")) == CODEX_MAX_REQUEST_BYTES
    assert max_request_bytes(Profile(id="o", name="O", kind="oauth")) == MESSAGES_MAX_REQUEST_BYTES


def test_codex_headers_are_the_ones_the_bridge_always_sent():
    cred = openai_credential.StoredOpenAICredential(access_token="tok", refresh_token=None, account_id="acct")
    backend = responses_backend.get("codex")
    via_registry = backend.build_headers(cred, is_subscription=True, ids=None, turn_state="ts", turn_index=3)
    direct = openai_bridge._build_headers(cred, is_subscription=True, ids=None, turn_state="ts")
    for volatile in ("session-id", "thread-id", "x-client-request-id"):
        via_registry.pop(volatile), direct.pop(volatile)
    assert via_registry == direct
    assert direct["ChatGPT-Account-ID"] == "acct" and direct["x-codex-turn-state"] == "ts"


def test_codex_refresh_sends_only_the_refresh_token(monkeypatch):
    seen = []
    monkeypatch.setattr(openai_login, "refresh_access_token",
                        lambda *args, **kw: seen.append((args, kw)) or "ok")
    cred = openai_credential.StoredOpenAICredential(access_token="a", refresh_token="r", account_id=None)
    assert responses_backend.get("codex").refresh(cred) == "ok"
    assert seen == [(("r",), {})]
