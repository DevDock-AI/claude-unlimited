import json
import logging
import secrets
import socket
import threading
import urllib.error
import urllib.request

import pytest

import claude_unlimited.daemon as daemon
from claude_unlimited import placeholder_token, session_tokens
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.upstream import UpstreamResponse


class FakeConnection:
    def close(self):
        pass


class FakeSecretStore:
    def __init__(self, tokens):
        self.tokens = tokens

    def get_token(self, profile_id):
        return self.tokens[profile_id]


def fake_response(status, headers=None, body=b'{"ok":true}'):
    def chunks():
        yield body

    return UpstreamResponse(status=status, headers=headers or {"content-type": "application/json"},
                             body_chunks=chunks(), connection=FakeConnection())


@pytest.fixture
def running_proxy_server(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(placeholder_token, "APP_DIR", tmp_path)
    monkeypatch.setattr(placeholder_token, "TOKEN_FILE", tmp_path / "placeholder_token")
    monkeypatch.setattr("claude_unlimited.gateway.secret_store", FakeSecretStore({"a": "real-tok"}))
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))

    # make_server() rebuilds daemon._gateway fresh on every call, so it must
    # run BEFORE the overrides below or it would replace the instance they
    # configure.
    server = daemon.make_server(host="127.0.0.1", port=0)
    daemon._gateway._transport = lambda req: fake_response(200)
    daemon._gateway._runtime = {}
    daemon._gateway._current_profile_id = None
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        t.join(timeout=2)
        server.server_close()


def test_proxy_request_without_placeholder_token_is_401(running_proxy_server):
    req = urllib.request.Request(f"{running_proxy_server}/v1/messages", data=b"{}", method="POST")
    try:
        urllib.request.urlopen(req, timeout=10)
        assert False, "expected 401"
    except urllib.error.HTTPError as e:
        assert e.code == 401


def test_proxy_request_with_correct_placeholder_token_succeeds(running_proxy_server):
    token = placeholder_token.get_or_create()
    req = urllib.request.Request(
        f"{running_proxy_server}/v1/messages", data=b"{}", method="POST",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert resp.status == 200
        assert json.loads(resp.read()) == {"ok": True}


def test_proxy_request_with_wrong_placeholder_token_is_401(running_proxy_server):
    req = urllib.request.Request(
        f"{running_proxy_server}/v1/messages", data=b"{}", method="POST",
        headers={"Authorization": "Bearer wrong-token"},
    )
    try:
        urllib.request.urlopen(req, timeout=10)
        assert False, "expected 401"
    except urllib.error.HTTPError as e:
        assert e.code == 401


# ---- the local credential in x-api-key ----------------------------------------
# The Messages API takes an API key in x-api-key, so a client told to use the
# local token as its API key may send it there instead of in Authorization.

def _proxy_status(base, headers):
    req = urllib.request.Request(f"{base}/v1/messages", data=b"{}", method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def test_proxy_request_with_the_placeholder_in_x_api_key_succeeds(running_proxy_server):
    token = placeholder_token.get_or_create()
    assert _proxy_status(running_proxy_server, {"x-api-key": token}) == 200


def test_proxy_request_with_a_session_token_in_x_api_key_succeeds(running_proxy_server, monkeypatch, tmp_path):
    monkeypatch.setattr(session_tokens, "SESSION_TOKENS_FILE", tmp_path / "session_tokens.json")
    token = session_tokens.get_or_create("a")
    assert _proxy_status(running_proxy_server, {"x-api-key": token}) == 200


def test_proxy_request_with_a_wrong_x_api_key_is_401(running_proxy_server):
    assert _proxy_status(running_proxy_server, {"x-api-key": "wrong-token"}) == 401


def test_authorization_decides_when_x_api_key_is_sent_too(running_proxy_server):
    token = placeholder_token.get_or_create()
    base = running_proxy_server
    assert _proxy_status(base, {"Authorization": f"Bearer {token}", "x-api-key": "wrong-token"}) == 200
    assert _proxy_status(base, {"Authorization": "Bearer wrong-token", "x-api-key": token}) == 401
    # An empty Authorization header is still a sent one.
    assert _proxy_status(base, {"Authorization": "", "x-api-key": token}) == 401


@pytest.mark.parametrize("kind,auth_mode", [("oauth", "api_key"), ("api", "api_key"), ("api", "bearer")],
                         ids=["oauth", "api-key", "api-bearer"])
def test_the_local_credential_in_x_api_key_never_reaches_the_provider(running_proxy_server, kind, auth_mode):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind=kind, auth_mode=auth_mode,
                                     automatic=True, enabled=True)]))
    sent = []
    daemon._gateway._transport = lambda req: sent.append(req) or fake_response(200)
    token = placeholder_token.get_or_create()
    assert _proxy_status(running_proxy_server, {"x-api-key": token}) == 200
    (req,) = sent
    assert not any(token in value for value in req.headers.values())
    upstream_auth = {k.lower(): v for k, v in req.headers.items()
                     if k.lower() in ("authorization", "x-api-key")}
    if kind == "api" and auth_mode == "api_key":
        assert upstream_auth == {"x-api-key": "real-tok"}
    else:
        assert upstream_auth == {"authorization": "Bearer real-tok"}


