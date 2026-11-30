"""Distribute mode weighs an account by plan size as well as by how urgently
its week needs spending (router._capacity_factors).

Pure router tests: no Gateway, no I/O. The size is relative to the accounts
being distributed over, so a pool of one plan size behaves exactly as it did
before plan capacity existed.
"""

import math
import random
import statistics
from datetime import datetime, timedelta, timezone

import pytest

from claude_unlimited import plan_capacity, router
from claude_unlimited.router import (
    PoolSnapshot,
    ProfileRuntime,
    ProfileState,
    _branch_weights,
    branch_shares,
    choose_for_new_branch,
)

NOW = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)


def rt(pid, *, kind="oauth", plan=None, **kw):
    kw.setdefault("priority", 1)
    return ProfileRuntime(profile_id=pid, switch_threshold=98.0, automatic=True,
                          kind=kind, plan=plan, **kw)


def weekly(pid, percent_7d=50.0, hours=48.0, **kw):
    return rt(pid, last_usage_percent_7d=percent_7d, resets_at_7d=NOW + timedelta(hours=hours), **kw)


def pool(*profiles):
    return PoolSnapshot(profiles=list(profiles))


def place(snapshot, n):
    counts: dict = {}
    for _ in range(n):
        pid = choose_for_new_branch(snapshot, NOW, branch_counts=dict(counts)).profile_id
        counts[pid] = counts.get(pid, 0) + 1
    return counts


def old_branch_weights(candidates, now):
    """_branch_weights exactly as it was before plan capacity existed."""
    rates = {p.profile_id: router._weekly_spend_rate(p, now) for p in candidates}
    known = [r for r in rates.values() if r is not None]
    cap = (max(router._MIN_BRANCH_WEIGHT, statistics.median_low(known)) * router._MAX_WEIGHT_VS_MEDIAN
           if known else None)
    weights = {}
    for p in candidates:
        rate = rates[p.profile_id]
        base = router._MIN_BRANCH_WEIGHT if rate is None else max(router._MIN_BRANCH_WEIGHT, rate)
        if cap is not None:
            base = min(base, cap)
        weights[p.profile_id] = base * router._five_hour_room(p, now)
    rated = [weights[pid] for pid, r in rates.items() if r is not None]
    if rated:
        no_weekly_cap = min(router._MIN_BRANCH_WEIGHT, min(rated))
        for pid, r in rates.items():
            if r is None:
                weights[pid] = min(weights[pid], no_weekly_cap)
    return weights


# ---- a pool of one plan size is unchanged ----------------------------------

def random_candidates(rng, kinds, plan_for):
    out = []
    for i in range(rng.randint(1, 7)):
        kind = rng.choice(kinds)
        kw = {}
        if kind != "api" and rng.random() < 0.7:
            kw.update(last_usage_percent_7d=rng.uniform(0, 100),
                      resets_at_7d=NOW + timedelta(hours=rng.uniform(1, 170)))
        if kind != "api" and rng.random() < 0.7:
            kw.update(last_usage_percent=rng.uniform(0, 100),
                      resets_at=NOW + timedelta(hours=rng.uniform(0.1, 5)),
                      window_label=rng.choice([None, "5h", "daily", "weekly"]))
        out.append(ProfileRuntime(profile_id=f"a{i}", priority=1, switch_threshold=rng.choice([90.0, 98.0]),
                                  automatic=True, kind=kind, plan=plan_for(kind), **kw))
    return out


SAME_SIZE_POOLS = {
    "no plans known": (["oauth", "codex", "api"], lambda kind: None),
    "pro and plus are both one unit": (["oauth", "codex", "api"],
                                        lambda kind: {"oauth": "pro", "codex": "plus"}.get(kind)),
    "all max": (["oauth", "api"], lambda kind: "max" if kind == "oauth" else None),
}


@pytest.mark.parametrize("name", SAME_SIZE_POOLS)
def test_a_pool_of_one_plan_size_weighs_exactly_as_before(name):
    kinds, plan_for = SAME_SIZE_POOLS[name]
    rng = random.Random(20260912)
    for _ in range(300):
        candidates = random_candidates(rng, kinds, plan_for)
        assert _branch_weights(candidates, NOW) == old_branch_weights(candidates, NOW)


