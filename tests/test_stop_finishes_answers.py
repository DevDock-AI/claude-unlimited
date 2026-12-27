"""A stop lets the answers that are still being sent finish. The daemon runs as
a process of its own here, on a port the system picks and with an empty home."""

import json
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

import claude_unlimited.cli as cli
import claude_unlimited.daemon as daemon

# Every proxied request is answered with one line per 0.5 s, argv[2] of them.
CHILD = """
import os, signal, sys, time
import claude_unlimited.daemon as d

port_file, lines, drain = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
make_server = d.make_server

def make(host, port):
    server = make_server(host, port)
    with open(port_file, "w") as f:
        f.write(str(server.server_address[1]))
    d.ensure_app_dir()   # what the daemon before it on this port left behind
    d._stopping_file(server.server_address[1]).write_text("1")
    return server

def slow(self, method, path):
    self.send_response(200)
    self.end_headers()
    for i in range(lines):
        self.wfile.write(b"line %d\\n" % i)
        time.sleep(0.5)

def uninstall():   # like systemctl, it returns only once the daemon has ended
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(60)

d._DashboardHandler._handle_proxy_request = slow
d.daemon_installer.uninstall = uninstall
d._CSRF_TOKEN = "token"
d.hud.keep_installed = lambda *a: None
d.updater.ensure_cli_aliases = lambda: None
d.STOP_DRAIN_SECONDS = drain
d.make_server = make
d.run_foreground(port=0)
"""

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM: a stop there ends the process at once")


def _connect(port):
    return socket.create_connection(("127.0.0.1", port), timeout=20)


def _ask(port):
    """A request whose answer has begun."""
    sock = _connect(port)
    sock.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Length: 0\r\n\r\n" % port)
    answer = b""
    while b"line 0" not in answer:
        chunk = sock.recv(4096)
        assert chunk, answer
        answer += chunk
    return sock


def _rest(sock):
    data = b""
    try:
        while chunk := sock.recv(4096):
            data += chunk
    except ConnectionResetError:
        pass
    return data


@pytest.fixture
def start(tmp_path):
    started = []

    def run(lines, drain=20):
        port_file = tmp_path / "port"
        proc = subprocess.Popen([sys.executable, "-c", CHILD, str(port_file), str(lines), str(drain)],
                                env={**os.environ, "HOME": str(tmp_path), "PYTHONUNBUFFERED": "1"},
                                stdout=subprocess.PIPE)
        started.append(proc)
        pid_file = tmp_path / ".claude-unlimited" / "daemon.pid"
        deadline = time.monotonic() + 30
        while not (pid_file.exists() and pid_file.read_text() == str(proc.pid)):
            assert proc.poll() is None and time.monotonic() < deadline, "the daemon did not come up"
            time.sleep(0.1)
        proc.stdout.close()   # the terminal it was started from is gone
        return proc, int(port_file.read_text()), pid_file

    yield run
    for proc in started:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_an_open_answer_finishes_and_nothing_new_is_accepted(start, sig):
    proc, port, pid_file = start(lines=8)
    sock = _ask(port)
    proc.send_signal(sig)
    time.sleep(1.5)
    assert proc.poll() is None
    with pytest.raises(ConnectionRefusedError):
        _connect(port)
    assert b"line 7" in _rest(sock)
    assert proc.wait(timeout=20) == 0
    assert not pid_file.exists()


def test_the_wait_has_an_end(start):
    proc, port, _ = start(lines=60, drain=2)
    sock = _ask(port)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=20) == 0
    assert b"line 59" not in _rest(sock)


def test_a_second_ctrl_c_ends_the_wait(start):
    proc, port, _ = start(lines=60, drain=60)
    sock = _ask(port)   # held, or the client is gone and the answer with it
    proc.send_signal(signal.SIGINT)
    time.sleep(1.5)
    assert proc.poll() is None
    proc.send_signal(signal.SIGINT)
    assert proc.wait(timeout=20) == 0
    sock.close()


def test_a_connection_that_never_asked_does_not_hold_the_stop(start):
    proc, port, _ = start(lines=1, drain=60)
    with _connect(port):
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=20) == 0


def test_a_request_that_stops_the_service_does_not_wait_for_itself(start):
    """Settings -> Daemon turns the service off from inside the daemon."""
    proc, port, _ = start(lines=1, drain=60)
    with _connect(port) as sock:
        sock.sendall(b"POST /api/service/uninstall HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
                     b"X-CSRF-Token: token\r\nContent-Length: 0\r\n\r\n" % port)
        assert proc.wait(timeout=20) == 0


def test_the_pid_file_of_a_replacement_is_left_alone(start):
    proc, port, pid_file = start(lines=1)
    pid_file.write_text("1")
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=20)
    assert pid_file.read_text() == "1"


def test_the_update_helper_waits_for_the_old_daemon_to_end(monkeypatch, tmp_path):
    """The port is free as soon as the old daemon stops accepting, while its
    last answers are still being sent."""
    real_popen, helpers = subprocess.Popen, []
    monkeypatch.setattr(daemon._gateway, "_persist", lambda: None)
    monkeypatch.setattr(daemon.daemon_installer, "status", lambda: {"installed": False})
    monkeypatch.setattr(daemon.subprocess, "Popen", lambda cmd, **k: helpers.append(cmd))
    monkeypatch.setattr(daemon.threading, "Timer", lambda *a: type("T", (), {"start": lambda self: None})())
    daemon._restart_for_update(0)   # 0: the helper finds its port free at once

    # Its parent, this process, is alive; what it would start is replaced.
    started = tmp_path / "started"
    script = helpers[0][2].replace("subprocess.Popen(", f"open({json.dumps(str(started))}, 'w').close(); str(")
    helper = real_popen([sys.executable, "-c", script.replace("start_new_session=True", "")])
    try:
        time.sleep(2)
        assert helper.poll() is None and not started.exists()
    finally:
        helper.kill()
        helper.wait()


