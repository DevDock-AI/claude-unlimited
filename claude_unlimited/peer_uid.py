"""Which local user a loopback client belongs to, so the daemon can serve only
its own user on a host with several (the `only_my_user` setting).

Binding to 127.0.0.1 keeps other machines out, but every account on the
same host can open a loopback connection. Without a check, any of them
can read the CSRF token from /api/status, mint session tokens and spend
the pool, or change Profiles.

Linux: the owner of a TCP socket is the `uid` column of its row in
/proc/net/tcp or /proc/net/tcp6.

macOS: libproc, the interface lsof uses, lists the sockets of every process of
our own user. (The TCP table, sysctl net.inet.tcp.pcblist64, is no use: without
an Apple entitlement it lists the calling process's own sockets only.) It shows
nothing of other users' processes, root's included, so there root is refused
like anyone else, unless the daemon itself runs as root.

Whatever cannot be read counts as not ours: the check fails closed. root (uid
0) is let in where it can be told apart: it can read and change everything here
anyway. supported() says whether the lookup works on this computer at all.
"""

from __future__ import annotations

import ctypes
import ipaddress
import os
import socket
import sys
from pathlib import Path

_PROC_NET = Path("/proc/net")


def _ip(text):
    ip = ipaddress.ip_address(text.split("%")[0])
    return getattr(ip, "ipv4_mapped", None) or ip


def _proc_ip(raw):
    # /proc/net/tcp{,6} print each address as native-endian 32-bit words
    packed = b"".join(int(raw[i:i + 8], 16).to_bytes(4, sys.byteorder) for i in range(0, len(raw), 8))
    return _ip(str(ipaddress.ip_address(packed)))


def _linux_client_uid(server_local, client_peer):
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


# --- macOS: <libproc.h> and <sys/proc_info.h> --------------------------------

_PROC_UID_ONLY = 4
_PROC_PIDLISTFDS = 1
_PROC_PIDFDSOCKETINFO = 3
_PROX_FDTYPE_SOCKET = 2
_SOCKINFO_TCP = 2
_INI_IPV4 = 1


class _FdInfo(ctypes.Structure):  # struct proc_fdinfo
    _fields_ = [("fd", ctypes.c_int32), ("type", ctypes.c_uint32)]


class _VinfoStat(ctypes.Structure):  # struct vinfo_stat
    _fields_ = [("dev", ctypes.c_uint32), ("mode", ctypes.c_uint16), ("nlink", ctypes.c_uint16),
                ("ino", ctypes.c_uint64), ("uid", ctypes.c_uint32), ("gid", ctypes.c_uint32),
                ("times", ctypes.c_int64 * 8), ("size", ctypes.c_int64), ("blocks", ctypes.c_int64),
                ("blksize", ctypes.c_int32), ("flags", ctypes.c_uint32), ("gen", ctypes.c_uint32),
                ("rdev", ctypes.c_uint32), ("qspare", ctypes.c_int64 * 2)]


class _InSockInfo(ctypes.Structure):  # struct in_sockinfo, up to the addresses
    _fields_ = [("fport", ctypes.c_int), ("lport", ctypes.c_int), ("gencnt", ctypes.c_uint64),
                ("flags", ctypes.c_uint32), ("flow", ctypes.c_uint32), ("vflag", ctypes.c_uint8),
                ("ttl", ctypes.c_uint8), ("rfu", ctypes.c_uint32),
                ("faddr", ctypes.c_uint8 * 16), ("laddr", ctypes.c_uint8 * 16)]


class _SockProto(ctypes.Union):  # soi_proto; its largest member, un_sockinfo, is 528 bytes
    _fields_ = [("tcp", _InSockInfo), ("size", ctypes.c_uint8 * 528)]


class _SocketFdInfo(ctypes.Structure):  # struct socket_fdinfo: proc_fileinfo, then socket_info
    _fields_ = [("openflags", ctypes.c_uint32), ("status", ctypes.c_uint32), ("offset", ctypes.c_int64),
                ("ftype", ctypes.c_int32), ("guardflags", ctypes.c_uint32),
                ("stat", _VinfoStat), ("so", ctypes.c_uint64), ("pcb", ctypes.c_uint64),
                ("type", ctypes.c_int), ("protocol", ctypes.c_int), ("family", ctypes.c_int),
                ("shorts", ctypes.c_short * 8), ("oobmark", ctypes.c_uint32),
                ("buffers", ctypes.c_uint32 * 12), ("kind", ctypes.c_int), ("rfu", ctypes.c_uint32),
                ("proto", _SockProto)]


