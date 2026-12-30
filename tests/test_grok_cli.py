"""The `grok` CLI served from the pool. Offline: xAI's chat proxy is replaced by
a fake `grok_cli.send`, the `grok` binary by a fake launcher."""
import json
import os
import types
from datetime import datetime, timedelta, timezone

import pytest

import claude_unlimited.cli as cli
import claude_unlimited.gateway as gateway_module
from claude_unlimited import grok_cli, placeholder_token
from claude_unlimited.config import Pool, Profile, Settings, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.openai_credential import StoredOpenAICredential, encode
from grok_fixtures import jwt


class FakeStore:
    def __init__(self, tokens):
        self.tokens = tokens

    def get_token(self, profile_id):
        return self.tokens[profile_id]


def _cred(n):
    return encode(StoredOpenAICredential(access_token=f"real-{n}-{jwt()}", refresh_token="r", account_id=f"user-{n}",
                                         client_id="c"))


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "rs.json")
    monkeypatch.setattr("claude_unlimited.gateway.usage_history.USAGE_HISTORY_FILE", tmp_path / "uh.jsonl")
    monkeypatch.setattr(gateway_module, "secret_store",
                        FakeStore({"a": _cred("a"), "b": _cred("b"), "c": "sk-ant-x", "x": "xai-api-key-123"}))
    return tmp_path


def _pool(enabled=True, profiles=None):
    profiles = profiles if profiles is not None else [
        Profile(id="a", name="A", kind="grok", auth_mode="grok_subscription", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="grok", auth_mode="grok_subscription", priority=2, automatic=True, enabled=True),
    ]
    save_pool(Pool(profiles=profiles, settings=Settings(grok_cli_serving=enabled)))


class FakeResp:
    def __init__(self, body):
        self._chunks = [body]

    def read(self, n=None):
        if n is None:
            out, self._chunks = b"".join(self._chunks), []
            return out
        return self._chunks.pop(0) if self._chunks else b""

    def read1(self, n):
        return self.read(n)


class FakeConn:
    def close(self):
        pass


COMPLETED = (b'event: response.created\ndata: {"type":"response.created"}\n\n'
             b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r1",'
             b'"model":"grok-4.7","usage":{"input_tokens":100,"input_tokens_details":{"cached_tokens":40},'
             b'"output_tokens":7}}}\n\n')
OK_HEADERS = {"Content-Type": "text/event-stream", "x-grok-req-id": "r-1", "Set-Cookie": "secret=1", "cf-ray": "abc"}
USAGE_LIMIT = json.dumps({"error": {"code": "usage_limit_reached", "message": "weekly credits used"}}).encode()


def _upstream(monkeypatch, answers):
    """answers: [(status, headers, body)] one per call (the last repeats). Records what was sent."""
    sent = []

    def fake_send(cred, payload, headers, *, method, path, timeout=None):
        sent.append({"cred": cred, "method": method, "path": path, "headers": headers,
                     "body": json.loads(payload) if payload else None})
        status, headers_out, body = answers[min(len(sent), len(answers)) - 1]
        return status, headers_out, FakeResp(body), FakeConn()

    monkeypatch.setattr(grok_cli, "send", fake_send)
    return sent


def _request(conv="conv-1", reasoning=False):
    body = {"model": "grok-4.7", "stream": True, "store": False,
            "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}]}
    if reasoning:
        body["input"] += [{"type": "reasoning", "summary": [], "encrypted_content": "enc-from-a"},
                          {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "again"}]}]
    headers = {"Authorization": "Bearer placeholder", "x-grok-conv-id": conv, "x-grok-session-id": "s-1",
               "x-grok-client-version": "1.0.92", "User-Agent": "grok-cli/1.0.92", "Host": "127.0.0.1:4317",
               "Cookie": "mine=1"}
    return "POST", "/grok/v1/responses", "", headers, json.dumps(body).encode()


def _drain(result):
    return b"".join(result.body_chunks)


# ---- the pure helpers -------------------------------------------------------------------

