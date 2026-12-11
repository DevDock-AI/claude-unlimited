"""Offline unit tests for claude_unlimited.antigravity_mcp and CLI setup."""

from __future__ import annotations

import io
import json
import subprocess

import pytest

from claude_unlimited import antigravity_bridge as bridge
from claude_unlimited import antigravity_mcp as mcp
from claude_unlimited import cli


class TestMcpHandshakeAndDiscovery:
    @pytest.mark.parametrize("version", ["2024-11-05", "2025-03-26"])
    def test_initialize_negotiates_supported_versions(self, version):
        resp = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": version},
            },
            direction="antigravity",
        )
        assert resp is not None
        assert resp["id"] == 1
        assert resp["result"]["protocolVersion"] == version
        assert resp["result"]["capabilities"] == {"tools": {}}
        assert resp["result"]["serverInfo"]["name"] == "claude-unlimited-antigravity-mcp"

    def test_notifications_return_none(self):
        assert (
            mcp.handle_request(
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                direction="antigravity",
            )
            is None
        )

    def test_ping_returns_empty_result(self):
        resp = mcp.handle_request({"jsonrpc": "2.0", "id": 7, "method": "ping"})
        assert resp == {"jsonrpc": "2.0", "id": 7, "result": {}}

    def test_tools_list_for_both_directions(self):
        agy_resp = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            direction="antigravity",
        )
        agy_names = [t["name"] for t in agy_resp["result"]["tools"]]
        assert agy_names == ["antigravity_run", "antigravity_continue", "antigravity_status"]

        claude_resp = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            direction="claude",
        )
        claude_names = [t["name"] for t in claude_resp["result"]["tools"]]
        assert claude_names == ["claude_unlimited_run"]


class TestMcpToolCalls:
    def test_antigravity_run_is_live_while_running(self, monkeypatch, tmp_path):
        monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
        seen = []

        def fake_run_agy(cfg):
            seen.append(bridge.read_live_runs())
            return bridge.AgyRunResult(
                ok=True, response="ok", conversation_id="c", status="SUCCESS", exit_code=0
            )

        mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "antigravity_run",
                    "arguments": {"prompt": "hi", "model": "gemini-4-neon"},
                },
            },
            direction="antigravity",
            executors={"run_agy": fake_run_agy, "record_usage": lambda *a, **k: None},
        )
        assert [r["model"] for r in seen[0]] == ["gemini-4-neon"]
        assert bridge.read_live_runs() == []

    def test_antigravity_run_and_continue_and_status(self, monkeypatch, tmp_path):
        monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
        seen_cfgs = []

        def fake_run_agy(cfg: bridge.AgyRunConfig) -> bridge.AgyRunResult:
            seen_cfgs.append(cfg)
            return bridge.AgyRunResult(
                ok=True,
                response="Refactored cleanly.",
                conversation_id=cfg.conversation_id or "conv-new-1",
                status="SUCCESS",
                exit_code=0,
                duration_seconds=2.5,
                usage={
                    "input_tokens": 500,
                    "output_tokens": 100,
                    "thinking_tokens": 40,
                    "cache_read_tokens": 0,
                    "total_tokens": 640,
                },
            )

        def fake_detect_agy() -> bridge.AgyStatus:
            return bridge.AgyStatus(
                installed=True,
                binary_path="/usr/local/bin/agy",
                agents=("default", "coder"),
            )

        executors = {"run_agy": fake_run_agy, "detect_agy": fake_detect_agy}

        run_resp = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "antigravity_run",
                    "arguments": {
                        "prompt": "Refactor module X",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "mode": "accept-edits",
                        "add_dirs": ["/tmp/extra"],
                    },
                },
            },
            direction="antigravity",
            executors=executors,
        )
        assert run_resp["result"]["isError"] is False
        summary_text = run_resp["result"]["content"][0]["text"]
        payload = json.loads(run_resp["result"]["content"][1]["text"])
        assert "conv-new-1" in summary_text
        assert payload["ok"] is True
        assert payload["conversation_id"] == "conv-new-1"
        assert seen_cfgs[0].add_dirs == ("/tmp/extra",)

        cont_resp = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "antigravity_continue",
                    "arguments": {
                        "conversation_id": "conv-new-1",
                        "prompt": "Now add unit tests",
                    },
                },
            },
            direction="antigravity",
            executors=executors,
        )
        assert cont_resp["result"]["isError"] is False
        assert seen_cfgs[1].conversation_id == "conv-new-1"

        recorded = bridge.read_usage(usage_path=tmp_path / "antigravity_usage.json")
        assert recorded["total_calls"] == 2
        assert recorded["today_calls"] == 2
        assert recorded["total_tokens"] == 1280
        assert recorded["thinking_tokens"] == 80
        assert recorded["last_model"] == "gemini-4-neon"

        st_resp = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "antigravity_status", "arguments": {}},
            },
            direction="antigravity",
            executors=executors,
        )
        assert st_resp["result"]["isError"] is False
        st_payload = json.loads(st_resp["result"]["content"][1]["text"])
        assert st_payload == {
            "installed": True,
            "binary_path": "/usr/local/bin/agy",
            "agents": ["default", "coder"],
        }

    def test_usage_recording_error_does_not_break_tool_response(self):
        def fake_run_agy(cfg: bridge.AgyRunConfig) -> bridge.AgyRunResult:
            return bridge.AgyRunResult(
                ok=True,
                response="Still works",
                conversation_id="conv-1",
                status="SUCCESS",
                exit_code=0,
            )

        def broken_record(*args, **kwargs):
            raise OSError("disk full")

        resp = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {
                    "name": "antigravity_run",
                    "arguments": {"prompt": "hi"},
                },
            },
            direction="antigravity",
            executors={"run_agy": fake_run_agy, "record_usage": broken_record},
        )
        assert resp["result"]["isError"] is False
        payload = json.loads(resp["result"]["content"][1]["text"])
        assert payload["response"] == "Still works"

    def test_claude_unlimited_run_in_claude_direction(self):
        captured = {}

        def fake_run_claude(prompt, *, model=None, cwd=None, resume_id=None, timeout_seconds=600.0):
            captured.update(
                prompt=prompt,
                model=model,
                cwd=cwd,
                resume_id=resume_id,
                timeout_seconds=timeout_seconds,
            )
            return bridge.AgyRunResult(
                ok=True,
                response="Claude says hi",
                conversation_id="sess-7",
                status="SUCCESS",
                exit_code=0,
            )

        resp = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "claude_unlimited_run",
                    "arguments": {
                        "prompt": "Audit security",
                        "model": "opus",
                        "resume_id": "sess-6",
                    },
                },
            },
            direction="claude",
            executors={"run_claude_delegate": fake_run_claude},
        )
        assert resp["result"]["isError"] is False
        payload = json.loads(resp["result"]["content"][1]["text"])
        assert payload["response"] == "Claude says hi"
        assert captured["model"] == "opus"
        assert captured["resume_id"] == "sess-6"

    def test_unknown_tool_and_cross_direction_tool_return_rpc_error(self):
        resp = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 30,
                "method": "tools/call",
                "params": {"name": "nonexistent_tool", "arguments": {}},
            },
            direction="antigravity",
        )
        assert resp["error"]["code"] == -32602
        assert "Unknown tool" in resp["error"]["message"]

        cross = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 31,
                "method": "tools/call",
                "params": {"name": "claude_unlimited_run", "arguments": {"prompt": "hi"}},
            },
            direction="antigravity",
        )
        assert cross["error"]["code"] == -32602

    def test_invalid_arguments_return_tool_error(self):
        resp = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 32,
                "method": "tools/call",
                "params": {
                    "name": "antigravity_run",
                    "arguments": {"prompt": "hi", "effort": "bogus"},
                },
            },
            direction="antigravity",
        )
        assert resp["result"]["isError"] is True
        data = json.loads(resp["result"]["content"][1]["text"])
        assert data["ok"] is False
        assert "effort" in data["error"]

    def test_unknown_method_returns_method_not_found(self):
        resp = mcp.handle_request({"jsonrpc": "2.0", "id": 40, "method": "resources/list"})
        assert resp["error"]["code"] == -32601


