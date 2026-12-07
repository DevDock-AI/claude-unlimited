"""Google Antigravity (`agy`) CLI bridge for Claude Unlimited.

Invokes the unmodified official `agy` CLI over its documented flags
(`--output-format stream-json`, `-p=<prompt>`, `--conversation <id>`) and the
reverse `claude-unlimited code --print --output-format json` path. Never reads,
extracts, or handles Antigravity OAuth credentials or private tokens.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

VALID_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
VALID_MODES: tuple[str, ...] = ("plan", "accept-edits", "auto")


@dataclass(frozen=True)
class AgyRunConfig:
    prompt: str
    model: Optional[str] = None
    effort: Optional[str] = None
    mode: Optional[str] = None
    cwd: Optional[str] = None
    conversation_id: Optional[str] = None
    add_dirs: tuple[str, ...] = ()
    skip_permissions: bool = False
    agent: Optional[str] = None
    timeout_seconds: float = 600.0


@dataclass(frozen=True)
class AgyRunResult:
    ok: bool
    response: str
    conversation_id: Optional[str]
    status: str
    exit_code: int
    duration_seconds: Optional[float] = None
    usage: Optional[dict[str, Any]] = None
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "response": self.response,
            "conversation_id": self.conversation_id,
            "status": self.status,
            "exit_code": self.exit_code,
        }
        if self.duration_seconds is not None:
            out["duration_seconds"] = self.duration_seconds
        if self.usage is not None:
            out["usage"] = self.usage
        if self.error is not None:
            out["error"] = self.error
        return out


@dataclass(frozen=True)
class AgyStatus:
    installed: bool
    binary_path: Optional[str]
    agents: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "installed": self.installed,
            "binary_path": self.binary_path,
            "agents": list(self.agents),
        }


def build_agy_command(cfg: AgyRunConfig, *, binary: str = "agy") -> list[str]:
    """Build the exact argv for `agy --output-format stream-json ... -p=<prompt>`.

    `agy` requires `--output-format stream-json` before `-p`, and requires `=`
    between `-p` and the prompt text.
    """
    if not isinstance(cfg.prompt, str) or not cfg.prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    if cfg.effort is not None and cfg.effort not in VALID_EFFORTS:
        raise ValueError(
            f"invalid effort {cfg.effort!r}; expected one of {', '.join(VALID_EFFORTS)}"
        )
    if cfg.mode is not None and cfg.mode not in VALID_MODES:
        raise ValueError(
            f"invalid mode {cfg.mode!r}; expected one of {', '.join(VALID_MODES)}"
        )
    if cfg.timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    cmd: list[str] = [binary, "--output-format", "stream-json"]
    if cfg.model:
        cmd.extend(["--model", cfg.model])
    if cfg.effort:
        cmd.extend(["--effort", cfg.effort])
    if cfg.mode:
        cmd.extend(["--mode", cfg.mode])
    if cfg.agent:
        cmd.extend(["--agent", cfg.agent])
    for extra_dir in cfg.add_dirs:
        if extra_dir:
            cmd.extend(["--add-dir", extra_dir])
    if cfg.skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    if cfg.conversation_id:
        cmd.extend(["--conversation", cfg.conversation_id])
    cmd.append(f"-p={cfg.prompt}")
    return cmd


def parse_agy_stream_json(
    raw_stdout: str, *, exit_code: int = 0, raw_stderr: str = ""
) -> AgyRunResult:
    """Parse NDJSON lines emitted by `agy --output-format stream-json`."""
    conversation_id: Optional[str] = None
    deltas: list[str] = []
    last_usage: Optional[dict[str, Any]] = None
    result_obj: Optional[dict[str, Any]] = None
    error_msg: Optional[str] = None
    parsed_any = False

    for raw_line in (raw_stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        parsed_any = True

        top_cid = obj.get("conversation_id")
        if isinstance(top_cid, str) and top_cid:
            conversation_id = top_cid

        event = obj.get("event")
        if event == "step_update":
            step = obj.get("step_update")
            if isinstance(step, dict):
                step_cid = step.get("conversation_id")
                if isinstance(step_cid, str) and step_cid:
                    conversation_id = step_cid
                if step.get("step_type") == "agent_response":
                    delta = step.get("text_delta")
                    if isinstance(delta, str):
                        deltas.append(delta)
                usage = step.get("usage")
                if isinstance(usage, dict):
                    last_usage = usage
        elif event == "result":
            res = obj.get("result")
            if isinstance(res, dict):
                result_obj = res
                res_cid = res.get("conversation_id")
                if isinstance(res_cid, str) and res_cid:
                    conversation_id = res_cid
                if isinstance(res.get("error"), str) and res["error"]:
                    error_msg = res["error"]
        elif event == "error":
            err = obj.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("error")
                if isinstance(msg, str) and msg:
                    error_msg = msg
            elif isinstance(err, str) and err:
                error_msg = err
            elif isinstance(obj.get("message"), str) and obj["message"]:
                error_msg = obj["message"]

    accumulated = "".join(deltas)

    if result_obj is not None:
        status = str(
            result_obj.get("status") or ("SUCCESS" if exit_code == 0 else "ERROR")
        )
        res_text = result_obj.get("response")
        response = res_text if isinstance(res_text, str) else accumulated
        raw_dur = result_obj.get("duration_seconds")
        duration = float(raw_dur) if isinstance(raw_dur, (int, float)) else None
        usage = result_obj.get("usage") if isinstance(result_obj.get("usage"), dict) else last_usage
        ok = exit_code == 0 and status.upper() == "SUCCESS"
        err_out = (
            None
            if ok
            else (
                error_msg
                or raw_stderr.strip()
                or f"agy exited with status {status} (code {exit_code})"
            )
        )
        return AgyRunResult(
            ok=ok,
            response=response,
            conversation_id=conversation_id,
            status=status,
            exit_code=exit_code,
            duration_seconds=duration,
            usage=usage,
            error=err_out,
        )

    if exit_code == 0 and accumulated and not error_msg:
        return AgyRunResult(
            ok=True,
            response=accumulated,
            conversation_id=conversation_id,
            status="SUCCESS",
            exit_code=0,
            usage=last_usage,
        )

    stderr_clean = (raw_stderr or "").strip()
    stdout_clean = (raw_stdout or "").strip()
    err_detail = (
        error_msg
        or stderr_clean
        or (stdout_clean if not parsed_any else "")
        or f"agy exited with code {exit_code}"
    )
    return AgyRunResult(
        ok=False,
        response=accumulated,
        conversation_id=conversation_id,
        status="ERROR",
        exit_code=exit_code,
        usage=last_usage,
        error=err_detail,
    )


def build_claude_delegate_command(
    prompt: str,
    *,
    model: Optional[str] = None,
    claude_unlimited_bin: str = "claude-unlimited",
    resume_id: Optional[str] = None,
) -> list[str]:
    """Build argv for delegating a task to `claude-unlimited code --print --output-format json`.

    `cli.py` forwards unrecognized flags to `claude` via `parse_known_args`, so
    `--` is placed right before `prompt` (not before `--print`) to protect
    prompts starting with `-` without stopping `claude`'s own flag parsing.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    cmd: list[str] = [
        claude_unlimited_bin,
        "code",
        "--print",
        "--output-format",
        "json",
    ]
    if model:
        cmd.extend(["--model", model])
    if resume_id:
        cmd.extend(["--resume", resume_id])
    cmd.extend(["--", prompt])
    return cmd


