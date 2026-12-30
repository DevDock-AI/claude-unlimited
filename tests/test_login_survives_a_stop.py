"""A login the provider has just renewed must survive a stop of the daemon:
the one it replaces is dead."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from claude_unlimited import activity, daemon, gateway, oauth_login, openai_bridge, unsaved_credentials, updater
from claude_unlimited import profiles as profile_repo
from claude_unlimited.config import Settings

# A daemon of its own process. The provider takes a second to answer a refresh;
# the keystore is a file, which refuses the first argv[3] saves.
CHILD = """
import signal, sys, threading, time
from pathlib import Path
import claude_unlimited.daemon as d
from claude_unlimited import oauth_credential, oauth_login, openai_bridge, openai_credential, openai_login
from claude_unlimited import profiles, responses_backend
from claude_unlimited.config import Profile
from claude_unlimited.gateway import ProfileRuntime, ProfileState

signal.signal(signal.SIGINT, signal.default_int_handler)   # ignored when the suite runs in the background
folder, kind, refusals = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
store = folder / "store"

def save(profile_id, blob):
    global refusals
    if refusals:
        refusals -= 1
        (folder / "refused").write_text("")
        raise RuntimeError("locked")
    store.write_text(blob)

def answer(*args, **kwargs):
    (folder / "asked").write_text("")
    time.sleep(1)
    if kind != "codex":
        return oauth_login.LoginTokens("a1" * 40, "r1", int(time.time() * 1000) + 8 * 3600_000)
    return openai_login.RefreshedTokens(access_token="a1", refresh_token="r1", id_token=None, expires_in=8 * 3600)

profiles.secret_store.set_token = save
profiles.secret_store.get_token = lambda profile_id: store.read_text()
oauth_login.refresh_access_token = openai_login.refresh_access_token = answer
d.hud.keep_installed = lambda *a: None
d.updater.ensure_cli_aliases = lambda: None

if kind != "codex":
    profile = Profile(id="p", name="Work", kind="oauth", auth_mode="subscription")
    store.write_text(oauth_credential.encode(oauth_credential.StoredOAuthCredential("a0", "r0", 1)))
    idle = ProfileRuntime(profile_id="p", priority=1, switch_threshold=90, automatic=True, state=ProfileState.ELIGIBLE)
    use = {"oauth": lambda: d._gateway._maybe_refresh_credential(profile, store.read_text()),
           "oauth, no request": lambda: d._gateway._maybe_check_oauth_credential(profile, idle)}[kind]
else:
    profile = Profile(id="p", name="Work", kind="codex", auth_mode="chatgpt_subscription")
    store.write_text(openai_credential.encode(openai_credential.StoredOpenAICredential("a0", "r0", None, None, expires_at=1)))
    use = lambda: openai_bridge._refresh_if_needed(profile, openai_credential.decode(store.read_text()))
serve = d._DaemonHTTPServer.serve_forever

def serve_and_use(self):
    threading.Thread(target=use, daemon=True).start()
    serve(self)

