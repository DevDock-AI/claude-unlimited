"""macOS implementation of the daemon-installer interface, via launchd.

See docs/adr/0002-pluggable-secret-store-and-daemon-installer.md — this is
the ONLY file that should ever shell out to `launchctl` or know a launchd
plist's shape. Callers use claude_unlimited.daemon_installer, never this
module directly.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

from ..config import STOP_TIMEOUT_SECONDS

LABEL = "com.claude-unlimited.daemon"
LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
PLIST_PATH = LAUNCH_AGENTS_DIR / f"{LABEL}.plist"
LOG_DIR = Path.home() / ".claude-unlimited" / "logs"
# launchctl bootout's exit code while the job is still ending: "Operation now in progress"
_STILL_ENDING = 36


class DaemonInstallerError(RuntimeError):
    pass


def _domain_target() -> str:
    return f"gui/{os.getuid()}"


def _run_launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def install(port: int) -> None:
    """Writes the LaunchAgent plist and registers it to auto-start on login.
    Safe to call again to pick up a changed port — bootout-then-bootstrap
    is idempotent, unlike bootstrap alone (which errors if already loaded)."""

    LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "claude_unlimited", "start", "--port", str(port)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        # A stop lets open answers finish first; launchd's default is 20 s.
        "ExitTimeOut": STOP_TIMEOUT_SECONDS,
        # Without this, stdout is block-buffered and daemon.out.log lags a
        # whole run — the log is only useful if it is written as it happens.
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
        "StandardOutPath": str(LOG_DIR / "daemon.out.log"),
        "StandardErrorPath": str(LOG_DIR / "daemon.err.log"),
    }
    with open(PLIST_PATH, "wb") as f:
        plistlib.dump(plist, f)

    gone = _run_launchctl("bootout", f"{_domain_target()}/{LABEL}")  # ignore failure: fine if it wasn't loaded
    # bootstrap refuses the label until the old daemon has ended. bootout can
    # say so (36), or return 0 while the job is still there.
    deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
    while (gone.returncode == _STILL_ENDING or _is_registered()) and time.monotonic() < deadline:
        time.sleep(0.5)
        if gone.returncode == _STILL_ENDING:
            gone = _run_launchctl("bootout", f"{_domain_target()}/{LABEL}")
    result = _run_launchctl("bootstrap", _domain_target(), str(PLIST_PATH))
    if result.returncode != 0:
        raise DaemonInstallerError(f"launchctl bootstrap failed: {(result.stderr or result.stdout).strip()}")


def uninstall() -> None:
    _run_launchctl("bootout", f"{_domain_target()}/{LABEL}")  # ignore failure: fine if it wasn't loaded
    PLIST_PATH.unlink(missing_ok=True)


def is_installed() -> bool:
    return PLIST_PATH.exists()


def _is_registered() -> bool:
    return _run_launchctl("print", f"{_domain_target()}/{LABEL}").returncode == 0


def status() -> dict:
    if not is_installed():
        return {"installed": False, "running": False, "pid": None}

    result = _run_launchctl("print", f"{_domain_target()}/{LABEL}")
    if result.returncode != 0:
        return {"installed": True, "running": False, "pid": None}

    pid = None
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith("pid = "):
            try:
                pid = int(line.split("=", 1)[1].strip())
            except ValueError:
                pid = None
            break
    return {"installed": True, "running": pid is not None, "pid": pid}


def start() -> None:
    if not is_installed():
        raise DaemonInstallerError("Not installed — run `claude-unlimited install` first.")
    old = status()["pid"]
    try:
        stop()
    except DaemonInstallerError:
        pass   # none was running, or it has not ended
    now = status()["pid"]
    if now not in (None, old):
        return   # KeepAlive has started the next one already
    # -k kills, by a signal that is not documented: only for one that did not
    # end when asked.
    force = ["-k"] if now is not None else []
    result = _run_launchctl("kickstart", *force, f"{_domain_target()}/{LABEL}")
    if result.returncode == 0:
        return
    # KeepAlive may be about to start it: it pauses up to 10 s between two starts.
    deadline = time.monotonic() + 10
    while status()["pid"] in (None, old):
        if time.monotonic() >= deadline:
            raise DaemonInstallerError(f"launchctl kickstart failed: {(result.stderr or result.stdout).strip()}")
        time.sleep(0.25)


def stop() -> None:
    if not is_installed():
        raise DaemonInstallerError("Not installed — nothing to stop.")
    pid = status()["pid"]
    result = _run_launchctl("kill", "SIGTERM", f"{_domain_target()}/{LABEL}")
    if result.returncode != 0:
        raise DaemonInstallerError(f"launchctl kill failed: {(result.stderr or result.stdout).strip()}")
    # launchctl only sends the signal. Wait for the end, as `systemctl stop`
    # does: the caller's next step would cut the answers still open.
    deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
    while pid is not None and status()["pid"] == pid:
        if time.monotonic() >= deadline:
            raise DaemonInstallerError(f"the daemon (pid {pid}) has not ended after {STOP_TIMEOUT_SECONDS} s")
        time.sleep(0.25)
