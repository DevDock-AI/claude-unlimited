"""claude.unlimited is the Dashboard's name only while the hosts file says so."""
import http.client
import json

import pytest

import claude_unlimited.daemon as daemon
from test_daemon_proxy_e2e import running_proxy_server  # noqa: F401


def _status(base, host):
    conn = http.client.HTTPConnection(base.removeprefix("http://"), timeout=5)
    conn.request("GET", "/api/status", headers={"Host": host})
    answer = conn.getresponse()
    return answer.status, answer.read().decode()


@pytest.mark.parametrize("hosts,accepted", [
    ("127.0.0.1 localhost\n127.0.0.1  claude.unlimited\n", True),
    ("::1 localhost Claude.Unlimited  # ours\n", True),
    ("# 127.0.0.1 claude.unlimited\n", False),
    ("192.0.2.7 claude.unlimited\n", False),
    ("127.0.0.1 claude.unlimited\n192.0.2.7 claude.unlimited\n", False),
    ("not-an-address claude.unlimited\n", False),
    (None, False),
])
def test_the_name_counts_only_while_the_hosts_file_holds_it(running_proxy_server, monkeypatch, tmp_path,  # noqa: F811
                                                            hosts, accepted):
    hosts_file = tmp_path / "hosts"
    if hosts is not None:
        hosts_file.write_text(hosts)
    monkeypatch.setattr(daemon, "_hosts_file", lambda: hosts_file)
    status, text = _status(running_proxy_server, "claude.unlimited:4317")
    assert status == (200 if accepted else 400)
    assert (daemon._CSRF_TOKEN in text) is accepted
    if not accepted:
        assert "127.0.0.1  claude.unlimited" in json.loads(text)["message"]


def test_the_other_names_are_judged_as_before(running_proxy_server):  # noqa: F811
    assert _status(running_proxy_server, "localhost:4317")[0] == 200
    assert _status(running_proxy_server, "127.0.0.1:4317")[0] == 200
    assert _status(running_proxy_server, "evil.example")[0] == 400
