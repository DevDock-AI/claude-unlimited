"""Approximate cost calculation, sourced from the model catalogue with the
literal table below as fallback (docs/tickets/007, stage 2).

Rates come first from model_catalogue.current(), which is itself a chain
(live LiteLLM fetch -> disk cache -> vendored snapshot); a model the
catalogue doesn't carry — retired families past their deprecation date, a
row whose rates cannot be right, or any run where the catalogue never
loaded — falls back to the MODEL_PRICES
literals, which stay in the file exactly for that (a long-lived local
history may still reference claude-3-opus). PRICING_SOURCE and
PRICING_FETCHED record where the literal table came from and when. Prices
change and estimates are estimates; Anthropic's own billing is the only
authoritative record of what was charged.

Matched by model-id PREFIX rather than exact equality, because a real model
id carries a dated snapshot suffix (e.g. "claude-haiku-4-5-20251001")
neither source enumerates: catalogue ids are undated base ids (LiteLLM's
provider namespaces already stripped by model_catalogue), so
"claude-opus-4-5-20251101" resolves "claude-opus-4-5". The longest matching
prefix wins, so a more specific entry ("claude-opus-4-8") beats a shorter
one that would also match ("claude-opus-4").
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import re
from typing import Optional

from . import model_catalogue

PRICING_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICING_FETCHED = "2026-10-31"
OPENAI_PRICING_SOURCE = "https://platform.openai.com/docs/pricing"
OPENAI_PRICING_FETCHED = "2026-09-17"
GEMINI_PRICING_SOURCE = "https://ai.google.dev/gemini-api/docs/pricing"
GEMINI_PRICING_FETCHED = "2026-12-22"

# Anthropic prices prompt-cache traffic as fixed multiples of the base input
# rate (uniform across every model family in the table below). Used only
# when LiteLLM states a model's input/output rates but omits a cache rate.
CACHE_WRITE_5M_INPUT_MULTIPLIER = 1.25
CACHE_WRITE_1H_INPUT_MULTIPLIER = 2.0
CACHE_READ_INPUT_MULTIPLIER = 0.10
ANTHROPIC_CACHE_WRITE_MULTIPLIERS = (CACHE_WRITE_5M_INPUT_MULTIPLIER,
                                     CACHE_WRITE_1H_INPUT_MULTIPLIER)

# OpenAI has no uniform cache-write rule to derive one from, and no 1-hour
# tier at all. Where it charges a write premium the catalogue states the rate
# outright (the gpt-5.6 family and gpt-6-astra: 1.25x input); where it states
# nothing, a cached prefix simply bills as ordinary input on the first call,
# which is 1.0x — not Anthropic's 1.25/2.0, which would invent a surcharge
# OpenAI does not levy on those models. So this pair is only ever the
# unstated-rate fallback. (Moot for Codex traffic today, which reports
# cache_creation_input_tokens=0 in openai_translate, but the rate has to be
# right for any path that does report cache writes.)
#
# The cache-READ multiplier needs no such split: OpenAI's cached-input rate is
# 10% of input across the gpt-5 family, the same CACHE_READ_INPUT_MULTIPLIER
# Anthropic uses.
OPENAI_CACHE_WRITE_MULTIPLIERS = (1.0, 1.0)

# Gemini 4 caching is implicit. Writes bill as ordinary input until 2027-01-12
# and at 1.25x input from then on; reads stay at 0.05x. Google's usage reply
# has no field for tokens written, so estimate_cost_usd works them out from the
# documented rules (https://ai.google.dev/gemini-api/docs/caching): a prompt
# under 4,096 tokens is not cached, and every request recomputes its last 2,050
# tokens at the plain input rate, writing the rest only when there are at least
# that many new ones.
GEMINI_CACHE_WRITE_MULTIPLIER = 1.25
GEMINI_CACHE_WRITES_BILLED_FROM = datetime(2027, 1, 12, tzinfo=timezone.utc)
_GEMINI_CACHE_MIN_PROMPT_TOKENS = 4096
_GEMINI_CACHE_TAIL_TOKENS = 2050


@dataclass(frozen=True)
class ModelPrice:
    prefix: str
    input_per_mtok: float
    cache_write_5m_per_mtok: float
    cache_write_1h_per_mtok: float
    cache_read_per_mtok: float
    output_per_mtok: float


# Standard (non-batch) Claude API pricing, per model family. Retired models
# are included since a long-lived local history may still reference them.
MODEL_PRICES: tuple[ModelPrice, ...] = (
    # Fable / Mythos 5.2: cheaper than 5.1 ($8/$40, cache reads $0.20 =
    # 0.025x); must out-match the 5 prefix like 5.1.
    ModelPrice("claude-fable-5-2", 8, 10, 16, 0.20, 40),
    ModelPrice("claude-mythos-5-2", 8, 10, 16, 0.20, 40),
    # 5.1 point releases have their own cache-read rate (0.025x input) and
    # must out-match the 5 prefix, or every cache hit is billed at 4x.
    ModelPrice("claude-fable-5-1", 10, 12.50, 20, 0.25, 50),
    ModelPrice("claude-mythos-5-1", 10, 12.50, 20, 0.25, 50),
    ModelPrice("claude-fable-5", 10, 12.50, 20, 1, 50),
    ModelPrice("claude-mythos-5", 10, 12.50, 20, 1, 50),
    # Opus 5.5 is cheaper than Opus 5 and its cache hits are 0.05x input. It
    # must out-match the "claude-opus-5" prefix, which it otherwise extends.
    ModelPrice("claude-opus-5-5", 4, 5, 8, 0.20, 20),
    ModelPrice("claude-opus-5", 5, 6.25, 10, 0.50, 25),
    ModelPrice("claude-opus-4-8", 5, 6.25, 10, 0.50, 25),
    ModelPrice("claude-opus-4-7", 5, 6.25, 10, 0.50, 25),
    ModelPrice("claude-opus-4-6", 5, 6.25, 10, 0.50, 25),
    ModelPrice("claude-opus-4-5", 5, 6.25, 10, 0.50, 25),
    ModelPrice("claude-opus-4-1", 15, 18.75, 30, 1.50, 75),
    ModelPrice("claude-opus-4", 15, 18.75, 30, 1.50, 75),
    # Sonnet 5.5's cache hits are 0.05x input, like Opus 5.5; must out-match
    # the "claude-sonnet-5" prefix.
    ModelPrice("claude-sonnet-5-5", 2, 2.50, 4, 0.10, 10),
    ModelPrice("claude-sonnet-5", 2, 2.50, 4, 0.20, 10),
    ModelPrice("claude-sonnet-4-6", 3, 3.75, 6, 0.30, 15),
    ModelPrice("claude-sonnet-4-5", 3, 3.75, 6, 0.30, 15),
    ModelPrice("claude-sonnet-4", 3, 3.75, 6, 0.30, 15),
    # Haiku 5.5's rates for a prompt up to 100K tokens; a longer prompt pays
    # LONG_PROMPT_TIERS' multiple of every rate (see estimate_cost_usd).
    ModelPrice("claude-haiku-5-5", 0.10, 0.125, 0.20, 0.01, 0.50),
    ModelPrice("claude-haiku-4-5", 1, 1.25, 2, 0.10, 5),
    ModelPrice("claude-haiku-3-5", 0.80, 1, 1.60, 0.08, 4),
    ModelPrice("claude-3-5-haiku", 0.80, 1, 1.60, 0.08, 4),  # older dot-release id style
    ModelPrice("claude-3-5-sonnet", 3, 3.75, 6, 0.30, 15),
    ModelPrice("claude-3-opus", 15, 18.75, 30, 1.50, 75),

    # OpenAI, for Codex profiles. Same role as the Claude literals above:
    # only reached when the catalogue never loaded at all, since LiteLLM
    # carries every one of these — and kept in step with it, so a fallback run
    # does not quietly cost differently from a normal one. The gpt-5.6 family
    # and gpt-6-astra state a 1.25x cache-write rate; the rest state none, so a
    # write bills as ordinary input. Cache-read is OpenAI's cached-input rate,
    # 10% of input; the `-pro` models do not support prompt caching at all, so
    # theirs is that same derived 10% rather than a published figure.
    # gpt-6.1-sol/-terra and gpt-6-luna: OpenAI's published standard rates
    # (2026-10/11), no cache-write rate stated. Their >272K-input surcharge
    # is not modelled; Codex budgets the 6.1 pair at 272K (gpt_windows).
    ModelPrice("gpt-6.1-sol", 2, 2, 2, 0.10, 10),
    ModelPrice("gpt-6.1-terra", 1, 1, 1, 0.05, 5),
    ModelPrice("gpt-6-luna", 0.10, 0.10, 0.10, 0.01, 0.50),
    ModelPrice("gpt-6-astra", 10, 12.50, 10, 1, 50),

    # Google AI Studio (Gemini API) paid-tier standard rates, per 1M tokens,
    # read 2026-12-22 from GEMINI_PRICING_SOURCE. Cache-read is the page's
    # "Context caching price"; implicit caching only, so both write columns
    # carry the input rate. Announced changes are in PRICE_CHANGES and
    # GEMINI_CACHE_WRITES_BILLED_FROM, which take over on their dates.
    ModelPrice("gemini-4-carbon", 4.00, 4.00, 4.00, 0.20, 20.00),
    ModelPrice("gemini-4-neon", 3.00, 3.00, 3.00, 0.15, 15.00),
    ModelPrice("gemini-4-hydrogen", 1.50, 1.50, 1.50, 0.075, 7.50),
    ModelPrice("gemini-3.8-flash", 0.75, 0.75, 0.75, 0.075, 3.75),
    ModelPrice("gemini-3.5-flash-lite", 0.30, 0.30, 0.30, 0.03, 2.50),
    ModelPrice("gpt-5.6-cyber", 12.50, 15.625, 12.50, 1.25, 75),
    ModelPrice("gpt-5.6-sol", 4, 5, 4, 0.40, 20),
    ModelPrice("gpt-5.6-terra", 2, 2.50, 2, 0.20, 12),
    ModelPrice("gpt-5.6-luna", 0.20, 0.25, 0.20, 0.02, 1.20),
    ModelPrice("gpt-5.6", 4, 5, 4, 0.40, 20),
    ModelPrice("gpt-5.5-pro", 30, 30, 30, 3, 180),
    ModelPrice("gpt-5.5-cyber", 12.50, 12.50, 12.50, 1.25, 75),
    ModelPrice("gpt-5.5", 5, 5, 5, 0.50, 30),
    ModelPrice("gpt-5.4-pro", 30, 30, 30, 3, 180),
    ModelPrice("gpt-5.4-mini", 0.75, 0.75, 0.75, 0.075, 4.50),
    ModelPrice("gpt-5.4-nano", 0.20, 0.20, 0.20, 0.02, 1.25),
    ModelPrice("gpt-5.4", 2.50, 2.50, 2.50, 0.25, 15),
    ModelPrice("gpt-5.3-codex", 1.75, 1.75, 1.75, 0.175, 14),
    ModelPrice("gpt-5.2-pro", 21, 21, 21, 2.10, 168),
    ModelPrice("gpt-5.2", 1.75, 1.75, 1.75, 0.175, 14),
    ModelPrice("gpt-5.1", 1.25, 1.25, 1.25, 0.125, 10),
    ModelPrice("gpt-5-pro", 15, 15, 15, 1.50, 120),
    ModelPrice("gpt-5-mini", 0.25, 0.25, 0.25, 0.025, 2),
    ModelPrice("gpt-5-nano", 0.05, 0.05, 0.05, 0.005, 0.40),
    ModelPrice("gpt-5", 1.25, 1.25, 1.25, 0.125, 10),
)


# The catalogue is a file many people edit, and a slip in it (a price per
# million tokens where one per token belongs, a zero, a minus sign) would go
# straight into every cost estimate. For a model listed above, a catalogue row
# is used while each rate is within a factor of 5 of the one here: room for a
# real price change, none for a slip of units. Any other model only has to
# stay inside the limits below, in USD per million tokens.
CATALOGUE_PRICE_BAND = 5
CATALOGUE_RATE_LIMITS = (0.01, 2_000)
_LISTED = {p.prefix: p for p in MODEL_PRICES}


# Announced changes to a MODEL_PRICES row: (effective from, the row then),
# oldest first. Google states dates without a timezone; UTC is used.
PRICE_CHANGES: tuple[tuple[datetime, ModelPrice], ...] = (
    (datetime(2027, 1, 1, tzinfo=timezone.utc),
     ModelPrice("gemini-3.8-flash", 1.50, 1.50, 1.50, 0.15, 7.50)),
)


def _in_force(price: ModelPrice, at: datetime) -> ModelPrice:
    """The literal row's rates on `at`."""
    for since, changed in PRICE_CHANGES:
        if changed.prefix == price.prefix and at >= since:
            price = changed
    if price.prefix.startswith("gemini-4-") and at >= GEMINI_CACHE_WRITES_BILLED_FROM:
        write = price.input_per_mtok * GEMINI_CACHE_WRITE_MULTIPLIER
        price = replace(price, cache_write_5m_per_mtok=write, cache_write_1h_per_mtok=write)
    return price


