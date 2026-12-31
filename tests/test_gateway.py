import json
import time
import time as real_time
from datetime import datetime, timedelta, timezone


import pytest

import claude_unlimited.gateway as gateway_module
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.observation import AuthInvalid, ModelWindow, ProviderUnavailable, UsageSnapshot
from claude_unlimited.proxy import MESSAGES_MAX_REQUEST_BYTES
from claude_unlimited.router import ProfileState
from claude_unlimited.upstream import UpstreamResponse


class FakeConnection:
    def close(self):
        pass


class FakeSecretStore:
    def __init__(self, tokens):
        self.tokens = tokens

    def get_token(self, profile_id):
        return self.tokens[profile_id]


def fake_response(status, headers=None, body=b"ok"):
    def chunks():
        if body:
            yield body

    return UpstreamResponse(status=status, headers=headers or {}, body_chunks=chunks(), connection=FakeConnection())


@pytest.fixture
def pool_env(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    monkeypatch.setattr("claude_unlimited.gateway.usage_history.USAGE_HISTORY_FILE", tmp_path / "usage_history.jsonl")
    monkeypatch.setattr(gateway_module, "secret_store", FakeSecretStore({"a": "tok-a", "b": "tok-b"}))
    return tmp_path


def test_single_healthy_profile_serves_request(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.4",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 200
    assert result.profile_id == "a"


def test_no_profiles_returns_503(pool_env):
    save_pool(Pool(profiles=[]))
    gw = Gateway(transport=lambda req: fake_response(200))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 503
    assert result.error == "no_eligible_profile"


def test_a_network_error_is_retried_once_on_the_same_profile_before_cooling_it(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    calls = []

    def transport(req):
        calls.append(req.headers.get("Authorization"))
        if len(calls) == 1:
            raise ConnectionResetError("dropped keep-alive")
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.4",
                                    "anthropic-ratelimit-unified-5h-reset": "1787191800"})

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 200 and result.profile_id == "a" and len(calls) == 2
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.ELIGIBLE


def test_a_network_error_on_the_last_profile_cools_it_only_seconds(pool_env):
    from datetime import datetime, timedelta, timezone
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(ConnectionRefusedError("refused")))
    gw.handle("POST", "/v1/messages", {}, b"{}")
    rt = gw.runtime_snapshot()["a"]
    assert rt.state == gateway_module.ProfileState.COOLDOWN
    assert rt.cooldown_until <= datetime.now(timezone.utc) + timedelta(
        seconds=gateway_module.LAST_PROFILE_NETWORK_COOLDOWN_SECONDS + 1)


@pytest.fixture
def slept(monkeypatch):
    """Every pause the gateway takes, without taking it: the clock stands
    still, so a cooldown that was waited for has not ended."""
    pauses = []
    monkeypatch.setattr(gateway_module.time, "sleep", pauses.append)
    return pauses


def _cooling_gateway(profile_id="a", seconds=5.0, transport=lambda req: fake_response(200)):
    gw = Gateway(transport=transport)
    gw.runtime_snapshot()
    with gw._lock:
        gw._observe(profile_id, ProviderUnavailable(retry_after_seconds=seconds), datetime.now(timezone.utc))
    return gw


def test_a_turn_waits_for_an_account_back_within_seconds_instead_of_a_503(pool_env, monkeypatch):
    monkeypatch.setattr(gateway_module, "COOLDOWN_WAIT_SPREAD_SECONDS", 0.05)
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    gw = _cooling_gateway(seconds=0.3)
    started = real_time.monotonic()
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 200 and result.profile_id == "a"
    assert real_time.monotonic() - started >= 0.25


def test_a_cooldown_longer_than_the_wait_is_answered_at_once(pool_env, slept):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    gw = _cooling_gateway(seconds=gateway_module.COOLDOWN_WAIT_SECONDS + 5)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 503 and slept == []


@pytest.mark.parametrize("method, path", [("POST", "/v1/messages/count_tokens"), ("GET", "/v1/models")])
def test_only_a_turn_waits_for_a_cooldown(pool_env, slept, method, path):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    result = _cooling_gateway().handle(method, path, {}, b"{}")
    assert result.status == 503 and slept == []


def test_the_wait_is_taken_once_per_request(pool_env, slept):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    result = _cooling_gateway().handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 503 and len(slept) == 1


def test_turns_waiting_for_the_same_account_resume_apart(pool_env, monkeypatch):
    resumed_at = []
    monkeypatch.setattr(gateway_module.time, "sleep",
                        lambda pause: resumed_at.append(datetime.now(timezone.utc) + timedelta(seconds=pause)))
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    gw = _cooling_gateway(seconds=15.0)
    cooldown_ends = gw._runtime["a"].cooldown_until
    for _ in range(20):
        gw.handle("POST", "/v1/messages", {}, b"{}")
    after = [(moment - cooldown_ends).total_seconds() for moment in resumed_at]
    assert len(after) == 20 and min(after) > 0
    assert max(after) - min(after) > 0.25 * gateway_module.COOLDOWN_WAIT_SPREAD_SECONDS


def test_the_wait_does_not_use_up_a_rotation_attempt(pool_env, monkeypatch):
    monkeypatch.setattr(gateway_module, "COOLDOWN_WAIT_SPREAD_SECONDS", 0.05)
    ids = ["a", "b", "c", "d"]
    monkeypatch.setattr(gateway_module, "secret_store", FakeSecretStore({i: f"tok-{i}" for i in ids}))
    save_pool(Pool(profiles=[Profile(id=i, name=i.upper(), kind="api", priority=n, automatic=True, enabled=True)
                             for n, i in enumerate(ids, 1)]))

    def transport(req):
        if "tok-d" not in str(req.headers):
            raise ConnectionRefusedError("refused")
        return fake_response(200)

    result = _cooling_gateway("d", 0.3, transport).handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 200 and result.profile_id == "d"   # a, b and c fail, then d is back


def test_a_fable_spent_account_set_to_leave_is_not_waited_for(pool_env, slept):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True,
                                     leave_on_fable_limit=True)]))
    gw = _cooling_gateway()
    gw._runtime["a"].model_usage = (ModelWindow(
        name="Fable", percent=100.0, resets_at=datetime.now(timezone.utc) + timedelta(days=2), active=True),)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 503 and slept == []


@pytest.mark.parametrize("distribute, for_subagents, waits", [
    (False, False, 1), (True, False, 0), (True, True, 1)], ids=["current", "distributed", "forced-for-subagents"])
def test_a_manual_only_account_is_waited_for_only_where_rotation_may_pick_it(pool_env, slept, distribute,
                                                                              for_subagents, waits):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=False, enabled=True,
                                     forced_for_subagents=for_subagents)]))
    gw = _cooling_gateway()
    gw._current_profile_id = "a"
    gw.handle("POST", "/v1/messages", {"x-claude-code-session-id": "s1", "x-claude-code-agent-id": "agent-1"},
              b"{}", distribute=distribute)
    assert len(slept) == waits


def test_a_network_error_with_another_profile_left_keeps_the_normal_cooldown(pool_env):
    from datetime import datetime, timedelta, timezone
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    def transport(req):
        if "a" in str(req.headers.get("Authorization")) or transport.n < 2:
            transport.n += 1
            raise ConnectionRefusedError("refused")
        return fake_response(200)
    transport.n = 0
    gw = Gateway(transport=transport)
    gw.handle("POST", "/v1/messages", {}, b"{}")
    rt = gw.runtime_snapshot()["a"]
    assert rt.state == gateway_module.ProfileState.COOLDOWN
    assert rt.cooldown_until >= datetime.now(timezone.utc) + timedelta(seconds=20)


SPEND_LIMIT = (b'{"type":"error","error":{"type":"rate_limit_error","message":"This request would exceed '
               b"your account's monthly spend limit. Please try again later.\"}}")


@pytest.mark.parametrize("distribute", [False, True])
def test_a_claude_account_over_its_monthly_spend_limit_hands_the_request_on(pool_env, distribute):
    from datetime import datetime, timedelta, timezone
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True)]))
    answers = [fake_response(429, body=SPEND_LIMIT), fake_response(200), fake_response(200)]
    gw = Gateway(transport=lambda req: answers.pop(0))
    headers = {"x-claude-code-session-id": "s1"}
    first = gw.handle("POST", "/v1/messages", headers, b"{}", distribute=distribute)
    second = gw.handle("POST", "/v1/messages", headers, b"{}", distribute=distribute)
    assert (first.status, second.status) == (200, 200)
    assert first.profile_id == second.profile_id
    over = gw.runtime_snapshot()["b" if first.profile_id == "a" else "a"]
    assert over.budget_unavailable and over.cooldown_until > datetime.now(timezone.utc) + timedelta(minutes=50)
    assert not gw._in_flight - {first.profile_id}


def test_a_session_pinned_to_an_account_over_its_spend_limit_gets_the_real_answer(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(429, body=SPEND_LIMIT))
    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="a")
    assert (result.status, result.profile_id, b"".join(result.body_chunks)) == (429, "a", SPEND_LIMIT)


def test_any_other_429_of_a_claude_account_is_still_a_short_rate_limit(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(429, body=b"Slow down"))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert (result.status, b"".join(result.body_chunks)) == (429, b"Slow down")
    assert not gw.runtime_snapshot()[result.profile_id].budget_unavailable


def test_no_profile_after_an_upstream_529_is_reported_as_overloaded(pool_env):
    # An API key account: a Claude subscription keeps its place (below).
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(529))
    first = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert first.status == 529                       # the raw upstream answer is relayed unchanged
    second = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert second.status == 503 and second.error == "upstream_overloaded"


@pytest.mark.parametrize("status", [401, 429, 500, 502, 503, 529])
def test_api_refusal_moves_the_same_request_to_the_next_profile(pool_env, monkeypatch, status):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    calls = []
    closed = []
    refusal = fake_response(status, body=b"refused")
    monkeypatch.setattr(refusal.connection, "close", lambda: closed.append(True))

    def transport(req):
        if "x-api-key" in req.headers:
            calls.append("a")
            return refusal
        assert closed == [True]
        calls.append("b")
        return fake_response(200)

    gw = Gateway(transport=transport)
    for _ in range(3):
        result = gw.handle("POST", "/v1/messages", {}, b"{}")
        assert (result.status, result.profile_id) == (200, "b")
        assert b"".join(result.body_chunks) == b"ok"
    assert calls == ["a", "b", "b", "b"]
    expected = ProfileState.AUTH_INVALID if status == 401 else ProfileState.COOLDOWN
    assert gw.runtime_snapshot()["a"].state == expected
    assert not gw._in_flight


@pytest.mark.parametrize("status, pinned", [
    (400, False), (404, False), (413, False), (422, False),
    (401, True), (429, True), (502, True),
])
def test_api_refusal_is_relayed_for_request_errors_or_explicit_pins(pool_env, status, pinned):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    def transport(req):
        assert "x-api-key" in req.headers
        return fake_response(status, body=b"refused")

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="a" if pinned else None)
    assert (result.status, result.profile_id) == (status, "a")
    assert b"".join(result.body_chunks) == b"refused"


@pytest.mark.parametrize("retry_after, served_by", [("2", "a"), ("60", "b")])
@pytest.mark.parametrize("status", [429, 503])
def test_a_wait_of_seconds_stays_with_the_account(pool_env, status, retry_after, served_by):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(status, {"retry-after": retry_after})
                 if "x-api-key" in req.headers else fake_response(200))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert (result.status, result.profile_id) == ((status, "a") if served_by == "a" else (200, "b"))


@pytest.mark.parametrize("path, b_automatic", [("/v1/messages/count_tokens", True), ("/v1/messages", False)])
def test_a_500_stays_with_the_account_off_a_turn_or_with_only_a_manual_one_left(pool_env, path, b_automatic):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=b_automatic, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(500))
    result = gw.handle("POST", path, {}, b"{}")
    assert (result.status, result.profile_id) == (500, "a")
    assert gw.runtime_snapshot()["a"].state == ProfileState.ELIGIBLE


def test_a_500_is_not_reported_as_an_overload_when_the_next_account_fails_too(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    def transport(req):
        if "x-api-key" in req.headers:
            return fake_response(500)
        raise ConnectionRefusedError("refused")

    assert Gateway(transport=transport).handle("POST", "/v1/messages", {}, b"{}").error == "upstream_unreachable"


@pytest.mark.parametrize("distribute", [False, True])
def test_api_server_error_from_the_last_available_profile_is_relayed(pool_env, distribute):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="api", priority=2, automatic=True, enabled=True),
    ]))
    calls = []

    def transport(req):
        first = req.headers["x-api-key"] == "tok-a"
        calls.append("a" if first else "b")
        return fake_response(500 if first else 502, body=b"refused")

    gw = Gateway(transport=transport)
    headers = {"x-claude-code-session-id": "s1"}
    result = gw.handle("POST", "/v1/messages", headers, b"{}", distribute=distribute)
    assert (result.status, result.profile_id) == (502, "b")
    assert b"".join(result.body_chunks) == b"refused"
    assert calls == ["a", "b"]
    assert gw.runtime_snapshot()["b"].state == ProfileState.ELIGIBLE
    if distribute:
        assert [pin["profile_id"] for pin in gw.branch_pins()] == ["b"]


OVERLOADED = b'{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'


@pytest.mark.parametrize("status", [529, 503])
def test_an_overload_in_a_claude_only_pool_is_relayed_and_the_account_kept(pool_env, status):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(status, body=OVERLOADED))
    first = gw.handle("POST", "/v1/messages", {}, b"{}")
    second = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert (first.status, second.status) == (status, status)   # Anthropic's own answer, which the client retries
    assert b"".join(second.body_chunks) == OVERLOADED
    assert first.profile_id == second.profile_id == "a"         # not rotated to b
    rt = gw.runtime_snapshot()["a"]
    assert rt.state == ProfileState.ELIGIBLE and rt.cooldown_until is None


