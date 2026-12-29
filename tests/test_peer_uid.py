import ctypes
import os
import socket
import subprocess
import sys

import pytest

import claude_unlimited.peer_uid as peer_uid

SERVER = ("127.0.0.1", 4317)
CLIENT = ("127.0.0.1", 50123)
HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
can_tell = pytest.mark.skipif(not sys.platform.startswith(("linux", "darwin")), reason="no lookup on this system")


def _hex4(addr, port):
    return f"{int.from_bytes(socket.inet_aton(addr), sys.byteorder):08X}:{port:04X}"


def _hex6(addr, port):
    packed = socket.inet_pton(socket.AF_INET6, addr)
    words = "".join(f"{int.from_bytes(packed[i:i + 4], sys.byteorder):08X}" for i in range(0, 16, 4))
    return f"{words}:{port:04X}"


def _row(local, remote, uid, inode, state="01", v6=False):
    enc = _hex6 if v6 else _hex4
    return (f"   0: {enc(*local)} {enc(*remote)} {state} 00000000:00000000 00:00000000 00000000 "
            f"{uid:5d}        0 {inode} 1 0000000000000000 20 4 30 10 -1\n")


@pytest.fixture(autouse=True)
def a_uid_on_every_system(monkeypatch):
    """The Linux and macOS lookups are tested with made-up tables, so on Windows too."""
    if not hasattr(os, "getuid"):
        monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)