def test_the_cap_among_same_tier_accounts_is_unchanged():
    # imminent's urgency is far over the pool, so it is capped at 3x the median
    # rate, with every account on the same plan exactly as if no plan were known.
    maxes = [weekly("imminent", 50.0, 1, plan="max"), weekly("b", 40.0, 140, plan="max"),
             weekly("c", 40.0, 140, plan="max")]
    weights = _branch_weights(maxes, NOW)
    assert weights["imminent"] / weights["b"] == pytest.approx(router._MAX_WEIGHT_VS_MEDIAN)
    plain = [weekly("imminent", 50.0, 1), weekly("b", 40.0, 140), weekly("c", 40.0, 140)]
    assert weights == _branch_weights(plain, NOW)


# ---- a bigger plan takes proportionally more --------------------------------

def test_max_takes_the_capacity_ratio_over_pro_at_the_same_percent():
    weights = _branch_weights([weekly("max", plan="max"), weekly("pro", plan="pro")], NOW)
    ratio = plan_capacity.capacity("oauth", "max") / plan_capacity.capacity("oauth", "pro")
    assert weights["max"] / weights["pro"] == pytest.approx(ratio)


def test_the_ratio_holds_even_when_the_urgency_cap_bites():
    # Both accounts are far over the other pool members' median, so the cap
    # bites them equally; the plan factor still separates them by capacity.
    candidates = [weekly("max", 50.0, 1, plan="max"), weekly("pro", 50.0, 1, plan="pro"),
                  weekly("calm1", 40.0, 140), weekly("calm2", 40.0, 140)]
    weights = _branch_weights(candidates, NOW)
    assert weights["max"] / weights["pro"] == pytest.approx(5.0)


def test_pros_share_shrinks_as_maxes_join_and_returns_to_equal_when_only_pros_remain():
    def pro_share(*others):
        return branch_shares(pool(weekly("pro", plan="pro"), *others), NOW)["pro"]

    alone_with_a_pro = pro_share(weekly("pro2", plan="pro"))
    with_one_max = pro_share(weekly("max1", plan="max"))
    with_two_maxes = pro_share(weekly("max1", plan="max"), weekly("max2", plan="max"))
    assert alone_with_a_pro == pytest.approx(0.5)
    assert alone_with_a_pro > with_one_max > with_two_maxes
    # The max drops out (exhausted, say): shares re-normalise over who is left.
    after = branch_shares(pool(weekly("pro", plan="pro"), weekly("pro2", plan="pro"),
                                rt("max1", plan="max", state=ProfileState.EXHAUSTED)), NOW)
    assert set(after) == {"pro", "pro2"}
    assert after["pro"] == pytest.approx(0.5)


def test_a_20x_and_a_1x_account_each_get_roughly_their_share():
    snapshot = pool(weekly("big", plan="ultra"), weekly("small", plan="pro"))
    big, small = plan_capacity.capacity("oauth", "ultra"), plan_capacity.capacity("oauth", "pro")
    ideal_small = small / (big + small)
    counts = place(snapshot, 100)
    # Not starved, not overloaded: within a factor of two of its capacity share.
    assert 0.5 * ideal_small <= counts.get("small", 0) / 100 <= 2 * ideal_small
    assert counts["big"] > 10 * counts.get("small", 0)


def test_equal_plans_still_share_evenly():
    counts = place(pool(weekly("a", plan="pro"), weekly("b", plan="pro")), 100)
    assert counts == {"a": 50, "b": 50}


# ---- unknown plans, mixed kinds, API keys -----------------------------------

def test_an_unknown_plan_counts_as_the_smallest_tier():
    candidates = [weekly("max", plan="max"), weekly("pro", plan="pro"),
                  weekly("mystery", plan="enterprise"), weekly("blank", plan=None)]
    weights = _branch_weights(candidates, NOW)
    baseline = old_branch_weights(candidates, NOW)
    assert weights["mystery"] == baseline["mystery"] == weights["blank"]
    assert weights["pro"] == baseline["pro"]      # the pool's low median is a pro: factor 1.0
    assert weights["max"] / weights["pro"] == pytest.approx(5.0)