def _is_plausible(price: ModelPrice) -> bool:
    """Whether a catalogue row's rates can be right. NaN fails every
    comparison, so it is refused like any other bad number."""
    def rates(p: ModelPrice) -> tuple:
        return (p.input_per_mtok, p.output_per_mtok, p.cache_write_5m_per_mtok,
                p.cache_write_1h_per_mtok, p.cache_read_per_mtok)

    listed = _LISTED.get(price.prefix)
    if listed is not None:
        return all(known / CATALOGUE_PRICE_BAND <= rate <= known * CATALOGUE_PRICE_BAND
                   for rate, known in zip(rates(price), rates(listed)))
    low, high = CATALOGUE_RATE_LIMITS
    return (min(price.input_per_mtok, price.output_per_mtok) >= low
            and all(0 <= rate <= high for rate in rates(price)))


def _price_from_model_info(info, cache_write_multipliers=None) -> Optional[ModelPrice]:
    """A ModelPrice from a catalogue ModelInfo, or None when LiteLLM didn't
    state both base rates, or stated one that cannot be right (see
    _is_plausible) — never a guessed price. Cache rates use
    LiteLLM's own fields when present and a multiple of the input rate
    otherwise; `cache_write_multipliers` is the (5m, 1h) pair to use, which
    differs by vendor — see ANTHROPIC_CACHE_WRITE_MULTIPLIERS and
    OPENAI_CACHE_WRITE_MULTIPLIERS."""
    if not isinstance(info.input_cost, (int, float)) or not isinstance(info.output_cost, (int, float)):
        return None
    write_5m, write_1h = cache_write_multipliers or ANTHROPIC_CACHE_WRITE_MULTIPLIERS
    input_per_mtok = info.input_cost * 1_000_000
    output_per_mtok = info.output_cost * 1_000_000

    def per_mtok(stated: Optional[float], multiplier: float) -> float:
        if isinstance(stated, (int, float)):
            return stated * 1_000_000
        return input_per_mtok * multiplier

    try:
        price = ModelPrice(
            prefix=model_catalogue.base_id(info.id).lower(),
            input_per_mtok=input_per_mtok,
            cache_write_5m_per_mtok=per_mtok(info.cache_write_cost, write_5m),
            cache_write_1h_per_mtok=per_mtok(info.cache_write_1h_cost, write_1h),
            cache_read_per_mtok=per_mtok(info.cache_read_cost, CACHE_READ_INPUT_MULTIPLIER),
            output_per_mtok=output_per_mtok,
        )
    except OverflowError:  # an integer no float can hold
        return None
    return price if _is_plausible(price) else None


