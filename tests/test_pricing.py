import datetime
import json

import pytest

import claude_unlimited.model_catalogue as mc
import claude_unlimited.pricing as pricing

TODAY = datetime.date(2026, 9, 7)


@pytest.fixture(scope="module")
def vendored_catalogue():
    """The shipped offline snapshot, parsed exactly as initialize() would —
    read from disk, never the network."""
    raw = json.loads(mc._VENDORED_FILE.read_text(encoding="utf-8"))
    return mc.parse(raw, today=TODAY)


def test_find_price_matches_dated_snapshot_model_id():
    price = pricing.find_price("claude-haiku-4-5-20251001")
    assert price is not None
    assert price.prefix == "claude-haiku-4-5"


def test_find_price_matches_bare_model_id():
    price = pricing.find_price("claude-sonnet-5")
    assert price is not None
    assert price.prefix == "claude-sonnet-5"


def test_find_price_prefers_longest_matching_prefix():
    # "claude-opus-4-8..." must not match the shorter "claude-opus-4" entry.
    price = pricing.find_price("claude-opus-4-8-20260101")
    assert price.prefix == "claude-opus-4-8"
    assert price.input_per_mtok == 5


def test_find_price_unknown_model_returns_none():
    assert pricing.find_price("some-future-model-nobody-has-seen") is None


def test_find_price_none_input_returns_none():
    assert pricing.find_price(None) is None
    assert pricing.find_price("") is None


def test_estimate_cost_matches_worked_example_from_docs():
    # Anthropic's own worked example: Opus 5, 50,000 input + 15,000 output -> $0.625
    cost = pricing.estimate_cost_usd("claude-opus-5", {"input_tokens": 50_000, "output_tokens": 15_000})
    assert cost == pytest.approx(0.25 + 0.375, abs=1e-6)


def test_estimate_cost_matches_worked_example_with_cache_reads():
    # Same doc's second example: 10,000 uncached + 40,000 cache-read input, 15,000 output -> $0.445 (token-only, no session runtime)
    cost = pricing.estimate_cost_usd("claude-opus-5", {
        "input_tokens": 10_000, "output_tokens": 15_000, "cache_read_input_tokens": 40_000,
    })
    assert cost == pytest.approx(0.05 + 0.02 + 0.375, abs=1e-6)


def test_estimate_cost_includes_cache_write_tokens():
    cost = pricing.estimate_cost_usd("claude-sonnet-5", {
        "input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 1_000_000,
    })
    assert cost == pytest.approx(2.50, abs=1e-6)


@pytest.mark.parametrize("split, expected", [
    ({"ephemeral_5m_input_tokens": 1_000_000, "ephemeral_1h_input_tokens": 0}, 2.50),
    ({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1_000_000}, 4.00),
    ({"ephemeral_5m_input_tokens": 750_000, "ephemeral_1h_input_tokens": 250_000}, 2.875),
    ({"ephemeral_1h_input_tokens": 9_000_000}, 4.00),   # never more than the total written
    ({"ephemeral_1h_input_tokens": -5}, 2.50),
    ({"ephemeral_1h_input_tokens": "x"}, 2.50),
    ({}, 2.50),
    (None, 2.50),
])
def test_cache_writes_to_the_1_hour_cache_cost_the_1_hour_rate(split, expected):
    cost = pricing.estimate_cost_usd("claude-sonnet-5", {
        "input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 1_000_000,
        "cache_creation": split,
    })
    assert cost == pytest.approx(expected, abs=1e-6)


def test_estimate_cost_unknown_model_returns_none():
    assert pricing.estimate_cost_usd("totally-unknown-model", {"input_tokens": 100, "output_tokens": 100}) is None


def test_estimate_cost_no_usage_returns_none():
    assert pricing.estimate_cost_usd("claude-sonnet-5", None) is None
    assert pricing.estimate_cost_usd("claude-sonnet-5", {}) is None


# ---- catalogue-sourced pricing (ticket 007 stage 2) ----


@pytest.mark.parametrize("literal", pricing.MODEL_PRICES, ids=lambda p: p.prefix)
def test_every_previously_priced_model_still_resolves(literal, vendored_catalogue):
    """Migration safety: every id the literal table priced keeps resolving
    with the catalogue active — through the catalogue when it carries the
    family, through the literal fallback when it doesn't (retired families
    past their deprecation date are dropped by the catalogue parser but may
    still appear in a long-lived local usage history)."""
    for model_id in (literal.prefix, literal.prefix + "-20260101"):
        price = pricing.find_price(model_id, catalogue=vendored_catalogue)
        assert price is not None, model_id
        assert model_id.startswith(price.prefix)


