"""Usage rows the store cannot take wait in memory and are written later."""

import json
import sqlite3
import threading
import time
import urllib.request

import pytest

import claude_unlimited.daemon as daemon
import claude_unlimited.db as db
import claude_unlimited.usage_history as usage_history


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(db, "BUSY_TIMEOUT_MS", 50)
    db.close_this_thread()
    yield tmp_path
    db.close_this_thread()


class _Fault:
    """A store SQLite itself refuses to write, for as long as it is broken."""

    def __init__(self, kind="locked"):
        self.kind = kind

    def __enter__(self):
        conn = db.connect()
        if self.kind == "full":
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            # Fill the pages that exist, then allow no more of them.
            conn.execute(f"PRAGMA max_page_count = {conn.execute('PRAGMA page_count').fetchone()[0]}")
            while db.execute("INSERT INTO activity_event (ts, category, text) VALUES ('t', 'c', ?)", ("x" * 20,)):
                pass
            while db.execute("INSERT INTO usage_event (ts, profile_id) VALUES ('0', 'filler')"):
                pass
        else:
            self.other = sqlite3.connect(db.path(), isolation_level=None)
            self.other.execute("BEGIN IMMEDIATE")

    def __exit__(self, *exc):
        if self.kind == "full":
            db.connect().execute("PRAGMA max_page_count = 1000000")
        else:
            self.other.close()


def _record(profile, tokens=1):
    usage_history.record(profile, None, "claude-sonnet-5", {"input_tokens": tokens})


def _stored():
    return [e.profile_id for e in usage_history.list_events() if e.profile_id != "filler"]


@pytest.mark.parametrize("kind", ["full", "locked"])
def test_rows_a_broken_store_refused_are_written_in_order_later(env, kind):
    _record("a")
    with _Fault(kind):
        _record("b")
        _record("c")
        assert _stored() == ["a"]
    _record("d")
    assert _stored() == ["a", "b", "c", "d"]
    assert db.unsaved_rows() == {"waiting": 0, "dropped": 0}
    assert usage_history.totals_by_profile()["b"]["tokens"] == 1


def test_a_handle_opened_while_the_file_was_read_only_is_replaced(env):
    _record("a")
    db.close_this_thread()
    read_only = sqlite3.connect(db.path().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    db._entry = (db.path(), read_only)
    _record("b")
    assert db.unsaved_rows() == {"waiting": 1, "dropped": 0}
    _record("c")
    assert _stored() == ["a", "b", "c"]


def test_memory_is_bounded_and_what_did_not_fit_is_counted(env, monkeypatch):
    monkeypatch.setattr(db, "WAITING_ROWS", 3)
    with _Fault():
        for i in range(5):
            _record(f"p{i}")
        assert db.unsaved_rows() == {"waiting": 3, "dropped": 2}
    db.write_waiting()
    assert _stored() == ["p0", "p1", "p2"]
    assert db.unsaved_rows() == {"waiting": 0, "dropped": 2}


def test_more_rows_than_one_batch_are_all_written_once(env, monkeypatch):
    monkeypatch.setattr(db, "_WAITING_BATCH", 2)
    with _Fault():
        for i in range(5):
            _record(f"p{i}")
    db.write_waiting()
    assert _stored() == [f"p{i}" for i in range(5)]


def test_a_row_that_can_never_be_written_does_not_block_the_others(env):
    with _Fault():
        for profile, tokens in (("a", 1), ("b", 2 ** 70), ("c", 1)):   # SQLite has no integer that large
            _record(profile, tokens)
    db.write_waiting()
    assert _stored() == ["a", "c"]
    assert db.unsaved_rows() == {"waiting": 0, "dropped": 1}


def test_a_row_recorded_while_the_others_are_written_goes_in_once(env):
    # A generator finalized mid-write records its row on the same thread.
    # SQLite asks for this value in the middle of the batch, so it can do that.
    meanwhile = []

    class Name:
        def __conform__(self, protocol):
            if meanwhile:
                meanwhile.pop()()
            return "b"
    with _Fault():
        _record("a")
        db.write_or_keep("INSERT INTO usage_event (ts, profile_id) VALUES ('t', ?)", (Name(),))
    meanwhile.append(lambda: _record("c"))
    db.write_waiting()
    assert meanwhile == [] and _stored() == ["a", "b", "c"]


def test_a_row_the_store_takes_is_never_reported_as_waiting(env):
    seen = []
    db.connect().set_trace_callback(lambda statement: seen.append(db.unsaved_rows()["waiting"]))
    _record("a")
    assert _stored() == ["a"] and set(seen) == {0}


def test_rows_wait_for_a_store_that_does_not_open(env, monkeypatch):
    db.path().write_text("this is not a database")
    _record("a")
    assert not db.available() and db.unsaved_rows()["waiting"] == 1
    for leftover in env.glob(db.DB_BASENAME + "*"):
        leftover.unlink()
    _record("b")   # not tried again yet: opening is retried once a minute
    assert db.unsaved_rows()["waiting"] == 2
    later = time.monotonic() + 61
    monkeypatch.setattr(db, "monotonic", lambda: later)
    _record("c")
    assert _stored() == ["a", "b", "c"] and db.available()


def test_waiting_rows_need_no_further_request(env, monkeypatch):
    with _Fault():
        _record("a")

    class EndOfLoop(BaseException):
        pass
    passes = iter([None])

    def sleep(seconds):
        if next(passes, EndOfLoop) is EndOfLoop:
            raise EndOfLoop
    monkeypatch.setattr(daemon._gateway, "runtime_snapshot", lambda: {})
    monkeypatch.setattr(daemon.grok_cli, "sweep_login_dirs", lambda path: None)
    monkeypatch.setattr(daemon.time, "sleep", sleep)
    with pytest.raises(EndOfLoop):
        daemon._oauth_refresh_loop()
    assert _stored() == ["a"]


def test_statistics_say_how_many_rows_are_missing(env, monkeypatch):
    monkeypatch.setattr(db, "WAITING_ROWS", 2)
    server = daemon.make_server(host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with _Fault():
            for i in range(3):
                _record(f"p{i}")
            url = f"http://127.0.0.1:{server.server_address[1]}/api/usage/stats?range=1w"
            with urllib.request.urlopen(url, timeout=30) as resp:
                stats = json.loads(resp.read())
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    assert stats["unsaved"] == {"waiting": 2, "dropped": 1}
    assert stats["totals"]["requests"] == 0
