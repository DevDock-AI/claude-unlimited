"""Claude model -> Gemini model + thinking effort, and the context windows of
the Gemini models a Gemini Profile can be served by.

Mirrors grok_models.py: no catalogue refresh, one curated lineup. The user edits
the parity table in Settings (Settings.gemini_model_parity).
"""

from __future__ import annotations

from typing import Optional
from urllib.parse import urlparse

from . import gpt_windows
from .model_catalogue import base_id
from .openai_models import OpenAIModelTarget

# Thinking levels Google documents for the Gemini 4 models. `none`
# (thinkingBudget: 0) is deliberately absent: Google documents it for other
# families, not for these, so pinning it would be a guess.
EFFORTS = ("low", "medium", "high")

# Most capable first; also the rejected-model fallback ladder.
# gemini-4-argon is gone: Google's pricing page says it is deprecated and that
# requests to it now route to gemini-4-carbon. gemini-2.5-pro and
# gemini-2.5-flash are gone for the same reason, routing to gemini-3.8-flash
# and gemini-3.5-flash-lite respectively (ai.google.dev/gemini-api/docs/models,
# read 2026-12-13).
LADDER = (
    "gemini-4-carbon",
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
)

# Full selectable lineup in the Dashboard dropdowns, most capable first.
SELECTABLE = (
    "gemini-4-carbon",
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
)

DEFAULT_TARGET = OpenAIModelTarget("gemini-4-neon", "medium")

_FAMILIES: tuple = (
    ("fable", "claude-fable-5-2", OpenAIModelTarget("gemini-4-carbon", "high")),
    ("opus", "claude-opus-5-5", OpenAIModelTarget("gemini-4-neon", "high")),
    ("sonnet", "claude-sonnet-5-5", OpenAIModelTarget("gemini-4-hydrogen", "medium")),
    ("haiku", "claude-haiku-5-5", OpenAIModelTarget("gemini-3.8-flash", "low")),
)

DISPLAY_NAMES = {
    "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
}

# Context windows, in tokens. Source: https://ai.google.dev/gemini-api/docs/models
# (read 2026-12-13), which lists "Context 1M tokens" for each Gemini 4 model.
#
# Only the models that page documents are listed. gemini-3.8-flash and
# gemini-3.5-flash-lite are deliberately absent: that page does not state
# their windows, so they fall through to UNKNOWN_WINDOW and are budgeted as
# assumed rather than claimed. Add them here once a citation exists.
WINDOWS: dict[str, int] = {
    "gemini-4-carbon": 1_048_576,
    "gemini-4-neon": 1_048_576,
    "gemini-4-hydrogen": 1_048_576,
}
UNKNOWN_WINDOW = 1_048_576
BACKEND_GEMINI_API = "gemini_api"
BACKEND_UNKNOWN = "unknown"
MIN_BUDGET = gpt_windows.budget_for(UNKNOWN_WINDOW)


def default_parity_rows() -> list[dict]:
    return [
        {"claude_model": claude_id, "model": t.model, "effort": t.reasoning_effort}
        for _family, claude_id, t in _FAMILIES
    ]


def normalize_parity(raw) -> list[dict]:
    """The model map in force, as complete {claude_model, model, effort} rows."""
    rows = []
    if isinstance(raw, list):
        for entry in raw:
            claude_id = entry.get("claude_model") if isinstance(entry, dict) else None
            if not isinstance(claude_id, str) or not claude_id:
                continue
            fallback = _family_target(claude_id)
            model, effort = entry.get("model"), entry.get("effort")
            rows.append({
                "claude_model": claude_id,
                "model": model if isinstance(model, str) and model else fallback.model,
                "effort": effort if isinstance(effort, str) and effort in EFFORTS else fallback.reasoning_effort,
            })
    return rows or default_parity_rows()


def _family_target(claude_model: Optional[str]) -> OpenAIModelTarget:
    lowered = (claude_model or "").lower()
    for family, _id, target in _FAMILIES:
        if family in lowered:
            return target
    return DEFAULT_TARGET


def _match_row(rows: list[dict], requested: str) -> Optional[dict]:
    """Exact id, then dated/undated base id, then the first row of the same family."""
    for row in rows:
        if row["claude_model"] == requested:
            return row
    base = base_id(requested)
    for row in rows:
        if base_id(row["claude_model"]) == base:
            return row
    lowered = requested.lower()
    for family, _id, _target in _FAMILIES:
        if family in lowered:
            for row in rows:
                if family in row["claude_model"].lower():
                    return row
    return None