def test_a_presented_x_api_key_is_never_logged(running_proxy_server, caplog, capfd, tmp_path):
    caplog.set_level(logging.DEBUG)
    token, wrong = placeholder_token.get_or_create(), secrets.token_hex(8)
    assert _proxy_status(running_proxy_server, {"x-api-key": token}) == 200
    assert _proxy_status(running_proxy_server, {"x-api-key": wrong}) == 401
    out, err = capfd.readouterr()
    written = "".join(p.read_bytes().decode("latin-1") for p in tmp_path.rglob("*")
                      if p.is_file() and p.name != "placeholder_token")
    for value in (token, wrong):
        assert value not in caplog.text + out + err + written


def test_the_capacity_guards_400_reaches_the_client_in_anthropics_exact_shape(monkeypatch, tmp_path):
    """docs/adr/0009: Claude Code's reactive compaction keys on this envelope
    and this wording — invalid_request_error, "prompt is too long: N tokens >
    M maximum", no [claude-unlimited] prefix, and never overloaded_error."""
    import threading
    from claude_unlimited import daemon

    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(placeholder_token, "APP_DIR", tmp_path)
    monkeypatch.setattr(placeholder_token, "TOKEN_FILE", tmp_path / "placeholder_token")
    monkeypatch.setattr("claude_unlimited.gateway.secret_store", FakeSecretStore({"c": "tok"}))
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    save_pool(Pool(profiles=[Profile(id="c", name="C", kind="codex", auth_mode="chatgpt_subscription",
                                     automatic=True, enabled=True)]))
    monkeypatch.setattr("claude_unlimited.gateway.openai_bridge.run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not reach OpenAI")))

    server = daemon.make_server(host="127.0.0.1", port=0)
    daemon._gateway._runtime = {}
    daemon._gateway._current_profile_id = None
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        body = json.dumps({"model": "claude-opus-5", "stream": True,
                           "messages": [{"role": "user", "content": "x" * 1_200_000}]}).encode()
        token = placeholder_token.get_or_create()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/messages", data=body, method="POST",
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=5)
            assert False, "expected 400"
        except urllib.error.HTTPError as e:
            assert e.code == 400
            assert e.headers.get("Retry-After") is None
            payload = json.loads(e.read())
        from claude_unlimited import gpt_windows
        estimate = gpt_windows.estimate_input_tokens(body, json.loads(body))
        assert payload == {"type": "error",
                           "error": {"type": "invalid_request_error",
                                     "message": f"prompt is too long: {estimate} tokens > 226400 maximum"}}
    finally:
        server.shutdown()
        t.join(timeout=2)
        server.server_close()


# ---- keep-alive for a slow upstream -------------------------------------------
# Claude Code abandons a request that has no response headers after its
# first-byte window and retries it ("Waiting for API response · will retry").
# A streaming request whose upstream is slow gets 200 + SSE pings instead.

