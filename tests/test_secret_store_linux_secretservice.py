"""Command-shape tests, plus which store a credential goes to.

These lock in what commands get run; they do not exercise a real Secret
Service provider or prove `secret-tool`'s behavior. See
linux_secretservice.py's module docstring. The encrypted file is a real one,
under the test's own directory.
"""

import os
from unittest.mock import MagicMock, patch

import pytest

from claude_unlimited.secret_store import encrypted_file
from claude_unlimited.secret_store import linux_secretservice as backend

LOCKED = "Cannot create an item in a locked collection"
writes_the_file = pytest.mark.skipif(os.name == "nt", reason="the file store relies on POSIX file modes")


def _ok(stdout="", returncode=0, stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


def test_set_token_calls_secret_tool_store_with_token_on_stdin():
    with patch.object(backend.shutil, "which", return_value="/usr/bin/secret-tool"), \
         patch.object(backend.subprocess, "run", return_value=_ok()) as mock_run:
        backend.set_token("profile-1", "secret-token")

    args, kwargs = mock_run.call_args
    cmd = args[0]
    assert cmd[:2] == ["secret-tool", "store"]
    assert "service" in cmd and "claude-unlimited.oauth" in cmd
    assert "account" in cmd and "profile-1" in cmd
    assert kwargs["input"] == "secret-token"


def test_get_token_calls_secret_tool_lookup_and_strips_output():
    with patch.object(backend.shutil, "which", return_value="/usr/bin/secret-tool"), \
         patch.object(backend.subprocess, "run", return_value=_ok(stdout="secret-token\n")) as mock_run:
        result = backend.get_token("profile-1")

    assert result == "secret-token"
    args = mock_run.call_args.args[0]
    assert args == ["secret-tool", "lookup", "service", "claude-unlimited.oauth", "account", "profile-1"]


def test_get_token_raises_when_lookup_fails():
    with patch.object(backend.shutil, "which", return_value="/usr/bin/secret-tool"), \
         patch.object(backend.subprocess, "run", return_value=_ok(stdout="", returncode=1)):
        with pytest.raises(backend.SecretStoreError):
            backend.get_token("profile-1")


def test_missing_secret_tool_raises_clear_error_not_a_crash():
    with patch.object(backend.shutil, "which", return_value=None):
        with pytest.raises(backend.SecretStoreError, match="secret-tool"):
            backend.set_token("profile-1", "secret-token")


@pytest.mark.parametrize("which, run", [
    (None, _ok()),                                                        # not installed
    ("/usr/bin/secret-tool", _ok(returncode=1, stderr=LOCKED)),           # a locked or missing keyring
])
def test_a_failed_save_explains_the_file_store_and_writes_nothing(which, run):
    """Never a fallback: a locked keyring on a desktop must not move a
    credential into a file. The error says how to choose one."""
    with patch.object(backend.shutil, "which", return_value=which), \
         patch.object(backend.subprocess, "run", return_value=run):
        with pytest.raises(backend.SecretStoreError) as failed:
            backend.set_token("profile-1", "secret-token")
        assert backend.store_in_use() == "Linux Secret Service (libsecret) backend loaded"
    message = str(failed.value)
    assert "`claude-unlimited secret-store file`" in message
    assert "not from a process running as you" in message
    assert (LOCKED if which else "libsecret-tools") in message   # the cause stays
    assert "secret-token" not in message
    assert not encrypted_file.directory().exists()


@writes_the_file
def test_once_chosen_the_file_takes_every_save_and_the_keyring_none():
    backend.use_file_store()
    with patch.object(backend.shutil, "which", return_value="/usr/bin/secret-tool"), \
         patch.object(backend.subprocess, "run") as mock_run:
        backend.set_token("profile-1", "secret-token")
        assert backend.get_token("profile-1") == "secret-token"
    mock_run.assert_not_called()


@writes_the_file
def test_an_account_saved_before_the_choice_is_still_read_from_the_keyring():
    backend.use_file_store()
    with patch.object(backend.shutil, "which", return_value="/usr/bin/secret-tool"), \
         patch.object(backend.subprocess, "run", return_value=_ok(stdout="from-the-keyring")):
        assert backend.get_token("profile-1") == "from-the-keyring"
        backend.set_token("profile-1", "refreshed")
        assert backend.get_token("profile-1") == "refreshed"


@writes_the_file
def test_choosing_the_file_store_takes_effect_in_a_running_process():
    """The daemon keeps a refreshed login it could not save and retries. The
    choice is made in another process, so the retry has to notice it."""
    with patch.object(backend.shutil, "which", return_value="/usr/bin/secret-tool"), \
         patch.object(backend.subprocess, "run", return_value=_ok(returncode=1, stderr=LOCKED)):
        with pytest.raises(backend.SecretStoreError):
            backend.set_token("profile-1", "refreshed")
        encrypted_file.turn_on()
        backend.set_token("profile-1", "refreshed")
        assert backend.get_token("profile-1") == "refreshed"


@writes_the_file
def test_delete_token_clears_both_stores():
    backend.use_file_store()
    encrypted_file.save("profile-1", "secret-token")
    with patch.object(backend.shutil, "which", return_value="/usr/bin/secret-tool"), \
         patch.object(backend.subprocess, "run", return_value=_ok()) as mock_run:
        backend.delete_token("profile-1")
    assert encrypted_file.load("profile-1") is None
    assert mock_run.call_args.args[0] == [
        "secret-tool", "clear", "service", "claude-unlimited.oauth", "account", "profile-1"]


@writes_the_file
def test_store_in_use_names_the_file_once_chosen_and_reports_a_broken_one():
    assert backend.use_file_store() == str(encrypted_file.directory())
    assert backend.store_in_use() == f"encrypted file in {encrypted_file.directory()}, chosen on this machine"
    (encrypted_file.directory() / encrypted_file.KEY_NAME).write_bytes(b"damaged")
    with pytest.raises(encrypted_file.FileStoreError, match="cannot be read"):
        backend.store_in_use()


def test_delete_token_is_a_noop_when_secret_tool_missing():
    with patch.object(backend.shutil, "which", return_value=None), \
         patch.object(backend.subprocess, "run") as mock_run:
        backend.delete_token("profile-1")  # must not raise
    mock_run.assert_not_called()


def test_has_token_false_on_any_failure():
    with patch.object(backend.shutil, "which", return_value="/usr/bin/secret-tool"), \
         patch.object(backend.subprocess, "run", return_value=_ok(returncode=1)):
        assert backend.has_token("profile-1") is False