def _extract_json_object(raw_stdout: str) -> Optional[dict[str, Any]]:
    """Extract a JSON object from stdout, tolerating leading banner lines."""
    text = (raw_stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    first_brace = text.find("{")
    if first_brace != -1:
        try:
            parsed = json.loads(text[first_brace:])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return None


def parse_claude_json_output(
    raw_stdout: str, *, exit_code: int = 0, raw_stderr: str = ""
) -> AgyRunResult:
    """Parse JSON output from `claude-unlimited code --print --output-format json`."""
    payload = _extract_json_object(raw_stdout)
    if payload is not None:
        is_error = bool(payload.get("is_error", False))
        ok = exit_code == 0 and not is_error
        raw_result = payload.get("result")
        response = raw_result if isinstance(raw_result, str) else ""
        session_id = payload.get("session_id")
        conversation_id = session_id if isinstance(session_id, str) and session_id else None

        subtype = payload.get("subtype")
        if ok:
            status = str(subtype).upper() if isinstance(subtype, str) and subtype else "SUCCESS"
        else:
            status = "ERROR"

        duration_seconds: Optional[float] = None
        if isinstance(payload.get("duration_ms"), (int, float)):
            duration_seconds = float(payload["duration_ms"]) / 1000.0
        elif isinstance(payload.get("duration_seconds"), (int, float)):
            duration_seconds = float(payload["duration_seconds"])

        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
        error = (
            None
            if ok
            else (
                response
                or (raw_stderr or "").strip()
                or f"claude exited with code {exit_code}"
            )
        )
        return AgyRunResult(
            ok=ok,
            response=response,
            conversation_id=conversation_id,
            status=status,
            exit_code=exit_code,
            duration_seconds=duration_seconds,
            usage=usage,
            error=error,
        )

    stderr_clean = (raw_stderr or "").strip()
    stdout_clean = (raw_stdout or "").strip()
    if exit_code == 0 and stdout_clean:
        return AgyRunResult(
            ok=True,
            response=stdout_clean,
            conversation_id=None,
            status="SUCCESS",
            exit_code=0,
        )
    return AgyRunResult(
        ok=False,
        response="",
        conversation_id=None,
        status="ERROR",
        exit_code=exit_code,
        error=stderr_clean or stdout_clean or f"claude exited with code {exit_code}",
    )


SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]