def _slow(response, released: threading.Event):
    def transport(req):
        released.wait(5)
        return response
    return transport


def _stream_request(base, body=b'{"stream": true, "messages": []}'):
    token = placeholder_token.get_or_create()
    return urllib.request.Request(f"{base}/v1/messages", data=body, method="POST",
                                  headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
def fast_keepalive(monkeypatch):
    monkeypatch.setattr(daemon, "_KEEPALIVE_AFTER_SECONDS", 0.05)
    monkeypatch.setattr(daemon, "_KEEPALIVE_INTERVAL_SECONDS", 0.05)


def test_a_slow_stream_gets_headers_and_pings_then_the_real_stream(running_proxy_server, fast_keepalive):
    released = threading.Event()
    sse = b'event: message_start\ndata: {"type": "message_start"}\n\n'
    daemon._gateway._transport = _slow(
        fake_response(200, {"content-type": "text/event-stream"}, body=sse), released)

    with urllib.request.urlopen(_stream_request(running_proxy_server), timeout=5) as resp:
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("text/event-stream")
        # The upstream answers only once two pings are here, so a slow machine
        # cannot turn this into a race against a timer.
        data = resp.read(2 * len(daemon._SSE_PING))
        assert data == 2 * daemon._SSE_PING
        released.set()
        data += resp.read()
    assert data.endswith(sse)


def test_a_slow_upstream_error_arrives_as_the_providers_own_sse_error(running_proxy_server, fast_keepalive):
    released = threading.Event()
    envelope = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    daemon._gateway._transport = _slow(fake_response(529, body=json.dumps(envelope).encode()), released)
    threading.Timer(0.2, released.set).start()

    with urllib.request.urlopen(_stream_request(running_proxy_server), timeout=5) as resp:
        data = resp.read()
    last = data.rstrip(b"\n").split(b"\n\n")[-1]
    assert last.startswith(b"event: error\ndata: ")
    assert json.loads(last.split(b"data: ", 1)[1]) == envelope


def test_a_fast_stream_is_untouched(running_proxy_server):
    daemon._gateway._transport = lambda req: fake_response(200, body=b"payload")
    with urllib.request.urlopen(_stream_request(running_proxy_server), timeout=5) as resp:
        assert resp.read() == b"payload"


def test_a_slow_non_streaming_request_gets_no_pings(running_proxy_server, fast_keepalive):
    # Nothing to put a ping into: a JSON reply must stay a JSON reply.
    released = threading.Event()
    daemon._gateway._transport = _slow(fake_response(200), released)
    threading.Timer(0.2, released.set).start()
    body = b'{"stream": false, "messages": [{"role": "user", "content": "\\"stream\\": true"}]}'
    with urllib.request.urlopen(_stream_request(running_proxy_server, body), timeout=5) as resp:
        assert resp.read() == b'{"ok":true}'


@pytest.mark.parametrize("method,path,body,expected", [
    ("POST", "/v1/messages", b'{"stream": true}', True),
    ("POST", "/v1/messages?beta=true", b'{"stream": true}', True),
    ("POST", "/v1/messages", b'{"stream": false}', False),
    ("POST", "/v1/messages/count_tokens", b'{"stream": true}', False),
    ("POST", "/v1/messages", b"not json", False),
    ("GET", "/v1/messages", b'{"stream": true}', False),
])
def test_only_streaming_message_calls_want_a_keepalive(method, path, body, expected):
    assert daemon._wants_event_stream(method, path, body) is expected


def _post(base, body, token):
    req = urllib.request.Request(f"{base}/v1/messages", data=body, method="POST",
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _codex_post(base, path, token, method="POST"):
    req = urllib.request.Request(f"{base}{path}", data=b'{"model":"gpt-5.5","input":[]}' if method == "POST" else None,
                                 method=method, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _json_body(size, stream=False):
    """A valid /v1/messages JSON body of about `size` bytes, padded with text
    (as a base64 image would be)."""
    head = json.dumps({"model": "claude-haiku-4-5", "max_tokens": 8, "stream": stream,
                       "messages": [{"role": "user", "content": "x"}], "pad": ""}).encode()
    return head[:-2] + b"a" * (size - len(head)) + b'"}'


def test_body_over_the_old_20mb_cap_is_forwarded(running_proxy_server):
    token = placeholder_token.get_or_create()
    assert _post(running_proxy_server, _json_body(25_000_000), token)[0] == 200


def test_streamed_body_over_the_old_20mb_cap_is_forwarded(running_proxy_server):
    # Claude Code always sends stream:true, which takes the keep-alive path.
    token = placeholder_token.get_or_create()
    assert _post(running_proxy_server, _json_body(25_000_000, stream=True), token)[0] == 200


@pytest.mark.parametrize("stream", [False, True])
def test_body_over_the_upstream_limit_gets_anthropics_413_request_too_large(running_proxy_server, stream):
    from claude_unlimited.proxy import MESSAGES_MAX_REQUEST_BYTES
    token = placeholder_token.get_or_create()
    status, raw = _post(running_proxy_server, _json_body(MESSAGES_MAX_REQUEST_BYTES + 1000, stream=stream), token)
    assert status == 413
    payload = json.loads(raw)
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "request_too_large"
    assert payload["error"]["message"]
    assert "[claude-unlimited]" not in payload["error"]["message"]


def test_body_over_every_providers_limit_is_drained_and_gets_413(running_proxy_server):
    from claude_unlimited.proxy import MAX_REQUEST_BYTES
    token = placeholder_token.get_or_create()
    status, raw = _post(running_proxy_server, b"x" * (MAX_REQUEST_BYTES + 1), token)
    assert status == 413
    assert json.loads(raw)["error"]["type"] == "request_too_large"


def test_the_codex_cli_path_never_reaches_the_claude_code_path(running_proxy_server):
    """Issue #7: an OpenAI body under /codex/v1 that fell through to the
    generic proxy would be relayed to whichever Claude account is current.
    Off by default, it is a clear 400 in OpenAI's error shape instead."""
    daemon._gateway._transport = lambda req: (_ for _ in ()).throw(AssertionError("reached the Claude path"))
    token = placeholder_token.get_or_create()
    status, body = _codex_post(running_proxy_server, "/codex/v1/responses", token)
    assert status == 400
    assert "turned off" in json.loads(body)["error"]["message"]
    status, body = _codex_post(running_proxy_server, "/codex/v1/models", token, method="GET")
    assert status == 404 and "error" in json.loads(body)


def test_the_codex_cli_path_needs_the_local_credential(running_proxy_server):
    status, body = _codex_post(running_proxy_server, "/codex/v1/responses", "wrong")
    assert status == 401
    assert json.loads(body)["error"]["code"] == "invalid_api_key"


def test_codex_cli_body_over_every_providers_limit_is_drained_and_gets_openai_413(running_proxy_server):
    from claude_unlimited.proxy import MAX_REQUEST_BYTES
    token = placeholder_token.get_or_create()
    daemon._gateway.handle_codex_cli = lambda *a, **k: (_ for _ in ()).throw(AssertionError("buffered"))
    req = urllib.request.Request(f"{running_proxy_server}/codex/v1/responses", data=b"x" * (MAX_REQUEST_BYTES + 1),
                                 method="POST", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    assert status == 413
    assert json.loads(raw)["error"]["type"] == "request_too_large"


# ---- a request body sent in chunks ---------------------------------------------

def _chunked_post(base, path, raw_body, extra_headers=""):
    """Sends `raw_body` as it is, ends the upload, and reads the answer."""
    host, port = base.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=30) as sock:
        sock.sendall((f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
                      f"Authorization: Bearer {placeholder_token.get_or_create()}\r\n"
                      f"Transfer-Encoding: Chunked\r\n{extra_headers}\r\n").encode() + raw_body)
        sock.shutdown(socket.SHUT_WR)
        with sock.makefile("rb") as answer:
            head, _, body = answer.read().partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body)


CHUNKED_JSON = (b'2;name="a value"\r\n{"\r\n' b'A\r\nmodel":"x"\r\n' b'0b\r\n,"input":[]\r\n' b'1\r\n}\r\n'
                b"0\r\nX-Checksum: 1\r\n\r\n")


def test_a_chunked_body_reaches_the_provider_whole(running_proxy_server):
    sent = []
    daemon._gateway._transport = lambda req: sent.append(req) or fake_response(200)
    assert _chunked_post(running_proxy_server, "/v1/messages", CHUNKED_JSON) == (200, {"ok": True})
    (req,) = sent
    assert json.loads(req.body) == {"model": "x", "input": []}
    assert "transfer-encoding" not in {k.lower() for k in req.headers}


def test_a_chunked_body_from_the_codex_cli_is_read(running_proxy_server):
    bodies = []
    daemon._gateway.handle_codex_cli = lambda headers, body, **k: bodies.append(body) or daemon.GatewayResult(
        status=200, headers={}, body_chunks=[b"{}"], profile_id="a")
    assert _chunked_post(running_proxy_server, "/codex/v1/responses", CHUNKED_JSON)[0] == 200
    assert [json.loads(b) for b in bodies] == [{"model": "x", "input": []}]


@pytest.mark.parametrize("path", ["/v1/messages", "/codex/v1/responses"])
@pytest.mark.parametrize("raw_body,extra_headers", [
    (b"Z\r\n{}\r\n0\r\n\r\n", ""),
    (b"-2\r\n{}\r\n0\r\n\r\n", ""),
    (b"2\r\n{}}}0\r\n\r\n", ""),
    (b"2\r\n{}\r\n", ""),
    (b"9\r\n{}", ""),
    (b"2\r\n{}\r\n0\r\nX-Checksum: 1", ""),
    (b"2\r\n{}\r\n0\r\n\r\n", "Content-Length: 2\r\n"),
    (b"2\r\n{}\r\n0\r\n\r\n", "Transfer-Encoding: gzip\r\n"),
], ids=["no-size", "negative-size", "longer-than-its-size", "no-last-chunk", "cut-in-a-chunk", "cut-in-the-trailer",
        "with-content-length", "other-encoding"])
def test_a_chunked_body_whose_end_is_unclear_is_a_400(running_proxy_server, path, raw_body, extra_headers):
    refuse = lambda *a, **k: (_ for _ in ()).throw(AssertionError("sent on"))  # noqa: E731
    daemon._gateway._transport = daemon._gateway.handle_codex_cli = refuse
    status, payload = _chunked_post(running_proxy_server, path, raw_body, extra_headers)
    assert status == 400
    assert payload["error"]["type"] == "invalid_request_error"
    assert "request body" in payload["error"]["message"]


@pytest.mark.parametrize("path", ["/v1/messages", "/codex/v1/responses"])
def test_a_chunked_body_over_the_limit_is_drained_and_gets_413(running_proxy_server, monkeypatch, path):
    monkeypatch.setattr(daemon, "MAX_REQUEST_BYTES", 5)
    # Far more than the sockets hold, so the client is still sending when the limit is passed.
    raw_body = b"4\r\naaaa\r\n" + (b"100000\r\n" + b"a" * 0x100000 + b"\r\n") * 16 + b"0\r\n\r\n"
    status, payload = _chunked_post(running_proxy_server, path, raw_body)
    assert (status, payload["error"]["type"]) == (413, "request_too_large")


def test_only_a_real_upstream_overload_is_reported_as_overloaded_error():
    from claude_unlimited import daemon
    from claude_unlimited.gateway import GatewayResult
    for error, expected in [("upstream_overloaded", "overloaded_error"), ("upstream_unreachable", "api_error"),
                            ("no_eligible_profile", "api_error"), ("all_profiles_exhausted", "api_error")]:
        status, payload = daemon._proxy_error_payload(GatewayResult(status=503, headers={}, body_chunks=None,
                                                                    profile_id=None, error=error))
        assert status == 503 and payload["error"]["type"] == expected
        assert payload["error"]["message"].startswith("[claude-unlimited]")