def test_dated_id_resolves_via_the_catalogue_with_catalogue_rates(vendored_catalogue):
    price = pricing.find_price("claude-opus-4-5-20251101", catalogue=vendored_catalogue)
    assert price.prefix == "claude-opus-4-5"
    # The vendored snapshot's LiteLLM rates (per-token * 1e6), which for
    # this family agree with the literal table.
    assert price.input_per_mtok == pytest.approx(5)
    assert price.output_per_mtok == pytest.approx(25)
    assert price.cache_write_5m_per_mtok == pytest.approx(6.25)
    assert price.cache_write_1h_per_mtok == pytest.approx(10)
    assert price.cache_read_per_mtok == pytest.approx(0.50)


def test_catalogue_prefers_the_longest_prefix_too():
    cat = mc.parse({
        "claude-opus-4": {"litellm_provider": "anthropic", "mode": "chat",
                          "input_cost_per_token": 1.5e-05, "output_cost_per_token": 7.5e-05},
        "claude-opus-4-5": {"litellm_provider": "anthropic", "mode": "chat",
                            "input_cost_per_token": 5e-06, "output_cost_per_token": 2.5e-05},
        "gpt-5.6-terra": {"litellm_provider": "openai", "mode": "chat",
                          "input_cost_per_token": 2e-06, "output_cost_per_token": 1.2e-05},
    }, today=TODAY)
    price = pricing.find_price("claude-opus-4-5-20251101", catalogue=cat)
    assert price.prefix == "claude-opus-4-5"
    assert price.input_per_mtok == pytest.approx(5)
    # Missing cache rates derive from the input rate by Anthropic's uniform
    # multipliers — never a guessed flat number.
    assert price.cache_write_5m_per_mtok == pytest.approx(5 * 1.25)
    assert price.cache_write_1h_per_mtok == pytest.approx(5 * 2)
    assert price.cache_read_per_mtok == pytest.approx(5 * 0.10)


def test_no_catalogue_falls_back_to_the_literal_table():
    price = pricing.find_price("claude-opus-4-8-20260101", catalogue=None)
    assert price is not None
    assert price.prefix == "claude-opus-4-8"
    assert price.input_per_mtok == 5 and price.output_per_mtok == 25


def test_unknown_model_returns_none_with_and_without_a_catalogue(vendored_catalogue):
    assert pricing.find_price("some-future-model-nobody-has-seen", catalogue=vendored_catalogue) is None
    assert pricing.find_price("some-future-model-nobody-has-seen", catalogue=None) is None


# ---- a catalogue row that cannot be right ----


def _with_row(vendored_catalogue, model, **rates):
    """The shipped snapshot with one Claude row changed or added."""
    row = mc.ModelInfo(model, model, True, **{"input_cost": 3e-6, "output_cost": 15e-6, "rank": 0, **rates})
    others = tuple(m for m in vendored_catalogue.anthropic if m.id != model)
    return mc.Catalogue(anthropic=(row, *others), openai=vendored_catalogue.openai)


@pytest.mark.parametrize("rates", [
    {"input_cost": 0},
    {"output_cost": -15e-6},
    {"input_cost": 3.0},                  # USD per million where USD per token belongs
    {"output_cost": 15e-9},               # a thousand times too low
    {"cache_read_cost": 3e-6},            # a cache hit at ten times its price
    {"cache_write_cost": float("nan")},
    {"output_cost": float("inf")},
    {"input_cost": 10 ** 400},            # json reads it; no float holds it
])
def test_a_broken_catalogue_rate_leaves_the_shipped_price_in_place(vendored_catalogue, rates):
    cat = _with_row(vendored_catalogue, "claude-sonnet-4-6", **rates)
    shipped = pricing.find_price("claude-sonnet-4-6", catalogue=None)
    assert pricing.find_price("claude-sonnet-4-6", catalogue=cat) == shipped
    assert pricing.find_price("gpt-5.6-sol", catalogue=cat) == \
        pricing.find_price("gpt-5.6-sol", catalogue=vendored_catalogue)