def _default_runner(
    cmd: list[str], *, cwd: Optional[str] = None, timeout: Optional[float] = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def detect_agy(
    binary: Optional[str] = None, *, runner: Optional[SubprocessRunner] = None
) -> AgyStatus:
    """Detect whether the official `agy` CLI is installed and list its agents."""
    if binary is None:
        resolved = shutil.which("agy")
    else:
        resolved = shutil.which(binary) or (
            binary if (runner is not None or Path(binary).exists()) else None
        )

    if not resolved:
        return AgyStatus(installed=False, binary_path=None, agents=())

    run_fn = runner or _default_runner
    agents: tuple[str, ...] = ()
    try:
        proc = run_fn([resolved, "agent"], timeout=10.0)
        if proc.returncode == 0 and proc.stdout:
            agents = tuple(
                line.strip() for line in proc.stdout.splitlines() if line.strip()
            )
    except (OSError, subprocess.SubprocessError):
        agents = ()

    return AgyStatus(installed=True, binary_path=resolved, agents=agents)


def run_agy(
    cfg: AgyRunConfig,
    *,
    binary: Optional[str] = None,
    runner: Optional[SubprocessRunner] = None,
) -> AgyRunResult:
    """Execute an `agy` task via the official CLI and parse its stream-json output."""
    resolved = binary if binary is not None else shutil.which("agy")
    if not resolved:
        if runner is not None:
            resolved = "agy"
        else:
            return AgyRunResult(
                ok=False,
                response="",
                conversation_id=cfg.conversation_id,
                status="NOT_INSTALLED",
                exit_code=127,
                error="agy CLI not found on PATH",
            )

    cmd = build_agy_command(cfg, binary=resolved)
    run_fn = runner or _default_runner
    try:
        proc = run_fn(cmd, cwd=cfg.cwd, timeout=cfg.timeout_seconds)
    except subprocess.TimeoutExpired:
        return AgyRunResult(
            ok=False,
            response="",
            conversation_id=cfg.conversation_id,
            status="TIMEOUT",
            exit_code=124,
            error=f"agy timed out after {cfg.timeout_seconds}s",
        )
    except OSError as exc:
        return AgyRunResult(
            ok=False,
            response="",
            conversation_id=cfg.conversation_id,
            status="ERROR",
            exit_code=127,
            error=str(exc),
        )

    return parse_agy_stream_json(
        proc.stdout or "", exit_code=proc.returncode, raw_stderr=proc.stderr or ""
    )


def run_claude_delegate(
    prompt: str,
    *,
    model: Optional[str] = None,
    cwd: Optional[str] = None,
    resume_id: Optional[str] = None,
    timeout_seconds: float = 600.0,
    binary: Optional[str] = None,
    runner: Optional[SubprocessRunner] = None,
) -> AgyRunResult:
    """Execute a task through `claude-unlimited code --print --output-format json`."""
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    resolved = binary if binary is not None else shutil.which("claude-unlimited")
    if not resolved:
        if runner is not None:
            resolved = "claude-unlimited"
        else:
            return AgyRunResult(
                ok=False,
                response="",
                conversation_id=resume_id,
                status="NOT_INSTALLED",
                exit_code=127,
                error="claude-unlimited CLI not found on PATH",
            )

    cmd = build_claude_delegate_command(
        prompt,
        model=model,
        claude_unlimited_bin=resolved,
        resume_id=resume_id,
    )
    run_fn = runner or _default_runner
    try:
        proc = run_fn(cmd, cwd=cwd, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        return AgyRunResult(
            ok=False,
            response="",
            conversation_id=resume_id,
            status="TIMEOUT",
            exit_code=124,
            error=f"claude-unlimited timed out after {timeout_seconds}s",
        )
    except OSError as exc:
        return AgyRunResult(
            ok=False,
            response="",
            conversation_id=resume_id,
            status="ERROR",
            exit_code=127,
            error=str(exc),
        )

    return parse_claude_json_output(
        proc.stdout or "", exit_code=proc.returncode, raw_stderr=proc.stderr or ""
    )


def _resolve_cli_binary(
    binary: Optional[str], default_name: str, *, has_runner: bool
) -> Optional[str]:
    if binary == "":
        return None
    if binary is None:
        return shutil.which(default_name)
    return shutil.which(binary) or (
        binary if (has_runner or Path(binary).exists()) else None
    )


def is_claude_mcp_registered(claude_json_path: Optional[Path] = None) -> bool:
    """Return True if `mcpServers.antigravity` is present in `~/.claude.json`."""
    path = claude_json_path if claude_json_path is not None else Path.home() / ".claude.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    return servers.get("antigravity") is not None


def is_agy_mcp_registered(
    *, binary: Optional[str] = None, runner: Optional[SubprocessRunner] = None
) -> bool:
    """Return True if `agy mcp list` includes a `claude-unlimited` entry."""
    resolved = _resolve_cli_binary(binary, "agy", has_runner=runner is not None)
    if not resolved:
        return False
    run_fn = runner or _default_runner
    try:
        proc = run_fn([resolved, "mcp", "list"], timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0 or not proc.stdout:
        return False
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.strip().split()
        if parts and parts[0] == "claude-unlimited":
            return True
    return False


def bridge_status(
    *,
    binary: Optional[str] = None,
    claude_json_path: Optional[Path] = None,
    runner: Optional[SubprocessRunner] = None,
) -> dict[str, Any]:
    """Inspect `agy` availability, agents, and Claude Code / `agy` MCP registration."""
    agy_status = detect_agy(binary=binary, runner=runner)
    claude_registered = is_claude_mcp_registered(claude_json_path=claude_json_path)
    agy_registered = (
        is_agy_mcp_registered(binary=agy_status.binary_path, runner=runner)
        if agy_status.installed
        else False
    )
    return {
        "installed": agy_status.installed,
        "binary_path": agy_status.binary_path,
        "agents": list(agy_status.agents),
        "claude_registered": claude_registered,
        "agy_registered": agy_registered,
    }


def configure_mcp(
    *,
    enabled: bool,
    bidirectional: bool = False,
    claude_bin: Optional[str] = None,
    agy_bin: Optional[str] = None,
    claude_unlimited_bin: str = "claude-unlimited",
    runner: Optional[SubprocessRunner] = None,
    claude_json_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Register or unregister the Antigravity MCP bridge in Claude Code (and optionally `agy`)."""
    run_fn = runner or _default_runner
    errors: list[str] = []

    resolved_claude = _resolve_cli_binary(
        claude_bin, "claude", has_runner=runner is not None
    )
    if not resolved_claude:
        errors.append("claude CLI not found on PATH")
    else:
        if enabled:
            claude_cmd = [
                resolved_claude,
                "mcp",
                "add",
                "--scope",
                "user",
                "antigravity",
                "--",
                claude_unlimited_bin,
                "antigravity-mcp",
            ]
        else:
            claude_cmd = [
                resolved_claude,
                "mcp",
                "remove",
                "--scope",
                "user",
                "antigravity",
            ]
        try:
            proc = run_fn(claude_cmd, timeout=30.0)
            if proc.returncode != 0:
                detail = (
                    (proc.stderr or "").strip()
                    or (proc.stdout or "").strip()
                    or f"claude mcp command exited with code {proc.returncode}"
                )
                errors.append(detail)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))

    resolved_agy = _resolve_cli_binary(
        agy_bin, "agy", has_runner=runner is not None
    )
    if bidirectional and resolved_agy:
        if enabled:
            agy_cmd = [
                resolved_agy,
                "mcp",
                "add",
                "claude-unlimited",
                "--",
                claude_unlimited_bin,
                "antigravity-mcp",
                "--direction",
                "claude",
            ]
        else:
            agy_cmd = [resolved_agy, "mcp", "remove", "claude-unlimited"]
        try:
            proc = run_fn(agy_cmd, timeout=30.0)
            if proc.returncode != 0:
                detail = (
                    (proc.stderr or "").strip()
                    or (proc.stdout or "").strip()
                    or f"agy mcp command exited with code {proc.returncode}"
                )
                errors.append(detail)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))

    status = bridge_status(
        binary=agy_bin,
        claude_json_path=claude_json_path,
        runner=runner,
    )
    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "status": status,
    }
