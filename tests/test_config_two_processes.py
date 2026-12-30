"""The daemon and `add-account` are two processes writing one config.json.

Each save writes the whole file, so a save that loaded before the other one
finished dropped what that one had added, and an account reported as added was
gone. The other process here is a real one. Nothing here touches the network.
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import claude_unlimited.config as config
import claude_unlimited.process_lock as process_lock
from claude_unlimited.config import CONFIG_LOCK, Pool, Profile, load_pool, save_pool, update_settings

ROOT = Path(__file__).resolve().parent.parent

REDIRECT = """
import sys
from pathlib import Path
import claude_unlimited.config as config
config.APP_DIR = Path(sys.argv[1])
config.CONFIG_FILE = config.APP_DIR / "config.json"
"""
ADD_PROFILES = REDIRECT + """
for i in range(25):
    with config.CONFIG_LOCK:
        pool = config.load_pool()
        pool.profiles.append(config.Profile(id=f"other{i}", name=f"Other {i}"))
        config.save_pool(pool)
"""
HOLD_THE_LOCK = REDIRECT + """
with config.CONFIG_LOCK:
    print("held", flush=True)
    sys.stdin.readline()
    pool = config.load_pool()
    pool.profiles.append(config.Profile(id="other", name="Other"))
    config.save_pool(pool)
"""


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    save_pool(Pool(profiles=[Profile(id="a", name="A")]))
    return tmp_path


def _other_process(script, app):
    return subprocess.Popen([sys.executable, "-c", script, str(app)], cwd=ROOT, text=True,
                            env={**os.environ, "PYTHONPATH": str(ROOT)},
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def test_no_profile_is_lost_when_two_processes_save_at_once(app):
    other = _other_process(ADD_PROFILES, app)
    for i in range(25):
        with CONFIG_LOCK:
            pool = load_pool()
            pool.profiles.append(Profile(id=f"mine{i}", name=f"Mine {i}"))
            save_pool(pool)
        time.sleep(0.005)
    _, errors = other.communicate(timeout=60)
    assert other.returncode == 0, errors
    assert {p.id for p in load_pool().profiles} == {
        "a", *(f"mine{i}" for i in range(25)), *(f"other{i}" for i in range(25))}
    assert not list(app.glob("*.tmp"))


def test_a_save_waits_for_the_other_process_and_keeps_its_change(app):
    other = _other_process(HOLD_THE_LOCK, app)
    assert other.stdout.readline().strip() == "held"
    saved = threading.Thread(target=lambda: update_settings(language="de"))
    saved.start()
    saved.join(timeout=0.3)
    assert saved.is_alive()
    _, errors = other.communicate("go\n", timeout=60)
    assert other.returncode == 0, errors
    saved.join(timeout=30)
    pool = load_pool()
    assert [p.id for p in pool.profiles] == ["a", "other"] and pool.settings.language == "de"


def test_a_holder_that_never_lets_go_does_not_stop_every_save(app, monkeypatch):
    monkeypatch.setattr(process_lock, "WAIT_SECONDS", 0.1)
    other = _other_process(HOLD_THE_LOCK, app)
    try:
        assert other.stdout.readline().strip() == "held"
        update_settings(language="de")
        assert load_pool().settings.language == "de"
    finally:
        other.kill()
        other.communicate()


def test_where_files_cannot_be_locked_a_save_still_works(app, monkeypatch):
    real_open = os.open

    def no_lock_file(path, *args, **kwargs):
        if str(path).endswith("config.lock"):
            raise PermissionError(13, "Permission denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(process_lock.os, "open", no_lock_file)
    update_settings(language="de")
    assert json.loads(config.CONFIG_FILE.read_text())["settings"]["language"] == "de"
    assert not CONFIG_LOCK._threads.locked()
