import pytest

from claude_unlimited import connectors, grok_models, gpt_windows
from claude_unlimited.config import Profile, validated_settings_changes
from claude_unlimited.grok_models import map_model, normalize_parity


@pytest.mark.parametrize("claude_model,expected", [
    ("claude-fable-5-2", ("grok-4.7", "xhigh")),
    ("claude-opus-5-5", ("grok-4.7", "high")),
    ("claude-sonnet-5-5", ("grok-4.7", "medium")),
    ("claude-haiku-5-5", ("grok-4.7-build-fast", "low")),
])
def test_the_default_parity_table(claude_model, expected):
    target = map_model(claude_model)
    assert (target.model, target.reasoning_effort) == expected


@pytest.mark.parametrize("claude_model,expected", [
    ("claude-haiku-4-5-20251001", ("grok-4.7-build-fast", "low")),   # dated id of a known family
    ("claude-opus-9-9", ("grok-4.7", "high")),                        # a future model falls back by family
    ("something-else-entirely", ("grok-4.7", "medium")),
    (None, ("grok-4.7", "medium")),
])
def test_unknown_models_fall_back_by_family_then_to_the_default(claude_model, expected):
    target = map_model(claude_model)
    assert (target.model, target.reasoning_effort) == expected


def test_the_users_parity_list_beats_the_built_in_table():
    parity = [{"claude_model": "claude-sonnet-5-5", "model": "grok-4.6", "effort": "high"}]
    assert (map_model("claude-sonnet-5-5", parity=parity).model, map_model("claude-sonnet-5-5", parity=parity)
            .reasoning_effort) == ("grok-4.6", "high")
    # Another sonnet id lands on the sonnet row, an unrelated family on the table.
    assert map_model("claude-sonnet-4-6", parity=parity).model == "grok-4.6"
    assert map_model("claude-opus-5-5", parity=parity).model == "grok-4.7"


def test_a_profile_override_is_honoured_and_model_and_effort_override_independently():
    only_model = map_model("claude-haiku-5-5", override_model="grok-4.5")
    assert (only_model.model, only_model.reasoning_effort) == ("grok-4.5", "low")     # keeps this model's effort
    only_effort = map_model("claude-haiku-5-5", override_reasoning_effort="high")
    assert (only_effort.model, only_effort.reasoning_effort) == ("grok-4.7-build-fast", "high")


@pytest.mark.parametrize("raw", [None, [], {}, "x", 7, [None, "x", {"no": "model"}, {"claude_model": ""}]])
def test_a_malformed_parity_means_the_defaults_never_an_empty_picker(raw):
    assert normalize_parity(raw) == grok_models.default_parity_rows()


def test_a_sparse_row_takes_its_family_default():
    [row] = normalize_parity([{"claude_model": "claude-haiku-5-5"}])
    assert (row["model"], row["effort"]) == ("grok-4.7-build-fast", "low")


def test_the_fallback_ladder_starts_below_the_rejected_model():
    assert grok_models.fallback_models("grok-4.7") == ["grok-4.7-build-fast", "grok-4.6", "grok-4.5"]
    assert grok_models.fallback_models("grok-4.6") == ["grok-4.5", "grok-4.7", "grok-4.7-build-fast"]
    assert grok_models.fallback_models("custom") == list(grok_models.LADDER)


def test_windows_are_budgeted_like_codexs_and_unknown_ids_say_so():
    known = grok_models.window_for("grok-4.7", "grok_subscription")
    assert (known.window, known.assumed, known.budget) == (256_000, False, gpt_windows.budget_for(256_000))
    unknown = grok_models.window_for("grok-9", "grok_subscription")
    assert unknown.assumed and unknown.window == grok_models.UNKNOWN_WINDOW
    custom = grok_models.window_for("grok-4.7", "api_key", "https://proxy.example/v1")
    assert custom.assumed and custom.backend == "unknown"
    assert grok_models.window_for("grok-4.7", "api_key").backend == "xai_api"


def test_profile_windows_report_the_tightest_budget_and_honour_the_override():
    summary = grok_models.profile_windows(Profile(id="g", name="G", kind="grok", auth_mode="grok_subscription"))
    assert summary["models"] == ["grok-4.7", "grok-4.7-build-fast"] and summary["assumed"] is False
    odd = grok_models.profile_windows(Profile(id="g", name="G", kind="grok", auth_mode="grok_subscription",
                                              codex_model="grok-next"))
    assert odd["models"] == ["grok-next"] and odd["assumed"] is True


def test_the_models_listing_keeps_claude_ids_and_names_the_grok_model():
    listing = connectors.models_listing("grok", None)
    ids = [i for i, _ in listing]
    assert ids == ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
    assert listing[0][1].endswith("| Grok 4.7 · xhigh")      # the `| <model> · <effort>` shape the CLI picker parses


def test_the_grok_parity_setting_is_validated_whole():
    ok = validated_settings_changes({"grok_model_parity": [{"claude_model": "claude-opus-5-5", "effort": "xhigh"}]})
    assert ok["grok_model_parity"] == [{"claude_model": "claude-opus-5-5", "effort": "xhigh"}]
    for bad in ("x", [1], [{"claude_model": "a", "effort": "max"}], [{"claude_model": ""}],
                [{"claude_model": "a"}, {"claude_model": "a"}]):
        with pytest.raises(ValueError):
            validated_settings_changes({"grok_model_parity": bad})