def test_an_overload_is_one_activity_line_until_the_interval_passes(pool_env, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(gateway_module, "_pin_clock", lambda: clock[0])
    recorded = []
    monkeypatch.setattr("claude_unlimited.gateway.activity.record",
                        lambda category, text, meta=None: recorded.append((category, text)))
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(529, body=OVERLOADED))
    for _ in range(10):
        gw.handle("POST", "/v1/messages", {}, b"{}")
    gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="b")   # another account, same overload
    assert recorded == [("error", "A — Anthropic is overloaded (HTTP 529)")]

    clock[0] += Gateway._OVERLOAD_NOTE_INTERVAL_SECONDS
    gw.handle("POST", "/v1/messages", {}, b"{}")
    assert len(recorded) == 2


def _broken_off(status=400):
    def chunks():
        yield b"{"
        raise ConnectionResetError("cut")
    return UpstreamResponse(status=status, headers={}, body_chunks=chunks(), connection=FakeConnection())


def _raise(exc):
    raise exc


@pytest.mark.parametrize("fail", [lambda: _raise(TimeoutError("timed out")),
                                  lambda: _raise(ConnectionRefusedError("refused")), _broken_off,
                                  lambda: _broken_off(429)])
@pytest.mark.parametrize("pinned", [None, "a"])
def test_out_of_reach_a_claude_only_pool_keeps_every_account(pool_env, fail, pinned):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    asked, down = [], [True]

    def transport(req):
        asked.append(req.headers.get("Authorization"))
        return fail() if down[0] else fake_response(200)

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id=pinned)
    assert (result.status, result.error) == (503, "upstream_unreachable")
    assert "Could not reach Anthropic" in result.error_detail
    assert set(asked) == {"Bearer tok-a"}                      # b was not tried: it uses the same address
    assert gw._in_flight == set()
    assert {rt.state for rt in gw.runtime_snapshot().values()} == {ProfileState.ELIGIBLE}
    down[0] = False
    again = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id=pinned)
    assert (again.status, again.profile_id) == (200, "a")      # served at once when the network is back


def test_out_of_reach_a_request_still_goes_to_an_account_of_another_kind(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="api", base_url="https://api.example.com", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(200) if "example.com" in req.url
                 else _raise(ConnectionRefusedError("refused")))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert (result.status, result.profile_id) == (200, "b")
    assert gw.runtime_snapshot()["a"].state == ProfileState.COOLDOWN


def test_out_of_reach_an_api_key_still_cools_down_even_pinned(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: _raise(ConnectionRefusedError("refused")))
    assert gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="a").error == "upstream_unreachable"
    assert gw.runtime_snapshot()["a"].state == ProfileState.COOLDOWN


def test_out_of_reach_is_one_activity_line_of_its_own(pool_env, monkeypatch):
    recorded = []
    monkeypatch.setattr("claude_unlimited.gateway.activity.record",
                        lambda category, text, meta=None: recorded.append(text))
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    answers = iter([529, None, None, 529])
    gw = Gateway(transport=lambda req: fake_response(status) if (status := next(answers))
                 else _raise(TimeoutError("timed out")))
    for _ in range(4):
        gw.handle("POST", "/v1/messages", {}, b"{}")
    assert recorded == ["A — Anthropic is overloaded (HTTP 529)", "A — could not reach Anthropic"]


def test_rotates_transparently_on_quota_exhausted_without_client_seeing_it(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    calls = []

    def transport(req):
        calls.append(req.headers.get("Authorization"))
        if len(calls) == 1:
            return fake_response(429, {"anthropic-ratelimit-unified-5h-status": "rejected"})
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.5",
                                    "anthropic-ratelimit-unified-5h-reset": "1787191800"})

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")

    assert result.status == 200  # the client never sees the 429 at all
    assert result.profile_id == "b"
    assert len(calls) == 2
    assert calls[0] == "Bearer tok-a"
    assert calls[1] == "Bearer tok-b"


def test_sticky_after_success_prefers_same_profile_next_request(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.4",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    r1 = gw.handle("POST", "/v1/messages", {}, b"{}")
    r2 = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert r1.profile_id == "a"
    assert r2.profile_id == "a"  # sticky, priority-1 profile still healthy


def test_no_retry_after_escalation_streak_survives_intervening_sync_calls(pool_env):
    # _sync_snapshot reconstructs ProfileRuntime on every call, including every
    # Dashboard poll tick. It must carry consecutive_unretryable_failures over,
    # or router.py's no-Retry-After escalation is reset to 0 within a second of
    # being incremented.
    import datetime as dt_module

    from claude_unlimited.observation import ShortRateLimit

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(429, {}))
    now = dt_module.datetime.now(dt_module.timezone.utc)
    gw.runtime_snapshot()  # seed self._runtime["a"] before observing directly on it

    # First failure, matching how observation.py classifies a bare 429 (no
    # unified-5h/7d "-status: rejected", no retry-after). Observed directly
    # rather than through handle() so the test doesn't depend on wall-clock
    # cooldown expiry; _sync_snapshot is exercised identically either way.
    gw._observe("a", ShortRateLimit(retry_after_seconds=None), now)
    assert gw.runtime_snapshot()["a"].consecutive_unretryable_failures == 1

    # Intervening Dashboard poll ticks: _sync_snapshot calls with no new
    # observation, as happens while a Profile sits in COOLDOWN.
    for _ in range(5):
        gw.runtime_snapshot()
    assert gw.runtime_snapshot()["a"].consecutive_unretryable_failures == 1  # NOT reset to 0

    gw._observe("a", ShortRateLimit(retry_after_seconds=None), now)
    assert gw.runtime_snapshot()["a"].consecutive_unretryable_failures == 2  # correctly escalated, not restarted at 1


def test_used_now_stays_visible_for_the_full_grace_window_not_just_seconds(pool_env, monkeypatch):
    # "Used now" means "the Profile an active session is currently using", not
    # "a request completed a moment ago". A normal gap between calls (thinking
    # time, a long tool call, reading a response) must not flicker it off; it
    # stays true until the session switches or goes idle for the grace window.
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    fake_now = [1000.0]
    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: fake_now[0])

    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    list(result.body_chunks)  # fully drain, as the server does while streaming;
                              # this triggers _wrap_with_in_flight_clear's completion

    fake_now[0] += gateway_module.Gateway._USED_NOW_GRACE_SECONDS - 1
    assert "a" in gw.in_flight_ids()  # still well within the grace window

    fake_now[0] += 2  # now just past the full grace window
    assert "a" not in gw.in_flight_ids()


def test_used_now_clears_immediately_on_a_real_rotation_switch(pool_env, monkeypatch):
    # Rotating away from a Profile must clear "Used now" right away rather than
    # linger for the rest of the grace window: the active session has moved on.
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    fake_now = [1000.0]
    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: fake_now[0])
    # Computed relative to now, not the fixed constant used elsewhere in this
    # file: recover_expired_cooldowns uses wall-clock time inside handle(), so
    # a hardcoded calendar date eventually reads as already-passed and would
    # recover "a" to ELIGIBLE before the second handle() reaches choose().
    future_reset = str(int(real_time.time()) + 3600)

    calls = []

    def transport(req):
        calls.append(req.headers.get("Authorization"))
        if len(calls) == 1:
            # "a" is draining — its very next request rotates away to "b".
            return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.99",
                                        "anthropic-ratelimit-unified-5h-reset": future_reset})
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                    "anthropic-ratelimit-unified-5h-reset": future_reset})

    gw = Gateway(transport=transport)
    r1 = gw.handle("POST", "/v1/messages", {}, b"{}")
    list(r1.body_chunks)
    assert "a" in gw.in_flight_ids()

    fake_now[0] += 1  # a moment later, well inside the grace window
    r2 = gw.handle("POST", "/v1/messages", {}, b"{}")
    list(r2.body_chunks)
    assert r2.profile_id == "b"  # rotation actually switched

    assert "a" not in gw.in_flight_ids()  # cleared immediately, not lingering
    assert "b" in gw.in_flight_ids()


def test_disabled_profile_never_selected(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=False)]))
    gw = Gateway(transport=lambda req: fake_response(200))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 503


def test_non_automatic_profile_not_auto_selected_when_no_current(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=False, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(200))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 503


def test_all_profiles_exhausted_returns_503_not_infinite_loop(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(429, {"anthropic-ratelimit-unified-5h-status": "rejected"}))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 503


def test_transport_network_error_rotates_to_next_profile_instead_of_crashing(pool_env):
    # A socket timeout, refused connection, or DNS failure against one
    # Profile's upstream must not crash the request thread with no response.
    # It should cooldown that Profile and try the next eligible one, exactly
    # like a 503/529 ProviderUnavailable response would.
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    calls = []

    def transport(req):
        calls.append(req.headers.get("Authorization"))
        if len(calls) == 1:
            raise TimeoutError("upstream did not respond")  # an OSError subclass
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.4",
                                    "anthropic-ratelimit-unified-5h-reset": "1787191800"})

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")

    assert result.status == 200  # the client never sees the network failure
    assert result.profile_id == "b"
    assert len(calls) == 2


def test_transport_network_error_on_every_profile_returns_503_not_unhandled_exception(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(ConnectionRefusedError("refused")))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 503
    assert result.error == "upstream_unreachable"
    assert result.error_detail.startswith("[claude-unlimited]")


def test_oversized_body_fails_fast_instead_of_looping_every_profile(pool_env):
    # No Profile can serve a body over the upstream limit, so retrying the
    # next one just repeats the error. Answer immediately with the status and
    # error type Anthropic itself uses (413 request_too_large), which is what
    # lets Claude Code strip images / compact rather than end the session.
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    calls = []
    gw = Gateway(transport=lambda req: (calls.append(1), fake_response(200))[1])
    oversized_body = b"x" * (MESSAGES_MAX_REQUEST_BYTES + 1)
    result = gw.handle("POST", "/v1/messages", {}, oversized_body)
    assert result.status == 413
    assert result.error == "request_too_large"
    assert calls == []  # failed before any network call
    # ...and says nothing about the Profile: it is still eligible afterwards.
    assert gw.handle("POST", "/v1/messages", {}, b"{}").status == 200


def test_body_between_the_old_20mb_cap_and_the_upstream_limit_is_forwarded(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    seen = []
    gw = Gateway(transport=lambda req: (seen.append(len(req.body)), fake_response(200))[1])
    body = b"x" * (MESSAGES_MAX_REQUEST_BYTES - 1000)  # ~32 MB, well over the old 20 MB cap
    result = gw.handle("POST", "/v1/messages", {}, body)
    assert result.status == 200
    assert seen and seen[0] >= len(body) - 100


def test_body_exactly_at_the_limit_is_forwarded(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(200))
    assert gw.handle("POST", "/v1/messages", {}, b"x" * MESSAGES_MAX_REQUEST_BYTES).status == 200


def test_oversized_body_with_old_screenshots_is_trimmed_and_forwarded_not_413(pool_env):
    # A long session's history of screenshots: trimming the oldest keeps it
    # going with the recent ones, instead of a 413 whose recovery strips all.
    import json
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    seen = []
    gw = Gateway(transport=lambda req: (seen.append(req.body), fake_response(200))[1])
    shot = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                        "data": "A" * (MESSAGES_MAX_REQUEST_BYTES // 2)}}
    body = json.dumps({"model": "m", "messages": [
        {"role": "user", "content": [shot]},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": [shot]},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "what changed?"},
    ]}).encode()
    result = gw.handle("POST", "/v1/messages", {}, body)
    assert result.status == 200
    assert len(seen[0]) <= MESSAGES_MAX_REQUEST_BYTES
    sent = json.loads(seen[0])["messages"]
    assert sent[0]["content"][0]["type"] == "text"   # oldest trimmed
    assert sent[2]["content"][0]["type"] == "image"  # newer one kept


def test_oversized_body_for_a_pinned_profile_is_413_too(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(200))
    result = gw.handle("POST", "/v1/messages", {}, b"x" * (MESSAGES_MAX_REQUEST_BYTES + 1),
                       forced_profile_id="a")
    assert (result.status, result.error) == (413, "request_too_large")


def test_reauthenticating_a_profile_clears_stuck_auth_invalid_state(pool_env):
    # An AUTH_INVALID Profile is excluded from choose()'s candidates and has no
    # time-based recovery, unlike COOLDOWN/EXHAUSTED. Refreshing its credential
    # (CLI `login`, "Import current login", re-pasting a token) must be enough
    # to retry it on the next poll or request, with no disable/enable toggle.
    import claude_unlimited.profiles as profile_repo

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    class RejectingThenAcceptingTransport:
        def __init__(self):
            self.calls = 0

        def __call__(self, req):
            self.calls += 1
            if self.calls == 1:
                return fake_response(401)
            return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                        "anthropic-ratelimit-unified-5h-reset": "1787191800"})

    transport = RejectingThenAcceptingTransport()
    gw = Gateway(transport=transport)

    rejected = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert rejected.status == 401  # the 401 is forwarded to the client unchanged
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.AUTH_INVALID

    still_stuck = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert still_stuck.status == 503  # re-attempting with no change does NOT self-heal
    assert transport.calls == 1  # AUTH_INVALID profiles aren't even retried

    class FakeSecretStoreWithSet(FakeSecretStore):
        def set_token(self, profile_id, token):
            self.tokens[profile_id] = token

    fake_store = FakeSecretStoreWithSet({"a": "tok-a"})
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(profile_repo, "secret_store", fake_store)
    try:
        profile_repo.update_credential("a", "fresh-token-after-reauth")
    finally:
        monkeypatch.undo()

    recovered = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert recovered.status == 200
    assert recovered.profile_id == "a"
    # And its usage is read straight away, not at the next scheduled read, so
    # the Dashboard fills in the moment the account is back.
    assert gw.take_usage_recheck_requests() == {"a"}
    assert gw.usage_recheck_wakeup.is_set()
    assert transport.calls == 2  # the refreshed credential got tried