@pytest.mark.parametrize("path,query,expected", [
    ("/grok/v1/responses", "", "/responses"),
    ("/grok/v1/billing", "format=credits", "/billing?format=credits"),
    ("/grok/v1/user", "include=coding_data_team", "/user?include=coding_data_team"),
    ("/grok/v1/bundle/archive", "", None),          # dropped: nothing in the launch flow needs it
    ("/grok/v1/models/", "", "/models"),
    ("/grok/v1/admin", "", None),
    ("/grok/v1/../responses", "", None),
    ("/grok/v1", "", None),
    ("/codex/v1/responses", "", None),
    ("/v1/messages", "", None),
])
def test_only_the_paths_the_cli_uses_are_relayed(path, query, expected):
    assert grok_cli.upstream_path(path, query) == expected


@pytest.mark.parametrize("path,expected", [
    ("/grok/v1/responses", ("POST",)),
    ("/grok/v1/models", ("GET",)),
    ("/grok/v1/settings", ("GET",)),
    ("/grok/v1/user", ("GET",)),
    ("/grok/v1/billing", ("GET",)),
    ("/grok/v1/bundle/archive", ()),
    ("/grok/v1/admin", ()),
    ("/codex/v1/responses", ()),
])
def test_each_relayed_path_takes_exactly_the_method_the_cli_uses(path, expected):
    assert grok_cli.allowed_methods(path) == expected


def test_outbound_headers_swap_the_credential_and_forward_the_identity():
    cred = StoredOpenAICredential(access_token="REAL", refresh_token=None, account_id="u")
    headers = {"Authorization": "Bearer placeholder", "x-grok-conv-id": "c", "x-grok-turn-idx": "3",
               "User-Agent": "grok-cli/1.0.92", "Cookie": "mine=1", "Host": "h", "x-xai-token-auth": "placeholder",
               "X-Other": "1"}
    out = grok_cli.outbound_headers(headers, cred, 12)
    assert out["Authorization"] == "Bearer REAL" and out["x-grok-conv-id"] == "c" and out["x-grok-turn-idx"] == "3"
    assert out["Content-Length"] == "12"
    assert not {"cookie", "host", "x-other", "x-xai-token-auth"} & {k.lower() for k in out}   # never our local credential
    assert grok_cli.outbound_headers({**headers, "x-xai-token-auth": "oidc"}, cred, None)["x-xai-token-auth"] == "oidc"
    assert "Content-Length" not in grok_cli.outbound_headers(headers, cred, None)


@pytest.mark.parametrize("authorization", ["Bearer sk-cu-local", "bearer sk-cu-local", "sk-cu-local"])
@pytest.mark.parametrize("header", ["x-xai-token-auth", "x-grok-anything"])
def test_the_local_credential_is_dropped_from_any_header_that_carries_it(authorization, header):
    cred = StoredOpenAICredential(access_token="REAL", refresh_token=None, account_id="u")
    out = grok_cli.outbound_headers({"Authorization": authorization, header: "Bearer sk-cu-local"}, cred, None)
    assert out == {"Authorization": "Bearer REAL"}


def test_the_conversation_is_keyed_by_the_clis_conv_id():
    assert grok_cli.thread_key({}, {"X-Grok-Conv-Id": "c1", "x-grok-session-id": "s"}) == "c1"
    assert grok_cli.thread_key({"prompt_cache_key": "k"}, {}) == "k"
    assert grok_cli.thread_key({}, {"x-grok-session-id": "s"}) == "s"
    assert grok_cli.thread_key({}, {}) is None
    assert grok_cli.thread_key({"prompt_cache_key": {"x": 1}}, {"x-grok-session-id": "s"}) == "s"
    assert grok_cli.thread_key({"prompt_cache_key": 7}, {}) is None


def test_the_launch_env_is_app_owned_and_points_at_the_daemon(tmp_path):
    env = grok_cli.launch_env(4317, tmp_path / "grok-home", "local-token")
    assert env["GROK_HOME"] == str(tmp_path / "grok-home")
    assert env["GROK_CLI_CHAT_PROXY_BASE_URL"] == "http://127.0.0.1:4317/grok/v1"
    assert env["GROK_AUTH_PROVIDER_COMMAND"].endswith("grok-token") and env[grok_cli.TOKEN_ENV] == "local-token"


