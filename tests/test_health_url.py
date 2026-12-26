"""An api Profile's health_url: read while the user is active, with no
credential, and folded into rotation as a cooldown that a passing read
lifts."""

import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

import claude_unlimited.gateway as gateway_module
import claude_unlimited.profiles as profile_repo
from claude_unlimited import activity, config, daemon, export_import, upstream, usage_probe
from claude_unlimited.config import Pool, Profile, load_pool, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.observation import ShortRateLimit
from claude_unlimited.router import ProfileState
from claude_unlimited.upstream import UpstreamResponse

BASE = "http://model.test:8000"
HEALTH = "http://model.test:9000/health"


@pytest.fixture(autouse=True)
def store(monkeypatch):
    tokens = {"a": "test-key-server", "b": "test-key-backup"}
    fake = SimpleNamespace(get_token=tokens.__getitem__, set_token=tokens.__setitem__,
                           delete_token=lambda pid: tokens.pop(pid, None), has_token=tokens.__contains__)
    for module in (gateway_module, profile_repo, export_import):
        monkeypatch.setattr(module, "secret_store", fake)


def _api(**overrides) -> Profile:
    return Profile(**{**dict(id="a", name="Server", kind="api", base_url=BASE, priority=1,
                             automatic=True, enabled=True, health_url=HEALTH), **overrides})


def _backup(**overrides) -> Profile:
    return _api(**{"id": "b", "name": "Backup", "priority": 2, "health_url": None, **overrides})


def _gateway(*profiles) -> Gateway:
    save_pool(Pool(profiles=list(profiles)))
    return Gateway(transport=lambda req: UpstreamResponse(
        status=200, headers={}, body_chunks=iter([b"{}"]), connection=None))


def _turn(gw):
    return gw.handle("POST", "/v1/messages", {}, json.dumps({
        "model": "claude-opus-5", "max_tokens": 1024, "stream": False,
        "messages": [{"role": "user", "content": "hi"}]}).encode())


def _served_by(gw):
    served = _turn(gw)
    list(served.body_chunks or ())
    return served.profile_id


def _fail(gw, times, profile_id="a"):
    for _ in range(times):
        gw.record_health(load_pool().get(profile_id), False, "HTTP 503")


@pytest.fixture
def raw_server():
    """raw_server(answer) -> url; answer(conn) runs once the request is in."""
    listeners, requests = [], []

    def start(answer):
        listener = socket.create_server(("127.0.0.1", 0))
        listeners.append(listener)

        def serve():
            try:
                conn, _ = listener.accept()
                requests.append(conn.recv(4096))
                with conn:
                    answer(conn)
            except OSError:
                pass

        threading.Thread(target=serve, daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}/health"

    start.requests = requests
    yield start
    for listener in listeners:
        listener.close()


# ---- the request ----

@pytest.mark.parametrize("status, up", [(200, True), (204, True), (404, False), (503, False), (302, False)])
def test_it_is_a_plain_get_with_no_credential_and_no_redirect_followed(status, up):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, {k.lower() for k in self.headers.keys()}))
            self.send_response(status)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        answer = upstream.check_health(f"http://user:pass@127.0.0.1:{httpd.server_address[1]}/health?ready=1")
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert answer == (up, f"HTTP {status}")
    assert seen == [("/health?ready=1", {"host", "accept-encoding"})]


def test_the_whole_read_is_given_up_after_five_seconds(raw_server):
    assert upstream.HEALTH_TIMEOUT_SECONDS == 5.0
    hung_up = threading.Event()

    def drip(conn):
        try:
            for _ in range(60):
                conn.sendall(b"H")
                time.sleep(0.1)
        except OSError:
            hung_up.set()

    started = time.monotonic()
    assert upstream.check_health(raw_server(drip), timeout=0.3) == (False, "no answer within 0.3 s")
    assert time.monotonic() - started < 2
    assert hung_up.wait(3), "the abandoned read must let go of its connection"


@pytest.mark.parametrize("answer", [
    b"HTTP/1.1 503 secret-words\r\nX-Note: secret-words\r\nContent-Length: 12\r\n\r\nsecret-words",
    b"secret-words\r\n\r\n",
])
def test_nothing_the_server_says_but_the_status_code_is_stored_or_shown(raw_server, answer):
    gw = _gateway(_api(), _backup())
    ok, detail = upstream.check_health(raw_server(lambda conn: conn.sendall(answer)))
    for _ in range(2):
        gw.record_health(load_pool().get("a"), ok, detail)

    gw._persist()

    assert ok is False
    shown = [f"{e.text} {e.meta}" for e in activity.list_events(limit=50)]
    assert any("health check failing" in line for line in shown)
    assert "secret-words" not in detail + "".join(shown)
    assert "secret-words" not in gateway_module.runtime_state.RUNTIME_STATE_FILE.read_text()