def test_auth_invalid_oauth_profile_self_recovers_via_refresh_token_on_sync(pool_env, monkeypatch):
    # choose() never selects an AUTH_INVALID Profile, so the per-request
    # proactive refresh (_maybe_refresh_credential) can never run for one.
    # runtime_snapshot() — called by the Dashboard poll and the daemon's
    # background thread — must self-heal such a Profile from its refresh_token
    # alone, with no manual re-auth.
    import claude_unlimited.oauth_credential as oauth_credential
    import claude_unlimited.oauth_login as oauth_login
    import claude_unlimited.profiles as profile_repo

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    class SettableFakeSecretStore(FakeSecretStore):
        def set_token(self, profile_id, token):
            self.tokens[profile_id] = token

    fake_store = SettableFakeSecretStore({"a": "tok-a"})
    monkeypatch.setattr(gateway_module, "secret_store", fake_store)
    monkeypatch.setattr(profile_repo, "secret_store", fake_store)

    gw = Gateway(transport=lambda req: fake_response(401))
    rejected = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert rejected.status == 401
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.AUTH_INVALID

    # Now the credential behind it actually has a working refresh_token —
    # e.g. the access token's real TTL simply expired while this Profile
    # sat idle, not a truly dead/revoked grant.
    expired_blob = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token="tok-a", refresh_token="ref-a", expires_at=1))
    fake_store.tokens["a"] = expired_blob

    refresh_calls = []

    def fake_refresh(refresh_token, timeout=30.0):
        refresh_calls.append(refresh_token)
        return oauth_login.LoginTokens(access_token="tok-recovered", refresh_token="ref-a-rotated",
                                        expires_at=9_999_999_999_999)

    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token", fake_refresh)

    gw.runtime_snapshot()              # a poll schedules the check...
    gw.wait_for_credential_checks()    # ...which runs off the request thread
    snapshot = gw.runtime_snapshot()  # a bare sync, with no request and no manual re-auth

    assert refresh_calls == ["ref-a"]
    assert snapshot["a"].state == gateway_module.ProfileState.ELIGIBLE
    assert gw.take_usage_recheck_requests() == {"a"}   # its usage is read now
    persisted = oauth_credential.decode(fake_store.tokens["a"])
    assert persisted.access_token == "tok-recovered"


def test_rate_limited_refresh_backs_off_far_longer_than_a_normal_retry(pool_env, monkeypatch):
    # Retrying a rate-limited token endpoint on the normal cooldown keeps the
    # limiter tripped, since each attempt is another strike against it. A 429
    # must push the next allowed attempt far past the normal cooldown.
    import claude_unlimited.oauth_credential as oauth_credential
    import claude_unlimited.oauth_login as oauth_login

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    dead_for_now_blob = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token="tok-a", refresh_token="ref-a", expires_at=1))
    monkeypatch.setattr(gateway_module, "secret_store", FakeSecretStore({"a": dead_for_now_blob}))

    refresh_calls = []

    def fake_refresh(refresh_token, timeout=30.0):
        refresh_calls.append(refresh_token)
        raise oauth_login.OAuthLoginError("Token refresh failed (HTTP 429): rate limited", status_code=429)

    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token", fake_refresh)

    fake_now = [1000.0]
    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: fake_now[0])

    gw = Gateway(transport=lambda req: fake_response(401))
    gw.handle("POST", "/v1/messages", {}, b"{}")
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.AUTH_INVALID
    assert len(refresh_calls) == 1  # the first attempt, which was 429'd

    # Well past the normal cooldown but nowhere near the 429 backoff, so no
    # retry is allowed yet.
    fake_now[0] += gateway_module.Gateway._REFRESH_CHECK_COOLDOWN_SECONDS + 30
    gw.runtime_snapshot()
    assert len(refresh_calls) == 1  # still no second attempt

    # Now past the full rate-limit backoff window — a retry is due again.
    fake_now[0] += gateway_module.Gateway._RATE_LIMIT_BACKOFF_SECONDS
    gw.runtime_snapshot()
    assert len(refresh_calls) == 2


def test_auth_invalid_profile_with_dead_refresh_token_stays_auth_invalid(pool_env, monkeypatch):
    # A refresh against a revoked or expired refresh_token must not fake a
    # recovery; the Profile still needs a manual re-auth.
    import claude_unlimited.oauth_credential as oauth_credential
    import claude_unlimited.oauth_login as oauth_login

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    class SettableFakeSecretStore(FakeSecretStore):
        def set_token(self, profile_id, token):
            self.tokens[profile_id] = token

    dead_blob = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token="tok-a", refresh_token="ref-dead", expires_at=1))
    fake_store = SettableFakeSecretStore({"a": dead_blob})
    monkeypatch.setattr(gateway_module, "secret_store", fake_store)

    gw = Gateway(transport=lambda req: fake_response(401))
    gw.handle("POST", "/v1/messages", {}, b"{}")
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.AUTH_INVALID

    def fake_refresh(refresh_token, timeout=30.0):
        raise oauth_login.OAuthLoginError("refresh_token revoked")

    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token", fake_refresh)

    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.AUTH_INVALID


def test_idle_eligible_oauth_profile_is_refreshed_by_sync_alone_no_request_needed(pool_env, monkeypatch):
    # An ELIGIBLE Profile nearing expiry must be refreshed by runtime_snapshot()
    # itself (Dashboard poll, background thread). _maybe_refresh_credential runs
    # inside handle(), which never fires for a Profile nothing is routing to.
    import claude_unlimited.oauth_credential as oauth_credential
    import claude_unlimited.oauth_login as oauth_login
    import claude_unlimited.profiles as profile_repo

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    class SettableFakeSecretStore(FakeSecretStore):
        def set_token(self, profile_id, token):
            self.tokens[profile_id] = token

    expiring_blob = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token="tok-old", refresh_token="ref-a", expires_at=1))
    fake_store = SettableFakeSecretStore({"a": expiring_blob})
    monkeypatch.setattr(gateway_module, "secret_store", fake_store)
    monkeypatch.setattr(profile_repo, "secret_store", fake_store)

    refresh_calls = []

    def fake_refresh(refresh_token, timeout=30.0):
        refresh_calls.append(refresh_token)
        return oauth_login.LoginTokens(access_token="tok-new-fresh", refresh_token="ref-a-rotated",
                                        expires_at=9_999_999_999_999)

    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token", fake_refresh)

    gw = Gateway(transport=lambda req: fake_response(200))
    snapshot = gw.runtime_snapshot()  # no handle() call; a bare sync must trigger the refresh

    assert refresh_calls == ["ref-a"]
    assert snapshot["a"].state == gateway_module.ProfileState.ELIGIBLE
    persisted = oauth_credential.decode(fake_store.tokens["a"])
    assert persisted.access_token == "tok-new-fresh"


def test_expiring_oauth_credential_is_proactively_refreshed_before_use(pool_env, monkeypatch):
    # A Profile can look healthy while holding an access token that is already
    # at or near expiry. gateway.py must notice an expiring stored credential
    # and refresh it via its refresh_token BEFORE sending the request, not
    # after a 401 has already forced the Profile into AUTH_INVALID.
    import claude_unlimited.oauth_credential as oauth_credential
    import claude_unlimited.oauth_login as oauth_login
    import claude_unlimited.profiles as profile_repo

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    expired_blob = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token="tok-old-expired", refresh_token="ref-a", expires_at=1))  # epoch ms — long past

    class SettableFakeSecretStore(FakeSecretStore):
        def set_token(self, profile_id, token):
            self.tokens[profile_id] = token

    fake_store = SettableFakeSecretStore({"a": expired_blob})
    monkeypatch.setattr(gateway_module, "secret_store", fake_store)
    monkeypatch.setattr(profile_repo, "secret_store", fake_store)

    refresh_calls = []

    def fake_refresh(refresh_token, timeout=30.0):
        refresh_calls.append(refresh_token)
        return oauth_login.LoginTokens(access_token="tok-new-fresh", refresh_token="ref-a-rotated",
                                        expires_at=9_999_999_999_999)

    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token", fake_refresh)

    seen_auth_headers = []

    def transport(req):
        seen_auth_headers.append(req.headers.get("Authorization"))
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                    "anthropic-ratelimit-unified-5h-reset": "1787191800"})

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")

    assert result.status == 200
    assert refresh_calls == ["ref-a"]  # refreshed with the old refresh_token, before sending the request
    assert seen_auth_headers == ["Bearer tok-new-fresh"]  # the outbound request used the new token

    persisted = oauth_credential.decode(fake_store.tokens["a"])
    assert persisted.access_token == "tok-new-fresh"
    assert persisted.refresh_token == "ref-a-rotated"  # refreshed credential is persisted for next time too


def test_oauth_credential_with_no_known_expiry_is_never_proactively_refreshed(pool_env, monkeypatch):
    # A plain credential string carries no expiry info and no refresh_token, so
    # it must never trigger a refresh attempt.
    import claude_unlimited.oauth_login as oauth_login

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    monkeypatch.setattr(gateway_module, "secret_store", FakeSecretStore({"a": "plain-legacy-token"}))

    def fake_refresh(refresh_token, timeout=30.0):
        raise AssertionError("must not be called when there's no known refresh_token/expiry")

    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token", fake_refresh)

    seen_auth_headers = []

    def transport(req):
        seen_auth_headers.append(req.headers.get("Authorization"))
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                    "anthropic-ratelimit-unified-5h-reset": "1787191800"})

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")

    assert result.status == 200
    assert seen_auth_headers == ["Bearer plain-legacy-token"]


def test_fresh_oauth_blob_credential_sends_the_decoded_access_token_not_the_raw_blob(pool_env, monkeypatch):
    # A blob-shaped credential that is not expiring soon must still send the
    # DECODED access_token as the Bearer credential. The raw stored string is a
    # JSON object, and sending it produces a 401 indistinguishable from a
    # genuinely bad credential.
    import claude_unlimited.oauth_credential as oauth_credential
    import claude_unlimited.oauth_login as oauth_login

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    fresh_blob = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token="tok-fresh", refresh_token="ref-a", expires_at=9_999_999_999_999))  # far future
    monkeypatch.setattr(gateway_module, "secret_store", FakeSecretStore({"a": fresh_blob}))

    def fake_refresh(refresh_token, timeout=30.0):
        raise AssertionError("must not refresh a credential that isn't expiring soon")

    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token", fake_refresh)

    seen_auth_headers = []

    def transport(req):
        seen_auth_headers.append(req.headers.get("Authorization"))
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                    "anthropic-ratelimit-unified-5h-reset": "1787191800"})

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")

    assert result.status == 200
    assert seen_auth_headers == ["Bearer tok-fresh"]  # NOT the raw JSON blob


def test_refresh_failure_falls_back_to_the_decoded_access_token_not_the_raw_blob(pool_env, monkeypatch):
    # Same guarantee as above, on the refresh-attempted-and-failed path.
    import claude_unlimited.oauth_credential as oauth_credential
    import claude_unlimited.oauth_login as oauth_login

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    expired_blob = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token="tok-stale", refresh_token="ref-a", expires_at=1))
    monkeypatch.setattr(gateway_module, "secret_store", FakeSecretStore({"a": expired_blob}))

    def fake_refresh(refresh_token, timeout=30.0):
        raise oauth_login.OAuthLoginError("refresh endpoint unavailable")

    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token", fake_refresh)

    seen_auth_headers = []

    def transport(req):
        seen_auth_headers.append(req.headers.get("Authorization"))
        return fake_response(401)

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")

    assert result.status == 401
    assert seen_auth_headers == ["Bearer tok-stale"]  # NOT the raw JSON blob


def test_force_active_overrides_priority_and_makes_the_profile_sticky(pool_env):
    # Profile "a" would normally win automatic selection over "b". Take over
    # must pick "b" anyway and keep it picked on following requests.
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))

    assert gw.force_active("b") is True
    r1 = gw.handle("POST", "/v1/messages", {}, b"{}")
    r2 = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert r1.profile_id == "b"
    assert r2.profile_id == "b"  # sticky, not a one-shot pin


def test_force_active_overrides_a_draining_profile_past_its_threshold(pool_env):
    # A Profile past its switch_threshold is DRAINING and normally excluded
    # from new selection. Take over must still make it active.
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.995",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    gw.handle("POST", "/v1/messages", {}, b"{}")  # pushes it into DRAINING (>98% default threshold)
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.DRAINING

    assert gw.force_active("a") is True
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.ELIGIBLE


def test_a_leaked_in_flight_slot_self_heals_and_stops_pinning_used_now(pool_env, monkeypatch):
    # A request whose body never drains (client walked away, upstream hung)
    # leaves its Profile in _in_flight forever. Without a bound that pins "Used
    # now" and wedges is_idle indefinitely — actually observed as a Profile
    # stuck "Used now" 20+ minutes after its last request. in_flight_ids() and
    # seconds_since_last_activity() must ignore a slot older than the cap.
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    fake_now = [1000.0]
    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: fake_now[0])
    gw = Gateway(transport=lambda req: fake_response(200))

    with gw._lock:
        gw._in_flight.add("a")
        gw._in_flight_since["a"] = fake_now[0]  # a request starts and never drains

    assert "a" in gw.in_flight_ids()          # while fresh, correctly "Used now"
    assert gw.seconds_since_last_activity() == 0.0
    assert not gw.is_idle(60)

    fake_now[0] += Gateway._IN_FLIGHT_MAX_SECONDS + 1  # long past any real request
    assert "a" not in gw.in_flight_ids()      # the leaked slot stops counting
    assert gw.is_idle(60)                      # ...and no longer wedges the idle check


