"""Claude model -> Grok model + reasoning effort, and the context windows of
the Grok models a Grok Profile can be served by.

The Grok counterpart of openai_models.py, much smaller on purpose: no catalogue
refresh, one lineup. The tiering is a parity guess, as Codex's is. Fable and
Opus land on the flagship `grok-4.7` at its top efforts, Sonnet on the same
model at medium, Haiku on the fast tier at low. Raising a row raises what a
session costs against the weekly credit allowance, so treat it as a spending
decision; the user edits the table in Settings (Settings.grok_model_parity).

Model ids, efforts and windows come from the `grok` CLI's own model cache
(grok 1.0.92). Anything this table does not know is handled, not refused: an
unknown Claude model maps by family, an unknown Grok model gets the default
window and says so ("assumed").
"""

from __future__ import annotations

from typing import Optional

from . import gpt_windows
from .model_catalogue import base_id
from .openai_models import OpenAIModelTarget

# Grok effort tiers the CLI offers. `none`/`max` are Codex-only.
EFFORTS = ("low", "medium", "high", "xhigh")

# Most capable first; also the rejected-model fallback ladder.
LADDER = ("grok-4.7", "grok-4.7-build-fast", "grok-4.6", "grok-4.5")

DEFAULT_TARGET = OpenAIModelTarget("grok-4.7", "medium")

# (family substring, target). The rows a fresh install starts from use these
# ids: they are the ones the `cu code` /model picker relabels (cli._MODEL_TIER_IDS).
_FAMILIES: tuple = (
    ("fable", "claude-fable-5-2", OpenAIModelTarget("grok-4.7", "xhigh")),
    ("opus", "claude-opus-5-5", OpenAIModelTarget("grok-4.7", "high")),
    ("sonnet", "claude-sonnet-5-5", OpenAIModelTarget("grok-4.7", "medium")),
    ("haiku", "claude-haiku-5-5", OpenAIModelTarget("grok-4.7-build-fast", "low")),
)

DISPLAY_NAMES = {
    "grok-4.7": "Grok 4.7",
    "grok-4.7-build-fast": "Grok 4.7 Build Fast",
    "grok-4.6": "Grok 4.6",
    "grok-4.5": "Grok 4.5",
}

# Context window per model, from the CLI's cache. The CLI offers 500K on
# grok-4.7 as an option; the guard budgets the 256K default, like Codex's.
WINDOWS: dict[str, int] = {"grok-4.7": 256_000, "grok-4.7-build-fast": 256_000,
                           "grok-4.6": 256_000, "grok-4.5": 256_000}
UNKNOWN_WINDOW = 256_000
BACKEND_SUBSCRIPTION = "grok_subscription"
BACKEND_XAI_API = "xai_api"
BACKEND_UNKNOWN = "unknown"   # an api_key Profile pointed at a custom base_url
MIN_BUDGET = gpt_windows.budget_for(UNKNOWN_WINDOW)


def default_parity_rows() -> list[dict]:
    return [{"claude_model": claude_id, "model": t.model, "effort": t.reasoning_effort}
            for _family, claude_id, t in _FAMILIES]


def normalize_parity(raw) -> list[dict]:
    """The model map in force, as complete {claude_model, model, effort} rows.
    Tolerant by design: a malformed entry is skipped, a row missing its model
    or effort takes the family's default, and an empty or unreadable list
    means the defaults (never "advertise nothing")."""
    rows = []
    if isinstance(raw, list):
        for entry in raw:
            claude_id = entry.get("claude_model") if isinstance(entry, dict) else None
            if not isinstance(claude_id, str) or not claude_id:
                continue
            fallback = _family_target(claude_id)
            model, effort = entry.get("model"), entry.get("effort")
            rows.append({"claude_model": claude_id,
                         "model": model if isinstance(model, str) and model else fallback.model,
                         "effort": effort if isinstance(effort, str) and effort else fallback.reasoning_effort})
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


