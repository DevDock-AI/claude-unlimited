"""The encrypted-file store the Linux backend uses once the user has chosen
it. Real encryption and real files, all under the test's own directory
(conftest points config.APP_DIR there, and the store follows it)."""

import os
import stat

import pytest
from cryptography.fernet import Fernet

from claude_unlimited.secret_store import encrypted_file as store

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the store relies on POSIX file modes")


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def _names():
    return sorted(p.name for p in store.directory().iterdir())


def test_the_suite_never_reaches_the_real_store(tmp_path):
    assert tmp_path in store.directory().parents


def test_the_store_is_off_until_it_is_turned_on():
    assert store.is_on() is False
    store.turn_on()
    assert store.is_on() is True


def test_a_save_never_turns_the_store_on():
    """Only the user does. A save without a key is an error, not a new key."""
    store.directory().mkdir(mode=0o700, parents=True)
    with pytest.raises(store.FileStoreError, match="cannot be read"):
        store.save("profile-1", "secret-token")
    assert _names() == []


def test_save_then_load_round_trips():
    store.turn_on()
    store.save("profile-1", "secret-token")
    assert store.load("profile-1") == "secret-token"


def test_load_is_none_when_nothing_is_stored():
    store.turn_on()
    assert store.load("never-stored") is None


def test_the_credential_is_never_written_in_plain_text():
    store.turn_on()
    store.save("profile-1", "oauth-token-plaintext-marker")
    for path in store.directory().iterdir():
        assert b"plaintext-marker" not in path.read_bytes()


def test_directory_and_files_are_created_private_and_never_narrowed_afterwards(monkeypatch):
    """A chmod after the fact leaves a moment when another user can open the
    file, so the store must not need one, whatever the umask."""
    import claude_unlimited.config as config
    config.ensure_app_dir()
    monkeypatch.setattr(config, "ensure_app_dir", lambda: None)
    chmods = []
    monkeypatch.setattr(os, "chmod", lambda *a, **kw: chmods.append(a))
    previous = os.umask(0)
    try:
        store.turn_on()
        store.save("profile-1", "secret-token")
    finally:
        os.umask(previous)
    assert _mode(store.directory()) == 0o700
    assert [_mode(p) for p in store.directory().iterdir()] == [0o600, 0o600]
    assert chmods == []


def _make_directory_open_to_others():
    previous = os.umask(0)
    try:
        store.directory().mkdir(mode=0o755, parents=True)
    finally:
        os.umask(previous)


def test_a_directory_open_to_other_users_is_refused_not_changed():
    _make_directory_open_to_others()
    with pytest.raises(store.FileStoreError, match="chmod 700"):
        store.turn_on()
    assert store.is_on() is False
    assert _mode(store.directory()) == 0o755


@pytest.mark.parametrize("target", ["directory", "file", "nothing"])
def test_a_link_in_place_of_the_directory_is_refused(tmp_path, target):
    """A private directory behind the link too: whoever can change the link
    decides where the next credential goes."""
    elsewhere = tmp_path / "elsewhere"
    if target == "directory":
        elsewhere.mkdir(mode=0o700)
    elif target == "file":
        elsewhere.write_text("")
    store.directory().parent.mkdir(parents=True, exist_ok=True)
    store.directory().symlink_to(elsewhere)
    with pytest.raises(store.FileStoreError, match="is not a directory"):
        store.turn_on()
    assert target != "directory" or list(elsewhere.iterdir()) == []


def test_a_link_put_there_later_is_reported(tmp_path):
    store.turn_on()
    store.directory().rename(tmp_path / "elsewhere")
    store.directory().symlink_to(tmp_path / "elsewhere")
    with pytest.raises(store.FileStoreError, match="is not a directory"):
        store.check()


def test_a_directory_of_another_user_is_refused(monkeypatch):
    store.directory().mkdir(mode=0o700, parents=True)
    uid = os.geteuid()
    monkeypatch.setattr(store.os, "geteuid", lambda: uid + 1)
    with pytest.raises(store.FileStoreError, match=f"another user .uid {uid}"):
        store.turn_on()
    assert _names() == []


def test_turning_it_on_again_keeps_the_key_and_the_credentials():
    store.turn_on()
    store.save("profile-1", "secret-token")
    key = (store.directory() / store.KEY_NAME).read_bytes()
    store.turn_on()
    assert (store.directory() / store.KEY_NAME).read_bytes() == key
    assert store.load("profile-1") == "secret-token"
    assert _names() == [store.KEY_NAME, "profile-1.fernet"]


def test_saving_again_replaces_the_credential_and_leaves_no_temp_files():
    store.turn_on()
    store.save("profile-1", "old")
    store.save("profile-1", "new")
    assert store.load("profile-1") == "new"
    assert _names() == [store.KEY_NAME, "profile-1.fernet"]


def test_a_failed_save_keeps_the_earlier_credential(monkeypatch):
    store.turn_on()
    store.save("profile-1", "old")

    def full_disk(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store.os, "fsync", full_disk)
    with pytest.raises(OSError):
        store.save("profile-1", "new")
    assert store.load("profile-1") == "old"
    assert _names() == [store.KEY_NAME, "profile-1.fernet"]


def test_delete_removes_only_that_credential():
    store.turn_on()
    store.save("profile-1", "one")
    store.save("profile-2", "two")
    store.delete("profile-1")
    assert store.load("profile-1") is None
    assert store.load("profile-2") == "two"


def test_delete_is_a_noop_when_nothing_is_stored():
    store.delete("never-stored")  # must not raise, even with no directory yet


def test_a_replaced_key_is_an_error_not_a_wrong_credential():
    store.turn_on()
    store.save("profile-1", "secret-token")
    (store.directory() / store.KEY_NAME).write_bytes(Fernet.generate_key())
    with pytest.raises(store.FileStoreError, match="does not decrypt"):
        store.load("profile-1")


def test_check_reports_a_directory_open_to_other_users():
    _make_directory_open_to_others()
    (store.directory() / store.KEY_NAME).write_bytes(Fernet.generate_key())
    with pytest.raises(store.FileStoreError, match="open to other users"):
        store.check()


def test_check_reports_a_damaged_key():
    store.turn_on()
    store.check()
    (store.directory() / store.KEY_NAME).write_bytes(b"not a key")
    with pytest.raises(store.FileStoreError, match="cannot be read"):
        store.check()
