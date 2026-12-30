"""Profile repository: the only place that coordinates config.json + Keychain.

Callers must never be able to create a half-saved Profile (metadata written
but no credential, or the reverse). This module owns that coordination and
rolls back on partial failure. Nothing here makes a network call, so it is
pure local state management and runs without the proxy.
"""

from __future__ import annotations

import secrets
from dataclasses import replace
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

from . import activity, connectors, credential_text, gemini_models, gpt_windows, grok_models, net_scope, oauth_credential, openai_credential, secret_store, unsaved_credentials
from .openai_models import upgrade_reasoning_effort
from . import config as config_module
from .config import CONCURRENCY_KINDS, CONFIG_LOCK, Profile, load_pool, save_pool

# Derived from connectors.py, so a kind's name is registered in exactly one
# place. The per-kind auth_mode check lives in validate_auth_mode() below.
_VALID_KINDS = tuple(connectors.CONNECTORS)
# Must stay in sync with static/app.js's TAG_COLORS: that is the picker the
# Dashboard shows and this is what accepts or rejects what it sends. A color
# in only one of the two either can't be picked or is rejected on save.
_TAG_COLORS = ("#43C6FF", "#35D07F", "#FFB020", "#C97BFF", "#FF5FA6", "#2FD9C4", "#FF5C5C", "#FFD93D", "#6C8EFF", "#5C5C63")


class ValidationError(ValueError):
    pass


class ProfileRepositoryError(RuntimeError):
    pass


def _new_id() -> str:
    return secrets.token_hex(8)


def validate_auth_mode(kind: str, auth_mode: str) -> None:
    """A Profile's auth_mode must be one its own kind declares.

    connectors.all_auth_modes() is the union across kinds, which is not enough
    on its own: it accepts every mode any kind uses, so a Grok Profile could be
    saved with "api_key" or "chatgpt_subscription". An api_key row on a Grok
    subscription sends the stored xAI token to whatever base_url names
    (openai_bridge builds the URL from it for a non-subscription Profile), so a
    PATCH of base_url on such a row would hand the subscription token to
    another host. Grok declares only grok_subscription, and this is the one
    place that enforces it, so a create, a PATCH and an import all answer to
    the same rule."""
    modes = connectors.get(kind).auth_modes
    if modes and auth_mode not in modes:
        raise ValidationError(
            f"Unknown auth_mode {auth_mode!r} for a {kind!r} Profile; must be one of {modes}."
        )


def _validate(name: str, kind: str, base_url: Optional[str], auth_mode: str, tag_color: Optional[str]) -> None:
    if not name or not name.strip():
        raise ValidationError("Profile name is required.")
    if len(name) > 80:
        raise ValidationError("Profile name is too long (max 80 characters).")
    if kind not in _VALID_KINDS:
        raise ValidationError(f"Unknown Profile kind {kind!r}; must be one of {_VALID_KINDS}.")
    validate_auth_mode(kind, auth_mode)
    if base_url:
        _validate_base_url(base_url, kind)
    if tag_color is not None and tag_color not in _TAG_COLORS:
        raise ValidationError(f"Unknown tag_color; must be one of {_TAG_COLORS}.")


def _validate_effort_for_kind(kind: str, effort: Optional[str]) -> None:
    """Grok and Gemini take fewer effort tiers than the shared validator
    allows; a Profile that pinned one of the others would 400 on every request."""
    if kind == "grok" and effort is not None and effort not in grok_models.EFFORTS:
        raise ValidationError(f"The reasoning effort of a Grok profile must be one of {list(grok_models.EFFORTS)}.")
    if kind == "gemini" and effort is not None and effort not in gemini_models.EFFORTS:
        raise ValidationError(f"The reasoning effort of a Gemini profile must be one of {list(gemini_models.EFFORTS)}.")


def _validate_server_limits(profile: Profile) -> None:
    """context_window and max_output_tokens describe the model server behind
    an api Profile's base_url, and a window has to leave the guard a usable
    input budget once the reply reserve is taken out, or every turn would
    be refused."""
    window, cap = profile.context_window, profile.max_output_tokens
    if profile.kind != "api" and (window is not None or cap is not None):
        raise ValidationError("context_window and max_output_tokens apply to API profiles only.")
    if window is None:
        return
    info = gpt_windows.declared_window(None, window, cap)
    if info.budget < gpt_windows.MIN_DECLARED_BUDGET:
        reserve = cap or gpt_windows.OUTPUT_RESERVE
        raise ValidationError(
            f"A context window of {window} tokens leaves too little room for the prompt: {info.budget} "
            f"tokens once {reserve} are kept for the reply, and at least {gpt_windows.MIN_DECLARED_BUDGET} "
            "are needed. Lower max_output_tokens or raise context_window.")


