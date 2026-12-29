from __future__ import annotations

import json
import os
import re
import shutil
import threading
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from . import gpt_windows, net_scope
from .process_lock import ProcessLock

APP_DIR = Path.home() / ".claude-unlimited"
CONFIG_FILE = APP_DIR / "config.json"

# The isolated per-account login directories. Defined here, once, because two
# modules need to agree on them: cli.py CREATES them during `add-account` /
# `add-codex-account`, and profiles.py REFUSES any Profile naming a directory
# outside them — delete_profile() removes codex_home recursively, so an
# unconstrained value is a request to delete a directory of someone's
# choosing. Two independent derivations of the same path would let those two
# disagree, which is exactly how the check would end up validating nothing.
_CLAUDE_ACCOUNTS_LEAF = "claude-accounts"
_CODEX_ACCOUNTS_LEAF = "codex-accounts"
CLAUDE_ACCOUNTS_DIR = APP_DIR / _CLAUDE_ACCOUNTS_LEAF
CODEX_ACCOUNTS_DIR = APP_DIR / _CODEX_ACCOUNTS_LEAF
# Scratch space for `add-grok-account`: each login runs in a throwaway
# GROK_HOME here, and it is removed as soon as its credential is in the
# secret store. A Grok Profile therefore never names a directory of its own.
GROK_ACCOUNTS_DIR = APP_DIR / "grok-accounts"


def accounts_roots() -> tuple:
    """(claude, codex) resolved against APP_DIR **at call time**.

    The constants above are bound at import, which is what cli.py wants. The
    validator wants the live value instead, so that redirecting APP_DIR — as
    every test does — redirects what it will accept too. Otherwise the check
    would validate against the real home directory during a test run, which
    is both wrong and the sort of thing that quietly starts touching real
    files."""
    return (APP_DIR / _CLAUDE_ACCOUNTS_LEAF, APP_DIR / _CODEX_ACCOUNTS_LEAF)

# Guards the whole load_pool() -> mutate -> save_pool() cycle at the call
# sites (profiles.py), not just the I/O inside this module. The daemon runs
# one thread per connection, so without it two concurrent writes to
# /api/profiles/* can both load the same old state and drop one change. The
# command line is another process writing the same file (`add-account`,
# `reauth`), so the lock is on a file and holds between the two as well.
CONFIG_LOCK = ProcessLock(lambda: CONFIG_FILE.with_name("config.lock"))

DEFAULT_SWITCH_THRESHOLD = 98.0

# How long a daemon that was told to stop lets the answers it is still
# sending finish. launchd and systemd kill a service that takes longer than
# their own limit, so the installers set that limit to the second value.
STOP_DRAIN_SECONDS = 30
STOP_TIMEOUT_SECONDS = STOP_DRAIN_SECONDS + 15