# Models priced by prompt length: prefix -> (threshold, multiplier). A
# request whose prompt (input + cache writes + cache reads) is OVER the
# threshold pays every rate times the multiplier. Haiku 5.5 is exactly 5x on
# all five rates above 100K tokens (Anthropic's pricing page). The catalogue
# has no field for this, so it applies whichever source supplied the rates.
LONG_PROMPT_TIERS: dict[str, tuple[int, float]] = {
    "claude-haiku-5-5": (100_000, 5.0),
}

_FAMILY = re.compile(r"^(claude-[a-z]+)-\d")


def _newest_in_family(normalized: str, candidates) -> Optional[ModelPrice]:
    """For a Claude id NEWER than every known member of its family (an
    unreleased `claude-fable-5-5` while 5.1 is the newest priced Fable), the
    newest known member's price. Plain longest-prefix would land it on an
    older sibling instead (`claude-fable-5` — 4x the cache-read rate of 5.1).
    None when the id is not newer than everything known, so a known or older
    id keeps its exact longest-prefix match. `candidates` is (prefix, price)."""
    match = _FAMILY.match(normalized)
    if not match:
        return None
    family = match.group(1) + "-"
    version = model_catalogue._version_of(normalized)
    members = [(model_catalogue._version_of(prefix), price) for prefix, price in candidates
               if prefix.startswith(family) and _FAMILY.match(prefix)]
    if not members:
        return None
    newest_version, newest = max(members, key=lambda m: m[0])
    return newest if version > newest_version else None


