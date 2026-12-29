import socket
import threading
from urllib.parse import urlsplit

import pytest

import claude_unlimited.activity as activity
import claude_unlimited.daemon as daemon
from claude_unlimited import placeholder_token, proxy
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.upstream import UpstreamResponse


class FakeConnection:
    def close(self):
        pass


class FakeSecretStore:
    def get_token(self, profile_id):
        return "REAL-OAUTH-ACCESS-TOKEN"


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(placeholder_token, "APP_DIR", tmp_path)
    monkeypatch.setattr(placeholder_token, "TOKEN_FILE", tmp_path / "placeholder_token")
    monkeypatch.setattr("claude_unlimited.gateway.secret_store", FakeSecretStore())
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")

    def no_socket(*args, **kwargs):
        raise AssertionError("a test tried to open a real upstream connection")
    monkeypatch.setattr("claude_unlimited.upstream.open_connection", no_socket)
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    srv = daemon.make_server(host="127.0.0.1", port=0)
    sent = []

    def transport(req, timeout=None):
        sent.append(req)
        return UpstreamResponse(status=200, headers={"content-type": "application/json"},
                                body_chunks=iter([b'{"ok":true}']), connection=FakeConnection())

    monkeypatch.setattr(daemon._gateway, "_transport", transport)
    monkeypatch.setattr(daemon._gateway, "_runtime", {})
    monkeypatch.setattr(daemon._gateway, "_current_profile_id", None)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_address[1], sent
    finally:
        srv.shutdown()
        t.join(timeout=2)
        srv.server_close()


def _raw(port, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(request)
        out = b""
        while chunk := s.recv(65536):
            out += chunk
    return out


def _post(port, target):
    token = placeholder_token.get_or_create()
    body = b"{}"
    answer = _raw(port, (f"POST {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\n"
                         f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                         ).encode() + body)
    return int(answer.split(b" ", 2)[1])


@pytest.mark.parametrize("target", ["@evil.example/v1/messages", ".evil.example/v1/messages",
                                    ":x@evil.example/v1/messages"])
def test_a_request_target_cannot_move_the_upstream_host(server, target):
    port, sent = server
    status = _post(port, target)
    assert sent == [], f"forwarded to {urlsplit(sent[0].url).hostname} with the account's credential"
    assert status == 400
    assert any(e.text == "Request refused: target outside the Profile's host" for e in activity.list_events())


def test_a_normal_target_still_reaches_the_profile_host(server):
    port, sent = server
    assert _post(port, "/v1/messages") == 200
    parts = urlsplit(sent[0].url)
    assert (parts.scheme, parts.hostname, parts.path) == ("https", "api.anthropic.com", "/v1/messages")


@pytest.mark.parametrize("base_url,path,ok", [
    ("https://gw.example/anthropic", "/v1/messages", True),
    ("http://127.0.0.1:8000", "/v1/messages", True),
    ("http://127.0.0.1:8000", ":8001/v1/messages", False),
    ("https://gw.example", "@evil.example/v1/messages", False),
    ("https://gw.example", "", False),
])
def test_build_upstream_request_keeps_the_base_url_host(base_url, path, ok):
    p = Profile(id="b", name="B", kind="api", base_url=base_url)
    if ok:
        url = proxy.build_upstream_request(p, "sk-key", "POST", path, {}, b"{}").url
        assert urlsplit(url).netloc == urlsplit(base_url).netloc
    else:
        with pytest.raises(ValueError):
            proxy.build_upstream_request(p, "sk-key", "POST", path, {}, b"{}")