def test_seeding_copies_the_users_config_once_and_never_writes_their_home(tmp_path):
    user = tmp_path / "user-grok"
    user.mkdir()
    (user / "config.toml").write_text("theme = 'dark'\n")
    (user / "auth.json").write_text("{}")
    before = sorted(p.name for p in user.iterdir())
    home = tmp_path / "app" / "grok-home"
    grok_cli.seed_home(home, user_home=user)
    assert (home / "config.toml").read_text() == "theme = 'dark'\n" and not (home / "auth.json").exists()
    if os.name == "posix":
        assert (home / "config.toml").stat().st_mode & 0o777 == 0o600      # it can hold a token: owner-only
    (home / "config.toml").write_text("edited")
    grok_cli.seed_home(home, user_home=user)
    assert (home / "config.toml").read_text() == "edited"                  # never overwritten
    assert sorted(p.name for p in user.iterdir()) == before
    grok_cli.seed_home(tmp_path / "other", user_home=tmp_path / "missing")  # no config to copy: still fine
    assert (tmp_path / "other").is_dir()


# ---- the relay ----------------------------------------------------------------------------

def test_off_by_default_answers_a_clear_400(env, monkeypatch):
    _pool(enabled=False)
    sent = _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    result = Gateway().handle_grok_cli(*_request())
    assert result.status == 400 and b"turned off" in _drain(result) and sent == []


def test_responses_are_relayed_byte_for_byte_with_the_real_credential(env, monkeypatch):
    _pool()
    sent = _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    method, path, query, headers, body = _request()
    result = Gateway().handle_grok_cli(method, path, query, headers, body)
    assert result.status == 200 and _drain(result) == COMPLETED
    out = sent[0]
    assert (out["method"], out["path"]) == ("POST", "/responses")
    assert out["headers"]["Authorization"].startswith("Bearer real-a-")      # the placeholder never leaves
    assert out["headers"]["x-grok-conv-id"] == "conv-1" and "Cookie" not in out["headers"]
    assert out["body"] == json.loads(body)
    assert result.headers["x-grok-req-id"] == "r-1" and "Set-Cookie" not in result.headers
    assert "cf-ray" not in result.headers


def test_the_first_real_reply_from_a_never_read_account_asks_for_a_billing_read(env, monkeypatch):
    _pool()
    _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    gw = Gateway()
    gw.handle_grok_cli(*_request())
    assert gw.take_usage_recheck_requests() == {"a"} and gw.usage_recheck_wakeup.is_set()
    gw._usage_observed_at["a"] = 1.0                      # once read, a reply asks for nothing more
    gw._usage_recheck_requested.clear()
    gw.handle_grok_cli(*_request())
    assert gw.take_usage_recheck_requests() == set()


def test_a_spent_account_rotates_before_the_first_byte_and_the_conversation_stays_on_the_next(env, monkeypatch):
    _pool()
    sent = _upstream(monkeypatch, [(429, {"Content-Type": "application/json"}, USAGE_LIMIT),
                                   (200, OK_HEADERS, COMPLETED)])
    gw = Gateway()
    first = gw.handle_grok_cli(*_request())
    assert first.status == 200 and _drain(first) == COMPLETED
    assert [s["headers"]["Authorization"][7:13] for s in sent] == ["real-a", "real-b"]
    assert gw._runtime["a"].state.value == "exhausted"
    assert gw._grok_cli_pins["conv-1"] == "b"
    sent.clear()
    _drain(gw.handle_grok_cli(*_request()))                         # the next turn goes straight to b
    assert [s["headers"]["Authorization"][7:13] for s in sent] == ["real-b"]


def test_rotation_can_reach_the_fifth_profile(env, monkeypatch):
    profile_ids = ("p1", "p2", "p3", "p4", "p5")
    _pool(profiles=[
        Profile(id=pid, name=pid, kind="grok", auth_mode="grok_subscription",
                priority=priority, automatic=True)
        for priority, pid in enumerate(profile_ids, start=1)
    ])
    monkeypatch.setattr(gateway_module, "secret_store", FakeStore({
        pid: encode(StoredOpenAICredential(access_token=f"test-{pid}", refresh_token=None, account_id=pid))
        for pid in profile_ids
    }))
    sent = _upstream(monkeypatch, [(429, {}, USAGE_LIMIT)] * 4 + [(200, OK_HEADERS, COMPLETED)])
    result = Gateway().handle_grok_cli(*_request())
    assert result.status == 200 and result.profile_id == profile_ids[-1]
    assert _drain(result) == COMPLETED
    assert [s["cred"].account_id for s in sent] == list(profile_ids)


