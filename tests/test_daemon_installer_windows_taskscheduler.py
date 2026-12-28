"""Command-shape and pidfile-logic tests only.

These lock in which schtasks commands get run; they do not exercise a real
Task Scheduler. See windows_taskscheduler.py's module docstring.
"""

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from claude_unlimited.daemon_installer import windows_taskscheduler as backend


def _ok(stdout="", returncode=0):
    return MagicMock(returncode=returncode, stdout=stdout, stderr="")


@pytest.fixture(autouse=True)
def isolated_pid_file(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, "PID_FILE", tmp_path / "daemon.pid")
    monkeypatch.setattr(backend, "LOG_DIR", tmp_path / "logs")
    return tmp_path


def test_is_installed_reflects_schtasks_query_exit_code():
    with patch.object(backend, "_run", return_value=_ok(returncode=1)):
        assert backend.is_installed() is False
    with patch.object(backend, "_run", return_value=_ok(returncode=0)):
        assert backend.is_installed() is True


def test_install_creates_task_and_starts_it():
    calls = []

    def fake_run(*args):
        calls.append(args)
        return _ok()

    # start() now hands the actual (re)start to a detached helper — the daemon
    # can't taskkill-then-run itself — so we assert install created the task and
    # delegated the start, rather than expecting an inline schtasks /run.
    with patch.object(backend, "_run", side_effect=fake_run), \
         patch.object(backend, "is_installed", return_value=True), \
         patch.object(backend, "_detached_restart") as mock_restart:
        backend.install(4317)

    create_call = calls[0]
    assert create_call[:3] == ("schtasks", "/create", "/tn")
    assert backend.TASK_NAME in create_call
    # /tr points at a generated wrapper script rather than embedding the
    # command line directly: schtasks' /tr has no redirection syntax of its
    # own, Task Scheduler hands the process no std handles otherwise (see
    # install()'s comment), and a wrapper file sidesteps nesting quotes
    # inside schtasks' own parsing of /tr.
    tr_value = create_call[create_call.index("/tr") + 1]
    wrapper = backend.Path(tr_value.strip('"'))
    assert wrapper.name == "daemon_launcher.cmd"
    content = wrapper.read_text(encoding="utf-8")
    assert "claude_unlimited start --port 4317" in content
    assert " -u " in content  # unbuffered — see the buffering half of the same bug
    assert ">>" in content and "daemon.out.log" in content and "daemon.err.log" in content
    mock_restart.assert_called_once()


