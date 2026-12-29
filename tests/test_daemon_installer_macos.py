import os
import subprocess

import pytest

import claude_unlimited.daemon_installer.macos_launchd as launchd
from claude_unlimited import config

# The launchd backend is macOS's. These assert its plist layout and launchctl
# invocations, so on Windows they are not a failure, they are inapplicable —
# and a Windows run whose failures are all inapplicable tests tells nobody
# anything about Windows.
pytestmark = pytest.mark.skipif(os.name == "nt", reason="macOS launchd backend")


@pytest.fixture
def isolated_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(launchd, "LAUNCH_AGENTS_DIR", tmp_path / "LaunchAgents")
    monkeypatch.setattr(launchd, "PLIST_PATH", tmp_path / "LaunchAgents" / f"{launchd.LABEL}.plist")
    monkeypatch.setattr(launchd, "LOG_DIR", tmp_path / "logs")
    return tmp_path


class FakeLaunchctl:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def __call__(self, *args):
        self.calls.append(args)
        for prefix, result in self.responses.items():
            if args[: len(prefix)] == prefix:
                return result
        # `print` finds the job only where a test says so
        return subprocess.CompletedProcess(args, 113 if args[0] == "print" else 0, stdout="", stderr="")


def test_is_installed_false_before_install(isolated_paths):
    assert launchd.is_installed() is False


def test_install_writes_plist_and_bootstraps(isolated_paths, monkeypatch):
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "_run_launchctl", fake)

    launchd.install(port=4317)

    assert launchd.is_installed() is True
    assert launchd.LOG_DIR.exists()
    assert any(c[0] == "bootstrap" for c in fake.calls)
    assert any(c[0] == "bootout" for c in fake.calls)  # unload-first for idempotent re-install

    import plistlib

    plist = plistlib.loads(launchd.PLIST_PATH.read_bytes())
    assert plist["Label"] == launchd.LABEL
    assert plist["ProgramArguments"][-2:] == ["--port", "4317"]
    assert plist["RunAtLoad"] is True
    assert plist["ExitTimeOut"] == config.STOP_TIMEOUT_SECONDS   # a stop lets open answers finish


def test_install_raises_on_bootstrap_failure(isolated_paths, monkeypatch):
    fail = subprocess.CompletedProcess(["launchctl"], 1, stdout="", stderr="boom")
    fake = FakeLaunchctl(responses={("bootstrap",): fail})
    monkeypatch.setattr(launchd, "_run_launchctl", fake)

    with pytest.raises(launchd.DaemonInstallerError, match="boom"):
        launchd.install(port=4317)


def test_uninstall_removes_plist_and_boots_out(isolated_paths, monkeypatch):
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "_run_launchctl", fake)
    launchd.install(port=4317)
    assert launchd.is_installed() is True

    launchd.uninstall()
    assert launchd.is_installed() is False
    assert any(c[0] == "bootout" for c in fake.calls)


def test_uninstall_when_never_installed_does_not_raise(isolated_paths, monkeypatch):
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "_run_launchctl", fake)
    launchd.uninstall()  # must not raise


def test_status_not_installed(isolated_paths):
    assert launchd.status() == {"installed": False, "running": False, "pid": None}


def test_status_installed_but_not_running(isolated_paths, monkeypatch):
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "_run_launchctl", fake)
    launchd.install(port=4317)

    not_running = subprocess.CompletedProcess(["launchctl"], 0, stdout="state = not running\n", stderr="")
    monkeypatch.setattr(launchd, "_run_launchctl", FakeLaunchctl(responses={("print",): not_running}))
    result = launchd.status()
    assert result == {"installed": True, "running": False, "pid": None}


def test_status_installed_and_running_parses_pid(isolated_paths, monkeypatch):
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "_run_launchctl", fake)
    launchd.install(port=4317)

    running = subprocess.CompletedProcess(["launchctl"], 0, stdout="state = running\n\tpid = 12345\n", stderr="")
    monkeypatch.setattr(launchd, "_run_launchctl", FakeLaunchctl(responses={("print",): running}))
    result = launchd.status()
    assert result == {"installed": True, "running": True, "pid": 12345}


def test_start_requires_install(isolated_paths, monkeypatch):
    monkeypatch.setattr(launchd, "_run_launchctl", FakeLaunchctl())
    with pytest.raises(launchd.DaemonInstallerError, match="install"):
        launchd.start()


def test_start_kickstarts_when_installed(isolated_paths, monkeypatch):
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "_run_launchctl", fake)
    launchd.install(port=4317)
    launchd.start()
    assert any(c[0] == "kickstart" for c in fake.calls)


def test_stop_requires_install(isolated_paths, monkeypatch):
    monkeypatch.setattr(launchd, "_run_launchctl", FakeLaunchctl())
    with pytest.raises(launchd.DaemonInstallerError, match="install|Not installed"):
        launchd.stop()


def test_stop_kills_when_installed(isolated_paths, monkeypatch):
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "_run_launchctl", fake)
    launchd.install(port=4317)
    launchd.stop()
    assert any(c[0] == "kill" for c in fake.calls)


