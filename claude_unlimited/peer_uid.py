"""Which local user a loopback client belongs to, so the daemon can serve only
its own user on a host with several (the `only_my_user` setting).

Binding to 127.0.0.1 keeps other machines out, but every account on the
same host can open a loopback connection. Without a check, any of them
can read the CSRF token from /api/status, mint session tokens and spend
the pool, or change Profiles.

Linux only: the owner of a TCP socket is the `uid` column of its row in
/proc/net/tcp or /proc/net/tcp6. Whatever cannot be read counts as not ours:
the check fails closed. root (uid 0) is let in: it can read and change
everything here anyway.
"""

from __future__ import annotations

import ipaddress
import os
import sys
from pathlib import Path

SUPPORTED = sys.platform.startswith("linux")

_PROC_NET = Path("/proc/net")


def _ip(text):
    ip = ipaddress.ip_address(text.split("%")[0])
    return getattr(ip, "ipv4_mapped", None) or ip


def _proc_ip(raw):
    # /proc/net/tcp{,6} print each address as native-endian 32-bit words
    packed = b"".join(int(raw[i:i + 8], 16).to_bytes(4, sys.byteorder) for i in range(0, len(raw), 8))
    return _ip(str(ipaddress.ip_address(packed)))


def client_uid(server_local, client_peer):
    """uid of the client socket at `client_peer` connected to our
    `server_local`, or None when no row matches.

    A row without an inode (a TIME_WAIT minisocket left on reused loopback
    ports, an orphan) is never the client; a row in any other state is. An
    IPv6 client is listed only in tcp6; an IPv4 one in tcp, or in tcp6 when
    its socket is dual stack."""
    want = ((_ip(client_peer[0]), int(client_peer[1])), (_ip(server_local[0]), int(server_local[1])))
    for name in ("tcp6",) if want[0][0].version == 6 else ("tcp", "tcp6"):
        try:
            rows = (_PROC_NET / name).read_text().splitlines()[1:]
        except FileNotFoundError:
            continue
        for row in rows:
            f = row.split()
            (la, lp), (ra, rp) = f[1].split(":"), f[2].split(":")
            if f[9] == "0" or (int(lp, 16), int(rp, 16)) != (want[0][1], want[1][1]):
                continue
            if ((_proc_ip(la), int(lp, 16)), (_proc_ip(ra), int(rp, 16))) == want:
                return int(f[7])
    return None


def client_check(server_local, client_peer):
    """(ours, reason) for an incoming client: ours only when its socket's uid
    is this process's uid or root's. Never raises."""
    try:
        uid = client_uid(server_local, client_peer)
        if uid is None:  # a read can skip a row while the table changes: one more look
            uid = client_uid(server_local, client_peer)
    except (OSError, ValueError, IndexError) as exc:
        return False, f"client uid unknown ({type(exc).__name__}: {exc})"
    if uid not in (os.getuid(), 0):
        return False, f"client uid {'not found' if uid is None else uid}; expected uid {os.getuid()}"
    return True, f"client uid {uid} is allowed"
