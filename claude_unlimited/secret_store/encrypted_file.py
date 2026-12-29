"""The encrypted-file store: where the Linux backend keeps credentials once
the user has chosen it, for a machine whose Secret Service cannot store
anything (a server, an SSH session with no desktop keyring). Only
linux_secretservice.py uses this module — see
docs/adr/0012-encrypted-file-secret-store-on-linux.md.

The on-disk shape is the one windows_dpapi.py uses: one file per Profile
under ~/.claude-unlimited/secrets/, here holding a Fernet token (AES-128-CBC
with HMAC-SHA256, from `cryptography`). The key is a sibling file. The
directory is created 0700 and every file 0600; nothing is written first and
narrowed afterwards.

That keeps a credential out of plain text and away from other users. It does
not keep it from a process running as the same user, which can read the key.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from .. import config

KEY_NAME = "fernet.key"
SUFFIX = ".fernet"


class FileStoreError(RuntimeError):
    pass


def directory() -> Path:
    # Resolved per call, like config.accounts_roots(), so redirecting APP_DIR
    # redirects this too.
    return config.APP_DIR / "secrets"


def _path_for(profile_id: str) -> Path:
    # profile_id is always a secrets.token_hex(8) value (profiles.py._new_id),
    # the same assumption windows_dpapi.py builds its paths on.
    return directory() / f"{profile_id}{SUFFIX}"


def is_on() -> bool:
    """Whether the user chose this store on this machine. The key is the
    record of that choice: turn_on() creates it and nothing else does. It is
    not a Setting, because those travel to other machines in an export."""
    return (directory() / KEY_NAME).exists()


def turn_on() -> None:
    config.ensure_app_dir()
    try:
        directory().mkdir(mode=0o700)
    except FileExistsError:
        pass
    _refuse_shared_directory()
    key_path = directory() / KEY_NAME
    tmp = _write_private(key_path, Fernet.generate_key())
    try:
        # link, not replace: it fails when a key exists, and stored
        # credentials can only be read with the key they were saved under.
        os.link(tmp, key_path)
    except FileExistsError:
        pass
    finally:
        os.unlink(tmp)
    check()


def check() -> None:
    """Raises when a credential saved now could not be read back, or could be
    read by another user."""
    _refuse_shared_directory()
    _fernet()


def _refuse_shared_directory() -> None:
    found = directory().lstat()   # of the entry itself: a link would answer for the place it points to
    if not stat.S_ISDIR(found.st_mode):
        raise FileStoreError(
            f"{directory()} is not a directory. Move it away, then try again.")
    if found.st_uid != os.geteuid():
        raise FileStoreError(
            f"{directory()} belongs to another user (uid {found.st_uid}). Move it away, then try again.")
    mode = stat.S_IMODE(found.st_mode)
    if mode & 0o077:
        raise FileStoreError(
            f"{directory()} is open to other users (mode {mode:04o}). "
            f"Close it with `chmod 700 {directory()}`, then try again.")


def _write_private(path: Path, data: bytes) -> str:
    """Writes `data` to a new temp file beside `path` and returns its name.
    mkstemp creates the file 0600, so no other user can open it at any
    point."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        os.unlink(tmp)
        raise
    return tmp


def _fernet() -> Fernet:
    try:
        return Fernet((directory() / KEY_NAME).read_bytes())
    except (OSError, ValueError) as exc:
        raise FileStoreError(f"The key in {directory()} cannot be read: {exc}") from None


def save(profile_id: str, token: str) -> None:
    path = _path_for(profile_id)
    os.replace(_write_private(path, _fernet().encrypt(token.encode("utf-8"))), path)


def load(profile_id: str) -> Optional[str]:
    """The stored credential, or None when this store holds none for the Profile."""
    try:
        blob = _path_for(profile_id).read_bytes()
    except FileNotFoundError:
        return None
    try:
        return _fernet().decrypt(blob).decode("utf-8")
    except InvalidToken:
        raise FileStoreError(
            f"The stored credential for profile {profile_id!r} does not decrypt with the key in "
            f"{directory()}: the key was replaced or the file is damaged. Reconnect the account."
        ) from None


def delete(profile_id: str) -> None:
    _path_for(profile_id).unlink(missing_ok=True)
