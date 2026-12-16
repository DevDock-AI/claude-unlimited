import json
import urllib.parse

import pytest

import claude_unlimited.grok_backend as grok_backend
import claude_unlimited.openai_bridge as bridge_module
import claude_unlimited.openai_login as login_module
from claude_unlimited import connection_test, codex_state, openai_credential, responses_backend
from claude_unlimited.config import Pool, Profile, Settings, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.openai_bridge import ConversationContext, run
from claude_unlimited.openai_credential import StoredOpenAICredential, decode, encode
from grok_fixtures import CLIENT_ID, USER_ID, auth_entry, auth_json, jwt
from test_openai_bridge import FakeHTTPResponse, FakeSecretStore, _install_fake_connections, _sse_body


def _profile(**kw) -> Profile:
    base = dict(id="g1", name="Grok", kind="grok", auth_mode="grok_subscription", account_uuid=USER_ID)
    base.update(kw)
    return Profile(**base)


def _cred(**kw) -> str:
    base = dict(access_token=jwt(), refresh_token="refresh-1", account_id=USER_ID, client_id=CLIENT_ID)
    base.update(kw)
    return encode(StoredOpenAICredential(**base))


# ---- reading `grok login`'s auth.json ------------------------------------------------

def test_read_login_takes_the_single_entry(tmp_path):
    path = tmp_path / "auth.json"
    path.write_text(auth_json())
    login = grok_backend.read_login(path)
    assert (login.user_id, login.client_id, login.refresh_token, login.email) == (
        USER_ID, CLIENT_ID, "refresh-synthetic", "someone@example.test")


def test_read_login_falls_back_to_the_client_id_in_the_entry_key(tmp_path):
    path = tmp_path / "auth.json"
    path.write_text(json.dumps({f"https://auth.x.ai::{CLIENT_ID}": auth_entry(oidc_client_id=None)}))
    assert grok_backend.read_login(path).client_id == CLIENT_ID


@pytest.mark.parametrize("content", [
    None,                                              # no file at all
    "not json",
    "[]",
    "{}",
    json.dumps({"k": {"no": "key"}}),
    json.dumps({"k": auth_entry(user_id=None)}),
    json.dumps({"k": auth_entry(key="short")}),
    json.dumps({"a": auth_entry(), "b": auth_entry()}),   # more than one login
])
def test_read_login_refuses_anything_malformed(tmp_path, content):
    path = tmp_path / "auth.json"
    if content is not None:
        path.write_text(content)
    with pytest.raises(grok_backend.GrokAuthError):
        grok_backend.read_login(path)


# ---- credential encoding -------------------------------------------------------------

def test_a_grok_credential_round_trips_and_a_codex_one_is_byte_identical():
    cred = StoredOpenAICredential(access_token="a", refresh_token="r", account_id="u", client_id="c")
    assert decode(encode(cred)) == cred
    codex = StoredOpenAICredential(access_token="a", refresh_token="r", account_id="u", id_token="i")
    assert "client_id" not in json.loads(encode(codex))
    assert decode(encode(codex)).client_id is None


# ---- headers ---------------------------------------------------------------------------

def test_subscription_headers_carry_the_bearer_and_the_conversation_identity():
    cred = decode(_cred())
    ids = codex_state.conversation_ids("sess-h", "agent-h")
    headers = grok_backend.build_headers(cred, is_subscription=True, ids=ids, turn_state="ignored", turn_index=4)
    assert headers["Authorization"] == f"Bearer {cred.access_token}"
    assert headers["x-grok-conv-id"] == ids.thread_id and headers["x-grok-session-id"] == ids.session_id
    assert headers["x-grok-agent-id"] == ids.thread_id and headers["x-grok-turn-idx"] == "4"
    assert not {"ChatGPT-Account-ID", "originator", "x-codex-turn-state"} & set(headers)


def test_headers_without_a_conversation_get_fresh_ids_and_an_api_key_gets_only_the_bearer():
    cred = decode(_cred())
    a = grok_backend.build_headers(cred, is_subscription=True)
    b = grok_backend.build_headers(cred, is_subscription=True)
    assert a["x-grok-conv-id"] != b["x-grok-conv-id"] and "x-grok-agent-id" not in a
    plain = grok_backend.build_headers(cred, is_subscription=False)
    assert not [k for k in plain if k.startswith("x-grok")]


