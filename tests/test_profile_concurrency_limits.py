"""An api or codex Profile's max_concurrency and background_max_concurrency:
how many turns it is sent at once, and how many of those subagents may hold."""

import errno
import gc
import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import claude_unlimited.gateway as gateway_module
import claude_unlimited.profiles as profile_repo
from claude_unlimited import config, connectors, daemon, export_import, openai_credential
from claude_unlimited.config import Pool, Profile, load_pool, save_pool
from claude_unlimited.gateway import Gateway, GatewayResult
from claude_unlimited.openai_bridge import OpenAIBridgeError, OpenAIBridgeResult
from claude_unlimited.router import ProfileState
from claude_unlimited.upstream import UpstreamResponse

SERVER_URL = "http://model.test"
SUBAGENT = {"x-claude-code-session-id": "s1", "x-claude-code-agent-id": "agent-1"}
OTHER_SUBAGENT = {"x-claude-code-session-id": "s1", "x-claude-code-agent-id": "agent-2"}


class FakeSecretStore:
    def __init__(self):
        self.tokens = {"s": "test-key-server", "b": "test-key-backup"}

    def get_token(self, profile_id):
        return self.tokens[profile_id]

    def set_token(self, profile_id, value):
        self.tokens[profile_id] = value

    def delete_token(self, profile_id):
        self.tokens.pop(profile_id, None)

    def has_token(self, profile_id):
        return profile_id in self.tokens


@pytest.fixture
def store(monkeypatch):
    fake = FakeSecretStore()
    monkeypatch.setattr(gateway_module, "secret_store", fake)
    monkeypatch.setattr(profile_repo, "secret_store", fake)
    monkeypatch.setattr(export_import, "secret_store", fake)
    return fake


def _server(**overrides) -> Profile:
    fields = dict(id="s", name="Server", kind="api", base_url=SERVER_URL, priority=1,
                  automatic=True, enabled=True, max_concurrency=2)
    fields.update(overrides)
    return Profile(**fields)


def _backup(**overrides) -> Profile:
    return _server(**{"id": "b", "name": "Backup", "base_url": "http://backup.test", "priority": 2,
                      "max_concurrency": None, **overrides})


def _codex(**overrides) -> Profile:
    return _server(**{"kind": "codex", "auth_mode": "chatgpt_subscription", "base_url": None,
                      "max_concurrency": 1, **overrides})


def _bridge(monkeypatch, sent: list, status: int = 200, error: Exception = None):
    def run(profile, credential, body, **kwargs):
        sent.append(profile.id)
        if error is not None:
            raise error
        return OpenAIBridgeResult(status=status, headers={}, body_chunks=iter(
            [b"event: message_stop\ndata: {}\n\n"] * 2))

    monkeypatch.setattr(gateway_module.openai_bridge, "run", run)


