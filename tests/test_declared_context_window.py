"""An api Profile that declares its model server's context_window and
max_output_tokens: the capacity guard sizes it (docs/adr/0009), and every
request to it is clamped to the reply cap."""

import json
import math

import pytest

import claude_unlimited.gateway as gateway_module
import claude_unlimited.profiles as profile_repo
from claude_unlimited import activity, config, daemon, export_import, gpt_windows
from claude_unlimited.config import Pool, Profile, load_pool, save_pool
from claude_unlimited.gateway import Gateway
from claude_unlimited.proxy import build_upstream_request
from claude_unlimited.upstream import UpstreamResponse

SERVER_URL = "http://model.test"


class FakeSecretStore:
    def __init__(self):
        self.tokens = {"s": "test-key-server", "a": "test-key-claude"}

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
                  automatic=True, enabled=True, context_window=32768, max_output_tokens=4096)
    fields.update(overrides)
    return Profile(**fields)


def _claude() -> Profile:
    return Profile(id="a", name="Claude", kind="oauth", priority=2, automatic=True, enabled=True)


def _body(tokens: int = 1, max_tokens: int = 32000) -> bytes:
    return json.dumps({"model": "claude-opus-5", "max_tokens": max_tokens, "stream": True,
                       "messages": [{"role": "user", "content": "x" * (tokens * 3)}]}).encode()


class _Conn:
    def close(self):
        pass


def _recording_transport(sent: list):
    def transport(req):
        sent.append((req.url, json.loads(req.body)))
        return UpstreamResponse(status=200, headers={}, body_chunks=iter([b"ok"]), connection=_Conn())
    return transport


def _drain(result):
    if result.body_chunks:
        list(result.body_chunks)
    return result


def _activity_lines():
    return [f"{e.text} | {e.meta or ''}" for e in activity.list_events(limit=200)]


# The budget for _server(): the guard's headroom factor, less the reply cap.
SERVER_BUDGET = math.floor(32768 * gpt_windows.CODEX_BACKEND_EFFECTIVE) - 4096


def test_the_budget_keeps_the_reply_cap_free_and_falls_back_to_the_default_reserve():
    assert gpt_windows.declared_window(None, 32768, 4096).budget == SERVER_BUDGET
    assert gpt_windows.declared_window(None, 131072).budget == gpt_windows.budget_for(131072)
    info = gpt_windows.declared_window("served-model", 131072, 8192)
    assert (info.backend, info.window, info.assumed) == (gpt_windows.BACKEND_DECLARED, 131072, False)


def test_a_turn_the_declared_window_cannot_hold_goes_to_another_account(store):
    """Far below the codex byte floor, but over this server's window: the
    turn is sized anyway and served by the Claude account, and the server
    never receives it."""
    save_pool(Pool(profiles=[_server(), _claude()]))
    sent = []
    gw = Gateway(transport=_recording_transport(sent))

    assert _drain(gw.handle("POST", "/v1/messages", {}, _body())).profile_id == "s"
    big = _body(tokens=30_000)
    assert len(big) < gpt_windows.CERTAINLY_FITS_BYTES
    result = _drain(gw.handle("POST", "/v1/messages", {}, big))

    assert result.status == 200 and result.profile_id == "a"
    assert [url.startswith(SERVER_URL) for url, _ in sent] == [True, False]
    assert any("Server cannot hold this conversation — handed over to Claude" in line
               for line in _activity_lines()), _activity_lines()


def test_when_nothing_else_can_take_it_claude_code_gets_the_prompt_too_long(store):
    save_pool(Pool(profiles=[_server()]))
    sent = []
    gw = Gateway(transport=_recording_transport(sent))
    big = _body(tokens=30_000)

    result = gw.handle("POST", "/v1/messages", {}, big)

    estimate = gpt_windows.estimate_input_tokens(big, json.loads(big))
    assert result.status == 400 and result.error == "request_exceeds_every_window"
    assert result.error_detail == f"prompt is too long: {estimate} tokens > {SERVER_BUDGET} maximum"
    assert sent == []
    # The Profile is untouched: a turn that fits is served on it.
    assert _drain(gw.handle("POST", "/v1/messages", {}, _body())).profile_id == "s"


def test_a_body_under_the_servers_own_floor_is_not_parsed(store, monkeypatch):
    save_pool(Pool(profiles=[_server()]))
    floor = gpt_windows.certainly_fits_bytes(SERVER_BUDGET)
    body = _body(tokens=1_000)
    assert len(body) < floor

    def no_parse(body):
        raise AssertionError("a body under the floor must not be parsed")

    monkeypatch.setattr(gateway_module, "_parsed_request", no_parse)
    assert gateway_module._request_guard(body, None, load_pool()) is None


