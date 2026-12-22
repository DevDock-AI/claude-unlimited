"""Background usage checks: response parsing, scheduling, backoff, and the
daemon tick that feeds readings into the Dashboard's numbers.

Fully offline — conftest refuses any real usage-endpoint call, and every test
that exercises the HTTP layer installs its own fake.
"""

import email.message
import json
import threading
import time
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import claude_unlimited.activity as activity
import claude_unlimited.observation as observation
import claude_unlimited.openai_observation as openai_observation
import claude_unlimited.usage_probe as usage_probe
from claude_unlimited.usage_probe import Candidate, ProbeResult, Scheduler

REAL_URLOPEN = usage_probe._urlopen  # conftest refuses the seam in tests; the loopback test below puts it back

# Response shapes as the real endpoints returned them (2026-09-15), with every
# identifying field removed.
ANTHROPIC_BODY = {
    "five_hour": {"utilization": 46.0, "resets_at": "2026-09-16T00:00:00.908684+00:00"},
    "seven_day": {"utilization": 10.0, "resets_at": "2026-09-22T14:00:00.908705+00:00"},
    "seven_day_opus": None,
    "extra_usage": {"is_enabled": False},
}
CODEX_BODY = {
    "plan_type": "plus",
    "rate_limit": {
        "allowed": True, "limit_reached": False,
        "primary_window": {"used_percent": 4, "limit_window_seconds": 18000,
                           "reset_after_seconds": 11813, "reset_at": 1789510854},
        "secondary_window": {"used_percent": 38, "limit_window_seconds": 604800,
                             "reset_after_seconds": 328174, "reset_at": 1789827214},
    },
}
NOW = datetime(2026, 9, 15, 21, 0, tzinfo=timezone.utc)


# ---- parsing into the existing classifiers ------------------------------------

def test_anthropic_usage_becomes_the_same_snapshot_a_real_response_gives():
    headers = usage_probe.anthropic_usage_headers(ANTHROPIC_BODY)
    snap = observation.classify(200, headers, NOW)
    assert isinstance(snap, observation.UsageSnapshot)
    assert snap.percent == 46.0 and snap.percent_7d == 10.0  # endpoint is 0-100, headers 0-1
    assert snap.resets_at == datetime(2026, 9, 16, 0, 0, 0, tzinfo=timezone.utc)


def test_codex_usage_becomes_the_same_snapshot_a_real_response_gives():
    headers = usage_probe.codex_usage_headers(CODEX_BODY)
    snap = openai_observation.classify(200, headers, NOW)
    assert isinstance(snap, observation.UsageSnapshot)
    assert snap.percent == 4 and snap.percent_7d == 38
    assert headers["x-codex-plan-type"] == "plus"


@pytest.mark.parametrize("body", [None, [], {}, {"five_hour": None}, {"five_hour": {"utilization": "46"}},
                                  {"five_hour": {"utilization": "46"}, "seven_day": {"utilization": 10.0, "resets_at": "2026-11-05T07:00:00+00:00"}},
                                  {"seven_day": {"utilization": 10.0}}])
def test_unreadable_anthropic_shapes_yield_nothing(body):
    assert usage_probe.anthropic_usage_headers(body) is None


@pytest.mark.parametrize("body", [None, {}, {"rate_limit": None}, {"rate_limit": {"primary_window": None}}])
def test_unreadable_codex_shapes_yield_nothing(body):
    assert usage_probe.codex_usage_headers(body) is None


# ---- HTTP layer (fake transport) ----------------------------------------------

class FakeResponse:
    def __init__(self, body, status=200):
        self.status, self._body = status, json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_anthropic_read_is_a_get_with_the_oauth_usage_headers(monkeypatch):
    seen = {}

    def fake(request, timeout):
        seen.update(url=request.full_url, method=request.get_method(),
                    headers={k.lower(): v for k, v in request.header_items()})
        return FakeResponse(ANTHROPIC_BODY)

    monkeypatch.setattr(usage_probe, "_urlopen", fake)
    result = usage_probe.fetch_anthropic_usage("tok-abc")
    assert seen["url"] == usage_probe.ANTHROPIC_USAGE_URL and seen["method"] == "GET"
    assert seen["headers"]["authorization"] == "Bearer tok-abc"
    assert seen["headers"]["anthropic-beta"] == usage_probe.ANTHROPIC_OAUTH_BETA
    assert result.status == 200 and result.headers["anthropic-ratelimit-unified-5h-utilization"] == "0.46"


