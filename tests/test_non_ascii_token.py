"""A token with a character outside ASCII is a wrong token, not a crash."""
import socket

import pytest

from test_daemon_proxy_e2e import running_proxy_server  # noqa: F401


def _status(server, head):
    port = int(server.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(f"POST {head}\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}".encode("latin-1"))
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
    return answer.split(b"\r\n", 1)[0].split()[1:2]


@pytest.mark.parametrize("path", ["/v1/messages", "/codex/v1/responses", "/grok/v1/responses"])
def test_it_is_answered_401_on_every_route(running_proxy_server, path):  # noqa: F811
    assert _status(running_proxy_server, f"{path} HTTP/1.1\r\nAuthorization: Bearer sk-cu-caf\u00e9") == [b"401"]


def test_a_csrf_token_like_that_is_answered_403(running_proxy_server):  # noqa: F811
    assert _status(running_proxy_server, "/api/settings HTTP/1.1\r\nX-CSRF-Token: caf\u00e9") == [b"403"]