@pytest.mark.parametrize("bootouts, still_there", [
    ([36, 36, 3], 0),   # 36: still ending, 3: no such job
    ([0], 3),           # bootout reports success at once, and `print` finds the job three more times
    ([36, 0], 2),
])
def test_install_waits_until_the_old_daemon_has_ended(isolated_paths, monkeypatch, bootouts, still_there):
    calls, bootouts, left = [], list(bootouts), [still_there]

    def launchctl(*args):
        calls.append(args[0])
        code = 0
        if args[0] == "bootout":
            code = bootouts.pop(0)
        elif args[0] == "print":
            code = 0 if left[0] else 113
            left[0] = max(0, left[0] - 1)
        elif bootouts or left[0]:   # bootstrap, too early
            code = 5
        return subprocess.CompletedProcess(args, code, stdout="", stderr="Bootstrap failed: 5: Input/output error")
    monkeypatch.setattr(launchd, "_run_launchctl", launchctl)
    monkeypatch.setattr(launchd.time, "sleep", lambda s: None)
    expected = len(bootouts)
    launchd.install(port=4317)
    assert calls.count("bootout") == expected
    assert calls.count("bootstrap") == 1 and calls[-1] == "bootstrap"


def test_install_does_not_wait_for_ever(isolated_paths, monkeypatch):
    now, found = [0.0], subprocess.CompletedProcess(["launchctl"], 0, stdout="state = running\n", stderr="")
    refused = subprocess.CompletedProcess(["launchctl"], 5, stdout="", stderr="Bootstrap failed: 5: Input/output error")
    monkeypatch.setattr(launchd, "_run_launchctl", FakeLaunchctl(responses={("print",): found, ("bootstrap",): refused}))
    monkeypatch.setattr(launchd.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(launchd.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    with pytest.raises(launchd.DaemonInstallerError, match="Input/output error"):
        launchd.install(port=4317)
    assert now[0] == config.STOP_TIMEOUT_SECONDS


def _start(monkeypatch, pids, codes=None):
    """start() on an installed job. `pids`: what launchctl reports, one after
    the other; the last one stays. Returns the calls after the install."""
    monkeypatch.setattr(launchd, "_run_launchctl", FakeLaunchctl())
    launchd.install(port=4317)
    calls, now = [], [0]

    def launchctl(*args):
        calls.append(" ".join(a for a in args if not a.startswith("gui/")))
        pid = (pids.pop(0) if len(pids) > 1 else pids[0]) if args[0] == "print" else None
        return subprocess.CompletedProcess(args, (codes or {}).get(args[0], 0),
                                           stdout=f"\tpid = {pid}\n" if pid else "", stderr="refused")

    def sleep(seconds):
        now[0] += seconds
    monkeypatch.setattr(launchd, "_run_launchctl", launchctl)
    monkeypatch.setattr(launchd.time, "sleep", sleep)
    monkeypatch.setattr(launchd.time, "monotonic", lambda: now[0])
    launchd.start()
    return [c for c in calls if c != "print"]


def test_start_leaves_the_daemon_alone_that_launchd_has_started_by_itself(isolated_paths, monkeypatch):
    # KeepAlive: one more start would end pid 52 and the answers it has begun
    assert _start(monkeypatch, ["41", "41", "41", "41", "52"]) == ["kill SIGTERM"]


def test_start_does_not_kill_when_the_old_daemon_has_ended(isolated_paths, monkeypatch):
    assert _start(monkeypatch, ["41", "41", "41", None]) == ["kill SIGTERM", "kickstart"]


def test_start_accepts_that_launchd_was_faster(isolated_paths, monkeypatch):
    assert _start(monkeypatch, ["41", "41", None, None, "52"], {"kickstart": 37}) == ["kill SIGTERM", "kickstart"]


def test_start_waits_for_a_start_that_launchd_puts_off(isolated_paths, monkeypatch):
    assert _start(monkeypatch, ["41", "41"] + [None] * 20 + ["52"], {"kickstart": 1}) == ["kill SIGTERM", "kickstart"]


def test_start_does_not_kill_a_daemon_that_came_up_meanwhile(isolated_paths, monkeypatch):
    assert _start(monkeypatch, [None, None, "52"], {"kill": 3}) == ["kill SIGTERM"]


def test_start_reports_a_job_that_does_not_come_back(isolated_paths, monkeypatch):
    with pytest.raises(launchd.DaemonInstallerError, match="refused"):
        _start(monkeypatch, ["41", "41", None], {"kickstart": 1})


@pytest.mark.parametrize("codes", [None, {"kill": 1}])
def test_start_forces_when_the_old_daemon_does_not_end(isolated_paths, monkeypatch, codes):
    assert _start(monkeypatch, ["41"], codes) == ["kill SIGTERM", "kickstart -k"]


def test_start_when_none_is_running(isolated_paths, monkeypatch):
    assert _start(monkeypatch, [None], {"kill": 3}) == ["kill SIGTERM", "kickstart"]


def test_reinstall_with_different_port_updates_plist(isolated_paths, monkeypatch):
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "_run_launchctl", fake)
    launchd.install(port=4317)
    launchd.install(port=5000)

    import plistlib

    plist = plistlib.loads(launchd.PLIST_PATH.read_bytes())
    assert plist["ProgramArguments"][-2:] == ["--port", "5000"]