@dataclass
class Profile:
    """A single routable credential entry in the Pool.

    kind is one of:
      "oauth"  a Claude Pro/Max subscription;
      "api"    any Anthropic-compatible endpoint (base_url defaults to
               Anthropic's own API and can be pointed at a gateway);
      "codex"  a ChatGPT/Codex subscription, translated to and from
               Anthropic's Messages API shape;
      "grok"   a Grok (xAI SuperGrok) subscription, translated the same way.
               It shares the `codex_model` / `codex_reasoning_effort` fields
               below: they mean "this Profile's own backend model / effort".
    """

    id: str
    name: str
    kind: str = "oauth"  # oauth | api | codex | grok
    base_url: Optional[str] = None  # api kind only; None/"" means api.anthropic.com
    auth_mode: str = "api_key"  # api_key | bearer; api kind only
    priority: int = 1
    switch_threshold: float = DEFAULT_SWITCH_THRESHOLD
    enabled: bool = True
    automatic: bool = False  # eligible for automatic Rotation, not just manual pin
    default_model: Optional[str] = None  # api kind only, optional: the FALLBACK model, used when the endpoint refuses the one a request asked for (or the forced one)
    # api kind only, optional: send this model on EVERY request, whatever the
    # client asked for. default_model then becomes its fallback — used only
    # when the endpoint refuses the forced model. For a single-model endpoint
    # (a local model server) this is how "always this model, exactly" is said.
    force_model: Optional[str] = None
    monthly_budget_cap: Optional[float] = None  # api kind only, optional
    # api kind only, optional: the context window of the model server behind
    # base_url, in tokens. When set, the per-request capacity guard
    # (docs/adr/0009) sizes every turn against it, so a conversation the
    # server cannot hold goes to another account, or Claude Code is asked to
    # compact, instead of the server answering with an error of its own.
    context_window: Optional[int] = None
    # api kind only, optional: the largest max_tokens a request to this
    # Profile is sent with; a larger one is lowered to it. A server that
    # reserves prompt + max_tokens per request needs it, and with
    # context_window set it is the reply reserve kept out of the input budget.
    max_output_tokens: Optional[int] = None
    # api kind only, optional: a URL on base_url's own host that answers 2xx
    # while the server is up. Read while the user is active, with no
    # credential; two failed reads in a row cool the Profile down while
    # another can serve (Gateway.record_health). None sends nothing.
    health_url: Optional[str] = None
    # CONCURRENCY_KINDS only, optional: how many requests this Profile is sent
    # at once. One more waits for a slot to free (see Gateway._acquire_slot)
    # and is answered 503 if none does in time.
    max_concurrency: Optional[int] = None
    # CONCURRENCY_KINDS only, optional, below max_concurrency: how many of those
    # slots subagent requests may hold at once, so they alone can never fill them.
    background_max_concurrency: Optional[int] = None
    token_threshold: Optional[int] = None  # api kind only, optional: lifetime cumulative tokens at which Rotation stops picking this Profile. The api-kind analogue of switch_threshold, since an API key has no session-percentage window to measure against.
    tag_color: Optional[str] = None  # cosmetic only
    account_uuid: Optional[str] = None  # oauth kind only: the account identity Anthropic expects in the request body
    plan: Optional[str] = None  # oauth kind only: "max" | "pro" | "ultra" | "team" | "team_premium" | "enterprise" (ultra: neither Max nor Pro flag set, see anthropic_oauth.plan_from_account) | None (not yet detected), from anthropic_oauth.fetch_account_profile
    credential_updated_at: Optional[str] = None  # ISO timestamp bumped by profiles.update_credential(), so the live Gateway can notice a re-auth and clear a stuck AUTH_INVALID state
    claude_config_dir: Optional[str] = None  # oauth kind only: an isolated CLAUDE_CONFIG_DIR this Profile was authenticated under via `claude-unlimited add-account`, so it can be re-authenticated without touching another account's session. None for a Profile added by paste or "Import current login".
    codex_home: Optional[str] = None  # codex kind only: an isolated CODEX_HOME holding this Profile's auth.json, the counterpart of claude_config_dir. Every Codex invocation is scoped to it, so it never touches another Codex login on this machine.
    codex_model: Optional[str] = None  # codex kind only: overrides openai_models.py's mapping; None uses the automatic Claude-model -> Codex-model mapping.
    codex_reasoning_effort: Optional[str] = None  # codex kind only: overrides the reasoning-effort tier the mapping would pick (none|low|medium|high|xhigh|max); None uses the mapping's per-model default.
    # Route EVERY subagent (any Claude Code branch carrying an agent-id header)
    # to this Profile, whatever rotation would otherwise pick. The main agent is
    # untouched — that asymmetry is the feature: a Claude orchestrator driving
    # GPT subagents, say. At most one Profile may hold this (validated on save).
    # If it becomes unavailable, subagents fall back to the balanced branch
    # selector rather than failing — except inside a `cu code --profile`
    # session, where it is held as strictly as the pin itself: the main agent
    # stays on the pinned account, subagents stay here, nothing is rerouted.
    # A disabled holder counts as none: subagents then follow the pin.
    # See gateway.py's branch pinning and handle().
    forced_for_subagents: bool = False
    # "When this account's Fable weekly limit runs out, switch to another
    # profile." OFF by default. While the account's Fable bucket is spent the
    # WHOLE session leaves it — every model, not just Fable requests — and it
    # is not a rotation candidate until the bucket resets or a usage read
    # shows room again. Derived per request from the usage windows, never
    # written into the runtime state. Settings.fable_limit_all_profiles turns
    # it on for every Profile at once. Meaningless for an api-kind Profile
    # (an API key reports no Fable limit) but kept so it round-trips.
    leave_on_fable_limit: bool = False
    # Epoch ms. Set only for an oauth Profile added from a `claude
    # setup-token` token: valid about a year, no refresh token, so nothing
    # can renew it and the Dashboard shows when it runs out. None otherwise.
    token_expires_at: Optional[int] = None


# Profile kinds that can hold max_concurrency and background_max_concurrency: a
# model server the user runs, and a ChatGPT/OpenAI account.
CONCURRENCY_KINDS = ("api", "codex")

UPDATE_MODES = ("auto_install", "auto_download", "manual")
# ECO tiers. "off" is the shipped default; see Settings.eco_tier.
ECO_TIERS = ("off", "light", "aggressive")
# Primitive speech levels; see speech.py. "off" is the shipped default.
SPEECH_LEVELS = ("off", "lite", "full", "ultra")

# How `cu code` handles Claude Code's 1M context window. See Settings.context_1m.
CONTEXT_1M_MODES = ("auto", "client_default", "prefer_200k", "force_1m")