def _validate_health_url(profile: Profile) -> None:
    if not profile.health_url:
        return
    if profile.kind != "api":
        raise ValidationError("health_url applies to API profiles only.")
    try:
        net_scope.validate_health_url(profile.health_url, profile.base_url)
    except net_scope.InvalidUpstreamURL as exc:
        raise ValidationError(str(exc)) from exc


def _validate_concurrency(profile: Profile) -> None:
    """The subagent share has to leave the main agent at least one slot, or it
    would not be a share."""
    limit, subagents = profile.max_concurrency, profile.background_max_concurrency
    if profile.kind not in CONCURRENCY_KINDS and (limit is not None or subagents is not None):
        raise ValidationError("max_concurrency and background_max_concurrency apply to API and Codex profiles only.")
    if subagents is not None and (limit is None or subagents >= limit):
        raise ValidationError(
            "background_max_concurrency must be lower than max_concurrency, so subagents alone "
            "can never fill every slot.")


def _validate_base_url(base_url: str, kind: str = "api") -> None:
    """Delegates to net_scope, which upstream.py reads too — the rule that
    decides what is saved and the rule that decides what is sent must be the
    same one, or a Profile is accepted and then refused at send time. Plain
    http is for API profiles only; the Codex bridge is https-only."""
    try:
        net_scope.validate(base_url, allow_http=(kind == "api"))
    except net_scope.InvalidUpstreamURL as exc:
        raise ValidationError(str(exc)) from exc


# Directories a Profile is allowed to name. Both are created by cli.py under
# this tool's own app directory, and delete_profile() removes codex_home
# outright — so an unconstrained value here is a request to recursively
# delete a directory of someone's choosing. The roots come from config.py so
# the code that CREATES them and the code that VALIDATES them cannot drift.
def _validate_isolated_dir(value, field: str, root) -> None:
    from pathlib import Path
    if value is None:
        return
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} must be a non-empty path, or null.")
    # resolve() both sides: a symlink or a ".." segment must not be able to
    # escape the root, and the root itself may be a symlink on some setups.
    try:
        candidate = Path(value).expanduser().resolve()
        resolved_root = root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValidationError(f"{field} is not a usable path: {exc}") from None
    if candidate != resolved_root and resolved_root not in candidate.parents:
        raise ValidationError(f"{field} must be inside {root}.")


