import pytest

from claude_unlimited import upstream
from claude_unlimited.proxy import UpstreamRequest


@pytest.mark.parametrize("method,path,body,seconds", [
    ("POST", "/v1/messages", b'{"messages":[]}', 600),
    ("POST", "/v1/messages?beta=true", b'{"messages":[],"stream": false}', 600),
    ("POST", "/v1/messages", b'{"messages":[{"role":"user","content":"\\"stream\\": true"}]}', 600),
    ("POST", "/v1/messages", b'{"messages":[],"stream":true}', 120),
    ("POST", "/v1/messages", b'{"messages":[],"stream": true}', 120),
    ("POST", "/v1/messages/count_tokens", b'{"messages":[]}', 120),
    ("GET", "/v1/models", b"", 120),
], ids=["no-stream-field", "stream-false", "stream-only-in-a-text", "stream", "stream-with-a-space", "count-tokens", "get"])
def test_an_answer_that_comes_whole_is_waited_for_longer(monkeypatch, method, path, body, seconds):
    class Opened(Exception):
        pass

    def open_connection(scheme, host, port, timeout):
        raise Opened(timeout)

    monkeypatch.setattr(upstream, "open_connection", open_connection)
    req = UpstreamRequest(url=f"https://api.example.com{path}", method=method, headers={}, body=body)
    with pytest.raises(Opened) as opened:
        upstream.send(req)
    assert opened.value.args == (seconds,)
    with pytest.raises(Opened) as opened:
        upstream.send(req, timeout=5)
    assert opened.value.args == (5,)
