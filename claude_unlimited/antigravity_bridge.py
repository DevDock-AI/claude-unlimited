"""Google Antigravity (`agy`) CLI bridge for Claude Unlimited.

Invokes the unmodified official `agy` CLI over its documented flags
(`--output-format stream-json`, `-p=<prompt>`, `--conversation <id>`) and the
reverse `claude-unlimited code --print --output-format json` path. Never reads,
extracts, or handles Antigravity OAuth credentials or private tokens.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import config

VALID_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
VALID_MODES: tuple[str, ...] = ("plan", "accept-edits", "auto")
USAGE_FILENAME = "antigravity_usage.json"
USAGE_RETENTION_DAYS = 30
LIVE_DIRNAME = "antigravity_live"
LIVE_GRACE_SECONDS = 120.0
_USAGE_LOCK = threading.Lock()


def _default_extra_bin_dirs() -> tuple[Path, ...]:
    return (
        Path.home() / ".local" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    )


def _resolve_binary(
    name: str, *, extra_dirs: Optional[tuple[Path, ...]] = None
) -> Optional[str]:
    """Locate an executable on PATH, falling back to user/Homebrew bin dirs.

    macOS LaunchAgent daemons inherit a minimal PATH that strips `~/.local/bin`
    and `/opt/homebrew/bin`.
    """
    found = shutil.which(name)
    if found:
        return found
    if "/" in name or os.sep in name:
        return None
    dirs = _default_extra_bin_dirs() if extra_dirs is None else extra_dirs
    for directory in dirs:
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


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
    resolved = _resolve_cli_binary(binary, "agy", has_runner=runner is not None)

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


QUOTA_TTL_SECONDS = 300.0
_QUOTA_WINDOWS = {"weekly limit remaining": "weekly", "five hour limit remaining": "five_hour"}
_QUOTA_LOCK = threading.Lock()
_QUOTA: dict[str, Any] = {"pools": [], "fetched_at": None, "attempt_at": None, "running": False}


def parse_agy_usage(text: str) -> list[dict[str, Any]]:
    """Parse `agy usage` stdout: pool<TAB>window label<TAB>NN%<TAB>reset (optional)."""
    rows: list[dict[str, Any]] = []
    for line in (text or "").splitlines():
        cols = [c.strip() for c in line.split("\t")]
        if len(cols) < 3:
            continue
        window = _QUOTA_WINDOWS.get(cols[1].lower())
        pct = cols[2].rstrip("%")
        if not cols[0] or window is None or not pct.isdigit():
            continue
        rows.append({
            "pool": cols[0],
            "window": window,
            "remaining_percent": int(pct),
            "resets_at": (cols[3] if len(cols) > 3 else "") or None,
        })
    return rows


def reset_quota_cache() -> None:
    with _QUOTA_LOCK:
        _QUOTA.update(pools=[], fetched_at=None, attempt_at=None, running=False)


def _refresh_quota(binary: str, runner: Optional[SubprocessRunner]) -> None:
    pools = None
    try:
        proc = (runner or _default_runner)([binary, "usage"], timeout=30.0)
        if proc.returncode == 0:
            pools = parse_agy_usage(proc.stdout or "")
    except Exception:  # a failed refresh keeps the previous value
        pools = None
    with _QUOTA_LOCK:
        if pools:
            _QUOTA.update(pools=pools, fetched_at=datetime.now(timezone.utc).isoformat())
        _QUOTA["running"] = False


def read_quota(
    *,
    binary: Optional[str] = None,
    runner: Optional[SubprocessRunner] = None,
    ttl: float = QUOTA_TTL_SECONDS,
) -> dict[str, Any]:
    """Return the cached `agy usage` pools; refresh in a background thread when stale."""
    resolved = _resolve_cli_binary(binary, "agy", has_runner=runner is not None)
    now = datetime.now(timezone.utc).timestamp()
    with _QUOTA_LOCK:
        stale = _QUOTA["attempt_at"] is None or now - _QUOTA["attempt_at"] >= ttl
        if resolved and stale and not _QUOTA["running"]:
            _QUOTA.update(running=True, attempt_at=now)
            threading.Thread(
                target=_refresh_quota, args=(resolved, runner), daemon=True
            ).start()
        return {"pools": list(_QUOTA["pools"]), "fetched_at": _QUOTA["fetched_at"]}


def run_agy(
    cfg: AgyRunConfig,
    *,
    binary: Optional[str] = None,
    runner: Optional[SubprocessRunner] = None,
) -> AgyRunResult:
    """Execute an `agy` task via the official CLI and parse its stream-json output."""
    resolved = binary if binary is not None else _resolve_binary("agy")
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

    resolved = binary if binary is not None else _resolve_binary("claude-unlimited")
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
    binary: Optional[str],
    default_name: str,
    *,
    has_runner: bool,
    extra_dirs: Optional[tuple[Path, ...]] = None,
) -> Optional[str]:
    if binary == "":
        return None
    if binary is None:
        return _resolve_binary(default_name, extra_dirs=extra_dirs)
    return _resolve_binary(binary, extra_dirs=extra_dirs) or (
        binary if (has_runner or Path(binary).exists()) else None
    )


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)) and val > 0:
        return int(val)
    return 0


def _default_usage_path() -> Path:
    return config.APP_DIR / USAGE_FILENAME


def _empty_usage_state() -> dict[str, Any]:
    return {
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


def _normalize_usage(raw: Any, *, today_iso: str) -> dict[str, Any]:
    out = _empty_usage_state()
    if not isinstance(raw, dict):
        return out
    for key in (
        "total_calls",
        "failed_calls",
        "input_tokens",
        "output_tokens",
        "thinking_tokens",
        "cache_read_tokens",
        "total_tokens",
    ):
        out[key] = _nonneg_int(raw.get(key))
    last_used = raw.get("last_used_at")
    out["last_used_at"] = last_used if isinstance(last_used, str) and last_used else None
    last_model = raw.get("last_model")
    out["last_model"] = last_model if isinstance(last_model, str) and last_model else None

    daily_out: dict[str, dict[str, int]] = {}
    raw_daily = raw.get("daily")
    if isinstance(raw_daily, dict):
        for day_key, entry in raw_daily.items():
            if not isinstance(day_key, str) or not isinstance(entry, dict):
                continue
            daily_out[day_key] = {
                "calls": _nonneg_int(entry.get("calls")),
                "failed_calls": _nonneg_int(entry.get("failed_calls")),
                "input_tokens": _nonneg_int(entry.get("input_tokens")),
                "output_tokens": _nonneg_int(entry.get("output_tokens")),
                "thinking_tokens": _nonneg_int(entry.get("thinking_tokens")),
                "cache_read_tokens": _nonneg_int(entry.get("cache_read_tokens")),
                "total_tokens": _nonneg_int(entry.get("total_tokens")),
            }
    out["daily"] = daily_out
    today_entry = daily_out.get(today_iso)
    if today_entry is not None:
        out["today_calls"] = today_entry["calls"]
        out["today_tokens"] = today_entry["total_tokens"]
    return out


def read_usage(
    usage_path: Optional[Path] = None, *, now: Optional[datetime] = None
) -> dict[str, Any]:
    """Read local Antigravity CLI call and token usage, returning clean defaults on any error."""
    path = usage_path if usage_path is not None else _default_usage_path()
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today_iso = ts.date().isoformat()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return _empty_usage_state()
    return _normalize_usage(raw, today_iso=today_iso)


def _prune_daily(daily: dict[str, dict[str, int]], *, today: date) -> dict[str, dict[str, int]]:
    cutoff = today - timedelta(days=USAGE_RETENTION_DAYS)
    kept: dict[str, dict[str, int]] = {}
    for day_key, entry in daily.items():
        try:
            parsed = date.fromisoformat(day_key)
        except ValueError:
            continue
        if parsed >= cutoff:
            kept[day_key] = entry
    return kept


def record_usage(
    result: AgyRunResult,
    *,
    model: Optional[str] = None,
    usage_path: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Atomically record one Antigravity CLI run in `antigravity_usage.json`."""
    path = usage_path if usage_path is not None else _default_usage_path()
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = ts.date()
    today_iso = today.isoformat()
    iso_ts = ts.isoformat().replace("+00:00", "Z")

    usage = result.usage if isinstance(result.usage, dict) else {}
    in_tok = _nonneg_int(usage.get("input_tokens"))
    out_tok = _nonneg_int(usage.get("output_tokens"))
    think_tok = _nonneg_int(usage.get("thinking_tokens"))
    cache_tok = _nonneg_int(usage.get("cache_read_tokens"))
    raw_total = usage.get("total_tokens")
    if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool) and raw_total >= 0:
        tot_tok = int(raw_total)
    else:
        tot_tok = in_tok + out_tok + think_tok

    with _USAGE_LOCK:
        state = read_usage(usage_path=path, now=ts)
        state["total_calls"] += 1
        if not result.ok:
            state["failed_calls"] += 1
        state["input_tokens"] += in_tok
        state["output_tokens"] += out_tok
        state["thinking_tokens"] += think_tok
        state["cache_read_tokens"] += cache_tok
        state["total_tokens"] += tot_tok
        state["last_used_at"] = iso_ts
        if isinstance(model, str) and model.strip():
            state["last_model"] = model.strip()

        daily = dict(state["daily"])
        day_entry = dict(
            daily.get(
                today_iso,
                {
                    "calls": 0,
                    "failed_calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "thinking_tokens": 0,
                    "cache_read_tokens": 0,
                    "total_tokens": 0,
                },
            )
        )
        day_entry["calls"] += 1
        if not result.ok:
            day_entry["failed_calls"] += 1
        day_entry["input_tokens"] += in_tok
        day_entry["output_tokens"] += out_tok
        day_entry["thinking_tokens"] += think_tok
        day_entry["cache_read_tokens"] += cache_tok
        day_entry["total_tokens"] += tot_tok
        daily[today_iso] = day_entry
        daily = _prune_daily(daily, today=today)
        state["daily"] = daily
        state["today_calls"] = daily[today_iso]["calls"]
        state["today_tokens"] = daily[today_iso]["total_tokens"]

        persisted = {
            "total_calls": state["total_calls"],
            "failed_calls": state["failed_calls"],
            "input_tokens": state["input_tokens"],
            "output_tokens": state["output_tokens"],
            "thinking_tokens": state["thinking_tokens"],
            "cache_read_tokens": state["cache_read_tokens"],
            "total_tokens": state["total_tokens"],
            "last_used_at": state["last_used_at"],
            "last_model": state["last_model"],
            "daily": state["daily"],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp_path.write_text(
                json.dumps(persisted, indent=2, sort_keys=True), encoding="utf-8"
            )
            os.replace(tmp_path, path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return state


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


def _default_live_dir() -> Path:
    return config.APP_DIR / LIVE_DIRNAME


@contextmanager
def track_live_run(
    model: Optional[str],
    timeout_seconds: float,
    *,
    live_dir: Optional[Path] = None,
) -> Iterator[None]:
    """Mark an agy run as in flight for the dashboard; one file per run."""
    directory = live_dir if live_dir is not None else _default_live_dir()
    path = directory / f"{os.getpid()}-{uuid.uuid4().hex}.json"
    record = {
        "pid": os.getpid(),
        "model": model,
        "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "timeout_seconds": float(timeout_seconds),
    }
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
    except OSError:
        pass
    try:
        yield
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_live_runs(
    *,
    live_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """List in-flight runs, deleting stale, dead-pid or unreadable records."""
    directory = live_dir if live_dir is not None else _default_live_dir()
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    runs: list[dict[str, Any]] = []
    try:
        files = sorted(directory.glob("*.json"))
    except OSError:
        return runs
    for path in files:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            pid = int(raw["pid"])
            started = datetime.fromisoformat(str(raw["started_at"]).replace("Z", "+00:00"))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            limit = float(raw["timeout_seconds"]) + LIVE_GRACE_SECONDS
            model = raw.get("model")
            valid = _pid_alive(pid) and (current - started).total_seconds() <= limit
        except (OSError, ValueError, TypeError, KeyError):
            valid = False
        if not valid:
            try:
                path.unlink()
            except OSError:
                pass
            continue
        runs.append(
            {
                "model": model if isinstance(model, str) else None,
                "started_at": started.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
        )
    runs.sort(key=lambda r: r["started_at"])
    return runs


def bridge_status(
    *,
    binary: Optional[str] = None,
    claude_json_path: Optional[Path] = None,
    usage_path: Optional[Path] = None,
    live_dir: Optional[Path] = None,
    runner: Optional[SubprocessRunner] = None,
) -> dict[str, Any]:
    """Inspect `agy` availability, agents, MCP registration, and local usage."""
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
        "usage": read_usage(usage_path=usage_path),
        "live_runs": read_live_runs(live_dir=live_dir),
        "quota": (
            read_quota(binary=agy_status.binary_path, runner=runner)
            if agy_status.installed
            else {"pools": [], "fetched_at": None}
        ),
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
    usage_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Register or unregister the Antigravity MCP bridge in Claude Code (and optionally `agy`)."""
    run_fn = runner or _default_runner
    errors: list[str] = []
    resolved_cu = (
        _resolve_binary("claude-unlimited") or claude_unlimited_bin
        if (runner is None and claude_unlimited_bin == "claude-unlimited")
        else claude_unlimited_bin
    )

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
                resolved_cu,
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
                resolved_cu,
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
        usage_path=usage_path,
        runner=runner,
    )
    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "status": status,
    }
