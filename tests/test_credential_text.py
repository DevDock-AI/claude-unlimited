"""A key with a character no HTTP header can carry is refused when it is saved.
One saved earlier takes its own account out, not the whole pool, and is never
printed."""
import http.client
import json

import pytest

import claude_unlimited.connection_test as connection_test
import claude_unlimited.daemon as daemon
from claude_unlimited import activity, credential_text, export_import, oauth_credential, openai_credential, placeholder_token
from claude_unlimited import profiles as profile_repo
from claude_unlimited.config import Pool, Profile, load_pool, save_pool
from claude_unlimited.upstream import send
from test_daemon_proxy_e2e import FakeSecretStore, fake_response, running_proxy_server  # noqa: F401

SECRET = "sk-PASTED-SECRET"
BAD = {"ellipsis": SECRET + "\u2026end", "zero-width space": SECRET + "\u200b", "line break": SECRET + "\nREST",
       "no-break space": SECRET + "\u00a0x"}


class MemoryStore:
    def __init__(self):
        self.saved = {}

    def set_token(self, profile_id, token):
        self.saved[profile_id] = token

    def get_token(self, profile_id):
        return self.saved[profile_id]

    def delete_token(self, profile_id):
        self.saved.pop(profile_id, None)


@pytest.fixture
def keystore(monkeypatch):
    store = MemoryStore()
    for module in (profile_repo, export_import, connection_test):
        monkeypatch.setattr(module, "secret_store", store)
    return store


@pytest.mark.parametrize("key", BAD.values(), ids=BAD)
def test_it_is_refused_on_save_and_never_quoted(keystore, key):
    with pytest.raises(profile_repo.ValidationError) as created:
        profile_repo.create_profile(name="A", kind="api", credential=key)
    good = profile_repo.create_profile(name="A", kind="api", credential="  sk-good-key-0001\n")
    with pytest.raises(profile_repo.ValidationError) as updated:
        profile_repo.update_credential(good.id, key)
    blob = openai_credential.encode(openai_credential.StoredOpenAICredential(
        access_token=key, refresh_token="r", id_token=None, account_id="acct"))
    with pytest.raises(profile_repo.ValidationError) as login:
        profile_repo.upsert_codex_profile(name="C", account_id="acct", encoded_credential=blob)
    for said in (created, updated, login):
        assert "PASTED" not in str(said.value) and "character" in str(said.value)
    assert keystore.saved == {good.id: "sk-good-key-0001"}
    assert [p.name for p in load_pool().profiles] == ["A"]


def test_an_import_with_one_bad_key_stores_nothing(keystore):
    bundle = export_import.ParsedBundle(profiles=[
        {"name": "good", "kind": "api", "credential": "sk-good-key-0001"},
        {"name": "bad", "kind": "api", "credential": BAD["line break"]}], settings=None, activity=None)
    with pytest.raises(export_import.ExportImportError, match="'bad'") as said:
        export_import.apply_import(bundle, import_profiles=True, import_settings=False)
    assert "PASTED" not in str(said.value)
    assert keystore.saved == {} and load_pool().profiles == []


def _messages(base, session):
    conn = http.client.HTTPConnection(base.removeprefix("http://"), timeout=5)
    conn.request("POST", "/v1/messages", json.dumps({"model": "claude-haiku-4-5", "messages": []}),
                 {"Authorization": f"Bearer {placeholder_token.get_or_create()}", "X-Claude-Code-Session-Id": session})
    answer = conn.getresponse()
    return answer.status, answer.read()


@pytest.mark.parametrize("key", BAD.values(), ids=BAD)
def test_one_saved_earlier_moves_the_request_to_the_next_account(running_proxy_server, monkeypatch, capsys, key):  # noqa: F811
    monkeypatch.setattr("claude_unlimited.gateway.secret_store",
                        FakeSecretStore({"bad": key, "good": "sk-good-key-0001"}))
    save_pool(Pool(profiles=[
        Profile(id="bad", name="Bad", kind="api", automatic=True, enabled=True, priority=1),
        Profile(id="good", name="Good", kind="api", automatic=True, enabled=True, priority=2)]))
    used = []
    monkeypatch.setattr(daemon._gateway, "_transport",
                        lambda req: used.append(req.headers["x-api-key"]) or fake_response(200))
    assert [_messages(running_proxy_server, f"s{i}")[0] for i in range(2)] == [200, 200]
    assert used == ["sk-good-key-0001"] * 2
    entry = next(e for e in activity.list_events() if e.text == "Bad needs re-authentication")
    assert "PASTED" not in str(entry) and "PASTED" not in capsys.readouterr().err


def test_a_connection_test_says_what_is_wrong(keystore, monkeypatch):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api")]))
    keystore.saved["a"] = BAD["line break"]
    monkeypatch.setattr(connection_test, "_last_test_at", {})
    with pytest.raises(connection_test.ConnectionTestError) as said:
        connection_test.test_connection("a")
    assert "a line break" in str(said.value) and "PASTED" not in str(said.value)


def test_the_error_log_never_quotes_a_header_http_client_refused(running_proxy_server, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(credential_text, "problem", lambda value: None)   # as if a value got past the check
    monkeypatch.setattr("claude_unlimited.gateway.secret_store", FakeSecretStore({"a": BAD["line break"]}))
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", base_url="http://127.0.0.1:9", automatic=True)]))

    class NoSocket(http.client.HTTPConnection):
        def connect(self):
            pass
    monkeypatch.setattr("claude_unlimited.upstream.open_connection", lambda *a: NoSocket("127.0.0.1", 9))
    monkeypatch.setattr(daemon._gateway, "_transport", send)
    with pytest.raises((http.client.HTTPException, ConnectionError)):
        _messages(running_proxy_server, "s")
    log = capsys.readouterr().err
    assert "ValueError: text withheld" in log and "PASTED" not in log


def test_every_valid_credential_shape_passes():
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjF9.c2ln-_"
    login = oauth_credential.StoredOAuthCredential("sk-ant-oat01-Ab_-9", "sk-ant-ort01-Ab_-9", 1_900_000_000_000)
    good = {
        "claude login": oauth_credential.encode(login),
        "claude login, indented": json.dumps(json.loads(oauth_credential.encode(login)), indent=2) + "\n",
        "claude setup token": "sk-ant-oat01-Ab_-9",
        "codex login": openai_credential.encode(openai_credential.StoredOpenAICredential(
            access_token=jwt, refresh_token="rt_1.a/b+c=", id_token=jwt, account_id="11111111-2222-3333")),
        "codex login without a workspace": openai_credential.encode(openai_credential.StoredOpenAICredential(
            access_token=jwt, refresh_token="rt_1", id_token=None, account_id=None)),
        "grok login": openai_credential.encode(openai_credential.StoredOpenAICredential(
            access_token=jwt, refresh_token="r", account_id="user-1", client_id="c", expires_at=1.9e9)),
        "anthropic key": "sk-ant-api03-Ab_-9", "openai key": "sk-proj-Ab_-9", "gemini key": "AIzaSyAb_-9",
        "gateway key": "a/b+c==.:~!key",
    }
    assert {name: credential_text.stored_problem(raw) for name, raw in good.items()} == dict.fromkeys(good)
