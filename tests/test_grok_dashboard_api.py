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
