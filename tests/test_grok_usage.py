"""Grok quota: the billing read, the real-response error classes, and what the
pool does about a spent account. Offline: the usage endpoint is the injected
`_urlopen` seam and the bridge is faked."""
import json
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

import claude_unlimited.gateway as gateway_module
import claude_unlimited.openai_observation as openai_observation
import claude_unlimited.usage_probe as usage_probe
from claude_unlimited import grok_observation, observation, router
from claude_unlimited.config import Pool, Profile, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.openai_bridge import OpenAIBridgeResult
from claude_unlimited.observation import QuotaExhausted, ShortRateLimit

# Far-future dates, so a real clock can never reach the period end mid-test.
NOW = datetime(2098, 12, 3, 12, 0, tzinfo=timezone.utc)
END = "2098-12-07T00:00:00Z"
END_DT = datetime(2098, 12, 7, tzinfo=timezone.utc)
PERIOD = {"type": "USAGE_PERIOD_TYPE_WEEKLY", "start": "2098-11-30T00:00:00Z", "end": END}
# What the billing log showed, nothing more: no usage figures at all.
KNOWN_SHAPE = {"subscriptionTier": "SuperGrok Lite", "currentPeriod": PERIOD, "prepaidBalance": "0",
               "isUnifiedBillingUser": True}


def _snapshot(body):
    return openai_observation.classify(200, grok_observation.usage_headers(body), NOW)


# ---- billing parsing ----------------------------------------------------------------

def test_without_usage_figures_there_is_a_plan_and_no_percent():
    billing = grok_observation.parse_billing(KNOWN_SHAPE)
    assert (billing.plan, billing.percent, billing.resets_at, billing.window_minutes) == (
        "SuperGrok Lite", None, END_DT, 7 * 24 * 60)
    assert grok_observation.usage_headers(KNOWN_SHAPE) == {"x-codex-plan-type": "SuperGrok Lite"}
    assert isinstance(_snapshot(KNOWN_SHAPE), observation.Unknown)     # nothing to say about usage; nothing invented


@pytest.mark.parametrize("extra,percent", [
    ({"config": {"creditUsagePercent": 42.5}}, 42.5),          # the shape a real login reported
    ({"config": {"creditUsagePercent": 240}}, 100.0),          # clamped
    ({"config": {"creditUsagePercent": "30"}}, 30.0),          # a numeric string still reads
    ({"config": {"creditUsagePercent": "lots"}}, None),
    ({"config": {"creditUsagePercent": float("nan")}}, None),
    ({"config": {"creditUsagePercent": None}}, None),
])
def test_the_percent_comes_from_the_one_observed_field(extra, percent):
    assert grok_observation.parse_billing({**KNOWN_SHAPE, **extra}).percent == percent


@pytest.mark.parametrize("extra", [
    {"usedPercent": 42.5},
    {"credits": {"used": "30", "limit": "120"}},
    {"usage": {"creditsUsed": 10, "creditsLimit": 40}},
    {"currentPeriod": {**PERIOD, "used": 3, "limit": 4}},
    {"credits": {"limit": {"val": "200"}, "remaining": {"val": "50"}}},
    {"credits": {"used": 20, "remaining": 80}},
    # The one that would park a healthy account: a single product's figures
    # inside productUsage are not the account's allowance.
    {"config": {"creditUsagePercent": 0, "productUsage": {"used": 100, "limit": 100}}},
])
def test_guessed_used_and_limit_pairs_never_become_a_percent(extra):
    percent = grok_observation.parse_billing({**KNOWN_SHAPE, **extra}).percent
    if "config" in extra and extra["config"].get("creditUsagePercent") is not None:
        assert percent == 0.0          # the observed field still wins
    else:
        assert percent is None


@pytest.mark.parametrize("body", [
    {"subscriptionTier": "t", "currentPeriod": {}, "seats": {"used": 3, "limit": 5}},
    {"subscriptionTier": "t", "team": {"members": {"used": 3, "limit": 5}}},
])
def test_figures_outside_credit_fields_never_become_a_percent(body):
    billing = grok_observation.parse_billing(body)
    assert (billing.plan, billing.percent) == ("t", None)