@dataclass
class Settings:
    """Everything that isn't a Profile: update behavior and notification
    preferences. Only what a user explicitly configured; runtime state
    (daemon uptime, activity) lives elsewhere."""

    update_mode: str = "auto_download"  # auto_install | auto_download | manual
    language: str = "en"  # ISO code matching a claude_unlimited/locales/<code>.json file
    notifications_enabled: bool = True
    notify_update_available: bool = True
    notify_approaching_threshold: bool = True
    notify_rotated: bool = False
    notify_quota_reset: bool = False
    notify_needs_attention: bool = True
    # Make `code --distribute` the default for every session (UI: "Balance
    # sessions and subagents across accounts"): each new agent starts on the
    # account whose unused weekly quota would otherwise go to waste soonest
    # (router.choose_for_new_branch) and stays there. OFF by default — it changes how
    # accounts are consumed, so it must be chosen, never inherited. The flag
    # stays available per-session either way; the two are OR-ed, so this
    # setting can only ever turn distribution ON, never override a `--profile`
    # pin (which outranks both).
    distribute_sessions_default: bool = False
    # Read each subscription account's usage from the providers' read-only
    # usage endpoints every 5-10 minutes while the user is active (see
    # usage_probe.py for the idle pause and backoff). On by default: it sends
    # no messages, and the Dashboard is wrong without it.
    keep_usage_fresh: bool = True
    # The editable model-parity list: an ORDERED list of rows
    # [{"claude_model", "model"?, "effort"?, "claude_effort"?}, ...] that IS the
    # set of models Claude Code's /model picker offers for Codex-served
    # sessions. Empty ([] or {}) means "the default rows" (the 4 family heads),
    # never "advertise nothing". A legacy sparse dict {claude_id: {...}} is
    # still accepted and migrated at read time by openai_models.normalize_parity
    # — the config file keeps its old shape until the user's next save writes
    # the list, so no on-load rewrite is needed.
    model_parity: object = field(default_factory=dict)
    # The same idea for Grok-served sessions: an ordered list of rows
    # [{"claude_model", "model"?, "effort"?}, ...] (grok_models.normalize_parity).
    # Empty means the built-in family table.
    grok_model_parity: list = field(default_factory=list)
    # An ordered list of rows [{"claude_model", "model"?, "effort"?}, ...]
    # for Gemini-served sessions (gemini_models.normalize_parity). Empty means
    # the built-in family table.
    gemini_model_parity: list = field(default_factory=list)

    # ECO — Efficient Context Optimization. Rewrites what a TOOL printed into a
    # shorter form before the request leaves the daemon; never the system
    # prompt, user text, tool inputs, or an is_error block.
    #
    # OFF by default and user-activated only: it changes what the model sees,
    # so it must be chosen, never inherited. "light" only ever collapses
    # provably redundant text and always leaves a count behind; "aggressive"
    # additionally discards content the model cannot infer.
    eco_tier: str = "off"  # off | light | aggressive
    # Primitive speech (speech.py): the model replies in fewer words. OFF by
    # default for the same reason as eco_tier — it changes what the model is
    # told, so it has to be chosen.
    speech_level: str = "off"  # off | lite | full | ultra
    # Let a Codex account that has topped-up prepaid credits keep serving once
    # its plan window is spent, instead of being rotated away from (issue #6).
    # OFF by default, and that default is not negotiable: a plan window is
    # already paid for, credits are real money charged per request, so a pool
    # that started spending them on its own would be a genuinely bad surprise.
    # While it is on, the Dashboard, the profile card and the HUD all say the
    # account is running on credits and show the balance.
    codex_spend_credits: bool = False
    # After a failover, go back to your highest-priority account once it is
    # usable again (issue #4). OFF by default: staying put is deliberate —
    # moving back throws away a warm prompt cache and, with branch pinning,
    # would move live agents — so the return only ever happens on a pool that
    # has been idle long enough for that to cost nothing.
    return_to_preferred: bool = False
    # Serve the official `codex` CLI from the pool's ChatGPT accounts
    # (`claude-unlimited codex`, issue #7). OFF by default, and the toggle
    # carries the OpenAI terms warning: rotating accounts to keep going past
    # one account's limit is close to what those terms forbid, so it has to be
    # a deliberate choice. While off, /codex/v1/* answers 400 and nothing else
    # changes.
    codex_cli_serving: bool = False
    # The same for the `grok` CLI (`claude-unlimited grok`): relay it to the
    # pool's Grok subscriptions. OFF by default for the same reason, with the
    # xAI terms note beside the switch. While off, /grok/v1/* answers 400.
    grok_cli_serving: bool = False
    # Global override for Profile.leave_on_fable_limit: while on, every Profile
    # behaves as if its own switch were on — an account whose Fable weekly
    # limit is spent hands the whole session to another account. While off,
    # each Profile's own switch decides. OFF by default: it changes which
    # account a session lands on, so it must be chosen. It never overrides an
    # explicit `--profile` pin or a standing Take over.
    fable_limit_all_profiles: bool = False
    # 1M context for `cu code` sessions. Claude Code budgets a native-1M model
    # (Sonnet 5/5.5, Haiku 5.5, Opus 4.7/4.8/5/5.5, Fable 5/5.1, Mythos 5/5.1) at 200K whenever
    # ANTHROPIC_BASE_URL is not api.anthropic.com, because it cannot verify that
    # whatever sits on that URL really serves 1M. For an oauth or Anthropic-API
    # route through this daemon it does — see cli.py's ASSUME_FIRST_PARTY_ENV
    # block for the measured evidence.
    #
    #   auto           tell Claude Code the route is first-party when every
    #                  profile that could serve the session is Anthropic, or
    #                  the only non-Anthropic ones are codex Profiles the
    #                  per-request capacity guard keeps oversized turns off
    #                  (docs/adr/0009);
    #   client_default leave Claude Code to decide (200K through a gateway);
    #   prefer_200k    never ask for 1M;
    #   force_1m       ask for 1M on EVERY route, whatever it is (the guard
    #                  stays active; the user's own env still wins). The
    #                  default: a pooled session is overwhelmingly on Claude
    #                  accounts, and 200K there means compacting several
    #                  times as often for no reason.
    context_1m: str = "force_1m"
    # Serve only connections of the daemon's own OS user (peer_uid.py). OFF by
    # default: a pool shared between accounts of one computer, a reverse proxy
    # or a Windows browser with WSL would stop working. While on, a client whose
    # user cannot be told is refused as well. Turned on through the API only
    # over a connection that passes the check itself (daemon.py), and never
    # changed by an import (export_import.py). Read through only_my_user().
    only_my_user: bool = False


