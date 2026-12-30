"""A lock that the daemon and the command line share.

`add-account` and `reauth` run in a process of their own and write the same
config.json as the daemon, which stamps it after every token refresh. A
threading.Lock keeps the daemon's threads apart, not the two processes: both
could load the same old state, and the second save dropped what the first one
had just added.
"""

from __future__ import annotations

import errno
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

# A holder reads and writes one small file, so only one that was stopped
# (Ctrl-Z) keeps it this long. Going ahead then beats every later save hanging.
WAIT_SECONDS = 30.0
_POLL_SECONDS = 0.02


class ProcessLock:
    """`with lock:` keeps out the other threads of this process and every other
    process that locks the same file.

    `path` is called on every use, because the test suite moves the app
    directory. Not re-entrant, like the threading.Lock it replaces."""

    def __init__(self, path: Callable[[], Path]) -> None:
        self._path = path
        self._threads = threading.Lock()
        self._fd: Optional[int] = None

    def __enter__(self) -> "ProcessLock":
        self._threads.acquire()
        try:
            self._fd = self._lock_file()
        except BaseException:
            self._threads.release()
            raise
        return self

    def __exit__(self, *exc_info) -> None:
        fd, self._fd = self._fd, None
        try:
            if fd is not None:
                _unlock(fd)
        finally:
            self._threads.release()

    def _lock_file(self) -> Optional[int]:
        """The locked file, or None when there is no lock to be had: a file
        system that cannot lock, or a holder that never lets go. The threads
        are kept apart either way, which is all this ever did before."""
        try:
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return None
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return fd
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() >= deadline:
                    os.close(fd)
                    return None
            time.sleep(_POLL_SECONDS)


def _unlock(fd: int) -> None:
    try:
        if fcntl is None:  # closing is enough for flock; Windows wants it said
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)
