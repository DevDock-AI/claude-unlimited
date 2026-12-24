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


def test_doctor_reports_notifications_availability(env, capsys):
    cli.doctor()
    out = capsys.readouterr().out
    assert "Desktop notifications:" in out


def test_doctor_reports_service_not_installed(env, monkeypatch, capsys):
    monkeypatch.setattr(daemon_installer, "status", lambda: {"installed": False, "running": False, "pid": None})
    cli.doctor()
    out = capsys.readouterr().out
    assert "Background service: not installed" in out


def test_doctor_reports_service_installed_and_running(env, monkeypatch, capsys):
    monkeypatch.setattr(daemon_installer, "status", lambda: {"installed": True, "running": True, "pid": 42})
    cli.doctor()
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
    cli.doctor()
    out = capsys.readouterr().out
    langs = i18n.list_locales()
    for code in langs:
        assert code in out
    assert "current: en" in out