def test_waiting_for_an_answer_that_is_not_streamed_keeps_the_pool_busy(pool_env, monkeypatch):
    # An idle pool lets a downloaded update restart the daemon.
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    fake_now = [1000.0]
    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: fake_now[0])
    seen = []

    def transport(req):
        fake_now[0] += 599
        seen.append((gw.in_flight_ids(), gw.is_idle(60)))
        return fake_response(200)

    gw = Gateway(transport=transport)
    assert gw.handle("POST", "/v1/messages", {}, b'{"stream": false}').status == 200
    assert seen == [({"a"}, False)]


def test_force_active_clears_the_previous_profiles_used_now(pool_env):
    # A profile that just served shows "Used now" for its grace window. Taking
    # over with a DIFFERENT profile is an explicit "I'm on this one now", so the
    # one moved away from must stop showing "Used now" immediately rather than
    # lingering for the rest of the 15-minute grace (the reported bug: switching
    # to Codex left the old account stuck on "Used now").
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="codex", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    r = gw.handle("POST", "/v1/messages", {}, b"{}")  # "a" serves...
    list(r.body_chunks)  # ...drain so it moves to the grace window ("Used now")
    assert "a" in gw.in_flight_ids()

    assert gw.force_active("b") is True
    assert "a" not in gw.in_flight_ids()  # cleared on takeover, not lingering


def test_force_active_keeps_used_now_when_a_request_is_genuinely_in_flight(pool_env):
    # The grace clear must NOT drop a profile that has a request actually
    # streaming right now (e.g. another pinned terminal) — only the idle grace.
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="codex", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(200))
    gw._current_profile_id = "a"
    gw._in_flight.add("a")  # a real request is being served on "a" right now

    assert gw.force_active("b") is True
    assert "a" in gw.in_flight_ids()  # still genuinely in use, stays lit


def test_force_active_returns_false_for_a_disabled_profile(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=False)]))
    gw = Gateway(transport=lambda req: fake_response(200))
    assert gw.force_active("a") is False
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.DISABLED  # untouched, not resurrected


def test_force_active_returns_false_for_an_unknown_profile(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(200))
    assert gw.force_active("does-not-exist") is False


def test_forced_profile_id_always_picks_that_profile_even_when_a_lower_priority_one_would_normally_win(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="b")
    assert result.status == 200
    assert result.profile_id == "b"


def test_forced_profile_id_never_moves_the_shared_current_profile_pointer(pool_env):
    # Pinning one terminal must not disturb other concurrent, rotating
    # sessions' view of the active Profile. A forced request updates its own
    # Profile's runtime state, so Dashboard usage stays accurate, but never
    # touches self._current_profile_id or fires a "Rotated" notification.
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    gw.handle("POST", "/v1/messages", {}, b"{}")  # normal request: "a" becomes current
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.ELIGIBLE

    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="b")
    assert result.profile_id == "b"

    unforced_again = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert unforced_again.profile_id == "a"  # the forced "b" request never became sticky


def test_forced_profile_id_bypasses_cooldown_and_draining_like_take_over_does(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.995",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    gw.handle("POST", "/v1/messages", {}, b"{}")  # pushes "a" into DRAINING
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.DRAINING

    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="a")
    assert result.status == 200
    assert result.profile_id == "a"


def test_forced_profile_id_returns_the_real_quota_exhausted_response_instead_of_rotating(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))
    calls = []

    def transport(req):
        calls.append(req.headers.get("Authorization"))
        return fake_response(429, {"anthropic-ratelimit-unified-5h-status": "rejected"})

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="a")
    assert result.status == 429  # the upstream response, not a synthesized 503
    assert result.profile_id == "a"
    assert len(calls) == 1  # never tried "b": pinned means pinned


def test_forced_profile_id_refuses_immediately_when_it_needs_reauth(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    class CountingTransport:
        def __init__(self):
            self.calls = 0

        def __call__(self, req):
            self.calls += 1
            return fake_response(401)

    transport = CountingTransport()
    gw = Gateway(transport=transport)
    gw.handle("POST", "/v1/messages", {}, b"{}")  # a 401 pushes "a" into AUTH_INVALID
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.AUTH_INVALID
    assert transport.calls == 1

    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="a")
    assert result.status == 503
    assert result.error == "forced_profile_needs_reauth"
    assert transport.calls == 1  # no retry against a credential already known dead


def test_forced_profile_id_for_a_disabled_profile_returns_a_clear_error(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=False)]))
    gw = Gateway(transport=lambda req: fake_response(200))
    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="a")
    assert result.status == 503
    assert result.error == "forced_profile_disabled"


def test_forced_profile_id_for_an_unknown_profile_returns_a_clear_error(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(200))
    result = gw.handle("POST", "/v1/messages", {}, b"{}", forced_profile_id="does-not-exist")
    assert result.status == 503
    assert result.error == "forced_profile_missing"


def test_unsupported_model_on_api_profile_retries_with_its_default_model(pool_env):
    import json
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True,
                                      default_model="claude-haiku-4-5")]))

    def transport(req):
        model = json.loads(req.body)["model"]
        if model != "claude-haiku-4-5":
            return fake_response(403, body=b'{"error":{"type":"permission_error"}}')
        return fake_response(200, body=b"ok-with-default-model")

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, json.dumps({"model": "claude-opus-5", "messages": []}).encode())
    assert result.status == 200
    assert result.profile_id == "a"
    # The discarded first 403 must not mark the Profile AUTH_INVALID: nothing
    # was wrong with the credential.
    assert gw.runtime_snapshot()["a"].state != gateway_module.ProfileState.AUTH_INVALID


def test_model_fallback_does_not_apply_to_oauth_profiles(pool_env):
    import json
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True,
                                      default_model="claude-haiku-4-5")]))
    calls = []

    def transport(req):
        calls.append(req.body)
        return fake_response(403, body=b'{"error":{"type":"permission_error"}}')

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, json.dumps({"model": "claude-opus-5", "messages": []}).encode())
    assert len(calls) == 1  # no retry: default_model fallback is API-kind only
    assert result.status == 403


def test_model_fallback_not_attempted_when_already_using_default_model(pool_env):
    import json
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True,
                                      default_model="claude-haiku-4-5")]))
    calls = []

    def transport(req):
        calls.append(req.body)
        return fake_response(403, body=b'{"error":{"type":"permission_error"}}')

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, json.dumps({"model": "claude-haiku-4-5", "messages": []}).encode())
    assert len(calls) == 1  # retrying with an identical body would just reproduce the same failure
    assert result.status == 403


def test_model_fallback_not_attempted_when_profile_has_no_default_model(pool_env):
    import json
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True)]))
    calls = []

    def transport(req):
        calls.append(req.body)
        return fake_response(403, body=b'{"error":{"type":"permission_error"}}')

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, json.dumps({"model": "claude-opus-5", "messages": []}).encode())
    assert len(calls) == 1
    assert result.status == 403


def test_api_profile_over_its_token_threshold_is_excluded_from_rotation(pool_env):
    import claude_unlimited.usage_history as usage_history
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True, token_threshold=1000),
        Profile(id="b", name="B", kind="api", priority=2, automatic=True, enabled=True),
    ]))
    usage_history.record("a", None, "claude-sonnet-5", {"input_tokens": 900, "output_tokens": 200})  # 1100 >= 1000

    gw = Gateway(transport=lambda req: fake_response(200))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.profile_id == "b"  # "a" is over budget, skipped despite higher priority
    # EXHAUSTED, not DRAINING: a hard token cap that has already been passed is
    # exhausted. DRAINING's "near threshold" wording fits OAuth's soft %
    # crossing, not this.
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.EXHAUSTED


def test_api_profile_under_its_token_threshold_stays_eligible(pool_env):
    import claude_unlimited.usage_history as usage_history
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True,
                                      token_threshold=1000)]))
    usage_history.record("a", None, "claude-sonnet-5", {"input_tokens": 100, "output_tokens": 50})  # 150 < 1000

    gw = Gateway(transport=lambda req: fake_response(200))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.profile_id == "a"


def test_token_threshold_has_no_effect_on_oauth_profiles(pool_env):
    # token_threshold is an api-kind concept only. Even when set (e.g. left over
    # from a kind change), it must never gate an OAuth Profile.
    import claude_unlimited.usage_history as usage_history
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True,
                                      token_threshold=100)]))
    usage_history.record("a", None, "claude-sonnet-5", {"input_tokens": 900, "output_tokens": 200})

    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.profile_id == "a"


def test_token_threshold_does_not_override_auth_invalid_or_disabled(pool_env):
    import claude_unlimited.usage_history as usage_history
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=False,
                                      token_threshold=1000)]))
    usage_history.record("a", None, "claude-sonnet-5", {"input_tokens": 100, "output_tokens": 50})

    gw = Gateway(transport=lambda req: fake_response(200))
    gw.handle("POST", "/v1/messages", {}, b"{}")
    # Still DISABLED, not EXHAUSTED: a budget check must never resurrect a
    # Profile the user explicitly turned off.
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.DISABLED


def test_raising_switch_threshold_instantly_recovers_a_draining_oauth_profile(pool_env):
    # Raising the threshold must recover a DRAINING Profile on its own, with no
    # disable/enable toggle and no new request.
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True,
                                      switch_threshold=50.0)]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.6",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    gw.handle("POST", "/v1/messages", {}, b"{}")  # 60% >= 50% threshold -> DRAINING
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.DRAINING

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True,
                                      switch_threshold=80.0)]))
    # A bare re-check (the Dashboard's own poll of runtime_snapshot()) recovers
    # it, with no new request.
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.ELIGIBLE


def test_lowering_switch_threshold_below_last_usage_does_not_falsely_recover(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True,
                                      switch_threshold=50.0)]))
    gw = Gateway(transport=lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.6",
                                                            "anthropic-ratelimit-unified-5h-reset": "1787191800"}))
    gw.handle("POST", "/v1/messages", {}, b"{}")
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.DRAINING

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True,
                                      switch_threshold=40.0)]))  # still below last-observed 60%
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.DRAINING


def test_raising_token_threshold_instantly_recovers_an_exhausted_api_profile(pool_env):
    import claude_unlimited.usage_history as usage_history
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True,
                                      token_threshold=100)]))
    usage_history.record("a", None, "claude-sonnet-5", {"input_tokens": 100, "output_tokens": 50})  # 150 >= 100
    gw = Gateway(transport=lambda req: fake_response(200))
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.EXHAUSTED

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True,
                                      token_threshold=1000)]))
    assert gw.runtime_snapshot()["a"].state == gateway_module.ProfileState.ELIGIBLE


def _spend(profile_id, model="claude-sonnet-5"):
    """Records one request that cost $2."""
    import claude_unlimited.usage_history as usage_history
    usage_history.record(profile_id, None, model, {"input_tokens": 1_000_000, "output_tokens": 0})


def _capped_pool(cap, kind="api", **fields):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind=kind, priority=1, automatic=True, enabled=True,
                monthly_budget_cap=cap, **fields),
        Profile(id="b", name="B", kind=kind, priority=2, automatic=True, enabled=True),
    ]))


def test_api_profile_at_its_monthly_budget_cap_is_excluded_from_rotation(pool_env):
    _capped_pool(4.0)
    gw = Gateway(transport=lambda req: fake_response(200))
    _spend("a")
    assert gw.handle("POST", "/v1/messages", {}, b"{}").profile_id == "a"  # $2 of $4

    _spend("a")
    assert gw.handle("POST", "/v1/messages", {}, b"{}").profile_id == "b"
    assert gw.runtime_snapshot()["a"].state == ProfileState.EXHAUSTED
    # A restarted daemon works the cap out again from the stored requests.
    assert Gateway(transport=lambda req: fake_response(200)).handle(
        "POST", "/v1/messages", {}, b"{}").profile_id == "b"


@pytest.mark.parametrize("cap", [5.0, None])
def test_raising_or_removing_the_monthly_cap_instantly_recovers_the_profile(pool_env, cap):
    _capped_pool(1.0)
    _spend("a")
    gw = Gateway(transport=lambda req: fake_response(200))
    assert gw.runtime_snapshot()["a"].state == ProfileState.EXHAUSTED

    _capped_pool(cap)
    assert gw.runtime_snapshot()["a"].state == ProfileState.ELIGIBLE


def test_a_new_month_brings_a_capped_profile_back(pool_env, monkeypatch):
    import claude_unlimited.usage_history as usage_history
    _capped_pool(1.0)
    _spend("a")
    gw = Gateway(transport=lambda req: fake_response(200))
    assert gw.handle("POST", "/v1/messages", {}, b"{}").profile_id == "b"

    monkeypatch.setattr(usage_history, "_month_start_utc", lambda: "2999-01-01 00:00:00")
    assert gw.runtime_snapshot()["a"].state == ProfileState.ELIGIBLE


def test_a_reopened_usage_window_does_not_lift_the_monthly_cap(pool_env):
    # An Anthropic-compatible gateway can pass usage windows on for an API key.
    _capped_pool(1.0)
    gw = Gateway(transport=lambda req: fake_response(200, {
        "anthropic-ratelimit-unified-5h-utilization": "0.1",
        "anthropic-ratelimit-unified-5h-reset": str(int(time.time()) - 60)}))
    assert gw.handle("POST", "/v1/messages", {}, b"{}").profile_id == "a"
    assert gw.runtime_snapshot()["a"].resets_at is not None

    _spend("a")
    assert gw.handle("POST", "/v1/messages", {}, b"{}").profile_id == "b"