def test_an_unknown_grok_beside_a_max_gets_a_pro_sized_share():
    weights = _branch_weights([weekly("max", plan="max"), weekly("grok", kind="grok")], NOW)
    assert weights["grok"] / weights["max"] == pytest.approx(1 / 5)
    shares = branch_shares(pool(weekly("max", plan="max"), weekly("grok", kind="grok")), NOW)
    assert shares["grok"] == pytest.approx(1 / 6)


def test_a_pool_where_no_plan_is_known_is_all_neutral():
    candidates = [weekly("a"), weekly("b", plan="mystery"), weekly("c", kind="api")]
    assert _branch_weights(candidates, NOW) == old_branch_weights(candidates, NOW)


def test_claude_chatgpt_and_grok_plans_weigh_against_one_scale():
    candidates = [weekly("claude_pro", kind="oauth", plan="pro"),
                  weekly("gpt_plus", kind="codex", plan="plus"),
                  weekly("gpt_pro", kind="codex", plan="pro"),
                  weekly("grok_heavy", kind="grok", plan="SuperGrok Heavy")]
    weights = _branch_weights(candidates, NOW)
    cap = lambda kind, plan: plan_capacity.capacity(kind, plan)
    assert weights["gpt_plus"] == pytest.approx(weights["claude_pro"])
    assert weights["gpt_pro"] / weights["claude_pro"] == pytest.approx(cap("codex", "pro") / cap("oauth", "pro"))
    assert weights["grok_heavy"] / weights["claude_pro"] == pytest.approx(cap("grok", "SuperGrok Heavy") / cap("oauth", "pro"))
    assert weights["grok_heavy"] > weights["gpt_pro"] > weights["gpt_plus"]


def test_an_api_key_has_no_plan_factor_and_still_never_outweighs_a_subscription():
    candidates = [weekly("ultra1", plan="ultra"), weekly("ultra2", plan="ultra"),
                  weekly("pro", plan="pro"), rt("key", kind="api", plan="pro")]
    weights = _branch_weights(candidates, NOW)
    assert weights["key"] <= weights["pro"]
    assert weights["key"] <= router._MIN_BRANCH_WEIGHT
    # The key's own plan string is ignored: it is not part of the median either.
    assert plan_capacity.capacity("api", "pro") is None


def test_the_four_account_pool_of_the_report_splits_in_proportion_to_capacity():
    cap = plan_capacity.capacity
    accounts = [("max", "oauth", "max"), ("pro", "oauth", "pro"),
                ("plus", "codex", "plus"), ("gpt_pro", "codex", "pro")]
    snapshot = pool(*[weekly(pid, kind=kind, plan=plan) for pid, kind, plan in accounts])
    total = sum(cap(kind, plan) for _, kind, plan in accounts)
    counts = place(snapshot, 100)
    for pid, kind, plan in accounts:
        assert counts.get(pid, 0) / 100 == pytest.approx(cap(kind, plan) / total, abs=0.03)


# ---- weights stay positive and finite ---------------------------------------

@pytest.mark.parametrize("bad", [0, -3.0, float("nan"), float("inf"), None])
def test_a_degenerate_capacity_is_neutral_and_never_breaks_the_weights(monkeypatch, bad):
    sizes = {"odd": bad, "big": 5.0, "small": 1.0}
    monkeypatch.setattr(plan_capacity, "capacity", lambda kind, plan: sizes[plan])
    candidates = [weekly("odd", plan="odd"), weekly("big", plan="big"), weekly("small", plan="small")]
    weights = _branch_weights(candidates, NOW)
    assert all(math.isfinite(w) and w > 0 for w in weights.values())
    assert weights["odd"] == old_branch_weights(candidates, NOW)["odd"]


def test_every_degenerate_capacity_in_the_pool_leaves_the_weights_unchanged(monkeypatch):
    monkeypatch.setattr(plan_capacity, "capacity", lambda kind, plan: 0)
    candidates = [weekly("a", plan="x"), weekly("b", 80.0, 30, plan="y")]
    assert _branch_weights(candidates, NOW) == old_branch_weights(candidates, NOW)
