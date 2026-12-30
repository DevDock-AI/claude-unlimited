"""A refreshed login the keystore refuses must not cost the account."""

import subprocess
import time

import pytest

from claude_unlimited import (activity, oauth_credential, oauth_login, openai_bridge, openai_credential, openai_login,
                              unsaved_credentials)
from claude_unlimited import gateway as gateway_module
from claude_unlimited import profiles as profile_repo
from claude_unlimited.config import Profile


@pytest.fixture
def keystore(monkeypatch):
    """A keystore whose writes fail while `locked`; time to retry is always due."""
    state = {"locked": True, "blob": None}

    def save(profile_id, blob):
        if state["locked"]:
            raise subprocess.CalledProcessError(36, ["security", "SECRET-IN-COMMAND"])
        state["blob"] = blob

    monkeypatch.setattr(profile_repo, "update_credential_raw", save)
    monkeypatch.setattr(profile_repo, "update_credential", lambda pid, token, **kw: save(pid, oauth_credential.encode(
        oauth_credential.StoredOAuthCredential(access_token=token, **kw))))
    monkeypatch.setattr(unsaved_credentials, "SAVE_RETRY_SECONDS", 0.0)
    state["log"] = []
    monkeypatch.setattr(activity, "record", lambda *a, **k: state["log"].append((a, k)))
    return state


@pytest.mark.parametrize("kind,mode", [("codex", "chatgpt_subscription"), ("grok", "grok_subscription")])
def test_codex_and_grok_keep_refreshing_through_a_locked_keystore(keystore, monkeypatch, kind, mode):
    spent = []

    def refresh(cred):
        assert cred.refresh_token not in spent, "a spent refresh token was replayed"
        spent.append(cred.refresh_token)
        n = len(spent)
        return openai_login.RefreshedTokens(access_token=f"a{n}", refresh_token=f"r{n}", id_token=None,
                                            expires_in=1)   # already due again
    import dataclasses
    from claude_unlimited import responses_backend
    backend = dataclasses.replace(responses_backend.get(kind), refresh=refresh)
    monkeypatch.setattr(responses_backend, "get", lambda k: backend)
    for name in ("_refresh_not_before",):
        monkeypatch.setattr(openai_bridge, name, {})
    monkeypatch.setattr(openai_bridge, "_REFRESH_CHECK_COOLDOWN_SECONDS", 0.0)

    profile = Profile(id="p", name="P", kind=kind, auth_mode=mode)
    stored = openai_credential.StoredOpenAICredential(access_token="a0", refresh_token="r0", account_id="acct",
                                                      expires_at=time.time())
    # The keystore keeps returning the first login; two refreshes in a row work.
    assert openai_bridge._refresh_if_needed(profile, stored).access_token == "a1"
    assert openai_bridge._refresh_if_needed(profile, stored).access_token == "a2"
    assert spent == ["r0", "r1"]

    keystore["locked"] = False
    assert openai_bridge.latest_credential("p", stored).refresh_token == "r2"
    saved = openai_credential.decode(keystore["blob"])
    assert saved.refresh_token == "r2"
    assert openai_bridge.latest_credential("p", saved) == saved
    assert "SECRET-IN-COMMAND" not in repr(keystore["log"])


def test_claude_keeps_its_refreshed_login_through_a_locked_keystore(keystore, monkeypatch):
    calls = []

    def refresh(self, profile_id, refresh_token, **kw):
        calls.append(refresh_token)
        return oauth_login.LoginTokens(access_token="new-access", refresh_token="r1",
                                       expires_at=int(time.time() * 1000) + 8 * 3600_000)
    monkeypatch.setattr(gateway_module.Gateway, "_try_refresh", refresh)
    gateway = gateway_module.Gateway()
    profile = Profile(id="p", name="P", kind="oauth", auth_mode="subscription")
    stored = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token="old-access", refresh_token="r0", expires_at=1))
    assert gateway._maybe_refresh_credential(profile, stored) == "new-access"
    assert gateway._maybe_refresh_credential(profile, stored) == "new-access"
    assert calls == ["r0"]
    keystore["locked"] = False
    gateway._maybe_refresh_credential(profile, stored)
    assert oauth_credential.decode(keystore["blob"]).refresh_token == "r1"
    assert "SECRET-IN-COMMAND" not in repr(keystore["log"])


def _refuse():
    raise RuntimeError("locked")


def _hold(profile_id, spent, blob):
    unsaved_credentials.store(profile_id, "P", spent, blob, _refuse)


def test_a_later_save_that_works_drops_the_held_login(keystore):
    # A provider that does not rotate: same refresh token before and after.
    _hold("p", "r0", "older")
    unsaved_credentials.store("p", "P", "r0", "newer", lambda: None)
    assert unsaved_credentials.newer_than("p", "r0", lambda *a: pytest.fail("wrote a stale login back")) is None


def test_a_slow_retry_never_lands_on_top_of_a_newer_login(keystore):
    import threading
    _hold("p", "r0", "h1")
    written, retrying, release = [], threading.Event(), threading.Event()

    def slow_save(profile_id, blob):
        retrying.set()
        release.wait(5)
        written.append(blob)
    retry = threading.Thread(target=unsaved_credentials.newer_than, args=("p", "r0", slow_save))
    retry.start()
    assert retrying.wait(5)
    newer = threading.Thread(target=unsaved_credentials.store,
                             args=("p", "P", "r1", "h2", lambda: written.append("h2")))
    newer.start()
    release.set()
    retry.join(5), newer.join(5)
    assert written == ["h1", "h2"]


def test_the_activity_line_names_the_stores_own_error(keystore):
    # profiles.py wraps it, and the wrapper's name says nothing about the store.
    def wrapped():
        try:
            _refuse()
        except RuntimeError as exc:
            raise profile_repo.ProfileRepositoryError("could not store") from exc
    unsaved_credentials.store("p", "P", "r0", "h1", wrapped)
    assert "(RuntimeError)" in keystore["log"][0][1]["meta"]


def test_the_failure_is_announced_once(keystore, monkeypatch):
    from claude_unlimited import notifications
    sent = []
    monkeypatch.setattr(notifications, "notify_if_enabled", lambda *a, **k: sent.append(a))
    _hold("p", "r0", "h1")
    _hold("p", "r1", "h2")
    assert len(sent) == 1
    unsaved_credentials.forget("p")
    assert unsaved_credentials.newer_than("p", "r0", lambda *a: None) is None


def test_a_new_login_wins_over_a_held_one(keystore):
    _hold("p", "r0", "held")
    assert unsaved_credentials.newer_than("p", "brand-new", lambda *a: pytest.fail("must not save")) is None
    assert unsaved_credentials.newer_than("p", "r0", lambda *a: None) is None


def test_a_failed_macos_save_never_carries_the_token(monkeypatch, tmp_path):
    pytest.importorskip("fcntl")   # the Keychain backend does not load on Windows
    from claude_unlimited.secret_store import macos_keychain

    def refuse(argv, **kw):
        raise subprocess.CalledProcessError(36, argv)
    monkeypatch.setattr(macos_keychain.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(macos_keychain.subprocess, "run", refuse)
    with pytest.raises(subprocess.CalledProcessError) as caught:
        macos_keychain.set_token("p", "synthetic-secret")
    assert "synthetic-secret" not in str(caught.value) + repr(caught.value.cmd)
