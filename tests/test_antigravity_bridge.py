"""Offline unit tests for claude_unlimited.antigravity_bridge."""

from __future__ import annotations

import json
import subprocess
import pytest

from claude_unlimited import antigravity_bridge as bridge


class TestBuildAgyCommand:
    def test_minimal_command_orders_output_format_before_prompt_equals(self):
        cfg = bridge.AgyRunConfig(prompt="Review this diff")
        cmd = bridge.build_agy_command(cfg)
        assert cmd == [
            "agy",
            "--output-format",
            "stream-json",
            "-p=Review this diff",
        ]

    def test_full_options_order_and_prompt_last(self):
        cfg = bridge.AgyRunConfig(
            prompt="Fix bug\nwith=equals and -leading-dash",
            model="gemini-4-neon",
            effort="xhigh",
            mode="accept-edits",
            cwd="/tmp/repo",
            conversation_id="conv-123",
            add_dirs=("/tmp/a", "/tmp/b"),
            skip_permissions=True,
            agent="reviewer",
            timeout_seconds=120.0,
        )
        cmd = bridge.build_agy_command(cfg, binary="/usr/local/bin/agy")
        assert cmd == [
            "/usr/local/bin/agy",
            "--output-format",
            "stream-json",
            "--model",
            "gemini-4-neon",
            "--effort",
            "xhigh",
            "--mode",
            "accept-edits",
            "--agent",
            "reviewer",
            "--add-dir",
            "/tmp/a",
            "--add-dir",
            "/tmp/b",
            "--dangerously-skip-permissions",
            "--conversation",
            "conv-123",
            "-p=Fix bug\nwith=equals and -leading-dash",
        ]

    @pytest.mark.parametrize("bad_prompt", ["", "   ", "\n\t"])
    def test_rejects_empty_prompt(self, bad_prompt):
        with pytest.raises(ValueError, match="prompt"):
            bridge.build_agy_command(bridge.AgyRunConfig(prompt=bad_prompt))

    def test_rejects_invalid_effort(self):
        with pytest.raises(ValueError, match="effort"):
            bridge.build_agy_command(bridge.AgyRunConfig(prompt="hi", effort="ultra"))

    def test_rejects_invalid_mode(self):
        with pytest.raises(ValueError, match="mode"):
            bridge.build_agy_command(bridge.AgyRunConfig(prompt="hi", mode="yolo"))

    def test_rejects_non_positive_timeout(self):
        with pytest.raises(ValueError, match="timeout"):
            bridge.build_agy_command(bridge.AgyRunConfig(prompt="hi", timeout_seconds=0))


class TestParseAgyStreamJson:
    def test_parses_real_ndjson_success_stream(self):
        cid = "11111111-2222-3333-4444-555555555555"
        usage = {
            "input_tokens": 23983,
            "output_tokens": 26,
            "thinking_tokens": 24,
            "cache_read_tokens": 0,
            "total_tokens": 24009,
        }
        lines = [
            json.dumps(
                {
                    "event": "init",
                    "conversation_id": cid,
                    "init": {"cwd": "/tmp", "tools": ["read_file"], "permission_mode": "auto"},
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": cid,
                        "step_index": 2,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "O",
                    },
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": cid,
                        "step_index": 2,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": "K\n",
                        "duration_seconds": 4.05,
                        "usage": usage,
                    },
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": cid,
                        "status": "SUCCESS",
                        "response": "OK\n",
                        "duration_seconds": 5.10,
                        "num_turns": 1,
                        "usage": usage,
                    },
                }
            ),
        ]
        res = bridge.parse_agy_stream_json("\n".join(lines) + "\n", exit_code=0)
        assert res.ok is True
        assert res.response == "OK\n"
        assert res.conversation_id == cid
        assert res.status == "SUCCESS"
        assert res.exit_code == 0
        assert res.duration_seconds == 5.10
        assert res.usage == usage
        assert res.error is None

    def test_falls_back_to_accumulated_deltas_without_result_event(self):
        cid = "conv-delta-1"
        lines = [
            json.dumps({"event": "init", "conversation_id": cid}),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": cid,
                        "step_type": "thinking",
                        "text_delta": "internal thought",
                    },
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": cid,
                        "step_type": "agent_response",
                        "text_delta": "Hello, ",
                    },
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": cid,
                        "step_type": "agent_response",
                        "text_delta": "world!",
                    },
                }
            ),
        ]
        res = bridge.parse_agy_stream_json("\n".join(lines), exit_code=0)
        assert res.ok is True
        assert res.response == "Hello, world!"
        assert res.conversation_id == cid
        assert res.status == "SUCCESS"

    def test_ignores_malformed_lines_around_valid_events(self):
        raw = "\n".join(
            [
                "Warning: non-json startup noise",
                "{not valid json",
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "conv-clean",
                            "status": "SUCCESS",
                            "response": "All good",
                        },
                    }
                ),
            ]
        )
        res = bridge.parse_agy_stream_json(raw, exit_code=0)
        assert res.ok is True
        assert res.response == "All good"
        assert res.conversation_id == "conv-clean"

    def test_nonzero_exit_reports_stderr_error(self):
        res = bridge.parse_agy_stream_json("", exit_code=2, raw_stderr="auth expired\n")
        assert res.ok is False
        assert res.status == "ERROR"
        assert res.exit_code == 2
        assert res.error == "auth expired"

    def test_failed_result_status_marks_not_ok(self):
        raw = json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-fail",
                    "status": "FAILED",
                    "response": "",
                    "error": "quota exceeded",
                },
            }
        )
        res = bridge.parse_agy_stream_json(raw, exit_code=0)
        assert res.ok is False
        assert res.status == "FAILED"
        assert res.error == "quota exceeded"


