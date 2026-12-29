"""A thinking block's signature is only valid for the account/model that
produced it, so a rotation can leave the history carrying one Anthropic then
rejects with an exact, field-addressed 400. Recovery is deliberately narrow:
one request-only retry, completed turns only, never the active tool turn, and
only against Anthropic's own /v1/messages.

A block with no signature at all needs no such rejection first: Anthropic takes
none, so it is left out of what goes to Anthropic.
"""

import json

import pytest

import claude_unlimited.gateway as gateway_module
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.proxy import UpstreamRequest, retry_without_rejected_thinking
from claude_unlimited.upstream import UpstreamResponse

URL = "https://api.anthropic.com/v1/messages"
REJECTION = {"type": "error", "error": {"type": "invalid_request_error",
             "message": "messages.1.content.0: Invalid `signature` in `thinking` block"}}


def _history():
    return {"model": "claude-sonnet-5-5", "messages": [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm", "signature": "sig-1"},
                                          {"type": "text", "text": "first answer"}]},
        {"role": "user", "content": "second question"},
    ]}


def _req(body=None, url=URL):
    raw = json.dumps(body or _history()).encode()
    return UpstreamRequest(url=url, method="POST",
                           headers={"Content-Length": str(len(raw)), "x-api-key": "k"}, body=raw)


def _repair(body=None, error=None, status=400, url=URL):
    return retry_without_rejected_thinking(_req(body, url), status, json.dumps(error or REJECTION).encode())


def test_a_completed_turn_loses_only_its_thinking_and_the_original_is_untouched():
    original = _req()
    repaired = retry_without_rejected_thinking(original, 400, json.dumps(REJECTION).encode())
    assert repaired is not None
    sent = json.loads(repaired.body)
    assert sent["messages"][1]["content"] == [{"type": "text", "text": "first answer"}]
    assert sent["messages"][0] == _history()["messages"][0] and sent["messages"][2] == _history()["messages"][2]
    assert repaired.headers["Content-Length"] == str(len(repaired.body))
    assert json.loads(original.body) == _history()  # the caller's stored conversation is never edited


@pytest.mark.parametrize("mutate", [
    lambda e: e["error"].update(message="messages.1.content.0: some other 400 mentioning thinking"),
    lambda e: e["error"].update(type="overloaded_error"),
    lambda e: e["error"].update(message="messages.7.content.0: Invalid `signature` in `thinking` block"),
    lambda e: e["error"].update(message="messages.1.content.1: Invalid `signature` in `thinking` block"),
])
def test_anything_but_the_exact_signature_rejection_is_not_repaired(mutate):
    error = json.loads(json.dumps(REJECTION))
    mutate(error)
    assert _repair(error=error) is None


def test_only_a_400_from_anthropics_own_messages_endpoint_is_repaired():
    assert _repair(status=500) is None
    assert _repair(url="https://openrouter.ai/api/v1/messages") is None
    assert _repair(url="https://api.anthropic.com/v1/complete") is None
    assert retry_without_rejected_thinking(_req(), 400, b"not json") is None
    assert retry_without_rejected_thinking(_req(), 400, b"x" * 70000) is None


def test_the_active_tool_turn_is_never_rewritten():
    body = _history()
    # The rejected block sits in the turn that is still waiting on its tool result.
    body["messages"] = [
        {"role": "user", "content": "run it"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm", "signature": "sig-1"},
                                          {"type": "tool_use", "id": "t1", "name": "bash", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "done"}]},
    ]
    assert _repair(body=body) is None


def test_a_historical_message_made_only_of_thinking_is_not_emptied():
    body = _history()
    body["messages"][1]["content"] = [{"type": "thinking", "thinking": "hm", "signature": "sig-1"}]
    assert _repair(body=body) is None


# ---- through the Gateway ---------------------------------------------------

class _Conn:
    def close(self):
        pass


def _resp(status, body=b"ok"):
    return UpstreamResponse(status=status, headers={}, body_chunks=iter([body]), connection=_Conn())


class _Secrets:
    def get_token(self, profile_id):
        return "tok-" + profile_id


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    monkeypatch.setattr("claude_unlimited.gateway.usage_history.USAGE_HISTORY_FILE", tmp_path / "usage_history.jsonl")
    monkeypatch.setattr(gateway_module, "secret_store", _Secrets())
    monkeypatch.setattr(Gateway, "_maybe_check_oauth_credential", lambda self, p, rt: None)
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    return tmp_path


def test_gateway_retries_once_without_historical_thinking_and_relays_the_success(env):
    sent = []

    def transport(req):
        sent.append(json.loads(req.body))
        if len(sent) == 1:
            return _resp(400, json.dumps(REJECTION).encode())
        return _resp(200)

    result = Gateway(transport=transport).handle("POST", "/v1/messages", {}, json.dumps(_history()).encode())
    assert result.status == 200
    assert len(sent) == 2
    assert any(b.get("type") == "thinking" for b in sent[0]["messages"][1]["content"])
    assert all(b.get("type") != "thinking" for b in sent[1]["messages"][1]["content"])