def test_a_real_price_change_in_the_catalogue_is_followed(vendored_catalogue):
    cat = _with_row(vendored_catalogue, "claude-sonnet-4-6", input_cost=1e-6, output_cost=5e-6)
    assert pricing.find_price("claude-sonnet-4-6", catalogue=cat).input_per_mtok == pytest.approx(1)


@pytest.mark.parametrize("rates, priced", [
    ({}, True),
    ({"cache_read_cost": 0}, True),       # a provider may give cache hits away
    ({"input_cost": 0, "output_cost": 0}, False),
    ({"output_cost": 15.0}, False),
    ({"cache_read_cost": -1e-7}, False),
])
def test_a_model_without_a_shipped_price_only_has_plain_limits(vendored_catalogue, rates, priced):
    cat = _with_row(vendored_catalogue, "claude-example-1", **rates)
    assert (pricing.find_price("claude-example-1", catalogue=cat) is not None) == priced


# ---- OpenAI / Codex pricing ----
#
# Every Codex request was recorded uncosted because find_price scanned only
# catalogue.anthropic: the rates were in the catalogue all along, in the lineup
# nobody looked at. These are the regression.


def test_codex_models_resolve_through_the_catalogue(vendored_catalogue):
    price = pricing.find_price("gpt-5.6-sol", catalogue=vendored_catalogue)
    assert price is not None, "the OpenAI lineup must be scanned too"
    assert price.prefix == "gpt-5.6-sol"


def test_codex_models_resolve_without_a_catalogue():
    price = pricing.find_price("gpt-5.6-sol", catalogue=None)
    assert price is not None
    assert price.input_per_mtok == 4 and price.output_per_mtok == 20


def test_a_codex_request_is_costed_rather_than_dropped():
    # The shape openai_translate records: cached prefix split out of input,
    # and never any cache-write tokens.
    cost = pricing.estimate_cost_usd("gpt-5.6-sol", {
        "input_tokens": 5_000, "output_tokens": 900,
        "cache_read_input_tokens": 120_000, "cache_creation_input_tokens": 0,
    })
    assert cost is not None, "None here is what printed $0.00 in the UI"
    assert cost == pytest.approx(0.02 + 0.018 + 0.048, abs=1e-6)


def test_both_lineups_price_from_one_catalogue():
    cat = mc.parse({
        "claude-sonnet-5": {"litellm_provider": "anthropic", "mode": "chat",
                            "input_cost_per_token": 4e-06, "output_cost_per_token": 2e-05},
        "gpt-5.6-terra": {"litellm_provider": "openai", "mode": "chat",
                          "input_cost_per_token": 2e-06, "output_cost_per_token": 1.2e-05},
    }, today=TODAY)
    assert pricing.find_price("claude-sonnet-5", catalogue=cat).input_per_mtok == pytest.approx(4)
    assert pricing.find_price("gpt-5.6-terra", catalogue=cat).input_per_mtok == pytest.approx(2)