def test_a_derived_percent_lands_as_a_weekly_snapshot_reset_at_the_period_end():
    snap = _snapshot({**KNOWN_SHAPE, "config": {"creditUsagePercent": 25}})
    assert isinstance(snap, observation.UsageSnapshot)
    assert (snap.percent, snap.window_label, snap.resets_at, snap.percent_7d) == (25.0, "weekly", END_DT, None)


def test_a_zero_percent_reading_is_still_a_reading():
    assert _snapshot({**KNOWN_SHAPE, "config": {"creditUsagePercent": 0}}).percent == 0.0


@pytest.mark.parametrize("body", [None, [], "x", 7, {}, {"currentPeriod": "soon"}, {"subscriptionTier": ["x"]},
                                  {"currentPeriod": {"end": "not a date", "start": 12}}])
def test_malformed_billing_never_raises(body):
    headers = grok_observation.usage_headers(body)
    assert headers is None or set(headers) <= {"x-codex-plan-type", "x-codex-primary-used-percent",
                                               "x-codex-primary-window-minutes", "x-codex-primary-reset-at"}


def test_epoch_periods_in_seconds_or_milliseconds_are_understood():
    as_seconds = grok_observation.parse_billing({"currentPeriod": {"end": int(END_DT.timestamp())}})
    as_millis = grok_observation.parse_billing({"currentPeriod": {"end": str(int(END_DT.timestamp()) * 1000)}})
    assert as_seconds.resets_at == as_millis.resets_at == END_DT


# ---- the probe ----------------------------------------------------------------------------

class _Response:
    def __init__(self, body, status=200):
        self.status, self._body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body if isinstance(self._body, bytes) else json.dumps(self._body).encode()


class _Cred:
    access_token = "grok-synthetic-token"


def test_the_probe_reads_billing_with_the_bearer_and_nothing_else(monkeypatch):
    seen = {}

    def fake(request, timeout):
        seen.update(url=request.full_url, method=request.get_method(),
                    headers={k.lower(): v for k, v in request.header_items()}, data=request.data)
        return _Response({**KNOWN_SHAPE, "config": {"creditUsagePercent": 12}})

    monkeypatch.setattr(usage_probe, "_urlopen", fake)
    result = usage_probe.fetch_grok_usage(_Cred())
    assert seen["url"] == "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
    assert seen["method"] == "GET" and seen["data"] is None
    assert seen["headers"]["authorization"] == "Bearer grok-synthetic-token"
    assert result.status == 200 and result.headers["x-codex-primary-used-percent"] == "12.0"


def test_the_probe_reports_errors_and_unreadable_bodies_without_raising(monkeypatch):
    def denied(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "no", None, None)

    monkeypatch.setattr(usage_probe, "_urlopen", denied)
    assert usage_probe.fetch_grok_usage(_Cred()).status == 401

    monkeypatch.setattr(usage_probe, "_urlopen", lambda r, timeout: _Response(b"<html>nope"))
    unreadable = usage_probe.fetch_grok_usage(_Cred())
    assert (unreadable.status, unreadable.headers) == (200, None)

    def offline(request, timeout):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(usage_probe, "_urlopen", offline)
    assert usage_probe.fetch_grok_usage(_Cred()).status is None


def test_grok_subscriptions_have_their_own_usage_provider():
    class P:
        def __init__(self, kind, auth_mode):
            self.kind, self.auth_mode = kind, auth_mode

    assert usage_probe.provider_for(P("grok", "grok_subscription")) == usage_probe.PROVIDER_XAI
    assert usage_probe.provider_for(P("grok", "api_key")) is None
    assert usage_probe.provider_for(P("codex", "chatgpt_subscription")) == usage_probe.PROVIDER_OPENAI


# ---- real responses ----------------------------------------------------------------------

@pytest.mark.parametrize("cls", ["usage_limit_reached", "usage_pool_exhausted"])
@pytest.mark.parametrize("status", [429, 403])
def test_a_spent_allowance_is_exhausted_until_the_period_ends(cls, status):
    obs = grok_observation.classify(status, {}, NOW, error_text=json.dumps({"error": {"code": cls}}), period_end=END_DT)
    assert obs == QuotaExhausted(resets_at=END_DT)