def test_install_preserves_unicode_paths_in_the_wrapper(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs-éł漢" / "logs"
    python = tmp_path / "python-éł漢" / "python.exe"
    monkeypatch.setattr(backend, "LOG_DIR", log_dir)
    monkeypatch.setattr(backend.sys, "executable", str(python))

    with patch.object(backend, "_run", return_value=_ok()) as run, \
         patch.object(backend, "start"):
        backend.install(4317)

    wrapper = log_dir.parent / "daemon_launcher.cmd"
    assert f'"{wrapper}"' in run.call_args.args
    header, code_page, command = wrapper.read_bytes().decode("utf-8").splitlines(keepends=True)
    assert header == "@echo off\r\n"
    assert code_page == "chcp 65001 >nul\r\n"
    assert command.startswith(f'"{python}" ')
    assert command.endswith(f'>> "{log_dir / "daemon.out.log"}" 2>> "{log_dir / "daemon.err.log"}"\r\n')


def test_start_delegates_to_a_detached_restart():
    """The process calling start() may be the daemon itself; the restart must
    outlive it, so start() spawns a detached helper rather than killing itself
    inline."""
    with patch.object(backend, "is_installed", return_value=True), \
         patch.object(backend, "_detached_restart") as mock_restart:
        backend.start()
    mock_restart.assert_called_once()


def test_detached_restart_spawns_a_surviving_process():
    backend.PID_FILE.write_text("4242", encoding="utf-8")
    with patch.object(backend.subprocess, "Popen") as mock_popen:
        backend._detached_restart()
    mock_popen.assert_called_once()
    # The helper script must reference both the kill and the task start.
    script = mock_popen.call_args[0][0][-1]
    assert "taskkill" in script and "schtasks" in script and backend.TASK_NAME in script


def test_install_raises_on_create_failure():
    with patch.object(backend, "_run", return_value=_ok(returncode=1, stdout="access denied")):
        with pytest.raises(backend.DaemonInstallerError):
            backend.install(4317)


def test_status_not_installed():
    with patch.object(backend, "is_installed", return_value=False):
        assert backend.status() == {"installed": False, "running": False, "pid": None}


def test_status_running_when_pidfile_matches_a_live_process():
    backend.PID_FILE.write_text("4242")
    with patch.object(backend, "is_installed", return_value=True), \
         patch.object(backend, "_pid_is_alive", return_value=True):
        assert backend.status() == {"installed": True, "running": True, "pid": 4242}


def test_status_not_running_when_pidfile_is_stale():
    backend.PID_FILE.write_text("4242")
    with patch.object(backend, "is_installed", return_value=True), \
         patch.object(backend, "_pid_is_alive", return_value=False):
        assert backend.status() == {"installed": True, "running": False, "pid": None}


def test_status_not_running_when_no_pidfile():
    with patch.object(backend, "is_installed", return_value=True):
        assert backend.status() == {"installed": True, "running": False, "pid": None}


def test_stop_requires_installed():
    with patch.object(backend, "is_installed", return_value=False):
        with pytest.raises(backend.DaemonInstallerError):
            backend.stop()


def test_stop_raises_when_no_live_process_found():
    with patch.object(backend, "is_installed", return_value=True), \
         patch.object(backend, "_pid_is_alive", return_value=False):
        with pytest.raises(backend.DaemonInstallerError):
            backend.stop()


def test_stop_taskkills_the_pid_from_the_pidfile():
    backend.PID_FILE.write_text("4242", encoding="utf-8")
    with patch.object(backend, "is_installed", return_value=True), \
         patch.object(backend, "_pid_is_alive", return_value=True), \
         patch.object(backend, "_pid_is_ours", return_value=True), \
         patch.object(backend, "_run", return_value=_ok()) as mock_run:
        backend.stop()
    mock_run.assert_called_once_with("taskkill", "/pid", "4242", "/f")


def test_stop_refuses_to_kill_a_recycled_pid_that_is_not_ours():
    """Windows reuses pids aggressively and our pidfile goes stale on unclean
    shutdown — force-killing whatever inherited the number would be a bug."""
    backend.PID_FILE.write_text("4242", encoding="utf-8")
    with patch.object(backend, "is_installed", return_value=True), \
         patch.object(backend, "_pid_is_alive", return_value=True), \
         patch.object(backend, "_pid_is_ours", return_value=False), \
         patch.object(backend, "_run", return_value=_ok()) as mock_run:
        with pytest.raises(backend.DaemonInstallerError, match="recycled"):
            backend.stop()
    mock_run.assert_not_called()


def test_pid_is_ours_requires_a_python_image():
    with patch.object(backend, "_tasklist_line",
                      return_value="python.exe                   4242 Console   1   50,000 K\n"):
        assert backend._pid_is_ours(4242) is True
    with patch.object(backend, "_tasklist_line",
                      return_value="explorer.exe                 4242 Console   1   90,000 K\n"):
        assert backend._pid_is_ours(4242) is False


def test_start_requires_installed():
    with patch.object(backend, "is_installed", return_value=False):
        with pytest.raises(backend.DaemonInstallerError):
            backend.start()


def test_console_programs_are_launched_without_a_window():
    """The daemon runs hidden (no console), so every console program it launches
    — schtasks/tasklist/taskkill, fired once a second by the Dashboard's status
    poll — must pass CREATE_NO_WINDOW, or Windows allocates a new console window
    for each one (the "console flashing once a second" bug). This is invisible on
    macOS/Linux, where CREATE_NO_WINDOW does not exist and _NO_WINDOW is 0, so
    guard the flag explicitly rather than relying on a real Windows run to catch
    a regression."""
    seen = {}

    def fake_run(args, **kwargs):
        seen.update(kwargs)
        return _ok()

    with patch.object(backend.subprocess, "run", side_effect=fake_run):
        backend.is_installed()   # runs `schtasks /query` through _run

    assert "creationflags" in seen
    assert seen["creationflags"] == backend._NO_WINDOW


def test_console_output_is_decoded_with_the_oem_code_page():
    """schtasks/tasklist write in the OEM code page. Decoding with the ANSI one
    (text=True) killed the reader thread on a byte the ANSI page lacks and left
    stdout None, so both _run and the detached restart helper decode as OEM."""
    seen = {}

    def fake_run(args, **kwargs):
        seen.update(kwargs)
        return _ok()

    with patch.object(backend.subprocess, "run", side_effect=fake_run):
        backend.is_installed()
    assert seen.get("encoding") == "oem" and seen.get("errors") == "replace" and "text" not in seen

    backend.PID_FILE.write_text("4242", encoding="utf-8")
    with patch.object(backend.subprocess, "Popen") as mock_popen:
        backend._detached_restart()
    script = mock_popen.call_args[0][0][-1]
    assert "text=True" not in script and "encoding='oem', errors='replace'" in script


def _uninstall_with(responses):
    """Runs uninstall() with stop() a no-op and `_run` answering each schtasks
    verb from `responses`; returns the verbs that ran."""
    ran = []

    def fake_run(*args):
        verb = args[1]
        ran.append(verb)
        return responses[verb].pop(0) if isinstance(responses[verb], list) else responses[verb]

    with patch.object(backend, "stop", lambda: None), \
         patch.object(backend, "_run", side_effect=fake_run):
        backend.uninstall()
    return ran


def test_uninstall_when_not_registered_is_silent_and_deletes_nothing():
    assert _uninstall_with({"/query": _ok(returncode=1)}) == ["/query"]


def test_uninstall_deletes_a_registered_task():
    ran = _uninstall_with({"/query": _ok(returncode=0), "/delete": _ok(returncode=0)})
    assert ran == ["/query", "/delete"]


def test_a_refused_delete_is_reported_not_swallowed():
    # Issue #11: a task registered elevated refuses a non-elevated /delete,
    # and purge used to print "deregistered" while it kept running at logon.
    denied = subprocess.CompletedProcess([], 1, stdout="", stderr="ERROR: Access is denied.")
    with pytest.raises(backend.DaemonInstallerError) as err:
        _uninstall_with({"/query": _ok(returncode=0), "/delete": denied})
    assert "Access is denied" in str(err.value)
    assert f"schtasks /delete /tn {backend.TASK_NAME} /f" in str(err.value)
