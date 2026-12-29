"""Refreshed logins the OS keystore would not take, held until it does.

Providers ROTATE the refresh token on every refresh: the one just spent is dead
server-side. If saving its replacement fails (a locked Keychain, a denied
prompt), the keystore still holds the dead one, and the next refresh from it is
refused, so a healthy account would need a new login. The replacement is kept
here, in this process's memory only, and handed back whenever a caller turns up
with the login it replaced; each hand-over also retries the save.

Never written anywhere but the keystore, so a daemon restart before the save
succeeds does lose it. finish() is what a stop calls first: it waits for a
refresh the provider may already have answered, and retries the save. Shared by
both refresh paths: gateway (Claude) and openai_bridge (Codex, Grok).
"""

from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from . import activity

SAVE_RETRY_SECONDS = 60.0
# How long finish() keeps new refreshes from starting. A limit rather than for
# good, because a daemon whose restart fails goes on serving.
PAUSE_SECONDS = 60.0


@dataclass
class _Held:
    blob: str              # the encoded login the keystore should be holding
    replaces: frozenset    # every refresh token it supersedes
    name: str
    retry_at: float


_held: dict[str, _Held] = {}
_lock = threading.Lock()
_save_locks: dict[str, threading.Lock] = {}
_refreshes = threading.Condition()   # guards the two below
_under_way = 0
_paused_until = 0.0


def _saving(profile_id: str) -> threading.Lock:
    """One keystore write at a time per account, so a retry that sat waiting on
    a Keychain prompt can never land on top of a newer login."""
    with _lock:
        return _save_locks.setdefault(profile_id, threading.Lock())


def store(profile_id: str, name: str, spent_refresh_token: str, blob: str, save: Callable[[], None]) -> None:
    """Saves a just-refreshed login with `save()`; when that fails, keeps it
    here in place of the login whose refresh token was just spent."""
    with _saving(profile_id):
        try:
            save()
        except Exception as exc:  # noqa: BLE001 - held instead of lost
            _hold(profile_id, name, spent_refresh_token, blob, exc)
        else:
            forget(profile_id)


def _hold(profile_id: str, name: str, spent_refresh_token: str, blob: str, exc: Exception) -> None:
    with _lock:
        earlier = _held.get(profile_id)
        replaces = {spent_refresh_token}
        if earlier is not None:
            # Refreshed again before the first save worked: the keystore is
            # still on the login the first one replaced.
            replaces |= earlier.replaces
        _held[profile_id] = _Held(blob, frozenset(replaces), name, time.monotonic() + SAVE_RETRY_SECONDS)
    if earlier is not None:
        return   # said once, not on every refresh
    # The exception's type only: its text may carry the command it ran.
    activity.record("error", f"{name} — could not save refreshed credential",
                    meta=f"kept in memory and retrying; unlock the keystore before restarting "
                         f"the daemon, or this account needs a new login ({type(exc.__cause__ or exc).__name__})")
    try:
        from . import notifications
        from .config import load_pool
        notifications.notify_if_enabled(
            "needs_attention", "Claude Unlimited",
            f"{name}: could not save its refreshed login. Unlock your keychain before restarting "
            "Claude Unlimited, or it will need a new login.", load_pool().settings)
    except Exception:  # noqa: BLE001 - a notification must never break a refresh
        pass


def newer_than(profile_id: str, refresh_token: Optional[str],
               save: Callable[[str, str], None]) -> Optional[str]:
    """The held login that supersedes the one just read from the keystore, or
    None. `save(profile_id, blob)` is retried here, at most once a minute."""
    with _lock:
        held = _held.get(profile_id)
        if held is None:
            return None
        if refresh_token not in held.replaces:
            # The keystore moved on: someone signed in again.
            del _held[profile_id]
            return None
        now = time.monotonic()
        due = now >= held.retry_at
        if due:
            held.retry_at = now + SAVE_RETRY_SECONDS
    if not due:
        return held.blob
    with _saving(profile_id):
        with _lock:
            current = _held.get(profile_id)
        if current is not held:   # replaced or saved while waiting for the lock
            return (current or held).blob
        try:
            save(profile_id, held.blob)
        except Exception:  # noqa: BLE001 - still held, tried again later
            return held.blob
        forget(profile_id)
    activity.record("config", f"{held.name} — refreshed credential saved")
    return held.blob


@contextlib.contextmanager
def refreshing():
    """Around everything from the request that renews a login to its save, so
    that finish() can wait for it."""
    global _under_way
    with _refreshes:
        counted = not refreshes_paused()   # else it will not send anything
        _under_way += counted
    try:
        yield
    finally:
        with _refreshes:
            _under_way -= counted
            _refreshes.notify_all()


def refreshes_paused() -> bool:
    """The daemon is about to stop: do not spend a refresh token now."""
    return time.monotonic() < _paused_until


def finish(seconds: float) -> list:
    """Called before the daemon stops. Starts no new refresh, waits for those
    under way and retries every failed save, all within `seconds`. Returns the
    names of the accounts whose login is still only in memory."""
    global _paused_until
    deadline = time.monotonic() + seconds
    with _refreshes:
        _paused_until = deadline + PAUSE_SECONDS
        _refreshes.wait_for(lambda: not _under_way, seconds)
    return save_held(deadline - time.monotonic())


def save_held(seconds: float) -> list:
    """Retries every failed save now. Returns the names of the accounts whose
    login is still only in memory after at most `seconds`: a keystore can sit
    on a prompt for as long as it likes, so the retry has its own thread."""
    with _lock:
        waiting = list(_held)
    if waiting:
        retry = threading.Thread(target=_retry, args=(waiting,), daemon=True, name="save-logins")
        retry.start()
        retry.join(max(0.0, seconds))
    with _lock:
        return sorted(held.name for held in _held.values())


def _retry(profile_ids: list) -> None:
    from . import oauth_credential, profiles
    for profile_id in profile_ids:
        try:
            stored = profiles.secret_store.get_token(profile_id)
        except Exception:  # noqa: BLE001 - still held, tried again later
            continue
        with _lock:
            if profile_id in _held:
                _held[profile_id].retry_at = 0.0
        # Every account kind's encoding names the refresh token alike.
        newer_than(profile_id, oauth_credential.decode(stored).refresh_token, profiles.update_credential_raw)


def forget(profile_id: str) -> None:
    """Nothing is held for this account any more: saved, or deleted."""
    with _lock:
        _held.pop(profile_id, None)


def forget_all() -> None:
    """For tests: nothing held, no stop under way."""
    global _paused_until
    _paused_until = 0.0
    with _lock:
        _held.clear()
