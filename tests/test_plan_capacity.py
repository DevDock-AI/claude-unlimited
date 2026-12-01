"""plan_capacity.capacity: the one table of relative plan sizes. Pure lookups."""

import pytest

from claude_unlimited.plan_capacity import capacity


@pytest.mark.parametrize("kind,plan,expected", [
    ("oauth", "pro", 1), ("oauth", "max", 5), ("oauth", "ultra", 20),
    ("oauth", "team", 1.5), ("oauth", "team_premium", 6),
    (None, "pro", 1),                       # kind None reads as oauth
    ("codex", "free", 0.25), ("codex", "go", 0.5), ("codex", "plus", 1),
    ("codex", "prolite", 5), ("codex", "pro", 10),
    ("codex", "team", 1.5), ("codex", "business", 1.5),
    ("grok", "SuperGrok Lite", 2), ("grok", "SuperGrok", 5),
    ("grok", "SuperGrok Plus", 15), ("grok", "SuperGrok Heavy", 50),
    ("grok", "X Premium Plus", 1), ("grok", "Ultra", 50), ("grok", "Plus", 1),
])
def test_listed_plans(kind, plan, expected):
    assert capacity(kind, plan) == expected


@pytest.mark.parametrize("plan", ["Max", "MAX", " max ", "max_5x", "Max-5x", "max 5x"])
def test_case_spacing_hyphens_and_underscores_do_not_matter(plan):
    assert capacity("oauth", plan) == 5


@pytest.mark.parametrize("plan,expected", [("max_20x", 20), ("Max 20x", 20), ("pro-annual", 1),
                                            ("plus_monthly", 1)])
def test_a_suffix_is_tolerated_and_the_longest_listed_key_wins(plan, expected):
    kind = "codex" if plan.startswith("plus") else "oauth"
    assert capacity(kind, plan) == expected


def test_the_longer_tier_is_never_mistaken_for_its_prefix():
    assert capacity("codex", "prolite") != capacity("codex", "pro")
    assert capacity("grok", "supergrok_heavy") == 50
    assert capacity("grok", "supergrok") == 5


@pytest.mark.parametrize("kind,plan", [
    ("oauth", None), ("oauth", ""), ("oauth", "enterprise"),
    ("codex", "enterprise"), ("codex", "edu"), ("codex", "mystery-tier"),
    ("grok", "mystery"), ("api", "pro"), ("somethingnew", "pro"),
    ("oauth", 5),
])
def test_unknown_is_none_never_a_guess(kind, plan):
    assert capacity(kind, plan) is None