def _turn(stream: bool = False) -> bytes:
    return json.dumps({"model": "claude-opus-5", "max_tokens": 1024, "stream": stream,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()


class _Conn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _transport(sent: list, connections: list = None):
    def transport(req):
        sent.append(req.url)
        conn = _Conn()
        if connections is not None:
            connections.append(conn)
        return UpstreamResponse(status=200, headers={}, body_chunks=iter([b"a", b"b", b"c"]), connection=conn)
    return transport


def _gateway(sent: list, wait: float = 0.05, connections: list = None) -> Gateway:
    gw = Gateway(transport=_transport(sent, connections))
    gw.SLOT_WAIT_SECONDS = wait
    return gw


def _drain(result):
    if result.body_chunks:
        list(result.body_chunks)
    return result


def test_a_turn_over_the_limit_waits_then_gets_profile_busy(store):
    save_pool(Pool(profiles=[_server()]))
    sent = []
    gw = _gateway(sent)
    first = gw.handle("POST", "/v1/messages", {}, _turn())
    second = gw.handle("POST", "/v1/messages", {}, _turn())
    assert (first.status, second.status) == (200, 200)

    busy = gw.handle("POST", "/v1/messages", {}, _turn())

    assert busy.status == 503 and busy.error == "profile_busy"
    assert "all request slots are busy (2 of 2)" in busy.error_detail
    assert len(sent) == 2, "the server must not be sent a third turn"
    # A finished response gives its slot back.
    _drain(first)
    assert _drain(gw.handle("POST", "/v1/messages", {}, _turn())).status == 200
    assert len(sent) == 3


def test_a_waiting_turn_is_served_once_a_slot_frees(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    sent = []
    gw = _gateway(sent, wait=10.0)
    held = gw.handle("POST", "/v1/messages", {}, _turn())
    releaser = threading.Timer(0.2, _drain, args=(held,))
    started = time.monotonic()
    releaser.start()

    result = _drain(gw.handle("POST", "/v1/messages", {}, _turn()))

    releaser.join()
    assert result.status == 200 and result.profile_id == "s"
    assert time.monotonic() - started >= 0.15
    assert len(sent) == 2


def test_subagents_hold_at_most_their_share_and_the_main_agent_still_gets_a_slot(store):
    save_pool(Pool(profiles=[_server(max_concurrency=2, background_max_concurrency=1)]))
    sent = []
    gw = _gateway(sent)
    held = gw.handle("POST", "/v1/messages", SUBAGENT, _turn())
    assert held.status == 200

    refused = gw.handle("POST", "/v1/messages", OTHER_SUBAGENT, _turn())
    main = gw.handle("POST", "/v1/messages", {}, _turn())

    assert refused.status == 503 and "all slots for subagents are busy (1 of 1)" in refused.error_detail
    assert main.status == 200 and main.profile_id == "s"
    assert len(sent) == 2


def test_a_subagent_turn_refused_because_every_slot_is_taken_says_so(store):
    save_pool(Pool(profiles=[_server(max_concurrency=2, background_max_concurrency=1)]))
    sent = []
    gw = _gateway(sent)
    held = [gw.handle("POST", "/v1/messages", {}, _turn()) for _ in range(2)]

    refused = gw.handle("POST", "/v1/messages", SUBAGENT, _turn())

    assert [r.status for r in held] == [200, 200]
    assert refused.error == "profile_busy"
    assert "all request slots are busy (2 of 2)" in refused.error_detail


def test_a_codex_profile_is_sent_no_more_turns_than_its_limit(store, monkeypatch):
    save_pool(Pool(profiles=[_codex()]))
    sent = []
    _bridge(monkeypatch, sent)
    gw = _gateway([])
    first = gw.handle("POST", "/v1/messages", {}, _turn(stream=True))

    busy = gw.handle("POST", "/v1/messages", {}, _turn(stream=True))

    assert first.status == 200
    assert busy.error == "profile_busy" and "(1 of 1)" in busy.error_detail
    assert sent == ["s"]
    _drain(first)
    assert _drain(gw.handle("POST", "/v1/messages", {}, _turn(stream=True))).status == 200
    assert sent == ["s", "s"] and not gw._slots["s"]


def test_a_codex_body_closed_before_it_was_read_gives_its_slot_back(store, monkeypatch):
    save_pool(Pool(profiles=[_codex()]))
    _bridge(monkeypatch, [])
    gw = _gateway([])

    gw.handle("POST", "/v1/messages", {}, _turn(stream=True)).body_chunks.close()

    assert not gw._slots["s"] and "s" not in gw._in_flight


@pytest.mark.parametrize("status, error, pinned", [
    (200, OpenAIBridgeError("no route"), False), (200, OpenAIBridgeError("no route"), True), (429, None, False)])
def test_a_codex_attempt_without_an_answer_gives_its_slot_back(store, monkeypatch, status, error, pinned):
    save_pool(Pool(profiles=[_codex()]))
    sent = []
    _bridge(monkeypatch, sent, status, error)
    gw = _gateway([])

    _drain(gw.handle("POST", "/v1/messages", {}, _turn(), forced_profile_id="s" if pinned else None))

    assert sent == ["s"] and not gw._slots["s"]


def test_an_exception_in_a_codex_turn_gives_its_slot_back(store, monkeypatch):
    save_pool(Pool(profiles=[_codex()]))
    _bridge(monkeypatch, [])
    gw = _gateway([])
    monkeypatch.setattr(gw, "_persist", _fail)

    with pytest.raises(OSError):
        gw.handle("POST", "/v1/messages", {}, _turn())

    assert not gw._slots["s"] and "s" not in gw._in_flight


def test_a_request_no_profile_can_be_sent_gives_its_slot_back(store, monkeypatch):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    gw = _gateway([])

    def refuse(*args, **kwargs):
        raise ValueError("invalid request")

    monkeypatch.setattr(gateway_module, "build_upstream_request", refuse)

    assert gw.handle("POST", "/v1/messages", {}, _turn()).error == "bad_request"
    assert not gw._slots["s"]


def test_a_failed_attempt_gives_its_slot_back(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(ConnectionRefusedError("refused")))
    gw.SLOT_WAIT_SECONDS = 0.05

    result = gw.handle("POST", "/v1/messages", {}, _turn())

    assert result.status == 503 and result.error != "profile_busy"
    assert not gw._slots.get("s")


def test_a_turn_that_moves_on_after_an_error_gives_its_slot_back(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1), _backup()]))
    sent = []

    def transport(req):
        sent.append(req.url)
        return UpstreamResponse(status=500 if SERVER_URL in req.url else 200, headers={},
                                body_chunks=iter([b"a"]), connection=_Conn())
    gw = Gateway(transport=transport)
    gw.SLOT_WAIT_SECONDS = 0.05

    result = _drain(gw.handle("POST", "/v1/messages", {}, _turn()))

    assert (result.status, result.profile_id, len(sent)) == (200, "b", 2)
    assert not gw._slots["s"] and "s" not in gw._in_flight