def _validate_field_types(**changes) -> None:
    """Type- and range-checks every field a caller may set.

    This is not defensive nicety. `config.py`'s load_pool() coerces on read —
    `int(p["priority"])`, `float(p["switch_threshold"])` — so a value that is
    merely SAVED without checking becomes an exception on the next load, and
    load_pool() is called by every API handler, the proxy path, and the very
    request that would fix it. One bad PATCH could leave the daemon unable to
    start until someone hand-edited config.json.
    """
    from .openai_models import VALID_REASONING_EFFORTS

    def _num(key, *, kind, minimum=None, maximum=None, allow_none=False):
        if key not in changes:
            return
        value = changes[key]
        if value is None:
            if allow_none:
                return
            raise ValidationError(f"{key} cannot be null.")
        # bool is an int subclass; accepting True as a priority of 1 would be
        # a silent, confusing success.
        if isinstance(value, bool) or not isinstance(value, kind):
            wanted = ("a number" if isinstance(kind, tuple)
                      else {"int": "a whole number", "str": "text"}.get(kind.__name__, kind.__name__))
            raise ValidationError(f"{key} must be {wanted}, got {type(value).__name__}.")
        if minimum is not None and value < minimum:
            raise ValidationError(f"{key} must be at least {minimum}.")
        if maximum is not None and value > maximum:
            raise ValidationError(f"{key} must be at most {maximum}.")

    _num("priority", kind=int, minimum=1)
    _num("switch_threshold", kind=(int, float), minimum=0, maximum=100)
    _num("token_threshold", kind=int, minimum=0, allow_none=True)
    _num("monthly_budget_cap", kind=(int, float), minimum=0, allow_none=True)
    _num("context_window", kind=int, minimum=1, allow_none=True)
    _num("max_output_tokens", kind=int, minimum=1, allow_none=True)
    _num("max_concurrency", kind=int, minimum=1, allow_none=True)
    _num("background_max_concurrency", kind=int, minimum=1, allow_none=True)
    _num("token_expires_at", kind=int, minimum=0, allow_none=True)

    for key in ("enabled", "automatic", "forced_for_subagents", "leave_on_fable_limit"):
        if key in changes and not isinstance(changes[key], bool):
            raise ValidationError(f"{key} must be true or false.")

    for key in ("name", "kind", "auth_mode"):
        if key in changes and not isinstance(changes[key], str):
            raise ValidationError(f"{key} must be a string.")

    for key in ("base_url", "default_model", "force_model", "tag_color", "plan", "codex_model", "health_url"):
        if key in changes and changes[key] is not None and not isinstance(changes[key], str):
            raise ValidationError(f"{key} must be a string, or null.")

    effort = changes.get("codex_reasoning_effort")
    if effort is not None and effort not in VALID_REASONING_EFFORTS:
        raise ValidationError(
            f"codex_reasoning_effort must be one of {list(VALID_REASONING_EFFORTS)}.")

    claude_root, codex_root = config_module.accounts_roots()
    _validate_isolated_dir(changes.get("claude_config_dir"), "claude_config_dir", claude_root)
    _validate_isolated_dir(changes.get("codex_home"), "codex_home", codex_root)


def list_profiles() -> list[Profile]:
    return load_pool().profiles


def find_by_account_uuid(account_uuid: str, *, kind: str) -> Optional[Profile]:
    """Dedup key for OAuth Profiles: re-importing or re-running
    `add-account` for an already-added account must update its credential
    rather than create a duplicate row. Scoped by kind, so one kind's login
    never overwrites another kind's Profile that stores the same id."""
    return next((p for p in load_pool().profiles if p.account_uuid == account_uuid and p.kind == kind), None)


def _save_credential(profile_id: str, stored: str) -> None:
    try:
        secret_store.set_token(profile_id, stored)
    except Exception as exc:
        raise ProfileRepositoryError(f"Could not store credential in Keychain: {exc}") from exc


def _checked_credential(credential) -> str:
    """A pasted token or key as it is stored: stripped, and refused when no
    request could carry it."""
    credential = credential.strip() if isinstance(credential, str) else ""
    if len(credential) < 8:
        raise ValidationError("Credential looks too short — paste the complete token/key.")
    _check_stored_credential(credential)
    return credential


def _check_stored_credential(stored: str) -> None:
    problem = credential_text.stored_problem(stored)
    if problem:
        raise ValidationError(f"Not saved: {problem}.")


def update_credential(profile_id: str, credential: str, *, refresh_token: Optional[str] = None,
                       expires_at: Optional[int] = None) -> None:
    credential = _checked_credential(credential)

    # refresh_token/expires_at are passed only for an OAuth credential that
    # came with them (CLI `add-account`, "Import current login"). A manually
    # pasted token or API key leaves both None, and encode() then stores a
    # plain string.
    stored = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
        access_token=credential, refresh_token=refresh_token, expires_at=expires_at))
    _save_credential(profile_id, stored)

    # Stamp credential_updated_at so the running daemon's Gateway — separate
    # in-memory state, possibly in another process — notices the fresh
    # credential and clears a stuck AUTH_INVALID state. recover_expired_
    # cooldowns only handles time-based recovery, not this.
    with CONFIG_LOCK:
        pool = load_pool()
        existing = pool.get(profile_id)
        name = existing.name if existing else profile_id
        if existing is not None:
            updated = replace(existing, credential_updated_at=datetime.now(timezone.utc).isoformat())
            pool.profiles = [updated if p.id == profile_id else p for p in pool.profiles]
            save_pool(pool)

    activity.record("config", f"{name} credential refreshed")