@pytest.mark.parametrize("in_pid_file", [True, False])
def test_the_cli_waits_until_the_old_daemon_has_ended(start, tmp_path, monkeypatch, in_pid_file):
    proc, port, pid_file = start(lines=8)
    if not in_pid_file:
        pid_file.unlink()
        monkeypatch.setattr(cli, "_pids_listening_on", lambda port: [proc.pid])
        monkeypatch.setattr(cli, "_is_our_daemon", lambda pid: True)
    sock = _ask(port)
    monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path))
    cli._stop_running_daemon(port)
    assert proc.poll() == 0
    assert b"line 7" in _rest(sock)


@pytest.mark.parametrize("in_pid_file", [True, False])
def test_a_daemon_that_does_not_end_is_killed(start, tmp_path, monkeypatch, in_pid_file):
    proc, port, pid_file = start(lines=60, drain=60)
    if not in_pid_file:
        pid_file.unlink()
        monkeypatch.setattr(cli, "_pids_listening_on", lambda port: [proc.pid])
        monkeypatch.setattr(cli, "_is_our_daemon", lambda pid: True)
    sock = _ask(port)
    monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(cli, "STOP_TIMEOUT_SECONDS", 1)
    cli._stop_running_daemon(port)
    assert proc.wait(timeout=5) == -signal.SIGKILL
    sock.close()


@pytest.mark.parametrize("asked_while", ["it finishes an answer", "the next one starts"])
@pytest.mark.parametrize("comes_back", [True, False])
def test_cu_code_waits_for_a_daemon_that_is_stopping(start, tmp_path, monkeypatch, comes_back, asked_while):
    """Its port is closed already. A daemon started now would keep the port
    from the one that the service manager starts next."""
    proc, port, _ = start(lines=4)
    sock = _ask(port)
    proc.send_signal(signal.SIGTERM)
    marker = tmp_path / ".claude-unlimited" / f"daemon-{port}.stopping"
    deadline = time.monotonic() + 10
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert proc.poll() is None
    if asked_while == "the next one starts":
        proc.wait(timeout=20)
    monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds, sleep=time.sleep: sleep(seconds / 10))
    spawned, probes = [], []

    def probe(*args, **kwargs):   # the next one needs two more looks after the old one has ended
        probes.append(proc.poll())
        return bool(spawned) or (comes_back and probes.count(0) > 2)
    monkeypatch.setattr(cli, "_probe_health", probe)
    monkeypatch.setattr(cli, "_spawn_background_daemon", lambda port: spawned.append(proc.poll()))
    assert cli._wait_for_stopping_daemon(port + 1) is False   # another port is not its business
    assert cli._ensure_daemon(port) is True
    assert spawned == ([] if comes_back else [0])   # 0: only after the old one had ended
    assert b"line 3" in _rest(sock)


@pytest.mark.parametrize("starts_after, own", [(10, 0), (None, 1)])
def test_cu_code_waits_as_long_as_launchd_may_hold_a_start_back(monkeypatch, starts_after, own):
    slept, spawned = [0.0], []
    monkeypatch.setattr(cli, "_wait_for_stopping_daemon", lambda port: True)
    monkeypatch.setattr(cli, "_probe_health", lambda *args, **kwargs: bool(spawned) or (
        starts_after is not None and slept[0] >= starts_after))
    monkeypatch.setattr(cli, "_spawn_background_daemon", lambda port: spawned.append(port))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: slept.__setitem__(0, slept[0] + seconds))
    assert cli._ensure_daemon(4999) is True
    assert len(spawned) == own


def test_cu_code_does_not_rely_on_the_last_answer_of_a_stopping_daemon(start, tmp_path, monkeypatch):
    """Told to stop, it answers one more request and closes its port after it."""
    proc, port, _ = start(lines=1)
    monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path))
    ask, answered_by_the_next = cli._probe_health, []

    def probe(*args, **kwargs):   # the next one is there as soon as the old one has ended
        answered_by_the_next.append(proc.poll() is not None)
        return answered_by_the_next[-1] or ask(*args, **kwargs)
    monkeypatch.setattr(cli, "_probe_health", probe)
    monkeypatch.setattr(cli, "_spawn_background_daemon", lambda port: pytest.fail("starts one of its own"))
    proc.send_signal(signal.SIGTERM)
    assert cli._ensure_daemon(port) is True
    assert answered_by_the_next[-1]


def test_the_next_daemon_removes_the_marker(start, tmp_path):
    other = tmp_path / ".claude-unlimited" / "daemon-0.stopping"   # of another port
    other.parent.mkdir(exist_ok=True)
    other.write_text("1")
    proc, port, _ = start(lines=1)   # its own is there when it starts, see CHILD
    assert [p.name for p in other.parent.glob("*.stopping")] == [other.name]
    own = other.with_name(f"daemon-{port}.stopping")
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=20)
    assert own.read_text() == str(proc.pid)


def test_a_marker_that_no_daemon_followed_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path))
    marker = tmp_path / ".claude-unlimited" / "daemon-4317.stopping"
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(str(os.getpid()))   # the pid belongs to another process by now
    monkeypatch.setattr(cli, "_wait_until_gone", lambda pid: pytest.fail("waits for a stranger"))
    now = time.time()
    monkeypatch.setattr(cli.time, "time", lambda: now + 60)
    assert cli._wait_for_stopping_daemon(4317) is False
