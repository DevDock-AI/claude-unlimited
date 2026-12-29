import json
import socket
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import claude_unlimited.cli as cli
import claude_unlimited.daemon_installer as daemon_installer
import claude_unlimited.i18n as i18n
import claude_unlimited.profiles as profile_repo
import claude_unlimited.secret_store as secret_store


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    # doctor self-heals the CLI launchers; never touch the real ~/.local/bin.
    monkeypatch.setattr(cli.updater, "ensure_cli_aliases", lambda *a, **kw: None)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "DOCTOR_PROBE_SECONDS", 60)  # a busy test machine
    # The client's end of an open connection: nobody else can take that port, and
    # doctor never looks at a real daemon on the default port. Not a port that is
    # only bound: Linux refuses a connection to it, macOS leaves it to time out.
    with socket.create_server(("127.0.0.1", 0)) as server, socket.create_connection(server.getsockname()) as taken:
        yield taken.getsockname()[1]


@contextmanager
def _answering(body: bytes, status: int = 200):
    """A real HTTP server that gives every request the same answer; yields its port."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            thread.join()


def test_doctor_reports_notifications_availability(env, capsys):
    cli.doctor(env)
    out = capsys.readouterr().out
    assert "Desktop notifications:" in out


def test_doctor_reports_service_not_installed(env, monkeypatch, capsys):
    monkeypatch.setattr(daemon_installer, "status", lambda: {"installed": False, "running": False, "pid": None})
    cli.doctor(env)
    out = capsys.readouterr().out
    assert "Background service: not installed" in out


def test_doctor_reports_service_installed_and_running(env, monkeypatch, capsys):
    monkeypatch.setattr(daemon_installer, "status", lambda: {"installed": True, "running": True, "pid": 42})
    cli.doctor(env)
    out = capsys.readouterr().out
    assert "Background service: installed — running (pid 42)" in out


def test_doctor_names_the_secret_store_in_use(env, monkeypatch, capsys):
    cli.doctor()
    assert f"Secret store: OK — {secret_store.BACKEND_NAME} backend loaded" in capsys.readouterr().out

    monkeypatch.setattr(secret_store, "store_in_use", lambda: "encrypted file in /x/secrets, chosen on this machine")
    cli.doctor()
    assert "Secret store: OK — encrypted file in /x/secrets, chosen on this machine" in capsys.readouterr().out


def test_secret_store_command_shows_the_store_and_turns_the_file_on(env, monkeypatch, capsys):
    chosen = []
    monkeypatch.setattr(secret_store, "use_file_store", lambda: chosen.append(1) or "/x/secrets")
    assert cli.main(["secret-store"]) == 0
    assert f"Secret store: {secret_store.BACKEND_NAME} backend loaded" in capsys.readouterr().out
    assert chosen == []   # showing it changes nothing

    assert cli.main(["secret-store", "file"]) == 0
    out = capsys.readouterr().out
    assert chosen == [1]
    assert "/x/secrets" in out and "not from a process running as you" in out


def test_secret_store_command_says_why_it_could_not(env, monkeypatch, capsys):
    def refuse():
        raise RuntimeError("only Linux has a choice of store")
    monkeypatch.setattr(secret_store, "use_file_store", refuse)
    assert cli.main(["secret-store", "file"]) == 1
    assert "only Linux has a choice of store" in capsys.readouterr().err


def test_doctor_reports_available_languages(env, capsys):
    cli.doctor(env)
    out = capsys.readouterr().out
    langs = i18n.list_locales()
    for code in langs:
        assert code in out
    assert "current: en" in out


@pytest.mark.parametrize("text, reason", [
    ('{\n  "profiles": [\n', "line 3"),
    ('{"profiles": [{"name": "no id"}]}', "KeyError: 'id'"),
    ("[]", "AttributeError"),
])
def test_doctor_names_an_unreadable_config_and_checks_the_rest(env, tmp_path, capsys, text, reason):
    (tmp_path / "config.json").write_text(text)
    assert cli.doctor(env) == 1
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if line.startswith("Config: UNREADABLE"))
    assert str(tmp_path / "config.json") in line and reason in line
    assert "Live proxy:" in out and "Background service:" in out and "NEEDS ATTENTION" in out


def test_doctor_says_how_to_start_a_stopped_daemon(env, capsys):
    assert cli.doctor(env) == 0
    assert f"Live proxy: not running on port {env} — start it with `claude-unlimited start --port {env}`" \
        in capsys.readouterr().out


@pytest.mark.parametrize("version, line", [
    (cli.__version__, "Live proxy: running"),
    ("0.0.1", f"version 0.0.1 answers on port {{port}}, but {cli.__version__} is installed"),
])
def test_doctor_compares_the_running_version_with_the_installed_one(env, capsys, version, line):
    with _answering(json.dumps({"status": "ok", "version": version}).encode()) as port:
        assert cli.main(["doctor", "--port", str(port)]) == 0
    assert line.format(port=port) in capsys.readouterr().out


@pytest.mark.parametrize("body, status", [(b"<html>", 200), (b"[]", 200), (b"\xff", 200), (b"{}", 404)])
def test_doctor_names_a_port_held_by_another_program(env, capsys, body, status):
    with _answering(body, status) as port:
        assert cli.doctor(port) == 1
    assert f"Live proxy: port {port} is held by a program" in capsys.readouterr().out


def test_a_program_that_does_not_speak_http_is_not_taken_for_the_daemon():
    with socket.create_server(("127.0.0.1", 0)) as server:
        def greet():
            conn, _ = server.accept()
            conn.sendall(b"SSH-2.0-example\r\n")
            conn.recv(1024)
            conn.close()
        thread = threading.Thread(target=greet, daemon=True)
        thread.start()
        assert cli._running_version("127.0.0.1", server.getsockname()[1], timeout=30) is None
        thread.join()
