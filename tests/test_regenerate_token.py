"""Regenerating the local token ends everything that was handed out before."""
import http.client
import json

import pytest

import claude_unlimited.daemon as daemon
from claude_unlimited import placeholder_token, session_tokens
from test_daemon_proxy_e2e import fake_response, running_proxy_server  # noqa: F401


def _post(base, path, headers):
    conn = http.client.HTTPConnection(base.removeprefix("http://"), timeout=5)
    conn.request("POST", path, b"{}", headers)
    answer = conn.getresponse()
    return answer.status, answer.read()


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def base(running_proxy_server, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(session_tokens, "SESSION_TOKENS_FILE", tmp_path / "session_tokens.json")
    monkeypatch.setattr(daemon._gateway, "_transport", lambda req: fake_response(200))
    return running_proxy_server


def test_a_new_local_token_ends_the_session_tokens_too(base):
    old = [placeholder_token.get_or_create(), session_tokens.get_or_create("a"),
           session_tokens.get_or_create_distribute()]
    assert [_post(base, "/v1/messages", _bearer(t))[0] for t in old] == [200] * 3
    status, body = _post(base, "/api/placeholder-token/regenerate", {"X-CSRF-Token": daemon._CSRF_TOKEN})
    assert status == 200
    assert [_post(base, "/v1/messages", _bearer(t))[0] for t in old] == [401] * 3
    assert _post(base, "/v1/messages", _bearer(json.loads(body)["token"]))[0] == 200


def test_it_says_so_when_the_session_tokens_could_not_be_ended(base, monkeypatch):
    old = [placeholder_token.get_or_create(), session_tokens.get_or_create("a")]

    def full(data):
        raise OSError("No space left on device")
    monkeypatch.setattr(session_tokens, "_save", full)
    status, body = _post(base, "/api/placeholder-token/regenerate", {"X-CSRF-Token": daemon._CSRF_TOKEN})
    assert status == 500 and "No space left on device" in json.loads(body)["message"]
    assert [_post(base, "/v1/messages", _bearer(t))[0] for t in old] == [200] * 2


def test_an_unreadable_session_token_file_is_emptied(base):
    session_tokens.get_or_create("a")
    session_tokens.SESSION_TOKENS_FILE.write_text("{cut sho")
    session_tokens.revoke_all()
    assert json.loads(session_tokens.SESSION_TOKENS_FILE.read_text()) == {}