def map_model(
    requested_claude_model: Optional[str],
    *,
    override_model: Optional[str] = None,
    override_reasoning_effort: Optional[str] = None,
    parity=None,
) -> OpenAIModelTarget:
    """Resolve an incoming Claude model id to a Gemini model + thinking effort."""
    row = _match_row(normalize_parity(parity), requested_claude_model) if requested_claude_model else None
    mapped = (
        OpenAIModelTarget(row["model"], row["effort"])
        if row is not None
        else _family_target(requested_claude_model)
    )
    return OpenAIModelTarget(
        override_model or mapped.model,
        override_reasoning_effort or mapped.reasoning_effort,
    )


def fallback_models(model: str) -> list[str]:
    """Models to try after `model` was rejected, starting below it."""
    if model not in LADDER:
        return list(LADDER)
    index = LADDER.index(model)
    return list(LADDER[index + 1:] + LADDER[:index])


def backend_for(auth_mode: Optional[str], base_url: Optional[str]) -> str:
    if not base_url or not base_url.strip():
        return BACKEND_GEMINI_API
    try:
        return (
            BACKEND_GEMINI_API
            if urlparse(base_url).hostname == "generativelanguage.googleapis.com"
            else BACKEND_UNKNOWN
        )
    except ValueError:
        return BACKEND_UNKNOWN


def window_for(
    model: Optional[str],
    auth_mode: Optional[str] = None,
    base_url: Optional[str] = None,
) -> "gpt_windows.WindowInfo":
    backend = backend_for(auth_mode, base_url)
    key = (model or "").strip().lower()
    known = key in WINDOWS and backend != BACKEND_UNKNOWN
    window = WINDOWS[key] if known else UNKNOWN_WINDOW
    return gpt_windows.WindowInfo(
        key or "?",
        backend,
        window,
        gpt_windows.budget_for(window),
        assumed=not known,
    )


def profile_windows(profile, parity=None) -> dict:
    """What the capacity guard budgets for this Gemini Profile."""
    override = getattr(profile, "codex_model", None)
    effort = getattr(profile, "codex_reasoning_effort", None)
    claude_ids: list = [None]
    try:
        rows = normalize_parity(parity)
        claude_ids += [r["claude_model"] for r in rows]
    except Exception:
        rows = None
    targets: list[str] = []
    for claude_id in claude_ids:
        try:
            model = map_model(
                claude_id,
                override_model=override,
                override_reasoning_effort=effort,
                parity=rows,
            ).model
        except Exception:
            model = override
        if model and model not in targets:
            targets.append(model)
    infos = [
        window_for(m, getattr(profile, "auth_mode", None), getattr(profile, "base_url", None))
        for m in targets
    ] or [
        window_for(None, getattr(profile, "auth_mode", None), getattr(profile, "base_url", None))
    ]
    tightest = min(infos, key=lambda i: i.budget)
    return {
        "models": [i.model for i in infos],
        "backend": tightest.backend,
        "window": tightest.window,
        "budget": tightest.budget,
        "assumed": any(i.assumed for i in infos),
    }


def advertised_models(parity=None) -> list[tuple[str, str]]:
    from .openai_models import _claude_label

    out = []
    for row in normalize_parity(parity):
        backing = DISPLAY_NAMES.get(row["model"], row["model"])
        out.append((
            row["claude_model"],
            f"{_claude_label(row['claude_model'], None)} | {backing} · {row['effort']}",
        ))
    return out


def selectable_models() -> list[dict]:
    return [{"id": m, "label": DISPLAY_NAMES.get(m, m)} for m in SELECTABLE]


def automatic_mapping(parity=None) -> list[dict]:
    from .openai_models import _claude_label

    out = []
    for row in normalize_parity(parity):
        default = _family_target(row["claude_model"])
        out.append({
            "claude_model": row["claude_model"],
            "claude_label": _claude_label(row["claude_model"], None),
            "model": row["model"],
            "reasoning_effort": row["effort"],
            "default_model": default.model,
            "default_effort": default.reasoning_effort,
            "overridden": row["model"] != default.model or row["effort"] != default.reasoning_effort,
        })
    return out


def estimated_floor_bytes() -> int:
    return (MIN_BUDGET - gpt_windows.FIXED_OVERHEAD) * int(gpt_windows.BYTES_PER_TOKEN)
