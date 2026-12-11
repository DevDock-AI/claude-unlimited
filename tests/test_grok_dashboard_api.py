"""The daemon's JSON for Grok: the model map, settings, and the profile wire
format. The page (static/app.js) renders these; the keys are the contract."""
from test_dashboard_export_import_api import _request, running_server  # noqa: F401


def test_the_grok_model_map_is_served_with_defaults_and_dropdowns(running_server):
    base, csrf = running_server
    status, body = _request(f"{base}/api/grok/model-map")
    assert status == 200
    assert [r["claude_model"] for r in body["mapping"]] == [
        "claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
    assert body["mapping"][0]["model"] == "grok-4.7" and body["mapping"][0]["overridden"] is False
    assert body["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
    assert [m["id"] for m in body["selectable_models"]][0] == "grok-4.7"
    assert body["defaults"] == [{"claude_model": r["claude_model"], "model": r["default_model"],
                                 "effort": r["default_effort"]} for r in body["mapping"]]

    status, _ = _request(f"{base}/api/settings", "PATCH",
                         {"grok_model_parity": [{"claude_model": "claude-opus-5-5", "model": "grok-4.6", "effort": "xhigh"}]},
                         {"X-CSRF-Token": csrf})
    assert status == 200
    _, body = _request(f"{base}/api/grok/model-map")
    assert [(r["claude_model"], r["model"], r["reasoning_effort"], r["overridden"]) for r in body["mapping"]] == [
        ("claude-opus-5-5", "grok-4.6", "xhigh", True)]


def test_a_bad_grok_parity_is_refused_and_saves_nothing(running_server):
    base, csrf = running_server
    status, _ = _request(f"{base}/api/settings", "PATCH",
                         {"grok_model_parity": [{"claude_model": "claude-opus-5-5", "effort": "max"}]},
                         {"X-CSRF-Token": csrf})
    assert status == 400
    _, body = _request(f"{base}/api/settings")
    assert body["settings"]["grok_model_parity"] == []


def test_a_grok_profile_is_listed_with_its_kind_tier_and_overrides_and_never_a_credential(running_server):
    import claude_unlimited.profiles as profile_repo
    from claude_unlimited.openai_credential import StoredOpenAICredential, encode
    base, csrf = running_server
    cred = encode(StoredOpenAICredential(access_token="secret-access-token", refresh_token="secret-refresh",
                                         account_id="user-1", client_id="client-1"))
    profile_repo.create_profile(name="G", kind="grok", credential=cred, credential_already_encoded=True,
                                auth_mode="grok_subscription", account_uuid="user-1", plan="SuperGrok Lite",
                                codex_model="grok-4.6", codex_reasoning_effort="low")
    status, body = _request(f"{base}/api/profiles")
    assert status == 200
    [p] = body["profiles"]
    assert (p["kind"], p["auth_mode"], p["plan"], p["codex_model"], p["codex_reasoning_effort"]) == (
        "grok", "grok_subscription", "SuperGrok Lite", "grok-4.6", "low")
    assert {"usage_5h_percent", "usage_5h_resets_at", "usage_window_label", "state", "status_word"} <= set(p)
    assert "secret-access-token" not in str(body) and "secret-refresh" not in str(body)


def test_the_grok_cli_switch_is_a_setting_that_defaults_off(running_server):
    base, csrf = running_server
    _, body = _request(f"{base}/api/settings")
    assert body["settings"]["grok_cli_serving"] is False
    status, body = _request(f"{base}/api/settings", "PATCH", {"grok_cli_serving": True}, {"X-CSRF-Token": csrf})
    assert status == 200 and body["settings"]["grok_cli_serving"] is True
    status, _ = _request(f"{base}/api/settings", "PATCH", {"grok_cli_serving": "yes"}, {"X-CSRF-Token": csrf})
    assert status == 400