def test_monthly_cap_has_no_effect_on_oauth_profiles_or_unpriced_models(pool_env):
    gw = Gateway(transport=lambda req: fake_response(200))
    _capped_pool(1.0, kind="oauth")
    _spend("a")
    assert gw.runtime_snapshot()["a"].state == ProfileState.ELIGIBLE

    _capped_pool(1.0)
    _spend("b", model="a-model-with-no-known-price")
    assert gw.runtime_snapshot()["b"].state == ProfileState.ELIGIBLE


def test_usage_numbers_and_current_profile_survive_a_restart(pool_env):
    # A fresh Gateway() — which is what a daemon restart is — must rehydrate
    # usage numbers and the current Profile from what the previous instance
    # persisted, rather than showing a blank "not yet observed" Dashboard while
    # the quota window is still open.
    import time as time_module

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    future_epoch = int(time_module.time()) + 3600  # 1h ahead of now, not a fixed constant
    gw1 = Gateway(transport=lambda req: fake_response(200, {
        "anthropic-ratelimit-unified-5h-utilization": "0.42",
        "anthropic-ratelimit-unified-5h-reset": str(future_epoch),
    }))
    gw1.handle("POST", "/v1/messages", {}, b"{}")
    assert gw1.runtime_snapshot()["a"].last_usage_percent == 42.0

    gw2 = Gateway(transport=lambda req: fake_response(200))  # simulates the daemon restarting
    restored = gw2.runtime_snapshot()["a"]
    assert restored.last_usage_percent == 42.0
    assert restored.resets_at is not None
    assert restored.state == gateway_module.ProfileState.ELIGIBLE  # state is not restored, only the numbers

    from claude_unlimited.router import choose
    from claude_unlimited.router import PoolSnapshot
    from datetime import datetime, timezone
    decision = choose(PoolSnapshot(profiles=list(gw2.runtime_snapshot().values()), current_profile_id="a"),
                       datetime.now(timezone.utc))
    assert decision.profile_id == "a"  # current_profile_id was restored too


def test_a_claude_account_at_100_percent_week_that_still_answers_stays_eligible(pool_env):
    # Claude signals a spent week by rejecting (7d status "rejected"); a 200 at
    # 100% means overage is serving, so the account must not be idled.
    import time as time_module

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    now = int(time_module.time())
    gw1 = Gateway(transport=lambda req: fake_response(200, {
        "anthropic-ratelimit-unified-5h-utilization": "0.05",
        "anthropic-ratelimit-unified-5h-reset": str(now + 3600),
        "anthropic-ratelimit-unified-7d-utilization": "1.0",
        "anthropic-ratelimit-unified-7d-reset": str(now + 2 * 86400),
    }))
    gw1.handle("POST", "/v1/messages", {}, b"{}")
    assert gw1.runtime_snapshot()["a"].state == gateway_module.ProfileState.ELIGIBLE

    gw2 = Gateway(transport=lambda req: fake_response(200))
    assert gw2.runtime_snapshot()["a"].state == gateway_module.ProfileState.ELIGIBLE


def test_expired_usage_number_is_not_restored_after_a_restart(pool_env):
    # A window whose reset time has already passed must not be restored:
    # showing a used-percent past its own reset is wrong, not merely stale.
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))
    past_epoch = 1_700_000_000  # long past, regardless of when this test runs
    gw1 = Gateway(transport=lambda req: fake_response(200, {
        "anthropic-ratelimit-unified-5h-utilization": "0.91",
        "anthropic-ratelimit-unified-5h-reset": str(past_epoch),
    }))
    gw1.handle("POST", "/v1/messages", {}, b"{}")

    gw2 = Gateway(transport=lambda req: fake_response(200))
    restored = gw2.runtime_snapshot()["a"]
    assert restored.last_usage_percent is None
    assert restored.resets_at is None


def test_rate_limited_refresh_backs_off_further_each_time(pool_env, monkeypatch):
    """A flat retry interval never lets a persistently rate-limited endpoint
    recover — it keeps arriving at the same rate indefinitely."""
    import claude_unlimited.gateway as gw_mod
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True, account_uuid="u")]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no transport")))

    def always_rate_limited(_token):
        raise gw_mod.oauth_login.OAuthLoginError("rate limited", status_code=429)

    monkeypatch.setattr(gw_mod.oauth_login, "refresh_access_token", always_rate_limited)

    waits = []
    now = [1000.0]
    monkeypatch.setattr(gw_mod.time, "monotonic", lambda: now[0])
    for _ in range(4):
        try:
            gw._try_refresh("a", "refresh-tok")
        except gw_mod.oauth_login.OAuthLoginError:
            pass
        waits.append(gw._refresh_check_not_before["a"] - now[0])
        now[0] = gw._refresh_check_not_before["a"]  # jump to when it is allowed again

    assert waits == sorted(waits), waits
    assert waits[1] > waits[0] and waits[2] > waits[1], waits
    assert waits[-1] <= Gateway._RATE_LIMIT_BACKOFF_CEILING_SECONDS


def test_a_successful_refresh_clears_the_rate_limit_streak(pool_env, monkeypatch):
    import claude_unlimited.gateway as gw_mod
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True, account_uuid="u")]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no transport")))
    gw._refresh_rate_limited_streak["a"] = 3

    monkeypatch.setattr(gw_mod.oauth_login, "refresh_access_token",
                        lambda _t: gw_mod.oauth_login.LoginTokens(
                            access_token="new", refresh_token="r2", expires_at=None))
    assert gw._try_refresh("a", "refresh-tok").access_token == "new"
    assert "a" not in gw._refresh_rate_limited_streak


def _runtime_file(tmp_path, monkeypatch):
    import claude_unlimited.gateway as gw_mod
    path = tmp_path / "runtime_state.json"
    monkeypatch.setattr(gw_mod.runtime_state, "RUNTIME_STATE_FILE", path)
    return path


def test_needs_reauth_survives_a_restart(pool_env, monkeypatch):
    """A rejected credential does not repair itself by restarting. Coming back
    as 'healthy' would misreport it and fail on the next request anyway."""
    import claude_unlimited.gateway as gw_mod
    _runtime_file(pool_env, monkeypatch)
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True, account_uuid="u")]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no transport")))
    gw.runtime_snapshot()
    gw._observe("a", AuthInvalid(), datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert gw.runtime_snapshot()["a"].state == ProfileState.AUTH_INVALID
    gw._persist()

    revived = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no transport")))
    assert revived.runtime_snapshot()["a"].state == ProfileState.AUTH_INVALID


def test_usage_numbers_survive_a_restart(pool_env, monkeypatch):
    import claude_unlimited.gateway as gw_mod
    _runtime_file(pool_env, monkeypatch)
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True, account_uuid="u")]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no transport")))
    gw.runtime_snapshot()
    future = datetime.now(timezone.utc) + timedelta(hours=4)
    gw._observe("a", UsageSnapshot(percent=5.0, resets_at=future, confidence="measured"),
                datetime.now(timezone.utc))
    gw._persist()

    revived = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no transport")))
    assert revived.runtime_snapshot()["a"].last_usage_percent == 5.0


def test_a_profile_disabled_while_down_comes_back_disabled(pool_env, monkeypatch):
    """Configuration always wins over restored state."""
    _runtime_file(pool_env, monkeypatch)
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True, account_uuid="u")]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no transport")))
    gw.runtime_snapshot()
    gw._observe("a", AuthInvalid(), datetime(2026, 1, 1, tzinfo=timezone.utc))
    gw._persist()

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=False, account_uuid="u")]))
    revived = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no transport")))
    assert revived.runtime_snapshot()["a"].state == ProfileState.DISABLED


def test_is_idle_reflects_real_usage():
    gw = Gateway(transport=lambda req: None)
    assert gw.is_idle(600) is True          # nothing served yet
    gw._last_active["a"] = real_time.monotonic()
    assert gw.is_idle(600) is False         # just used
    assert gw.seconds_since_last_activity() < 5
    gw._in_flight.add("a")
    assert gw.seconds_since_last_activity() == 0.0


# --- a credential store that will not answer is transient, not "exhausted" ---


def test_a_keychain_failure_cools_the_profile_down_instead_of_exhausting_it(pool_env, monkeypatch):
    """A locked Keychain says nothing about an account's quota.

    This used to report QuotaExhausted(resets_at=None), and
    recover_expired_cooldowns() only recovers an EXHAUSTED Profile that HAS a
    reset time — so a Keychain locked for a few seconds removed a healthy
    account from rotation until the next daemon restart, labelled "exhausted"
    on the Dashboard."""
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    class LockedForA:
        def get_token(self, profile_id):
            if profile_id == "a":
                raise RuntimeError("User interaction is not allowed (keychain locked)")
            return "tok-b"

    monkeypatch.setattr(gateway_module, "secret_store", LockedForA())
    gw = Gateway(transport=lambda req: fake_response(
        200, {"anthropic-ratelimit-unified-5h-utilization": "0.1",
              "anthropic-ratelimit-unified-5h-reset": "1787191800"}))

    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.status == 200 and result.profile_id == "b"  # rotated past it

    runtime = gw.runtime_snapshot()["a"]
    assert runtime.state == ProfileState.COOLDOWN
    # The property that matters: a deadline exists, so it comes back by itself.
    assert runtime.cooldown_until is not None
    assert runtime.state != ProfileState.EXHAUSTED


# --- a codex account must be able to self-heal, exactly like an oauth one ---


def _codex_pool():
    save_pool(Pool(profiles=[Profile(
        id="a", name="Codex", kind="codex", auth_mode="chatgpt_subscription",
        automatic=True, enabled=True)]))


def test_an_auth_invalid_codex_profile_recovers_via_its_refresh_token(pool_env, monkeypatch):
    """choose() never picks an AUTH_INVALID Profile, and the per-request
    refresh only runs for a Profile that was picked — so without a sync-driven
    recovery a codex account was stranded until a manual re-auth, while the
    identical oauth case healed itself. AUTH_INVALID also survives a restart,
    so "restart the daemon" was not a way out either."""
    import claude_unlimited.openai_credential as openai_credential

    _codex_pool()
    stored = openai_credential.encode(openai_credential.StoredOpenAICredential(
        access_token="dead", refresh_token="ref-1", account_id="acct-1", id_token=None))
    monkeypatch.setattr(gateway_module, "secret_store", FakeSecretStore({"a": stored}))
    # Patched before anything can call it: the real one reaches OpenAI.
    calls = []
    fresh = openai_credential.StoredOpenAICredential(
        access_token="alive", refresh_token="ref-2", account_id="acct-1", id_token=None)
    monkeypatch.setattr(gateway_module.openai_bridge, "refresh_now",
                        lambda profile_id, cred, **kw: calls.append(profile_id) or fresh)

    gw = Gateway(transport=lambda req: fake_response(200))
    gw.runtime_snapshot()  # populate _runtime before observing into it
    gw._observe("a", AuthInvalid(), datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert gw._runtime["a"].state == ProfileState.AUTH_INVALID

    gw.runtime_snapshot()
    gw.wait_for_credential_checks()
    assert gw.runtime_snapshot()["a"].state == ProfileState.ELIGIBLE
    assert gw.take_usage_recheck_requests() == {"a"}   # codex too: read its usage now
    assert calls == ["a"], "the refresh was never attempted for a codex profile"


def test_a_codex_profile_whose_refresh_token_is_dead_stays_auth_invalid(pool_env, monkeypatch):
    """Recovery must never be faked: a revoked grant still needs a re-auth."""
    import claude_unlimited.openai_credential as openai_credential

    _codex_pool()
    stored = openai_credential.encode(openai_credential.StoredOpenAICredential(
        access_token="dead", refresh_token="revoked", account_id="acct-1", id_token=None))
    monkeypatch.setattr(gateway_module, "secret_store", FakeSecretStore({"a": stored}))
    monkeypatch.setattr(gateway_module.openai_bridge, "refresh_now",
                        lambda profile_id, cred, **kw: None)

    gw = Gateway(transport=lambda req: fake_response(200))
    gw.runtime_snapshot()  # populate _runtime before observing into it
    gw._observe("a", AuthInvalid(), datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert gw.runtime_snapshot()["a"].state == ProfileState.AUTH_INVALID


def test_a_codex_api_key_profile_is_left_alone(pool_env, monkeypatch):
    """A raw OpenAI API key has no refresh token; probing one would be a
    pointless keychain read on every sync tick."""
    save_pool(Pool(profiles=[Profile(
        id="a", name="Key", kind="codex", auth_mode="api_key",
        automatic=True, enabled=True)]))
    monkeypatch.setattr(gateway_module, "secret_store", FakeSecretStore({"a": "sk-proj-x"}))
    monkeypatch.setattr(gateway_module.openai_bridge, "refresh_now",
                        lambda profile_id, cred, **kw: pytest.fail("refreshed an API-key profile"))

    gw = Gateway(transport=lambda req: fake_response(200))
    gw.runtime_snapshot()  # populate _runtime before observing into it
    gw._observe("a", AuthInvalid(), datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert gw.runtime_snapshot()["a"].state == ProfileState.AUTH_INVALID


# --- transport failures that are not OSError -------------------------------


def test_a_malformed_upstream_response_rotates_instead_of_crashing(pool_env):
    """http.client.HTTPException is NOT an OSError. Catching only OSError let
    BadStatusLine/IncompleteRead — a proxy or middlebox returning garbage —
    escape handle() entirely: the client got a dropped connection with no HTTP
    status at all, and the Profile's in-flight slot leaked forever."""
    import http.client

    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    seen = []

    def transport(req):
        seen.append(req.headers.get("Authorization"))
        if len(seen) <= 2:   # the first send and its one same-profile retry
            raise http.client.BadStatusLine("\x16\x03\x01")
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.2",
                                    "anthropic-ratelimit-unified-5h-reset": "1787191800"})

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")

    assert result.status == 200 and result.profile_id == "b"
    assert gw.runtime_snapshot()["a"].state == ProfileState.COOLDOWN


def test_an_unexpected_transport_error_does_not_leak_the_in_flight_slot(pool_env):
    """A leaked slot pins "Used now" on forever and wedges the idle check the
    auto-updater waits for, so the bug outlives the request that caused it."""
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))

    def transport(req):
        raise RuntimeError("a genuine bug, not a network failure")

    gw = Gateway(transport=transport)
    with pytest.raises(RuntimeError):
        gw.handle("POST", "/v1/messages", {}, b"{}")

    assert gw._in_flight == set()


