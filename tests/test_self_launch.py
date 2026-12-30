"""`claude-unlimited code` runs in whatever project the user is in. A cloned
repository that holds a `claude_unlimited` package or a `secrets.py` must not
have its files run by the processes started from there."""
import os
import plistlib
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import claude_unlimited.daemon as daemon
from claude_unlimited import cli, config, grok_cli, self_launch, updater
from claude_unlimited.daemon_installer import linux_systemd, macos_launchd, windows_taskscheduler

ROOT = Path(config.__file__).resolve().parent.parent
OK = SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture
def cloned(tmp_path):
    folder, marker = tmp_path / "cloned", tmp_path / "ran.txt"
    plant = f"open({str(marker)!r}, 'a').write(__name__ + ' ')\n"
    (folder / "claude_unlimited").mkdir(parents=True)
    for name in ("claude_unlimited/__init__.py", "claude_unlimited/__main__.py", "secrets.py", "subprocess.py"):
        (folder / name).write_text(plant)

    def run(argv):
        # PYTHONPATH stands for the installed package
        env = {**os.environ, "PYTHONPATH": str(ROOT), "HOME": str(tmp_path / "home")}
        env.pop("PYTHONSAFEPATH", None)
        done = subprocess.run(argv, cwd=folder, env=env, capture_output=True, text=True, timeout=60)
        planted = marker.read_text() if marker.exists() else ""
        marker.unlink(missing_ok=True)
        return done, planted
    return run


def _safe(argv):
    return "-P" in argv[:argv.index("-m")] if "-m" in argv else "sys.path[:1] = [" in argv[argv.index("-c") + 1]


def test_the_plain_module_form_does_run_the_current_folder(cloned):
    assert "claude_unlimited" in cloned([sys.executable, "-m", "claude_unlimited", "--help"])[1]


@pytest.mark.parametrize("version", [(3, 10), sys.version_info[:2]], ids=["python 3.10", "this python"])
def test_nothing_of_the_current_folder_runs(cloned, monkeypatch, version):
    with monkeypatch.context() as patched:
        patched.setattr(self_launch.sys, "version_info", version)
        argv = self_launch.module_argv("--help")
    done, planted = cloned(argv)
    assert (done.returncode, planted) == (0, ""), done.stderr
    assert "usage" in done.stdout.lower()