def test_an_unstated_openai_cache_write_is_not_given_anthropics_surcharge():
    # Anthropic's 1.25x/2x are Anthropic's. A model whose rate the source does
    # not state bills a write as ordinary input, and there is no 1-hour tier.
    cat = mc.parse({
        # parse() rejects a catalogue with an empty lineup, so both are present.
        "claude-sonnet-5": {"litellm_provider": "anthropic", "mode": "chat",
                            "input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05},
        "gpt-5.2": {"litellm_provider": "openai", "mode": "chat",
                    "input_cost_per_token": 1.75e-06, "output_cost_per_token": 1.4e-05},
    }, today=TODAY)
    price = pricing.find_price("gpt-5.2", catalogue=cat)
    assert price.cache_write_5m_per_mtok == pytest.approx(1.75)
    assert price.cache_write_1h_per_mtok == pytest.approx(1.75)
    # Cache reads do share Anthropic's 10% rule: it is OpenAI's own discount.
    assert price.cache_read_per_mtok == pytest.approx(0.175)


def test_a_stated_openai_cache_write_rate_is_used_as_stated():
    cat = mc.parse({
        "claude-sonnet-5": {"litellm_provider": "anthropic", "mode": "chat",
                            "input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05},
        "gpt-5.6-sol": {"litellm_provider": "openai", "mode": "chat",
                        "input_cost_per_token": 4e-06, "output_cost_per_token": 2e-05,
                        "cache_creation_input_token_cost": 5e-06,
                        "cache_read_input_token_cost": 4e-07},
    }, today=TODAY)
    price = pricing.find_price("gpt-5.6-sol", catalogue=cat)
    assert price.cache_write_5m_per_mtok == pytest.approx(5)
    assert price.cache_read_per_mtok == pytest.approx(0.40)


@pytest.mark.parametrize("literal", [p for p in pricing.MODEL_PRICES if p.prefix.startswith("gpt-")],
                         ids=lambda p: p.prefix)
def test_the_openai_literals_agree_with_the_catalogue(literal, vendored_catalogue):
    """A fallback run must not cost differently from a normal one. Where the
    shipped snapshot carries a model, its rates and the literal's must match.
    (Offline like every other test here — the vendored file, never a fetch.)"""
    live = pricing.find_price(literal.prefix, catalogue=vendored_catalogue)
    if live is None or live.prefix != literal.prefix:
        pytest.skip(f"{literal.prefix} is not in the current catalogue")
    for field in ("input_per_mtok", "output_per_mtok", "cache_write_5m_per_mtok",
                  "cache_write_1h_per_mtok", "cache_read_per_mtok"):
        assert getattr(live, field) == pytest.approx(getattr(literal, field)), field


def test_estimate_cost_uses_catalogue_rates_when_the_catalogue_is_live(monkeypatch):
    cat = mc.parse({
        "claude-sonnet-5": {"litellm_provider": "anthropic", "mode": "chat",
                            "input_cost_per_token": 4e-06, "output_cost_per_token": 2e-05},
        "gpt-5.6-terra": {"litellm_provider": "openai", "mode": "chat",
                          "input_cost_per_token": 2e-06, "output_cost_per_token": 1.2e-05},
    }, today=TODAY)
    monkeypatch.setattr(mc, "_current", cat)
    cost = pricing.estimate_cost_usd("claude-sonnet-5", {"input_tokens": 1_000_000})
    assert cost == pytest.approx(4.0)  # the catalogue's rate, not the literal 2


# --- Sonnet 5.5 / Haiku 5.5, and a Claude id newer than anything priced ---

def test_sonnet_5_5_out_matches_sonnet_5_and_has_its_own_cache_read_rate():
    price = pricing.find_price("claude-sonnet-5-5", catalogue=None)
    assert price.prefix == "claude-sonnet-5-5"
    assert price.cache_read_per_mtok == pytest.approx(0.10)  # 0.05x input, not Sonnet 5's 0.20


def test_haiku_5_5_pays_five_times_every_rate_over_100k_prompt_tokens(monkeypatch):
    monkeypatch.setattr(mc, "_current", None)
    short = pricing.estimate_cost_usd("claude-haiku-5-5", {"input_tokens": 100_000, "output_tokens": 1_000_000})
    assert short == pytest.approx(0.01 + 0.50)
    # Cache reads count toward the prompt length.
    long = pricing.estimate_cost_usd("claude-haiku-5-5", {"input_tokens": 1, "cache_read_input_tokens": 100_000,
                                                          "output_tokens": 1_000_000})
    assert long == pytest.approx(5 * (0.0000001 + 0.001 + 0.50))


@pytest.mark.parametrize("model", ["claude-fable-5-5", "claude-fable-5-5-20261107", "claude-fable-5-5[1m]"])
def test_an_unreleased_fable_prices_as_the_newest_known_fable(model):
    # Longest-prefix alone would land claude-fable-5-5 on claude-fable-5,
    # whose cache reads cost 5x Fable 5.2's.
    assert pricing.find_price(model, catalogue=None) == pricing.find_price("claude-fable-5-2", catalogue=None)
    vendored = mc.parse(json.loads(mc._VENDORED_FILE.read_text()), today=TODAY)
    assert pricing.find_price(model, catalogue=vendored) == pricing.find_price("claude-fable-5-2", catalogue=vendored)


@pytest.mark.parametrize("model", ["claude-fable-5-2", "claude-fable-5-2-20261101", "claude-fable-5-2[1m]",
                                   "claude-mythos-5-2"])
def test_fable_5_2_has_its_own_price(model):
    # $8 / $40, 5m write $10, 1h write $16, cache read $0.20 - not 5.1's rates.
    for cat in (None, mc.parse(json.loads(mc._VENDORED_FILE.read_text()), today=TODAY)):
        if cat is not None and model.startswith("claude-mythos"):
            continue
        p = pricing.find_price(model, catalogue=cat)
        assert (p.input_per_mtok, p.cache_write_5m_per_mtok, p.cache_write_1h_per_mtok,
                p.cache_read_per_mtok, p.output_per_mtok) == pytest.approx((8, 10, 16, 0.20, 40))
    assert pricing.find_price("claude-fable-5-1", catalogue=None).input_per_mtok == 10


def test_a_known_older_model_keeps_its_own_price():
    assert pricing.find_price("claude-fable-5", catalogue=None).cache_read_per_mtok == pytest.approx(1)
    assert pricing.find_price("claude-opus-4-1", catalogue=None).input_per_mtok == pytest.approx(15)


def test_a_literal_newer_than_the_catalogue_beats_the_catalogues_older_sibling():
    # A catalogue that predates Sonnet 5.5 must not price it as Sonnet 5.
    vendored = mc.parse(json.loads(mc._VENDORED_FILE.read_text()), today=TODAY)
    assert pricing.find_price("claude-sonnet-5-5", catalogue=vendored).prefix == "claude-sonnet-5-5"


def test_newest_in_family_ranks_a_two_digit_minor_above_single_digits():
    # As floats, 5-10 was 5.1 and lost to 5-9; as version tuples it wins.
    candidates = [("claude-fable-5-1", "p51"), ("claude-fable-5-5", "p55"), ("claude-fable-5-9", "p59")]
    assert pricing._newest_in_family("claude-fable-5-10", candidates) == "p59"
    assert pricing._newest_in_family("claude-fable-5-9", candidates) is None
    candidates.append(("claude-fable-5-10", "p510"))
    assert pricing._newest_in_family("claude-fable-5-11", candidates) == "p510"
    assert pricing._newest_in_family("claude-fable-5-9", candidates) is None


def test_version_of_orders_point_releases_numerically():
    v = mc._version_of
    assert v("claude-fable-5-10") > v("claude-fable-5-9") > v("claude-fable-5-5") > v("claude-fable-5-1") > v("claude-fable-5")
    assert v("gpt-5.6-terra") == (5, 6) and v("o3-mini") == (3, 0) and v("gpt-daybreak") == (0, 0)


def test_gpt_6x_default_targets_are_priced():
    from claude_unlimited.pricing import find_price
    for model, out in (("gpt-6.1-sol", 10), ("gpt-6.1-terra", 5), ("gpt-6-luna", 0.50)):
        price = find_price(model)
        assert price is not None and price.output_per_mtok == out


def _utc(*args):
    from datetime import datetime, timezone
    return datetime(*args, tzinfo=timezone.utc)


def test_gemini_38_flash_doubles_on_new_years_day():
    before = pricing.find_price("gemini-3.8-flash", at=_utc(2026, 12, 31, 23, 59))
    after = pricing.find_price("gemini-3.8-flash", at=_utc(2027, 1, 1))
    assert (before.input_per_mtok, before.cache_read_per_mtok, before.output_per_mtok) == (0.75, 0.075, 3.75)
    assert (after.input_per_mtok, after.cache_read_per_mtok, after.output_per_mtok) == (1.50, 0.15, 7.50)
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert pricing.estimate_cost_usd("gemini-3.8-flash", usage, at=_utc(2027, 1, 2)) == pytest.approx(9.0)


def test_gemini_4_cache_writes_are_billed_from_january_12():
    usage = {"input_tokens": 102_050, "output_tokens": 0, "cache_read_input_tokens": 0}
    before = pricing.estimate_cost_usd("gemini-4-carbon", usage, at=_utc(2027, 1, 11, 23))
    after = pricing.estimate_cost_usd("gemini-4-carbon", usage, at=_utc(2027, 1, 12))
    assert before == pytest.approx(102_050 * 4 / 1e6)
    assert after == pytest.approx((2_050 * 4 + 100_000 * 5) / 1e6)


@pytest.mark.parametrize("model,usage", [
    ("gemini-4-carbon", {"input_tokens": 4_000, "cache_read_input_tokens": 0}),          # too short to cache
    ("gemini-4-carbon", {"input_tokens": 2_450, "cache_read_input_tokens": 7_950}),      # small follow-up
    ("gemini-3.5-flash-lite", {"input_tokens": 100_000, "cache_read_input_tokens": 0}),  # not a Gemini 4
])
def test_no_gemini_cache_write_is_charged_where_none_happens(model, usage):
    assert (pricing.estimate_cost_usd(model, usage, at=_utc(2027, 2, 1))
            == pricing.estimate_cost_usd(model, usage, at=_utc(2027, 1, 5)))