# ---- refresh ---------------------------------------------------------------------------

def test_refresh_sends_a_form_encoded_refresh_grant_for_this_logins_client(monkeypatch):
    sent = {}

    def fake_post(url, payload, timeout, extra_headers=None):
        sent.update(url=url, payload=payload, headers=extra_headers)
        return 200, {}, json.dumps({"access_token": "new-access", "expires_in": 21600}).encode()

    monkeypatch.setattr(login_module, "_post_json", fake_post)
    tokens = grok_backend.refresh(decode(_cred()))
    assert sent["url"] == "https://auth.x.ai/oauth2/token"
    assert sent["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert urllib.parse.parse_qs(sent["payload"].decode()) == {
        "grant_type": ["refresh_token"], "refresh_token": ["refresh-1"], "client_id": [CLIENT_ID]}
    assert tokens.access_token == "new-access" and tokens.refresh_token is None   # absent: caller keeps the old one


@pytest.mark.parametrize("cred", [
    StoredOpenAICredential(access_token="a", refresh_token=None, account_id="u", client_id="c"),
    StoredOpenAICredential(access_token="a", refresh_token="r", account_id="u"),
])
def test_refresh_without_a_refresh_token_or_client_id_fails_cleanly(cred):
    with pytest.raises(login_module.OpenAILoginError):
        grok_backend.refresh(cred)


@pytest.mark.parametrize("status,body", [(400, b'{"error":"invalid_grant"}'), (200, b"[]"), (200, b"{}"), (200, b"<html>")])
def test_refresh_surfaces_every_bad_answer_as_a_login_error(monkeypatch, status, body):
    monkeypatch.setattr(login_module, "_post_json", lambda *a, **k: (status, {}, body))
    with pytest.raises(login_module.OpenAILoginError):
        grok_backend.refresh(decode(_cred()))


def test_the_bridge_refreshes_an_expiring_grok_login_and_keeps_its_client_id(monkeypatch, tmp_path):
    import claude_unlimited.activity as activity
    import claude_unlimited.profiles as profile_repo
    store = FakeSecretStore()
    monkeypatch.setattr(profile_repo, "secret_store", store)
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(activity, "APP_DIR", tmp_path)
    monkeypatch.setattr(activity, "ACTIVITY_FILE", tmp_path / "activity.jsonl")
    profile = _profile()
    save_pool(Pool(profiles=[profile]))
    bridge_module._refresh_not_before.clear()

    monkeypatch.setattr(login_module, "_post_json", lambda *a, **k: (200, {}, json.dumps(
        {"access_token": "rotated", "refresh_token": "refresh-2"}).encode()))
    new = bridge_module._refresh_if_needed(profile, decode(_cred(access_token=jwt(-60))))
    assert new.access_token == "rotated"
    persisted = decode(store.get_token(profile.id))
    assert (persisted.refresh_token, persisted.client_id, persisted.account_id) == ("refresh-2", CLIENT_ID, USER_ID)


@pytest.mark.parametrize("stored,expected", [
    (1900000000, 1900000000.0),
    (1900000000000, 1900000000.0),            # milliseconds
    ("2030-03-17T17:46:40Z", 1900000000.0),
    (None, None),
    ("not a date", None),
])
def test_read_login_keeps_the_stored_expiry(tmp_path, stored, expected):
    path = tmp_path / "auth.json"
    path.write_text(json.dumps({f"https://auth.x.ai::{CLIENT_ID}": auth_entry(expires_at=stored)}))
    cred = grok_backend.credential_from_login(grok_backend.read_login(path))
    assert decode(encode(cred)).expires_at == expected


def test_an_opaque_token_is_refreshed_early_from_its_stored_expiry(monkeypatch, tmp_path):
    import time
    import claude_unlimited.profiles as profile_repo
    monkeypatch.setattr(profile_repo, "secret_store", FakeSecretStore())
    profile = _profile()
    save_pool(Pool(profiles=[profile]))
    bridge_module._refresh_not_before.clear()
    monkeypatch.setattr(login_module, "_post_json", lambda *a, **k: (200, {}, json.dumps(
        {"access_token": "rotated", "expires_in": 3600}).encode()))
    soon = decode(_cred(access_token="opaque-token", expires_at=time.time() + 60))
    later = decode(_cred(access_token="opaque-token", expires_at=time.time() + 3600))
    unknown = decode(_cred(access_token="opaque-token"))
    assert bridge_module._refresh_if_needed(profile, later).access_token == "opaque-token"
    assert bridge_module._refresh_if_needed(profile, unknown).access_token == "opaque-token"
    new = bridge_module._refresh_if_needed(profile, soon)
    assert new.access_token == "rotated" and new.expires_at > time.time() + 3000