def _stamp_credential_updated_at(profile_id: str) -> None:
    """Shared by update_credential() and update_credential_raw(): both need
    the same Profile.credential_updated_at signal that gateway.py's
    _sync_snapshot reads, whichever module owns the encoding."""
    with CONFIG_LOCK:
        pool = load_pool()
        existing = pool.get(profile_id)
        if existing is not None:
            updated = replace(existing, credential_updated_at=datetime.now(timezone.utc).isoformat())
            pool.profiles = [updated if p.id == profile_id else p for p in pool.profiles]
            save_pool(pool)


def update_credential_raw(profile_id: str, encoded_blob: str) -> None:
    """Stores an ALREADY-encoded credential blob as-is, for a kind whose own
    module owns the encoding (openai_credential.py for a codex Profile).
    update_credential() instead re-encodes through oauth_credential.py's
    Anthropic-specific shape.

    Skips update_credential()'s length check: a JSON blob's length says
    nothing about the credential inside it."""
    _save_credential(profile_id, encoded_blob)
    _stamp_credential_updated_at(profile_id)


def create_profile(
    *,
    name: str,
    kind: str,
    credential: str,
    base_url: Optional[str] = None,
    auth_mode: str = "api_key",
    priority: Optional[int] = None,
    switch_threshold: float = 98.0,
    # Defaults to True because no add-profile flow exposes a way to turn it
    # on, so a False default would leave a new Profile permanently invisible
    # to Rotation. Pass False only for a deliberate manual-pin-only account.
    automatic: bool = True,
    default_model: Optional[str] = None,
    force_model: Optional[str] = None,
    monthly_budget_cap: Optional[float] = None,
    context_window: Optional[int] = None,
    max_output_tokens: Optional[int] = None,
    health_url: Optional[str] = None,
    max_concurrency: Optional[int] = None,
    background_max_concurrency: Optional[int] = None,
    token_threshold: Optional[int] = None,
    tag_color: Optional[str] = None,
    account_uuid: Optional[str] = None,
    plan: Optional[str] = None,
    refresh_token: Optional[str] = None,
    expires_at: Optional[int] = None,
    claude_config_dir: Optional[str] = None,
    codex_home: Optional[str] = None,
    codex_model: Optional[str] = None,
    codex_reasoning_effort: Optional[str] = None,
    forced_for_subagents: bool = False,
    leave_on_fable_limit: bool = False,
    token_expires_at: Optional[int] = None,
    credential_already_encoded: bool = False,
) -> Profile:
    _validate(name, kind, base_url, auth_mode, tag_color)
    codex_reasoning_effort = upgrade_reasoning_effort(codex_reasoning_effort)
    _validate_effort_for_kind(kind, codex_reasoning_effort)
    # Same reachable-from-HTTP surface as update_profile: POST /api/profiles
    # hands this a decoded JSON body. `priority` is excluded because None is
    # legitimate here and means "compute the next free slot" just below.
    _validate_field_types(
        switch_threshold=switch_threshold, token_threshold=token_threshold,
        monthly_budget_cap=monthly_budget_cap, context_window=context_window,
        max_output_tokens=max_output_tokens, health_url=health_url, automatic=automatic,
        max_concurrency=max_concurrency, background_max_concurrency=background_max_concurrency,
        default_model=default_model, force_model=force_model, tag_color=tag_color, plan=plan,
        codex_model=codex_model, codex_reasoning_effort=codex_reasoning_effort,
        claude_config_dir=claude_config_dir, codex_home=codex_home,
        forced_for_subagents=forced_for_subagents, leave_on_fable_limit=leave_on_fable_limit,
    )
    if priority is not None:
        _validate_field_types(priority=priority)
    if credential_already_encoded:
        _check_stored_credential(credential)
    else:
        credential = _checked_credential(credential)
    if priority is None:
        # Slot a new Profile in after the existing ones. Without this, a
        # caller that computes no priority would tie with whatever already
        # held the top slot. The Dashboard's Add-Profile form computes the
        # same next-free-slot value client-side.
        existing = load_pool().profiles
        priority = max((p.priority for p in existing), default=0) + 1
    if kind == "oauth" and not account_uuid:
        raise ValidationError(
            "OAuth profiles need account_uuid — it's what lets the proxy rewrite "
            "metadata.user_id so Anthropic accepts the swapped-in credential. See "
            "proxy.py's module docstring for how it's used."
        )

    profile = Profile(
        id=_new_id(),
        name=name.strip(),
        kind=kind,
        base_url=base_url,
        auth_mode=auth_mode,
        priority=priority,
        switch_threshold=switch_threshold,
        automatic=automatic,
        default_model=default_model,
        force_model=force_model,
        monthly_budget_cap=monthly_budget_cap,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        health_url=health_url,
        max_concurrency=max_concurrency,
        background_max_concurrency=background_max_concurrency,
        token_threshold=token_threshold,
        tag_color=tag_color,
        account_uuid=account_uuid,
        plan=plan,
        claude_config_dir=claude_config_dir,
        codex_home=codex_home,
        codex_model=codex_model,
        codex_reasoning_effort=codex_reasoning_effort,
        forced_for_subagents=forced_for_subagents,
        leave_on_fable_limit=leave_on_fable_limit,
        token_expires_at=token_expires_at if kind == "oauth" else None,
    )
    _validate_server_limits(profile)
    _validate_health_url(profile)
    _validate_concurrency(profile)

    if credential_already_encoded:
        # A codex-kind (chatgpt_subscription) credential, already encoded by
        # openai_credential.encode(). That is not the Anthropic-shaped
        # oauth_credential blob below; re-encoding it would wrap a JSON
        # string inside another one and break every future decode.
        stored_credential = credential
    else:
        # refresh_token/expires_at are passed only for an OAuth credential
        # that came with them (CLI `add-account`, "Import current login"). A
        # manually pasted token leaves both None and is stored as a plain
        # string.
        stored_credential = oauth_credential.encode(oauth_credential.StoredOAuthCredential(
            access_token=credential, refresh_token=refresh_token, expires_at=expires_at))

    # Keychain first, config second. If the process dies between the two,
    # an orphaned Keychain entry with no config row is harmless, whereas a
    # config row pointing at a credential that was never written would let
    # the Router select a Profile with no secret behind it.
    _save_credential(profile.id, stored_credential)

    with CONFIG_LOCK:
        pool = load_pool()
        released: list[Profile] = []
        if profile.forced_for_subagents:
            try:
                pool.profiles, released = _claim_forced_subagents(pool.profiles, profile)
            except ValidationError:
                secret_store.delete_token(profile.id)
                raise
        pool.profiles.append(profile)
        try:
            save_pool(pool)
        except Exception as exc:
            secret_store.delete_token(profile.id)
            raise ProfileRepositoryError(f"Could not save profile metadata, rolled back Keychain entry: {exc}") from exc

    activity.record("config", f"{profile.name} added", meta=f"kind={profile.kind}")
    _record_released_forced_subagents(released, profile)
    return profile