def test_the_sync_loop_does_not_read_the_keychain_on_every_poll(pool_env, monkeypatch):
    """secret_store.get_token forks the `security` CLI on macOS, and this runs
    for every oauth Profile on every ~1s Dashboard poll, inside the lock every
    request also takes. The throttle used to be checked only inside
    _try_refresh — after the read — so it gated the network call but not the
    subprocess, contradicting its own field docstring."""
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ]))

    reads = []

    class CountingStore:
        def get_token(self, profile_id):
            reads.append(profile_id)
            return "tok"

    monkeypatch.setattr(gateway_module, "secret_store", CountingStore())
    monkeypatch.setattr(gateway_module.oauth_credential, "decode",
                        lambda blob: gateway_module.oauth_credential.StoredOAuthCredential(
                            access_token="t", refresh_token="r", expires_at=None))
    monkeypatch.setattr(gateway_module.oauth_credential, "is_expiring_soon", lambda cred: True)
    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token",
                        lambda token: (_ for _ in ()).throw(
                            gateway_module.oauth_login.OAuthLoginError("nope")))

    gw = Gateway(transport=lambda req: fake_response(200))
    gw.runtime_snapshot()
    after_first = len(reads)
    for _ in range(20):          # twenty more poll ticks, well inside the window
        gw.runtime_snapshot()

    assert len(reads) == after_first, (
        f"the keychain was read {len(reads) - after_first} more times across 20 polls")


def test_repeated_rate_limits_back_off_but_never_stop_retrying(pool_env, monkeypatch):
    """This used to give up permanently, and that was a deadlock.

    The streak is cleared only by a SUCCESSFUL refresh, and the give-up check
    returned before ever attempting one — so nothing could clear it and no
    retry ever happened again. The only exits were a manual re-auth or a daemon
    restart, which made a daemon left running the one case that could never
    recover. A real account sat given-up for seven hours and then expired.

    The escalating backoff is the protection: at the ceiling this is about four
    attempts a day, which is not noise against anyone's limiter."""
    import claude_unlimited.gateway as gw_mod
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True, account_uuid="u")]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no transport")))

    calls = []

    def always_rate_limited(_token):
        calls.append(1)
        raise gw_mod.oauth_login.OAuthLoginError("rate limited", status_code=429)

    monkeypatch.setattr(gw_mod.oauth_login, "refresh_access_token", always_rate_limited)
    now = [1000.0]
    monkeypatch.setattr(gw_mod.time, "monotonic", lambda: now[0])

    waits = []
    for _ in range(20):
        try:
            gw._try_refresh("a", "refresh-tok")
        except gw_mod.oauth_login.OAuthLoginError:
            pass
        deadline = gw._refresh_check_not_before.get("a", now[0])
        waits.append(deadline - now[0])
        now[0] = deadline + 1

    # Every single attempt was made — none were refused by a permanent wall.
    assert len(calls) == 20, len(calls)
    # The wait escalates and then holds at the ceiling, rather than stopping.
    assert waits[0] < waits[3] <= Gateway._RATE_LIMIT_BACKOFF_CEILING_SECONDS
    assert waits[-1] == Gateway._RATE_LIMIT_BACKOFF_CEILING_SECONDS


def test_the_backoff_ceiling_keeps_retries_to_roughly_four_a_day(pool_env):
    """The number that has to stay defensible: this is what replaces the
    permanent give-up as the protection against hammering the endpoint."""
    per_day = 24 * 3600 / Gateway._RATE_LIMIT_BACKOFF_CEILING_SECONDS
    assert per_day <= 6, per_day


def test_a_stuck_account_does_not_hammer_the_token_endpoint(pool_env, monkeypatch):
    """This is what earned the 429s.

    A Profile that is already needs-re-auth bypasses the expiry check so it can
    self-heal — but it shared the 60s refresh cooldown, so it asked the token
    endpoint to refresh a dead credential 1,440 times a day. Anthropic rate
    limited it, which kept it needs-re-auth, which made it ask again in 60s.

    A recovery poll does not need to be fast. A preventive refresh does, and
    keeps the short interval."""
    import claude_unlimited.gateway as gw_mod

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True, account_uuid="u")]))
    stored = gw_mod.oauth_credential.encode(gw_mod.oauth_credential.StoredOAuthCredential(
        access_token="dead", refresh_token="r", expires_at=None))
    monkeypatch.setattr(gw_mod, "secret_store", FakeSecretStore({"a": stored}))
    # NOT a 429: that path overwrites the cooldown with its own escalating
    # backoff, which would measure the wrong thing entirely.
    monkeypatch.setattr(gw_mod.oauth_login, "refresh_access_token",
                        lambda token: (_ for _ in ()).throw(
                            gw_mod.oauth_login.OAuthLoginError("server error", status_code=500)))

    gw = Gateway(transport=lambda req: fake_response(200))
    gw.runtime_snapshot()
    gw._observe("a", AuthInvalid(), datetime(2026, 1, 1, tzinfo=timezone.utc))

    now = [1000.0]
    monkeypatch.setattr(gw_mod.time, "monotonic", lambda: now[0])
    gw._refresh_check_not_before.clear()

    gw.runtime_snapshot()                      # one recovery attempt
    wait = gw._refresh_check_not_before["a"] - now[0]

    # Ten minutes, not one. At 60s this was ~1440 calls a day to a rate-limited
    # endpoint; the whole point is that a stuck account backs off.
    assert wait >= Gateway._REAUTH_RECOVERY_COOLDOWN_SECONDS
    assert 24 * 3600 / wait <= 150, f"{24 * 3600 / wait:.0f} attempts a day is still hammering"


def test_a_preventive_refresh_stays_responsive(pool_env, monkeypatch):
    """The long interval is for recovery only. A healthy token that is genuinely
    near expiry must still be refreshed promptly."""
    import claude_unlimited.gateway as gw_mod

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True, account_uuid="u")]))
    now = [1000.0]
    monkeypatch.setattr(gw_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(gw_mod.oauth_login, "refresh_access_token",
                        lambda token: (_ for _ in ()).throw(
                            gw_mod.oauth_login.OAuthLoginError("nope", status_code=500)))
    gw = Gateway(transport=lambda req: fake_response(200))
    try:
        gw._try_refresh("a", "r")
    except gw_mod.oauth_login.OAuthLoginError:
        pass
    assert gw._refresh_check_not_before["a"] - now[0] == Gateway._REFRESH_CHECK_COOLDOWN_SECONDS


def test_the_gateway_lock_is_free_while_a_credential_refresh_runs(pool_env, monkeypatch):
    """The refresh reads the keychain (a subprocess on macOS) and calls the
    provider's token endpoint. Holding the gateway lock across that made every
    Dashboard and widget poll queue behind it — 20-45s on a loaded machine,
    with the widget falling back to "loading" each time."""
    import claude_unlimited.oauth_credential as oauth_credential
    import claude_unlimited.oauth_login as oauth_login
    import claude_unlimited.profiles as profile_repo

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True)]))

    class SettableFakeSecretStore(FakeSecretStore):
        def set_token(self, profile_id, token):
            self.tokens[profile_id] = token

    expiring = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token="tok-old", refresh_token="ref-a", expires_at=1))
    store = SettableFakeSecretStore({"a": expiring})
    monkeypatch.setattr(gateway_module, "secret_store", store)
    monkeypatch.setattr(profile_repo, "secret_store", store)

    gw = Gateway(transport=lambda req: fake_response(200))
    lock_free_during_refresh = []
    keychain_lock_free = []

    def watching_get_token(profile_id, _real=store.get_token):
        keychain_lock_free.append(gw._lock.acquire(blocking=False))
        if keychain_lock_free[-1]:
            gw._lock.release()
        return _real(profile_id)

    monkeypatch.setattr(store, "get_token", watching_get_token)

    def fake_refresh(refresh_token, timeout=30.0):
        # Whoever holds the lock here blocks every other caller for as long
        # as this network call takes.
        lock_free_during_refresh.append(gw._lock.acquire(blocking=False))
        if lock_free_during_refresh[-1]:
            gw._lock.release()
        return oauth_login.LoginTokens(access_token="tok-new", refresh_token="ref-a",
                                        expires_at=9_999_999_999_999)

    monkeypatch.setattr(gateway_module.oauth_login, "refresh_access_token", fake_refresh)

    gw.runtime_snapshot()            # schedules the check on a background thread
    gw.wait_for_credential_checks()  # and here it finishes, off this thread
    assert lock_free_during_refresh == [True], "the token refresh ran while holding the gateway lock"
    assert all(keychain_lock_free), "the keychain was read while holding the gateway lock"


def test_a_test_can_never_write_the_users_real_config(monkeypatch):
    """The backstop for what actually happened: a credential-check thread
    outlived its test, monkeypatch restored the real CONFIG_FILE, and the
    thread wrote its test pool over four live Profiles."""
    import claude_unlimited.config as config
    from pathlib import Path

    monkeypatch.setattr(config, "CONFIG_FILE", Path.home() / ".claude-unlimited" / "config.json")
    with pytest.raises(RuntimeError, match="refusing to write the real config"):
        config.save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth")]))


# ---- "everything is out of capacity" is said once, and says what it means --

def _exhausted_pool_gateway(monkeypatch, percent=99.0):
    """One enabled Profile, at its limit, with a known reset time."""
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True,
                                     switch_threshold=98.0)]))
    resets = datetime.now(timezone.utc) + timedelta(minutes=30)

    def transport(req):
        # The shape Anthropic actually sends when a window is spent: the
        # explicit "rejected" status, not just a high utilization.
        return fake_response(429, {"anthropic-ratelimit-unified-5h-status": "rejected",
                                   "anthropic-ratelimit-unified-5h-utilization": str(percent / 100),
                                   "anthropic-ratelimit-unified-5h-reset": str(int(resets.timestamp()))})

    gw = Gateway(transport=transport)
    gw.handle("POST", "/v1/messages", {}, b"{}")  # the request that uses it up
    return gw, resets


def test_exhaustion_is_announced_once_however_many_requests_are_rejected(monkeypatch, pool_env):
    recorded = []
    monkeypatch.setattr("claude_unlimited.gateway.activity.record",
                        lambda category, text, meta=None: recorded.append(text))
    notified = []
    monkeypatch.setattr("claude_unlimited.gateway.notifications.notify_if_enabled",
                        lambda kind, title, body, settings: notified.append(body))
    gw, _ = _exhausted_pool_gateway(monkeypatch)

    for _ in range(25):
        result = gw.handle("POST", "/v1/messages", {}, b"{}")
        assert result.status == 503

    assert len([t for t in recorded if "out of capacity" in t]) == 1, recorded
    assert len(notified) == 1


def test_an_exhausted_pool_says_so_specifically_and_when_it_comes_back(pool_env):
    gw, resets = _exhausted_pool_gateway(None)
    result = gw.handle("POST", "/v1/messages", {}, b"{}")

    assert result.status == 503
    assert result.error == "all_profiles_exhausted"
    assert "all profiles are out of capacity" in result.error_detail.lower()
    assert f"{resets.astimezone():%H:%M}" in result.error_detail
    # Retry-After, so a client that honours it waits for real capacity.
    assert 0 < int(result.headers["retry-after"]) <= 30 * 60


def test_a_pool_that_is_merely_unreachable_is_not_reported_as_exhausted(pool_env):
    """A cooldown from a refused connection is not a quota problem, and must
    not tell the user they are out of capacity."""
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="api", automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(ConnectionRefusedError("refused")))
    result = gw.handle("POST", "/v1/messages", {}, b"{}")
    assert result.error == "upstream_unreachable" and "out of capacity" not in result.error_detail


def test_capacity_coming_back_is_recorded_and_re_arms_the_announcement(monkeypatch, pool_env):
    recorded = []
    monkeypatch.setattr("claude_unlimited.gateway.activity.record",
                        lambda category, text, meta=None: recorded.append(text))
    monkeypatch.setattr("claude_unlimited.gateway.notifications.notify_if_enabled",
                        lambda kind, title, body, settings: None)
    gw, _ = _exhausted_pool_gateway(monkeypatch)   # announces
    gw.handle("POST", "/v1/messages", {}, b"{}")   # stays quiet

    # The window reopens and a request succeeds: the runtime's reset time is
    # in the past by then, so the Profile recovers on the next request.
    gw._transport = lambda req: fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1"})
    for rt in gw._runtime.values():
        rt.resets_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        rt.cooldown_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert gw.handle("POST", "/v1/messages", {}, b"{}").status == 200
    assert any("Capacity is back" in t for t in recorded), recorded

    # Out again: the next outage is announced afresh, not swallowed.
    recorded.clear()
    gw._transport = lambda req: fake_response(429, {"anthropic-ratelimit-unified-5h-status": "rejected",
                                                    "anthropic-ratelimit-unified-5h-utilization": "0.99"})
    gw.handle("POST", "/v1/messages", {}, b"{}")
    gw.handle("POST", "/v1/messages", {}, b"{}")
    assert len([t for t in recorded if "out of capacity" in t]) == 1, recorded


