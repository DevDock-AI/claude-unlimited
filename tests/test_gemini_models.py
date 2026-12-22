"""Tests for claude_unlimited.gemini_models."""

from __future__ import annotations

from claude_unlimited import gemini_models
from claude_unlimited.config import Profile


def test_default_parity_rows_cover_all_four_families():
    rows = gemini_models.default_parity_rows()
    by_claude = {r["claude_model"]: (r["model"], r["effort"]) for r in rows}
    assert by_claude == {
        "claude-fable-5-2": ("gemini-4-carbon", "high"),
        "claude-opus-5-5": ("gemini-4-neon", "high"),
        "claude-sonnet-5-5": ("gemini-4-hydrogen", "medium"),
        "claude-haiku-5-5": ("gemini-3.8-flash", "low"),
    }


def test_map_model_uses_family_defaults_and_overrides():
    t = gemini_models.map_model("claude-opus-4-6")
    assert t.model == "gemini-4-neon"
    assert t.reasoning_effort == "high"

    t_override = gemini_models.map_model(
        "claude-sonnet-5-5",
        override_model="gemini-4-argon",
        override_reasoning_effort="none",
    )
    assert t_override.model == "gemini-4-argon"
    assert t_override.reasoning_effort == "none"

    t_unknown = gemini_models.map_model("some-unknown-model")
    assert t_unknown == gemini_models.DEFAULT_TARGET


def test_map_model_respects_custom_parity_rows():
    custom = [{"claude_model": "claude-sonnet-5-5", "model": "gemini-2.5-pro", "effort": "high"}]
    t = gemini_models.map_model("claude-sonnet-5-5", parity=custom)
    assert t.model == "gemini-2.5-pro"
    assert t.reasoning_effort == "high"


def test_normalize_parity_falls_back_on_malformed_entries():
    rows = gemini_models.normalize_parity([
        "not-a-dict",
        {"claude_model": ""},
        {"claude_model": "claude-haiku-5-5", "model": "gemini-2.5-flash", "effort": "bogus"},
    ])
    assert len(rows) == 1
    assert rows[0] == {"claude_model": "claude-haiku-5-5", "model": "gemini-2.5-flash", "effort": "low"}
    assert gemini_models.normalize_parity([]) == gemini_models.default_parity_rows()


def test_fallback_models_walks_ladder_below_rejected_model():
    fb = gemini_models.fallback_models("gemini-4-neon")
    assert fb[0] == "gemini-4-hydrogen"
    assert "gemini-4-neon" not in fb
    assert set(fb) == set(gemini_models.LADDER) - {"gemini-4-neon"}
    assert gemini_models.fallback_models("custom-model") == list(gemini_models.LADDER)


def test_windows_and_profile_windows_are_1m():
    # The Gemini 4 models are the ones Google's models page documents a 1M
    # window for; 3.8 Flash and 3.5 Flash-Lite are budgeted at the same size
    # but flagged assumed, because that page does not state theirs.
    for model in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"):
        info = gemini_models.window_for(model)
        assert info.window == 1_048_576
        assert info.assumed is False
    for model in ("gemini-3.8-flash", "gemini-3.5-flash-lite"):
        info = gemini_models.window_for(model)
        assert info.window == 1_048_576
        assert info.assumed is True
        assert info.backend == gemini_models.BACKEND_GEMINI_API

    custom_url = gemini_models.window_for("gemini-4-neon", base_url="https://proxy.example.com/v1beta")
    assert custom_url.backend == gemini_models.BACKEND_UNKNOWN
    assert custom_url.assumed is True

    profile = Profile(id="g1", name="Gemini", kind="gemini", auth_mode="api_key")
    summary = gemini_models.profile_windows(profile)
    assert summary["window"] == 1_048_576
    # The default map includes gemini-3.8-flash, whose window Google's page
    # does not state, so the summary is flagged assumed until that is cited.
    assert summary["assumed"] is True
    assert gemini_models.estimated_floor_bytes() > 0


def test_advertised_and_selectable_models():
    advertised = gemini_models.advertised_models()
    assert len(advertised) == 4
    assert any("Gemini 4 Neon" in label for _cid, label in advertised)

    selectable_ids = [m["id"] for m in gemini_models.selectable_models()]
    assert "gemini-4-carbon" in selectable_ids
    assert "gemini-3.5-flash-lite" in selectable_ids
    # Deprecated upstream: Google routes 2.5 Flash and 2.5 Pro to 3.5
    # Flash-Lite and 3.8 Flash, so neither is offered here.
    assert "gemini-2.5-flash" not in selectable_ids
    assert "gemini-2.5-pro" not in selectable_ids
    assert "gemini-4-argon" not in selectable_ids
