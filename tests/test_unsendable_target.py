"""A request path no HTTP client can send on is the request's own fault: it is
answered 400 and says nothing about any account."""
import socket

import pytest

import claude_unlimited.daemon as daemon
from claude_unlimited import placeholder_token
from claude_unlimited.router import ProfileState
from claude_unlimited.upstream import send
from test_daemon_proxy_e2e import fake_response, running_proxy_server  # noqa: F401


def _ask(base, target: bytes, method=b"POST"):
    port = int(base.rsplit(":", 1)[1])
    token = placeholder_token.get_or_create().encode()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(method + b" " + target + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer " + token
                     + b"\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
    return int(answer.split(b" ", 2)[1])


@pytest.mark.parametrize("target", [b"/v1/messages\x7f", b"/v1/messages\xc3\xa9", b"/v1/messages?x=\x01",
                                    b"/codex/v1/models?x=\x7f", b"/grok/v1/models?x=\xe9"])
@pytest.mark.parametrize("method", [b"GET", b"POST"])
def test_it_is_answered_and_cools_no_account(running_proxy_server, monkeypatch, method, target):  # noqa: F811
    class NoSocket:
        def __getattr__(self, name):
            raise AssertionError("the request was sent on")
    monkeypatch.setattr("claude_unlimited.upstream.open_connection", lambda *a: NoSocket())
    monkeypatch.setattr(daemon._gateway, "_transport", send)
    assert _ask(running_proxy_server, target, method) == 400
    monkeypatch.setattr(daemon._gateway, "_transport", lambda req: fake_response(200))
    assert _ask(running_proxy_server, b"/v1/messages") == 200
    assert daemon._gateway._runtime["a"].state == ProfileState.ELIGIBLE


def test_an_encoded_character_is_relayed(running_proxy_server, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setattr(daemon._gateway, "_transport", lambda req: sent.append(req.url) or fake_response(200))
    assert _ask(running_proxy_server, b"/v1/files/caf%C3%A9", b"GET") == 200
    assert sent == ["https://api.anthropic.com/v1/files/caf%C3%A9"]