def upsert_oauth_profile(*, name: str, account_uuid: str, credential: str, plan: Optional[str] = None,
                          refresh_token: Optional[str] = None, expires_at: Optional[int] = None,
                          claude_config_dir: Optional[str] = None) -> tuple[Profile, bool]:
    """The single dedup-and-upsert path every OAuth-adding flow shares (CLI
    `add-account`, "Import current login"): create a new Profile for this
    account_uuid, or, if one is already registered, refresh its credential
    and keep its plan and claude_config_dir current.

    Returns (profile, reused). reused=True means an existing Profile was
    refreshed in place, not that anything new was added."""
    existing = find_by_account_uuid(account_uuid, kind="oauth")
    if existing is not None:
        update_credential(existing.id, credential, refresh_token=refresh_token, expires_at=expires_at)
        changes = {k: v for k, v in {"plan": plan, "claude_config_dir": claude_config_dir}.items() if v is not None}
        if existing.token_expires_at is not None:
            # A full login replaced a long-lived setup-token token.
            changes["token_expires_at"] = None
        updated = update_profile(existing.id, **changes) if changes else existing
        _retire_replaced_login_dirs(existing, updated)
        return updated, True

    profile = create_profile(name=name, kind="oauth", credential=credential, account_uuid=account_uuid,
                              plan=plan, refresh_token=refresh_token, expires_at=expires_at,
                              claude_config_dir=claude_config_dir)
    return profile, False


