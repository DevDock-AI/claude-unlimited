"""One typo in a hand-edited config.json must not take the running daemon down.

Every request and every Dashboard call loads the Pool from the file, so a file
that stopped parsing dropped each of them without an answer, including the
session that could have repaired it. Nothing here touches the network.
"""

import json
import threading
import urllib.request

import pytest

import claude_unlimited.activity as activity
import claude_unlimited.daemon as daemon
import claude_unlimited.notifications as notifications
import claude_unlimited.profiles as profile_repo
from claude_unlimited.config import Pool, Profile, load_pool, save_pool
from claude_unlimited.upstream import UpstreamResponse

# A comma where the next Profile should be, and valid JSON a Profile cannot be built from.
BROKEN = ['{"profiles": [{"id": "p1", "name": "P1"},', "", "[]", '{"profiles": [{"id": "p1"}]}',
          '{"profiles": [{"id": "p1", "name": "P1", "priority": "first"}]}']


@pytest.fixture
def config_file(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    save_pool(Pool(profiles=[Profile(id="p1", name="P1", automatic=True)]))
    load_pool()
    return tmp_path / "config.json"


def _ids():
    return [p.id for p in load_pool().profiles]


def _config_lines():
    return [e.text for e in reversed(activity.list_events(category="config"))]


@pytest.mark.parametrize("text", BROKEN)
def test_a_file_that_stops_loading_is_served_from_the_last_good_one(config_file, text):
    config_file.write_text(text)
    assert _ids() == ["p1"]
    assert config_file.read_text() == text      # loading never writes


def test_a_file_that_never_loaded_is_still_an_error(config_file, monkeypatch, tmp_path):
    other = tmp_path / "other" / "config.json"
    other.parent.mkdir()
    other.write_text(BROKEN[0])
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", other)
    with pytest.raises(json.JSONDecodeError):
        load_pool()


def test_it_is_said_once_when_it_breaks_and_once_when_it_is_repaired(config_file, monkeypatch):
    notified = []
    monkeypatch.setattr(notifications, "send_linux_notification", lambda title, text: notified.append(text))
    good = config_file.read_text()
    config_file.write_text(BROKEN[0])
    for _ in range(3):
        load_pool()
    config_file.write_text(good)
    for _ in range(3):
        load_pool()
    broke, repaired = _config_lines()
    assert "config.json cannot be read (JSONDecodeError" in broke and "last good" in broke
    assert repaired == "config.json can be read again"
    assert len(notified) == 1 and "line 1 column" in notified[0]


def test_a_save_keeps_the_broken_edit_beside_the_file(config_file):
    config_file.write_text(BROKEN[0])
    profile_repo._stamp_credential_updated_at("p1")     # what a token refresh does, with no user involved
    kept, = config_file.parent.glob("config.json.unreadable-*")
    assert kept.read_text() == BROKEN[0]
    assert _ids() == ["p1"] and json.loads(config_file.read_text())["profiles"][0]["credential_updated_at"]
    assert any(kept.name in line for line in _config_lines())

    profile_repo._stamp_credential_updated_at("p1")
    assert len(list(config_file.parent.glob("config.json.unreadable-*"))) == 1


def test_a_save_over_a_broken_edit_keeps_the_keys_of_a_newer_version(config_file):
    data = json.loads(config_file.read_text())
    data["profiles"][0]["newer"] = data["settings"]["newer"] = data["newer"] = 1
    config_file.write_text(json.dumps(data))
    load_pool()
    config_file.write_text(BROKEN[0])
    profile_repo._stamp_credential_updated_at("p1")
    saved = json.loads(config_file.read_text())
    assert (saved["profiles"][0]["newer"], saved["settings"]["newer"], saved["newer"]) == (1, 1, 1)


def test_a_broken_edit_that_cannot_be_kept_is_not_overwritten(config_file, monkeypatch):
    def full(*args):
        raise OSError("No space left on device")
    monkeypatch.setattr("claude_unlimited.config.shutil.copy2", full)
    config_file.write_text(BROKEN[0])
    with pytest.raises(OSError, match="No space left"):
        profile_repo._stamp_credential_updated_at("p1")
    assert config_file.read_text() == BROKEN[0]


def test_a_running_daemon_keeps_serving(config_file, monkeypatch):
    class Store:
        def get_token(self, profile_id):
            return "real-token"

    class Conn:
        def close(self):
            pass

    monkeypatch.setattr("claude_unlimited.gateway.secret_store", Store())
    monkeypatch.setattr("claude_unlimited.placeholder_token.APP_DIR", config_file.parent)
    monkeypatch.setattr("claude_unlimited.placeholder_token.TOKEN_FILE", config_file.parent / "placeholder_token")
    server = daemon.make_server(host="127.0.0.1", port=0)
    monkeypatch.setattr(daemon._gateway, "_transport", lambda req: UpstreamResponse(
        status=200, headers={"content-type": "application/json"}, body_chunks=iter([b'{"ok": true}']),
        connection=Conn()))
    base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config_file.write_text(BROKEN[0])
        with urllib.request.urlopen(f"{base}/api/profiles", timeout=5) as resp:
            assert [p["id"] for p in json.loads(resp.read())["profiles"]] == ["p1"]
        request = urllib.request.Request(
            f"{base}/v1/messages", method="POST", data=b'{"model": "claude-sonnet-5", "messages": []}',
            headers={"Authorization": f"Bearer {daemon.placeholder_token.get_or_create()}"})
        with urllib.request.urlopen(request, timeout=5) as resp:
            assert (resp.status, resp.read()) == (200, b'{"ok": true}')
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()