def test_a_spent_allowance_with_no_known_reset_gets_a_bounded_fallback():
    obs = grok_observation.classify(429, {}, NOW, error_text="usage_limit_reached")
    assert obs == QuotaExhausted(resets_at=NOW + timedelta(seconds=grok_observation.FALLBACK_EXHAUSTED_SECONDS))
    # A period end already in the past is no better than none.
    stale = grok_observation.classify(429, {}, NOW, error_text="usage_limit_reached", period_end=NOW - timedelta(days=1))
    assert stale.resets_at > NOW


@pytest.mark.parametrize("cls", ["concurrency_limit", "global_rate_limit"])
def test_momentary_limits_are_short_cooldowns_never_exhaustion(cls):
    obs = grok_observation.classify(429, {"retry-after": "7"}, NOW, error_text=cls, period_end=END_DT)
    assert obs == ShortRateLimit(retry_after_seconds=7.0)


def test_other_statuses_classify_like_the_rest_of_the_pool():
    assert isinstance(grok_observation.classify(401, {}, NOW), observation.AuthInvalid)
    assert isinstance(grok_observation.classify(402, {}, NOW), observation.BudgetUnavailable)
    assert isinstance(grok_observation.classify(429, {}, NOW), ShortRateLimit)            # unclassified: not a verdict
    assert isinstance(grok_observation.classify(503, {}, NOW), observation.ProviderUnavailable)
    assert isinstance(grok_observation.classify(200, {}, NOW), observation.Unknown)


# ---- routing -----------------------------------------------------------------------------

def _runtime(pid, priority, **kw):
    return router.ProfileRuntime(profile_id=pid, priority=priority, switch_threshold=95.0, automatic=True, kind="grok", **kw)


def test_a_spent_grok_account_is_not_routed_to_until_the_period_ends():
    pool = router.PoolSnapshot(profiles=[_runtime("g", 1), _runtime("o", 2)], current_profile_id="g")
    pool = router.observe(pool, "g", QuotaExhausted(resets_at=END_DT), NOW)
    assert router.choose(pool, NOW).profile_id == "o"
    assert router.choose(router.recover_expired_cooldowns(pool, END_DT - timedelta(minutes=1)), END_DT).profile_id == "o"
    back = router.recover_expired_cooldowns(pool, END_DT + timedelta(minutes=1))
    assert router.choose(back, END_DT + timedelta(minutes=1)).profile_id == "g"


def test_a_full_weekly_window_takes_the_account_out_until_reset():
    snap = observation.UsageSnapshot(percent=100.0, resets_at=END_DT, confidence="measured", window_label="weekly")
    pool = router.observe(router.PoolSnapshot(profiles=[_runtime("g", 1), _runtime("o", 2)], current_profile_id="g"),
                          "g", snap, NOW)
    assert router.choose(pool, NOW).profile_id == "o"
    assert router.choose(router.recover_expired_cooldowns(pool, END_DT + timedelta(seconds=1)),
                         END_DT + timedelta(seconds=1)).profile_id == "g"


def test_a_weekly_only_grok_account_spreads_branches_on_its_weekly_window():
    p = _runtime("g", 1, last_usage_percent=40.0, resets_at=NOW + timedelta(days=2), window_label="weekly")
    assert router._weekly_spend_rate(p, NOW) == pytest.approx((95.0 - 40.0) / 48.0)


# ---- the gateway, end to end ---------------------------------------------------------------

class _Store:
    def __init__(self, tokens):
        self.tokens = tokens

    def get_token(self, profile_id):
        return self.tokens[profile_id]