def upsert_codex_profile(*, name: str, account_id: str, encoded_credential: str,
                          plan: Optional[str] = None, codex_home: Optional[str] = None) -> tuple[Profile, bool]:
    """The codex-kind analogue of upsert_oauth_profile(): same
    create-or-refresh-in-place shape, matched among ChatGPT-subscription
    Profiles only, by workspace AND user (openai_credential.subscription_key):
    every member of one workspace shares its account_id. Profile.account_uuid
    holds that match key; the ChatGPT-Account-ID header still comes from the
    credential's own account_id.

    encoded_credential must already be openai_credential.encode()'s output;
    this function stores it as-is rather than building the blob."""
    _check_stored_credential(encoded_credential)
    cred = openai_credential.decode(encoded_credential)
    key = openai_credential.subscription_key(account_id, cred.id_token)
    subscriptions = [p for p in load_pool().profiles if p.kind == "codex" and p.auth_mode == "chatgpt_subscription"]
    existing = next((p for p in subscriptions if p.account_uuid == key), None)
    if existing is None and key != account_id:
        # A row saved before the user was part of the key holds the bare
        # workspace id: it may be a teammate's, so reuse it only when it
        # provably belongs to this user.
        existing = next((p for p in subscriptions
                         if p.account_uuid == account_id and _same_chatgpt_user(p, cred)), None)
    if existing is not None:
        update_credential_raw(existing.id, encoded_credential)
        changes = {k: v for k, v in {"plan": plan, "codex_home": codex_home}.items() if v is not None}
        updated = update_profile(existing.id, **changes) if changes else existing
        if updated.account_uuid != key:
            updated = _set_account_uuid(existing.id, key)
        _retire_replaced_login_dirs(existing, updated)
        return updated, True

    profile = create_profile(name=name, kind="codex", credential=encoded_credential,
                              auth_mode="chatgpt_subscription", account_uuid=key,
                              plan=plan, codex_home=codex_home, credential_already_encoded=True)
    return profile, False


def upsert_grok_profile(*, name: str, user_id: str, encoded_credential: str,
                        plan: Optional[str] = None) -> tuple[Profile, bool]:
    """The grok-kind analogue of upsert_codex_profile(), deduped on the xAI
    user id scoped to kind grok, so an identifier that happens to equal a
    Claude or ChatGPT account id can never overwrite that account's credential."""
    _check_stored_credential(encoded_credential)
    existing = find_by_account_uuid(user_id, kind="grok")
    if existing is not None:
        update_credential_raw(existing.id, encoded_credential)
        if plan is not None and plan != existing.plan:
            return update_profile(existing.id, plan=plan), True
        return existing, True
    profile = create_profile(name=name, kind="grok", credential=encoded_credential,
                             auth_mode="grok_subscription", account_uuid=user_id,
                             plan=plan, credential_already_encoded=True)
    return profile, False


def _same_chatgpt_user(p: Profile, cred: openai_credential.StoredOpenAICredential) -> bool:
    """Whether a legacy workspace-keyed row is this login's user: by the user
    id in its stored id_token, else by email (stored claim or the default
    name add-codex-account gave it)."""
    try:
        stored = openai_credential.decode(secret_store.get_token(p.id))
    except Exception:  # noqa: BLE001 - unreadable means uncorroborated, so a new row
        return False
    stored_token = stored.id_token or ""
    new_token = cred.id_token or ""
    stored_user = openai_credential.chatgpt_user_id(stored_token)
    if stored_user:
        return stored_user == openai_credential.chatgpt_user_id(new_token)
    email = (openai_credential.chatgpt_email(new_token) or "").lower()
    return bool(email) and email in ((openai_credential.chatgpt_email(stored_token) or "").lower(), p.name.lower())


def _set_account_uuid(profile_id: str, account_uuid: str) -> Profile:
    """Not an update_profile() field: the match key is set by a login, never
    edited from the Dashboard."""
    with CONFIG_LOCK:
        pool = load_pool()
        updated = replace(pool.get(profile_id), account_uuid=account_uuid)
        pool.profiles = [updated if p.id == profile_id else p for p in pool.profiles]
        save_pool(pool)
    return updated