def test_a_rate_limit_carries_retry_after_and_a_dead_network_has_no_status(monkeypatch):
    hdrs = email.message.Message()
    hdrs["Retry-After"] = "120"

    def limited(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", hdrs, None)

    monkeypatch.setattr(usage_probe, "_urlopen", limited)
    assert usage_probe.fetch_anthropic_usage("t") == ProbeResult(status=429, retry_after=120.0)

    def offline(request, timeout):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(usage_probe, "_urlopen", offline)
    assert usage_probe.fetch_anthropic_usage("t").status is None


def test_only_subscription_profiles_have_a_usage_endpoint():
    class P:
        def __init__(self, kind, auth_mode="api_key"):
            self.kind, self.auth_mode = kind, auth_mode
    assert usage_probe.provider_for(P("oauth")) == "anthropic"
    assert usage_probe.provider_for(P("codex", "chatgpt_subscription")) == "openai"
    assert usage_probe.provider_for(P("codex", "api_key")) is None
    assert usage_probe.provider_for(P("api")) is None


# ---- scheduling -----------------------------------------------------------------

@pytest.fixture
def sched(tmp_path):
    clock = [1_800_000_000.0]
    s = Scheduler(clock=lambda: clock[0], state_file=tmp_path / "state.json")
    s.clock = clock
    return s


def advance(s, seconds, active=True):
    s.clock[0] += seconds
    if active:
        s.note_activity()


def test_nothing_is_read_until_someone_is_active(sched):
    candidate = [Candidate("a", "anthropic", None)]
    assert sched.due(candidate) == []
    assert sched.note_activity() is True          # the first sign of life ends "idle"
    assert sched.due(candidate) == ["a"]
    assert sched.note_activity() is False


def test_reads_stop_after_thirty_idle_minutes_and_resume_on_activity(sched):
    candidate = [Candidate("a", "anthropic", None)]
    sched.note_activity()
    advance(sched, usage_probe.IDLE_AFTER_SECONDS + 1, active=False)
    assert sched.due(candidate) == []
    assert sched.note_activity() is True           # coming back is reported, so the caller checks at once
    assert sched.due(candidate) == ["a"]


def test_an_account_is_read_every_five_to_ten_minutes_from_its_last_reading(sched):
    sched.note_activity()
    now = sched.clock[0]
    assert sched.due([Candidate("a", "anthropic", now - 299)]) == []    # refreshed recently (real traffic or a read)
    assert sched.due([Candidate("a", "anthropic", now - 601)]) == ["a"]
    for pid in ("a", "b", "c", "d", "e", "f"):
        assert 300 <= usage_probe.interval_for(pid, now) <= 600


def test_at_most_two_reads_per_tick_oldest_first(sched):
    sched.note_activity()
    now = sched.clock[0]
    picked = sched.due([Candidate("fresh-ish", "anthropic", now - 700),
                        Candidate("oldest", "anthropic", now - 5000),
                        Candidate("never", "openai", None)])
    assert picked == ["never", "oldest"]


def test_a_rate_limit_honours_retry_after_and_rests_the_whole_provider(sched):
    sched.note_activity()
    everyone = [Candidate("a", "anthropic", None), Candidate("b", "anthropic", None),
                Candidate("c", "openai", None)]
    msg = sched.record("a", "anthropic", ProbeResult(status=429, retry_after=3600))
    assert "rate limited" in msg and "60 min" in msg   # Retry-After wins over the 15 min floor
    assert sched.due(everyone) == ["c"]            # the other Anthropic account waits too
    advance(sched, 3599)
    assert "a" not in sched.due(everyone)
    advance(sched, 2)
    assert set(sched.due(everyone)) >= {"a"}


def test_repeated_rate_limits_escalate_to_a_ceiling(sched):
    waits = []
    for _ in range(8):
        sched.record("a", "anthropic", ProbeResult(status=429))
        waits.append(sched._loaded()["profiles"]["a"]["not_before"] - sched.clock[0])
    assert waits[:3] == [900, 1800, 3600]
    assert max(waits) == usage_probe.RATE_LIMIT_BACKOFF_CEILING_SECONDS


def test_a_refused_credential_backs_off_for_hours_without_resting_the_provider(sched):
    sched.note_activity()
    assert "HTTP 403" in sched.record("a", "anthropic", ProbeResult(status=403))
    assert sched.due([Candidate("a", "anthropic", None), Candidate("b", "anthropic", None)]) == ["b"]
    assert sched.record("a", "anthropic", ProbeResult(status=403)) is None   # said once, not every time
    assert sched._loaded()["profiles"]["a"]["not_before"] - sched.clock[0] == 7200


def test_a_success_clears_the_backoff(sched):
    sched.record("a", "anthropic", ProbeResult(status=500))
    sched.record("a", "anthropic", ProbeResult(status=200, headers={"x": "1"}))
    assert "a" not in sched._loaded()["profiles"]


def test_an_unreadable_200_counts_as_a_failure_and_is_logged_on_the_third(sched):
    messages = [sched.record("a", "anthropic", ProbeResult(status=200, headers=None)) for _ in range(4)]
    assert messages[0] is None and messages[1] is None and messages[3] is None
    assert "3 times in a row" in messages[2]


def test_backoff_survives_a_restart(sched, tmp_path):
    sched.record("a", "anthropic", ProbeResult(status=429))
    reborn = Scheduler(clock=lambda: sched.clock[0], state_file=tmp_path / "state.json")
    reborn.note_activity()
    assert reborn.due([Candidate("a", "anthropic", None), Candidate("b", "anthropic", None)]) == []


# ---- the daemon tick ------------------------------------------------------------

class FakeSecretStore:
    def __init__(self):
        self.tokens = {}

    def set_token(self, profile_id, token):
        self.tokens[profile_id] = token

    def get_token(self, profile_id):
        return self.tokens[profile_id]

    def delete_token(self, profile_id):
        self.tokens.pop(profile_id, None)

    def has_token(self, profile_id):
        return profile_id in self.tokens


@pytest.fixture
def daemon_env(monkeypatch, tmp_path):
    import claude_unlimited.daemon as daemon
    import claude_unlimited.gateway as gateway_module
    import claude_unlimited.profiles as profile_repo

    store = FakeSecretStore()
    monkeypatch.setattr(profile_repo, "secret_store", store)
    monkeypatch.setattr(gateway_module, "secret_store", store)
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(activity, "APP_DIR", tmp_path)
    monkeypatch.setattr(activity, "ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    monkeypatch.setattr("claude_unlimited.gateway.usage_history.USAGE_HISTORY_FILE", tmp_path / "usage_history.jsonl")
    gw = gateway_module.Gateway(transport=lambda req: None)
    monkeypatch.setattr(daemon, "_gateway", gw)
    scheduler = Scheduler(state_file=tmp_path / "usage_probe_state.json")
    monkeypatch.setattr(daemon, "_usage_probe", scheduler)
    return daemon, gw, scheduler, profile_repo


def test_a_tick_reads_usage_into_the_dashboard_numbers_only_while_active(daemon_env, monkeypatch):
    daemon, gw, scheduler, profile_repo = daemon_env
    p = profile_repo.create_profile(name="Max", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    calls = []
    monkeypatch.setattr(usage_probe, "fetch_anthropic_usage", lambda token: calls.append(token) or
                        ProbeResult(status=200, headers=usage_probe.anthropic_usage_headers(ANTHROPIC_BODY)))

    daemon._run_usage_probe_tick()
    assert calls == []                              # idle: nothing sent

    scheduler.note_activity()
    daemon._run_usage_probe_tick()
    assert calls == ["sk-ant-12345678"]
    assert gw.runtime_snapshot()[p.id].last_usage_percent == 46.0

    daemon._run_usage_probe_tick()
    assert len(calls) == 1                          # just read: not due again for 5-10 min


def test_a_tick_sends_nothing_when_the_setting_is_off_or_for_api_key_profiles(daemon_env, monkeypatch):
    daemon, _gw, scheduler, profile_repo = daemon_env
    from claude_unlimited.config import update_settings

    profile_repo.create_profile(name="Console", kind="api", credential="sk-ant-api-12345678")
    oauth = profile_repo.create_profile(name="Max", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    calls = []
    monkeypatch.setattr(usage_probe, "fetch_anthropic_usage", lambda token: calls.append(token) or ProbeResult(status=500))
    scheduler.note_activity()

    update_settings(keep_usage_fresh=False)
    daemon._run_usage_probe_tick()
    assert calls == []

    update_settings(keep_usage_fresh=True)
    daemon._run_usage_probe_tick()
    assert calls == ["sk-ant-12345678"]             # the oauth one only; never the API-key Profile
    assert profile_repo.list_profiles()[1].id == oauth.id


# ---------------------------------------------------------------------------
# Codex per-model availability.
#
# OpenAI and Anthropic report different things and the bucket shape has to
# reflect that: Anthropic gives a percentage per model, OpenAI gives only a
# boolean. A Codex bucket is therefore binary — 0 available, 100 not — which
# still answers the routing question ("is this model blocked on this
# account"); the percentage is only how an Anthropic bucket answers it.
# ---------------------------------------------------------------------------

def test_codex_model_usage_becomes_binary_buckets():
    from claude_unlimited.usage_probe import codex_model_windows

    windows = codex_model_windows({"model_usage": {
        "gpt-6-astra": {"available": False, "available_at": 1790000000,
                        "credits_would_enable": True},
        "gpt-5.6-sol": {"available": True, "available_at": None},
    }})
    by_name = {w.name: w for w in windows}
    assert by_name["gpt-6-astra"].percent == 100.0
    assert by_name["gpt-6-astra"].resets_at is not None
    # The provider naming a model unavailable IS the binding limit here.
    assert by_name["gpt-6-astra"].active is True
    assert by_name["gpt-5.6-sol"].percent == 0.0
    assert by_name["gpt-5.6-sol"].resets_at is None
    assert by_name["gpt-5.6-sol"].active is False


def test_codex_model_usage_tolerates_the_shapes_the_endpoint_really_returns():
    from claude_unlimited.usage_probe import codex_model_windows

    # Verified live on a Plus account: an unconstrained model reports
    # available_at null. Nothing here may raise.
    assert codex_model_windows({}) == ()
    assert codex_model_windows({"model_usage": None}) == ()
    assert codex_model_windows({"model_usage": {}}) == ()
    assert codex_model_windows(None) == ()
    # Unknown availability is NOT the same as unavailable — skip it rather
    # than invent a block that would idle a working account.
    assert codex_model_windows({"model_usage": {"m": {"available": "yes"}}}) == ()
    assert codex_model_windows({"model_usage": {"m": {}}}) == ()
    assert codex_model_windows({"model_usage": {"": {"available": False}}}) == ()


def test_codex_available_at_accepts_epoch_or_iso():
    from claude_unlimited.usage_probe import codex_model_windows

    epoch = codex_model_windows({"model_usage": {
        "m": {"available": False, "available_at": 1790000000}}})[0]
    iso = codex_model_windows({"model_usage": {
        "m": {"available": False, "available_at": "2026-09-21T14:13:20Z"}}})[0]
    assert epoch.resets_at == iso.resets_at
    # A naive timestamp must not come back tz-unaware: gateway._blocked_models_for
    # and router.fable_spent compare it against an aware `now`, which would raise.
    naive = codex_model_windows({"model_usage": {
        "m": {"available": False, "available_at": "2026-09-21T14:13:20"}}})[0]
    assert naive.resets_at.tzinfo is not None
    junk = codex_model_windows({"model_usage": {
        "m": {"available": False, "available_at": "whenever"}}})[0]
    assert junk.resets_at is None


def test_a_codex_probe_carries_the_model_windows(monkeypatch):
    """The parser existing is not the point — fetch_codex_usage has to attach
    it, the way fetch_anthropic_usage does. That wiring is what was missing."""
    from claude_unlimited import usage_probe

    body = {"rate_limit": {"primary_window": {"used_percent": 10.0,
                                               "limit_window_seconds": 18000}},
            "model_usage": {"gpt-6-astra": {"available": False, "available_at": None}}}
    monkeypatch.setattr(usage_probe, "_get", lambda url, headers: (200, None, body))

    class Cred:
        access_token = "tok"
        account_id = "acct"

    result = usage_probe.fetch_codex_usage(Cred())
    assert result.status == 200
    assert result.model_windows and result.model_windows[0].name == "gpt-6-astra"
    assert result.model_windows[0].percent == 100.0


# ---------------------------------------------------------------------------
# The daemon side of the rejection-triggered re-read.
#
# A requested Profile is presented to the scheduler as "never observed", which
# skips ONLY the interval gate. The provider pause and the per-Profile backoff
# must still apply — the read is meant to happen sooner, not to bypass the
# protections that stop us hammering a provider that is already pushing back.
# ---------------------------------------------------------------------------

def test_a_requested_profile_skips_the_interval_but_not_the_backoff(tmp_path):
    from claude_unlimited import usage_probe

    clock = {"now": 10_000.0}
    sched = usage_probe.Scheduler(clock=lambda: clock["now"],
                                  state_file=tmp_path / "probe.json")
    sched.note_activity()

    just_read = clock["now"] - 5.0          # far inside the 5-10 min interval
    normal = usage_probe.Candidate("p1", usage_probe.PROVIDER_ANTHROPIC, just_read)
    # What _usage_probe_candidates() builds for a Profile that asked for a
    # re-read: the same candidate with observed_at=None.
    forced = usage_probe.Candidate("p1", usage_probe.PROVIDER_ANTHROPIC, None)

    assert sched.due([normal]) == []        # interval gate holds it back
    assert sched.due([forced]) == ["p1"]    # the request gets through

    # ...but a Profile inside its own backoff stays held back even when asked
    # for, which is the protection that must not be bypassed.
    sched.record("p1", usage_probe.PROVIDER_ANTHROPIC,
                 usage_probe.ProbeResult(status=429, retry_after=3600))
    assert sched.due([forced]) == []


def test_a_requested_profile_still_respects_the_provider_pause(tmp_path):
    from claude_unlimited import usage_probe

    clock = {"now": 20_000.0}
    sched = usage_probe.Scheduler(clock=lambda: clock["now"],
                                  state_file=tmp_path / "probe.json")
    sched.note_activity()
    forced = usage_probe.Candidate("p2", usage_probe.PROVIDER_ANTHROPIC, None)
    assert sched.due([forced]) == ["p2"]

    # A 429 pauses the whole provider; an out-of-band request must not poke it.
    sched.record("p2", usage_probe.PROVIDER_ANTHROPIC,
                 usage_probe.ProbeResult(status=429, retry_after=1800))
    assert sched.due([forced]) == []


def test_an_idle_pool_reads_nothing_even_when_asked(tmp_path):
    """No new polling (invariant 2): the re-read rides the existing tick, and
    that tick does not run while nobody is working."""
    from claude_unlimited import usage_probe

    clock = {"now": 30_000.0}
    sched = usage_probe.Scheduler(clock=lambda: clock["now"],
                                  state_file=tmp_path / "probe.json")
    # note_activity() never called -> never active.
    forced = usage_probe.Candidate("p3", usage_probe.PROVIDER_ANTHROPIC, None)
    assert sched.due([forced]) == []


def test_weekly_only_plan_is_read_from_its_weekly_window():
    # Issue #20: `five_hour: null`, only a weekly window -> that window drives Rotation.
    from claude_unlimited import observation
    body = {"five_hour": None, "seven_day": {"utilization": 100.0, "resets_at": "2026-11-05T07:00:00+00:00"}}
    snap = observation._usage_snapshot_from_headers(usage_probe.anthropic_usage_headers(body))
    assert snap.percent == 100.0 and snap.window_label == "weekly"
    assert snap.resets_at is not None and snap.percent_7d is None


def test_a_weekly_only_reading_without_a_reset_is_not_recorded():
    assert usage_probe.anthropic_usage_headers({"five_hour": None, "seven_day": {"utilization": 50.0}}) is None


def test_five_hour_still_drives_when_present():
    from claude_unlimited import observation
    headers = usage_probe.anthropic_usage_headers({"five_hour": {"utilization": 40.0},
                                                   "seven_day": {"utilization": 90.0}})
    snap = observation._usage_snapshot_from_headers(headers)
    assert snap.percent == 40.0 and snap.percent_7d == 90.0 and snap.window_label is None


def test_response_headers_with_only_a_weekly_window_are_a_weekly_reading():
    from claude_unlimited import observation
    snap = observation._usage_snapshot_from_headers({
        "anthropic-ratelimit-unified-7d-utilization": "0.3",
        "anthropic-ratelimit-unified-7d-reset": "1793862000"})
    assert snap.percent == 30.0 and snap.window_label == "weekly"
    assert observation._usage_snapshot_from_headers({
        "anthropic-ratelimit-unified-5h-utilization": "bad",
        "anthropic-ratelimit-unified-7d-utilization": "0.3",
        "anthropic-ratelimit-unified-7d-reset": "1793862000"}) is None


# ---------------------------------------------------------------------------
# Plan backfill: an oauth Profile with no plan gets one profile lookup a day,
# riding the usage tick, until its plan is known.
# ---------------------------------------------------------------------------

@pytest.fixture
def plan_env(daemon_env, monkeypatch, tmp_path):
    daemon, gw, _scheduler, profile_repo = daemon_env
    clock = {"now": 1_000_000.0}
    scheduler = Scheduler(clock=lambda: clock["now"], state_file=tmp_path / "plan_probe_state.json")
    monkeypatch.setattr(daemon, "_usage_probe", scheduler)
    monkeypatch.setattr(usage_probe, "fetch_anthropic_usage", lambda token: ProbeResult(status=500))
    lookups = []
    account = {"fields": {}}

    def fake_lookup(token):
        from claude_unlimited.anthropic_oauth import AccountProfile
        lookups.append(token)
        if isinstance(account["fields"], Exception):
            raise account["fields"]
        return AccountProfile(account_uuid="u1", email=None, display_name=None, org_uuid=None,
                              org_name=None, **{"has_claude_max": None, "has_claude_pro": None,
                                                **account["fields"]})

    monkeypatch.setattr(daemon, "_account_profile_lookup", fake_lookup)
    scheduler.note_activity()
    return daemon, gw, profile_repo, clock, lookups, account


def _plan(profile_repo, profile_id):
    return next(p.plan for p in profile_repo.list_profiles() if p.id == profile_id)


@pytest.mark.parametrize("fields,expected", [
    ({"has_claude_max": False, "has_claude_pro": True}, "pro"),
    ({"has_claude_max": True, "has_claude_pro": False, "rate_limit_tier": "default_claude_max_5x"}, "max"),
    ({"has_claude_max": True, "rate_limit_tier": "default_claude_max_20x"}, "ultra"),
    ({"has_claude_max": False, "has_claude_pro": False, "organization_type": "claude_ultra"}, "ultra"),
    ({"has_claude_max": False, "has_claude_pro": False, "organization_type": "claude_api"}, None),
])
def test_a_tick_fills_in_a_missing_claude_plan(plan_env, fields, expected):
    daemon, _gw, profile_repo, _clock, lookups, account = plan_env
    p = profile_repo.create_profile(name="Old", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = fields

    daemon._run_usage_probe_tick()

    assert lookups == ["sk-ant-12345678"]
    assert _plan(profile_repo, p.id) == expected


def test_a_lookup_that_names_no_plan_waits_a_week(plan_env):
    daemon, _gw, profile_repo, clock, lookups, account = plan_env
    p = profile_repo.create_profile(name="Team", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = {"has_claude_max": False, "has_claude_pro": False, "organization_type": "claude_api"}

    daemon._run_usage_probe_tick()
    clock["now"] += 7 * 24 * 3600 - 60
    daemon._usage_probe.note_activity()
    daemon._run_usage_probe_tick()
    assert len(lookups) == 1                        # unknown plan, but inside the week

    clock["now"] += 60
    daemon._usage_probe.note_activity()
    account["fields"] = {"has_claude_max": True}
    daemon._run_usage_probe_tick()
    assert len(lookups) == 2 and _plan(profile_repo, p.id) == "max"

    clock["now"] += 2 * 24 * 3600
    daemon._usage_probe.note_activity()
    daemon._run_usage_probe_tick()
    assert len(lookups) == 2                        # known now: never asked again


def _plan_activity():
    import claude_unlimited.activity as activity
    return [(e.text, e.meta) for e in activity.list_events() if "plan lookup" in e.text]


def _tick_after(daemon, clock, seconds):
    clock["now"] += seconds
    daemon._usage_probe.note_activity()
    daemon._run_usage_probe_tick()


def test_a_failed_plan_lookup_retries_after_ten_minutes_three_times_then_daily(plan_env):
    daemon, _gw, profile_repo, clock, lookups, account = plan_env
    from claude_unlimited.anthropic_oauth import ProfileLookupError
    p = profile_repo.create_profile(name="Old", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = ProfileLookupError("Anthropic rejected this token (HTTP 500)", status=500)

    daemon._run_usage_probe_tick()
    _tick_after(daemon, clock, 599)
    assert len(lookups) == 1                        # not yet
    for expected in (2, 3, 4):                      # the first try, then three retries
        _tick_after(daemon, clock, 600)
        assert len(lookups) == expected
    _tick_after(daemon, clock, 3600)
    assert len(lookups) == 4                        # now daily
    _tick_after(daemon, clock, 24 * 3600)
    assert len(lookups) == 5 and _plan(profile_repo, p.id) is None
    assert _plan_activity()[0] == ("Old — plan lookup failed", "HTTP 500")


def test_a_retry_that_succeeds_sets_the_plan_and_stops(plan_env):
    daemon, _gw, profile_repo, clock, lookups, account = plan_env
    from claude_unlimited.anthropic_oauth import ProfileLookupError
    p = profile_repo.create_profile(name="Old", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = ProfileLookupError("boom", status=503)
    daemon._run_usage_probe_tick()
    account["fields"] = {"has_claude_max": True}
    _tick_after(daemon, clock, 600)
    assert _plan(profile_repo, p.id) == "max"
    _tick_after(daemon, clock, 3600)
    assert len(lookups) == 2


def test_attempts_an_older_build_recorded_never_block_a_lookup(plan_env, tmp_path):
    daemon, _gw, profile_repo, clock, lookups, account = plan_env
    p = profile_repo.create_profile(name="Old", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    (tmp_path / "plan_probe_state.json").write_text(json.dumps({"plan_lookups": {p.id: clock["now"] - 60}}))
    account["fields"] = {"has_claude_pro": True}
    daemon._run_usage_probe_tick()
    assert len(lookups) == 1 and _plan(profile_repo, p.id) == "pro"


def test_a_rate_limited_plan_lookup_waits_the_full_day(plan_env):
    daemon, _gw, profile_repo, clock, lookups, account = plan_env
    from claude_unlimited.anthropic_oauth import ProfileLookupError
    profile_repo.create_profile(name="Old", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = ProfileLookupError("slow down", status=429)
    daemon._run_usage_probe_tick()
    _tick_after(daemon, clock, 3600)
    assert len(lookups) == 1 and _plan_activity() == [("Old — plan lookup failed", "HTTP 429, rate limited")]


@pytest.mark.parametrize("error,reason", [
    (("scope", dict(scope_limited=True)), "missing user:profile scope"),
    (("no", dict(status=401)), "HTTP 401, token rejected"),
    (("no", dict(status=403)), "HTTP 403, lookup refused"),
    (("Could not reach Anthropic to resolve this account: offline", {}), "Could not reach Anthropic to resolve this account: offline"),
    (("Anthropic's profile response had no account.uuid; keys: foo, bar{baz}", {}),
     "Anthropic's profile response had no account.uuid; keys: foo, bar{baz}"),
    (RuntimeError("secret-token-value"), "RuntimeError before the lookup"),
])
def test_every_failed_plan_lookup_logs_its_reason_without_leaking_values(plan_env, error, reason):
    daemon, _gw, profile_repo, _clock, _lookups, account = plan_env
    from claude_unlimited.anthropic_oauth import ProfileLookupError
    profile_repo.create_profile(name="Old", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = error if isinstance(error, Exception) else ProfileLookupError(error[0], **error[1])
    daemon._run_usage_probe_tick()
    assert _plan_activity() == [("Old — plan lookup failed", reason)]


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_rejected_plan_lookup_does_not_retry_fast(plan_env, status):
    daemon, _gw, profile_repo, clock, lookups, account = plan_env
    from claude_unlimited.anthropic_oauth import ProfileLookupError
    profile_repo.create_profile(name="Old", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = ProfileLookupError("no", status=status)
    daemon._run_usage_probe_tick()
    _tick_after(daemon, clock, 3600)
    assert len(lookups) == 1
    _tick_after(daemon, clock, 24 * 3600)
    assert len(lookups) == 2


def test_plan_lookup_state_of_a_deleted_account_is_pruned(plan_env):
    daemon, _gw, profile_repo, _clock, lookups, account = plan_env
    from claude_unlimited.anthropic_oauth import ProfileLookupError
    p = profile_repo.create_profile(name="Old", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = ProfileLookupError("no", status=500)
    daemon._run_usage_probe_tick()
    assert p.id in daemon._usage_probe._loaded()["plan_lookup"]
    profile_repo.delete_profile(p.id)
    daemon._run_usage_probe_tick()
    assert p.id not in daemon._usage_probe._loaded()["plan_lookup"]


def test_a_401_on_an_expired_token_says_the_refresh_did_not_work(plan_env, monkeypatch):
    daemon, gw, profile_repo, _clock, _lookups, account = plan_env
    from claude_unlimited.anthropic_oauth import ProfileLookupError
    profile_repo.create_profile(name="Old", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    monkeypatch.setattr(daemon.oauth_credential, "is_expiring_soon", lambda cred: True)   # the refresh left it expired
    account["fields"] = ProfileLookupError("no", status=401)
    daemon._run_usage_probe_tick()
    assert _plan_activity() == [("Old — plan lookup failed", "token expired and the refresh did not succeed (HTTP 401)")]


def test_a_lookup_that_yields_no_plan_logs_the_labels_and_key_names(plan_env):
    daemon, _gw, profile_repo, _clock, _lookups, account = plan_env
    profile_repo.create_profile(name="Odd", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = {"has_claude_max": False, "has_claude_pro": False, "organization_type": "claude_api",
                         "rate_limit_tier": "default_raven", "seat_tier": "standard",
                         "keys": "account{uuid}, organization{name}"}
    daemon._run_usage_probe_tick()
    assert _plan_activity() == [("Odd — plan lookup found no plan", (
        "org type unrecognised: claude_api; rate_limit_tier: default_raven; seat_tier: standard; "
        "subscription: None; has_claude_max=False, has_claude_pro=False; keys: account{uuid}, organization{name}"))]


def test_a_team_seat_is_stored_as_team_and_the_found_line_shows_its_tiers(plan_env):
    daemon, _gw, profile_repo, _clock, _lookups, account = plan_env
    p = profile_repo.create_profile(name="Team", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = {"has_claude_max": False, "has_claude_pro": False, "organization_type": "claude_team",
                         "rate_limit_tier": "default_raven", "seat_tier": "team_standard"}
    daemon._run_usage_probe_tick()
    assert _plan(profile_repo, p.id) == "team"
    assert _plan_activity() == [("Team — plan lookup found team", (
        "seat_tier: team_standard; rate_limit_tier: default_raven; org type: claude_team"))]


def test_a_team_premium_seat_is_stored_as_team_premium_and_logs_its_tiers(plan_env):
    daemon, _gw, profile_repo, _clock, _lookups, account = plan_env
    p = profile_repo.create_profile(name="Team", kind="oauth", credential="sk-ant-12345678", account_uuid="u1")
    account["fields"] = {"has_claude_max": False, "has_claude_pro": False, "organization_type": "claude_team",
                         "rate_limit_tier": "default_raven", "seat_tier": "team_tier_1"}
    daemon._run_usage_probe_tick()
    assert _plan(profile_repo, p.id) == "team_premium"
    assert _plan_activity() == [("Team — plan lookup found team_premium", (
        "seat_tier: team_tier_1; rate_limit_tier: default_raven; org type: claude_team"))]


def test_a_plan_lookup_is_never_sent_while_idle_or_for_other_accounts(plan_env, monkeypatch):
    daemon, gw, profile_repo, clock, lookups, account = plan_env
    from claude_unlimited.observation import AuthInvalid
    account["fields"] = {"has_claude_max": True}
    disabled = profile_repo.create_profile(name="Off", kind="oauth", credential="sk-ant-11111111", account_uuid="u2")
    profile_repo.update_profile(disabled.id, enabled=False)
    invalid = profile_repo.create_profile(name="Dead", kind="oauth", credential="sk-ant-22222222", account_uuid="u3")
    gw.runtime_snapshot()
    with gw._lock:
        gw._observe(invalid.id, AuthInvalid(), datetime.now(timezone.utc))
    profile_repo.create_profile(name="Setup token", kind="oauth", credential="sk-ant-33333333",
                                account_uuid="u4", token_expires_at=2_000_000_000_000)
    profile_repo.create_profile(name="Key", kind="api", credential="sk-ant-api-12345678")
    profile_repo.create_profile(name="GPT", kind="codex", credential="sk-codex-12345678")
    monkeypatch.setattr(usage_probe, "fetch_codex_usage", lambda cred: ProbeResult(status=500))

    daemon._run_usage_probe_tick()
    assert lookups == []

    idle = profile_repo.create_profile(name="Idle", kind="oauth", credential="sk-ant-44444444", account_uuid="u5")
    clock["now"] += usage_probe.IDLE_AFTER_SECONDS + 1
    daemon._run_usage_probe_tick()
    assert lookups == [] and _plan(profile_repo, idle.id) is None


def test_a_usage_read_never_follows_a_redirect_with_the_token(monkeypatch):
    monkeypatch.setattr(usage_probe, "_urlopen", REAL_URLOPEN)
    seen = []

    class Redirecting(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/elsewhere")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Redirecting)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, _, body = usage_probe._get(f"http://127.0.0.1:{server.server_port}/usage",
                                           {"Authorization": "Bearer FAKE"})
    finally:
        server.shutdown()
        server.server_close()
    assert (status, body) == (302, None)
    assert seen == ["/usage"]