def test_only_a_turn_takes_a_slot(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    sent = []
    gw = _gateway(sent)
    held = gw.handle("POST", "/v1/messages", {}, _turn())

    counted = gw.handle("POST", "/v1/messages/count_tokens", {}, _turn())

    assert counted.status == 200 and len(sent) == 2
    assert held.status == 200


def test_a_slot_with_no_progress_for_the_idle_bound_is_dropped(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    sent = []
    gw = _gateway(sent)
    gw._SLOT_IDLE_SECONDS = 0.01
    held = gw.handle("POST", "/v1/messages", {}, _turn())
    time.sleep(0.05)

    assert _drain(gw.handle("POST", "/v1/messages", {}, _turn())).status == 200
    assert held.status == 200


def test_a_long_stream_keeps_its_slot_while_chunks_arrive(store):
    """The bound is on silence, not on age: a stream older than it that is
    still delivering chunks is live and keeps its slot."""
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    sent = []
    gw = _gateway(sent, wait=0.0)
    gw._SLOT_IDLE_SECONDS = 0.5
    gw._IN_FLIGHT_MAX_SECONDS = 0.5
    stream = iter(gw.handle("POST", "/v1/messages", {}, _turn()).body_chunks)
    for _ in range(2):
        time.sleep(0.3)
        next(stream)
    time.sleep(0.1)

    busy = gw.handle("POST", "/v1/messages", {}, _turn())

    assert busy.error == "profile_busy" and len(sent) == 1


@pytest.mark.parametrize("stream", [True, False])
def test_a_codex_turn_that_is_thinking_keeps_its_slot(store, monkeypatch, stream):
    """What the model sends while it thinks is not for the client, so no chunk
    says that the turn is alive; and a turn that wants no stream has none."""
    save_pool(Pool(profiles=[_codex(auth_mode="api_key")]))
    store.set_token("s", openai_credential.encode(openai_credential.StoredOpenAICredential("test-key", None, None)))
    opened, answered = [], threading.Event()

    class Response:
        status = 200

        def getheaders(self):
            return []

        def read1(self, size):
            if answered.wait(0.05):
                return b""
            return b'event: x\ndata: {"type": "response.reasoning_summary_text.delta", "delta": "hm"}\n\n'

    class Connection:
        def __init__(self, *args, **kwargs):
            opened.append(self)

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(gateway_module.openai_bridge.http.client, "HTTPSConnection", Connection)
    gw = _gateway([], wait=0.0)
    gw._SLOT_IDLE_SECONDS = 1.0
    turn = threading.Thread(target=lambda: _drain(gw.handle("POST", "/v1/messages", {}, _turn(stream=stream))))
    turn.start()
    time.sleep(1.5)
    threading.Timer(5, answered.set).start()   # so that a second turn that is sent after all ends too

    busy = gw.handle("POST", "/v1/messages", {}, _turn(stream=stream))

    answered.set()
    turn.join(20)
    assert busy.error == "profile_busy" and len(opened) == 1
    assert not gw._slots["s"]


def test_a_body_closed_before_it_was_read_gives_its_slot_back_and_closes_upstream(store):
    """A generator's `finally` never runs when it is closed before its
    first chunk: the client left before the headers went out."""
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    sent, connections = [], []
    gw = _gateway(sent, connections=connections)
    first = gw.handle("POST", "/v1/messages", {}, _turn())

    first.body_chunks.close()

    assert connections[0].closed
    assert _drain(gw.handle("POST", "/v1/messages", {}, _turn())).status == 200


def test_a_body_dropped_unread_gives_its_slot_back(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    sent = []
    gw = _gateway(sent)
    first = gw.handle("POST", "/v1/messages", {}, _turn())
    del first
    gc.collect()

    assert _drain(gw.handle("POST", "/v1/messages", {}, _turn())).status == 200


def test_a_waiting_turn_whose_client_left_is_never_sent(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    sent = []
    gw = _gateway(sent, wait=30.0)
    held = gw.handle("POST", "/v1/messages", {}, _turn())
    gone = threading.Event()
    threading.Timer(0.1, gone.set).start()
    started = time.monotonic()

    result = gw.handle("POST", "/v1/messages", {}, _turn(), client_gone=gone)

    assert result.error == "client_disconnected"
    assert time.monotonic() - started < 5
    _drain(held)
    assert len(sent) == 1


def _start_turns(gw: Gateway, count: int, **kwargs):
    """`count` turns sent from threads; returns (threads, their results)."""
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        _drain(gw.handle("POST", "/v1/messages", {}, _turn(), **kwargs)))) for _ in range(count)]
    for thread in threads:
        thread.start()
    return threads, results


def test_turns_waiting_for_a_server_that_stops_answering_go_to_another_account(store):
    """The turn that holds the slot times out and cools the Profile down. The
    waiters must not take the slot one after another and time out too."""
    save_pool(Pool(profiles=[_server(max_concurrency=1, force_model="local-model"), _backup()]))
    to_server, to_backup = [], []
    reached, hang_up = threading.Event(), threading.Event()

    def transport(req):
        if not req.url.startswith(SERVER_URL):
            to_backup.append(json.loads(req.body)["model"])
            return UpstreamResponse(status=200, headers={}, body_chunks=iter([b"a"]), connection=_Conn())
        to_server.append(req.url)
        reached.set()
        hang_up.wait(10)
        raise TimeoutError("timed out")

    gw = Gateway(transport=transport)
    gw.SLOT_WAIT_SECONDS = 30.0
    first, first_result = _start_turns(gw, 1)
    assert reached.wait(5)
    waiting, waited = _start_turns(gw, 3)
    time.sleep(0.2)
    hang_up.set()
    for thread in first + waiting:
        thread.join(20)

    assert len(to_server) == 1
    assert [r.profile_id for r in first_result + waited] == ["b"] * 4
    assert to_backup.count("claude-opus-5") >= 3, "a turn never sent to the server keeps the model it asked for"


def test_a_pinned_turn_keeps_waiting_for_its_own_profile_when_that_cools_down(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1), _backup()]))
    sent = []
    gw = _gateway(sent, wait=30.0)
    gw._SLOT_POLL_SECONDS = 0.02
    held = gw.handle("POST", "/v1/messages", {}, _turn())
    waiting, waited = _start_turns(gw, 1, forced_profile_id="s")
    time.sleep(0.1)
    with gw._lock:
        gw._observe_network_failure("s", datetime.now(timezone.utc))
    time.sleep(0.4)
    assert waited == []

    _drain(held)
    waiting[0].join(20)

    assert waited[0].status == 200 and waited[0].profile_id == "s"


