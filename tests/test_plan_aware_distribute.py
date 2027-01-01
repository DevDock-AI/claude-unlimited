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
        weights[p.profile_id] = base * router._burst_room(p, now)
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


def test_a_10x_and_a_1x_account_each_get_roughly_their_share():
    snapshot = pool(weekly("big", plan="ultra"), weekly("small", plan="pro"))
    big, small = plan_capacity.capacity("oauth", "ultra"), plan_capacity.capacity("oauth", "pro")
    ideal_small = small / (big + small)
    counts = place(snapshot, 100)
    # Not starved, not overloaded: within a factor of two of its capacity share.
    assert 0.5 * ideal_small <= counts.get("small", 0) / 100 <= 2 * ideal_small
    assert counts["big"] >= 8 * counts.get("small", 0)


# ---- an account with a weekly window and no 5h one (Claude Ultra) -----------

def weekly_only(pid, percent, hours, **kw):
    return rt(pid, last_usage_percent=percent, resets_at=NOW + timedelta(hours=hours),
              window_label="weekly", **kw)


def test_an_ultra_on_pace_weighs_twice_a_max():
    # Ultra's week is 10x Pro and Max's is 5x.
    weights = _branch_weights([weekly_only("ultra", 49.0, 84, plan="ultra"),
                               weekly("max", 51.0, 84, plan="max")], NOW)
    assert weights["ultra"] / weights["max"] == pytest.approx(2.0)


def test_a_weekly_only_account_ahead_of_pace_slows_down_more_than_its_spend_rate():
    # 49% of the week gone after one day of seven: with no 5h window to stop
    # it, a busy day would otherwise take the whole week.
    on_pace = _branch_weights([weekly_only("u", 14.0, 144)], NOW)["u"]
    ahead = _branch_weights([weekly_only("u", 49.0, 144)], NOW)["u"]
    spend_rate_alone = (98 - 49) / (98 - 14)
    assert ahead / on_pace < 0.75 * spend_rate_alone


def test_a_weekly_only_account_behind_pace_is_not_slowed():
    p = weekly_only("u", 60.0, 24)
    assert router._burst_room(p, NOW) == 1.0
    assert _branch_weights([p], NOW)["u"] == pytest.approx(router._weekly_spend_rate(p, NOW))


@pytest.mark.parametrize("percent,hours", [(None, 100), (float("nan"), 100), (97.0, -1)])
def test_a_weekly_only_account_unread_or_past_its_reset_has_full_room(percent, hours):
    assert router._burst_room(weekly_only("u", percent, hours), NOW) == pytest.approx(1.0)


def test_a_weekly_only_account_at_its_threshold_keeps_a_floor():
    assert router._burst_room(weekly_only("u", 98.0, 100), NOW) == 0.05


def test_equal_plans_still_share_evenly():
    counts = place(pool(weekly("a", plan="pro"), weekly("b", plan="pro")), 100)
    assert counts == {"a": 50, "b": 50}


# ---- unknown plans, mixed kinds, API keys -----------------------------------

def test_an_unknown_plan_is_neutral_the_median_of_the_known_sizes():
    candidates = [weekly("max1", plan="max"), weekly("max2", plan="max"), weekly("pro", plan="pro"),
                  weekly("mystery", plan="enterprise"), weekly("blank", plan=None)]
    weights = _branch_weights(candidates, NOW)
    # The known sizes are 5, 5, 1: their median is a Max, so an unknown plan weighs as one.
    assert weights["mystery"] == pytest.approx(weights["max1"]) == pytest.approx(weights["blank"])
    assert weights["max1"] / weights["pro"] == pytest.approx(5.0)


def test_one_accounts_plan_factor_is_capped_at_ten_times_the_smallest():
    weights = _branch_weights([weekly("ultra", plan="ultra"), weekly("free", kind="codex", plan="free")], NOW)
    assert weights["ultra"] / weights["free"] == pytest.approx(router._MAX_CAPACITY_RATIO)


def test_a_pool_where_no_plan_is_known_is_all_neutral():
    candidates = [weekly("a"), weekly("b", plan="mystery"), weekly("c", kind="api")]
    assert _branch_weights(candidates, NOW) == old_branch_weights(candidates, NOW)


def test_claude_and_chatgpt_plans_weigh_against_one_scale():
    candidates = [weekly("claude_pro", kind="oauth", plan="pro"),
                  weekly("gpt_plus", kind="codex", plan="plus"),
                  weekly("gpt_pro", kind="codex", plan="pro")]
    weights = _branch_weights(candidates, NOW)
    cap = lambda kind, plan: plan_capacity.capacity(kind, plan)
    assert weights["gpt_plus"] == pytest.approx(weights["claude_pro"])
    assert weights["gpt_pro"] / weights["claude_pro"] == pytest.approx(cap("codex", "pro") / cap("oauth", "pro"))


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


# ---- a key billed per token weighs as a key, not as a subscription ----------

def test_a_gemini_key_weighs_as_a_key_rather_than_as_a_fresh_subscription():
    # router.py is handed a snapshot, not a Profile, so the old
    # getattr(p, "auth_mode") was always None and a Gemini key in a mixed pool
    # weighed like a subscription with a whole week left (0.595 against 0.1 for
    # an api key). gateway sets per_token from _bills_per_token for this.
    subscription = weekly("sub", percent_7d=20.0, hours=100.0)
    key = rt("gemini-key", kind="gemini", per_token=True)
    api_key = rt("api-key", kind="api")
    weights = _branch_weights([subscription, key, api_key], NOW)
    assert weights["gemini-key"] == pytest.approx(router._MIN_BRANCH_WEIGHT)
    assert weights["gemini-key"] == weights["api-key"]
    assert weights["sub"] > weights["gemini-key"]


def test_a_subscription_keeps_its_weekly_weight():
    # Profile.auth_mode defaults to "api_key" even on a Claude subscription.
    # Copying that field onto the runtime would flatten every subscription to
    # the floor, so per_token comes from the credential, not from auth_mode.
    weights = _branch_weights([weekly("sub", percent_7d=20.0, hours=100.0),
                               rt("other", last_usage_percent_7d=20.0,
                                  resets_at_7d=NOW + timedelta(hours=100))], NOW)
    assert weights["sub"] > router._MIN_BRANCH_WEIGHT