d._DaemonHTTPServer.serve_forever = serve_and_use
d.run_foreground(port=0)
"""


def _wait_for(condition, seconds=30):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


@pytest.fixture
def start(tmp_path):
    started = []

    def run(kind, refusals=0):
        started.append(subprocess.Popen([sys.executable, "-c", CHILD, str(tmp_path), kind, str(refusals)],
                                        env={**os.environ, "HOME": str(tmp_path)}, stdout=subprocess.DEVNULL))
        return started[0]
    yield run
    for proc in started:
        proc.kill()
        proc.wait()


posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows ends the process at once, without a signal")


def _stored(tmp_path):
    return json.loads((tmp_path / "store").read_text())["refresh_token"]


@posix_only
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("kind", ["oauth", "oauth, no request", "codex"])
def test_a_stop_waits_for_the_answer_to_a_refresh(start, tmp_path, kind, sig):
    proc = start(kind)
    _wait_for((tmp_path / "asked").exists)
    proc.send_signal(sig)
    status = proc.wait(timeout=20)
    assert _stored(tmp_path) == "r1"
    assert status == 0


@posix_only
def test_a_stop_tries_a_failed_save_again(start, tmp_path):
    proc = start("oauth", refusals=1)
    _wait_for((tmp_path / "refused").exists)
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=20)
    assert _stored(tmp_path) == "r1"


@posix_only
def test_a_second_ctrl_c_ends_the_wait_for_answers_but_not_for_a_login(start, tmp_path):
    proc = start("oauth")
    _wait_for((tmp_path / "asked").exists)
    while proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        time.sleep(0.2)
    assert _stored(tmp_path) == "r1"


@pytest.fixture
def held(monkeypatch):
    """The account Work's login r1 is held; the keystore has r0, and takes a
    save once `locked` is off."""
    def save(profile_id, blob):
        if state.locked:
            raise RuntimeError("locked")
        state.stored = blob
    state = SimpleNamespace(locked=True, stored='{"access_token": "a0", "refresh_token": "r0"}')
    monkeypatch.setattr(profile_repo, "secret_store", SimpleNamespace(
        get_token=lambda profile_id: state.stored, set_token=save, delete_token=lambda profile_id: None))
    unsaved_credentials.store("p", "Work", "r0", '{"access_token": "a1", "refresh_token": "r1"}',
                              lambda: save("p", ""))
    return state


@pytest.fixture
def server():
    server = daemon.make_server(host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _press(url):
    request = urllib.request.Request(url, data=b'{"force": true}', headers={"X-CSRF-Token": daemon._CSRF_TOKEN})
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as answer:
        return answer.code, json.load(answer)


@pytest.mark.parametrize("path", ["/api/process/restart", "/api/update/install"])
def test_the_dashboard_does_not_restart_an_account_into_a_new_login(server, monkeypatch, held, path):
    restarts = []
    monkeypatch.setattr(daemon.daemon_installer, "status", lambda: {"installed": True, "running": True, "pid": 1})
    monkeypatch.setattr(daemon.daemon_installer, "start", lambda: restarts.append(1))
    monkeypatch.setattr(updater, "run_update_cycle", lambda *a, **k: updater.UpdateOutcome(
        release=updater.Release(version="9.9.9", tag="v9.9.9", commit_sha="a" * 40, notes=""), action="installed"))

    status, body = _press(server + path)
    assert (status, body["error"]) == (409, "login_not_saved")
    assert "Work" in body["message"] and "r1" not in body["message"]
    assert restarts == []

    held.locked = False
    assert _press(server + path)[0] == 200
    _wait_for(lambda: restarts)
    assert '"r1"' in held.stored


@pytest.mark.parametrize("path", ["/api/process/restart", "/api/process/kill"])
def test_the_save_comes_before_a_stop_that_sends_no_signal(server, monkeypatch, path):
    """Windows ends the process with taskkill /f, and with it a refresh under way."""
    order, asked = [], threading.Event()

    def refresh():
        with unsaved_credentials.refreshing():
            asked.set()
            time.sleep(1)
            order.append("saved")
    monkeypatch.setattr(daemon.daemon_installer, "status", lambda: {"installed": True, "running": True, "pid": 1})
    monkeypatch.setattr(daemon.daemon_installer, "start", lambda: order.append("ended"))
    monkeypatch.setattr(daemon.daemon_installer, "stop", lambda: order.append("ended"))
    threading.Thread(target=refresh, daemon=True).start()
    assert asked.wait(10)
    assert _press(server + path)[0] == 200
    _wait_for(lambda: len(order) == 2)
    assert order == ["saved", "ended"]


@pytest.mark.parametrize("installed", [True, False])
def test_the_save_comes_before_the_restart_of_an_update(monkeypatch, held, installed):
    held.locked = False
    stored = []

    def replace(*args, **kwargs):
        stored.append(held.stored)
        raise OSError   # so that this process is not signalled
    monkeypatch.setattr(daemon.daemon_installer, "status", lambda: {"installed": installed})
    monkeypatch.setattr(daemon.daemon_installer, "start", lambda: stored.append(held.stored))
    monkeypatch.setattr(daemon.subprocess, "Popen", replace)
    daemon._restart_for_update(4317)
    assert '"r1"' in stored[0]


def test_an_automatic_update_waits_for_the_save(monkeypatch, held):
    modes = []
    monkeypatch.setattr(daemon._gateway, "is_idle", lambda *a: True)
    monkeypatch.setattr(daemon, "_record_update_outcome", lambda *a: None)
    monkeypatch.setattr(updater, "run_update_cycle",
                        lambda version, mode: modes.append(mode) or updater.UpdateOutcome(release=None, action="none"))
    monkeypatch.setattr(daemon, "load_pool", lambda: SimpleNamespace(settings=Settings(update_mode="auto_install")))
    daemon._run_update_check(Settings(update_mode="auto_install"))
    monkeypatch.setitem(daemon._update_state, "install_deferred_until_idle", True)
    daemon._install_deferred_update_if_idle()
    held.locked = False
    daemon._run_update_check(Settings(update_mode="auto_install"))
    assert modes == ["auto_download", "auto_install"]


def test_a_stop_that_could_not_save_says_which_account(monkeypatch, held):
    lines = []
    monkeypatch.setattr(activity, "record", lambda *a, **k: lines.append((a, k)))
    daemon._save_logins()
    assert "Work" in lines[0][0][1]
    assert "r1" not in repr(lines) and "a1" not in repr(lines)


def test_no_refresh_token_is_spent_once_a_stop_has_begun(monkeypatch):
    monkeypatch.setattr(oauth_login, "refresh_access_token", lambda *a: pytest.fail("asked the provider"))
    monkeypatch.setattr(openai_bridge.responses_backend, "get", lambda kind: pytest.fail("asked the provider"))
    unsaved_credentials.finish(0)
    assert gateway.Gateway()._try_refresh("p", "r0") is None
    assert openai_bridge.refresh_now("p", SimpleNamespace(refresh_token="r0")) is None


def test_neither_a_silent_provider_nor_a_keystore_prompt_holds_a_stop_for_long(monkeypatch, held):
    release = threading.Event()
    monkeypatch.setattr(profile_repo.secret_store, "get_token", lambda profile_id: release.wait(20) and held.stored)

    def refresh():
        with unsaved_credentials.refreshing():
            release.wait(20)
    try:
        threading.Thread(target=refresh, daemon=True).start()
        started = time.monotonic()
        assert unsaved_credentials.finish(0.5) == ["Work"]
        assert time.monotonic() - started < 5
    finally:
        release.set()