def test_a_turn_is_routed_again_when_its_profile_is_disabled_while_it_waits(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1), _backup()]))
    sent = []
    gw = _gateway(sent, wait=30.0)
    held = gw.handle("POST", "/v1/messages", {}, _turn())
    waiting, waited = _start_turns(gw, 1)
    time.sleep(0.1)

    profile_repo.update_profile("s", enabled=False)
    waiting[0].join(20)

    assert waited[0].profile_id == "b"
    assert held.status == 200


def test_a_limit_cleared_while_a_turn_waits_lets_it_through(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    sent = []
    gw = _gateway(sent, wait=5.0)
    held = gw.handle("POST", "/v1/messages", {}, _turn())
    waiting, waited = _start_turns(gw, 1)
    time.sleep(0.1)

    profile_repo.update_profile("s", max_concurrency=None)
    waiting[0].join(20)

    assert waited[0].status == 200 and len(sent) == 2
    assert held.status == 200


def test_a_turn_routed_again_does_not_start_a_new_two_minute_wait(store, monkeypatch):
    save_pool(Pool(profiles=[_server(max_concurrency=1), _backup(max_concurrency=1)]))
    gw = _gateway([])
    deadlines = []

    def acquire(profile, is_subagent, deadline, **kwargs):
        deadlines.append(deadline)
        return None, "changed" if len(deadlines) == 1 else "busy"

    monkeypatch.setattr(gw, "_acquire_slot", acquire)

    assert gw.handle("POST", "/v1/messages", {}, _turn()).error == "profile_busy"
    assert len(deadlines) == 2 and deadlines[0] == deadlines[1]


def test_a_retry_after_counts_from_the_answer_not_from_before_the_wait(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    answers = [UpstreamResponse(status=200, headers={}, body_chunks=iter([b"a"]), connection=_Conn()),
               UpstreamResponse(status=429, headers={"retry-after": "60"}, body_chunks=iter([b"{}"]),
                                connection=_Conn())]
    gw = Gateway(transport=lambda req: answers.pop(0))
    gw.SLOT_WAIT_SECONDS = 30.0
    held = gw.handle("POST", "/v1/messages", {}, _turn())
    waiting, waited = _start_turns(gw, 1)
    time.sleep(0.3)
    freed_at = datetime.now(timezone.utc)
    _drain(held)
    waiting[0].join(20)

    assert waited[0].status == 429
    assert gw._runtime["s"].state == ProfileState.COOLDOWN
    assert gw._runtime["s"].cooldown_until >= freed_at + timedelta(seconds=60)


def test_the_upstream_connection_is_closed_before_its_slot_is_given_back(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    held_at_close = []

    class Conn:
        def close(self):
            held_at_close.append(len(gw._slots["s"]))

    gw = Gateway(transport=lambda req: UpstreamResponse(
        status=200, headers={}, body_chunks=iter([b"a"]), connection=Conn()))

    gw.handle("POST", "/v1/messages", {}, _turn()).body_chunks.close()

    assert held_at_close == [1]
    assert not gw._slots["s"]


def test_a_body_collected_by_a_thread_that_holds_the_gateway_lock_does_not_block_it(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    gw = _gateway([])
    collected = threading.Event()

    def collect():
        with gw._lock:
            gc.collect()
        collected.set()

    gc.disable()
    try:
        cycle = [gw.handle("POST", "/v1/messages", {}, _turn())]
        cycle.append(cycle)
        del cycle
        threading.Thread(target=collect, daemon=True).start()
        assert collected.wait(5)
    finally:
        gc.enable()

    assert _drain(gw.handle("POST", "/v1/messages", {}, _turn())).status == 200


def _fail(*args, **kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.parametrize("step", ["_transport", "classify", "_observe", "_persist", "_wrap_with_usage_capture"])
def test_an_exception_after_the_slot_was_taken_gives_it_back(store, monkeypatch, step):
    """Each step a turn goes through between its slot and its answer. The
    next turn must not wait for the idle bound to pass, and the connection
    is closed first, so the server is never sent one turn too many."""
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    held_at_close = []

    class Conn:
        def close(self):
            held_at_close.append(len(gw._slots["s"]))

    gw = Gateway(transport=lambda req: UpstreamResponse(
        status=200, headers={}, body_chunks=iter([b"a"]), connection=Conn()))
    gw.SLOT_WAIT_SECONDS = 0.0
    with monkeypatch.context() as broken:
        if step == "_transport":
            broken.setattr(gw, step, lambda req: 1 / 0)
        else:
            broken.setattr(gw if hasattr(gw, step) else gateway_module, step, _fail)
        with pytest.raises((OSError, ZeroDivisionError)):
            gw.handle("POST", "/v1/messages", {}, _turn())

    assert held_at_close == ([] if step == "_transport" else [1])
    assert not gw._slots["s"] and "s" not in gw._in_flight
    assert _drain(gw.handle("POST", "/v1/messages", {}, _turn())).status == 200


@pytest.mark.parametrize("refusal", [
    (404, {"type": "not_found_error", "message": "model: claude-opus-5"}),
    (400, {"type": "invalid_request_error",
           "message": "messages.1.content.0: Invalid `signature` in `thinking` block"}),
])
def test_an_exception_after_a_second_send_closes_that_connection_too(store, monkeypatch, refusal):
    """A refused model and a rejected signature are both sent once more, on a
    connection of their own."""
    status, error = refusal
    save_pool(Pool(profiles=[_server(max_concurrency=1, base_url=None, default_model="claude-sonnet-5-5")]))
    connections = [_Conn(), _Conn()]
    answers = [
        UpstreamResponse(status=status, headers={}, connection=connections[0],
                         body_chunks=iter([json.dumps({"type": "error", "error": error}).encode()])),
        UpstreamResponse(status=200, headers={}, body_chunks=iter([b"a"]), connection=connections[1])]
    gw = Gateway(transport=lambda req: answers.pop(0))
    monkeypatch.setattr(gw, "_persist", _fail)
    turn = json.dumps({"model": "claude-opus-5", "max_tokens": 1024, "messages": [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm", "signature": "sig-1"},
                                          {"type": "text", "text": "first answer"}]},
        {"role": "user", "content": "second question"}]}).encode()

    with pytest.raises(OSError):
        gw.handle("POST", "/v1/messages", {}, turn)

    assert answers == [] and [c.closed for c in connections] == [True, True]
    assert not gw._slots["s"]


def test_a_waiting_turn_reads_the_saved_profile_outside_the_gateway_lock(store, monkeypatch):
    """Every request routes under that lock, so a queue of waiters must not
    hold it for a file read each."""
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    gw = _gateway([])
    gw._SLOT_POLL_SECONDS = 0.01
    held = gw.handle("POST", "/v1/messages", {}, _turn())
    locked = []

    def read():
        locked.append(gw._lock.locked())
        return load_pool()

    monkeypatch.setattr(gateway_module, "load_pool", read)

    assert gw._acquire_slot(load_pool().get("s"), False, time.monotonic() + 0.5) == (None, "busy")
    assert locked and not any(locked)
    assert held.status == 200


def test_a_waiting_turn_reads_the_saved_profile_once_a_poll_however_often_it_is_woken(store, monkeypatch):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    gw = _gateway([])
    gw._SLOT_POLL_SECONDS = 0.25
    held = gw.handle("POST", "/v1/messages", {}, _turn())
    reads, stop = [], threading.Event()

    def read():
        reads.append(time.monotonic())
        return load_pool()

    def keep_waking():
        while not stop.wait(0.005):
            with gw._slot_freed:
                gw._slot_freed.notify_all()

    monkeypatch.setattr(gateway_module, "load_pool", read)
    waker = threading.Thread(target=keep_waking)
    waker.start()
    try:
        assert gw._acquire_slot(load_pool().get("s"), False, time.monotonic() + 1.0) == (None, "busy")
    finally:
        stop.set()
        waker.join()
    assert 1 <= len(reads) <= 4
    assert held.status == 200


@pytest.mark.parametrize("error", [BrokenPipeError, ConnectionResetError, ConnectionAbortedError])
def test_a_client_that_left_during_the_pings_is_noticed_however_the_system_reports_it(monkeypatch, error):
    monkeypatch.setattr(daemon, "_KEEPALIVE_AFTER_SECONDS", 0.01)
    noticed = []

    class GoneClient:
        def send_response(self, status):
            raise error("client left")

    def serve(client_gone=None):
        noticed.append(client_gone.wait(5))
        return GatewayResult(status=503, headers={}, body_chunks=None, profile_id=None,
                             error="client_disconnected")

    daemon._DashboardHandler._serve_with_keepalive(GoneClient(), serve)

    assert noticed == [True]


def test_the_daemon_closes_a_body_whose_headers_could_not_be_written(store):
    save_pool(Pool(profiles=[_server(max_concurrency=1)]))
    sent = []
    gw = _gateway(sent)
    result = gw.handle("POST", "/v1/messages", {}, _turn())

    class GoneClient:
        def send_response(self, status):
            raise BrokenPipeError("client left")

    with pytest.raises(BrokenPipeError):
        daemon._DashboardHandler._write_proxy_result(GoneClient(), result)

    assert not gw._slots.get("s"), "the slot is given back while the result is still referenced"


def test_without_a_limit_nothing_waits(store):
    save_pool(Pool(profiles=[_server(max_concurrency=None)]))
    sent = []
    gw = _gateway(sent)
    results = [gw.handle("POST", "/v1/messages", {}, _turn()) for _ in range(5)]
    assert [r.status for r in results] == [200] * 5
    assert not any(gw._slots.values())


def test_the_limits_are_saved_validated_and_cleared(store):
    p = profile_repo.create_profile(name="Server", kind="api", credential="test-key-1234",
                                    base_url=SERVER_URL, max_concurrency=4, background_max_concurrency=2)
    stored = load_pool().get(p.id)
    assert (stored.max_concurrency, stored.background_max_concurrency) == (4, 2)

    for bad in ({"max_concurrency": "4"}, {"max_concurrency": True}, {"max_concurrency": 0},
                {"background_max_concurrency": 4}, {"background_max_concurrency": 5}):
        with pytest.raises(profile_repo.ValidationError):
            profile_repo.update_profile(p.id, **bad)
    with pytest.raises(profile_repo.ValidationError, match="lower than max_concurrency"):
        profile_repo.update_profile(p.id, max_concurrency=None)

    cleared = profile_repo.update_profile(p.id, max_concurrency=None, background_max_concurrency=None)
    assert (cleared.max_concurrency, cleared.background_max_concurrency) == (None, None)


def test_the_limits_belong_to_api_and_codex_profiles_only(store):
    with pytest.raises(profile_repo.ValidationError, match="API and Codex profiles only"):
        profile_repo.create_profile(name="Sub", kind="oauth", credential="test-key-1234",
                                    account_uuid="u1", max_concurrency=2)


def test_a_hand_edited_value_of_the_wrong_type_loads_as_unset():
    save_pool(Pool(profiles=[_server(background_max_concurrency=1)]))
    data = json.loads(config.CONFIG_FILE.read_text())
    data["profiles"][0].update(max_concurrency="two", background_max_concurrency=0)
    config.CONFIG_FILE.write_text(json.dumps(data))
    loaded = load_pool().get("s")
    assert (loaded.max_concurrency, loaded.background_max_concurrency) == (None, None)


@pytest.mark.parametrize("kind, auth_mode", [("oauth", "api_key"), ("grok", "grok_subscription")])
def test_limits_hand_edited_onto_another_kind_do_not_lock_it(store, kind, auth_mode):
    """The dialog does not show the fields for these kinds, so they could not
    be cleared there. The second edit is the daemon's own, once it has read
    the account's plan."""
    save_pool(Pool(profiles=[_server(kind=kind, auth_mode=auth_mode, base_url=None, background_max_concurrency=1)]))

    loaded = load_pool().get("s")
    assert (loaded.max_concurrency, loaded.background_max_concurrency) == (None, None)
    assert profile_repo.update_profile("s", name="Renamed").name == "Renamed"
    assert profile_repo.update_profile("s", plan="pro").plan == "pro"


@pytest.mark.parametrize("auth_mode", ["chatgpt_subscription", "api_key"])
def test_a_limit_set_on_a_codex_profile_is_kept_and_can_be_edited(store, auth_mode):
    save_pool(Pool(profiles=[_codex(auth_mode=auth_mode, max_concurrency=3, background_max_concurrency=1)]))

    loaded = load_pool().get("s")
    assert (loaded.max_concurrency, loaded.background_max_concurrency) == (3, 1)
    renamed = profile_repo.update_profile("s", name="Renamed", plan="pro")
    assert (renamed.max_concurrency, renamed.background_max_concurrency) == (3, 1)
    cleared = profile_repo.update_profile("s", max_concurrency=None, background_max_concurrency=None)
    assert (cleared.max_concurrency, cleared.background_max_concurrency) == (None, None)


def test_a_model_server_window_on_a_codex_profile_is_still_dropped(store):
    save_pool(Pool(profiles=[_codex(max_concurrency=3, context_window=131072, max_output_tokens=4096)]))

    loaded = load_pool().get("s")
    assert (loaded.max_concurrency, loaded.context_window, loaded.max_output_tokens) == (3, None, None)


@pytest.mark.parametrize("make", [_server, _codex])
@pytest.mark.parametrize("total, share, kept", [(4, 3, (4, 3)), (4, 4, (4, None)), (4, 5, (4, None)),
                                                (None, 2, (None, None))])
def test_a_hand_edited_subagent_share_not_below_the_total_loads_as_unset(store, make, total, share, kept):
    save_pool(Pool(profiles=[make(max_concurrency=total, background_max_concurrency=share)]))

    renamed = profile_repo.update_profile("s", name="Renamed")

    assert (renamed.max_concurrency, renamed.background_max_concurrency) == kept
    saved = json.loads(config.CONFIG_FILE.read_text())["profiles"][0]
    assert (saved["max_concurrency"], saved["background_max_concurrency"]) == kept


def test_the_connectors_list_both_limits_for_api_and_codex_profiles_only():
    limits = {"max_concurrency", "background_max_concurrency"}
    listed = {kind: limits & set(spec.profile_fields) for kind, spec in connectors.CONNECTORS.items()}
    assert {kind: fields for kind, fields in listed.items() if fields} == {"api": limits, "codex": limits}


def test_the_dashboard_sees_both_limits():
    wire = daemon._profile_to_public_dict(_server(max_concurrency=3, background_max_concurrency=1))
    assert (wire["max_concurrency"], wire["background_max_concurrency"]) == (3, 1)


def test_export_and_import_carry_both_limits(store):
    profile_repo.create_profile(name="Server", kind="api", credential="test-key-1234",
                                base_url=SERVER_URL, max_concurrency=4, background_max_concurrency=2)
    bundle = export_import.build_export_bundle(include_profiles=True, include_settings=False,
                                               include_activity=False, passphrase="a passphrase for tests")
    parsed = export_import.import_bundle(bundle, passphrase="a passphrase for tests")
    assert (parsed.profiles[0]["max_concurrency"], parsed.profiles[0]["background_max_concurrency"]) == (4, 2)

    export_import.apply_import(parsed, import_profiles=True, import_settings=False)
    imported = [p for p in load_pool().profiles if p.name == "Server"][-1]
    assert (imported.max_concurrency, imported.background_max_concurrency) == (4, 2)


@pytest.mark.parametrize("conflict_strategy", ["keep_existing", "use_imported"])
def test_an_import_brings_no_limit_a_save_would_refuse(store, conflict_strategy):
    """Both ways a bundle row is written: as a new Profile, and over the one
    that already holds the account."""
    if conflict_strategy == "use_imported":
        save_pool(Pool(profiles=[Profile(id="a", name="Old", kind="oauth", account_uuid="u1"),
                                 Profile(id="s", name="Old", kind="api", account_uuid="u2")]))
    rows = [
        {"name": "Claude", "kind": "oauth", "account_uuid": "u1", "max_concurrency": 2,
         "background_max_concurrency": 1},
        {"name": "Even", "kind": "api", "account_uuid": "u2", "max_concurrency": 2, "background_max_concurrency": 2},
        {"name": "Typed", "kind": "api", "max_concurrency": "4", "background_max_concurrency": 1},
        {"name": "ChatGPT", "kind": "codex", "auth_mode": "chatgpt_subscription", "account_uuid": "u3",
         "max_concurrency": 2, "background_max_concurrency": 1},
    ]
    bundle = export_import.ParsedBundle(
        profiles=[{**row, "credential": "test-key-1234"} for row in rows], settings=None, activity=None)

    export_import.apply_import(bundle, import_profiles=True, import_settings=False,
                               conflict_strategy=conflict_strategy)

    written = {p["name"]: p for p in json.loads(config.CONFIG_FILE.read_text())["profiles"]}
    assert {name: (p["max_concurrency"], p["background_max_concurrency"]) for name, p in written.items()} == {
        "Claude": (None, None), "Even": (2, None), "Typed": (None, None), "ChatGPT": (2, 1)}
    for p in load_pool().profiles:
        profile_repo.update_profile(p.id, name=f"{p.name} renamed")