_USE_CURRENT_CATALOGUE = object()  # sentinel: default to model_catalogue.current()


def find_price(model: Optional[str], catalogue=_USE_CURRENT_CATALOGUE,
               at: Optional[datetime] = None) -> Optional[ModelPrice]:
    """Longest-prefix match, catalogue first, MODEL_PRICES literals when
    the catalogue is unavailable or has no usable price for the model.
    `catalogue` exists for tests: pass a Catalogue to inject one, or None
    to force the literal fallback. `at` is when the request ran (default
    now), for a model whose announced price change has a date."""
    if not model:
        return None
    if catalogue is _USE_CURRENT_CATALOGUE:
        catalogue = model_catalogue.current()
    normalized = model.lower()

    # Catalogue members first: on a version tie max() keeps the first, so the
    # catalogue's rate wins over the literal for the same model.
    family_candidates = [] if catalogue is None else [
        (model_catalogue.base_id(info.id).lower(), price)
        for info in catalogue.anthropic
        if (price := _price_from_model_info(info)) is not None]
    family_candidates += [(p.prefix, p) for p in MODEL_PRICES]
    newest = _newest_in_family(normalized, family_candidates)
    if newest is not None:
        return newest

    if catalogue is not None:
        best_info = None
        best_len = -1
        # Both lineups, not just Anthropic's. Scanning only `catalogue.anthropic`
        # is why every Codex request was recorded uncosted: `gpt-5.6-sol` is in
        # the catalogue with rates, and this loop never looked at it. The two
        # lineups cannot collide on a prefix (`claude-` vs `gpt-`/`o`), so the
        # longest match still decides.
        for lineup, multipliers in ((catalogue.anthropic, ANTHROPIC_CACHE_WRITE_MULTIPLIERS),
                                    (catalogue.openai, OPENAI_CACHE_WRITE_MULTIPLIERS)):
            for info in lineup:
                prefix = model_catalogue.base_id(info.id).lower()
                if normalized.startswith(prefix) and len(prefix) > best_len:
                    price = _price_from_model_info(info, multipliers)
                    if price is not None:
                        best_info, best_len = price, len(prefix)
    best: Optional[ModelPrice] = None
    for price in MODEL_PRICES:
        if normalized.startswith(price.prefix) and (best is None or len(price.prefix) > len(best.prefix)):
            best = price

    if catalogue is not None and best_info is not None:
        # The catalogue wins a tie, but a literal that matches MORE of the id
        # is a model the catalogue doesn't carry yet (Sonnet 5.5 beside a
        # catalogue that only knows Sonnet 5) — its sibling's rate is wrong.
        if best is None or best_len >= len(best.prefix):
            return best_info
    return None if best is None else _in_force(best, at or datetime.now(timezone.utc))


