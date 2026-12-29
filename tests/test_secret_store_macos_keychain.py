"""The macOS backend against a stand-in for `security` that behaves as the real
one was seen to: lines of 4096 bytes, exit code 0 for a failed add."""

import json
import sys
import threading
import shlex
import subprocess
from types import SimpleNamespace

import pytest

if sys.platform == "win32":
    pytest.skip("needs fcntl", allow_module_level=True)

from claude_unlimited.secret_store import macos_keychain  # noqa: E402

LONG = json.dumps({"access": "aB3_" * 1500, "refresh": 'q"\\x $y `z`', "id": "xYz9" * 900})


class Security:
    def __init__(self):
        self.items, self.argvs, self.refuse = {}, [], lambda service: False

    def run(self, argv, input=None, check=False, **kw):
        self.argvs.append(argv)
        assert argv[0] == "security"
        out, code = "", 0
        if argv[1] == "-i":
            assert len(input.encode()) < 4096 and input.count("\n") == 1 and input.endswith("\n")
            args = shlex.split(input)
            assert args[:2] == ["add-generic-password", "-U"]
            account, service, value = args[3], args[5], args[7]
            if not self.refuse(service):
                self.items[account, service] = value
        else:
            key = argv[3], argv[5]
            if key not in self.items:
                code = 44
            elif argv[1] == "find-generic-password":
                out = self.items[key] + "\n"
            else:
                assert argv[1] == "delete-generic-password"
                del self.items[key]
        if check and code:
            raise subprocess.CalledProcessError(code, argv)
        return SimpleNamespace(returncode=code, stdout=out, stderr="")


@pytest.fixture
def security(monkeypatch, tmp_path):
    fake = Security()
    monkeypatch.setattr(macos_keychain.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(macos_keychain.subprocess, "run", fake.run)
    return fake


@pytest.mark.parametrize("token", ["sk-ant-short", 'with "quotes" and \\ and $x', LONG, "a" * 3600, "a" * 3601, "cu-parts:deadbeef:3:hello", "cu-parts:deadbeef:1:hello",
                                   "sk-cu-parts:deadbeef:3:hello", '"' * 4000])
def test_a_token_comes_back_whole_and_is_on_no_command_line(security, token):
    macos_keychain.set_token("p", token)
    assert macos_keychain.get_token("p") == token
    assert not [argv for argv in security.argvs if any(token[:12] in arg or token[-12:] in arg for arg in argv)]


def test_an_item_saved_by_an_older_version_is_read(security):
    security.items["p", "claude-unlimited.oauth.p"] = LONG
    assert macos_keychain.get_token("p") == LONG


def test_saving_never_deletes_the_token_first(security):
    macos_keychain.set_token("p", "one")
    macos_keychain.set_token("p", "two")
    assert "delete-generic-password" not in [argv[1] for argv in security.argvs]


@pytest.mark.parametrize("refused", [".p", ".1", ".2"])
def test_a_failed_save_raises_and_keeps_the_old_token(security, refused):
    macos_keychain.set_token("p", LONG)
    before = dict(security.items)
    security.refuse = lambda service: service.endswith(refused)
    with pytest.raises(subprocess.CalledProcessError) as error:
        macos_keychain.set_token("p", LONG.replace("aB3_", "NEW_"))
    assert "NEW_" not in str(error.value)
    assert security.items == before
    assert macos_keychain.get_token("p") == LONG


def test_old_parts_go_after_a_save_and_all_go_with_the_profile(security):
    macos_keychain.set_token("p", LONG)
    count = len(security.items)
    assert count > 1
    macos_keychain.set_token("p", LONG + "x")
    assert len(security.items) == count
    macos_keychain.set_token("p", "short")
    assert len(security.items) == 1
    macos_keychain.set_token("p", LONG)
    macos_keychain.delete_token("p")
    assert security.items == {}


def test_a_save_that_ends_during_a_read_is_read_again(security, monkeypatch):
    macos_keychain.set_token("p", LONG)
    find, done = macos_keychain._find, []

    def find_then_save(profile_id, service):
        stored = find(profile_id, service)
        if not done:
            done.append(1)
            macos_keychain.set_token("p", LONG + "new")
        return stored
    monkeypatch.setattr(macos_keychain, "_find", find_then_save)
    assert macos_keychain.get_token("p") == LONG + "new"


@pytest.mark.parametrize("bad", ["a\nb", "a\tb", "p\u00e4ssw\u00f6rd", "a\x01b", LONG + "\u00e9"])
def test_a_token_that_would_not_come_back_is_refused_before_a_write(security, bad):
    macos_keychain.set_token("p", "old")
    with pytest.raises(subprocess.CalledProcessError):
        macos_keychain.set_token("p", bad)
    assert macos_keychain.get_token("p") == "old" and len(security.items) == 1


@pytest.mark.parametrize("failures", [1, 2])
def test_a_look_that_fails_after_the_save_loses_nothing(security, monkeypatch, failures):
    macos_keychain.set_token("p", LONG)
    find, left = macos_keychain._find, [0]

    def flaky(profile_id, service):
        if service.endswith(".p") and "NEW_" in security.items[profile_id, service] and left[0] < failures:
            left[0] += 1
            raise subprocess.CalledProcessError(1, ["security"])
        return find(profile_id, service)
    monkeypatch.setattr(macos_keychain, "_find", flaky)
    new = LONG.replace("aB3_", "NEW_")
    if failures == 1:   # the second look finds it
        macos_keychain.set_token("p", new)
    else:
        with pytest.raises(subprocess.CalledProcessError):
            macos_keychain.set_token("p", new)
    assert macos_keychain.get_token("p") == new


def test_saves_at_once_leave_one_whole_token_and_no_other_item(security):
    tokens = [LONG + str(i) for i in range(6)]
    threads = [threading.Thread(target=macos_keychain.set_token, args=("p", token)) for token in tokens]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert macos_keychain.get_token("p") in tokens
    macos_keychain.delete_token("p")
    assert security.items == {}


def test_a_prompt_nobody_answers_is_a_failed_save(security, monkeypatch):
    macos_keychain.set_token("p", "old")

    def stuck(argv, input=None, **kw):
        if argv[1] == "-i":
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return security.run(argv, input=input, **kw)
    monkeypatch.setattr(macos_keychain.subprocess, "run", stuck)
    with pytest.raises(subprocess.CalledProcessError):
        macos_keychain.set_token("p", "new")
    assert macos_keychain.get_token("p") == "old"


def test_a_folder_that_cannot_be_written_stops_no_save(security, monkeypatch, tmp_path):
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(macos_keychain.Path, "home", lambda: tmp_path / "file")
    macos_keychain.set_token("p", "token")
    assert macos_keychain.get_token("p") == "token"
    macos_keychain.delete_token("p")
    assert security.items == {}
