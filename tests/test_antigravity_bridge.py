"""Offline unit tests for claude_unlimited.antigravity_bridge."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
        monkeypatch.setattr(bridge, "_default_extra_bin_dirs", lambda: ())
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


class TestResolveBinaryFallback:
    def test_falls_back_to_extra_dirs_when_which_returns_none(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(bridge.shutil, "which", lambda _name: None)
        non_exec_dir = tmp_path / "nonexec"
        exec_dir = tmp_path / "exec"
        non_exec_dir.mkdir()
        exec_dir.mkdir()

        non_exec = non_exec_dir / "agy"
        non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(non_exec, 0o644)

        executable = exec_dir / "agy"
        executable.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(executable, 0o755)

        resolved = bridge._resolve_binary("agy", extra_dirs=(non_exec_dir, exec_dir))
        assert resolved == str(executable)
        assert bridge._resolve_binary("agy", extra_dirs=(non_exec_dir,)) is None
        assert bridge._resolve_binary("agy", extra_dirs=()) is None

    def test_prefers_path_over_extra_dirs(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(bridge.shutil, "which", lambda name: f"/path/bin/{name}")
        assert bridge._resolve_binary("agy", extra_dirs=(tmp_path,)) == "/path/bin/agy"


class TestUsageTracking:
    def test_read_usage_tolerates_missing_and_corrupt_files(self, tmp_path: Path):
        missing = tmp_path / "antigravity_usage.json"
        default = bridge.read_usage(usage_path=missing)
        assert default == {
            "total_calls": 0,
            "failed_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "cache_read_tokens": 0,
            "total_tokens": 0,
            "last_used_at": None,
            "last_model": None,
            "today_calls": 0,
            "today_tokens": 0,
            "daily": {},
        }

        missing.write_text("{corrupt json", encoding="utf-8")
        assert bridge.read_usage(usage_path=missing) == default

        missing.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
        assert bridge.read_usage(usage_path=missing) == default

    def test_record_usage_persists_accumulates_and_prunes(self, tmp_path: Path):
        usage_file = tmp_path / "antigravity_usage.json"
        day1 = datetime(2026, 4, 1, 10, 0, 0, tzinfo=timezone.utc)
        day2 = datetime(2026, 5, 10, 12, 30, 0, tzinfo=timezone.utc)

        res1 = bridge.AgyRunResult(
            ok=True,
            response="ok",
            conversation_id="c1",
            status="SUCCESS",
            exit_code=0,
            usage={
                "input_tokens": 1000,
                "output_tokens": 200,
                "thinking_tokens": 50,
                "cache_read_tokens": 300,
                "total_tokens": 1250,
            },
        )
        st1 = bridge.record_usage(res1, model="gemini-4-neon", usage_path=usage_file, now=day1)
        assert st1["total_calls"] == 1
        assert st1["failed_calls"] == 0
        assert st1["total_tokens"] == 1250
        assert st1["thinking_tokens"] == 50
        assert st1["today_calls"] == 1
        assert st1["today_tokens"] == 1250
        assert st1["last_model"] == "gemini-4-neon"
        assert st1["last_used_at"] == "2026-04-01T10:00:00Z"

        # On a later date (>30 days later), old daily entry is pruned on write
        # and today_calls/today_tokens reflect only day2.
        res2 = bridge.AgyRunResult(
            ok=False,
            response="",
            conversation_id="c2",
            status="ERROR",
            exit_code=1,
            usage={"input_tokens": 100, "output_tokens": 10, "thinking_tokens": 5},
        )
        st2 = bridge.record_usage(res2, model=None, usage_path=usage_file, now=day2)
        assert st2["total_calls"] == 2
        assert st2["failed_calls"] == 1
        assert st2["input_tokens"] == 1100
        assert st2["output_tokens"] == 210
        assert st2["thinking_tokens"] == 55
        assert st2["total_tokens"] == 1365
        assert st2["today_calls"] == 1
        assert st2["today_tokens"] == 115
        assert st2["last_model"] == "gemini-4-neon"
        assert "2026-04-01" not in st2["daily"]
        assert "2026-05-10" in st2["daily"]

        reloaded = bridge.read_usage(usage_path=usage_file, now=day2)
        assert reloaded == st2


SAMPLE_USAGE = (
    "Gemini Models\tWeekly Limit Remaining\t50%\t2026-12-14T19:40:52Z\n"
    "Gemini Models\tFive Hour Limit Remaining\t78%\t2026-12-12T03:08:58Z\n"
    "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\n"
)


class TestParseAgyUsage:
    def test_sample_rows_with_empty_and_missing_reset(self):
        rows = bridge.parse_agy_usage(SAMPLE_USAGE)
        assert rows == [
            {"pool": "Gemini Models", "window": "weekly", "remaining_percent": 50, "resets_at": "2026-12-14T19:40:52Z"},
            {"pool": "Gemini Models", "window": "five_hour", "remaining_percent": 78, "resets_at": "2026-12-12T03:08:58Z"},
            {"pool": "Claude and GPT models", "window": "weekly", "remaining_percent": 100, "resets_at": None},
            {"pool": "Claude and GPT models", "window": "five_hour", "remaining_percent": 100, "resets_at": None},
        ]

    def test_junk_and_unknown_windows_skipped(self):
        text = "garbage\n\nA\tMonthly Limit Remaining\t10%\nA\tWeekly Limit Remaining\tabc\nA\tWeekly Limit Remaining\t7%\n"
        assert bridge.parse_agy_usage(text) == [
            {"pool": "A", "window": "weekly", "remaining_percent": 7, "resets_at": None}
        ]


class TestReadQuota:
    @pytest.fixture(autouse=True)
    def _clean(self):
        bridge.reset_quota_cache()
        yield
        bridge.reset_quota_cache()

    def _wait(self, pred):
        import time
        for _ in range(200):
            if pred():
                return
            time.sleep(0.01)
        raise AssertionError("timed out")

    def _runner(self, calls, outcome):
        def run(cmd, **kw):
            calls.append(cmd)
            if isinstance(outcome[0], Exception):
                raise outcome[0]
            return subprocess.CompletedProcess(cmd, 0, stdout=outcome[0], stderr="")
        return run

    def test_empty_before_first_fetch_then_populated_without_refetch_when_fresh(self):
        calls, outcome = [], [SAMPLE_USAGE]
        run = self._runner(calls, outcome)
        first = bridge.read_quota(binary="/x/agy", runner=run)
        assert first == {"pools": [], "fetched_at": None}
        self._wait(lambda: bridge.read_quota(binary="/x/agy", runner=run)["pools"])
        assert len(calls) == 1 and calls[0][1:] == ["usage"]
        assert len(bridge.read_quota(binary="/x/agy", runner=run)["pools"]) == 4
        assert len(calls) == 1

    def test_stale_refreshes_once_and_failure_keeps_old_value(self):
        import threading
        calls, outcome = [], [SAMPLE_USAGE]
        run = self._runner(calls, outcome)
        bridge.read_quota(binary="/x/agy", runner=run)
        self._wait(lambda: bridge.read_quota(binary="/x/agy", runner=run)["pools"])
        release = threading.Event()

        def slow_failing(cmd, **kw):
            calls.append(cmd)
            release.wait(5)
            raise subprocess.TimeoutExpired("agy", 30)

        # While one refresh is in flight, further stale reads start no duplicate.
        assert len(bridge.read_quota(binary="/x/agy", runner=slow_failing, ttl=0)["pools"]) == 4
        self._wait(lambda: len(calls) == 2)
        for _ in range(3):
            assert len(bridge.read_quota(binary="/x/agy", runner=slow_failing, ttl=0)["pools"]) == 4
        assert len(calls) == 2
        release.set()
        self._wait(lambda: not bridge._QUOTA["running"])
        assert len(bridge.read_quota(binary="/x/agy", runner=run)["pools"]) == 4


class TestLiveRuns:
    @staticmethod
    def _write(live_dir, name, **over):
        rec = {
            "pid": os.getpid(),
            "model": "m",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "timeout_seconds": 600.0,
        }
        rec.update(over)
        live_dir.mkdir(parents=True, exist_ok=True)
        (live_dir / name).write_text(json.dumps(rec), encoding="utf-8")

    def test_run_visible_then_gone_after_exit(self, tmp_path):
        with bridge.track_live_run("gemini-4-neon", 60, live_dir=tmp_path):
            runs = bridge.read_live_runs(live_dir=tmp_path)
            assert [r["model"] for r in runs] == ["gemini-4-neon"]
        assert bridge.read_live_runs(live_dir=tmp_path) == []

    def test_run_gone_after_exception(self, tmp_path):
        with pytest.raises(RuntimeError):
            with bridge.track_live_run("m", 60, live_dir=tmp_path):
                raise RuntimeError("boom")
        assert bridge.read_live_runs(live_dir=tmp_path) == []

    def test_unwritable_dir_does_not_break_run(self, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_text("x")
        with bridge.track_live_run("m", 60, live_dir=blocker / "sub"):
            pass

    def test_dead_pid_dropped_and_deleted(self, tmp_path):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        self._write(tmp_path, "dead.json", pid=proc.pid)
        assert bridge.read_live_runs(live_dir=tmp_path) == []
        assert not (tmp_path / "dead.json").exists()

    def test_expired_dropped_and_deleted(self, tmp_path):
        old = datetime.now(timezone.utc) - timedelta(seconds=60 + 121)
        self._write(tmp_path, "old.json", started_at=old.isoformat(), timeout_seconds=60)
        assert bridge.read_live_runs(live_dir=tmp_path) == []
        assert not (tmp_path / "old.json").exists()

    def test_garbage_dropped_and_deleted(self, tmp_path):
        (tmp_path / "bad.json").write_text("{not json")
        assert bridge.read_live_runs(live_dir=tmp_path) == []
        assert not (tmp_path / "bad.json").exists()

    def test_sorted_by_start(self, tmp_path):
        t0 = datetime.now(timezone.utc)
        self._write(tmp_path, "a.json", model="late", started_at=t0.isoformat())
        self._write(
            tmp_path, "b.json", model="early",
            started_at=(t0 - timedelta(seconds=30)).isoformat(),
        )
        assert [r["model"] for r in bridge.read_live_runs(live_dir=tmp_path)] == ["early", "late"]

    def test_bridge_status_includes_live_runs(self, tmp_path):
        live = tmp_path / "live"
        with bridge.track_live_run("m1", 60, live_dir=live):
            st = bridge.bridge_status(
                binary="/nonexistent/agy",
                claude_json_path=tmp_path / "missing.json",
                usage_path=tmp_path / "u.json",
                live_dir=live,
                runner=lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""),
            )
        assert [r["model"] for r in st["live_runs"]] == ["m1"]