def map_model(requested_claude_model: Optional[str], *, override_model: Optional[str] = None,
              override_reasoning_effort: Optional[str] = None, parity=None) -> OpenAIModelTarget:
    """What to send xAI for an incoming Claude model id. Precedence, narrowest
    first: the Profile's own override, then the user's parity list, then the
    built-in family table. Model and effort override independently, and a
    model-only override keeps the effort this Claude model would have used."""
    row = _match_row(normalize_parity(parity), requested_claude_model) if requested_claude_model else None
    mapped = (OpenAIModelTarget(row["model"], row["effort"]) if row is not None
              else _family_target(requested_claude_model))
    return OpenAIModelTarget(override_model or mapped.model, override_reasoning_effort or mapped.reasoning_effort)


def fallback_models(model: str) -> list[str]:
    """Models to try after `model` was rejected, starting below it; a model
    outside the ladder falls back to the whole ladder."""
    if model not in LADDER:
        return list(LADDER)
    index = LADDER.index(model)
    return list(LADDER[index + 1:] + LADDER[:index])


def backend_for(auth_mode: Optional[str], base_url: Optional[str]) -> str:
    if auth_mode != "api_key":
        return BACKEND_SUBSCRIPTION
    if not base_url or not base_url.strip():
        return BACKEND_XAI_API
    from urllib.parse import urlparse
    try:
        return BACKEND_XAI_API if urlparse(base_url).hostname == "api.x.ai" else BACKEND_UNKNOWN
    except ValueError:
        return BACKEND_UNKNOWN


def window_for(model: Optional[str], auth_mode: Optional[str] = None,
               base_url: Optional[str] = None) -> "gpt_windows.WindowInfo":
    """The window and per-request input budget for `model`. Never raises; an
    id this table has not met is `assumed` at UNKNOWN_WINDOW."""
    backend = backend_for(auth_mode, base_url)
    key = (model or "").strip().lower()
    known = key in WINDOWS and backend != BACKEND_UNKNOWN
    window = WINDOWS[key] if known else UNKNOWN_WINDOW
    return gpt_windows.WindowInfo(key or "?", backend, window, gpt_windows.budget_for(window), assumed=not known)


def profile_windows(profile, parity=None) -> dict:
    """What the capacity guard budgets for this Grok Profile: the Grok ids its
    parity rows resolve to (plus the default) and the tightest window among
    them. Same shape as openai_models.codex_profile_windows. Never raises."""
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
            model = map_model(claude_id, override_model=override, override_reasoning_effort=effort,
                              parity=rows).model
        except Exception:
            model = override
        if model and model not in targets:
            targets.append(model)
    infos = [window_for(m, getattr(profile, "auth_mode", None), getattr(profile, "base_url", None))
             for m in targets] or [window_for(None, getattr(profile, "auth_mode", None),
                                              getattr(profile, "base_url", None))]
    tightest = min(infos, key=lambda i: i.budget)
    return {"models": [i.model for i in infos], "backend": tightest.backend, "window": tightest.window,
            "budget": tightest.budget, "assumed": any(i.assumed for i in infos)}


def advertised_models(parity=None) -> list[tuple[str, str]]:
    """(claude_id, display name) pairs a Grok Profile answers GET /v1/models
    with: exactly the saved rows, ids kept Anthropic-shaped so Claude Code
    sends the pick straight back, display naming the Grok model and effort in
    the `<claude> | <backing> · <effort>` shape cli._fetch_parity_labels reads."""
    from .openai_models import _claude_label

    out = []
    for row in normalize_parity(parity):
        backing = DISPLAY_NAMES.get(row["model"], row["model"])
        out.append((row["claude_model"], f"{_claude_label(row['claude_model'], None)} | {backing} · {row['effort']}"))
    return out


def selectable_models() -> list[dict]:
    """`[{"id","label"}]` of the Grok models a row or a Profile override may
    pick, most capable first."""
    return [{"id": m, "label": DISPLAY_NAMES.get(m, m)} for m in LADDER]


def automatic_mapping(parity=None) -> list[dict]:
    """The model map the Dashboard renders: one entry per saved row, carrying
    the built-in default beside it so the UI can mark an override and preview a
    Reset. Same job as openai_models.automatic_mapping, with a plain `model`."""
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
    """gateway._request_guard's stage-1 cutoff for this backend: a body this
    small cannot exceed MIN_BUDGET, so nothing is parsed or sized."""
    return (MIN_BUDGET - gpt_windows.FIXED_OVERHEAD) * int(gpt_windows.BYTES_PER_TOKEN)