class TestServeStdio:
    def test_stdio_session_and_parse_error_recovery(self):
        requests = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                "{invalid json line",
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            ]
        ) + "\n"
        stdin = io.StringIO(requests)
        stdout = io.StringIO()

        rc = mcp.serve_stdio(direction="antigravity", stdin=stdin, stdout=stdout)
        assert rc == 0

        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        assert len(lines) == 3
        assert lines[0]["id"] == 1
        assert lines[0]["result"]["protocolVersion"] == "2025-03-26"
        assert lines[1]["error"]["code"] == -32700
        assert lines[2] == {"jsonrpc": "2.0", "id": 2, "result": {}}


class TestSetupAntigravityCli:
    def test_dry_run_default_and_bidirectional_and_uninstall(self, capsys):
        fake_detect = lambda: bridge.AgyStatus(
            installed=True, binary_path="/usr/local/bin/agy", agents=("default",)
        )

        rc = cli.setup_antigravity(dry_run=True, detect_fn=fake_detect)
        out = capsys.readouterr().out
        assert rc == 0
        assert "claude mcp add --scope user antigravity -- claude-unlimited antigravity-mcp" in out
        assert "agy mcp add" not in out

        rc2 = cli.setup_antigravity(bidirectional=True, dry_run=True, detect_fn=fake_detect)
        out2 = capsys.readouterr().out
        assert rc2 == 0
        assert "claude mcp add --scope user antigravity -- claude-unlimited antigravity-mcp" in out2
        assert (
            "agy mcp add claude-unlimited -- claude-unlimited antigravity-mcp --direction claude"
            in out2
        )

        rc3 = cli.setup_antigravity(
            bidirectional=True, dry_run=True, uninstall=True, detect_fn=fake_detect
        )
        out3 = capsys.readouterr().out
        assert rc3 == 0
        assert "claude mcp remove --scope user antigravity" in out3
        assert "agy mcp remove claude-unlimited" in out3

    def test_live_execution_invokes_expected_commands(self):
        ran = []

        def fake_runner(cmd):
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        rc = cli.setup_antigravity(
            bidirectional=True,
            dry_run=False,
            detect_fn=lambda: bridge.AgyStatus(installed=True, binary_path="/fake/agy"),
            runner=fake_runner,
        )
        assert rc == 0
        assert ran == [
            [
                "claude",
                "mcp",
                "add",
                "--scope",
                "user",
                "antigravity",
                "--",
                "claude-unlimited",
                "antigravity-mcp",
            ],
            [
                "agy",
                "mcp",
                "add",
                "claude-unlimited",
                "--",
                "claude-unlimited",
                "antigravity-mcp",
                "--direction",
                "claude",
            ],
        ]

    def test_cli_main_dispatches_setup_antigravity_dry_run(self, monkeypatch, capsys):
        monkeypatch.setattr(
            bridge,
            "detect_agy",
            lambda: bridge.AgyStatus(installed=False, binary_path=None),
        )
        rc = cli.main(["setup-antigravity", "--dry-run"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "not found on PATH" in out
        assert "claude mcp add --scope user antigravity -- claude-unlimited antigravity-mcp" in out
