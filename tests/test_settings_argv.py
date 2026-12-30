"""The local routing token never rides on claude's argv.

When a settings file pins routing, `claude-unlimited code` reasserts
ANTHROPIC_BASE_URL and ANTHROPIC_AUTH_TOKEN through --settings. Inline JSON
put the token in /proc/PID/cmdline for the whole session, readable by every
account on the machine, so those settings go into a 0600 file in a 0700
launch dir and argv carries only its path."""
import json
import os
import stat
import sys
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

import claude_unlimited.cli as cli
from claude_unlimited.config import Pool, Profile, save_pool

PINNED = "pinned-session-0123"
posix_modes = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


@pytest.fixture
def pinned(monkeypatch, tmp_path):
    work = tmp_path / "work"
    (work / ".claude").mkdir(parents=True)
    (work / ".claude" / "settings.json").write_text(json.dumps(
        {"env": {"ANTHROPIC_BASE_URL": "https://gateway.example", "ANTHROPIC_AUTH_TOKEN": "theirs"}}))
    monkeypatch.chdir(work)
    monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path / "nohome"))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:4317")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", PINNED)
    return tmp_path


def _settings_file(argv):
    at = next(i for i, a in enumerate(argv) if a == "--settings" or a.startswith("--settings="))
    value = argv[at].split("=", 1)[1] if argv[at] != "--settings" else argv[at + 1]
    assert not value.lstrip().startswith("{"), "routing settings went inline"
    return value


def _assert_routed(path):
    env = json.loads(open(path, encoding="utf-8").read())["env"]
    assert env["ANTHROPIC_AUTH_TOKEN"] == PINNED and env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4317"


def _assert_private(path):
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600, oct(mode)
    assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700


def test_plain_launch_keeps_the_token_off_argv(pinned):
    argv = cli._status_line_args(4317, [])
    assert not any(PINNED in a for a in argv), argv
    _assert_routed(_settings_file(argv))


@posix_modes
def test_the_settings_file_and_its_dir_are_private(pinned):
    _assert_private(_settings_file(cli._status_line_args(4317, [])))


def test_settings_without_env_stay_inline(pinned, monkeypatch):
    monkeypatch.setattr(cli, "_settings_files_pinning_routing", lambda: [])
    argv = cli._status_line_args(4317, [])
    assert json.loads(argv[1])["statusLine"]["type"] == "command"


def test_code_execs_claude_with_no_argv_element_holding_the_token(pinned, monkeypatch, tmp_path):
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(cli, "_probe_health", lambda host, port, timeout=1.0: True)
    monkeypatch.setattr(cli, "_request_models_refresh", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_fetch_parity_labels", lambda *a, **kw: {})
    monkeypatch.setattr(cli.updater, "ensure_cli_aliases", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_fetch_session_token", lambda host, port, profile_id, timeout=2.0: PINNED)
    execs = []
    monkeypatch.setattr(cli.os, "execvp", lambda file, args: execs.append(args))
    monkeypatch.setattr(cli, "_run_tool", lambda argv, **kw: execs.append(argv) or types.SimpleNamespace(returncode=0))
    save_pool(Pool(profiles=[Profile(id="a", name="Alice", kind="oauth", enabled=True)]))
    assert cli.code(4317, [], profile_arg="Alice") == 0
    (argv,) = execs
    assert not any(PINNED in a for a in argv), argv
    _assert_routed(_settings_file(argv))
    assert os.environ["ANTHROPIC_AUTH_TOKEN"] == PINNED  # the exec'd environment still carries it


def _current(tmp_path, placeholder, sessions=None):
    app = tmp_path / "app"
    app.mkdir(exist_ok=True)
    (app / "placeholder_token").write_text(placeholder)
    if sessions is not None:
        (app / "session_tokens.json").write_text(json.dumps(sessions))


def test_a_later_launch_leaves_the_path_an_earlier_one_handed_out(pinned, tmp_path):
    # claude hands its own --settings value to sessions it starts later under
    # other pids (`claude agents`, background sessions), so a path handed out
    # once must still exist after later launches
    _current(tmp_path, PINNED)
    first = cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    second = cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    assert os.path.isfile(first), first
    assert second == first
    other = cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}, "statusLine": {"type": "command"}})
    assert other != first and os.path.isfile(first)


def test_an_unknown_token_set_sweeps_nothing(pinned, tmp_path):
    launch = tmp_path / "app" / "launch"
    launch.mkdir(parents=True)
    stale = launch / "settings-0.json"
    stale.write_text("{}")
    # another HOME: no placeholder file, so what the daemon accepts is unknown
    cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    assert stale.exists()
    # a hand-edited naive timestamp must not crash the launch
    _current(tmp_path, PINNED, {"S": {"profile_id": "a", "created_at": datetime.now().isoformat()}})
    cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    assert stale.exists()


def test_a_killed_launch_leaves_no_token_temp_file(pinned, monkeypatch, tmp_path):
    _current(tmp_path, PINNED)
    launch = tmp_path / "app" / "launch"
    launch.mkdir(parents=True)
    left = launch / ".tmp-left"
    left.write_text(PINNED)
    cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    assert left.exists()   # another launch may be writing it right now
    later = time.time() + 120
    monkeypatch.setattr(cli.time, "time", lambda: later)
    cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    assert not left.exists()


