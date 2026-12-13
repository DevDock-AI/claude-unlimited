"""What a Grok (xAI) response and its billing read say about the account, as
the same Observation union router.py already consumes.

Two inputs, both parsed defensively because neither shape is documented:

  * a real /responses reply: no quota headers exist, so the status and the
    error class in the body decide (`usage_limit_reached`,
    `usage_pool_exhausted` are the account's allowance being spent;
    `concurrency_limit`, `global_rate_limit` are momentary);
  * GET /billing?format=credits, read by usage_probe.fetch_grok_usage. Only
    `subscriptionTier` and `currentPeriod{type,start,end}` are known to exist,
    so the tier, the period and the usage figures are looked for under the
    spellings and wrappers (`data`, `credits`, `result`) a real answer could
    plausibly use. When no percent is derivable the account simply shows none:
    the tier is still recorded, nothing is invented. A body that yields
    neither is explained by billing_problem(), never silently dropped.

The billing reading is handed to the existing pipeline as synthesized
`x-codex-primary-*` headers (the way usage_probe already does for Codex), so a
reading lands exactly where a real response's would.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from .observation import (
    AuthInvalid, BudgetUnavailable, Observation, ProviderUnavailable, QuotaExhausted,
    ShortRateLimit, Unknown,
)

# How long a spent account is left alone when the response did not say when the
# allowance returns and no billing read has told us. Short on purpose: the
# usage read corrects it (a stale EXHAUSTED costs the user an idle account),
# while a spent account only costs one failed request per retry.
FALLBACK_EXHAUSTED_SECONDS = 3600.0

_QUOTA_CLASSES = ("usage_limit_reached", "usage_pool_exhausted")
_MOMENTARY_CLASSES = ("concurrency_limit", "global_rate_limit")

_WEEK_MINUTES = 7 * 24 * 60
_PERIOD_MINUTES = (("DAILY", 24 * 60), ("WEEKLY", _WEEK_MINUTES), ("MONTHLY", 30 * 24 * 60))


def names_quota(error_text: Optional[str]) -> bool:
    """Whether an error body says the account's allowance is spent, rather than
    the request being refused. The caller rotates on this, so it reads only the
    documented quota classes, never a status code alone."""
    text = (error_text or "").lower()
    return any(c in text for c in _QUOTA_CLASSES)


def classify(status_code: int, headers: dict, now: datetime, *, error_text: Optional[str] = None,
             period_end: Optional[datetime] = None) -> Observation:
    """`headers` is lowercased and allowlisted by the caller (only retry-after
    matters). `period_end` is when the allowance last said it renews, if known;
    a spent account is parked until then rather than guessed at."""
    if status_code == 401:
        return AuthInvalid()
    if status_code in (402, 403, 429) and names_quota(error_text):
        if period_end is not None and period_end > now:
            return QuotaExhausted(resets_at=period_end)
        return QuotaExhausted(resets_at=now + timedelta(seconds=FALLBACK_EXHAUSTED_SECONDS))
    if status_code == 402:
        return BudgetUnavailable()
    if status_code == 429:
        return ShortRateLimit(retry_after_seconds=_number(headers.get("retry-after")))
    if status_code in (500, 502, 503, 529):
        return ProviderUnavailable(retry_after_seconds=_number(headers.get("retry-after")))
    return Unknown(status_code=status_code)


# ---- billing ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Billing:
    plan: Optional[str]
    percent: Optional[float]            # 0-100, None when nothing derivable
    resets_at: Optional[datetime]
    window_minutes: Optional[int]


def _number(value) -> Optional[float]:
    """A finite number from a JSON number, a numeric string (int64 fields
    arrive as strings), or a {"val"|"value": ...} wrapper; else None."""
    if isinstance(value, dict):
        for key in ("val", "value", "seconds"):
            if key in value:
                return _number(value[key])
        return None
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _moment(value) -> Optional[datetime]:
    """An ISO-8601 string, or epoch seconds / milliseconds, as an aware datetime."""
    if isinstance(value, str) and not value.strip().lstrip("-").replace(".", "", 1).isdigit():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    epoch = _number(value)
    if epoch is None or epoch <= 0:
        return None
    if epoch > 1e11:
        epoch /= 1000.0     # milliseconds
    try:
        return datetime.fromtimestamp(epoch, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _norm(key) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


_PERCENT_KEYS = ("creditusagepercent", "usedpercent", "percentused", "usagepercent", "usedpercentage", "percentageused", "usagepercentage")
_USED_KEYS = ("used", "usage", "creditsused", "usedcredits", "consumed", "creditused")
_LIMIT_KEYS = ("limit", "allowance", "creditslimit", "creditlimit", "totalcredits", "quota", "includedcredits", "cap")
_REMAINING_KEYS = ("remaining", "creditsremaining", "remainingcredits", "creditremaining", "balance", "creditbalance")


_CREDIT_OBJECT_WORDS = ("credit", "usage", "quota", "balance", "currentperiod", "period")
_WRAPPERS = ("data", "credits", "result", "config")
_TIER_KEYS = ("subscriptiontier", "tier", "plan", "planname")
_PERIOD_KEYS = ("currentperiod", "period")
_END_KEYS = ("end", "endtime", "periodend", "billingperiodend", "resetsat", "resetat")
_START_KEYS = ("start", "starttime", "periodstart", "billingperiodstart")


def _roots(body: dict) -> list:
    """The body, then the objects a real answer may wrap it in, each read as a
    top level of its own (so `data.seats` is still not credit-shaped)."""
    roots = [body]
    for _ in range(2):
        for root in list(roots):
            for key, value in root.items():
                if _norm(key) in _WRAPPERS and isinstance(value, dict) and value not in roots:
                    roots.append(value)
    return roots


def _get(obj: dict, names: tuple):
    """First value under a key whose normalized name is in `names`, in `names` order."""
    normed = {_norm(k): v for k, v in obj.items()}
    return next((normed[n] for n in names if n in normed), None)


def _tier(roots: list) -> Optional[str]:
    for root in roots:
        sub = _get(root, ("subscription",))
        if isinstance(sub, dict):
            sub = _get(sub, ("tier", "name", "plan"))
        for value in (_get(root, _TIER_KEYS), sub):
            if isinstance(value, dict):
                value = _get(value, ("name", "tier", "displayname"))
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _period(roots: list) -> dict:
    for root in roots:
        value = _get(root, _PERIOD_KEYS)
        if isinstance(value, dict):
            return value
    return {}


def _flatten(body, depth: int = 0, out: Optional[dict] = None) -> dict:
    """{normalized key: number} over a few levels of nesting. Descends only
    into credit-shaped objects, so `seats: {used, limit}` is never read as the
    allowance. The first occurrence wins, so a top-level figure beats a nested one."""
    out = {} if out is None else out
    if isinstance(body, dict) and depth < 3:
        for key, value in body.items():
            number = _number(value)
            if number is not None:
                out.setdefault(_norm(key), number)
        for key, value in body.items():
            if isinstance(value, dict) and (depth > 0 or any(w in _norm(key) for w in _CREDIT_OBJECT_WORDS)):
                _flatten(value, depth + 1, out)
    return out


def _derive_percent(fields: dict) -> Optional[float]:
    for key in _PERCENT_KEYS:
        if key in fields:
            value = fields[key]
            return max(0.0, min(100.0, value))
    pick = lambda keys: next((fields[k] for k in keys if k in fields), None)   # noqa: E731
    used, limit, remaining = pick(_USED_KEYS), pick(_LIMIT_KEYS), pick(_REMAINING_KEYS)
    if limit is None and used is not None and remaining is not None:
        limit = used + remaining
    if used is None and limit is not None and remaining is not None:
        used = limit - remaining
    if used is None or limit is None or limit <= 0:
        return None
    return max(0.0, min(100.0, used / limit * 100.0))


def parse_billing(body) -> Optional[Billing]:
    """GET /billing?format=credits -> Billing, or None when the body is not an
    object. Never raises, whatever the body is."""
    if not isinstance(body, dict):
        return None
    roots = _roots(body)
    period = _period(roots)
    start = _moment(_get(period, _START_KEYS)) or next(
        (m for r in roots if (m := _moment(_get(r, ("billingperiodstart",)))) is not None), None)
    end = _moment(_get(period, _END_KEYS)) or next(
        (m for r in roots if (m := _moment(_get(r, ("billingperiodend",)))) is not None), None)
    kind = str(_get(period, ("type",)) or "").upper()
    minutes = next((m for name, m in _PERIOD_MINUTES if name in kind), None)
    if minutes is None and start is not None and end is not None and end > start:
        minutes = round((end - start).total_seconds() / 60)
    fields: dict = {}
    for root in roots:
        for key, value in _flatten(root).items():
            fields.setdefault(key, value)
    return Billing(plan=_tier(roots) or _tier([period]), percent=_derive_percent(fields), resets_at=end,
                   window_minutes=minutes or (_WEEK_MINUTES if period else None))


def key_names(body, limit: int = 24) -> str:
    """Top-level and one-level-deep key NAMES, never a value: `a, b{c,d}, e`."""
    if not isinstance(body, dict):
        return "none"
    parts = []
    for key, value in list(body.items())[:limit]:
        inner = ",".join(str(k) for k in list(value)[:limit]) if isinstance(value, dict) else ""
        parts.append(f"{key}{{{inner}}}" if inner else str(key))
    return ", ".join(parts)[:500] or "none (empty object)"


def billing_problem(body) -> Optional[str]:
    """Why a 200 billing body gives usage_headers() nothing, for the Activity
    line and the Fetch info message; None when it is readable."""
    if body is None:
        return "billing body was not JSON"
    if not isinstance(body, dict):
        return f"billing body was JSON {type(body).__name__}, not an object"
    billing = parse_billing(body)
    if billing.plan or billing.percent is not None:
        return None
    if billing.resets_at is not None or billing.window_minutes is not None:
        return f"no tier or usage figure found (only a period); keys: {key_names(body)}"
    return f"unrecognised billing response, no tier or period found; keys: {key_names(body)}"


def usage_headers(body) -> Optional[dict]:
    """A billing read as the `x-codex-*` headers openai_observation.classify
    reads. With a derivable percent: the window (percent, reset, length). With
    none: only the plan, which classify() reads as "nothing to say about
    usage" while the Dashboard still gets the tier. None when there is neither."""
    billing = parse_billing(body)
    if billing is None:
        return None
    headers: dict = {}
    if billing.plan:
        headers["x-codex-plan-type"] = billing.plan
    if billing.percent is not None:
        headers["x-codex-primary-used-percent"] = str(billing.percent)
        headers["x-codex-primary-window-minutes"] = str(billing.window_minutes or _WEEK_MINUTES)
        if billing.resets_at is not None:
            headers["x-codex-primary-reset-at"] = str(int(billing.resets_at.timestamp()))
    return headers or None