# ---- the bridge: Responses round trip with encrypted reasoning ---------------------------

RS = {"type": "reasoning", "id": "rs_1", "encrypted_content": "enc-" + "x" * 40, "summary": []}


def _turn(call_id):
    return FakeHTTPResponse(200, {}, _sse_body([
        {"type": "response.created", "response": {"model": "grok-4.7"}},
        {"type": "response.output_item.added", "item": {"type": "reasoning"}},
        {"type": "response.output_item.done", "item": RS},
        {"type": "response.output_item.added", "item": {"type": "function_call", "call_id": call_id, "name": "Bash"}},
        {"type": "response.function_call_arguments.delta", "delta": "{}"},
        {"type": "response.output_item.done", "item": {"type": "function_call"}},
        {"type": "response.completed", "response": {"usage": {}}},
    ]))


TOOLS = [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}}]
FIRST = [{"role": "user", "content": "go"}]
SECOND = FIRST + [
    {"role": "assistant", "content": [{"type": "tool_use", "id": "call_1", "name": "Bash", "input": {}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "ok"}]},
]


def _body(messages, model="claude-fable-5-2"):
    return json.dumps({"model": model, "messages": messages, "tools": TOOLS}).encode()


def test_a_tool_loop_goes_to_the_grok_backend_with_stable_ids_and_the_reasoning_replayed(monkeypatch):
    conns = _install_fake_connections(monkeypatch, [_turn("call_1"), _turn("call_2")])
    ctx = ConversationContext(claude_session_id="sess-grok-1")
    for body in (_body(FIRST), _body(SECOND)):
        result = run(_profile(), _cred(), body, context=ctx)
        assert result.status == 200
        out = b"".join(result.body_chunks)
        assert b"message_stop" in out
    first, second = conns
    assert (first.host, first.requests[0]["path"]) == ("cli-chat-proxy.grok.com", "/v1/responses")
    h1, h2 = first.requests[0]["headers"], second.requests[0]["headers"]
    assert h1["x-grok-conv-id"] == h2["x-grok-conv-id"] and h1["x-grok-session-id"] == h2["x-grok-session-id"]
    assert h1["x-grok-req-id"] != h2["x-grok-req-id"] and h2["x-grok-turn-idx"] == "1"
    assert h1["Authorization"].startswith("Bearer ") and "ChatGPT-Account-ID" not in h1
    sent1, sent2 = (json.loads(c.requests[0]["body"]) for c in conns)
    assert sent1["model"] == "grok-4.7" and sent1["reasoning"] == {"effort": "xhigh"}   # fable -> grok-4.7 xhigh
    assert sent1["include"] == ["reasoning.encrypted_content"] and sent1["store"] is False
    assert [i["type"] for i in sent2["input"]] == ["message", "reasoning", "function_call", "function_call_output"]
    assert sent2["input"][1]["encrypted_content"] == RS["encrypted_content"]   # replayed unchanged


def test_a_grok_api_key_profile_goes_to_api_x_ai_without_the_cli_identity(monkeypatch):
    conns = _install_fake_connections(monkeypatch, [_turn("call_1")])
    profile = _profile(auth_mode="api_key")
    list(run(profile, "xai-synthetic-key", _body(FIRST)).body_chunks)
    assert (conns[0].host, conns[0].requests[0]["path"]) == ("api.x.ai", "/v1/responses")
    assert not [k for k in conns[0].requests[0]["headers"] if k.startswith("x-grok")]


def test_a_rejected_grok_model_walks_the_grok_ladder_not_codexs(monkeypatch):
    reject = FakeHTTPResponse(400, {}, json.dumps({"error": {"message": "The model does not exist: grok-4.7"}}).encode())
    conns = _install_fake_connections(monkeypatch, [reject, _turn("call_1")])
    bridge_module._MODEL_SUBSTITUTIONS.clear()
    try:
        list(run(_profile(), _cred(), _body(FIRST)).body_chunks)
        assert [json.loads(c.requests[0]["body"])["model"] for c in conns] == ["grok-4.7", "grok-4.7-build-fast"]
    finally:
        bridge_module._MODEL_SUBSTITUTIONS.clear()