def test_the_fallback_model_is_asked_with_the_repaired_history(env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True,
                                     force_model="claude-forced", default_model="claude-fallback")]))
    sent, answers = [], [(400, json.dumps(REJECTION).encode()), (404, b"model not found"), (200, b"ok")]

    def transport(req):
        sent.append(json.loads(req.body))
        return _resp(*answers[len(sent) - 1])

    result = Gateway(transport=transport).handle("POST", "/v1/messages", {}, json.dumps(_history()).encode())
    assert result.status == 200
    assert [s["model"] for s in sent] == ["claude-forced", "claude-forced", "claude-fallback"]
    assert sent[2]["messages"] == sent[1]["messages"] != sent[0]["messages"]


def test_gateway_repairs_at_most_once_and_otherwise_relays_the_400(env):
    sent = []

    def transport(req):
        sent.append(1)
        return _resp(400, json.dumps(REJECTION).encode())

    result = Gateway(transport=transport).handle("POST", "/v1/messages", {}, json.dumps(_history()).encode())
    assert result.status == 400
    assert len(sent) == 2  # original + exactly one repair, no loop
    assert b"signature" in b"".join(result.body_chunks)


# ---- thinking nobody signed ------------------------------------------------

def _unsigned_tool_loop():
    """A session an Anthropic-compatible endpoint served: one completed turn
    and a tool turn in progress, with an empty and a missing signature."""
    return {"model": "claude-sonnet-5-5", "messages": [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm", "signature": ""},
                                          {"type": "text", "text": "first answer"}]},
        {"role": "user", "content": "run it"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "ok"},
                                          {"type": "tool_use", "id": "t1", "name": "bash", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "done"}]},
    ]}


def _like_anthropic(sent):
    """Refuses an empty or missing signature with the errors Anthropic documents."""
    def transport(req):
        body = json.loads(req.body)
        sent.append((req.url, body))
        if not req.url.startswith("https://api.anthropic.com/"):
            raise ConnectionRefusedError("the endpoint is down")
        for i, message in enumerate(body["messages"]):
            for j, block in enumerate(message["content"] if isinstance(message["content"], list) else []):
                if block["type"] == "thinking" and not block.get("signature"):
                    text = (f"messages.{i}.content.{j}: Invalid `signature` in `thinking` block" if "signature" in block
                            else f"messages.{i}.content.{j}.thinking.signature: Field required")
                    return _resp(400, json.dumps({"type": "error", "error": {
                        "type": "invalid_request_error", "message": text}}).encode())
        return _resp(200)
    return transport


def test_a_session_moves_from_a_compatible_endpoint_to_a_claude_account(env, monkeypatch):
    monkeypatch.setattr(gateway_module, "NETWORK_RETRY_DELAY_SECONDS", 0)
    save_pool(Pool(profiles=[
        Profile(id="local", name="Local", kind="api", priority=1, automatic=True, enabled=True,
                base_url="https://models.example"),
        Profile(id="a", name="A", kind="oauth", priority=2, automatic=True, enabled=True)]))
    sent, history = [], _unsigned_tool_loop()
    result = Gateway(transport=_like_anthropic(sent)).handle(
        "POST", "/v1/messages", {}, json.dumps(history).encode())
    assert result.status == 200 and result.profile_id == "a"
    (local_url, local_body), (claude_url, claude_body) = sent[0], sent[-1]
    assert local_url == "https://models.example/v1/messages"
    assert local_body == history  # the endpoint gets its own thinking back
    assert claude_url == "https://api.anthropic.com/v1/messages"
    for message in (history["messages"][1], history["messages"][3]):
        del message["content"][0]
    assert claude_body == history  # everything else is unchanged


@pytest.mark.parametrize("signature", [{"signature": ""}, {"signature": None}, {}])
def test_a_message_made_only_of_unsigned_thinking_is_left_out(env, signature):
    history = _history()
    history["messages"][1]["content"] = [{"type": "thinking", "thinking": "hm", **signature}]
    sent = []
    result = Gateway(transport=_like_anthropic(sent)).handle(
        "POST", "/v1/messages", {}, json.dumps(history).encode())
    assert result.status == 200
    assert [m["content"] for m in sent[0][1]["messages"]] == ["first question", "second question"]


def test_a_system_message_is_never_left_directly_before_a_user_message(env):
    # Anthropic answers 400 to that order, so there the empty message keeps its place.
    history = _history()
    history["messages"][1]["content"] = [{"type": "thinking", "thinking": "hm", "signature": ""}]
    history["messages"].insert(1, {"role": "system", "content": "be brief"})
    sent = []
    result = Gateway(transport=_like_anthropic(sent)).handle(
        "POST", "/v1/messages", {}, json.dumps(history).encode())
    assert result.status == 200
    messages = sent[0][1]["messages"]
    assert [m["role"] for m in messages] == ["user", "system", "assistant", "user"]
    assert [b["type"] for b in messages[2]["content"]] == ["text"]


def test_signed_and_redacted_thinking_goes_out_byte_for_byte(env):
    history = _history()
    history["messages"][1]["content"].insert(1, {"type": "redacted_thinking", "data": "opaque"})
    # Omitted text is still a valid block as long as it is signed.
    history["messages"][1]["content"][0]["thinking"] = ""
    raw, sent = json.dumps(history, indent=1).encode(), []

    def transport(req):
        sent.append(req.body)
        return _resp(200)

    assert Gateway(transport=transport).handle("POST", "/v1/messages", {}, raw).status == 200
    assert sent == [raw]