def test_an_api_profile_without_a_declared_window_is_never_sized(store):
    save_pool(Pool(profiles=[_server(context_window=None, max_output_tokens=None), _claude()]))
    sent = []
    gw = Gateway(transport=_recording_transport(sent))
    big = _body(tokens=400_000)

    assert gateway_module._request_guard(big, None, load_pool()) is None
    assert _drain(gw.handle("POST", "/v1/messages", {}, big)).profile_id == "s"
    assert sent[0][1]["max_tokens"] == 32000


def test_the_server_receives_max_tokens_clamped_to_its_cap(store):
    save_pool(Pool(profiles=[_server()]))
    sent = []
    gw = Gateway(transport=_recording_transport(sent))

    _drain(gw.handle("POST", "/v1/messages", {}, _body(max_tokens=32000)))

    assert sent[0][1]["max_tokens"] == 4096


@pytest.mark.parametrize("cap, asked, kept", [
    (4096, 16000, 2048),
    (16384, 16000, 8192),   # already below the cap, but it would leave the answer 384 tokens
    (16384, 31999, 8192),
    (16384, 4000, 4000),
    (2048, 16000, 1024),    # the API's minimum
    (2047, 16000, None),
    (1024, 1024, None),
])
def test_a_lowered_reply_keeps_half_of_it_free_of_thinking(cap, asked, kept):
    body = json.dumps({"model": "m", "max_tokens": 32000,
                       "thinking": {"type": "enabled", "budget_tokens": asked},
                       "messages": [{"role": "user", "content": "hi"}]}).encode()
    req = build_upstream_request(_server(max_output_tokens=cap), "test-key-server", "POST", "/v1/messages", {}, body)
    sent = json.loads(req.body)
    assert sent["max_tokens"] == cap
    assert sent.get("thinking") == (None if kept is None else {"type": "enabled", "budget_tokens": kept})
    assert req.headers["Content-Length"] == str(len(req.body))


def test_the_clamp_keeps_thinking_without_a_budget_and_leaves_smaller_requests_alone():
    profile = _server()
    adaptive = json.dumps({"model": "m", "max_tokens": 32000, "thinking": {"type": "adaptive"},
                           "messages": [{"role": "user", "content": "hi"}]}).encode()
    sent = json.loads(build_upstream_request(profile, "test-key-server", "POST", "/v1/messages", {}, adaptive).body)
    assert sent["max_tokens"] == 4096 and sent["thinking"] == {"type": "adaptive"}

    small = _body(max_tokens=1024)
    assert build_upstream_request(profile, "test-key-server", "POST", "/v1/messages", {}, small).body is small
    unset = _server(max_output_tokens=None)
    big = _body(max_tokens=64000)
    assert build_upstream_request(unset, "test-key-server", "POST", "/v1/messages", {}, big).body is big


def test_the_fields_are_saved_validated_and_cleared(store):
    p = profile_repo.create_profile(name="Server", kind="api", credential="test-key-1234",
                                    base_url=SERVER_URL, context_window=65536, max_output_tokens=8192)
    stored = load_pool().get(p.id)
    assert (stored.context_window, stored.max_output_tokens) == (65536, 8192)

    for bad in ({"context_window": "65536"}, {"context_window": True}, {"context_window": 0},
                {"max_output_tokens": 1.5}, {"max_output_tokens": -1}):
        with pytest.raises(profile_repo.ValidationError):
            profile_repo.update_profile(p.id, **bad)

    updated = profile_repo.update_profile(p.id, context_window=None, max_output_tokens=None)
    assert (updated.context_window, updated.max_output_tokens) == (None, None)


def test_a_window_with_too_little_room_left_for_the_prompt_is_refused(store):
    """35791 less the default reserve leaves 2001: more than nothing, and
    still less than Claude Code's own instructions take."""
    for window, cap in ((8192, None), (35791, None), (16384, 8192)):
        with pytest.raises(profile_repo.ValidationError, match="too little room for the prompt"):
            profile_repo.create_profile(name="Small", kind="api", credential="test-key-1234",
                                        base_url=SERVER_URL, context_window=window, max_output_tokens=cap)
    p = profile_repo.create_profile(name="Small", kind="api", credential="test-key-1234",
                                    base_url=SERVER_URL, context_window=16384, max_output_tokens=4096)
    with pytest.raises(profile_repo.ValidationError, match="too little room for the prompt"):
        profile_repo.update_profile(p.id, max_output_tokens=None)


def test_the_fields_belong_to_api_profiles_only(store):
    with pytest.raises(profile_repo.ValidationError, match="API profiles only"):
        profile_repo.create_profile(name="Sub", kind="oauth", credential="test-key-1234",
                                    account_uuid="u1", context_window=200000)


def test_a_hand_edited_value_of_the_wrong_type_loads_as_unset():
    save_pool(Pool(profiles=[_server()]))
    data = json.loads(config.CONFIG_FILE.read_text())
    data["profiles"][0].update(context_window="big", max_output_tokens=-5)
    config.CONFIG_FILE.write_text(json.dumps(data))
    loaded = load_pool().get("s")
    assert (loaded.context_window, loaded.max_output_tokens) == (None, None)