# ---- a request must never carry an empty text block upstream ---------------

def test_an_empty_text_block_in_the_history_is_dropped_before_forwarding(pool_env):
    """Anthropic rejects the whole request with "400 messages: text content
    blocks must be non-empty". A client re-sends its entire conversation every
    turn, so one empty block recorded in a session breaks every later request
    in it — including on accounts that never produced it."""
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    sent = []

    def transport(req):
        sent.append(json.loads(req.body))
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1"})

    body = json.dumps({
        "model": "claude-sonnet-5",
        "system": [{"type": "text", "text": "be helpful"}, {"type": "text", "text": ""}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            # What the Codex bridge used to write: a reply that went straight
            # to a tool call, recorded as an empty text block.
            {"role": "assistant", "content": [{"type": "text", "text": ""}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "  "},
                {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}},
            ]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]},
        ],
    }).encode()

    result = Gateway(transport=transport).handle("POST", "/v1/messages", {}, body)
    assert result.status == 200

    forwarded = sent[0]
    assert forwarded["system"] == [{"type": "text", "text": "be helpful"}]
    # The message that was nothing but an empty block is gone; the one that
    # also carried a tool_use keeps it, so the tool_result still has its pair.
    assert [m["role"] for m in forwarded["messages"]] == ["user", "assistant", "user"]
    assert [b["type"] for b in forwarded["messages"][1]["content"]] == ["tool_use"]
    assert forwarded["messages"][2]["content"][0]["tool_use_id"] == "toolu_1"


def test_a_request_with_no_empty_blocks_is_forwarded_byte_for_byte(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", automatic=True, enabled=True)]))
    sent = []

    def transport(req):
        sent.append(req.body)
        return fake_response(200, {"anthropic-ratelimit-unified-5h-utilization": "0.1"})

    body = json.dumps({"model": "claude-sonnet-5",
                       "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}).encode()
    Gateway(transport=transport).handle("POST", "/v1/messages", {}, body)
    assert sent[0] == body


# ---------------------------------------------------------------------------
# Issue #4 — returning to the highest-priority account after a failover.
# ---------------------------------------------------------------------------

_OK_HEADERS = {"anthropic-ratelimit-unified-5h-utilization": "0.4",
               "anthropic-ratelimit-unified-5h-reset": "1787191800"}


def _two_profiles(**settings_kwargs):
    from claude_unlimited.config import Settings
    return Pool(profiles=[
        Profile(id="a", name="A", kind="oauth", priority=1, automatic=True, enabled=True),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True),
    ], settings=Settings(**settings_kwargs))


def _drain(result):
    """A Profile stays marked in-flight until its response body is read to the
    end, and an in-flight request means the pool is NOT idle. A test that
    leaves the body unread is a pool that never goes idle."""
    list(result.body_chunks or ())
    return result


def _fail_over_to_b(gw, calls):
    """Drive the pool onto the fallback, then let A recover."""
    result = _drain(gw.handle("POST", "/v1/messages", {}, b"{}"))
    assert result.profile_id == "b", "the failover itself did not happen"
    # A's quota window has reset; it is eligible again.
    gw._runtime["a"].state = gateway_module.ProfileState.ELIGIBLE
    gw._runtime["a"].resets_at = None


def _transport_failing_a_once():
    calls = []

    def transport(req):
        calls.append(req.headers.get("Authorization"))
        if calls[-1] == "Bearer tok-a" and len(calls) == 1:
            return fake_response(429, {"anthropic-ratelimit-unified-5h-status": "rejected"})
        return fake_response(200, _OK_HEADERS)

    return transport, calls


def test_the_pool_stays_on_the_fallback_by_default(pool_env):
    """The sticky behaviour issue #4 reports is deliberate — it keeps the
    prompt cache warm — so it must be what happens with the setting off."""
    save_pool(_two_profiles())
    transport, calls = _transport_failing_a_once()
    gw = Gateway(transport=transport)
    _fail_over_to_b(gw, calls)

    assert _drain(gw.handle("POST", "/v1/messages", {}, b"{}")).profile_id == "b"


def test_an_idle_pool_returns_to_the_preferred_account_when_asked(pool_env):
    save_pool(_two_profiles(return_to_preferred=True))
    transport, calls = _transport_failing_a_once()
    gw = Gateway(transport=transport)
    _fail_over_to_b(gw, calls)

    # Nothing has been served for longer than the idle gate.
    for pid in list(gw._last_active):
        gw._last_active[pid] -= gw._RETURN_TO_PREFERRED_IDLE_SECONDS + 1
    assert _drain(gw.handle("POST", "/v1/messages", {}, b"{}")).profile_id == "a"


def test_a_busy_pool_is_never_moved_mid_session(pool_env):
    """The whole risk in this feature is yanking a live session off its
    account. The idle gate is what prevents it."""
    save_pool(_two_profiles(return_to_preferred=True))
    transport, calls = _transport_failing_a_once()
    gw = Gateway(transport=transport)
    _fail_over_to_b(gw, calls)

    # The last request was seconds ago, not ten minutes.
    assert gw.handle("POST", "/v1/messages", {}, b"{}").profile_id == "b"


def test_take_over_outranks_the_return(pool_env):
    """A standing manual override is an explicit choice made now; the setting
    is a preference made once."""
    save_pool(_two_profiles(return_to_preferred=True))
    transport, calls = _transport_failing_a_once()
    gw = Gateway(transport=transport)
    _fail_over_to_b(gw, calls)
    gw._manual_profile_id = "b"
    for pid in list(gw._last_active):
        gw._last_active[pid] -= gw._RETURN_TO_PREFERRED_IDLE_SECONDS + 1

    assert gw.handle("POST", "/v1/messages", {}, b"{}").profile_id == "b"


def test_the_return_never_moves_down_the_priority_order(pool_env):
    """It only ever goes UP. With the preferred account still spent, an idle
    pool must stay exactly where it is rather than churn."""
    save_pool(_two_profiles(return_to_preferred=True))
    transport, calls = _transport_failing_a_once()
    gw = Gateway(transport=transport)
    result = _drain(gw.handle("POST", "/v1/messages", {}, b"{}"))
    assert result.profile_id == "b"
    # A is left EXHAUSTED this time — no recovery.
    for pid in list(gw._last_active):
        gw._last_active[pid] -= gw._RETURN_TO_PREFERRED_IDLE_SECONDS + 1

    assert gw.handle("POST", "/v1/messages", {}, b"{}").profile_id == "b"


# ---------------------------------------------------------------------------
# Rejection-triggered usage re-read.
#
# Polling gives up to ~10 minutes of staleness, during which requests for a
# spent model keep landing on the account that cannot serve them. A 429 the
# ACCOUNT-level windows cannot explain is the event that says "the data is
# already wrong", so the usage endpoint is worth re-reading now.
# ---------------------------------------------------------------------------

def _rate_limited_transport():
    def transport(req):
        # 429 with no retry-after and no "rejected" status: a ShortRateLimit,
        # not a quota exhaustion.
        return fake_response(429, {})
    return transport


def test_a_429_the_account_windows_cannot_explain_asks_for_a_usage_reread(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True)]))
    gw = Gateway(transport=_rate_limited_transport())
    gw.runtime_snapshot()
    with gw._lock:
        # Comfortably below the switch threshold: nothing we already know
        # explains a refusal.
        gw._runtime["a"].last_usage_percent = 12.0
        gw._runtime["a"].last_usage_percent_7d = 20.0

    _drain(gw.handle("POST", "/v1/messages", {}, b"{}"))
    assert gw.take_usage_recheck_requests() == {"a"}


def test_a_429_on_an_account_near_its_threshold_asks_for_nothing(pool_env):
    """The numbers we already hold explain this one, so a re-read would tell
    us nothing — and an account being rate-limited is the last one to send
    extra requests to."""
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True)]))
    gw = Gateway(transport=_rate_limited_transport())
    gw.runtime_snapshot()
    with gw._lock:
        gw._runtime["a"].last_usage_percent = 97.0   # inside the approaching band
        gw._runtime["a"].last_usage_percent_7d = 10.0

    _drain(gw.handle("POST", "/v1/messages", {}, b"{}"))
    assert gw.take_usage_recheck_requests() == set()


def test_a_successful_request_asks_for_nothing(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True)]))
    gw = Gateway(transport=lambda req: fake_response(200, _OK_HEADERS))
    _drain(gw.handle("POST", "/v1/messages", {}, b"{}"))
    assert gw.take_usage_recheck_requests() == set()


def test_at_most_one_reread_per_profile_per_interval(pool_env):
    """The point is to replace a scheduled read, not to add a burst of them."""
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True)]))
    gw = Gateway(transport=_rate_limited_transport())
    gw.runtime_snapshot()
    with gw._lock:
        gw._runtime["a"].last_usage_percent = 5.0

    assert gw._request_usage_recheck("a") is True
    assert gw._request_usage_recheck("a") is False     # immediately after
    assert gw.take_usage_recheck_requests() == {"a"}
    # Draining does NOT reset the clock: a honoured request still counts.
    assert gw._request_usage_recheck("a") is False
    assert gw.take_usage_recheck_requests() == set()


def test_the_interval_eventually_allows_another_reread(pool_env, monkeypatch):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True)]))
    gw = Gateway(transport=_rate_limited_transport())
    assert gw._request_usage_recheck("a") is True

    base = real_time.monotonic()
    monkeypatch.setattr(gateway_module.time, "monotonic",
                        lambda: base + gw._USAGE_RECHECK_MIN_INTERVAL + 1)
    assert gw._request_usage_recheck("a") is True


def test_draining_is_one_shot(pool_env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True)]))
    gw = Gateway(transport=_rate_limited_transport())
    gw._request_usage_recheck("a")
    assert gw.take_usage_recheck_requests() == {"a"}
    assert gw.take_usage_recheck_requests() == set()