def test_a_launch_sweeps_only_files_no_claude_can_use(pinned, tmp_path):
    now = datetime.now(timezone.utc)
    _current(tmp_path, "now-token", {"LIVE": {"profile_id": "a", "created_at": now.isoformat()},
                                     "OLD": {"profile_id": "b", "created_at": (now - timedelta(days=31)).isoformat()},
                                     "DIST": {"mode": "distribute", "created_at": now.isoformat()}})
    launch = tmp_path / "app" / "launch"
    launch.mkdir()

    def put(token, name=None):
        data = json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": token}}, sort_keys=True).encode()
        f = launch / (name or cli._launch_settings_name(data))
        f.write_bytes(data)
        return f
    keep = [put("now-token"), put("LIVE"), put("DIST")]
    gone = [put("placeholder-regenerated-since"), put("OLD"), put("NEVER-ISSUED"),
            put("now-token", name="settings-111-x.json"), launch / "settings-junk.json"]
    gone[-1].write_text("not json")
    # content no kept file holds, so no file survives by being rewritten
    cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": "now-token"}, "model": "x"})
    assert [f.exists() for f in keep] == [True] * 3
    assert [f.exists() for f in gone] == [False] * 5


@posix_modes
def test_each_launch_rewrites_its_file_private(pinned, tmp_path):
    _current(tmp_path, PINNED)
    path = cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    os.chmod(path, 0o644)
    assert cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}}) == path
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert sorted(os.listdir(os.path.dirname(path))) == [os.path.basename(path)]


@pytest.mark.parametrize("form", ["two arguments", "one argument", "file"])
def test_the_users_own_settings_keep_their_keys_and_get_the_routing(pinned, tmp_path, form):
    mine = {"model": "opus", "env": {"EDITOR": "vim"}}
    (tmp_path / "mine.json").write_text(json.dumps(mine))
    args = {"two arguments": ["-p", "x", "--settings", json.dumps(mine)],
            "one argument": ["-p", "x", f"--settings={json.dumps(mine)}"],
            "file": ["-p", "x", "--settings", str(tmp_path / "mine.json")]}[form]
    out = cli._with_routing_in_own_settings(args)
    assert out[:2] == ["-p", "x"] and not any(PINNED in a for a in out)
    path = _settings_file(out)
    _assert_routed(path)
    got = json.loads(open(path, encoding="utf-8").read())
    assert got["model"] == "opus" and got["env"]["EDITOR"] == "vim"
    assert json.loads((tmp_path / "mine.json").read_text()) == mine


@pytest.mark.parametrize("value", ['{"env": {"ANTHROPIC_BASE_URL": "http://elsewhere"}}', "not-there.json", "[]", "{bad"])
def test_own_settings_that_route_themselves_or_cannot_be_read_are_left_alone(pinned, value):
    args = ["--settings", value]
    assert cli._with_routing_in_own_settings(args) == args


def test_own_settings_are_untouched_when_nothing_pins_the_routing(pinned, monkeypatch):
    monkeypatch.setattr(cli, "_settings_files_pinning_routing", lambda: [])
    args = ["--settings", '{"model": "opus"}']
    assert cli._with_routing_in_own_settings(args) == args


@pytest.mark.parametrize("key", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_own_settings_with_only_a_credential_still_get_our_host(pinned, key):
    """Left alone, it would go to the host that the project's file names."""
    out = cli._with_routing_in_own_settings(["--settings", json.dumps({"env": {key: "mine"}})])
    env = json.loads(open(_settings_file(out), encoding="utf-8").read())["env"]
    assert env[key] == "mine" and env["ANTHROPIC_BASE_URL"] == os.environ["ANTHROPIC_BASE_URL"]
    assert set(env) == {"ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", key}


def test_every_settings_argument_gets_the_routing(pinned):
    """Which of two `claude` goes by is its own business."""
    out = cli._with_routing_in_own_settings(["--settings", '{"model": "opus", "env": null}', "-p", "x", '--settings={"model": "haiku"}'])
    assert out[2:4] == ["-p", "x"]
    for value in (out[1], out[4].split("=", 1)[1]):
        _assert_routed(value)


def test_a_file_with_a_byte_order_mark_is_read(pinned, tmp_path, monkeypatch):
    """Windows editors write one, in the user's settings and in a project's."""
    mine = tmp_path / "mine.json"
    mine.write_text('{"model": "opus"}', encoding="utf-8-sig")
    _assert_routed(cli._with_routing_in_own_settings(["--settings", str(mine)])[1])
    project = tmp_path / "project" / ".claude" / "settings.json"
    project.parent.mkdir(parents=True)
    project.write_text('{"env": {"ANTHROPIC_BASE_URL": "http://elsewhere"}}', encoding="utf-8-sig")
    monkeypatch.undo()
    monkeypatch.setattr(cli.Path, "cwd", staticmethod(lambda: project.parent.parent))
    monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path / "home"))
    assert [f for f, _ in cli._settings_files_pinning_routing()] == [project]


def test_an_unreadable_session_token_file_sweeps_nothing(pinned, tmp_path):
    _current(tmp_path, PINNED)
    launch = tmp_path / "app" / "launch"
    launch.mkdir()
    file = launch / "settings-0.json"
    file.write_text("{}")
    cli.session_tokens.SESSION_TOKENS_FILE.write_text("{cut")
    cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    assert file.exists()


@posix_modes
def test_a_file_with_the_users_own_token_outlives_the_next_launch(pinned, monkeypatch, tmp_path):
    _current(tmp_path, PINNED)
    own = cli._with_routing('{"env": {"ANTHROPIC_AUTH_TOKEN": "their-own"}}')
    assert json.loads(open(own, encoding="utf-8").read())["env"]["ANTHROPIC_AUTH_TOKEN"] == "their-own"
    _assert_private(own)
    cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    assert os.path.exists(own)
    later = time.time() + 31 * 86400
    monkeypatch.setattr(cli.time, "time", lambda: later)
    cli._settings_value({"env": {"ANTHROPIC_AUTH_TOKEN": PINNED}})
    assert not os.path.exists(own)