@pytest.fixture
def pool_env(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    monkeypatch.setattr("claude_unlimited.gateway.usage_history.USAGE_HISTORY_FILE", tmp_path / "usage_history.jsonl")
    monkeypatch.setattr(gateway_module, "secret_store", _Store({"g1": "t1", "g2": "t2"}))
    return tmp_path


def _grok(pid, priority):
    return Profile(id=pid, name=pid.upper(), kind="grok", auth_mode="grok_subscription", priority=priority,
                   automatic=True, enabled=True)


def test_a_usage_limit_reply_rotates_to_the_next_grok_account_and_parks_the_spent_one(pool_env, monkeypatch):
    save_pool(Pool(profiles=[_grok("g1", 1), _grok("g2", 2)]))
    served = []

    def fake_run(profile, credential, body, timeout=120, parity=None, context=None, **kw):
        served.append(profile.id)
        if profile.id == "g1":
            text = json.dumps({"error": {"code": "usage_limit_reached", "message": "weekly credits used"}})
            return OpenAIBridgeResult(status=429, headers={}, body_chunks=iter([text.encode()]), error_text=text)
        return OpenAIBridgeResult(status=200, headers={}, body_chunks=iter([b"event: message_stop\ndata: {}\n\n"]))

    monkeypatch.setattr(gateway_module.openai_bridge, "run", fake_run)
    gw = Gateway(transport=lambda req: (_ for _ in ()).throw(AssertionError("no Anthropic transport")))
    assert gw.handle("POST", "/v1/messages", {}, b"{}").status == 200
    assert served == ["g1", "g2"]
    assert gw._runtime["g1"].state.value == "exhausted" and gw._runtime["g1"].resets_at > datetime.now(timezone.utc)

    served.clear()
    gw.handle("POST", "/v1/messages", {}, b"{}")
    assert served == ["g2"]                      # the spent account is never tried again


# ---- the daemon tick ---------------------------------------------------------------------

from test_usage_probe import daemon_env  # noqa: E402,F401  (the shared fixture)


def _stored_grok_login(profile_repo):
    from claude_unlimited.openai_credential import StoredOpenAICredential, encode
    from grok_fixtures import jwt
    cred = encode(StoredOpenAICredential(access_token=jwt(), refresh_token="r", account_id="u", client_id="c"))
    return profile_repo.create_profile(name="G", kind="grok", credential=cred, credential_already_encoded=True,
                                       auth_mode="grok_subscription", account_uuid="u")


def test_a_tick_puts_a_grok_account_on_its_weekly_window_and_records_its_tier(daemon_env, monkeypatch):
    daemon, gw, scheduler, profile_repo = daemon_env
    p = _stored_grok_login(profile_repo)
    urls = []

    def fake(request, timeout):
        urls.append(request.full_url)
        return _Response({**KNOWN_SHAPE, "config": {"creditUsagePercent": 31}})

    monkeypatch.setattr(usage_probe, "_urlopen", fake)
    scheduler.note_activity()
    daemon._run_usage_probe_tick()
    assert urls == ["https://cli-chat-proxy.grok.com/v1/billing?format=credits"]   # never another provider's host
    rt = gw.runtime_snapshot()[p.id]
    assert (rt.last_usage_percent, rt.window_label, rt.resets_at) == (31.0, "weekly", END_DT)
    assert profile_repo.list_profiles()[0].plan == "SuperGrok Lite"


def test_a_tick_with_no_usage_figures_still_records_the_tier_and_no_percent(daemon_env, monkeypatch):
    daemon, gw, scheduler, profile_repo = daemon_env
    p = _stored_grok_login(profile_repo)
    monkeypatch.setattr(usage_probe, "_urlopen", lambda request, timeout: _Response(KNOWN_SHAPE))
    scheduler.note_activity()
    daemon._run_usage_probe_tick()
    assert profile_repo.list_profiles()[0].plan == "SuperGrok Lite"
    rt = gw.runtime_snapshot().get(p.id)
    assert rt is None or rt.last_usage_percent is None


def test_a_full_window_read_parks_the_account_until_the_reset(daemon_env, monkeypatch):
    daemon, gw, scheduler, profile_repo = daemon_env
    p = _stored_grok_login(profile_repo)
    monkeypatch.setattr(usage_probe, "_urlopen", lambda request, timeout: _Response({**KNOWN_SHAPE, "config": {"creditUsagePercent": 100}}))
    scheduler.note_activity()
    daemon._run_usage_probe_tick()
    rt = gw.runtime_snapshot()[p.id]
    assert rt.state.value in ("draining", "exhausted") and rt.resets_at == END_DT


def test_a_plan_only_billing_read_is_not_repeated_every_tick(daemon_env, monkeypatch):
    # A read that returns only the tier (no percent) is still a read: the next
    # one waits the usual 5-10 minutes rather than firing on every 30s tick.
    daemon, gw, scheduler, profile_repo = daemon_env
    _stored_grok_login(profile_repo)
    urls = []
    monkeypatch.setattr(usage_probe, "_urlopen", lambda request, timeout: urls.append(1) or _Response(KNOWN_SHAPE))
    scheduler.note_activity()
    daemon._run_usage_probe_tick()
    daemon._run_usage_probe_tick()
    assert len(urls) == 1


# ---- Fetch info and priming: the billing read, never a /responses ping ----------------------

@pytest.fixture
def grok_server(daemon_env, monkeypatch):
    import threading
    import claude_unlimited.connection_test as connection_test
    daemon, _gw, _scheduler, profile_repo = daemon_env
    monkeypatch.setattr(connection_test, "_last_test_at", {})
    monkeypatch.setattr(connection_test, "secret_store", profile_repo.secret_store)   # never the real keystore
    monkeypatch.setattr(gateway_module.openai_bridge, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no /responses ping for a usage read")))
    server = daemon.make_server(host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", daemon, profile_repo
    finally:
        server.shutdown()
        server.server_close()


def _fetch_info(base, daemon, profile_id):
    import urllib.request
    req = urllib.request.Request(f"{base}/api/profiles/{profile_id}/refresh", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", "X-CSRF-Token": daemon._CSRF_TOKEN})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read())


def _billing(monkeypatch, body):
    monkeypatch.setattr(usage_probe, "_urlopen", lambda request, timeout: _Response(body))


def test_fetch_info_on_a_grok_account_records_the_tier_xai_reports(grok_server, monkeypatch):
    base, daemon, profile_repo = grok_server
    p = _stored_grok_login(profile_repo)
    _billing(monkeypatch, {**KNOWN_SHAPE, "config": {"creditUsagePercent": 31}})
    status, body = _fetch_info(base, daemon, p.id)
    assert (status, body["ok"], body["status"]) == (200, True, 200)
    assert body["profile"]["plan"] == "SuperGrok Lite" and body["profile"]["usage_5h_percent"] == 31.0
    assert profile_repo.list_profiles()[0].plan == "SuperGrok Lite"


def test_fetch_info_keeps_a_known_tier_when_billing_omits_it_and_follows_a_change(grok_server, monkeypatch):
    base, daemon, profile_repo = grok_server
    p = _stored_grok_login(profile_repo)
    _billing(monkeypatch, KNOWN_SHAPE)
    _fetch_info(base, daemon, p.id)
    _billing(monkeypatch, {"currentPeriod": PERIOD})                           # tier absent: keep what we know
    import claude_unlimited.connection_test as connection_test
    connection_test._last_test_at.clear()
    assert _fetch_info(base, daemon, p.id)[1]["profile"]["plan"] == "SuperGrok Lite"
    _billing(monkeypatch, {**KNOWN_SHAPE, "subscriptionTier": "SuperGrok Heavy"})   # upgraded
    connection_test._last_test_at.clear()
    assert _fetch_info(base, daemon, p.id)[1]["profile"]["plan"] == "SuperGrok Heavy"


def test_fetch_info_reports_a_refused_billing_read_as_not_ok(grok_server, monkeypatch):
    base, daemon, profile_repo = grok_server
    p = _stored_grok_login(profile_repo)

    def denied(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "no", None, None)

    monkeypatch.setattr(usage_probe, "_urlopen", denied)
    status, body = _fetch_info(base, daemon, p.id)
    assert (status, body["ok"], body["status"], body["profile"]["plan"]) == (200, False, 401, None)


def test_priming_a_new_grok_account_reads_billing(daemon_env, monkeypatch):
    # What add-grok-account asks the daemon for once the login is saved.
    daemon, _gw, _scheduler, profile_repo = daemon_env
    monkeypatch.setattr(gateway_module.openai_bridge, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no /responses ping for a usage read")))
    p = _stored_grok_login(profile_repo)
    _billing(monkeypatch, KNOWN_SHAPE)
    daemon._prime_profile(p.id)
    assert profile_repo.list_profiles()[0].plan == "SuperGrok Lite"


# ---- tolerant parsing, and saying why a 200 gave nothing -------------------------------------

@pytest.mark.parametrize("body,plan", [
    ({"subscription_tier": "A"}, "A"),
    ({"tier": "B"}, "B"),
    ({"plan": "C"}, "C"),
    ({"planName": "D"}, "D"),
    ({"plan": {"name": "E"}}, "E"),
    ({"subscription": {"tier": "F"}}, "F"),
    ({"subscription": {"name": "G"}}, "G"),
    ({"data": {"subscriptionTier": "H"}}, "H"),
    ({"result": {"subscription": {"name": "I"}}}, "I"),
])
def test_the_tier_is_found_under_any_plausible_spelling_or_wrapper(body, plan):
    assert grok_observation.parse_billing(body).plan == plan


@pytest.mark.parametrize("body", [
    {"config": {"creditUsagePercent": 25}},
    {"data": {"config": {"creditUsagePercent": 25}}},
    {"result": {"creditUsagePercent": 25}},
    {"credits": {"creditUsagePercent": 25}},
])
def test_credits_nested_under_a_wrapper_still_give_a_percent(body):
    assert grok_observation.parse_billing(body).percent == 25.0


@pytest.mark.parametrize("key", ["currentPeriod", "current_period", "period"])
@pytest.mark.parametrize("end", [END, int(END_DT.timestamp()), int(END_DT.timestamp()) * 1000])
def test_a_period_object_is_read_under_each_spelling_and_time_format(key, end):
    assert grok_observation.parse_billing({"tier": "t", key: {"start": "2098-11-30T00:00:00Z", "end": end}}).resets_at == END_DT


def test_a_wrapped_seat_count_is_still_not_an_allowance():
    assert grok_observation.parse_billing({"data": {"tier": "t", "seats": {"used": 3, "limit": 5}}}).percent is None


@pytest.mark.parametrize("body,expected", [
    (None, "not JSON"),
    ([1], "JSON list"),
    ({"alpha": 1, "beta": {"gamma": "secret-value", "delta": 2}}, "unrecognised billing response, no tier or period found; keys: alpha, beta{gamma,delta}"),
    ({"period": {"end": END}, "x": 1}, "no tier or usage figure found (only a period)"),
])
def test_an_unreadable_billing_body_is_explained_with_key_names_only(body, expected):
    problem = grok_observation.billing_problem(body)
    assert expected in problem and "secret-value" not in problem


def test_a_readable_body_has_no_problem():
    assert grok_observation.billing_problem(KNOWN_SHAPE) is None


def test_the_probe_sends_the_cli_version_and_explains_each_empty_read(monkeypatch):
    seen = {}

    def fake(request, timeout):
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        return _Response({"mystery": {"inner": "v"}})

    monkeypatch.setattr(usage_probe, "_urlopen", fake)
    result = usage_probe.fetch_grok_usage(_Cred())
    assert seen["headers"]["x-grok-client-version"] == "1.0.92"
    assert (result.status, result.headers) == (200, None)
    assert result.note == "billing read: HTTP 200, unrecognised billing response, no tier or period found; keys: mystery{inner}"

    monkeypatch.setattr(usage_probe, "_urlopen", lambda r, timeout: _Response(b"<html>"))
    assert usage_probe.fetch_grok_usage(_Cred()).note == "billing read: HTTP 200, billing body was not JSON"

    def denied(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "no", None, None)

    monkeypatch.setattr(usage_probe, "_urlopen", denied)
    assert usage_probe.fetch_grok_usage(_Cred()).note == "billing read: HTTP 403"


def test_fetch_info_on_an_unrecognised_200_says_why_in_the_reply_and_the_activity_log(grok_server, monkeypatch):
    import claude_unlimited.activity as activity
    base, daemon, profile_repo = grok_server
    p = _stored_grok_login(profile_repo)
    _billing(monkeypatch, {"mystery": {"inner": "v"}})
    status, body = _fetch_info(base, daemon, p.id)
    expected = "billing read: HTTP 200, unrecognised billing response, no tier or period found; keys: mystery{inner}"
    assert (status, body["ok"], body["status"], body["message"]) == (200, False, 200, expected)
    assert expected in [e.meta for e in activity.list_events()]


def test_real_billing_shape_is_read_from_the_config_wrapper():
    body = {"config": {"currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY"}, "creditUsagePercent": 37.5,
                       "billingPeriodStart": "2026-11-25T00:00:00Z", "billingPeriodEnd": "2026-12-02T00:00:00Z",
                       "prepaidBalance": {}, "isUnifiedBillingUser": True}}
    b = grok_observation.parse_billing(body)
    assert b.percent == 37.5
    assert b.resets_at.isoformat().startswith("2026-12-02")
    assert b.window_minutes == 7 * 24 * 60
    assert grok_observation.billing_problem(body) is None