def test_a_server_that_is_gone_is_a_failed_read_and_never_raises():
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    ok, detail = upstream.check_health(f"http://127.0.0.1:{port}/health")
    assert ok is False and detail


# ---- when it is sent ----

def test_reads_happen_only_while_the_user_is_active_and_only_for_a_profile_that_set_a_url(monkeypatch):
    _gateway(_api(), _api(id="off", enabled=False), _api(id="none", health_url=None), _api(id="empty", health_url=""),
             Profile(id="o", name="Sub", kind="oauth", priority=3, automatic=True, enabled=True))
    reads, recorded, now = [], [], [1000.0]
    monkeypatch.setattr(upstream, "check_health", lambda url: reads.append(url) or (True, "HTTP 200"))
    monkeypatch.setattr(daemon, "_gateway", SimpleNamespace(
        record_health=lambda profile, ok, detail: recorded.append((profile.id, ok, detail))))
    probe = usage_probe.Scheduler(clock=lambda: now[0])
    monkeypatch.setattr(daemon, "_usage_probe", probe)

    daemon._run_health_checks()
    assert reads == []

    probe.note_activity()
    daemon._run_health_checks()
    assert (reads, recorded) == ([HEALTH], [("a", True, "HTTP 200")])

    now[0] += usage_probe.IDLE_AFTER_SECONDS + 1
    daemon._run_health_checks()
    assert reads == [HEALTH]


def test_the_daemons_loop_reads_on_its_timer_and_not_when_it_is_woken_early(monkeypatch):
    waited, reads = [], []
    wakes = iter([False, True, False])

    def wait(seconds):
        waited.append(seconds)
        return next(wakes)   # StopIteration ends the loop

    monkeypatch.setattr(daemon, "_gateway", SimpleNamespace(
        usage_recheck_wakeup=SimpleNamespace(wait=wait, clear=lambda: None)))
    monkeypatch.setattr(daemon, "_usage_probe", SimpleNamespace(note_activity=lambda: None))
    monkeypatch.setattr(daemon, "_run_usage_probe_tick", lambda: None)
    monkeypatch.setattr(daemon, "_run_health_checks", lambda: reads.append(len(waited)))

    with pytest.raises(StopIteration):
        daemon._usage_probe_loop()

    assert set(waited) == {30.0}
    assert reads == [1, 3]


# ---- which URL it may be ----

def test_the_url_belongs_to_api_profiles_and_to_the_host_of_the_base_url():
    p = profile_repo.create_profile(name="Server", kind="api", credential="test-key-1234", base_url=BASE)
    assert load_pool().get(p.id).health_url is None, "off by default"
    assert profile_repo.update_profile(p.id, health_url="https://MODEL.test/up").health_url == "https://MODEL.test/up"

    for bad in ("http://other.test/health", "http://model.test.other.test/health", "http://model.test@other.test/",
                "ftp://model.test/health", "model.test/health", 8000, "http://model.test:99999/", "http://[::1/health"):
        with pytest.raises(profile_repo.ValidationError):
            profile_repo.update_profile(p.id, health_url=bad)
    for moved in ("http://other.test", None):
        with pytest.raises(profile_repo.ValidationError, match="same host"):
            profile_repo.update_profile(p.id, base_url=moved)
    assert profile_repo.update_profile(p.id, base_url="http://other.test", health_url=None).health_url is None

    with pytest.raises(profile_repo.ValidationError, match="API profiles only"):
        profile_repo.create_profile(name="Sub", kind="oauth", credential="test-key-1234", account_uuid="u1",
                                    health_url=HEALTH)


@pytest.mark.parametrize("fields", [
    {"health_url": 8000}, {"health_url": "  "}, {"health_url": "http://other.test/health"},
    {"base_url": None}, {"kind": "codex"},
])
def test_a_hand_edited_url_no_save_would_take_loads_as_unset(fields):
    save_pool(Pool(profiles=[_api()]))
    data = json.loads(config.CONFIG_FILE.read_text())
    data["profiles"][0].update(fields)
    config.CONFIG_FILE.write_text(json.dumps(data))
    assert load_pool().get("a").health_url is None


def test_the_dashboard_and_an_export_carry_the_url():
    save_pool(Pool(profiles=[_api()]))
    assert daemon._profile_to_public_dict(_api())["health_url"] == HEALTH
    bundle = export_import.build_export_bundle(include_profiles=True, include_settings=False,
                                               include_activity=False, passphrase="a passphrase for tests")
    parsed = export_import.import_bundle(bundle, passphrase="a passphrase for tests")
    parsed.profiles.append({**parsed.profiles[0], "name": "Moved", "health_url": "http://other.test/health"})

    save_pool(Pool(profiles=[]))
    export_import.apply_import(parsed, import_profiles=True, import_settings=False)

    assert {p.name: p.health_url for p in load_pool().profiles} == {"Server": HEALTH, "Moved": None}


