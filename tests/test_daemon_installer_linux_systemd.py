"""Command-shape and pure-logic tests only.

These lock in which systemd commands get run; they do not exercise a real
systemd user session. See linux_systemd.py's module docstring.
"""

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from claude_unlimited import config
from claude_unlimited.daemon_installer import linux_systemd as backend

_real_enable_linger, _real_disable_linger = backend._enable_linger, backend._disable_linger


def _ok(stdout="", returncode=0):
    return MagicMock(returncode=returncode, stdout=stdout, stderr="")


@pytest.fixture(autouse=True)
def isolated_unit_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, "UNIT_DIR", tmp_path / "systemd-user")
    monkeypatch.setattr(backend, "UNIT_PATH", tmp_path / "systemd-user" / backend.UNIT_NAME)
    monkeypatch.setattr(backend, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(backend, "LINGER_MARKER", tmp_path / "linger-enabled")
    # Never touch a real loginctl or systemd version during these tests.
    # The disable call once ran for real here and switched off lingering for
    # the account running the suite, stopping every user unit at the next
    # logout.
    monkeypatch.setattr(backend, "_enable_linger", lambda: None)
    monkeypatch.setattr(backend, "_disable_linger", lambda: None)
    monkeypatch.setattr(backend, "_systemd_version", lambda: 249)
    return tmp_path


def test_install_writes_unit_file_enables_and_restarts():
    with patch.object(backend, "_run_systemctl", return_value=_ok()) as mock_run:
        backend.install(4317)

    assert backend.UNIT_PATH.exists()
    contents = backend.UNIT_PATH.read_text()
    assert "start --port 4317" in contents
    assert "[Install]" in contents
    # The crash-loop protection must be present, or a fast-failing daemon gets
    # permanently disabled by systemd's default start limit.
    assert "StartLimitIntervalSec=0" in contents
    # A stop lets open answers finish: systemd has to wait longer than that.
    assert f"TimeoutStopSec={config.STOP_TIMEOUT_SECONDS}\n" in contents
    assert config.STOP_TIMEOUT_SECONDS > config.STOP_DRAIN_SECONDS
    assert "KillMode=mixed\n" in contents

    calls = [c.args for c in mock_run.call_args_list]
    assert ("daemon-reload",) in calls
    assert ("enable", backend.UNIT_NAME) in calls
    # restart, NOT `enable --now`: a re-install to change the port must actually
    # replace the running process, which `start` on an active unit does not do.
    assert ("restart", backend.UNIT_NAME) in calls
    assert ("enable", "--now", backend.UNIT_NAME) not in calls


def test_install_raises_on_systemctl_failure_and_cleans_up_the_unit():
    def selective(*args):
        if args and args[0] == "restart":
            return _ok(returncode=1, stdout="boom")
        return _ok()

    with patch.object(backend, "_run_systemctl", side_effect=selective):
        with pytest.raises(backend.DaemonInstallerError):
            backend.install(4317)
    # A failed install must not leave an orphan unit that then makes every
    # later status()/doctor() misreport "installed".
    assert not backend.UNIT_PATH.exists()


@pytest.mark.parametrize("step", ["daemon-reload", "enable", "restart"])
def test_failed_reinstall_restores_the_previous_unit(step):
    # Without a user bus (`su`, cron) every systemctl call fails; that must not
    # cost the user the unit that starts the daemon at the next login.
    with patch.object(backend, "_run_systemctl", return_value=_ok()):
        backend.install(4317)
    previous_unit = backend.UNIT_PATH.read_bytes()
    failed = False
    recovery = []

    def fail_once(*args):
        nonlocal failed
        if failed:
            recovery.append((args, backend.is_installed() and backend.UNIT_PATH.read_bytes()))
        elif args[0] == step:
            failed = True
            return _ok(returncode=1, stdout="boom")
        return _ok()

    with patch.object(backend, "_run_systemctl", side_effect=fail_once):
        with pytest.raises(backend.DaemonInstallerError, match=rf"{step} failed: boom"):
            backend.install(4318)

    assert recovery == [
        (("daemon-reload",), previous_unit),
        (("restart", backend.UNIT_NAME), previous_unit),
    ]


def test_install_on_a_systemd_less_box_raises_cleanly_and_leaves_no_unit():
    # _run_systemctl turns a missing `systemctl` into DaemonInstallerError; the
    # very first call (is-system-running) must abort before any unit is written.
    with patch.object(backend, "_run_systemctl",
                      side_effect=backend.DaemonInstallerError("no systemctl")):
        with pytest.raises(backend.DaemonInstallerError):
            backend.install(4317)
    assert not backend.UNIT_PATH.exists()


def test_run_systemctl_maps_missing_binary_to_our_error(monkeypatch):
    monkeypatch.setattr(backend.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(backend.DaemonInstallerError, match="systemd"):
        backend._run_systemctl("status")


def test_is_installed_false_before_install_true_after():
    assert backend.is_installed() is False
    with patch.object(backend, "_run_systemctl", return_value=_ok()):
        backend.install(4317)
    assert backend.is_installed() is True


def test_uninstall_removes_unit_file():
    with patch.object(backend, "_run_systemctl", return_value=_ok()):
        backend.install(4317)
        assert backend.UNIT_PATH.exists()
        backend.uninstall()
    assert not backend.UNIT_PATH.exists()


def test_status_not_installed():
    assert backend.status() == {"installed": False, "running": False, "pid": None}


def test_status_parses_pid_and_active_state():
    with patch.object(backend, "_run_systemctl", return_value=_ok()):
        backend.install(4317)
    with patch.object(backend, "_run_systemctl",
                       return_value=_ok(stdout="MainPID=12345\nActiveState=active\n")):
        s = backend.status()
    assert s == {"installed": True, "running": True, "pid": 12345}


def test_status_not_running_when_inactive():
    with patch.object(backend, "_run_systemctl", return_value=_ok()):
        backend.install(4317)
    with patch.object(backend, "_run_systemctl",
                       return_value=_ok(stdout="MainPID=0\nActiveState=inactive\n")):
        s = backend.status()
    assert s == {"installed": True, "running": False, "pid": None}


def test_start_requires_installed():
    with pytest.raises(backend.DaemonInstallerError):
        backend.start()


def test_a_restart_that_ends_its_own_systemctl_is_no_failure():
    """Under a unit without KillMode=mixed, the daemon that restarts itself
    sees its systemctl child end by SIGTERM while it finishes its answers."""
    backend.UNIT_DIR.mkdir(parents=True)
    backend.UNIT_PATH.write_text("[Unit]\n")
    with patch.object(backend, "_run_systemctl", return_value=_ok(returncode=-15)):
        backend.start()
    with patch.object(backend, "_run_systemctl", return_value=_ok(returncode=1)):
        with pytest.raises(backend.DaemonInstallerError):
            backend.start()


def test_stop_requires_installed():
    with pytest.raises(backend.DaemonInstallerError):
        backend.stop()


def test_uninstall_disables_lingering_through_its_seam(monkeypatch):
    calls = []
    monkeypatch.setattr(backend, "_disable_linger", lambda: calls.append("disable-linger"))
    monkeypatch.setattr(backend, "_run_systemctl", lambda *a: None)
    backend.uninstall()
    assert calls == ["disable-linger"]


def test_the_suite_never_reaches_a_real_loginctl_on_uninstall(monkeypatch):
    seen = []
    monkeypatch.setattr(backend.subprocess, "run", lambda argv, **kw: seen.append(argv))
    monkeypatch.setattr(backend, "_run_systemctl", lambda *a: None)
    backend.uninstall()
    assert not any(argv and argv[0] == "loginctl" for argv in seen), seen


@pytest.mark.parametrize("before", ["yes", "no"])
def test_uninstall_leaves_lingering_as_install_found_it(monkeypatch, before):
    lingering = [before]

    def fake_loginctl(argv, **kw):
        assert argv[0] == "loginctl"
        if argv[1] == "show-user":
            return _ok(stdout=f"Linger={lingering[0]}\n")
        lingering[0] = "yes" if argv[1] == "enable-linger" else "no"
        return _ok()

    monkeypatch.setattr(backend, "_enable_linger", _real_enable_linger)
    monkeypatch.setattr(backend, "_disable_linger", _real_disable_linger)
    monkeypatch.setattr(backend, "_run_systemctl", lambda *a: _ok())
    monkeypatch.setattr(backend.subprocess, "run", fake_loginctl)

    backend.install(4317)
    backend.install(4318)  # finds the lingering its first run switched on
    assert lingering == ["yes"]
    backend.uninstall()
    assert lingering == [before]
    assert not backend.LINGER_MARKER.exists()


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("switched_on_by_install", [True, False])
def test_the_uninstall_script_leaves_lingering_as_install_found_it(tmp_path, switched_on_by_install):
    (tmp_path / ".claude-unlimited").mkdir()
    if switched_on_by_install:
        (tmp_path / ".claude-unlimited" / "linger-enabled").write_text("")
    script = Path(__file__).resolve().parents[1] / "uninstall.sh"
    # An empty PATH and functions in place of every command the script runs.
    out = subprocess.run(
        [shutil.which("bash"), "-c",
         "uname() { echo Linux; }; id() { echo someone; }; rm() { :; }; systemctl() { :; }\n"
         "loginctl() { echo loginctl $*; }\n"
         f". '{script}'"],
        env={"HOME": str(tmp_path), "PATH": str(tmp_path / "none")},
        capture_output=True, text=True, check=True).stdout
    assert ("loginctl disable-linger someone" in out) is switched_on_by_install