def test_a_conversation_that_moves_account_drops_only_the_reasoning_it_cannot_carry(env, monkeypatch):
    _pool()
    sent = _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    gw = Gateway()
    gw._grok_cli_pins["conv-1"] = "b"                                # pinned to b ...
    gw._runtime = {}
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="grok", auth_mode="grok_subscription", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="grok", auth_mode="grok_subscription", priority=2, automatic=True, enabled=False),
    ], settings=Settings(grok_cli_serving=True)))                   # ... which is now disabled
    assert _drain(gw.handle_grok_cli(*_request(reasoning=True))) == COMPLETED
    types = [i["type"] for i in sent[0]["body"]["input"]]
    assert types == ["message", "message"]                          # reasoning gone, every message kept
    assert gw._grok_cli_pins["conv-1"] == "a"


def test_ciphertext_the_backend_refuses_is_retried_once_without_it(env, monkeypatch):
    _pool()
    refuse = json.dumps({"error": {"message": "could not verify encrypted_content"}}).encode()
    sent = _upstream(monkeypatch, [(400, {"Content-Type": "application/json"}, refuse), (200, OK_HEADERS, COMPLETED)])
    assert Gateway().handle_grok_cli(*_request(reasoning=True)).status == 200
    assert len(sent) == 2 and "reasoning" not in [i["type"] for i in sent[1]["body"]["input"]]


def test_every_account_spent_is_a_usage_limit_error_with_a_reset_never_a_5xx(env, monkeypatch):
    _pool()
    _upstream(monkeypatch, [(429, {}, USAGE_LIMIT)])
    result = Gateway().handle_grok_cli(*_request())
    body = json.loads(_drain(result))
    assert result.status == 429 and body["error"]["type"] == "usage_limit_reached"
    assert int(result.headers["retry-after"]) > 0 and body["error"]["resets_at"] > datetime.now(timezone.utc).timestamp()


def test_a_non_string_prompt_cache_key_does_not_break_the_relay(env, monkeypatch):
    _pool()
    _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    method, path, query, headers, body = _request()
    del headers["x-grok-conv-id"]
    body = json.dumps({**json.loads(body), "prompt_cache_key": ["not", "a", "string"]}).encode()
    assert Gateway().handle_grok_cli(method, path, query, headers, body).status == 200


@pytest.mark.parametrize("status,body", [(503, b'{"error":"overloaded"}')])
def test_when_every_account_fails_upstream_the_last_upstream_error_is_returned(env, monkeypatch, status, body):
    _pool()
    sent = _upstream(monkeypatch, [(status, {"Content-Type": "application/json"}, body)])
    result = Gateway().handle_grok_cli(*_request())
    assert len(sent) == 2
    assert (result.status, _drain(result)) == (status, body)


def test_a_403_that_is_not_about_the_allowance_goes_back_without_rotating(env, monkeypatch):
    _pool()
    refused = b'{"error":{"code":"forbidden_region","message":"not available in your region"}}'
    sent = _upstream(monkeypatch, [(403, {"Content-Type": "application/json"}, refused)])
    result = Gateway().handle_grok_cli(*_request())
    assert len(sent) == 1 and (result.status, _drain(result)) == (403, refused)


def test_a_quota_403_on_every_account_is_a_usage_limit_answer_not_the_raw_403(env, monkeypatch):
    _pool()
    sent = _upstream(monkeypatch, [(403, {"Content-Type": "application/json"}, USAGE_LIMIT)])
    result = Gateway().handle_grok_cli(*_request())
    assert len(sent) == 2 and result.status == 429
    assert "reached its limit" in json.loads(_drain(result))["error"]["message"]