# ---- what it does to rotation ----

def test_two_failed_reads_take_the_profile_out_and_a_passing_one_puts_it_back():
    gw = _gateway(_api(), _backup())

    _fail(gw, 1)
    assert _served_by(gw) == "a", "one failed read is not enough"
    gw.record_health(load_pool().get("a"), True, "HTTP 200")
    _fail(gw, 1)
    assert _served_by(gw) == "a", "a passing read starts the count again"
    _fail(gw, 1)
    assert _served_by(gw) == "b"

    until = gw._runtime["a"].cooldown_until
    _fail(gw, 1)
    assert gw._runtime["a"].cooldown_until > until, "a server that stays down stays out"

    gw.record_health(load_pool().get("a"), True, "HTTP 200")
    assert gw._runtime["a"].state == ProfileState.ELIGIBLE


@pytest.mark.parametrize("others", [[], [{"automatic": False}], [{"enabled": False}]])
def test_the_last_profile_that_can_serve_is_never_taken_out(others):
    gw = _gateway(_api(), *(_backup(**fields) for fields in others))
    _fail(gw, 3)
    assert _served_by(gw) == "a"
    assert ["still used" in e.meta for e in activity.list_events(limit=50) if "failing" in e.text] == [True]


def test_of_two_servers_that_are_both_down_one_stays_in():
    gw = _gateway(_api(), _backup(health_url=HEALTH))
    for _ in range(3):
        _fail(gw, 1, "a")
        _fail(gw, 1, "b")
    assert _served_by(gw) == "b"


def test_a_profile_taken_out_is_back_at_once_when_no_other_can_serve_any_more():
    gw = _gateway(_api(), _backup())
    _fail(gw, 2)
    assert _served_by(gw) == "b"
    gw._observe("b", ShortRateLimit(retry_after_seconds=600), datetime.now(timezone.utc))
    assert _served_by(gw) == "a"


def test_clearing_the_url_or_restarting_the_daemon_ends_the_cooldown_a_check_set():
    gw = _gateway(_api(), _backup())
    _fail(gw, 2)
    assert gw._runtime["a"].state == ProfileState.COOLDOWN
    gw._persist()
    restarted = Gateway(transport=None)
    restarted.runtime_snapshot()
    assert restarted._runtime["a"].state == ProfileState.ELIGIBLE

    profile_repo.update_profile("a", health_url=None)
    gw.runtime_snapshot()
    assert gw._runtime["a"].state == ProfileState.ELIGIBLE


@pytest.mark.parametrize("off, on", [
    ({"enabled": False}, {"enabled": True}),
    ({"health_url": None}, {"health_url": HEALTH}),
])
def test_a_profile_that_was_not_read_for_a_while_needs_two_failed_reads_again(off, on):
    gw = _gateway(_api(), _backup())
    _fail(gw, 2)
    for change in (off, on):
        profile_repo.update_profile("a", **change)
        gw.runtime_snapshot()

    _fail(gw, 1)
    assert gw._runtime["a"].state == ProfileState.ELIGIBLE
    _fail(gw, 1)
    assert gw._runtime["a"].state == ProfileState.COOLDOWN


@pytest.mark.parametrize("limited_first", [True, False])
def test_a_cooldown_a_request_set_is_neither_shortened_nor_lifted(limited_first):
    gw = _gateway(_api(), _backup())
    gw.runtime_snapshot()
    if not limited_first:
        _fail(gw, 2)
    gw._observe("a", ShortRateLimit(retry_after_seconds=600), datetime.now(timezone.utc))
    asked_for = gw._runtime["a"].cooldown_until
    if limited_first:
        _fail(gw, 3)
    assert gw._runtime["a"].cooldown_until == asked_for

    gw.record_health(load_pool().get("a"), True, "HTTP 200")

    assert gw._runtime["a"].state == ProfileState.COOLDOWN
    assert gw._runtime["a"].cooldown_until == asked_for > datetime.now(timezone.utc) + timedelta(seconds=500)


def test_a_read_that_starts_to_fail_while_the_profile_answers_a_turn_is_not_counted():
    gw = _gateway(_api(), _backup())
    streaming = _turn(gw)
    _fail(gw, 3)
    assert gw._runtime["a"].state == ProfileState.ELIGIBLE

    list(streaming.body_chunks)
    _fail(gw, 2)
    assert gw._runtime["a"].state == ProfileState.COOLDOWN