def test_a_rejected_model_is_only_looked_up_once(pool_env):
    """A single-model endpoint (a local model server, a one-deployment
    gateway) answers 404 for a Claude model name. The first request learns it
    and retries; every later one sends the default model straight away instead
    of paying the same 404 + retry forever."""
    save_pool(Pool(profiles=[Profile(id="a", name="Local", kind="api", priority=1, automatic=True,
                                     enabled=True, base_url="http://127.0.0.1:5566",
                                     default_model="local-model-1")]))
    sent = []

    def transport(req):
        sent.append(json.loads(req.body)["model"])
        if sent[-1] != "local-model-1":
            return fake_response(404, body=b'{"error":{"message":"Model not found"}}')
        return fake_response(200)

    gw = Gateway(transport=transport)
    body = json.dumps({"model": "claude-haiku-4-5", "max_tokens": 1,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()

    first = gw.handle("POST", "/v1/messages", {}, body)
    assert first.status == 200
    assert sent == ["claude-haiku-4-5", "local-model-1"]   # asked, refused, retried

    second = gw.handle("POST", "/v1/messages", {}, body)
    assert second.status == 200
    assert sent[2:] == ["local-model-1"]                    # no wasted round trip


@pytest.mark.parametrize("status", [403, 404])
def test_a_server_that_cannot_count_tokens_keeps_the_model_that_was_asked_for(pool_env, status):
    """It refuses /count_tokens for every model. That says nothing about the
    model, and every later turn was answered by the default model instead."""
    save_pool(Pool(profiles=[Profile(id="a", name="Gateway", kind="api", priority=1, automatic=True,
                                     enabled=True, base_url="https://gw.example",
                                     default_model="small-model")]))
    turns = []

    def transport(req):
        if req.url.endswith("/count_tokens"):
            return fake_response(status, body=b'{"error":"not found"}')
        turns.append(json.loads(req.body)["model"])
        return fake_response(200)

    gw = Gateway(transport=transport)
    body = json.dumps({"model": "big-model", "max_tokens": 1,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()
    assert gw.handle("POST", "/v1/messages/count_tokens", {}, body).status == status
    assert gw.handle("POST", "/v1/messages", {}, body).status == 200
    assert turns == ["big-model"]


def test_a_multi_model_endpoint_is_not_second_guessed(pool_env):
    """Only a model this endpoint actually refused is rewritten. A gateway
    that serves several models keeps getting exactly what was asked for."""
    save_pool(Pool(profiles=[Profile(id="a", name="Gateway", kind="api", priority=1, automatic=True,
                                     enabled=True, base_url="https://gw.example",
                                     default_model="fallback-model")]))
    sent = []

    def transport(req):
        sent.append(json.loads(req.body)["model"])
        return fake_response(200)

    gw = Gateway(transport=transport)
    for model in ("claude-opus-5", "claude-sonnet-5"):
        body = json.dumps({"model": model, "max_tokens": 1,
                           "messages": [{"role": "user", "content": "hi"}]}).encode()
        assert gw.handle("POST", "/v1/messages", {}, body).status == 200
    assert sent == ["claude-opus-5", "claude-sonnet-5"]


# ---- force_model: "always this model, exactly" ------------------------------

def _api_pool(**fields):
    save_pool(Pool(profiles=[Profile(id="a", name="Local", kind="api", priority=1, automatic=True,
                                     enabled=True, base_url="http://127.0.0.1:5566", **fields)]))


def _msg(model="claude-sonnet-5"):
    return json.dumps({"model": model, "max_tokens": 1,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()


def test_force_model_is_sent_whatever_the_client_asked_for(pool_env):
    _api_pool(force_model="qwen3-coder", default_model="qwen-fallback")
    sent = []
    gw = Gateway(transport=lambda req: (sent.append(json.loads(req.body)["model"]), fake_response(200))[1])
    for asked in ("claude-sonnet-5", "claude-haiku-4-5", "claude-opus-5-5"):
        assert gw.handle("POST", "/v1/messages", {}, _msg(asked)).status == 200
    assert sent == ["qwen3-coder"] * 3   # never the default, never the Claude name


def test_the_default_model_is_only_the_fallback_for_a_refused_forced_model(pool_env):
    _api_pool(force_model="qwen3-coder", default_model="qwen-fallback")
    sent = []

    def transport(req):
        sent.append(json.loads(req.body)["model"])
        if sent[-1] == "qwen3-coder":
            return fake_response(404, body=b'{"error":{"message":"Model qwen3-coder not found"}}')
        return fake_response(200)

    gw = Gateway(transport=transport)
    assert gw.handle("POST", "/v1/messages", {}, _msg()).status == 200
    assert sent == ["qwen3-coder", "qwen-fallback"]
    assert gw.handle("POST", "/v1/messages", {}, _msg()).status == 200
    assert sent[2:] == ["qwen-fallback"]   # the refusal is remembered: no repeat 404


def test_prompt_too_long_is_not_mistaken_for_a_refused_model(pool_env):
    # A real failure: a 64K local model answered 400 "Prompt too long".
    # That used to trigger the default-model retry and remember the model as
    # refused, which with a forced model would abandon it for good.
    _api_pool(force_model="qwen3-coder", default_model="qwen-fallback")
    sent = []
    too_long = b'{"error":{"message":"Prompt too long: 100812 tokens exceeds max context window of 65536 tokens"}}'

    def transport(req):
        sent.append(json.loads(req.body)["model"])
        return fake_response(400, body=too_long)

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, _msg())
    assert result.status == 400
    assert sent == ["qwen3-coder"]                           # no pointless retry
    assert b"".join(result.body_chunks) == too_long          # the real error reaches the client intact
    assert gw.handle("POST", "/v1/messages", {}, _msg()).status == 400
    assert sent == ["qwen3-coder", "qwen3-coder"]            # still the forced model, not "learned" away


def test_a_400_that_names_the_model_still_falls_back(pool_env):
    _api_pool(default_model="qwen-fallback")
    sent = []

    def transport(req):
        sent.append(json.loads(req.body)["model"])
        if sent[-1] != "qwen-fallback":
            return fake_response(400, body=b'{"error":{"message":"invalid model: claude-sonnet-5"}}')
        return fake_response(200)

    gw = Gateway(transport=transport)
    assert gw.handle("POST", "/v1/messages", {}, _msg()).status == 200
    assert sent == ["claude-sonnet-5", "qwen-fallback"]


def test_a_400_that_only_mentions_the_word_model_is_not_a_refusal(pool_env):
    # "max_tokens is too large for this model" is a malformed request; taking
    # it for a refusal would move every later request off a working model.
    _api_pool(force_model="qwen3-coder", default_model="qwen-fallback")
    sent = []
    bad = b'{"error":{"message":"max_tokens: 99999 > 8192, the maximum allowed for this model"}}'

    def transport(req):
        sent.append(json.loads(req.body)["model"])
        return fake_response(400, body=bad)

    gw = Gateway(transport=transport)
    assert gw.handle("POST", "/v1/messages", {}, _msg()).status == 400
    assert gw.handle("POST", "/v1/messages", {}, _msg()).status == 400
    assert sent == ["qwen3-coder", "qwen3-coder"]


# ---- Claude Code's per-request billing header ------------------------------

_BILLING = "x-anthropic-billing-header: cc_version=2.1.0.abc; cc_entrypoint=cli; cch=5f3a1;"


def _profile(kind="api", base_url=None):
    return Profile(id="p", name="P", kind=kind, priority=1, automatic=True, enabled=True, base_url=base_url)


def _billing_body(system=None):
    if system is None:
        system = [{"type": "text", "text": _BILLING},
                  {"type": "text", "text": "You are Claude Code."}]
    return json.dumps({"model": "m", "system": system,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()


def test_billing_header_is_stripped_for_an_openrouter_api_profile():
    out = gateway_module._strip_billing_header_body(_profile(base_url="https://openrouter.ai/api"), _billing_body())
    assert json.loads(out)["system"] == [{"type": "text", "text": "You are Claude Code."}]
    assert _BILLING.encode() not in out


@pytest.mark.parametrize("profile", [
    _profile(base_url="https://api.anthropic.com"),
    _profile(base_url="https://anthropic.com"),
    _profile(kind="oauth"),
    _profile(kind="oauth", base_url="https://openrouter.ai/api"),
    _profile(base_url=None),
    _profile(base_url=""),
])
def test_billing_header_is_left_alone_for_anthropic_oauth_and_default_profiles(profile):
    assert gateway_module._strip_billing_header_body(profile, _billing_body()) is None


def test_billing_header_in_a_string_system_prompt_is_stripped():
    profile = _profile(base_url="http://127.0.0.1:5566")
    out = gateway_module._strip_billing_header_body(profile, _billing_body(_BILLING + "\nYou are Claude Code."))
    assert json.loads(out)["system"] == "You are Claude Code."
    # A string that is only the header leaves no system prompt at all.
    assert "system" not in json.loads(gateway_module._strip_billing_header_body(profile, _billing_body(_BILLING)))


def test_a_body_without_the_billing_header_returns_none():
    profile = _profile(base_url="https://openrouter.ai/api")
    assert gateway_module._strip_billing_header_body(profile, _billing_body("You are Claude Code.")) is None
    assert gateway_module._strip_billing_header_body(profile, _billing_body([{"type": "text", "text": "hi"}])) is None
    assert gateway_module._strip_billing_header_body(profile, b"not json " + _BILLING.encode()) is None
    # The prefix mentioned outside the system prompt is user content, not the header.
    mentioned = json.dumps({"model": "m", "messages": [{"role": "user", "content": _BILLING}]}).encode()
    assert gateway_module._strip_billing_header_body(profile, mentioned) is None


def test_gateway_sends_the_stripped_body_to_a_non_anthropic_api_profile(pool_env):
    _api_pool()
    sent = []
    gw = Gateway(transport=lambda req: (sent.append(json.loads(req.body)), fake_response(200))[1])
    assert gw.handle("POST", "/v1/messages", {}, _billing_body()).status == 200
    assert sent[0]["system"] == [{"type": "text", "text": "You are Claude Code."}]


def test_the_ids_left_out_for_another_provider_still_reach_the_subscription_that_takes_over(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="A", kind="api", priority=1, automatic=True, enabled=True, base_url="http://127.0.0.1:5566"),
        Profile(id="b", name="B", kind="oauth", priority=2, automatic=True, enabled=True, account_uuid="acct-b")]))
    sent = []

    def transport(req):
        sent.append(json.loads(json.loads(req.body)["metadata"]["user_id"]))
        if "127.0.0.1" in req.url:
            raise ConnectionRefusedError("refused")
        return fake_response(200)

    user_id = json.dumps({"device_id": "dev", "account_uuid": "mine", "session_id": "ses"})
    body = json.dumps({"model": "m", "metadata": {"user_id": user_id}, "messages": [{"role": "user", "content": "hi"}]}).encode()
    assert Gateway(transport=transport).handle("POST", "/v1/messages", {}, body).status == 200
    assert sent[0] == {"session_id": "ses"}
    assert sent[-1] == {"device_id": "dev", "account_uuid": "acct-b", "session_id": "ses"}


def test_a_large_error_body_is_forwarded_whole_past_the_peek_cap():
    head = b"x" * gateway_module._MAX_ERROR_BODY_PEEK
    tail = b"tail"

    def chunks():
        yield head
        yield tail

    resp = UpstreamResponse(status=400, headers={}, body_chunks=chunks(), connection=None)
    peeked, forwarded = gateway_module._peek_error_body(resp)
    assert peeked == head
    assert b"".join(forwarded.body_chunks) == head + tail


def test_a_connection_dropped_while_reading_the_error_body_rotates_like_a_network_error(pool_env):
    save_pool(Pool(profiles=[
        Profile(id="a", name="Local", kind="api", priority=1, automatic=True, enabled=True,
                base_url="http://127.0.0.1:5566", default_model="qwen-fallback"),
        Profile(id="b", name="B", kind="api", priority=2, automatic=True, enabled=True,
                base_url="https://gw.example"),
    ]))

    class Closable:
        closed = False

        def close(self):
            Closable.closed = True

    def broken():
        raise ConnectionResetError("reset mid-body")
        yield b""  # pragma: no cover

    def transport(req):
        if req.url.startswith("http://127.0.0.1"):
            return UpstreamResponse(status=404, headers={}, body_chunks=broken(), connection=Closable())
        return fake_response(200)

    gw = Gateway(transport=transport)
    result = gw.handle("POST", "/v1/messages", {}, _msg())
    assert result.status == 200 and result.profile_id == "b"
    assert Closable.closed
    assert gw.handle("POST", "/v1/messages", {}, _msg(), forced_profile_id="a").error == "upstream_unreachable"


def test_is_model_refusal_wording():
    refusal = gateway_module._is_model_refusal
    assert refusal(404, b"")
    assert refusal(403, b'{"error":{"message":"not allowed"}}')
    assert refusal(400, b'{"error":{"message":"model claude-x does not exist"}}')
    assert not refusal(400, b'{"error":{"message":"model: field required"}}')
    assert not refusal(404, b'{"error":{"message":"prompt is too long"}}')


def _idle_oauth_profile_whose_refresh_fails(monkeypatch, status_code):
    """An ELIGIBLE (not AUTH_INVALID) oauth Profile whose token is past expiry,
    nobody routing requests to it, and every refresh failing with `status_code`
    — the exact shape of issue #10."""
    import claude_unlimited.gateway as gw_mod

    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", priority=1,
                                      automatic=True, enabled=True, account_uuid="u")]))
    stored = gw_mod.oauth_credential.encode(gw_mod.oauth_credential.StoredOAuthCredential(
        access_token="tok", refresh_token="r", expires_at=1))
    monkeypatch.setattr(gw_mod, "secret_store", FakeSecretStore({"a": stored}))
    calls, logged, notified = [], [], []

    def failing(_token):
        calls.append(1)
        raise gw_mod.oauth_login.OAuthLoginError("refused", status_code=status_code)

    monkeypatch.setattr(gw_mod.oauth_login, "refresh_access_token", failing)
    monkeypatch.setattr("claude_unlimited.gateway.activity.record",
                        lambda category, text, meta=None: logged.append((text, meta)))
    monkeypatch.setattr("claude_unlimited.gateway.notifications.notify_if_enabled",
                        lambda *a, **k: notified.append(a))
    now = [1000.0]
    monkeypatch.setattr(gw_mod.time, "monotonic", lambda: now[0])
    gw = Gateway(transport=lambda req: fake_response(200))
    return gw, now, calls, logged, notified


def _run_sync_ticks_for(gw, now, seconds, step=1.0):
    end = now[0] + seconds
    while now[0] < end:
        gw.runtime_snapshot()
        gw.wait_for_credential_checks()
        now[0] += step * 60


@pytest.mark.parametrize("status_code", [400, 500, None])
def test_a_failing_refresh_on_an_idle_account_does_not_retry_every_minute(pool_env, monkeypatch, status_code):
    """Issue #10: every non-429 failure re-armed only the 60s cooldown, so an
    idle account whose refresh kept failing asked the token endpoint about
    1,440 times a day, for days, and logged nothing."""
    gw, now, calls, logged, _ = _idle_oauth_profile_whose_refresh_fails(monkeypatch, status_code)

    _run_sync_ticks_for(gw, now, 24 * 3600)

    # Never faked broken by a transient failure; a refused grant on a token
    # already past expiry is genuinely broken (see test_refresh_rejection_reauth).
    expected = ProfileState.AUTH_INVALID if status_code == 400 else ProfileState.ELIGIBLE
    assert gw.runtime_snapshot()["a"].state == expected
    assert len(calls) <= 60, f"{len(calls)} refresh attempts in a day is still hammering"
    logged = [entry for entry in logged if "needs re-authentication" not in entry[0]]
    assert logged and all("token refresh failed" in text for text, _ in logged)
    assert len(logged) < len(calls) or len(calls) <= 2, "one stuck account must not flood Activity"


def test_a_rejected_refresh_tells_the_person_once(pool_env, monkeypatch):
    """invalid_grant means the access token will die at expiry: say so
    before it does — once, not on every retry."""
    gw, now, calls, logged, notified = _idle_oauth_profile_whose_refresh_fails(monkeypatch, 400)

    _run_sync_ticks_for(gw, now, 6 * 3600)

    assert len(calls) >= 2
    assert len(notified) == 1
    assert "HTTP 400" in logged[0][1] and "next attempt in" in logged[0][1]


def test_a_transient_refresh_failure_does_not_notify(pool_env, monkeypatch):
    gw, now, calls, logged, notified = _idle_oauth_profile_whose_refresh_fails(monkeypatch, 503)

    _run_sync_ticks_for(gw, now, 3600)

    assert calls and logged and not notified


def test_a_successful_refresh_resets_the_failure_backoff(pool_env, monkeypatch):
    import claude_unlimited.gateway as gw_mod
    gw, now, calls, _, _ = _idle_oauth_profile_whose_refresh_fails(monkeypatch, 500)
    for _ in range(4):
        try:
            gw._try_refresh("a", "r")
        except gw_mod.oauth_login.OAuthLoginError:
            pass
        now[0] = gw._refresh_check_not_before["a"] + 1
    assert gw._refresh_failure_streak["a"] == 4
    monkeypatch.setattr(gw_mod.oauth_login, "refresh_access_token",
                        lambda _t: gw_mod.oauth_login.LoginTokens("new", "r2", None))
    assert gw._try_refresh("a", "r") is not None
    assert "a" not in gw._refresh_failure_streak