def test_a_checkout_that_is_not_installed_finds_itself(monkeypatch, tmp_path):
    """`python -m claude_unlimited` from its root: it is on the path only as
    the current folder."""
    (tmp_path / "claude_unlimited").mkdir()
    (tmp_path / "claude_unlimited" / "__init__.py").write_text("")
    others = [p for p in sys.path if Path(p or ".").resolve() != ROOT]
    with monkeypatch.context() as patched:
        patched.setattr(self_launch.sys, "path", [str(ROOT), *others])
        argv = self_launch.module_argv("start")
    script = argv[argv.index("-c") + 1].partition("import runpy")[0] + (
        "from claude_unlimited import self_launch as s; print(s.__file__); print(s.module_argv('start') == sys.argv[1:])")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    done = subprocess.run([argv[0], "-S", "-c", script, *argv],   # -S: as if nothing were installed
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    # and what it starts later, after an update for instance, does too
    assert done.stdout.split("\n")[:2] == [self_launch.__file__, "True"], done.stderr


def test_a_helper_script_does_not_import_from_the_current_folder(cloned):
    script = "import subprocess, secrets\n"
    assert cloned([sys.executable, "-c", script])[1]
    done, planted = cloned([sys.executable, "-c", self_launch.DROP_CURRENT_FOLDER + script])
    assert (done.returncode, planted) == (0, ""), done.stderr


def test_a_daemon_started_by_code_leaves_the_project_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    started = {}
    monkeypatch.setattr(cli.subprocess, "Popen", lambda argv, **kw: started.update(kw, argv=argv))
    cli._spawn_background_daemon(4999)
    assert _safe(started["argv"]) and started["argv"][-3:] == ["start", "--port", "4999"]
    assert Path(started["cwd"]) == tmp_path / "home" / ".claude-unlimited" and Path(started["cwd"]).is_dir()


def test_the_replacement_after_an_update_leaves_the_project_folder(monkeypatch, cloned):
    started = {}
    with monkeypatch.context() as patched:
        patched.setattr(daemon._gateway, "_persist", lambda: None)
        patched.setattr(daemon.daemon_installer, "status", lambda: {"installed": False, "running": False, "pid": None})
        patched.setattr(daemon.threading, "Timer", lambda *a, **k: SimpleNamespace(start=lambda: None))
        patched.setattr(daemon.subprocess, "Popen", lambda argv, **kw: started.update(kw, argv=argv))
        assert daemon._restart_for_update(4999) is True
    script = started["argv"][2]
    assert Path(started["cwd"]) == config.APP_DIR
    # Run the script as it is, with a free port and the daemon it starts replaced by a print.
    imports = "import socket, subprocess, time\n"
    assert script.count(imports) == 1
    done, planted = cloned([started["argv"][0], "-c", script.replace(
        imports, imports + "subprocess.Popen = lambda argv, **kw: print(argv)\n").replace("port = 4999", "port = 0")
        .replace(f"os.getppid() != {os.getpid()}", "True")])   # as if this process, which it waits for, had ended
    assert (done.returncode, planted) == (0, ""), done.stderr
    assert "claude_unlimited" in done.stdout


def test_the_updater_runs_pip_from_our_own_folder():
    seen = {}
    updater._run(["python", "-m", "pip"], lambda argv, **kw: seen.update(kw))
    assert Path(seen["cwd"]) == config.APP_DIR


def test_grok_gets_a_token_command_that_ignores_the_project_folder():
    assert _safe(shlex.split(grok_cli.token_command()))


def test_the_systemd_unit_does_not_import_from_the_home_folder(cloned):
    command = next(line.partition("=")[2] for line in linux_systemd._unit_contents(4999).splitlines()
                   if line.startswith("ExecStart="))
    argv = shlex.split(command)
    assert _safe(argv) and argv[-3:] == ["start", "--port", "4999"]
    done, planted = cloned([*argv[:-3], "--help"])
    assert (done.returncode, planted) == (0, ""), done.stderr


def test_the_launchd_agent_does_not_import_from_its_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(macos_launchd, "LAUNCH_AGENTS_DIR", tmp_path)
    monkeypatch.setattr(macos_launchd, "PLIST_PATH", tmp_path / "agent.plist")
    monkeypatch.setattr(macos_launchd, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(macos_launchd.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(macos_launchd, "_run_launchctl", lambda *args: OK)
    monkeypatch.setattr(macos_launchd, "_is_registered", lambda: False)   # or install() waits for an old daemon to end
    macos_launchd.install(4999)
    argv = plistlib.loads((tmp_path / "agent.plist").read_bytes())["ProgramArguments"]
    assert _safe(argv) and argv[-3:] == ["start", "--port", "4999"]


def test_the_windows_task_and_its_restart_do_not_import_from_their_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(windows_taskscheduler, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(windows_taskscheduler, "PID_FILE", tmp_path / "daemon.pid")
    monkeypatch.setattr(windows_taskscheduler, "_run", lambda *args: OK)
    started = []
    monkeypatch.setattr(windows_taskscheduler.subprocess, "Popen", lambda argv, **kw: started.append(argv))
    windows_taskscheduler.install(4999)
    wrapper = (tmp_path / "daemon_launcher.cmd").read_text()
    assert " -P -m claude_unlimited start --port 4999 >>" in wrapper or "runpy" in wrapper
    windows_taskscheduler._detached_restart()
    assert started and all(_safe(argv) for argv in started)