class TestClaudeDelegate:
    def test_build_claude_delegate_command(self):
        cmd = bridge.build_claude_delegate_command(
            "-inspect flags",
            model="claude-opus-5-5",
            claude_unlimited_bin="/usr/local/bin/claude-unlimited",
            resume_id="sess-99",
        )
        assert cmd == [
            "/usr/local/bin/claude-unlimited",
            "code",
            "--print",
            "--output-format",
            "json",
            "--model",
            "claude-opus-5-5",
            "--resume",
            "sess-99",
            "--",
            "-inspect flags",
        ]

    def test_parse_claude_json_with_leading_banner(self):
        raw = (
            "Claude Unlimited 1.9.0\n"
            "======================\n"
            "Routing through Claude Unlimited at 127.0.0.1:4317 — launching claude…\n\n"
            + json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "duration_ms": 1450,
                    "result": "Done!",
                    "session_id": "sess-abc",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            )
        )
        res = bridge.parse_claude_json_output(raw, exit_code=0)
        assert res.ok is True
        assert res.response == "Done!"
        assert res.conversation_id == "sess-abc"
        assert res.duration_seconds == 1.45
        assert res.usage == {"input_tokens": 10, "output_tokens": 5}

    def test_parse_claude_json_error_payload(self):
        raw = json.dumps(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "result": "Something went wrong",
                "session_id": "sess-err",
            }
        )
        res = bridge.parse_claude_json_output(raw, exit_code=1)
        assert res.ok is False
        assert res.status == "ERROR"
        assert res.error == "Something went wrong"


class TestRunnerBoundaries:
    def test_detect_agy_with_agents(self):
        seen = []

        def fake_runner(cmd, *, cwd=None, timeout=None):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="default\nresearcher\n", stderr="")

        st = bridge.detect_agy(binary="/fake/agy", runner=fake_runner)
        assert st.installed is True
        assert st.binary_path == "/fake/agy"
        assert st.agents == ("default", "researcher")
        assert seen == [["/fake/agy", "agent"]]

    def test_detect_agy_missing(self, monkeypatch):
        monkeypatch.setattr(bridge.shutil, "which", lambda _name: None)
        st = bridge.detect_agy()
        assert st == bridge.AgyStatus(installed=False, binary_path=None, agents=())

    def test_run_agy_success_and_timeout(self):
        captured = {}

        def ok_runner(cmd, *, cwd=None, timeout=None):
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            captured["timeout"] = timeout
            out = json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "c-1",
                        "status": "SUCCESS",
                        "response": "hi back",
                    },
                }
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        cfg = bridge.AgyRunConfig(prompt="hi", cwd="/tmp/work", timeout_seconds=30.0)
        res = bridge.run_agy(cfg, binary="/fake/agy", runner=ok_runner)
        assert res.ok is True
        assert res.response == "hi back"
        assert captured["cwd"] == "/tmp/work"
        assert captured["timeout"] == 30.0

        def timeout_runner(cmd, *, cwd=None, timeout=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout or 30.0)

        res_to = bridge.run_agy(cfg, binary="/fake/agy", runner=timeout_runner)
        assert res_to.ok is False
        assert res_to.status == "TIMEOUT"
        assert res_to.exit_code == 124

    def test_run_claude_delegate_success_and_timeout(self):
        def ok_runner(cmd, *, cwd=None, timeout=None):
            out = json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "from claude",
                    "session_id": "s-42",
                }
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        res = bridge.run_claude_delegate(
            "summarize", model="opus", binary="/fake/cu", runner=ok_runner
        )
        assert res.ok is True
        assert res.response == "from claude"
        assert res.conversation_id == "s-42"

        def timeout_runner(cmd, *, cwd=None, timeout=None):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout or 10.0)

        res_to = bridge.run_claude_delegate(
            "summarize", timeout_seconds=10.0, binary="/fake/cu", runner=timeout_runner
        )
        assert res_to.ok is False
        assert res_to.status == "TIMEOUT"
        assert res_to.exit_code == 124