def _darwin_tcp_ends(raw):
    """((local ip, port), (remote ip, port)) of one socket_fdinfo record, or
    None when it is not a TCP socket. A record of another size is another
    layout, so it raises instead of being read."""
    if len(raw) != ctypes.sizeof(_SocketFdInfo):
        raise ValueError(f"socket_fdinfo is {len(raw)} bytes, not {ctypes.sizeof(_SocketFdInfo)}")
    info = _SocketFdInfo.from_buffer_copy(raw)
    if info.kind != _SOCKINFO_TCP:
        return None
    tcp = info.proto.tcp

    def end(addr, port):
        # an IPv4 address sits in the last 4 of the 16 bytes; ports are in network byte order
        packed = bytes(addr)[12:] if tcp.vflag & _INI_IPV4 else bytes(addr)
        return _ip(str(ipaddress.ip_address(packed))), socket.ntohs(port & 0xffff)

    return end(tcp.laddr, tcp.lport), end(tcp.faddr, tcp.fport)


def _libproc_array(call, ctype):
    """A libproc list: asked for its size first, then read with room to grow."""
    size = call(None, 0)
    if size <= 0:
        raise OSError(ctypes.get_errno(), "libproc list failed")
    items = (ctype * (size // ctypes.sizeof(ctype) + 64))()
    size = call(items, ctypes.sizeof(items))
    if size <= 0:
        raise OSError(ctypes.get_errno(), "libproc list failed")
    return items[:size // ctypes.sizeof(ctype)]


def _darwin_socket_records(uid):
    """The raw socket_fdinfo of every socket held by a process of `uid`."""
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    record = ctypes.create_string_buffer(ctypes.sizeof(_SocketFdInfo))
    for pid in _libproc_array(lambda buf, size: lib.proc_listpids(_PROC_UID_ONLY, uid, buf, size), ctypes.c_int):
        try:
            fds = _libproc_array(lambda buf, size: lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, buf, size), _FdInfo)
        except OSError:
            continue  # it ended, or is not ours to look at
        for fd in fds:
            if fd.type != _PROX_FDTYPE_SOCKET:
                continue
            size = lib.proc_pidfdinfo(pid, fd.fd, _PROC_PIDFDSOCKETINFO, record, len(record))
            if size > 0:  # else it was closed since the list was read
                yield record.raw[:size]


def _darwin_client_uid(server_local, client_peer):
    """Our own uid when one of our user's processes holds the client socket,
    else None: other users' sockets cannot be seen."""
    want = (_ip(client_peer[0]), int(client_peer[1])), (_ip(server_local[0]), int(server_local[1]))
    if any(_darwin_tcp_ends(raw) == want for raw in _darwin_socket_records(os.getuid())):
        return os.getuid()
    return None


# --- any system --------------------------------------------------------------

def client_uid(server_local, client_peer):
    if sys.platform.startswith("linux"):
        return _linux_client_uid(server_local, client_peer)
    if sys.platform == "darwin":
        return _darwin_client_uid(server_local, client_peer)
    raise OSError(f"no way to tell on {sys.platform}")


_works = False


def supported() -> bool:
    """Whether a client's user can be told on this computer: the client end of
    a loopback connection we open ourselves must come out as ours. Success is
    remembered; a failure can be a passing one (no free file descriptor), so it
    is tried again next time."""
    global _works
    if _works or not sys.platform.startswith(("linux", "darwin")):
        return _works
    try:
        with socket.create_server(("127.0.0.1", 0)) as server, \
                socket.create_connection(server.getsockname(), timeout=2) as client:
            _works = client_uid(server.getsockname(), client.getsockname()) == os.getuid()
    except (OSError, ValueError, IndexError, AttributeError):
        return False
    return _works


def client_check(server_local, client_peer):
    """(ours, reason) for an incoming client: ours only when its socket's uid
    is this process's uid or root's. Never raises."""
    try:
        uid = client_uid(server_local, client_peer)
        if uid is None:  # a read can skip a row while the table changes: one more look
            uid = client_uid(server_local, client_peer)
    except (OSError, ValueError, IndexError, AttributeError) as exc:
        return False, f"client uid unknown ({type(exc).__name__}: {exc})"
    if uid not in (os.getuid(), 0):
        return False, f"client uid {'not found' if uid is None else uid}; expected uid {os.getuid()}"
    return True, f"client uid {uid} is allowed"
