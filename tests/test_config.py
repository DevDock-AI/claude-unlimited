import json

import pytest

from claude_unlimited.config import Pool, Profile, save_pool, load_pool, DEFAULT_SWITCH_THRESHOLD, CONFIG_FILE


def test_profile_defaults():
    p = Profile(id="a", name="Personal Max")
    assert p.kind == "oauth"
    assert p.switch_threshold == DEFAULT_SWITCH_THRESHOLD
    assert p.enabled is True
    assert p.automatic is False


def test_unified_api_kind_has_no_gateway_split():
    # There is deliberately no "gateway" kind — an API-kind Profile pointed at
    # a custom base_url IS the gateway case.
    p = Profile(id="g", name="Team Gateway", kind="api", base_url="https://gateway.example/v1")
    assert p.kind == "api"


def test_pool_enabled_profiles_filters_disabled():
    pool = Pool(profiles=[
        Profile(id="a", name="A", enabled=True),
        Profile(id="b", name="B", enabled=False),
    ])
    assert [p.id for p in pool.enabled_profiles()] == ["a"]


def test_pool_get_by_id():
    pool = Pool(profiles=[Profile(id="a", name="A"), Profile(id="b", name="B")])
    assert pool.get("b").name == "B"
    assert pool.get("missing") is None


def test_save_and_load_pool_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")

    pool = Pool(profiles=[
        Profile(id="a", name="Personal Max", kind="oauth", priority=1, switch_threshold=98.0, automatic=True,
                account_uuid="uuid-a", plan="max"),
        Profile(id="b", name="Team Gateway", kind="api", base_url="https://gw.example", priority=4,
                monthly_budget_cap=50.0, token_threshold=250000, tag_color="#43C6FF"),
    ])
    save_pool(pool)

    loaded = load_pool()
    assert [p.id for p in loaded.profiles] == ["a", "b"]
    assert loaded.profiles[1].monthly_budget_cap == 50.0
    assert loaded.profiles[1].tag_color == "#43C6FF"
    # Full dataclass equality, not spot-checked fields: load_pool() rebuilds
    # Profile field-by-field, so a field added to Profile but not to that
    # reconstruction would silently reset to its default on every load.
    assert loaded.profiles[0] == pool.profiles[0]
    assert loaded.profiles[1] == pool.profiles[1]


def test_save_pool_writes_atomically_no_leftover_tmp_file(tmp_path, monkeypatch):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", cfg_file)

    save_pool(Pool(profiles=[Profile(id="a", name="A")]))

    assert cfg_file.exists()
    assert not (tmp_path / "config.json.tmp").exists()
    data = json.loads(cfg_file.read_text())
    assert data["profiles"][0]["id"] == "a"


def test_a_save_keeps_the_settings_of_a_newer_version(tmp_path, monkeypatch):
    # Going back to an older version must not cost what the newer one saved:
    # the first token refresh rewrites the file, with no user involved.
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", cfg_file)
    save_pool(Pool(profiles=[Profile(id="a", name="A"), Profile(id="b", name="B")]))
    newer = json.loads(cfg_file.read_text())
    newer["pool_groups"] = [{"name": "work"}]
    newer["settings"]["quiet_hours"] = "22-06"
    newer["profiles"][0]["region"] = "eu"
    newer["profiles"][1]["region"] = "us"
    cfg_file.write_text(json.dumps(newer))

    pool = load_pool()
    pool.settings.language = "de"
    pool.profiles = [pool.get("b"), Profile(id="c", name="C")]
    save_pool(pool)

    saved = json.loads(cfg_file.read_text())
    assert saved["pool_groups"] == [{"name": "work"}]
    assert (saved["settings"]["quiet_hours"], saved["settings"]["language"]) == ("22-06", "de")
    # Each Profile keeps its own; a deleted one takes its key with it.
    assert [(p["id"], p.get("region")) for p in saved["profiles"]] == [("b", "us"), ("c", None)]


@pytest.mark.parametrize("text", ["", "[]", '{"profiles": {}, "settings": []}', '{"profiles": [1, {"name": "x"}, {"id": []}]}'])
def test_a_save_over_a_damaged_file_writes_what_it_was_given(tmp_path, monkeypatch, text):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    (tmp_path / "config.json").write_text(text)
    save_pool(Pool(profiles=[Profile(id="a", name="A")]))
    assert [p.id for p in load_pool().profiles] == ["a"]


def test_a_retired_codex_effort_in_a_saved_config_loads_as_its_equivalent(tmp_path, monkeypatch):
    # Issue #8: "ultra" was offered once and the backend now refuses it. A
    # config saved back then must neither send it nor fail to save again.
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    (tmp_path / "config.json").write_text(json.dumps({
        "profiles": [{"id": "c", "name": "C", "kind": "codex", "codex_reasoning_effort": "ultra"}],
        "settings": {"model_parity": [{"claude_model": "claude-opus-5-5", "model": "gpt-5.6-terra",
                                       "effort": "ultra"}]},
    }))
    pool = load_pool()
    assert pool.profiles[0].codex_reasoning_effort == "max"
    assert pool.settings.model_parity[0]["effort"] == "max"
