"""Export/Import bundles.

`cryptography` is the single exception to the dependency-free-backend rule,
and its use is confined to this file and secret_store/encrypted_file.py. A
bundle containing Profiles (and therefore credentials) is ALWAYS
passphrase-encrypted; Settings- or Activity-only bundles are plain JSON,
since they hold no secrets.

Two-step by design: import_bundle() only parses and never writes, so the
caller can preview the result and then call apply_import() explicitly. A bad
passphrase or a stale file therefore cannot silently mutate local state.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from . import activity as activity_module
from . import credential_text
from . import oauth_credential, openai_credential, secret_store, unsaved_credentials
from .profiles import _same_chatgpt_user, update_credential_raw, validate_auth_mode
from .config import CONFIG_LOCK, Profile, load_pool, normalize_forced_subagents, normalize_server_limits, save_pool

BUNDLE_VERSION = 1
PBKDF2_ITERATIONS = 600_000  # OWASP 2023 recommendation floor for PBKDF2-HMAC-SHA256


class ExportImportError(RuntimeError):
    pass


class WrongPassphraseError(ExportImportError):
    pass


def _derive_key(passphrase: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))


@dataclass(frozen=True)
class ExportedProfile:
    name: str
    kind: str
    base_url: Optional[str]
    auth_mode: str
    priority: int
    switch_threshold: float
    enabled: bool
    automatic: bool
    default_model: Optional[str]
    force_model: Optional[str]
    monthly_budget_cap: Optional[float]
    token_threshold: Optional[int]
    tag_color: Optional[str]
    account_uuid: Optional[str]
    credential: str  # the one place a secret is ever put in a serializable structure
    # The account's tier ("max"/"pro"), which only the add-account and
    # import-login flows ever discover. Nothing recomputes it for an oauth
    # Profile afterwards, so leaving it out of the bundle meant a restored
    # account showed no tier in the Dashboard forever.
    plan: Optional[str] = None
    # codex_home is deliberately NOT exported: it is a local path from the
    # one-time `codex login` handshake, meaningless on another machine, and
    # the credential that a re-import actually needs is already carried
    # above.
    codex_model: Optional[str] = None
    codex_reasoning_effort: Optional[str] = None
    # "Every subagent goes here". Defaulted so bundles written before the
    # field existed still import.
    forced_for_subagents: bool = False
    # "Leave when Fable is spent". Same reason for the default.
    leave_on_fable_limit: bool = False
    # Expiry of a `claude setup-token` token (epoch ms); None otherwise.
    token_expires_at: Optional[int] = None
    # The model server's limits (api kind). Defaulted so older bundles import.
    context_window: Optional[int] = None
    max_output_tokens: Optional[int] = None
    health_url: Optional[str] = None
    max_concurrency: Optional[int] = None
    background_max_concurrency: Optional[int] = None


def build_export_bundle(
    *,
    include_profiles: bool,
    include_settings: bool,
    include_activity: bool,
    passphrase: Optional[str] = None,
) -> bytes:
    if include_profiles and not passphrase:
        raise ExportImportError("A passphrase is required to export Profiles (credentials never leave in the clear).")

    pool = load_pool()
    payload: dict = {"bundle_version": BUNDLE_VERSION, "exported_at": datetime.now(timezone.utc).isoformat()}

    if include_profiles:
        exported = []
        for p in pool.profiles:
            try:
                cred = secret_store.get_token(p.id)
            except Exception as exc:
                raise ExportImportError(f"Could not read credential for {p.name!r} from Keychain: {exc}") from exc
            # A refreshed login the keystore would not take beats the spent one
            # it still holds. Both encodings name the refresh token alike.
            cred = unsaved_credentials.newer_than(
                p.id, oauth_credential.decode(cred).refresh_token, update_credential_raw) or cred
            exported.append(asdict(ExportedProfile(
                name=p.name, kind=p.kind, base_url=p.base_url, auth_mode=p.auth_mode,
                priority=p.priority, switch_threshold=p.switch_threshold, enabled=p.enabled,
                automatic=p.automatic, default_model=p.default_model, force_model=p.force_model,
                monthly_budget_cap=p.monthly_budget_cap,
                token_threshold=p.token_threshold,
                tag_color=p.tag_color, account_uuid=p.account_uuid, credential=cred,
                plan=p.plan, codex_model=p.codex_model, codex_reasoning_effort=p.codex_reasoning_effort,
                forced_for_subagents=p.forced_for_subagents,
                leave_on_fable_limit=p.leave_on_fable_limit,
                token_expires_at=p.token_expires_at,
                context_window=p.context_window, max_output_tokens=p.max_output_tokens, health_url=p.health_url,
                max_concurrency=p.max_concurrency, background_max_concurrency=p.background_max_concurrency,
            )))
        payload["profiles"] = exported

    if include_settings:
        payload["settings"] = asdict(pool.settings)

    if include_activity:
        payload["activity"] = [asdict(e) for e in activity_module.list_events(limit=activity_module.MAX_EVENTS)]

    if "profiles" in payload:
        # Once a passphrase is required at all, the whole payload is sealed
        # together, so settings and activity can't be read out of an
        # unencrypted sibling section.
        plaintext = json.dumps(payload).encode("utf-8")
        salt = os.urandom(16)
        key = _derive_key(passphrase, salt)
        ciphertext = Fernet(key).encrypt(plaintext)
        envelope = {
            "bundle_version": BUNDLE_VERSION,
            "encrypted": True,
            "kdf": "pbkdf2-sha256",
            "iterations": PBKDF2_ITERATIONS,
            "salt": base64.b64encode(salt).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        }
        return json.dumps(envelope, indent=2).encode("utf-8")

    envelope = {"bundle_version": BUNDLE_VERSION, "encrypted": False, "data": payload}
    return json.dumps(envelope, indent=2).encode("utf-8")


@dataclass(frozen=True)
class ParsedBundle:
    profiles: list  # list[ExportedProfile]-shaped dicts, or [] if not included
    settings: Optional[dict]
    activity: Optional[list]


def import_bundle(data: bytes, passphrase: Optional[str] = None) -> ParsedBundle:
    """Read-only: decrypts and parses, never writes. Raises
    WrongPassphraseError specifically, so the caller can show a clear
    message rather than a generic parse failure."""

    try:
        envelope = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ExportImportError(f"Not a valid export bundle: {exc}") from exc

    if not isinstance(envelope, dict):
        raise ExportImportError("Not a valid export bundle.")
    if envelope.get("bundle_version") != BUNDLE_VERSION:
        raise ExportImportError(f"Unsupported bundle version {envelope.get('bundle_version')!r}.")

    if envelope.get("encrypted"):
        if not passphrase:
            raise ExportImportError("This bundle is encrypted — a passphrase is required.")
        try:
            salt = base64.b64decode(envelope["salt"])
            ciphertext = base64.b64decode(envelope["ciphertext"])
            key = _derive_key(passphrase, salt, int(envelope.get("iterations", PBKDF2_ITERATIONS)))
            plaintext = Fernet(key).decrypt(ciphertext)
        except InvalidToken as exc:
            raise WrongPassphraseError("Wrong passphrase, or the file is corrupted.") from exc
        except (KeyError, ValueError) as exc:
            raise ExportImportError(f"Malformed encrypted bundle: {exc}") from exc
        payload = json.loads(plaintext)
    else:
        payload = envelope.get("data", {})

    if not isinstance(payload, dict):
        raise ExportImportError("Not a valid export bundle.")
    profiles, settings = payload.get("profiles", []), payload.get("settings")
    if not isinstance(profiles, list) or not isinstance(settings, (dict, type(None))):
        raise ExportImportError("Not a valid export bundle.")
    for n, item in enumerate(profiles, start=1):
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("name", "kind", "credential")):
            raise ExportImportError(f"Profile {n} in this bundle has no name, kind or credential.")

    return ParsedBundle(
        profiles=profiles,
        settings=settings,
        activity=payload.get("activity"),
    )


def _save_credential(profile_id: str, item: dict) -> None:
    try:
        secret_store.set_token(profile_id, item["credential"])
    except Exception as exc:
        raise ExportImportError(f"Could not store the credential of {item['name']!r}: {exc}") from exc


def _with_checked_credential(item: dict) -> dict:
    credential = item.get("credential")
    credential = credential.strip() if isinstance(credential, str) else credential
    problem = credential_text.stored_problem(credential)
    if problem:
        raise ExportImportError(f"Profile {item.get('name')!r} in this bundle cannot be imported: {problem}.")
    return {**item, "credential": credential}


def apply_import(
    parsed: ParsedBundle,
    *,
    import_profiles: bool,
    import_settings: bool,
    conflict_strategy: str = "keep_existing",  # "keep_existing" | "use_imported"
) -> dict:
    """Writes. Call only after `parsed` has been previewed and confirmed.

    Never touches Activity: a machine's history is its own, and importing
    another machine's activity log would be meaningless."""

    if conflict_strategy not in ("keep_existing", "use_imported"):
        raise ExportImportError(f"Unknown conflict_strategy {conflict_strategy!r}.")

    result = {"profiles_added": 0, "profiles_updated": 0, "profiles_skipped": 0, "settings_applied": False}

    if import_settings and parsed.settings:
        from .config import Settings, validated_settings_changes

        # Validated, not trusted. A bundle is a file from somewhere else, and
        # settings now carry decisions with real consequences — model_parity
        # picks which model every codex request runs on, which is what Codex
        # quota is spent on (docs/adr/0007). Importing that unchecked would let
        # a bundle silently change someone's spending. Before the Profiles, so
        # that refused settings leave those alone too.
        incoming = {k: v for k, v in parsed.settings.items() if k in Settings.__dataclass_fields__}
        incoming = validated_settings_changes(incoming)
        # Who may connect is this computer's own choice. A bundle from elsewhere
        # must neither lock its owner out nor quietly open the daemon again.
        incoming.pop("only_my_user", None)

    if import_profiles:
        # Every credential is read before the first one is stored, so a bad one
        # leaves nothing half imported.
        incoming_profiles = [_with_checked_credential(item) for item in parsed.profiles]
        # Stored only after every row has passed: a login replaced by a bundle
        # that is then refused is gone.
        credentials = {}
        with CONFIG_LOCK:
            pool = load_pool()
            # Scoped by kind and auth_mode: a Claude login and a ChatGPT one
            # (or a ChatGPT key) can store the same id without being one account.
            by_account = {(p.kind, p.auth_mode, p.account_uuid): p for p in pool.profiles if p.account_uuid}
            for item in incoming_profiles:
                # A bundle is a file from somewhere else, so it gets the same
                # auth_mode rule a create or a PATCH gets: a Grok Profile can
                # only be grok_subscription. Raising rather than dropping the
                # row keeps the import all-or-nothing, so the caller never
                # believes a Profile arrived when it did not.
                try:
                    validate_auth_mode(item.get("kind"), item.get("auth_mode", "api_key"))
                except ValueError as exc:
                    raise ExportImportError(
                        f"Profile {item.get('name')!r} in this bundle cannot be imported: {exc}"
                    ) from exc
                cred = None
                if item.get("kind") == "codex" and item.get("auth_mode") == "chatgpt_subscription" \
                        and isinstance(item.get("credential"), str):
                    # A bundle from before the user was part of the key
                    # carries the bare workspace id; derive the current key.
                    cred = openai_credential.decode(item["credential"])
                    if cred.account_id:
                        item = {**item, "account_uuid": openai_credential.subscription_key(
                            cred.account_id, cred.id_token)}
                key = (item.get("kind"), item.get("auth_mode", "api_key"), item.get("account_uuid"))
                existing = by_account.get(key) if item.get("account_uuid") else None
                if existing is None and cred is not None and cred.account_id \
                        and item.get("account_uuid") != cred.account_id:
                    # The local row may predate the user-scoped key and still
                    # hold the bare workspace id: reuse it only when it
                    # provably belongs to this user, as upsert_codex_profile does.
                    existing = next((p for p in pool.profiles
                                     if p.kind == "codex" and p.auth_mode == "chatgpt_subscription"
                                     and p.account_uuid == cred.account_id and _same_chatgpt_user(p, cred)), None)
                if existing is not None:
                    if conflict_strategy == "keep_existing":
                        result["profiles_skipped"] += 1
                        continue
                    # "Use imported version" means the whole Profile, not
                    # only its credential: every bundle field below is
                    # applied, not just the stored token.
                    credentials[existing.id] = item
                    updated = replace(
                        existing, name=item["name"], base_url=item.get("base_url"),
                        auth_mode=item.get("auth_mode", "api_key"), priority=item.get("priority", 1),
                        switch_threshold=item.get("switch_threshold", 98.0), enabled=item.get("enabled", True),
                        automatic=item.get("automatic", True), default_model=item.get("default_model"),
                        force_model=item.get("force_model"),
                        monthly_budget_cap=item.get("monthly_budget_cap"), token_threshold=item.get("token_threshold"),
                        tag_color=item.get("tag_color"), plan=item.get("plan"),
                        codex_model=item.get("codex_model"), codex_reasoning_effort=item.get("codex_reasoning_effort"),
                        forced_for_subagents=bool(item.get("forced_for_subagents", False)),
                        leave_on_fable_limit=item.get("leave_on_fable_limit") is True,
                        token_expires_at=item.get("token_expires_at") if isinstance(item.get("token_expires_at"), int) else None,
                        context_window=item.get("context_window"), max_output_tokens=item.get("max_output_tokens"),
                        health_url=item.get("health_url"),
                        max_concurrency=item.get("max_concurrency"), background_max_concurrency=item.get("background_max_concurrency"),
                        account_uuid=item.get("account_uuid") or existing.account_uuid,
                    )
                    pool.profiles = [updated if p.id == existing.id else p for p in pool.profiles]
                    result["profiles_updated"] += 1
                    continue

                import secrets as _secrets

                new_profile = Profile(
                    id=_secrets.token_hex(8), name=item["name"], kind=item["kind"], base_url=item.get("base_url"),
                    auth_mode=item.get("auth_mode", "api_key"), priority=item.get("priority", 1),
                    switch_threshold=item.get("switch_threshold", 98.0), enabled=item.get("enabled", True),
                    automatic=item.get("automatic", True), default_model=item.get("default_model"),
                        force_model=item.get("force_model"),
                    monthly_budget_cap=item.get("monthly_budget_cap"), token_threshold=item.get("token_threshold"),
                    tag_color=item.get("tag_color"),
                    account_uuid=item.get("account_uuid"), plan=item.get("plan"),
                    codex_model=item.get("codex_model"), codex_reasoning_effort=item.get("codex_reasoning_effort"),
                    forced_for_subagents=bool(item.get("forced_for_subagents", False)),
                    leave_on_fable_limit=item.get("leave_on_fable_limit") is True,
                        token_expires_at=item.get("token_expires_at") if isinstance(item.get("token_expires_at"), int) else None,
                    context_window=item.get("context_window"), max_output_tokens=item.get("max_output_tokens"),
                    health_url=item.get("health_url"),
                    max_concurrency=item.get("max_concurrency"), background_max_concurrency=item.get("background_max_concurrency"),
                )
                credentials[new_profile.id] = item
                pool.profiles.append(new_profile)
                result["profiles_added"] += 1
            # A bundle can bring a forced-subagent Profile into a pool that
            # already has one; the holder already routing (earlier in the
            # list) keeps it, rather than save_pool() rejecting the import. It
            # can also bring server limits or a health_url no save would take; those are unset.
            pool.profiles = normalize_server_limits(normalize_forced_subagents(pool.profiles))
            for profile_id, item in credentials.items():
                _save_credential(profile_id, item)
            save_pool(pool)

    if import_settings and parsed.settings:
        with CONFIG_LOCK:
            pool = load_pool()
            # Merged onto the current settings, not built fresh from the
            # bundle. Settings(**incoming) reverted every field the bundle did
            # not mention back to its dataclass default — and a bundle exported
            # by a version that predates a field simply has no key for it. So
            # importing an older bundle silently reset the language and
            # notification preferences of whoever imported it. This is also
            # what update_settings() does, and the two should not disagree
            # about what writing settings means.
            pool.settings = replace(pool.settings, **incoming)
            save_pool(pool)
        result["settings_applied"] = True

    activity_module.record("config", "Imported an export bundle", meta=str(result))
    return result