def test_a_403_that_names_the_allowance_rotates_to_the_next_account(env, monkeypatch):
    _pool()
    _upstream(monkeypatch, [(403, {"Content-Type": "application/json"}, USAGE_LIMIT), (200, OK_HEADERS, COMPLETED)])
    gw = Gateway()
    assert gw.handle_grok_cli(*_request()).status == 200
    assert gw._runtime["a"].state.value == "exhausted"


def test_a_momentary_limit_cools_the_account_without_exhausting_it(env, monkeypatch):
    _pool()
    busy = json.dumps({"error": {"code": "concurrency_limit"}}).encode()
    _upstream(monkeypatch, [(429, {"retry-after": "5"}, busy), (200, OK_HEADERS, COMPLETED)])
    gw = Gateway()
    assert gw.handle_grok_cli(*_request()).status == 200
    assert gw._runtime["a"].state.value == "cooldown"


def test_a_pinned_session_never_rotates(env, monkeypatch):
    _pool()
    sent = _upstream(monkeypatch, [(429, {}, USAGE_LIMIT), (200, OK_HEADERS, COMPLETED)])
    result = Gateway().handle_grok_cli(*_request(), forced_profile_id="b")
    assert result.status == 429 and len(sent) == 1 and sent[0]["headers"]["Authorization"][7:13] == "real-b"


@pytest.mark.parametrize("forced,expected", [("c", "not a Grok-subscription"), ("missing", "not a Grok-subscription")])
def test_a_pin_on_something_that_cannot_serve_is_a_clear_400(env, monkeypatch, forced, expected):
    _pool(profiles=[Profile(id="a", name="A", kind="grok", auth_mode="grok_subscription", automatic=True, enabled=True),
                    Profile(id="c", name="Claude", kind="oauth", automatic=True, enabled=True)])
    sent = _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    result = Gateway().handle_grok_cli(*_request(), forced_profile_id=forced)
    assert result.status == 400 and expected in json.loads(_drain(result))["error"]["message"] and sent == []


def test_only_grok_subscription_accounts_serve_it(env, monkeypatch):
    _pool(profiles=[Profile(id="c", name="C", kind="oauth", automatic=True, enabled=True),
                    Profile(id="x", name="X", kind="grok", auth_mode="api_key", automatic=True, enabled=True)])
    sent = _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    result = Gateway().handle_grok_cli(*_request())
    assert result.status == 400 and "No enabled Grok-subscription account" in json.loads(_drain(result))["error"]["message"]
    assert sent == []


def test_a_compressed_body_and_a_bad_body_are_refused(env, monkeypatch):
    _pool()
    sent = _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    method, path, query, headers, body = _request()
    assert Gateway().handle_grok_cli(method, path, query, {**headers, "Content-Encoding": "zstd"}, body).status == 400
    assert Gateway().handle_grok_cli(method, path, query, headers, b"[1]").status == 400
    assert Gateway().handle_grok_cli(method, path, query, headers, b"not json").status == 400
    assert sent == []


@pytest.mark.parametrize("method,path", [("GET", "/grok/v1/admin"), ("POST", "/codex/v1/x"),
                                          ("GET", "/grok/v1"), ("POST", "/grok/v1/../responses")])
def test_an_unlisted_path_is_a_404_and_never_reaches_xai(env, monkeypatch, method, path):
    _pool()
    sent = _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    assert Gateway().handle_grok_cli(method, path, "", {"Authorization": "Bearer placeholder"}, b"").status == 404
    assert sent == []


@pytest.mark.parametrize("method,path", [("DELETE", "/grok/v1/user"), ("POST", "/grok/v1/billing"),
                                         ("GET", "/grok/v1/responses")])
def test_a_relayed_path_answers_405_for_any_other_method(env, monkeypatch, method, path):
    _pool()
    sent = _upstream(monkeypatch, [(200, OK_HEADERS, COMPLETED)])
    result = Gateway().handle_grok_cli(method, path, "", {"Authorization": "Bearer placeholder"}, b"")
    assert result.status == 405 and b"not relayed here" in _drain(result)
    assert sent == []


