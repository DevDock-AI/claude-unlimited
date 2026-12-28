from types import SimpleNamespace

import claude_unlimited.daemon as daemon
from claude_unlimited import placeholder_token


def test_starting_the_daemon_prints_no_token(monkeypatch, tmp_path, capsys):
    """The services write stdout to daemon.out.log or the journal."""
    def serve():
        raise KeyboardInterrupt
    monkeypatch.setattr(daemon, "make_server", lambda host, port: SimpleNamespace(
        serve_forever=serve, server_close=lambda: None, finish_answers=lambda seconds: None,
        server_address=(host, port), server_port=port))
    monkeypatch.setattr(daemon.threading, "Thread", lambda *a, **k: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(daemon.updater, "ensure_cli_aliases", lambda: None)
    monkeypatch.setattr(daemon, "PID_FILE", tmp_path / "daemon.pid")
    monkeypatch.setattr(daemon.signal, "signal", lambda signum, handler: None)   # Ctrl-C still ends the test run
    daemon.run_foreground(port=4999)
    printed = capsys.readouterr()
    assert daemon._CSRF_TOKEN not in printed.out + printed.err
    assert placeholder_token.get_or_create() not in printed.out + printed.err