def _claim_forced_subagents(others: list[Profile], claimant: Profile) -> tuple[list[Profile], list[Profile]]:
    """Make `claimant` the one forced-subagent Profile, given every OTHER Profile.

    "Every subagent goes here" has no meaning if two Profiles claim it. An
    ENABLED holder is refused rather than silently demoted — it is routing
    subagents right now, so the message names it and the user decides. A
    DISABLED holder routes nothing, so refusing would only send the user off
    to edit an account they already turned off; its mark moves to the claimant.

    Returns (others with any released holder cleared, the released holders)."""
    holder = next((p for p in others if p.forced_for_subagents and p.enabled), None)
    if holder is not None:
        raise ValidationError(
            f"{holder.name} is already the forced subagent profile. "
            "Turn it off there first — only one profile can hold it.")
    released = [p for p in others if p.forced_for_subagents]
    cleared = [replace(p, forced_for_subagents=False) if p.forced_for_subagents else p for p in others]
    return cleared, released


def _record_released_forced_subagents(released: list[Profile], claimant: Profile) -> None:
    for p in released:
        activity.record("config", f"{p.name} no longer forced in subagents",
                        meta=f"moved to {claimant.name} (it was disabled)")


def update_profile(profile_id: str, **changes) -> Profile:
    allowed = {
        "name", "priority", "switch_threshold", "enabled", "automatic",
        "default_model", "force_model", "monthly_budget_cap", "token_threshold", "tag_color", "base_url", "auth_mode", "plan",
        "context_window", "max_output_tokens", "health_url",
        "max_concurrency", "background_max_concurrency",
        "claude_config_dir", "codex_home", "codex_model", "codex_reasoning_effort",
        "forced_for_subagents", "leave_on_fable_limit", "token_expires_at",
    }
    unknown = set(changes) - allowed
    if unknown:
        raise ValidationError(f"Cannot change fields: {sorted(unknown)}")
    if "codex_reasoning_effort" in changes:
        # A retired value from an older dashboard or export means its
        # current equivalent (issue #8), not a validation error.
        changes["codex_reasoning_effort"] = upgrade_reasoning_effort(changes["codex_reasoning_effort"])
    _validate_field_types(**changes)

    with CONFIG_LOCK:
        pool = load_pool()
        existing = pool.get(profile_id)
        if existing is None:
            raise ProfileRepositoryError(f"No profile with id {profile_id!r}.")
        # The stored credential belongs to the auth_mode it was saved with. A
        # subscription login switched to "api_key" would be sent, with a new
        # base_url, to whatever host that names, so only an api-kind Profile
        # (whose modes are two ways of sending the same key) may change it.
        if (existing.kind != "api" and "auth_mode" in changes
                and changes["auth_mode"] != existing.auth_mode):
            raise ValidationError(
                f"A {existing.kind} Profile's auth_mode cannot be changed; "
                "add a new Profile for the other sign-in method.")

        updated = replace(existing, **changes)
        _validate(updated.name, updated.kind, updated.base_url, updated.auth_mode, updated.tag_color)
        _validate_effort_for_kind(updated.kind, updated.codex_reasoning_effort)
        _validate_server_limits(updated)
        _validate_health_url(updated)
        _validate_concurrency(updated)
        released: list[Profile] = []
        if updated.forced_for_subagents:
            others, released = _claim_forced_subagents(
                [p for p in pool.profiles if p.id != profile_id], updated)
            by_id = {p.id: p for p in others}
            pool.profiles = [updated if p.id == profile_id else by_id[p.id] for p in pool.profiles]
        else:
            pool.profiles = [updated if p.id == profile_id else p for p in pool.profiles]
        save_pool(pool)

    changed = ", ".join(f"{k}={_server_of(v) if k in ('base_url', 'health_url') and v else v}" for k, v in changes.items())
    activity.record("config", f"{updated.name} updated", meta=changed)
    _record_released_forced_subagents(released, updated)
    return updated


def _server_of(url: str) -> str:
    """A base_url or health_url as Activity shows it. An address can carry a
    key in its path, and an Activity-only export is not encrypted."""
    parts = urlsplit(url)
    server = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"
    return server if url.rstrip("/") == server else f"{server}/…"


def _renumber_priorities_sequentially(profiles: list[Profile]) -> list[Profile]:
    """Reassigns 1..N with no gaps, preserving each Profile's relative rank
    via a stable sort on the old priority. Only `.priority` changes; the
    list's own order is untouched.

    Without this, deleting a non-last Profile leaves a gap (1,2,3,5) that
    create_profile()'s max(priorities)+1 never reclaims."""
    by_old_priority = sorted(profiles, key=lambda p: p.priority)
    new_priority_by_id = {p.id: rank for rank, p in enumerate(by_old_priority, start=1)}
    return [replace(p, priority=new_priority_by_id[p.id]) for p in profiles]