def test_the_other_paths_are_relayed_once_with_the_query_and_never_touch_routing(env, monkeypatch):
    _pool()
    billing = b'{"subscriptionTier":"SuperGrok Lite"}'
    sent = _upstream(monkeypatch, [(200, {"Content-Type": "application/json", "Set-Cookie": "x=1"}, billing)])
    gw = Gateway()
    result = gw.handle_grok_cli("GET", "/grok/v1/billing", "format=credits", {"Authorization": "Bearer placeholder",
                                                                              "User-Agent": "grok-cli/1.0.92"}, b"")
    assert result.status == 200 and _drain(result) == billing
    assert (sent[0]["method"], sent[0]["path"], sent[0]["body"]) == ("GET", "/billing?format=credits", None)
    assert sent[0]["headers"]["Authorization"].startswith("Bearer real-a-") and "Set-Cookie" not in result.headers
    assert gw._grok_cli_current_id is None and gw._grok_cli_pins == {}


def test_billing_is_still_answered_when_every_account_is_spent(env, monkeypatch):
    _pool()
    sent = _upstream(monkeypatch, [(200, {"Content-Type": "application/json"}, b"{}")])
    gw = Gateway()
    reset = datetime.now(timezone.utc) + timedelta(days=2)
    from claude_unlimited.observation import QuotaExhausted
    with gw._lock:
        gw._runtime = {rt.profile_id: rt for rt in gw._sync_snapshot(gateway_module.load_pool()).profiles}
        gw._observe("a", QuotaExhausted(resets_at=reset), datetime.now(timezone.utc))
        gw._observe("b", QuotaExhausted(resets_at=reset), datetime.now(timezone.utc))
    assert gw.handle_grok_cli("GET", "/grok/v1/billing", "", {}, b"").status == 200
    assert len(sent) == 1


def test_an_unreachable_backend_on_a_passthrough_is_a_502_in_the_clis_shape(env, monkeypatch):
    _pool()

    def down(*a, **k):
        raise gateway_module.openai_bridge.OpenAIBridgeError("no route")

    monkeypatch.setattr(grok_cli, "send", down)
    result = Gateway().handle_grok_cli("GET", "/grok/v1/user", "", {}, b"")
    assert result.status == 502 and "Could not reach xAI" in json.loads(_drain(result))["error"]["message"]


# ---- `claude-unlimited grok` -------------------------------------------------------------------

def _launch_pool(enabled=True):
    return Pool(profiles=[
        Profile(id="a", name="Work", kind="grok", auth_mode="grok_subscription", automatic=True, enabled=True),
        Profile(id="c", name="Claude", kind="oauth", automatic=True, enabled=True),
    ], settings=Settings(grok_cli_serving=enabled))


@pytest.fixture
def launch(monkeypatch, env):
    calls = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_ensure_daemon", lambda port: True)
    monkeypatch.setattr(cli, "_fetch_placeholder_token", lambda h, p: "placeholder")
    monkeypatch.setattr(cli, "_fetch_session_token", lambda h, p, pid: f"session-{pid}")
    monkeypatch.setattr(cli.os, "execvp", lambda cmd, args: calls.append(args))
    monkeypatch.setattr(cli, "_run_tool", lambda argv, **kw: calls.append(argv) or types.SimpleNamespace(returncode=0))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    for name in ("GROK_HOME", "GROK_CLI_CHAT_PROXY_BASE_URL", "GROK_AUTH_PROVIDER_COMMAND", grok_cli.TOKEN_ENV):
        monkeypatch.setenv(name, "")    # setenv first so the launch's writes are undone afterwards
        monkeypatch.delenv(name)
    return calls


def test_grok_launches_the_real_cli_with_an_app_owned_home_and_its_args_untouched(monkeypatch, launch, env):
    monkeypatch.setattr(cli, "load_pool", _launch_pool)
    monkeypatch.setenv("GROK_HOME", str(env / "users-own-grok-home"))      # a user's own setting must not leak through
    assert cli.main(["grok", "--model", "grok-4.7", "fix the bug"]) == 0
    assert launch[0] == ["grok", "--model", "grok-4.7", "fix the bug"]
    assert os.environ["GROK_HOME"] == str(env / "grok-home")
    assert os.environ["GROK_CLI_CHAT_PROXY_BASE_URL"] == f"http://127.0.0.1:{cli.DEFAULT_PORT}/grok/v1"
    assert os.environ[grok_cli.TOKEN_ENV] == "placeholder" and os.environ["GROK_AUTH_PROVIDER_COMMAND"]
    assert (env / "grok-home").is_dir()