@pytest.fixture
def proc(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(peer_uid, "_PROC_NET", tmp_path)

    def write(tcp="", tcp6=""):
        (tmp_path / "tcp").write_text(HEADER + tcp)
        (tmp_path / "tcp6").write_text(HEADER + tcp6)
    return write


# --- the real table ----------------------------------------------------------

def _pair(family, host):
    srv = socket.socket(family, socket.SOCK_STREAM)
    srv.bind((host, 0))
    srv.listen(1)
    cli = socket.create_connection(srv.getsockname()[:2])
    conn, _ = srv.accept()
    return srv, cli, conn


@can_tell
@pytest.mark.parametrize("family,host", [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")])
def test_a_real_loopback_client_maps_to_our_uid(family, host):
    try:
        srv, cli, conn = _pair(family, host)
    except OSError:
        pytest.skip(f"{host} not bindable here")
    try:
        local, peer = conn.getsockname()[:2], conn.getpeername()[:2]
        assert peer_uid.client_uid(local, peer) == os.getuid()
        ours, why = peer_uid.client_check(local, peer)
        assert ours, why
    finally:
        for s in (conn, cli, srv):
            s.close()


@can_tell
def test_a_client_in_another_process_maps_to_our_uid():
    # the daemon's clients are other processes, and macOS shows a process more of itself than of them
    with socket.create_server(("127.0.0.1", 0)) as srv:
        child = subprocess.Popen([sys.executable, "-c",
                                  "import socket, sys\n"
                                  f"c = socket.create_connection(('127.0.0.1', {srv.getsockname()[1]}))\n"
                                  "sys.stdin.read()"], stdin=subprocess.PIPE)
        try:
            srv.settimeout(20)
            conn, _ = srv.accept()
            with conn:
                ours, why = peer_uid.client_check(conn.getsockname(), conn.getpeername())
                assert ours, why
        finally:
            child.communicate()


@can_tell
def test_the_self_check_passes_here(monkeypatch):
    monkeypatch.setattr(peer_uid, "_works", False)
    assert peer_uid.supported() is True


# --- crafted tables ----------------------------------------------------------

def test_a_client_of_another_uid_is_refused_and_named(proc):
    proc(tcp=_row(CLIENT, SERVER, os.getuid() + 1, 4242))
    ours, why = peer_uid.client_check(SERVER, CLIENT)
    assert not ours and f"uid {os.getuid() + 1}" in why


def test_our_own_uid_and_root_are_allowed(proc):
    for uid in (os.getuid(), 0):
        proc(tcp=_row(CLIENT, SERVER, uid, 4242))
        ours, why = peer_uid.client_check(SERVER, CLIENT)
        assert ours, why


def test_a_row_without_an_inode_is_never_the_client(proc):
    # a TIME_WAIT minisocket on the same ports: Linux lists it with uid 0 and inode 0, here with ours
    proc(tcp=_row(CLIENT, SERVER, os.getuid(), 0, state="06"))
    ours, why = peer_uid.client_check(SERVER, CLIENT)
    assert not ours and "not found" in why


def test_the_server_end_is_not_the_client(proc):
    # our own accepted socket (local 4317, remote the client) must not answer for the client
    proc(tcp=_row(SERVER, CLIENT, os.getuid(), 777))
    assert peer_uid.client_check(SERVER, CLIENT)[0] is False


def test_a_mapped_v6_row_counts_for_a_v4_client(proc):
    proc(tcp6=_row(("::ffff:127.0.0.1", CLIENT[1]), ("::ffff:127.0.0.1", SERVER[1]), os.getuid(), 99, v6=True))
    ours, why = peer_uid.client_check(SERVER, CLIENT)
    assert ours, why


def test_a_v6_client_is_read_from_tcp6(proc):
    proc(tcp6=_row(("::1", CLIENT[1]), ("::1", SERVER[1]), os.getuid(), 99, v6=True))
    assert peer_uid.client_check(("::1", SERVER[1]), ("::1", CLIENT[1]))[0] is True
    assert peer_uid.client_check(("::1", SERVER[1]), ("::1", CLIENT[1] + 1))[0] is False


def test_an_unreadable_table_is_refused_without_raising(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    (tmp_path / "tcp").mkdir()
    monkeypatch.setattr(peer_uid, "_PROC_NET", tmp_path)
    ours, why = peer_uid.client_check(SERVER, CLIENT)
    assert not ours and "unknown" in why


def test_a_garbled_row_is_refused_without_raising(proc):
    proc(tcp="   0: zz:zz yy:yy 01\n")
    ours, why = peer_uid.client_check(SERVER, CLIENT)
    assert not ours and "unknown" in why


def test_a_missing_table_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(peer_uid, "_PROC_NET", tmp_path / "missing")
    assert peer_uid.client_check(SERVER, CLIENT)[0] is False


def test_a_row_skipped_by_one_read_is_found_on_the_second(monkeypatch):
    answers = iter([None, os.getuid()])
    monkeypatch.setattr(peer_uid, "client_uid", lambda local, peer: next(answers))
    ours, why = peer_uid.client_check(SERVER, CLIENT)
    assert ours, why


# --- crafted macOS records ---------------------------------------------------

def _record(local, remote, v6=False, kind=2):
    """One struct socket_fdinfo, written at the offsets the macOS SDK gives."""
    raw = bytearray(792)
    pack = (lambda a: socket.inet_pton(socket.AF_INET6, a)) if v6 else (lambda a: bytes(12) + socket.inet_aton(a))
    raw[256:260] = kind.to_bytes(4, sys.byteorder)
    raw[264:268] = socket.htons(remote[1]).to_bytes(4, sys.byteorder)
    raw[268:272] = socket.htons(local[1]).to_bytes(4, sys.byteorder)
    raw[288] = 2 if v6 else 1
    raw[296:312], raw[312:328] = pack(remote[0]), pack(local[0])
    return bytes(raw)


@pytest.fixture
def mac(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")

    def write(*records):
        monkeypatch.setattr(peer_uid, "_darwin_socket_records", lambda uid: iter(records))
    return write


def test_the_macos_struct_is_the_size_the_sdk_gives():
    assert ctypes.sizeof(peer_uid._SocketFdInfo) == 792
    assert peer_uid._SocketFdInfo.kind.offset == 256 and peer_uid._SocketFdInfo.proto.offset == 264


def test_macos_finds_our_client(mac):
    mac(_record(CLIENT, SERVER, kind=1), _record(CLIENT, SERVER))
    assert peer_uid.client_check(SERVER, CLIENT)[0] is True
    v6 = ("::1", SERVER[1]), ("::1", CLIENT[1])
    mac(_record(v6[1], v6[0], v6=True))
    assert peer_uid.client_check(*v6)[0] is True
    mac(_record(("::ffff:127.0.0.1", CLIENT[1]), ("::ffff:127.0.0.1", SERVER[1]), v6=True))
    assert peer_uid.client_check(SERVER, CLIENT)[0] is True


@pytest.mark.parametrize("record", [
    _record(SERVER, CLIENT),                       # the daemon's own end
    _record(("127.0.0.2", CLIENT[1]), SERVER),     # the right ports at another address
    _record(CLIENT, ("127.0.0.2", SERVER[1])),
    _record((CLIENT[0], CLIENT[1] + 1), SERVER),
    _record(CLIENT, SERVER, kind=1),               # not TCP
])
def test_macos_refuses_when_no_socket_of_ours_matches_exactly(mac, record):
    mac(record)
    ours, why = peer_uid.client_check(SERVER, CLIENT)
    assert not ours and "not found" in why


def test_a_macos_record_of_another_size_is_refused_not_read(mac):
    mac(_record(CLIENT, SERVER) + bytes(8))
    ours, why = peer_uid.client_check(SERVER, CLIENT)
    assert not ours and "unknown" in why


# --- where it cannot be told -------------------------------------------------

def test_windows_is_unsupported_and_refuses(monkeypatch):
    monkeypatch.setattr(peer_uid, "_works", False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert peer_uid.supported() is False
    assert peer_uid.client_check(SERVER, CLIENT)[0] is False


def test_a_failed_self_check_means_unsupported_and_is_tried_again(monkeypatch):
    monkeypatch.setattr(peer_uid, "_works", False)
    monkeypatch.setattr(sys, "platform", "linux")
    answers = iter([None, os.getuid()])
    monkeypatch.setattr(peer_uid, "client_uid", lambda local, peer: next(answers))
    assert peer_uid.supported() is False
    assert peer_uid.supported() is True
    assert peer_uid.supported() is True   # remembered: no third lookup