@dataclass
class Pool:
    profiles: List[Profile] = field(default_factory=list)
    shared_claude_dir: str = str(Path.home() / ".claude")
    settings: Settings = field(default_factory=Settings)

    def get(self, profile_id: str) -> Optional[Profile]:
        return next((p for p in self.profiles if p.id == profile_id), None)

    def enabled_profiles(self) -> List[Profile]:
        return [p for p in self.profiles if p.enabled]


# The last config.json that loaded, as (path, text), and the path while the
# file there does not load. Every request loads the Pool, so one typo in a hand
# edit used to fail them all, including the session that could have repaired
# it. Both name the path because the test suite moves it.
_last_good: Optional[tuple] = None
_unreadable: Optional[Path] = None
_unreadable_lock = threading.Lock()


# Settings.only_my_user as of the last load or save, None before the first. The
# daemon asks for every connection, which is too often to parse config.json.
_only_my_user: Optional[bool] = None
_only_my_user_saves = 0
_only_my_user_stamp: Optional[tuple] = None
_only_my_user_lock = threading.Lock()


def only_my_user() -> bool:
    """Whether to serve only our own OS user. While off this reads a variable:
    every request loads the Pool, and that keeps it current. While on, the ones
    refused never get that far, so config.json is looked at (not read) each
    time: an edit by an owner who locked themselves out counts at once."""
    global _only_my_user_stamp
    if _only_my_user is False:
        return False
    try:
        st = CONFIG_FILE.stat()
        stamp = (str(CONFIG_FILE), st.st_mtime_ns, st.st_ino, st.st_size)
    except OSError:
        stamp = None
    if _only_my_user is None or stamp is None or stamp != _only_my_user_stamp:
        try:
            load_pool()
        except Exception:
            pass   # load_pool() noted what it could make out
        _only_my_user_stamp = stamp
    return bool(_only_my_user)


def _note_only_my_user(on: bool, saves: Optional[int] = None) -> None:
    """`saves` is the count from before the file was read: a save since then
    has already noted the newer value, which the older text must not undo."""
    global _only_my_user, _only_my_user_saves
    with _only_my_user_lock:
        if saves is None:
            _only_my_user_saves += 1
        elif saves != _only_my_user_saves:
            return
        _only_my_user = on


def ensure_app_dir() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(APP_DIR, 0o700)
    except OSError:
        pass


def normalize_forced_subagents(profiles: List[Profile]) -> List[Profile]:
    """At most one Profile may hold `forced_for_subagents` — save_pool()
    refuses more. A file can still carry several (hand-edited, or written by
    another build), and then EVERY later save would fail while routing kept
    quietly using one of them. Keep the holder routing already uses (the first
    enabled one, else the first) and clear the rest, so the next save writes
    exactly what was being routed."""
    holders = [p for p in profiles if p.forced_for_subagents]
    if len(holders) <= 1:
        return profiles
    keep = next((p for p in holders if p.enabled), holders[0])
    return [replace(p, forced_for_subagents=False) if p.forced_for_subagents and p.id != keep.id else p
            for p in profiles]


def _positive_int(value) -> Optional[int]:
    """A whole number above zero, else None (unset)."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _health_url(p: Profile) -> Optional[str]:
    """The Profile's health_url if profiles.py would save it, else None (unset)."""
    try:
        net_scope.validate_health_url(p.health_url, p.base_url)
    except (TypeError, AttributeError, ValueError):
        return None
    return p.health_url


def normalize_server_limits(profiles: List[Profile]) -> List[Profile]:
    """The server and request limits and health_url, holding only what
    profiles.py would have saved. A hand-edited file or an import bundle can
    carry others: on a kind that has no such limit, of the wrong type, a window
    that leaves no usable input budget, a subagent share that is not below the
    total, or a health_url on another host than base_url. Every later edit of
    that Profile would then be refused, and such a window would refuse every
    turn, so each reads as unset instead."""
    normalized = []
    for p in profiles:
        window = cap = slots = subagent_slots = None
        if p.kind == "api":
            window, cap = _positive_int(p.context_window), _positive_int(p.max_output_tokens)
            if window and gpt_windows.declared_window(None, window, cap).budget < gpt_windows.MIN_DECLARED_BUDGET:
                window = None
        if p.kind in CONCURRENCY_KINDS:
            slots, subagent_slots = _positive_int(p.max_concurrency), _positive_int(p.background_max_concurrency)
            if subagent_slots and (not slots or subagent_slots >= slots):
                subagent_slots = None
        normalized.append(replace(p, context_window=window, max_output_tokens=cap,
                                  max_concurrency=slots, background_max_concurrency=subagent_slots,
                                  health_url=_health_url(p) if p.kind == "api" else None))
    return normalized