def _on_another_kind(kind: str) -> Profile:
    auth_mode = "chatgpt_subscription" if kind == "codex" else "api_key"
    return _server(kind=kind, auth_mode=auth_mode, base_url=None)


@pytest.mark.parametrize("kind", ["oauth", "codex"])
def test_limits_hand_edited_onto_another_kind_do_not_lock_it(store, kind):
    """The dialog does not show the fields for these kinds, so they could not
    be cleared there while every edit was refused because of them."""
    save_pool(Pool(profiles=[_on_another_kind(kind)]))

    loaded = load_pool().get("s")
    renamed = profile_repo.update_profile("s", name="Renamed")

    assert (loaded.context_window, loaded.max_output_tokens) == (None, None)
    assert renamed.name == "Renamed"
    saved = json.loads(config.CONFIG_FILE.read_text())["profiles"][0]
    assert (saved["context_window"], saved["max_output_tokens"]) == (None, None)


def test_a_hand_edited_window_with_no_usable_budget_is_not_enforced(store):
    save_pool(Pool(profiles=[_server(context_window=8192, max_output_tokens=None)]))
    sent = []
    gw = Gateway(transport=_recording_transport(sent))

    result = _drain(gw.handle("POST", "/v1/messages", {}, _body(tokens=5_000)))

    assert result.status == 200 and len(sent) == 1
    assert profile_repo.update_profile("s", name="Renamed").context_window is None


def test_every_window_that_loads_can_be_saved_again(store):
    """The load and the save share one minimum, on both sides of it: 10,000
    left for the prompt is kept, and 9,999 is not."""
    smallest = math.ceil((gpt_windows.MIN_DECLARED_BUDGET + 4096) / gpt_windows.CODEX_BACKEND_EFFECTIVE)
    kept = []
    for window in (smallest - 1, smallest):
        save_pool(Pool(profiles=[_server(context_window=window)]))
        kept.append(load_pool().get("s").context_window)
        assert profile_repo.update_profile("s", name=f"Renamed {window}").max_output_tokens == 4096
    assert kept == [None, smallest]


def test_the_guard_never_raises_when_a_floor_cannot_be_computed():
    broken = Pool(profiles=[_server(context_window="big")])
    assert gateway_module._request_guard(_body(tokens=30_000), None, broken) is None


def test_the_dashboard_sees_both_fields():
    wire = daemon._profile_to_public_dict(_server())
    assert (wire["context_window"], wire["max_output_tokens"]) == (32768, 4096)


def test_export_and_import_carry_both_fields(store):
    profile_repo.create_profile(name="Server", kind="api", credential="test-key-1234",
                                base_url=SERVER_URL, context_window=65536, max_output_tokens=8192)
    bundle = export_import.build_export_bundle(include_profiles=True, include_settings=False,
                                               include_activity=False, passphrase="a passphrase for tests")
    parsed = export_import.import_bundle(bundle, passphrase="a passphrase for tests")
    assert (parsed.profiles[0]["context_window"], parsed.profiles[0]["max_output_tokens"]) == (65536, 8192)

    export_import.apply_import(parsed, import_profiles=True, import_settings=False)
    imported = [p for p in load_pool().profiles if p.name == "Server"][-1]
    assert (imported.context_window, imported.max_output_tokens) == (65536, 8192)


@pytest.mark.parametrize("conflict_strategy", ["keep_existing", "use_imported"])
def test_an_import_brings_no_limit_a_save_would_refuse(store, conflict_strategy):
    """Both ways a bundle row is written: as a new Profile, and over the one
    that already holds the account."""
    if conflict_strategy == "use_imported":
        save_pool(Pool(profiles=[Profile(id="a", name="Old", kind="oauth", account_uuid="u1"),
                                 Profile(id="s", name="Old", kind="api", account_uuid="u2")]))
    rows = [
        {"name": "Claude", "kind": "oauth", "account_uuid": "u1", "context_window": 200000, "max_output_tokens": 8192},
        {"name": "Small", "kind": "api", "account_uuid": "u2", "context_window": 8192, "max_output_tokens": 4096},
        {"name": "Typed", "kind": "api", "context_window": "65536", "max_output_tokens": True},
    ]
    bundle = export_import.ParsedBundle(
        profiles=[{**row, "credential": "test-key-1234"} for row in rows], settings=None, activity=None)

    export_import.apply_import(bundle, import_profiles=True, import_settings=False,
                               conflict_strategy=conflict_strategy)

    written = {p["name"]: p for p in json.loads(config.CONFIG_FILE.read_text())["profiles"]}
    assert {name: (p["context_window"], p["max_output_tokens"]) for name, p in written.items()} == {
        "Claude": (None, None), "Small": (None, 4096), "Typed": (None, None)}
    for p in load_pool().profiles:
        profile_repo.update_profile(p.id, name=f"{p.name} renamed")