def test_profile_pins_one_grok_account(monkeypatch, launch):
    monkeypatch.setattr(cli, "load_pool", _launch_pool)
    assert cli.main(["grok", "--profile", "work"]) == 0
    assert os.environ[grok_cli.TOKEN_ENV] == "session-a"


def test_a_claude_account_cannot_be_pinned_for_grok(monkeypatch, launch, capsys):
    monkeypatch.setattr(cli, "load_pool", _launch_pool)
    assert cli.main(["grok", "--profile", "Claude"]) == 1
    assert launch == [] and "Available: Work" in capsys.readouterr().err


def test_grok_refuses_while_the_setting_is_off_or_without_an_account_or_the_binary(monkeypatch, launch, capsys):
    monkeypatch.setattr(cli, "load_pool", lambda: _launch_pool(enabled=False))
    assert cli.main(["grok"]) == 1 and "turned off" in capsys.readouterr().err
    monkeypatch.setattr(cli, "load_pool", lambda: Pool(profiles=[], settings=Settings(grok_cli_serving=True)))
    assert cli.main(["grok"]) == 1 and "add-grok-account" in capsys.readouterr().err
    monkeypatch.setattr(cli, "load_pool", _launch_pool)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    assert cli.main(["grok"]) == 1 and "Install Grok Build" in capsys.readouterr().err
    assert launch == []


def test_the_token_command_prints_only_the_local_credential(monkeypatch, capsys):
    monkeypatch.setenv(grok_cli.TOKEN_ENV, "local-credential")
    assert cli.main(["grok-token"]) == 0
    assert capsys.readouterr().out == "local-credential\n"
    monkeypatch.delenv(grok_cli.TOKEN_ENV)
    assert cli.main(["grok-token"]) == 1


# ---- the daemon route ------------------------------------------------------------------------------

from test_daemon_proxy_e2e import _codex_post, running_proxy_server  # noqa: E402,F401


def test_the_grok_path_needs_the_local_credential_and_never_reaches_the_claude_path(running_proxy_server):
    import claude_unlimited.daemon as daemon
    daemon._gateway._transport = lambda req: (_ for _ in ()).throw(AssertionError("reached the Claude path"))
    status, body = _codex_post(running_proxy_server, "/grok/v1/responses", "wrong")
    assert status == 401 and json.loads(body)["error"]["code"] == "invalid_api_key"
    assert "claude-unlimited grok" in json.loads(body)["error"]["message"]
    token = placeholder_token.get_or_create()
    status, body = _codex_post(running_proxy_server, "/grok/v1/responses", token)
    assert status == 400 and "turned off" in json.loads(body)["error"]["message"]      # off by default
    status, body = _codex_post(running_proxy_server, "/grok/v1/billing", token, method="GET")
    assert status == 400


def test_the_codex_route_still_says_codex(running_proxy_server):
    status, body = _codex_post(running_proxy_server, "/codex/v1/responses", "wrong")
    assert status == 401 and "claude-unlimited codex" in json.loads(body)["error"]["message"]


def test_add_grok_account_warns_about_the_identity_before_it_signs_in(monkeypatch, tmp_path, capsys):
    """The disclosure is a condition of shipping this, so it is pinned: the
    warning names the impersonation, the terms risk and the account risk, and
    it is printed before `grok login` runs."""
    from claude_unlimited import cli as cli_module

    order = []

    def fake_run_tool(argv, env=None):
        order.append(("login", argv))
        class _Done:
            returncode = 1        # stop after the warning; nothing else runs
        return _Done()

    monkeypatch.setattr(cli_module, "_run_tool", fake_run_tool)
    assert cli_module._add_grok_account_in(tmp_path / "home", False) == 1
    out = " ".join(capsys.readouterr().out.split())      # the warning is line-wrapped
    assert "identified as the grok CLI" in out
    assert "may go against their terms" in out
    assert "limited or restricted" in out
    assert order and order[0][1][:2] == ["grok", "login"]
