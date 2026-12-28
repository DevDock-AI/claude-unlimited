"""macOS implementation of the secret-store interface, via the `security` CLI.

See docs/adr/0002-pluggable-secret-store-and-daemon-installer.md — this is the
ONLY file that should ever shell out to `security` or know Keychain's shape.
Callers use claude_unlimited.secret_store, never this module directly.
"""

from __future__ import annotations

import contextlib
import fcntl
import re
import secrets
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

SERVICE_PREFIX = "claude-unlimited.oauth"
# `security -i` reads lines of 4096 bytes and takes the rest of a longer one
# for the next command. A piece leaves room for the command around it.
_MAX_LINE = 4000
_MAX_PIECE = 3600
# Main item of a token in several items: prefix, name of the set, number of
# pieces, then the first piece.
_PARTS_PREFIX = "cu-parts:"
_LOCK = threading.Lock()
_TIMEOUT = 60   # seconds; long enough to answer an unlock prompt
_PARTS = re.compile(r"cu-parts:([0-9a-f]{8}):([0-9]{1,3}):")


def _service(profile_id: str) -> str:
    return f"{SERVICE_PREFIX}.{profile_id}"


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _add(profile_id: str, service: str, value: str) -> None:
    """Saves one item with its value on standard input: `ps` shows the command
    line of every process to every account on the machine."""
    failed = subprocess.CalledProcessError(1, ["security", "add-generic-password"])
    # `-U` updates the item in place if it already exists, so no delete step
    # is needed. Deleting first would risk losing the credential entirely if
    # the add then failed (locked Keychain, disk full, permission denial).
    line = f"add-generic-password -U -a {_quoted(profile_id)} -s {_quoted(service)} -w {_quoted(value)}\n"
    if len(line.encode()) > _MAX_LINE or any(c in line[:-1] for c in "\n\r\0"):
        raise failed
    # Its output is dropped: `security` quotes a line it cannot read.
    try:
        _security("-i", line=line)
    except subprocess.CalledProcessError:
        raise failed from None
    # `security -i` ends with 0 even when the add failed, so ask for the item.
    try:
        saved = _find(profile_id, service)
    except subprocess.CalledProcessError:
        saved = None
    if saved != value:
        raise failed


def _find(profile_id: str, service: str) -> str:
    return _security("find-generic-password", "-a", profile_id, "-s", service, "-w").removesuffix("\n")


def _delete(profile_id: str, service: str) -> None:
    with contextlib.suppress(subprocess.CalledProcessError):
        _security("delete-generic-password", "-a", profile_id, "-s", service)


def _pieces(token: str) -> list:
    """The token cut so that each piece fits one line, whatever needs quoting."""
    pieces, current, size = [], [], 0
    for char in token:
        width = len(char.encode()) + (char in '"\\')
        if size + width > _MAX_PIECE:
            pieces.append("".join(current))
            current, size = [], 0
        current.append(char)
        size += width
    return pieces + ["".join(current)]


def _part_services(profile_id: str, stored: str) -> list:
    """The services of the further items a stored value names."""
    match = _PARTS.match(stored)
    if not match:
        return []
    return [f"{_service(profile_id)}.{match[1]}.{i}" for i in range(1, int(match[2]))]


@contextlib.contextmanager
def _one_writer():
    """One save or delete at a time, in this process and next to a CLI command.
    Two at once would leave each other's parts behind."""
    with _LOCK, contextlib.ExitStack() as files:
        try:
            folder = Path.home() / ".claude-unlimited"
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            fh = files.enter_context(open(folder / "keychain.lock", "w"))
            deadline = time.monotonic() + _TIMEOUT
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)   # ends with the file
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        break
                    time.sleep(0.05)
        except OSError:
            pass   # a folder that cannot be written is no reason not to save
        yield


def _security(*args: str, line: Optional[str] = None) -> str:
    """What `security` prints. An unlock prompt nobody answers counts as a
    failure, or it would hold up every other save."""
    command = ["security", *args]
    try:
        return subprocess.run(command, input=line, check=True, timeout=_TIMEOUT, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
    except subprocess.TimeoutExpired:
        raise subprocess.CalledProcessError(1, command) from None


def _saved_main(profile_id: str) -> Optional[str]:
    try:
        return _find(profile_id, _service(profile_id))
    except subprocess.CalledProcessError:
        return None


def set_token(profile_id: str, token: str) -> None:
    """A long token (a ChatGPT login) takes several items. The further ones are
    written first, under names of their own, and the main item last: until
    then a reader, or a save that fails, still has the old token whole."""
    token = token.strip()
    if not all(" " <= char <= "~" for char in token):
        # `find-generic-password -w` prints any other value as hex, so it would
        # not come back as it was. No header can carry one either.
        raise subprocess.CalledProcessError(1, ["security", "add-generic-password"])
    with _one_writer():
        old_parts = _part_services(profile_id, _saved_main(profile_id) or "")
        pieces = _pieces(token)
        main, new_parts = token, []
        if len(pieces) > 1 or token.startswith(_PARTS_PREFIX):
            main = f"{_PARTS_PREFIX}{secrets.token_hex(4)}:{len(pieces)}:{pieces[0]}"
            new_parts = _part_services(profile_id, main)
        try:
            for part, piece in zip(new_parts, pieces[1:]):
                _add(profile_id, part, piece)
        except subprocess.CalledProcessError:
            for part in new_parts:
                _delete(profile_id, part)
            raise
        try:
            _add(profile_id, _service(profile_id), main)
        except subprocess.CalledProcessError:
            # The item may have been written and only the look at it failed. The
            # new parts may go only when it is certain that nothing names them.
            stored = _saved_main(profile_id)
            if stored != main:
                if stored is not None:
                    for part in new_parts:
                        _delete(profile_id, part)
                raise
        for part in old_parts:
            _delete(profile_id, part)


def get_token(profile_id: str) -> str:
    service = _service(profile_id)
    for last_try in (False, False, True):
        stored = _find(profile_id, service)
        match = _PARTS.match(stored)
        try:
            rest = [_find(profile_id, part) for part in _part_services(profile_id, stored)]
        except subprocess.CalledProcessError:
            # A save that finished in between has removed the old parts.
            if last_try:
                raise
            continue
        return (stored[match.end() if match else 0:] + "".join(rest)).strip()
    raise AssertionError("unreachable")


def delete_token(profile_id: str) -> None:
    with _one_writer():
        parts = _part_services(profile_id, _saved_main(profile_id) or "")
        for item in [_service(profile_id), *parts]:
            _delete(profile_id, item)


def has_token(profile_id: str) -> bool:
    try:
        return bool(get_token(profile_id))
    except Exception:
        return False