def test_the_registry_serves_grok_and_still_knows_codex():
    grok = responses_backend.get("grok")
    assert (grok.provider, grok.login_command, grok.subscription_auth_mode) == ("xAI", "add-grok-account", "grok_subscription")
    assert grok.subscription_url == "https://cli-chat-proxy.grok.com/v1/responses"
    assert responses_backend.get("codex").subscription_auth_mode == "chatgpt_subscription"
    assert grok.certainly_fits_bytes < responses_backend.get("codex").certainly_fits_bytes   # 256K < 272K


@pytest.mark.parametrize("kind,auth_mode,expected", [
    ("grok", "grok_subscription", "grok-custom"),
    ("codex", "chatgpt_subscription", "gpt-5.5"),
])
@pytest.mark.parametrize("probe", [False, True])
def test_saved_parity_only_applies_to_its_backend(monkeypatch, kind, auth_mode, expected, probe):
    model = "claude-haiku-4-5-20251001"
    profile = _profile(kind=kind, auth_mode=auth_mode, automatic=True)
    save_pool(Pool(profiles=[profile], settings=Settings(
        model_parity=[{"claude_model": model, "model": "gpt-5.5"}],
        grok_model_parity=[{"claude_model": model, "model": "grok-custom"}],
    )))
    store = FakeSecretStore()
    store.set_token(profile.id, _cred())
    monkeypatch.setattr("claude_unlimited.gateway.secret_store", store)
    monkeypatch.setattr(connection_test, "secret_store", store)
    monkeypatch.setattr(connection_test, "_last_test_at", {})
    conns = _install_fake_connections(monkeypatch, [_turn("call_1")])
    if probe:
        assert connection_test.test_connection(profile.id)["ok"]
    else:
        result = Gateway().handle("POST", "/v1/messages", {}, _body(FIRST, model))
        assert result.status == 200
        list(result.body_chunks)
    assert json.loads(conns[0].requests[0]["body"])["model"] == expected


@pytest.mark.parametrize("kind", ["grok", "codex"])
def test_model_substitution_stays_on_the_host_that_rejected_it(monkeypatch, kind):
    grok = _profile(codex_model="shared-model")
    codex = _profile(kind="codex", auth_mode="chatgpt_subscription", codex_model="shared-model")
    first, other = (grok, codex) if kind == "grok" else (codex, grok)
    reject = FakeHTTPResponse(400, {}, b'{"error":{"message":"The model shared-model does not exist"}}')
    conns = _install_fake_connections(monkeypatch, [reject, *[_turn(str(i)) for i in range(3)]])
    monkeypatch.setattr(bridge_module, "_MODEL_SUBSTITUTIONS", {})
    for profile in (first, other, first):
        result = run(profile, _cred(), _body(FIRST))
        assert result.status == 200
        list(result.body_chunks)
    models = [json.loads(c.requests[0]["body"])["model"] for c in conns]
    assert models[1] != "shared-model"
    assert models == ["shared-model", models[1], "shared-model", models[1]]


def test_grok_omits_tool_choice_when_request_has_no_tools_without_changing_codex(monkeypatch):
    no_tools = json.dumps({
        "model": "claude-haiku-5-5",
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "ping"}],
    }).encode()
    with_tools = json.dumps({
        "model": "claude-haiku-5-5",
        "max_tokens": 32,
        "tools": [{"name": "echo", "description": "Echo", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "ping"}],
    }).encode()
    grok = _profile()
    codex = _profile(kind="codex", auth_mode="chatgpt_subscription")
    conns = _install_fake_connections(monkeypatch, [_turn("1"), _turn("2"), _turn("3")])

    list(run(grok, _cred(), no_tools).body_chunks)
    list(run(grok, _cred(), with_tools).body_chunks)
    list(run(codex, _cred(), no_tools).body_chunks)

    sent_grok_no_tools = json.loads(conns[0].requests[0]["body"])
    sent_grok_with_tools = json.loads(conns[1].requests[0]["body"])
    sent_codex_no_tools = json.loads(conns[2].requests[0]["body"])

    assert "tool_choice" not in sent_grok_no_tools
    assert sent_grok_with_tools["tool_choice"] == "auto"
    assert sent_codex_no_tools["tool_choice"] == "auto"
