"""Tests for the Antigravity MCP bridge status/setup helpers and daemon API."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import claude_unlimited.antigravity_bridge as agy_bridge
import claude_unlimited.daemon as daemon
import claude_unlimited.profiles as profile_repo


def _completed(
    cmd: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=cmd, returncode=returncode, stdout=stdout, stderr=stderr
    )


class FakeSecretStore:
    def __init__(self):
        self.tokens = {}

    def set_token(self, profile_id, token):
        self.tokens[profile_id] = token

    def get_token(self, profile_id):
        return self.tokens[profile_id]

    def delete_token(self, profile_id):
        self.tokens.pop(profile_id, None)

    def has_token(self, profile_id):
        return profile_id in self.tokens


@pytest.fixture
def running_server(monkeypatch, tmp_path):
    monkeypatch.setattr(profile_repo, "secret_store", FakeSecretStore())
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")

    server = daemon.make_server(host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", daemon._CSRF_TOKEN
    finally:
        server.shutdown()
        thread.join(timeout=2)


def _get(base: str, path: str):
    with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
        return resp.status, json.loads(resp.read())


def _post(base: str, path: str, payload: bytes, token: str | None = None):
    req = urllib.request.Request(f"{base}{path}", data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    if token is not None:
        req.add_header("X-CSRF-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


# ---- Registration inspection helpers ---------------------------------------


def test_is_claude_mcp_registered_reads_claude_json(tmp_path: Path):
    cfg = tmp_path / ".claude.json"
    assert agy_bridge.is_claude_mcp_registered(cfg) is False

    cfg.write_text("{not valid json", encoding="utf-8")
    assert agy_bridge.is_claude_mcp_registered(cfg) is False

    cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    assert agy_bridge.is_claude_mcp_registered(cfg) is False

    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "antigravity": {
                        "command": "claude-unlimited",
                        "args": ["antigravity-mcp"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    assert agy_bridge.is_claude_mcp_registered(cfg) is True


def test_is_agy_mcp_registered_parses_mcp_list():
    real_output = (
        "NAME              TYPE   STATUS   COMMAND\n"
        "claude-unlimited  stdio  enabled  claude-unlimited antigravity-mcp --direction claude\n"
    )
    calls: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        calls.append(cmd)
        return _completed(cmd, stdout=real_output)

    assert agy_bridge.is_agy_mcp_registered(binary="/usr/local/bin/agy", runner=fake_runner) is True
    assert calls == [["/usr/local/bin/agy", "mcp", "list"]]


def test_is_agy_mcp_registered_handles_missing_and_non_matching(monkeypatch):
    monkeypatch.setattr(agy_bridge.shutil, "which", lambda _name: None)
    monkeypatch.setattr(agy_bridge, "_default_extra_bin_dirs", lambda: ())
    assert agy_bridge.is_agy_mcp_registered() is False

    def other_runner(cmd, **kwargs):
        return _completed(cmd, stdout="claude-unlimited-other  stdio  enabled  foo\n")

    assert agy_bridge.is_agy_mcp_registered(binary="/fake/agy", runner=other_runner) is False

    def failing_runner(cmd, **kwargs):
        return _completed(cmd, returncode=1, stderr="boom")

    assert agy_bridge.is_agy_mcp_registered(binary="/fake/agy", runner=failing_runner) is False


def test_bridge_status_combines_agy_agents_and_registrations(tmp_path: Path):
    agy_bridge.reset_quota_cache()
    cfg = tmp_path / ".claude.json"
    cfg.write_text(
        json.dumps({"mcpServers": {"antigravity": {"command": "claude-unlimited"}}}),
        encoding="utf-8",
    )

    def fake_runner(cmd, **kwargs):
        if cmd[1:] == ["agent"]:
            return _completed(cmd, stdout="default\narchitect\n")
        if cmd[1:] == ["mcp", "list"]:
            return _completed(
                cmd,
                stdout="claude-unlimited  stdio  enabled  claude-unlimited antigravity-mcp --direction claude\n",
            )
        raise AssertionError(f"unexpected command: {cmd}")

    usage_file = tmp_path / "antigravity_usage.json"
    status = agy_bridge.bridge_status(
        binary="/opt/bin/agy",
        claude_json_path=cfg,
        usage_path=usage_file,
        runner=fake_runner,
    )
    assert status == {
        "installed": True,
        "binary_path": "/opt/bin/agy",
        "agents": ["default", "architect"],
        "claude_registered": True,
        "agy_registered": True,
        "usage": agy_bridge.read_usage(usage_path=usage_file),
        "live_runs": [],
        "quota": status["quota"],
    }
    assert set(status["quota"]) == {"pools", "fetched_at"}
    agy_bridge.reset_quota_cache()


def test_bridge_status_when_agy_not_installed(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(agy_bridge.shutil, "which", lambda _name: None)
    monkeypatch.setattr(agy_bridge, "_default_extra_bin_dirs", lambda: ())
    usage_file = tmp_path / "antigravity_usage.json"
    status = agy_bridge.bridge_status(
        claude_json_path=tmp_path / "missing.json",
        usage_path=usage_file,
    )
    assert status == {
        "installed": False,
        "binary_path": None,
        "agents": [],
        "claude_registered": False,
        "agy_registered": False,
        "usage": agy_bridge.read_usage(usage_path=usage_file),
        "live_runs": [],
        "quota": {"pools": [], "fetched_at": None},
    }


def test_bridge_status_includes_quota_when_installed(tmp_path: Path):
    agy_bridge.reset_quota_cache()

    def fake_runner(cmd, **kwargs):
        if cmd[1:] == ["usage"]:
            return _completed(cmd, stdout="Gemini Models\tWeekly Limit Remaining\t50%\t2026-12-14T19:40:52Z\n")
        return _completed(cmd, stdout="")

    kw = dict(binary="/opt/bin/agy", claude_json_path=tmp_path / "x.json",
              usage_path=tmp_path / "u.json", runner=fake_runner)
    agy_bridge.bridge_status(**kw)  # first call starts the async fetch
    import time
    for _ in range(100):
        quota = agy_bridge.bridge_status(**kw)["quota"]
        if quota["pools"]:
            break
        time.sleep(0.02)
    assert quota["pools"] == [{"pool": "Gemini Models", "window": "weekly",
                               "remaining_percent": 50, "resets_at": "2026-12-14T19:40:52Z"}]
    assert quota["fetched_at"]
    agy_bridge.reset_quota_cache()


# ---- configure_mcp ---------------------------------------------------------


def test_configure_mcp_enable_claude_only(tmp_path: Path):
    cfg = tmp_path / ".claude.json"
    cmds: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        cmds.append(cmd)
        if cmd[1:3] == ["mcp", "add"]:
            cfg.write_text(
                json.dumps({"mcpServers": {"antigravity": {"command": "claude-unlimited"}}}),
                encoding="utf-8",
            )
            return _completed(cmd)
        if cmd[1:] == ["agent"]:
            return _completed(cmd, stdout="default\n")
        if cmd[1:] == ["mcp", "list"]:
            return _completed(cmd, stdout="")
        return _completed(cmd)

    res = agy_bridge.configure_mcp(
        enabled=True,
        bidirectional=False,
        claude_bin="/usr/bin/claude",
        agy_bin="/usr/bin/agy",
        runner=fake_runner,
        claude_json_path=cfg,
    )
    assert res["ok"] is True
    assert res["errors"] == []
    assert cmds[0] == [
        "/usr/bin/claude",
        "mcp",
        "add",
        "--scope",
        "user",
        "antigravity",
        "--",
        "claude-unlimited",
        "antigravity-mcp",
    ]
    assert not any(c[0] == "/usr/bin/agy" and c[1:3] == ["mcp", "add"] for c in cmds)
    assert res["status"]["claude_registered"] is True
    assert res["status"]["agy_registered"] is False


def test_configure_mcp_enable_and_disable_bidirectional(tmp_path: Path):
    cfg = tmp_path / ".claude.json"
    cmds: list[list[str]] = []
    agy_registered = False

    def fake_runner(cmd, **kwargs):
        nonlocal agy_registered
        cmds.append(cmd)
        if cmd[0] == "/usr/bin/claude" and cmd[1:3] == ["mcp", "add"]:
            cfg.write_text(json.dumps({"mcpServers": {"antigravity": {}}}), encoding="utf-8")
            return _completed(cmd)
        if cmd[0] == "/usr/bin/claude" and cmd[1:3] == ["mcp", "remove"]:
            cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
            return _completed(cmd)
        if cmd[0] == "/usr/bin/agy" and cmd[1:3] == ["mcp", "add"]:
            agy_registered = True
            return _completed(cmd)
        if cmd[0] == "/usr/bin/agy" and cmd[1:3] == ["mcp", "remove"]:
            agy_registered = False
            return _completed(cmd)
        if cmd[1:] == ["agent"]:
            return _completed(cmd, stdout="default\n")
        if cmd[1:] == ["mcp", "list"]:
            out = "claude-unlimited  stdio  enabled  claude-unlimited antigravity-mcp --direction claude\n" if agy_registered else ""
            return _completed(cmd, stdout=out)
        return _completed(cmd)

    enabled_res = agy_bridge.configure_mcp(
        enabled=True,
        bidirectional=True,
        claude_bin="/usr/bin/claude",
        agy_bin="/usr/bin/agy",
        runner=fake_runner,
        claude_json_path=cfg,
    )
    assert enabled_res["ok"] is True
    assert enabled_res["status"]["claude_registered"] is True
    assert enabled_res["status"]["agy_registered"] is True
    assert [
        "/usr/bin/agy",
        "mcp",
        "add",
        "claude-unlimited",
        "--",
        "claude-unlimited",
        "antigravity-mcp",
        "--direction",
        "claude",
    ] in cmds

    cmds.clear()
    disabled_res = agy_bridge.configure_mcp(
        enabled=False,
        bidirectional=True,
        claude_bin="/usr/bin/claude",
        agy_bin="/usr/bin/agy",
        runner=fake_runner,
        claude_json_path=cfg,
    )
    assert disabled_res["ok"] is True
    assert disabled_res["status"]["claude_registered"] is False
    assert disabled_res["status"]["agy_registered"] is False
    assert ["/usr/bin/claude", "mcp", "remove", "--scope", "user", "antigravity"] in cmds
    assert ["/usr/bin/agy", "mcp", "remove", "claude-unlimited"] in cmds


def test_configure_mcp_reports_missing_claude_binary(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(agy_bridge.shutil, "which", lambda _name: None)
    monkeypatch.setattr(agy_bridge, "_default_extra_bin_dirs", lambda: ())
    res = agy_bridge.configure_mcp(
        enabled=True,
        bidirectional=False,
        claude_json_path=tmp_path / "missing.json",
        usage_path=tmp_path / "antigravity_usage.json",
    )
    assert res["ok"] is False
    assert any("claude" in err.lower() for err in res["errors"])


# ---- Daemon HTTP API -------------------------------------------------------


def test_api_antigravity_status_returns_bridge_status(running_server, monkeypatch):
    base, _ = running_server
    expected = {
        "installed": True,
        "binary_path": "/usr/local/bin/agy",
        "agents": ["default", "reviewer"],
        "claude_registered": True,
        "agy_registered": False,
        "usage": {
            "total_calls": 3,
            "failed_calls": 0,
            "input_tokens": 3000,
            "output_tokens": 500,
            "thinking_tokens": 120,
            "cache_read_tokens": 0,
            "total_tokens": 3620,
            "last_used_at": "2026-05-01T12:00:00Z",
            "last_model": "gemini-4-neon",
            "today_calls": 1,
            "today_tokens": 1200,
            "daily": {},
        },
    }
    monkeypatch.setattr(daemon.antigravity_bridge, "bridge_status", lambda: expected)

    code, body = _get(base, "/api/antigravity/status")
    assert code == 200
    assert body == expected


def test_api_antigravity_status_includes_persisted_usage(running_server, monkeypatch):
    base, _ = running_server
    monkeypatch.setattr(
        agy_bridge,
        "detect_agy",
        lambda binary=None, runner=None: agy_bridge.AgyStatus(
            installed=True, binary_path="/fake/agy", agents=("default",)
        ),
    )
    monkeypatch.setattr(agy_bridge, "is_claude_mcp_registered", lambda claude_json_path=None: True)
    monkeypatch.setattr(agy_bridge, "is_agy_mcp_registered", lambda binary=None, runner=None: False)

    agy_bridge.record_usage(
        agy_bridge.AgyRunResult(
            ok=True,
            response="ok",
            conversation_id="c1",
            status="SUCCESS",
            exit_code=0,
            usage={"input_tokens": 400, "output_tokens": 50, "thinking_tokens": 25, "total_tokens": 475},
        ),
        model="gemini-4-neon",
    )

    code, body = _get(base, "/api/antigravity/status")
    assert code == 200
    assert body["installed"] is True
    assert body["usage"]["total_calls"] == 1
    assert body["usage"]["today_calls"] == 1
    assert body["usage"]["total_tokens"] == 475
    assert body["usage"]["thinking_tokens"] == 25
    assert body["usage"]["last_model"] == "gemini-4-neon"


def test_api_antigravity_setup_requires_csrf(running_server):
    base, _ = running_server
    code, body = _post(
        base,
        "/api/antigravity/setup",
        json.dumps({"enabled": True, "bidirectional": False}).encode(),
        token=None,
    )
    assert code == 403
    assert body["error"] == "csrf"


@pytest.mark.parametrize(
    "raw_payload",
    [
        b"{not json",
        json.dumps({}).encode(),
        json.dumps({"enabled": "true"}).encode(),
        json.dumps({"enabled": 1}).encode(),
        json.dumps({"enabled": True, "bidirectional": "yes"}).encode(),
    ],
)
def test_api_antigravity_setup_rejects_invalid_payloads(running_server, raw_payload):
    base, token = running_server
    code, body = _post(base, "/api/antigravity/setup", raw_payload, token=token)
    assert code == 400
    assert "error" in body


def test_api_antigravity_setup_succeeds_and_forwards_flags(running_server, monkeypatch):
    base, token = running_server
    seen: list[tuple[bool, bool]] = []

    def fake_configure(*, enabled: bool, bidirectional: bool = False):
        seen.append((enabled, bidirectional))
        return {
            "ok": True,
            "errors": [],
            "status": {
                "installed": True,
                "binary_path": "/usr/local/bin/agy",
                "agents": ["default"],
                "claude_registered": enabled,
                "agy_registered": enabled and bidirectional,
            },
        }

    monkeypatch.setattr(daemon.antigravity_bridge, "configure_mcp", fake_configure)

    code, body = _post(
        base,
        "/api/antigravity/setup",
        json.dumps({"enabled": True, "bidirectional": True}).encode(),
        token=token,
    )
    assert code == 200
    assert body["ok"] is True
    assert body["status"]["claude_registered"] is True
    assert body["status"]["agy_registered"] is True
    assert seen == [(True, True)]


def test_api_antigravity_setup_returns_500_when_configure_fails(running_server, monkeypatch):
    base, token = running_server

    def fake_configure(*, enabled: bool, bidirectional: bool = False):
        return {
            "ok": False,
            "errors": ["claude CLI not found on PATH"],
            "status": {
                "installed": False,
                "binary_path": None,
                "agents": [],
                "claude_registered": False,
                "agy_registered": False,
            },
        }

    monkeypatch.setattr(daemon.antigravity_bridge, "configure_mcp", fake_configure)

    code, body = _post(
        base,
        "/api/antigravity/setup",
        json.dumps({"enabled": True, "bidirectional": False}).encode(),
        token=token,
    )
    assert code == 500
    assert body["ok"] is False
    assert "claude" in body["error"].lower()


def test_every_antigravity_i18n_key_exists_in_all_locales():
    pkg = Path(__file__).resolve().parent.parent / "claude_unlimited"
    page = (pkg / "static" / "index.html").read_text(encoding="utf-8") + (
        pkg / "static" / "app.js"
    ).read_text(encoding="utf-8")
    used = set(
        re.findall(
            r"""['"]((?:settings\.antigravity|antigravity\.overview)\.[a-z0-9_]+)['"]""",
            page,
        )
    )
    assert used
    for code in ("en", "de", "es", "ro"):
        data = json.loads((pkg / "locales" / f"{code}.json").read_text(encoding="utf-8"))
        missing = sorted(k for k in used if k not in data)
        assert missing == [], f"{code}.json missing keys: {missing}"
