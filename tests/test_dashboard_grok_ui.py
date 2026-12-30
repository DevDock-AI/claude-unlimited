"""The Grok half of the dashboard. There is no JS test runner, so the real
static/app.js is run in node against a stub DOM (tests/js/dashboard_render.js)
and these tests read what it rendered, saved and toggled."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "claude_unlimited"


@pytest.fixture(scope="module")
def rendered():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    run = subprocess.run([node, str(ROOT / "tests" / "js" / "dashboard_render.js")],
                         capture_output=True, text=True, encoding="utf-8", timeout=60,
                         env={**os.environ, "TZ": "Etc/GMT+5"})
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_cost_chart_labels_keep_bucket_dates_in_a_negative_utc_offset(rendered):
    assert rendered["stats_labels"] == rendered["expected_stats_labels"]


def test_a_grok_card_names_its_tier_and_weekly_window_like_a_codex_one(rendered):
    assert "SuperGrok Lite" in rendered["grok_card"]
    assert "7d weekly" in rendered["grok_card"] and "exhausted" in rendered["grok_card"]
    assert "Plus" in rendered["codex_card"] and "7d weekly" in rendered["codex_card"]


def test_the_table_shows_a_gemini_key_its_token_limit_like_an_api_key(rendered):
    cells = rendered["threshold_cells"]
    assert cells["grok"] == "98%"
    assert cells["gemini"] == cells["api"] and "%" not in cells["gemini"]
    assert cells["gemini_unset"] and "%" not in cells["gemini_unset"]


def test_a_grok_card_with_no_tier_yet_says_grok(rendered):
    assert rendered["grok_badge_no_plan"] == "Grok"


def test_the_grok_detail_modal_shows_overrides_and_saves_them_in_the_shared_fields(rendered):
    d = rendered["grok_detail"]
    assert (d["grok_fields"], d["codex_fields"]) == ("", "none")
    assert (d["model"], d["effort"]) == ("grok-x", "high")
    assert d["status"] == "exhausted" and "7d weekly" in d["bars"]
    saved = rendered["grok_detail_save"]
    assert saved["codex_model"] == "grok-y" and saved["codex_reasoning_effort"] is None
    assert rendered["codex_detail"]["grok_fields"] == "none"  # codex profiles never see them


def test_a_codex_detail_modal_shows_its_request_limits_and_saves_them(rendered):
    d, saved = rendered["codex_detail"], rendered["codex_detail_save"]
    assert (d["concurrency_fields"], d["slots"]) == ("", ["3", "1"])
    assert (saved["max_concurrency"], saved["background_max_concurrency"]) == (4, None)
    assert rendered["grok_detail"]["concurrency_fields"] == "none"
    assert "max_concurrency" not in rendered["grok_detail_save"]   # a save of it would be refused


def test_the_model_table_merges_the_grok_list_by_claude_model_and_keeps_rows_only_in_one(rendered):
    # codex list: opus, sonnet; grok list: opus, haiku -> opus shares a row, sonnet has no Grok pair, haiku is Grok-only
    assert rendered["map_rows"] == ["gmodel_0=grok-x", "geffort_0=high", "gmodel_1=", "geffort_1=",
                                    "gmodel_2=grok-y", "geffort_2=low"]
    assert rendered["map_headers"] == {"model": "", "effort": ""}
    assert rendered["map_codex_only_row"] == ["claude-opus-5-5", "claude-sonnet-5-5"]   # Grok-only rows stay out of the Codex list
    assert rendered["map_collected"] == [{"claude_model": "claude-opus-5-5", "model": "grok-x", "effort": "high"},
                                         {"claude_model": "claude-haiku-5-5", "model": "grok-y", "effort": "low"}]


def test_the_profile_sort_list_follows_the_language(rendered):
    assert rendered["profile_sort"] == {
        "es": {"list": ["Prioridad", "Nombre", "Uso"], "closed": "Uso"},
        "en": {"list": ["Priority", "Name", "Usage"], "closed": "Usage"}}


def test_adding_a_row_seeds_its_grok_pair_and_save_and_reset_write_both_settings(rendered):
    assert rendered["map_after_add"][-1] == {"claude_model": "claude-fable-5-5", "model": "grok-y", "effort": "medium"}
    [saved] = rendered["map_save"]
    assert [r["claude_model"] for r in saved["model_parity"]] == ["claude-opus-5-5", "claude-sonnet-5-5"]
    assert [r["claude_model"] for r in saved["grok_model_parity"]] == ["claude-opus-5-5"]   # blank Grok cell = not in the Grok list
    assert rendered["map_reset"] == [{"model_parity": [], "grok_model_parity": []}]


def test_without_a_grok_profile_the_columns_are_gone_and_the_grok_setting_is_left_alone(rendered):
    assert rendered["map_rows_without_grok"] == [] and rendered["map_headers_without_grok"] == "none"
    assert rendered["map_save_without_grok"] == [["model_parity"]]


def test_the_grok_cli_toggle_patches_the_setting_and_the_sections_need_a_grok_profile(rendered):
    assert rendered["cli_toggle"] == [{"grok_cli_serving": True}] and rendered["cli_toggle_off_class"] is False
    assert rendered["visible_with_grok"] == {"cli": ""}
    assert rendered["visible_without_grok"] == {"cli": "none"}


def test_a_confirmed_action_that_fails_says_so(rendered):
    assert set(rendered["refused"]) == {
        "removeProfileFromDetail", "resetAllProfiles", "regeneratePlaceholderToken", "killProcess"}
    for toasts in rendered["refused"].values():
        assert toasts == [["error", "Couldn't complete that action", "offline"]]


def test_every_grok_string_the_page_asks_for_exists_in_english():
    en = json.loads((PKG / "locales" / "en.json").read_text(encoding="utf-8"))
    page = (PKG / "static" / "app.js").read_text(encoding="utf-8") + (PKG / "static" / "index.html").read_text(encoding="utf-8")
    asked = set(re.findall(r"""['"]((?:settings\.grok|modal\.detail\.grok)[a-z0-9_.]*)['"]""", page))
    assert asked and [k for k in asked if k not in en] == []
    assert [k for k in en if k.startswith(("settings.grok", "modal.detail.grok")) and k not in asked] == []


def test_statistics_displays_missing_prices_and_keeps_known_zero(rendered):
    assert "Total spend — " in rendered["stats_unpriced"]
    assert "$0.00" not in rendered["stats_unpriced"]
    mixed = rendered["stats_mixed"]
    assert "mixed $1.00 · 100% · Unpriced requests: 2" in mixed
    assert "zero $0.00 · 0%" in mixed
    assert mixed.count("unpriced — · Unpriced requests: 2") == 4
