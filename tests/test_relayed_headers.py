"""A provider's answer gets no say on the Dashboard's own origin."""
import http.client

import claude_unlimited.daemon as daemon
from claude_unlimited import placeholder_token
from test_daemon_proxy_e2e import fake_response, running_proxy_server  # noqa: F401


def test_what_a_browser_would_act_on_is_left_out(running_proxy_server, monkeypatch):  # noqa: F811
    dropped = {"Set-Cookie": "a=b", "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Credentials": "true",
               "Clear-Site-Data": '"*"', "Refresh": "0; url=https://evil.example", "Alt-Svc": 'h3=":443"',
               "Strict-Transport-Security": "max-age=1", "Content-Security-Policy": "default-src *",
               "Link": "<https://evil.example>; rel=preload", "Cross-Origin-Resource-Policy": "cross-origin"}
    kept = {"content-type": "text/html", "request-id": "req_1", "anthropic-ratelimit-unified-status": "allowed",
            "x-codex-primary-used-percent": "3", "retry-after": "7"}
    monkeypatch.setattr(daemon._gateway, "_transport", lambda req: fake_response(200, {**dropped, **kept}))
    conn = http.client.HTTPConnection(running_proxy_server.removeprefix("http://"), timeout=5)
    conn.request("POST", "/v1/messages", b"{}", {"Authorization": f"Bearer {placeholder_token.get_or_create()}"})
    answer = conn.getresponse()
    assert answer.status == 200 and answer.read() == b'{"ok":true}'
    assert {name: answer.headers.get(name) for name in kept} == kept
    assert not [name for name in dropped if name != "Content-Security-Policy" and name in answer.headers]
    assert answer.headers.get_all("Content-Security-Policy") == [
        "default-src 'none'; frame-ancestors 'none'; sandbox"]
    assert answer.headers.get_all("X-Content-Type-Options") == ["nosniff"]
