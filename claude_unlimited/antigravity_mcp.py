"""Stdlib-only JSON-RPC 2.0 stdio MCP server for the Antigravity bridge.

Supports two directions:
  - ``antigravity`` (default): exposes ``antigravity_run``,
    ``antigravity_continue``, and ``antigravity_status`` so Claude Code can
    delegate tasks to the official ``agy`` CLI.
  - ``claude``: exposes ``claude_unlimited_run`` so ``agy`` can delegate tasks
    back to the user's ``claude-unlimited`` pool.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Callable, Mapping, Optional, TextIO

from . import __version__
from . import antigravity_bridge as bridge

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05")
VALID_DIRECTIONS: tuple[str, ...] = ("antigravity", "claude")

_ANTIGRAVITY_TOOLS: list[dict[str, Any]] = [
    {
        "name": "antigravity_run",
        "description": (
            "Run a new subagent task using the official Google Antigravity (`agy`) CLI. "
            "Returns the response and a conversation_id for follow-up turns via antigravity_continue."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Task prompt to send to Antigravity.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional Antigravity model name.",
                },
                "effort": {
                    "type": "string",
                    "enum": list(bridge.VALID_EFFORTS),
                    "description": "Optional reasoning effort level.",
                },
                "mode": {
                    "type": "string",
                    "enum": list(bridge.VALID_MODES),
                    "description": "Optional Antigravity permission mode.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional working directory for the task.",
                },
                "add_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional extra directories to expose to Antigravity.",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional named Antigravity agent.",
                },
                "skip_permissions": {
                    "type": "boolean",
                    "description": "Pass --dangerously-skip-permissions to agy.",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "Maximum runtime in seconds (default 600).",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "antigravity_continue",
        "description": (
            "Continue an existing Google Antigravity (`agy`) conversation by conversation_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation ID returned by a prior antigravity_run call.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Follow-up prompt for the existing conversation.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional Antigravity model name.",
                },
                "effort": {
                    "type": "string",
                    "enum": list(bridge.VALID_EFFORTS),
                    "description": "Optional reasoning effort level.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional working directory.",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "Maximum runtime in seconds (default 600).",
                },
            },
            "required": ["conversation_id", "prompt"],
        },
    },
    {
        "name": "antigravity_status",
        "description": (
            "Report whether the official `agy` CLI is installed, its binary path, and available agents."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]

_CLAUDE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "claude_unlimited_run",
        "description": (
            "Delegate a task to the user's Claude Unlimited pool via `claude-unlimited code --print --output-format json`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Task prompt to send to Claude Unlimited.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model override passed to Claude Code.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional working directory for the task.",
                },
                "resume_id": {
                    "type": "string",
                    "description": "Optional session_id to resume a prior conversation.",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "Maximum runtime in seconds (default 600).",
                },
            },
            "required": ["prompt"],
        },
    },
]


def tools_for_direction(direction: str) -> list[dict[str, Any]]:
    if direction == "antigravity":
        return list(_ANTIGRAVITY_TOOLS)
    if direction == "claude":
        return list(_CLAUDE_TOOLS)
    raise ValueError(
        f"invalid direction {direction!r}; expected one of {', '.join(VALID_DIRECTIONS)}"
    )


def _ok_response(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error_response(
    req_id: Any, code: int, message: str, *, data: Any = None
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _format_run_summary(res: bridge.AgyRunResult) -> str:
    parts: list[str] = []
    if res.ok:
        parts.append(res.response.strip() if res.response else "(empty response)")
    else:
        parts.append(f"Error ({res.status}, exit {res.exit_code}): {res.error or 'unknown error'}")
        if res.response.strip():
            parts.append(res.response.strip())
    meta: list[str] = [f"status={res.status}"]
    if res.conversation_id:
        meta.append(f"conversation_id={res.conversation_id}")
    if res.duration_seconds is not None:
        meta.append(f"duration={res.duration_seconds:.2f}s")
    parts.append(f"[{' | '.join(meta)}]")
    return "\n\n".join(parts)


def _format_status_summary(st: bridge.AgyStatus) -> str:
    if not st.installed:
        return "Google Antigravity (`agy`) is NOT installed or not on PATH."
    agents_str = ", ".join(st.agents) if st.agents else "(none listed)"
    return f"Google Antigravity (`agy`) installed at {st.binary_path}. Agents: {agents_str}"


def _tool_result_payload(
    summary: str, data: dict[str, Any], *, is_error: bool = False
) -> dict[str, Any]:
    return {
        "content": [
            {"type": "text", "text": summary},
            {"type": "text", "text": json.dumps(data, ensure_ascii=False)},
        ],
        "isError": is_error,
    }


def _call_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    direction: str,
    executors: Optional[Mapping[str, Callable[..., Any]]] = None,
) -> tuple[Optional[dict[str, Any]], Optional[tuple[int, str]]]:
    """Execute a tool call. Returns (result_dict, None) or (None, (rpc_code, rpc_msg))."""
    allowed = {t["name"] for t in tools_for_direction(direction)}
    if name not in allowed:
        return None, (-32602, f"Unknown tool: {name}")

    exec_map = executors or {}

    try:
        if name == "antigravity_run":
            prompt = arguments.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError("prompt is required and must be a non-empty string")
            raw_dirs = arguments.get("add_dirs") or ()
            if not isinstance(raw_dirs, (list, tuple)) or not all(
                isinstance(d, str) for d in raw_dirs
            ):
                raise ValueError("add_dirs must be a list of strings")
            timeout = float(arguments.get("timeout_seconds", 600.0))
            cfg = bridge.AgyRunConfig(
                prompt=prompt,
                model=arguments.get("model"),
                effort=arguments.get("effort"),
                mode=arguments.get("mode"),
                cwd=arguments.get("cwd"),
                add_dirs=tuple(raw_dirs),
                skip_permissions=bool(arguments.get("skip_permissions", False)),
                agent=arguments.get("agent"),
                timeout_seconds=timeout,
            )
            bridge.build_agy_command(cfg)
            run_fn = exec_map.get("run_agy", bridge.run_agy)
            with bridge.track_live_run(cfg.model, cfg.timeout_seconds):
                res = run_fn(cfg)
            try:
                record_fn = exec_map.get("record_usage", bridge.record_usage)
                record_fn(res, model=cfg.model)
            except Exception:
                pass
            return _tool_result_payload(
                _format_run_summary(res), res.to_dict(), is_error=not res.ok
            ), None

        if name == "antigravity_continue":
            cid = arguments.get("conversation_id")
            if not isinstance(cid, str) or not cid.strip():
                raise ValueError("conversation_id is required and must be a non-empty string")
            prompt = arguments.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError("prompt is required and must be a non-empty string")
            timeout = float(arguments.get("timeout_seconds", 600.0))
            cfg = bridge.AgyRunConfig(
                prompt=prompt,
                model=arguments.get("model"),
                effort=arguments.get("effort"),
                cwd=arguments.get("cwd"),
                conversation_id=cid.strip(),
                timeout_seconds=timeout,
            )
            bridge.build_agy_command(cfg)
            run_fn = exec_map.get("run_agy", bridge.run_agy)
            with bridge.track_live_run(cfg.model, cfg.timeout_seconds):
                res = run_fn(cfg)
            try:
                record_fn = exec_map.get("record_usage", bridge.record_usage)
                record_fn(res, model=cfg.model)
            except Exception:
                pass
            return _tool_result_payload(
                _format_run_summary(res), res.to_dict(), is_error=not res.ok
            ), None

        if name == "antigravity_status":
            detect_fn = exec_map.get("detect_agy", bridge.detect_agy)
            st = detect_fn()
            return _tool_result_payload(
                _format_status_summary(st), st.to_dict(), is_error=False
            ), None

        if name == "claude_unlimited_run":
            prompt = arguments.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError("prompt is required and must be a non-empty string")
            timeout = float(arguments.get("timeout_seconds", 600.0))
            if timeout <= 0:
                raise ValueError("timeout_seconds must be positive")
            run_fn = exec_map.get("run_claude_delegate", bridge.run_claude_delegate)
            res = run_fn(
                prompt,
                model=arguments.get("model"),
                cwd=arguments.get("cwd"),
                resume_id=arguments.get("resume_id"),
                timeout_seconds=timeout,
            )
            return _tool_result_payload(
                _format_run_summary(res), res.to_dict(), is_error=not res.ok
            ), None
    except ValueError as exc:
        err_data = {"ok": False, "error": str(exc)}
        return _tool_result_payload(f"Invalid arguments: {exc}", err_data, is_error=True), None

    return None, (-32602, f"Unknown tool: {name}")


def handle_request(
    msg: dict[str, Any],
    *,
    direction: str = "antigravity",
    executors: Optional[Mapping[str, Callable[..., Any]]] = None,
) -> Optional[dict[str, Any]]:
    """Handle one parsed JSON-RPC 2.0 request. Notifications return None."""
    if direction not in VALID_DIRECTIONS:
        raise ValueError(
            f"invalid direction {direction!r}; expected one of {', '.join(VALID_DIRECTIONS)}"
        )

    if not isinstance(msg, dict):
        return _error_response(None, -32600, "Invalid Request")

    method = msg.get("method")
    has_id = "id" in msg
    req_id = msg.get("id")

    if not isinstance(method, str) or not method:
        if not has_id:
            return None
        return _error_response(req_id, -32600, "Invalid Request: missing method")

    # JSON-RPC 2.0 notifications have no id and expect no response.
    if not has_id or method.startswith("notifications/"):
        return None

    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _error_response(req_id, -32602, "Invalid params: expected object")

    if method == "initialize":
        requested = params.get("protocolVersion")
        negotiated = (
            requested
            if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        return _ok_response(
            req_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": f"claude-unlimited-{direction}-mcp",
                    "version": __version__,
                },
            },
        )

    if method == "ping":
        return _ok_response(req_id, {})

    if method == "tools/list":
        return _ok_response(req_id, {"tools": tools_for_direction(direction)})

    if method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return _error_response(req_id, -32602, "Invalid params: missing tool name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error_response(req_id, -32602, "Invalid params: arguments must be an object")

        result, rpc_err = _call_tool(
            tool_name, arguments, direction=direction, executors=executors
        )
        if rpc_err is not None:
            return _error_response(req_id, rpc_err[0], rpc_err[1])
        assert result is not None
        return _ok_response(req_id, result)

    return _error_response(req_id, -32601, f"Method not found: {method}")


def serve_stdio(
    *,
    direction: str = "antigravity",
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
    executors: Optional[Mapping[str, Callable[..., Any]]] = None,
) -> int:
    """Run the newline-delimited JSON-RPC 2.0 MCP server on stdio."""
    if direction not in VALID_DIRECTIONS:
        raise ValueError(
            f"invalid direction {direction!r}; expected one of {', '.join(VALID_DIRECTIONS)}"
        )

    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = _error_response(None, -32700, f"Parse error: {exc}")
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
            continue

        resp = handle_request(msg, direction=direction, executors=executors)
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()

    return 0
