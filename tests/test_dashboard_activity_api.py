import json
import threading
import urllib.request

import pytest

import claude_unlimited.daemon as daemon
import claude_unlimited.profiles as profile_repo


class FakeSecretStore:
    def __init__(self):
        self.tokens = {}

    def set_token(self, profile_id, token):
        self.tokens[profile_id] = token

    def get_token(self, profile_id):
        return self.tokens[profile_id]

    def delete_token(self, profile_id):
        self.tokens.pop(profile_id, None)

    def has_token(self, profile_id):
        return profile_id in self.tokens


@pytest.fixture
def running_server(monkeypatch, tmp_path):
    monkeypatch.setattr(profile_repo, "secret_store", FakeSecretStore())
    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.gateway.runtime_state.RUNTIME_STATE_FILE", tmp_path / "runtime_state.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")

    server = daemon.make_server(host="127.0.0.1", port=0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", daemon._CSRF_TOKEN
    finally:
        server.shutdown()
        t.join(timeout=2)
        server.server_close()


def test_activity_empty_initially(running_server):
    base, _ = running_server
    with urllib.request.urlopen(f"{base}/api/activity", timeout=10) as resp:
        body = json.loads(resp.read())
    assert body["events"] == []


def test_activity_populated_after_creating_a_profile(running_server):
    base, token = running_server
    req = urllib.request.Request(
        f"{base}/api/profiles", method="POST",
        data=json.dumps({"name": "X", "kind": "oauth", "credential": "long-enough-token",
                          "account_uuid": "u1"}).encode(),
        headers={"X-CSRF-Token": token, "Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=10)

    with urllib.request.urlopen(f"{base}/api/activity", timeout=10) as resp:
        body = json.loads(resp.read())
    assert len(body["events"]) == 1
    assert "added" in body["events"][0]["text"]
    assert body["events"][0]["category"] == "config"


def test_activity_limit_query_param_respected(running_server, monkeypatch):
    base, token = running_server
    import claude_unlimited.activity as activity
    for i in range(10):
        activity.record("config", f"event-{i}")

    with urllib.request.urlopen(f"{base}/api/activity?limit=3", timeout=10) as resp:
        body = json.loads(resp.read())
    assert len(body["events"]) == 3


def test_activity_since_until_query_params_respected(running_server):
    base, _ = running_server
    import claude_unlimited.db as db
    for day, text in [("18", "day-18"), ("19", "day-19"), ("20", "day-20")]:
        db.execute("INSERT INTO activity_event (ts, category, text, meta) VALUES (?, ?, ?, ?)",
                   (f"2026-08-{day}T00:00:00+00:00", "config", text, None))

    with urllib.request.urlopen(f"{base}/api/activity?since=2026-08-19T00:00:00%2B00:00", timeout=10) as resp:
        body = json.loads(resp.read())
    assert [e["text"] for e in body["events"]] == ["day-20", "day-19"]


def _fill(rows):
    import claude_unlimited.db as db
    db.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < ?) "
               "INSERT INTO activity_event (ts, category, text) "
               "SELECT '2026-08-19T00:00:00+00:00', CASE i % 2 WHEN 0 THEN 'config' ELSE 'error' END, 'event-' || i FROM n",
               (rows,))


def test_older_activity_is_read_page_by_page(running_server):
    """By row, not by time: these all carry the same timestamp."""
    base, _ = running_server
    _fill(10)
    seen, before = [], ""
    for _ in range(9):
        with urllib.request.urlopen(f"{base}/api/activity?limit=2&category=config{before}", timeout=2) as resp:
            events = json.loads(resp.read())["events"]
        if not events:
            break
        seen += [e["text"] for e in events]
        before = f"&before={events[-1]['id']}"
    assert seen == ["event-10", "event-8", "event-6", "event-4", "event-2"]


def test_activity_export_holds_every_event(running_server):
    base, _ = running_server
    _fill(2500)
    with urllib.request.urlopen(f"{base}/api/activity/export", timeout=10) as resp:
        events = json.loads(resp.read())["events"]
    assert [e["text"] for e in events] == [f"event-{i}" for i in range(2500, 0, -1)]


def test_activity_export_downloads_full_json_with_disposition_header(running_server):
    base, _ = running_server
    import claude_unlimited.activity as activity
    activity.record("config", "an event")

    with urllib.request.urlopen(f"{base}/api/activity/export", timeout=10) as resp:
        assert "attachment" in resp.headers.get("Content-Disposition", "")
        body = json.loads(resp.read())
    assert len(body["events"]) == 1
    assert body["events"][0]["text"] == "an event"


def test_a_nonsense_limit_falls_back_instead_of_500ing(running_server):
    """A query string is user input — a typo in a pasted URL, a stale
    bookmark. int(qs["limit"][0]) raised straight out of the handler, so
    ?limit=abc answered 500 rather than ignoring a value it cannot use."""
    base, _ = running_server
    import claude_unlimited.activity as activity
    activity.record("config", "something happened")

    for bad in ("abc", "", "1e5", "0", "-4"):
        with urllib.request.urlopen(f"{base}/api/activity?limit={bad}", timeout=10) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["events"]


def test_a_nonsense_days_on_the_usage_summary_falls_back_too(running_server):
    base, _ = running_server
    for bad in ("abc", "", "999999999999999999999999"):
        with urllib.request.urlopen(f"{base}/api/usage/summary?days={bad}", timeout=10) as resp:
            assert resp.status == 200