def delete_profile(profile_id: str) -> None:
    with CONFIG_LOCK:
        pool = load_pool()
        existing = pool.get(profile_id)
        if existing is None:
            raise ProfileRepositoryError(f"No profile with id {profile_id!r}.")
        pool.profiles = _renumber_priorities_sequentially(
            [p for p in pool.profiles if p.id != profile_id])
        save_pool(pool)
    # Credential deleted last: if the process dies right after save_pool,
    # an orphaned Keychain entry is harmless, whereas a config row
    # referencing a missing secret is not.
    secret_store.delete_token(profile_id)
    unsaved_credentials.forget(profile_id)
    _remove_isolated_login_artifacts(existing)
    activity.record("config", f"{existing.name} removed")


def _remove_isolated_login_artifacts(p: Profile) -> None:
    """Removes the per-account login directories a Profile owned, and the
    Keychain entry Claude Code wrote inside its isolated one.

    Both `add-account` and `add-codex-account` create a directory holding a
    LIVE refresh token — `.credentials.json` (or a directory-derived Keychain
    entry) for Claude, `auth.json` for Codex. Only `codex_home` used to be
    cleaned up here, so removing a Claude account from the Dashboard left its
    refresh token on disk and in the Keychain with nothing referencing it. Only
    `purge` cleaned those, which is not where most accounts get removed.

    Best-effort throughout: the Profile is already gone from config by this
    point, and failing to tidy up must not turn a completed delete into an
    error. Both paths are validated to live under this tool's own accounts
    roots when they are set (see _validate_isolated_dir)."""
    import shutil as _shutil

    # Re-checked here, not only on write: config.json is hand-editable and
    # load_pool() reads these paths back as-is, so a stored value is not proof
    # it still lies under our own roots. Outside them, nothing is deleted.
    claude_root, codex_root = config_module.accounts_roots()
    owned = {}
    for directory, field, root in ((p.codex_home, "codex_home", codex_root),
                                   (p.claude_config_dir, "claude_config_dir", claude_root)):
        if not directory:
            continue
        try:
            _validate_isolated_dir(directory, field, root)
        except ValidationError:
            continue
        owned[field] = directory
        _shutil.rmtree(directory, ignore_errors=True)
    if owned.get("claude_config_dir"):
        try:
            from . import anthropic_oauth
            anthropic_oauth.remove_isolated_logins([p.claude_config_dir])
        except Exception:
            pass


def _retire_replaced_login_dirs(before: Profile, after: Profile) -> None:
    """Removes the login directory a re-added account just stopped using.

    Re-adding an account already in the Pool logs in again under a fresh
    directory and repoints the Profile at it. The old directory still holds a
    LIVE refresh token that nothing references any more, so it is cleaned up
    exactly as delete_profile() would clean it."""
    stale = replace(
        before,
        codex_home=before.codex_home if before.codex_home != after.codex_home else None,
        claude_config_dir=(before.claude_config_dir
                           if before.claude_config_dir != after.claude_config_dir else None),
    )
    if stale.codex_home or stale.claude_config_dir:
        _remove_isolated_login_artifacts(stale)


def reset_all_profiles() -> int:
    """The Settings page's danger-zone action. Deletes every Profile's
    Keychain credential and clears the Pool. Never touches
    shared_claude_dir or ~/.claude."""
    with CONFIG_LOCK:
        pool = load_pool()
        count = len(pool.profiles)
        removed = list(pool.profiles)
        pool.profiles = []
        save_pool(pool)
    # Credentials deleted last, as delete_profile does: a save that fails
    # leaves every account with its login. One that cannot be deleted does not
    # keep the others: no account names them any more, so no second reset would.
    failed = None
    for p in removed:
        try:
            secret_store.delete_token(p.id)
        except Exception as exc:  # noqa: BLE001 - raised below
            failed = exc
        unsaved_credentials.forget(p.id)
    # Same cleanup delete_profile does, for the same reason: each isolated
    # login directory holds a live refresh token, and "remove everything"
    # that leaves credentials behind has not removed everything.
    for p in removed:
        _remove_isolated_login_artifacts(p)
    activity.record("config", f"All {count} profile(s) removed (reset)")
    if failed is not None:
        raise failed
    return count