def load_pool() -> Pool:
    """The Pool as config.json has it. When the file no longer loads, the last
    one that did is served from memory; without one (a daemon started on a
    broken file) the error is raised."""
    global _last_good, _unreadable
    ensure_app_dir()
    saves = _only_my_user_saves
    if not CONFIG_FILE.exists():
        _note_only_my_user(False, saves)
        return Pool(profiles=[])
    text = ""
    try:
        text = CONFIG_FILE.read_text()
        pool = _parse_pool(text)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        if _last_good is None or _last_good[0] != CONFIG_FILE:
            # Started on a broken file: a typo elsewhere in it must not open
            # the daemon to users the owner shut out.
            _note_only_my_user(re.search(r'"only_my_user"\s*:\s*true\b', text) is not None, saves)
            raise
        pool = _parse_pool(_last_good[1])
        with _unreadable_lock:
            entering, _unreadable = _unreadable != CONFIG_FILE, CONFIG_FILE
        if entering:
            _announce(f"config.json cannot be read ({type(exc).__name__}: {exc}) — still running on the last good one",
                      pool.settings)
        return pool
    with _unreadable_lock:
        leaving, _unreadable = _unreadable == CONFIG_FILE, None
        _last_good = (CONFIG_FILE, text)
    _note_only_my_user(pool.settings.only_my_user, saves)
    if leaving:
        _announce("config.json can be read again")
    return pool


def _announce(text: str, settings: Optional[Settings] = None) -> None:
    """One Activity line, and a notification when the user has something to
    fix. Best-effort: a log that cannot be written must not fail the load."""
    from . import activity, notifications

    try:
        activity.record("config", text)
        if settings is not None:
            notifications.notify_if_enabled("needs_attention", "Claude Unlimited",
                                              f"{text}. Fix it before the next restart.", settings)
    except Exception:
        pass


def _replace_unreadable_config(tmp: Path) -> None:
    """Puts `tmp` in place of a config.json that does not load, keeping a copy
    of that one beside it. Every save writes the Pool load_pool() returned, and
    a token refresh is a save: without the copy, a hand edit would be gone
    before its author could correct the typo. If the copy cannot be made this
    raises, and nothing is written."""
    global _unreadable
    kept = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.unreadable-{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}")
    shutil.copy2(CONFIG_FILE, kept)
    tmp.replace(CONFIG_FILE)
    with _unreadable_lock:
        _unreadable = None
    _announce(f"config.json could not be read, so it was kept as {kept.name} and the last good one written back")


