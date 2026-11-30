"""How large each subscription plan is, relative to the others.

Distribute mode (router._branch_weights) weights accounts by how urgently their
unused week needs spending, but a percentage is plan-blind: 50% of a Claude Pro
week and 50% of a Max week are very different amounts of work. This table is
the one place plan size lives. Pure: no I/O, no clock.

Unit: "one Claude Pro" = 1.0. Only the RATIOS matter, since the router divides
by the median of the accounts being distributed over.

These are documented APPROXIMATIONS from public plan descriptions, not
measured quotas. Providers rename and resize plans: adjust the numbers here
(and nowhere else) when they do.

  * Claude: Max 5x is 5; "ultra" is how anthropic_oauth.plan_from_account
    records the 20x tier, so it is 20. A Team standard seat is
    a bit above Pro (1.5) and a Team premium seat above Max 5x (6): approximations,
    since Anthropic publishes no seat quota. Enterprise is left out (counts as the smallest tier).
  * ChatGPT/Codex: "pro" is 10, the midpoint of the 5x and 20x Pro tiers.
    "prolite" is the 5x tier. Enterprise and edu are left out.
  * Grok: anchored to the $8 Plus tier = 1, from xAI's published multiples
    (Lite 2x, SuperGrok 5x). The $100 tier (15) and Heavy/Ultra (50) are
    third-party estimates. Grok has one shared weekly pool and no 5h window.

A plan not listed has no entry; the router counts it as the smallest paid tier
(1.0), not as neutral (see router._capacity_factors).
"""

from __future__ import annotations

import re
from typing import Optional

# kind -> {plan key: capacity}. A plan string is lowercased and stripped to
# letters and digits before the lookup, so each key is written that way.
_CAPACITY: dict[str, dict[str, float]] = {
    "oauth": {"pro": 1, "max": 5, "max5x": 5, "max20x": 20, "ultra": 20,
              "team": 1.5, "teampremium": 6},
    "codex": {"free": 0.25, "go": 0.5, "plus": 1, "prolite": 5, "pro": 10,
              "team": 1.5, "business": 1.5},
    "grok": {"plus": 1, "premiumplus": 1, "xpremiumplus": 1,
             "lite": 2, "supergroklite": 2,
             "supergrok": 5, "supergrokplus": 15,
             "heavy": 50, "supergrokheavy": 50, "ultra": 50},
}


def capacity(kind: Optional[str], plan: Optional[str]) -> Optional[float]:
    """The plan's size in "one Claude Pro" units, or None when it is not known:
    no plan, an unlisted plan, or a kind with no plans (an API key). The router
    reads an unknown subscription plan as the smallest tier (1.0).

    kind None reads as oauth, as it does on ProfileRuntime. A plan matches its
    longest listed key it starts with, so "Max 20x", "max_20x" and "pro-annual"
    all resolve, and "SuperGrok Heavy" is not mistaken for "SuperGrok"."""
    table = _CAPACITY.get(kind or "oauth")
    if not table or not isinstance(plan, str):
        return None
    key = re.sub(r"[^a-z0-9]", "", plan.lower())
    match = max((k for k in table if key.startswith(k)), key=len, default=None)
    return None if match is None else float(table[match])
