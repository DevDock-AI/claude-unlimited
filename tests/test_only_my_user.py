"""Settings.only_my_user: off by default and free, and while on only our own
OS user (and root) gets an answer from any route."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import claude_unlimited.config as config
import claude_unlimited.daemon as daemon
import claude_unlimited.export_import as export_import
import claude_unlimited.peer_uid as peer_uid
from claude_unlimited import activity
from claude_unlimited.config import Pool, Settings, load_pool, save_pool

can_tell = pytest.mark.skipif(not sys.platform.startswith(("linux", "darwin")), reason="no lookup on this system")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(config, "_only_my_user", None)
    monkeypatch.setattr(config, "_only_my_user_stamp", None)
    monkeypatch.setattr(daemon, "_refused_note_at", None)
    monkeypatch.setattr(daemon, "_refused_since_note", 0)
    if not hasattr(os, "getuid"):   # Windows, where these tests act as if on Linux
        monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)


@pytest.fixture
def port():
    server = daemon.make_server(host="127.0.0.1", port=0)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield server.server_address[1]
    server.shutdown()
    t.join(timeout=2)
    server.server_close()
    # A refusal is noted after its answer; a late one landed in the next test's log.
    for thread in threading.enumerate():
        if "process_request_thread" in thread.name:
            thread.join(timeout=5)


def _call(port, method="GET", path="/health", body=None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", method=method, headers={"X-CSRF-Token": daemon._CSRF_TOKEN},
        data=None if method == "GET" else json.dumps(body or {}).encode())
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def _set(on):
    save_pool(Pool(profiles=[], settings=Settings(only_my_user=on)))


def _client_is(monkeypatch, uid):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(peer_uid, "client_uid", lambda local, peer: uid)
    monkeypatch.setattr(peer_uid, "_works", True)


# --- the gate ----------------------------------------------------------------

def test_off_is_the_default_and_looks_nothing_up(port, monkeypatch):
    def never(*args):
        raise AssertionError("looked up while off")
    monkeypatch.setattr(peer_uid, "client_uid", never)
    monkeypatch.setattr(peer_uid, "client_check", never)
    assert Settings().only_my_user is False
    assert _call(port)[0] == 200
    monkeypatch.setattr(config, "load_pool", never)   # nor is config.json read for it
    assert config.only_my_user() is False


@pytest.mark.parametrize("uid", ["own", 0])
def test_on_serves_our_own_user_and_root(port, monkeypatch, uid):
    _set(True)
    _client_is(monkeypatch, os.getuid() if uid == "own" else uid)
    assert _call(port)[0] == 200


@pytest.mark.parametrize("uid", ["other", None])
def test_on_refuses_another_user_and_an_unknown_one_on_every_route(port, monkeypatch, uid):
    _set(True)
    _client_is(monkeypatch, os.getuid() + 1 if uid == "other" else uid)
    answers = {_call(port, method, path) for method, path in [
        ("GET", "/health"), ("GET", "/"), ("GET", "/api/status"), ("GET", "/api/placeholder-token"),
        ("GET", "/no-such-path"), ("PATCH", "/api/settings"), ("DELETE", "/api/profiles/x"), ("POST", "/v1/messages"),
        ("POST", "/codex/v1/responses"), ("OPTIONS", "/")]}
    [(status, body)] = answers   # the same answer for all of them
    assert status == 403
    assert "only_my_user" in body and "owner" in body
    assert daemon._CSRF_TOKEN not in body and str(os.getuid()) not in body


def test_a_check_that_breaks_refuses_and_the_daemon_keeps_serving(port, monkeypatch):
    _set(True)

    def broken(local, peer):
        raise RuntimeError("boom")
    monkeypatch.setattr(peer_uid, "client_check", broken)
    assert _call(port)[0] == 403
    monkeypatch.setattr(peer_uid, "client_check", lambda local, peer: (True, ""))
    assert _call(port)[0] == 200


def test_a_refused_upload_still_reads_the_answer(port, monkeypatch):
    _set(True)
    _client_is(monkeypatch, None)
    assert _call(port, "POST", "/v1/messages", {"x": "y" * 2_000_000})[0] == 403


def test_refusing_does_not_hold_the_next_connection(port, monkeypatch):
    _set(True)
    _client_is(monkeypatch, None)
    with socket.create_connection(("127.0.0.1", port)):   # refused, and it stays open
        time.sleep(0.1)
        monkeypatch.setattr(peer_uid, "client_uid", lambda local, peer: os.getuid())
        started = time.monotonic()
        assert _call(port)[0] == 200
        assert time.monotonic() - started < 0.8


def test_a_connection_opened_before_it_was_turned_on_is_checked_too(port, monkeypatch):
    _set(False)
    _client_is(monkeypatch, None)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as early:
        assert _call(port)[0] == 200   # the early one was accepted before this
        _set(True)
        early.sendall(b"GET /api/status HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
        assert early.makefile("rb").readline().split()[1] == b"403"


def test_a_flood_of_refusals_is_one_activity_entry(port, monkeypatch):
    _set(True)
    _client_is(monkeypatch, None)
    for _ in range(5):
        _call(port)

    def entries():
        return len([e for e in activity.list_events() if e.text.startswith("Refused a connection")])

    # Both are written after the answer, each on its connection's own thread.
    deadline = time.monotonic() + 5
    while (daemon._refused_since_note < 4 or not entries()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert daemon._refused_since_note == 4
    assert entries() == 1


# --- turning it on and off ---------------------------------------------------

def test_it_is_not_turned_on_for_a_client_it_would_shut_out(port, monkeypatch):
    for uid in (None, os.getuid() + 1):
        _client_is(monkeypatch, uid)
        status, body = _call(port, "PATCH", "/api/settings", {"only_my_user": True, "notify_rotated": True})
        assert status == 409 and json.loads(body)["error"] == "only_my_user_lock_out"
        assert load_pool().settings == Settings()   # nothing else of the request was saved either


def test_where_it_cannot_work_it_is_not_turned_on(port, monkeypatch):
    monkeypatch.setattr(peer_uid, "supported", lambda: False)
    status, body = _call(port, "PATCH", "/api/settings", {"only_my_user": True})
    assert status == 409 and json.loads(body)["error"] == "only_my_user_unsupported"
    status, body = _call(port, "GET", "/api/settings")
    assert json.loads(body)["only_my_user_supported"] is False
    assert json.loads(body)["settings"]["only_my_user"] is False
    assert _call(port, "PATCH", "/api/settings", {"only_my_user": False})[0] == 200


@can_tell
def test_a_real_client_turns_it_on_is_served_and_turns_it_off(port):
    status, body = _call(port, "GET", "/api/settings")
    assert json.loads(body)["only_my_user_supported"] is True
    assert _call(port, "PATCH", "/api/settings", {"only_my_user": True})[0] == 200
    assert config.only_my_user() is True
    assert _call(port)[0] == 200 and _call(port, "GET", "/api/status")[0] == 200
    assert _call(port, "PATCH", "/api/settings", {"only_my_user": False})[0] == 200
    assert config.only_my_user() is False


def test_editing_config_json_lets_a_locked_out_owner_back_in_without_a_restart(port, monkeypatch):
    _set(True)
    _client_is(monkeypatch, None)
    assert _call(port)[0] == 403
    config.CONFIG_FILE.write_text(re.sub(r'"only_my_user": true', '"only_my_user": false',
                                         config.CONFIG_FILE.read_text()))
    assert _call(port)[0] == 200


# --- config.json, saves and bundles ------------------------------------------

def test_it_survives_a_round_trip_and_only_true_turns_it_on():
    _set(True)
    assert load_pool().settings.only_my_user is True
    config.update_settings(notify_rotated=True)
    assert load_pool().settings.only_my_user is True
    for value in ("true", 1, None):
        config.CONFIG_FILE.write_text(json.dumps({"settings": {"only_my_user": value}}))
        assert load_pool().settings.only_my_user is False
    for value in ("yes", 1, None):
        with pytest.raises(ValueError, match="only_my_user must be true or false"):
            config.validated_settings_changes({"only_my_user": value})


def test_a_load_that_read_the_older_file_does_not_undo_a_save():
    _set(False)
    before = config._only_my_user_saves
    _set(True)
    config._note_only_my_user(False, before)   # what a load that started before the save would note
    assert config.only_my_user() is True


@pytest.mark.parametrize("value,on", [("true", True), ("false", False)])
def test_started_on_a_broken_config_it_keeps_the_choice_it_can_still_read(monkeypatch, value, on):
    monkeypatch.setattr(config, "_last_good", None)
    config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.CONFIG_FILE.write_text('{"settings": {"only_my_user": %s,}}' % value)
    assert config.only_my_user() is on


@pytest.mark.parametrize("here", [True, False])
def test_an_import_leaves_this_computers_choice_alone(here):
    _set(not here)
    bundle = export_import.build_export_bundle(
        include_profiles=False, include_settings=True, include_activity=False, passphrase=None)
    parsed = export_import.import_bundle(bundle, passphrase=None)
    assert parsed.settings["only_my_user"] is (not here)   # the bundle has it
    _set(here)
    export_import.apply_import(parsed, import_profiles=False, import_settings=True, conflict_strategy="keep_existing")
    assert load_pool().settings.only_my_user is here


# --- the dashboard -----------------------------------------------------------

PKG = Path(__file__).resolve().parent.parent / "claude_unlimited"


def test_the_switch_saves_or_is_disabled_with_the_reason():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    run = subprocess.run([node, str(PKG.parent / "tests" / "js" / "dashboard_render.js")],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["only_my_user"] == {
        "supported": {"disabled": None, "note": "none", "sent": [{"only_my_user": True}], "on": True},
        "unsupported": {"disabled": "true", "note": "", "sent": [], "on": False}}


def test_the_page_always_shows_what_the_switch_changes_in_every_language():
    page = (PKG / "static" / "index.html").read_text(encoding="utf-8")
    section = page.split('id="onlyMyUserSection"')[1].split('<div data-sgroup=')[0]
    keys = re.findall(r'data-i18n="(settings\.only_my_user\.[a-z_]+)"', section)
    facts = [f"settings.only_my_user.{k}" for k in ("off", "on", "breaks", "same", "undo")]
    assert set(facts) < set(keys) and section.count("display:none") == 1   # only the "not available" line hides
    english = json.loads((PKG / "locales" / "en.json").read_text(encoding="utf-8"))
    for code in ("en", "de", "es", "ro"):
        texts = json.loads((PKG / "locales" / f"{code}.json").read_text(encoding="utf-8"))
        for key in [*keys, "settings.only_my_user.lock_out"]:
            assert texts[key], (code, key)
            assert code == "en" or texts[key] != english[key], (code, key)
        assert "only_my_user" in texts["settings.only_my_user.undo"]
        assert "root" in texts["settings.only_my_user.on"] and "WSL" in texts["settings.only_my_user.breaks"]


def test_a_connection_refused_late_is_closed(monkeypatch):
    handler = daemon._DashboardHandler.__new__(daemon._DashboardHandler)
    handler.close_connection = False   # as the request before left it
    monkeypatch.setattr(handler, "_refuse_other_user", lambda: True, raising=False)
    assert handler.parse_request() is False and handler.close_connection is True