def _parse_pool(text: str) -> Pool:
    data = json.loads(text)
    profiles = [
        Profile(
            id=p["id"],
            name=p["name"],
            kind=p.get("kind", "oauth"),
            base_url=p.get("base_url"),
            auth_mode=p.get("auth_mode", "api_key"),
            priority=int(p.get("priority", 1)),
            switch_threshold=float(p.get("switch_threshold", DEFAULT_SWITCH_THRESHOLD)),
            enabled=bool(p.get("enabled", True)),
            automatic=bool(p.get("automatic", False)),
            default_model=p.get("default_model"),
            force_model=p.get("force_model"),
            monthly_budget_cap=p.get("monthly_budget_cap"),
            context_window=p.get("context_window"),
            max_output_tokens=p.get("max_output_tokens"),
            health_url=p.get("health_url"),
            max_concurrency=p.get("max_concurrency"),
            background_max_concurrency=p.get("background_max_concurrency"),
            token_threshold=p.get("token_threshold"),
            tag_color=p.get("tag_color"),
            account_uuid=p.get("account_uuid"),
            plan=p.get("plan"),
            credential_updated_at=p.get("credential_updated_at"),
            claude_config_dir=p.get("claude_config_dir"),
            codex_home=p.get("codex_home"),
            codex_model=p.get("codex_model"),
            codex_reasoning_effort=upgrade_reasoning_effort(p.get("codex_reasoning_effort")),
            forced_for_subagents=bool(p.get("forced_for_subagents", False)),
            leave_on_fable_limit=p.get("leave_on_fable_limit") is True,
            token_expires_at=p.get("token_expires_at") if isinstance(p.get("token_expires_at"), int) else None,
        )
        for p in data.get("profiles", [])
    ]
    profiles = normalize_server_limits(normalize_forced_subagents(profiles))
    settings_data = data.get("settings", {})
    settings = Settings(
        update_mode=settings_data.get("update_mode", "auto_download"),
        language=settings_data.get("language", "en"),
        notifications_enabled=bool(settings_data.get("notifications_enabled", True)),
        notify_update_available=bool(settings_data.get("notify_update_available", True)),
        notify_approaching_threshold=bool(settings_data.get("notify_approaching_threshold", True)),
        notify_rotated=bool(settings_data.get("notify_rotated", False)),
        notify_quota_reset=bool(settings_data.get("notify_quota_reset", False)),
        notify_needs_attention=bool(settings_data.get("notify_needs_attention", True)),
        distribute_sessions_default=bool(settings_data.get("distribute_sessions_default", False)),
        keep_usage_fresh=bool(settings_data.get("keep_usage_fresh", True)),
        model_parity=_upgrade_parity_efforts(settings_data.get("model_parity") or {}),
        grok_model_parity=(settings_data.get("grok_model_parity")
                           if isinstance(settings_data.get("grok_model_parity"), list) else []),
        gemini_model_parity=(settings_data.get("gemini_model_parity")
                             if isinstance(settings_data.get("gemini_model_parity"), list) else []),
        # Unknown values fall back to off: a hand-edited or newer config must
        # never switch on something that changes what the model is sent.
        eco_tier=settings_data.get("eco_tier") if settings_data.get("eco_tier") in ECO_TIERS else "off",
        speech_level=(settings_data.get("speech_level")
                      if settings_data.get("speech_level") in SPEECH_LEVELS else "off"),
        # Same rule: this one spends money, so anything that is not an
        # explicit true reads as off.
        codex_spend_credits=settings_data.get("codex_spend_credits") is True,
        return_to_preferred=bool(settings_data.get("return_to_preferred", False)),
        codex_cli_serving=settings_data.get("codex_cli_serving") is True,
        grok_cli_serving=settings_data.get("grok_cli_serving") is True,
        # Off by default and strict: only an explicit true turns it on. The
        # older pool-wide per-model-divert key is deliberately NOT read — it
        # meant something else (divert one model's requests, not move the
        # session) and is simply ignored if an old config still carries it.
        fable_limit_all_profiles=settings_data.get("fable_limit_all_profiles") is True,
        # An unknown value falls back to the DEFAULT, not to off: this one is
        # not a "changes what the model sees" switch, and a typo should not
        # quietly cost the user 800K of context.
        context_1m=(settings_data.get("context_1m")
                    if settings_data.get("context_1m") in CONTEXT_1M_MODES else "force_1m"),
        only_my_user=settings_data.get("only_my_user") is True,
    )

    return Pool(
        profiles=profiles,
        shared_claude_dir=data.get("shared_claude_dir", str(Path.home() / ".claude")),
        settings=settings,
    )


class TooManySubagentProfilesError(ValueError):
    """More than one Profile claimed `forced_for_subagents`."""


def _refuse_to_write_the_users_real_config() -> None:
    """A test process must never write the real ~/.claude-unlimited/config.json.

    The suite redirects CONFIG_FILE per test, but a thread started inside a
    test can outlive it: once pytest's monkeypatch is undone, that thread sees
    the REAL path again. That happened — a background credential check wrote
    its test pool over four live Profiles. Cheap, unconditional backstop:
    inside pytest, writing the real config raises instead.
    """
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    real = Path.home() / ".claude-unlimited" / "config.json"
    try:
        same = CONFIG_FILE.resolve() == real.resolve()
    except OSError:
        same = str(CONFIG_FILE) == str(real)
    if same:
        raise RuntimeError(
            "refusing to write the real config from a test: CONFIG_FILE was not redirected "
            "(a thread outliving its test, or a missing fixture)")


def _with_unknown_keys(payload: dict) -> dict:
    """`payload`, plus whatever the saved file holds under a key this version
    does not know: a setting of a newer version, met after going back to an
    older one. A save happens with no user involved (every token refresh is one), so
    writing only the known keys would lose the setting within hours, and it
    would be back at its default after the next update. While the file does not
    load, they come from the last text that did, like the payload itself."""
    try:
        held = _unreadable == CONFIG_FILE and _last_good is not None and _last_good[0] == CONFIG_FILE
        saved = json.loads(_last_good[1] if held else CONFIG_FILE.read_text())
    except (OSError, ValueError):
        return payload
    if not isinstance(saved, dict):
        return payload

    def merged(new: dict, old) -> dict:
        return {**new, **{k: v for k, v in old.items() if k not in new}} if isinstance(old, dict) else new

    rows = saved.get("profiles")
    # By id: a deleted Profile takes its unknown keys with it.
    by_id = {row["id"]: row for row in (rows if isinstance(rows, list) else [])
             if isinstance(row, dict) and isinstance(row.get("id"), str)}
    return merged({
        **payload,
        "profiles": [merged(row, by_id.get(row["id"])) for row in payload["profiles"]],
        "settings": merged(payload["settings"], saved.get("settings")),
    }, saved)


