"""Existing user data keeps loading after the Grok kind, and a Grok profile
survives config and export round trips."""
import json

import pytest

import claude_unlimited.activity as activity
import claude_unlimited.export_import as ei
import claude_unlimited.profiles as profile_repo
from claude_unlimited import config
from claude_unlimited.config import Pool, Profile, load_pool, save_pool
from test_export_import import FakeSecretStore

# A config.json as 1.6.1 wrote it: a codex profile, no grok fields anywhere.
LEGACY_CONFIG = {
    "profiles": [
        {"id": "c1", "name": "ChatGPT", "kind": "codex", "auth_mode": "chatgpt_subscription",
         "priority": 2, "switch_threshold": 95.0, "enabled": True, "automatic": True,
         "account_uuid": "acct-1", "plan": "plus", "codex_home": None, "codex_model": "gpt-6-luna",
         "codex_reasoning_effort": "ultra"},
        {"id": "o1", "name": "Claude", "kind": "oauth", "account_uuid": "u-1", "plan": "max"},
    ],
    "shared_claude_dir": "/x",
    "settings": {"language": "de", "model_parity": {"claude-opus-5-5": {"model": "gpt-6.1-sol", "effort": "ultra"}},
                 "codex_cli_serving": True},
}


@pytest.fixture
def env(monkeypatch, tmp_path):
    store = FakeSecretStore()
    monkeypatch.setattr(profile_repo, "secret_store", store)
    monkeypatch.setattr(ei, "secret_store", store)
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(activity, "APP_DIR", tmp_path)
    monkeypatch.setattr(activity, "ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(ei, "activity_module", activity)
    return store


def test_a_config_written_before_grok_loads_unchanged(env, tmp_path):
    (tmp_path / "config.json").write_text(json.dumps(LEGACY_CONFIG))
    pool = load_pool()
    codex, claude = pool.profiles
    assert (codex.kind, codex.codex_model, codex.codex_reasoning_effort) == ("codex", "gpt-6-luna", "max")   # retired effort upgraded
    assert claude.kind == "oauth" and claude.plan == "max"
    assert pool.settings.language == "de" and pool.settings.codex_cli_serving is True
    assert pool.settings.model_parity["claude-opus-5-5"]["effort"] == "max"
    assert pool.settings.grok_model_parity == []          # the new field defaults, not an error


def test_a_grok_profile_and_settings_survive_save_and_load(env):
    pool = Pool(profiles=[Profile(id="g1", name="Grok", kind="grok", auth_mode="grok_subscription",
                                  account_uuid="user-1", plan="SuperGrok Lite", codex_model="grok-4.6",
                                  codex_reasoning_effort="high")])
    pool.settings.grok_model_parity = [{"claude_model": "claude-opus-5-5", "model": "grok-4.7", "effort": "high"}]
    save_pool(pool)
    loaded = load_pool()
    assert loaded.profiles[0] == pool.profiles[0]
    assert loaded.settings.grok_model_parity == pool.settings.grok_model_parity


def test_a_garbled_grok_setting_in_the_file_reads_as_the_default(env, tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"profiles": [], "settings": {"grok_model_parity": "oops"}}))
    assert load_pool().settings.grok_model_parity == []


def test_a_grok_profile_exports_and_imports_with_its_overrides(env):
    profile = profile_repo.create_profile(
        name="Grok", kind="grok", credential='{"access_token": "a-long-enough-token"}', credential_already_encoded=True,
        auth_mode="grok_subscription", account_uuid="user-1", plan="SuperGrok Lite",
        codex_model="grok-4.6", codex_reasoning_effort="low")
    bundle = ei.build_export_bundle(include_profiles=True, include_settings=True, include_activity=False, passphrase="pw")
    save_pool(Pool(profiles=[]))
    parsed = ei.import_bundle(bundle, passphrase="pw")
    assert ei.apply_import(parsed, import_profiles=True, import_settings=True)["profiles_added"] == 1
    [restored] = load_pool().profiles
    assert (restored.kind, restored.auth_mode, restored.account_uuid, restored.plan) == (
        "grok", "grok_subscription", "user-1", "SuperGrok Lite")
    assert (restored.codex_model, restored.codex_reasoning_effort) == ("grok-4.6", "low")
    assert env.get_token(restored.id) == '{"access_token": "a-long-enough-token"}'


def test_a_bundle_from_before_grok_still_imports(env):
    parsed = ei.ParsedBundle(profiles=[{
        "name": "Old codex", "kind": "codex", "base_url": None, "auth_mode": "chatgpt_subscription",
        "priority": 1, "switch_threshold": 98.0, "enabled": True, "automatic": True, "default_model": None,
        "monthly_budget_cap": None, "tag_color": None, "account_uuid": "acct-9", "credential": "cred-long-enough"}],
        settings={"language": "es"}, activity=None)
    assert ei.apply_import(parsed, import_profiles=True, import_settings=True)["profiles_added"] == 1
    assert load_pool().profiles[0].kind == "codex" and load_pool().settings.language == "es"


def test_a_grok_kind_needs_a_known_auth_mode_like_codex():
    with pytest.raises(profile_repo.ValidationError):
        profile_repo.create_profile(name="G", kind="grok", credential="x" * 12, auth_mode="oidc")


def test_the_dedupe_lookup_can_be_scoped_to_one_kind(env):
    save_pool(Pool(profiles=[Profile(id="a", name="A", kind="oauth", account_uuid="same"),
                             Profile(id="b", name="B", kind="grok", account_uuid="same")]))
    assert profile_repo.find_by_account_uuid("same", kind="grok").id == "b"
    assert profile_repo.find_by_account_uuid("same", kind="codex") is None
    assert profile_repo.find_by_account_uuid("same").id == "a"       # unscoped: the existing behaviour
