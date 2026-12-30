import json
import os
import sys

import pytest

import claude_unlimited.cli as cli
import claude_unlimited.profiles as profile_repo
from claude_unlimited.config import Pool, Profile, load_pool, save_pool
from claude_unlimited.openai_credential import decode
from grok_fixtures import USER_ID, auth_entry, auth_json
from test_cli_add_account import FakeSecretStore


@pytest.fixture
def env(monkeypatch, tmp_path):
    store = FakeSecretStore()
    monkeypatch.setattr(profile_repo, "secret_store", store)
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(cli, "GROK_ACCOUNTS_DIR", tmp_path / "grok-accounts")
    monkeypatch.setattr(cli, "_prime_via_daemon", lambda profile_id: None)   # never the network
    monkeypatch.setattr(cli, "_banner", lambda: None)
    return store


def _fake_grok(monkeypatch, tmp_path, *, auth: str = None, exit_code: int = 0):
    """A `grok` executable on PATH that records how it was called and writes
    the given auth.json into whatever GROK_HOME it was handed."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "grok-calls.json"
    script = bindir / "grok.py"
    script.write_text(
        "import json, os, pathlib, sys\n"
        "home, auth = os.environ['GROK_HOME'], os.environ.get('FAKE_GROK_AUTH')\n"
        "pathlib.Path(os.environ['FAKE_GROK_LOG']).write_text(json.dumps({'args': ' '.join(sys.argv[1:]), 'home': home}))\n"
        "if auth:\n"
        "    pathlib.Path(home, 'auth.json').write_text(auth)\n"
        "sys.exit(int(os.environ['FAKE_GROK_EXIT']))\n")
    if os.name == "nt":
        (bindir / "grok.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher = bindir / "grok"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GROK_LOG", str(log))
    monkeypatch.setenv("FAKE_GROK_AUTH", auth if auth is not None else "")
    monkeypatch.setenv("FAKE_GROK_EXIT", str(exit_code))
    return log


def _leftovers(tmp_path):
    root = tmp_path / "grok-accounts"
    return list(root.iterdir()) if root.exists() else []


def test_add_grok_account_stores_the_login_and_leaves_no_plaintext(env, monkeypatch, tmp_path, capsys):
    log = _fake_grok(monkeypatch, tmp_path, auth=auth_json())
    assert cli.add_grok_account() == 0

    call = json.loads(log.read_text())
    assert call["args"] == "login --oauth"
    assert call["home"].startswith(str(tmp_path / "grok-accounts"))      # isolated, never ~/.grok
    assert not os.path.exists(call["home"]) and _leftovers(tmp_path) == []

    [profile] = load_pool().profiles
    assert (profile.kind, profile.auth_mode, profile.account_uuid, profile.name) == (
        "grok", "grok_subscription", USER_ID, "someone@example.test")
    cred = decode(env.get_token(profile.id))
    assert cred.account_id == USER_ID and cred.refresh_token == "refresh-synthetic" and cred.client_id
    assert "Added profile" in capsys.readouterr().out


def test_device_auth_is_passed_through(env, monkeypatch, tmp_path):
    log = _fake_grok(monkeypatch, tmp_path, auth=auth_json())
    assert cli.add_grok_account(device_auth=True) == 0
    assert json.loads(log.read_text())["args"] == "login --device-auth"


def test_adding_the_same_account_again_refreshes_it_in_place(env, monkeypatch, tmp_path, capsys):
    _fake_grok(monkeypatch, tmp_path, auth=auth_json())
    assert cli.add_grok_account() == 0
    monkeypatch.setenv("FAKE_GROK_AUTH", auth_json(refresh_token="refresh-newer"))
    assert cli.add_grok_account() == 0
    [profile] = load_pool().profiles
    assert decode(env.get_token(profile.id)).refresh_token == "refresh-newer"
    assert "Refreshed existing profile" in capsys.readouterr().out


def test_a_matching_id_on_another_kind_is_never_overwritten(env, monkeypatch, tmp_path):
    save_pool(Pool(profiles=[
        Profile(id="claude-1", name="Claude", kind="oauth", account_uuid=USER_ID),
        Profile(id="codex-1", name="Codex", kind="codex", auth_mode="chatgpt_subscription", account_uuid=USER_ID),
    ]))
    env.set_token("claude-1", "claude-credential")
    env.set_token("codex-1", "codex-credential")
    _fake_grok(monkeypatch, tmp_path, auth=auth_json())
    assert cli.add_grok_account() == 0
    profiles = {p.id: p for p in load_pool().profiles}
    assert len(profiles) == 3 and [p.kind for p in profiles.values()].count("grok") == 1
    assert env.get_token("claude-1") == "claude-credential" and env.get_token("codex-1") == "codex-credential"


@pytest.mark.parametrize("auth", [
    "not json", "{}", json.dumps({"a": auth_entry(), "b": auth_entry()}), json.dumps({"k": auth_entry(user_id="")}),
    "",   # `grok login` exited 0 but wrote nothing
])
def test_a_malformed_auth_json_fails_cleanly_and_removes_the_directory(env, monkeypatch, tmp_path, auth, capsys):
    _fake_grok(monkeypatch, tmp_path, auth=auth)
    assert cli.add_grok_account() == 1
    assert load_pool().profiles == [] and _leftovers(tmp_path) == []
    assert "could not read" in capsys.readouterr().err


def test_a_failed_login_fails_cleanly_and_removes_the_directory(env, monkeypatch, tmp_path, capsys):
    _fake_grok(monkeypatch, tmp_path, auth=auth_json(), exit_code=3)   # wrote a token, then failed
    assert cli.add_grok_account() == 1
    assert load_pool().profiles == [] and _leftovers(tmp_path) == []
    assert "did not complete" in capsys.readouterr().err


def test_without_the_grok_cli_it_points_at_the_install(env, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    assert cli.add_grok_account() == 1
    assert "Install Grok Build" in capsys.readouterr().err and _leftovers(tmp_path) == []


def test_a_login_left_by_a_killed_run_is_swept_but_not_one_in_progress(tmp_path):
    from claude_unlimited import grok_cli
    root, outside = tmp_path / "grok-accounts", tmp_path / "outside"
    for d in (root / "old", root / "current", outside):
        d.mkdir(parents=True)
        (d / "auth.json").write_text("synthetic")
    (root / "link").symlink_to(outside)
    now = (root / "current").stat().st_mtime
    os.utime(root / "old", (now - 7200, now - 7200))
    os.utime(outside, (now - 7200, now - 7200))
    grok_cli.sweep_login_dirs(root, now=now)
    assert sorted(p.name for p in root.iterdir()) == ["current", "link"]
    assert (outside / "auth.json").exists()
    grok_cli.sweep_login_dirs(tmp_path / "missing")   # nothing there is fine