def save_pool(pool: Pool) -> None:
    # At most one Profile may be the forced subagent target: "every subagent
    # goes here" has no meaning if two Profiles claim it. Refused outright
    # rather than silently picking one, so the caller can tell the user which
    # Profile already holds it.
    forced = [p for p in pool.profiles if getattr(p, "forced_for_subagents", False)]
    if len(forced) > 1:
        raise TooManySubagentProfilesError(
            "Only one profile can be forced for subagents; already set on: "
            + ", ".join(p.name for p in forced))
    _refuse_to_write_the_users_real_config()
    ensure_app_dir()
    payload = _with_unknown_keys({
        "profiles": [asdict(p) for p in pool.profiles],
        "shared_claude_dir": pool.shared_claude_dir,
        "settings": asdict(pool.settings),
    })
    # Named per process: where the file system cannot lock, two processes must
    # at least not write into, or rename away, each other's half of a save.
    tmp = CONFIG_FILE.with_suffix(f".json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    if _unreadable == CONFIG_FILE and CONFIG_FILE.exists():
        _replace_unreadable_config(tmp)
    else:
        tmp.replace(CONFIG_FILE)
    _note_only_my_user(pool.settings.only_my_user)


_SETTINGS_FIELDS = {
    "update_mode", "language", "notifications_enabled", "notify_update_available",
    "notify_approaching_threshold", "notify_rotated", "notify_quota_reset", "notify_needs_attention",
    "distribute_sessions_default", "keep_usage_fresh", "model_parity", "grok_model_parity",
    "gemini_model_parity",
    "eco_tier", "speech_level", "codex_spend_credits", "return_to_preferred", "codex_cli_serving",
    "grok_cli_serving",
    "fable_limit_all_profiles", "context_1m", "only_my_user",
}


def upgrade_reasoning_effort(effort):
    from .openai_models import upgrade_reasoning_effort as upgrade
    return upgrade(effort)


def _upgrade_parity_efforts(raw):
    """A parity row saved with a retired Codex effort ("ultra", issue #8) is
    read as its current equivalent — never sent as-is, and never a reason
    the Settings page can no longer save."""
    rows = raw.values() if isinstance(raw, dict) else raw if isinstance(raw, list) else ()
    for row in rows:
        if isinstance(row, dict) and row.get("effort") is not None:
            row["effort"] = upgrade_reasoning_effort(row["effort"])
    return raw


def _validated_model_row_fields(where, row, entry):
    """Validate the model/effort/claude_effort of one parity row into `entry`.
    Shared by the dict (legacy) and list (current) shapes."""
    from .openai_models import VALID_REASONING_EFFORTS, CLAUDE_REASONING_EFFORTS, upgrade_reasoning_effort

    model = row.get("model")
    if model is not None:
        # Left free-form on purpose: a Profile override already accepts an
        # arbitrary model id, and pinning one this build has not heard of is
        # legitimate. The fallback ladder handles a rejected model.
        if not isinstance(model, str) or not model.strip() or len(model) > 128:
            raise ValueError(f"{where}.model must be a short non-empty string")
        entry["model"] = model.strip()
    effort = upgrade_reasoning_effort(row.get("effort"))
    if effort is not None:
        if effort not in VALID_REASONING_EFFORTS:
            raise ValueError(f"{where}.effort must be one of {list(VALID_REASONING_EFFORTS)}")
        entry["effort"] = effort
    claude_effort = row.get("claude_effort")
    if claude_effort is not None:
        if claude_effort not in CLAUDE_REASONING_EFFORTS:
            raise ValueError(
                f"{where}.claude_effort must be one of {list(CLAUDE_REASONING_EFFORTS)}")
        entry["claude_effort"] = claude_effort
    return entry


def _validated_model_parity(raw):
    """Validates a parity payload, rejecting the whole thing rather than
    silently dropping a bad row — a mapping that half-applied would be worse
    than one that refused.

    Accepts BOTH shapes so old config files and export bundles keep working:
      * the current ORDERED LIST of rows [{claude_model, model?, effort?,
        claude_effort?}, ...] — the editable parity list; order is preserved;
      * the legacy sparse dict {claude_id: {model?, effort?, claude_effort?}}.
    openai_models.normalize_parity() turns either into the in-force row list at
    read time, and the empty case ([]/{}) means "the default rows"."""
    from .model_catalogue import base_id

    if isinstance(raw, list):
        if len(raw) > 64:
            raise ValueError("model_parity has too many entries")
        cleaned_list: list = []
        seen_bases: set = set()
        for i, row in enumerate(raw):
            if not isinstance(row, dict):
                raise ValueError(f"model_parity[{i}] must be an object")
            claude_id = row.get("claude_model")
            if not isinstance(claude_id, str) or not claude_id.strip() or len(claude_id) > 128:
                raise ValueError(f"model_parity[{i}].claude_model must be a short non-empty model id")
            claude_id = claude_id.strip()
            base = base_id(claude_id)
            if base in seen_bases:
                raise ValueError(f"model_parity has a duplicate Claude model: {claude_id}")
            seen_bases.add(base)
            entry = {"claude_model": claude_id}
            _validated_model_row_fields(f"model_parity[{i}]", row, entry)
            cleaned_list.append(entry)
        return cleaned_list

    if not isinstance(raw, dict):
        raise ValueError("model_parity must be a list of rows or an object")
    if len(raw) > 64:
        raise ValueError("model_parity has too many entries")
    cleaned: dict = {}
    for claude_id, row in raw.items():
        if not isinstance(claude_id, str) or not claude_id.strip():
            raise ValueError("model_parity keys must be non-empty model ids")
        if not isinstance(row, dict):
            raise ValueError(f"model_parity[{claude_id}] must be an object")
        entry = _validated_model_row_fields(f"model_parity[{claude_id}]", row, {})
        if entry:
            cleaned[claude_id.strip()] = entry
    return cleaned


def _validated_simple_parity(raw, *, field_name: str, valid_efforts: tuple[str, ...]) -> list:
    """A Grok or Gemini model map: a list of {claude_model, model?, effort?}
    rows, refused whole when any row is bad (same rule as _validated_model_parity)."""
    from .model_catalogue import base_id

    if not isinstance(raw, list):
        raise ValueError(f"{field_name} must be a list of rows")
    if len(raw) > 64:
        raise ValueError(f"{field_name} has too many entries")
    cleaned: list = []
    seen: set = set()
    for i, row in enumerate(raw):
        if not isinstance(row, dict):
            raise ValueError(f"{field_name}[{i}] must be an object")
        claude_id = row.get("claude_model")
        if not isinstance(claude_id, str) or not claude_id.strip() or len(claude_id) > 128:
            raise ValueError(f"{field_name}[{i}].claude_model must be a short non-empty model id")
        claude_id = claude_id.strip()
        if base_id(claude_id) in seen:
            raise ValueError(f"{field_name} has a duplicate Claude model: {claude_id}")
        seen.add(base_id(claude_id))
        entry = {"claude_model": claude_id}
        model = row.get("model")
        if model is not None:
            if not isinstance(model, str) or not model.strip() or len(model) > 128:
                raise ValueError(f"{field_name}[{i}].model must be a short non-empty string")
            entry["model"] = model.strip()
        effort = row.get("effort")
        if effort is not None:
            if effort not in valid_efforts:
                raise ValueError(f"{field_name}[{i}].effort must be one of {list(valid_efforts)}")
            entry["effort"] = effort
        cleaned.append(entry)
    return cleaned


def _validated_grok_parity(raw):
    from .grok_models import EFFORTS

    return _validated_simple_parity(raw, field_name="grok_model_parity", valid_efforts=EFFORTS)


def _validated_gemini_parity(raw):
    from .gemini_models import EFFORTS

    return _validated_simple_parity(raw, field_name="gemini_model_parity", valid_efforts=EFFORTS)


def validated_settings_changes(changes: dict) -> dict:
    """Validates a settings payload. Shared by PATCH /api/settings and by
    bundle import, so an imported bundle cannot set something the API would
    have refused."""
    unknown = set(changes) - _SETTINGS_FIELDS
    if unknown:
        raise ValueError(f"Cannot change settings fields: {sorted(unknown)}")
    changes = dict(changes)
    if "keep_usage_fresh" in changes and not isinstance(changes["keep_usage_fresh"], bool):
        raise ValueError("keep_usage_fresh must be true or false")
    if "codex_spend_credits" in changes and not isinstance(changes["codex_spend_credits"], bool):
        raise ValueError("codex_spend_credits must be true or false")
    if "return_to_preferred" in changes and not isinstance(changes["return_to_preferred"], bool):
        raise ValueError("return_to_preferred must be true or false")
    if "codex_cli_serving" in changes and not isinstance(changes["codex_cli_serving"], bool):
        raise ValueError("codex_cli_serving must be true or false")
    if "grok_cli_serving" in changes and not isinstance(changes["grok_cli_serving"], bool):
        raise ValueError("grok_cli_serving must be true or false")
    if "fable_limit_all_profiles" in changes and not isinstance(changes["fable_limit_all_profiles"], bool):
        raise ValueError("fable_limit_all_profiles must be true or false")
    if "only_my_user" in changes and not isinstance(changes["only_my_user"], bool):
        raise ValueError("only_my_user must be true or false")
    if "context_1m" in changes and changes["context_1m"] not in CONTEXT_1M_MODES:
        raise ValueError(f"context_1m must be one of {CONTEXT_1M_MODES}")
    if "update_mode" in changes and changes["update_mode"] not in UPDATE_MODES:
        raise ValueError(f"update_mode must be one of {UPDATE_MODES}")
    if "eco_tier" in changes and changes["eco_tier"] not in ECO_TIERS:
        raise ValueError(f"eco_tier must be one of {ECO_TIERS}")
    if "speech_level" in changes and changes["speech_level"] not in SPEECH_LEVELS:
        raise ValueError(f"speech_level must be one of {SPEECH_LEVELS}")
    if "model_parity" in changes:
        changes["model_parity"] = _validated_model_parity(changes["model_parity"])
    if "grok_model_parity" in changes:
        changes["grok_model_parity"] = _validated_grok_parity(changes["grok_model_parity"])
    if "gemini_model_parity" in changes:
        changes["gemini_model_parity"] = _validated_gemini_parity(changes["gemini_model_parity"])
    if "language" in changes:
        from . import i18n

        if changes["language"] not in i18n.list_locales():
            raise ValueError(f"language must be one of {i18n.list_locales()}")
    return changes


def update_settings(**changes) -> Settings:
    changes = validated_settings_changes(changes)
    with CONFIG_LOCK:
        pool = load_pool()
        pool.settings = replace(pool.settings, **changes)
        save_pool(pool)
        return pool.settings