def _one_hour_writes(usage: dict, cache_write_tokens: int) -> int:
    """How many of the cache-write tokens went to the 1-hour cache, from the
    split Anthropic reports in `usage.cache_creation`. 0 when there is none."""
    split = usage.get("cache_creation")
    one_hour = split.get("ephemeral_1h_input_tokens") if isinstance(split, dict) else None
    return min(one_hour, cache_write_tokens) if isinstance(one_hour, int) and one_hour > 0 else 0


def estimate_cost_usd(model: Optional[str], usage: Optional[dict],
                      at: Optional[datetime] = None) -> Optional[float]:
    """Returns None when the model isn't recognized, rather than silently
    guessing $0 or some default rate. `usage` is the raw Anthropic usage
    dict: input_tokens, output_tokens, cache_creation_input_tokens,
    cache_read_input_tokens.

    Cache-write tokens are costed at the 5-minute rate, except those that
    `cache_creation` reports as written to the 1-hour cache."""
    if not usage:
        return None
    at = at or datetime.now(timezone.utc)
    price = find_price(model, at=at)
    if price is None:
        return None

    input_tokens = usage.get("input_tokens") or 0
    output_tokens = usage.get("output_tokens") or 0
    cache_write_tokens = usage.get("cache_creation_input_tokens") or 0
    cache_read_tokens = usage.get("cache_read_input_tokens") or 0
    one_hour_tokens = _one_hour_writes(usage, cache_write_tokens)

    multiplier = 1.0
    normalized = (model or "").lower()
    if (normalized.startswith("gemini-4-") and at >= GEMINI_CACHE_WRITES_BILLED_FROM and not cache_write_tokens
            and input_tokens + cache_read_tokens >= _GEMINI_CACHE_MIN_PROMPT_TOKENS
            and input_tokens >= 2 * _GEMINI_CACHE_TAIL_TOKENS):
        cache_write_tokens = input_tokens - _GEMINI_CACHE_TAIL_TOKENS
        input_tokens = _GEMINI_CACHE_TAIL_TOKENS
    for prefix, (threshold, tier_multiplier) in LONG_PROMPT_TIERS.items():
        if normalized.startswith(prefix) and input_tokens + cache_write_tokens + cache_read_tokens > threshold:
            multiplier = tier_multiplier

    cost = multiplier * (
        input_tokens / 1_000_000 * price.input_per_mtok
        + output_tokens / 1_000_000 * price.output_per_mtok
        + (cache_write_tokens - one_hour_tokens) / 1_000_000 * price.cache_write_5m_per_mtok
        + one_hour_tokens / 1_000_000 * price.cache_write_1h_per_mtok
        + cache_read_tokens / 1_000_000 * price.cache_read_per_mtok
    )
    return round(cost, 6)
