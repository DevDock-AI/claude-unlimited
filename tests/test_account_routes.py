"""The local token is for model calls: a route that manages the account itself
is not relayed with the account's credential."""
import http.client
import json

import pytest

import claude_unlimited.daemon as daemon
from claude_unlimited import placeholder_token
from test_daemon_proxy_e2e import fake_response, running_proxy_server  # noqa: F401


def _ask(base, method, path):
    conn = http.client.HTTPConnection(base.removeprefix("http://"), timeout=5)
    conn.request(method, path, b"{}" if method == "POST" else None,
                 {"Authorization": f"Bearer {placeholder_token.get_or_create()}"})
    answer = conn.getresponse()
    return answer.status, answer.read()


@pytest.fixture
def sent(running_proxy_server, monkeypatch):  # noqa: F811
    urls = []
    monkeypatch.setattr(daemon._gateway, "_transport", lambda req: urls.append(req.url) or fake_response(200))
    return urls


@pytest.mark.parametrize("method,path", [
    ("GET", "/v1/organizations/me"), ("GET", "/v1/organizations"), ("GET", "/v1/Organizations/x/api_keys?limit=1"),
    ("GET", "/%61pi/oauth/profile"), ("GET", "/%2561pi/oauth/profile"), ("GET", "/v1/%6frganizations/me"),
    ("GET", "/v1/messages/../organizations/me"), ("GET", "/x/../api/oauth/profile"), ("GET", "/v1//organizations/me"),
    ("POST", "/v1/organizations/users"), ("GET", "/v1/..%2fapi/oauth/profile"),
])
def test_an_account_route_is_not_relayed(running_proxy_server, sent, method, path):  # noqa: F811
    status, body = _ask(running_proxy_server, method, path)
    assert status == 403 and json.loads(body)["error"]["type"] == "permission_error"
    assert sent == []


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/messages?beta=true"), ("POST", "/v1/messages/count_tokens"), ("GET", "/v1/models?limit=1000"),
    ("GET", "/v1/files"), ("GET", "/v1/organizations_of_mine"), ("GET", "/v1/skills"),
])
def test_what_claude_code_calls_is_still_relayed(running_proxy_server, sent, method, path):  # noqa: F811
    assert _ask(running_proxy_server, method, path)[0] == 200
    assert sent == ["https://api.anthropic.com" + path.partition("?")[0]]
