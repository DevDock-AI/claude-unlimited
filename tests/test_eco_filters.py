"""ECO's second form of the filters: nothing a tool printed is left out without
being named, and a running conversation keeps the bytes it was sent."""
import hashlib
import json
import random
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

from claude_unlimited import config, daemon, eco, gateway, eco_filters, eco_forms as forms

TIERS = ("light", "aggressive")


def _hunk(old, new, context):
    lines = [f" context {i}" for i in range(context)] + [f"-old {i}" for i in range(old)] + [f"+new {i}" for i in range(new)]
    return [f"@@ -1,{old + context} +1,{new + context} @@ def f():", *lines]


def _file(name, *hunks):
    return [f"diff --git a/{name} b/{name}", "index abc1234..def5678 100644", f"--- a/{name}", f"+++ b/{name}",
            *(line for hunk in hunks for line in hunk)]


def _commit(i, *body):
    return [f"commit {i:040x}", "Author: A <a@b.c>", "Date:   Thu Dec 24 10:00:00 2026 +0000", "", f"    subject {i}", "", *body]


def _row(name, mode="-rw-r--r--", when="Dec 24 10:00"):
    return f"{mode}  1 user group  1024 {when} {name}"


# One list per filter, long enough that each kind of line it may leave out is left out.
SAMPLES = {
    "grep": [f"src/{name}.py:{i}:    a matched line {i}" for name, n in (("a", 15), ("b", 4), ("a", 12)) for i in range(n)],
    "git-status": ["## main...origin/main [ahead 2]", *(f" M src/changed{i}.py" for i in range(30)),
                   *(f" D src/gone{i}.py" for i in range(12)), "MM src/both.py", "UU src/conflict.py",
                   "R  src/old.py -> src/new.py", *(f"?? new{i}.txt" for i in range(15))],
    "build-output": ["npm run build", *(f"   Compiling crate{i} v1.0" for i in range(30)), "",
                     *(f"warning: unused variable {i}" for i in range(9)),
                     "warning: with its detail", "  --> src/main.rs:3:5",
                     *(f"npm WARN deprecated pkg{i}@1.0.0" for i in range(6)), "Error: option --x is deprecated",
                     *(f"error: cannot find name x{i}" for i in range(4)), "", "Build failed"],
    "tree": ["src", *(f"├── dir{i}\n│   └── file{i}.py" for i in range(130)), "└── last.py", "", "130 directories, 131 files"],
    "ls": ["total 128", _row(".", "drwxr-xr-x"), _row(".git", "drwxr-xr-x"), _row("node_modules", "drwxr-xr-x"),
           _row("src", "drwxr-xr-x"), _row("a name with spaces.txt"), _row("link -> src/x.py", "lrwxrwxrwx"),
           *(_row(f"file{i}.py", when="2026-12-24 10:00") for i in range(220))],
    "find": [f"./pkg{i}/sub/file{j}.py" for j in range(14) for i in range(24)] + ["/etc", "./pkg1/folder/"],
    "git-log": [line for i in range(45) for line in _commit(i, " src/x.py | 4 ++--", " 1 file changed", "",
                                                           *_file("src/x.py", _hunk(2, 2, 3)), "")],
    "git-diff": [*_file("src/a.py", _hunk(20, 100, 10), _hunk(1, 1, 3)), "diff --git a/x.png b/x.png",
                 "index abc1234..def5678 100644", "Binary files a/x.png and b/x.png differ", *_file("src/b.py", _hunk(0, 150, 0))],
    "dedup-log": ["starting", *["retrying the upstream connection"] * 40, "", "", "done", "done", "end"],
    "smart-truncate": [f"a line of its own, number {i}" for i in range(600)],
}
SAMPLES = {name: "\n".join(lines) for name, lines in SAMPLES.items()}
CAPPED_LOG = "\n".join("\n".join([f"{i} an entry that this log repeats now and then"] * (i % 3 + 1)) for i in range(1900))
CASES = [*SAMPLES.items(), ("dedup-log", CAPPED_LOG)]

_CLOSE = re.compile(r"^… (\d+) lines? in, (\d+) shown, (\d+) left out(?:: (.*?))?(?:; .*)? \(ECO\)$")
_CUT = re.compile(r"^(?: {4})?… (?:\+(\d+) more|\+(\d+) lines? (?:of hunk omitted|truncated) \(ECO\)"
                  r"|\((\d+) duplicate lines?, ECO\)|diff body omitted, (\d+) lines? \(ECO\))$")


def _printed(text):
    return (text[:-1] if text.endswith("\n") else text).split("\n")


def _read_back(name, out, printed):
    # What a reader of `out` has: the printed lines it shows, and the numbers it gives for the others.
    shown, cuts, head = [], 0, None
    names = {}
    if name == "ls":
        for line in printed:
            m = eco_filters._LS_ROW.match(line)
            names[m["name"] + "/" * (m["type"] == "d") if m else line] = line
    for line in out:
        cut = _CUT.match(line)
        if cut:
            cuts += int(next(n for n in cut.groups() if n))
        elif name == "grep":
            m = re.match(r"^(\S+)  \(\d+ match(?:es)?\)$", line)
            head = m[1] if m else head
            shown += [] if m else [f"{head}:{line[4:]}"]
        elif name == "git-status":
            m = re.match(r"^\S \w[\w ]* \[(..)\]: \d+$", line)
            head = m[1] if m else head
            shown += [] if m else [f"{head} {line[4:]}" if head else line]
        elif name == "find":
            m = re.match(r"^(\S+/)  \(\d+ entr(?:y|ies)\)$", line)
            head = m[1] if m else head
            shown += [] if m else [head + line[4:]]
        elif name == "ls":
            shown += [] if line.startswith("— ") else [names[line]]
        elif name == "git-diff" and re.search(r"  \+\d+ -\d+$", line):
            shown.append("diff --git " + line.rpartition("  ")[0])
        else:
            shown.append(line)
    return shown, cuts


def _assert_every_line_is_there_or_named(name, text, out):
    printed, sent = _printed(text), _printed(out)
    assert text.endswith("\n") == out.endswith("\n")
    close = _CLOSE.match(sent[-1])
    shown, cuts = _read_back(name, sent[:-1] if close else sent, printed)
    assert not Counter(shown) - Counter(printed), "a line the tool did not print"
    if name not in ("find", "git-status"):
        rest = iter(printed)
        assert all(line in rest for line in shown), "not in the order printed"
    if close:
        lines_in, said_shown, left = map(int, close.groups()[:3])
        named = sum(int(n) for n in re.findall(r"(?:^|, )(\d+) ", re.sub(r"\(.*?\)", "", close[4] or "")))
        assert (lines_in, said_shown, left) == (len(printed), len(shown), named)
        assert cuts <= left
    else:
        assert name in ("dedup-log", "smart-truncate")
        left = cuts
    assert len(printed) == len(shown) + left
    return left


# ---- the count, for every filter ----

def test_every_filter_has_a_sample():
    assert set(SAMPLES) == set(eco_filters.FILTERS) == set(eco.FILTERS)


@pytest.mark.parametrize("end", ["", "\n"])
@pytest.mark.parametrize("name,text", CASES, ids=[f"{name}-{i}" for i, (name, _) in enumerate(CASES)])
def test_lines_in_are_lines_shown_plus_lines_named(name, text, end):
    out = eco_filters.apply_filter(name, text + end)
    assert out != text + end
    assert _assert_every_line_is_there_or_named(name, text + end, out) > 0


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_the_count_notices_one_line_gone(name):
    lines = eco_filters.apply_filter(name, SAMPLES[name]).split("\n")
    shown = next(i for i, line in enumerate(lines) if line in SAMPLES[name].split("\n") or line.startswith("    "))
    with pytest.raises(AssertionError):
        _assert_every_line_is_there_or_named(name, SAMPLES[name], "\n".join(lines[:shown] + lines[shown + 1:]))


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_each_sample_is_shortened_by_its_own_filter(name):
    out, used = eco_filters.compact_text(SAMPLES[name], "aggressive")
    assert used == name
    _assert_every_line_is_there_or_named(name, SAMPLES[name], out)


KNOWN_SHAPES = ("grep", "git-status", "tree", "ls", "find", "git-log", "git-diff")


@pytest.mark.parametrize("odd", ["a line another command printed", "-- ", "12 rows", "\tindented", "PASS  all good"])
@pytest.mark.parametrize("name", KNOWN_SHAPES)
def test_one_line_of_another_shape_and_the_text_stays_as_printed(name, odd):
    lines = SAMPLES[name].split("\n")
    for at in (1, len(lines) // 2, len(lines) - 1, len(lines)):
        if name == "tree" and at == len(lines) - 1:
            continue   # the one blank line of tree's own, before its footer
        text = "\n".join([*lines[:at], odd, *lines[at:]])
        assert eco_filters.apply_filter(name, text) == text, at
        light = eco_filters.compact_text(text, "light")[0]
        assert odd in light.split("\n")


def test_the_fault_as_seen_twenty_rows_in_five_out():
    hits = [f"claude_unlimited/gateway.py:{i}:    a matched line of some length" for i in range(6)]
    rows = [f"row {i:02d} of a table the next command printed" for i in range(20)]
    text = "\n".join(hits + rows)
    before, _ = eco.compact_text(text, "light")
    assert sum(row in before for row in rows) == 5 and "15" not in before   # form 1, for the record
    assert eco_filters.compact_text(text, "light") == (text, None)


def test_what_git_status_says_beside_the_paths_stays():
    out = eco_filters.git_status(SAMPLES["git-status"])
    assert out.startswith("## main...origin/main [ahead 2]\n~ Modified [ M]: 30\n")
    assert "~ Deleted [ D]: 12" in out and "! Conflict [UU]: 1" in out and "+ Staged [R ]: 1" in out
    long_form = "On branch main\n" + "\n".join(f"\tmodified:   src/module{i}.py" for i in range(40))
    assert eco_filters.git_status(long_form) == long_form


def test_what_is_printed_after_a_diff_stays():
    shown = "\n".join(_commit(1, *_file("x.py", _hunk(3, 40, 3))))
    for after in ("tests passed", "-a list item", "+1 more", " indented", ""):
        text = f"{shown}\n{after}\nlast words"
        assert eco_filters.compact_text(text, "aggressive")[0] == text


def test_two_searches_stay_two():
    first = [f"src/a.py:{i}:    first search {i}" for i in range(8)] + ["src/b.py:1:    first search"]
    text = "\n".join(first + [f"src/a.py:{i}:    second search {i}" for i in range(8)])
    out = eco_filters.grep_matches(text)
    assert out.index("first search 7") < out.index("src/b.py") < out.index("second search 0")
    assert out.endswith("… 17 lines in, 17 shown, 0 left out (ECO)")


def test_an_error_or_a_detail_is_never_left_out_of_a_build_log():
    out = eco_filters.build_output(SAMPLES["build-output"]).split("\n")
    for line in SAMPLES["build-output"].split("\n"):
        if re.search(r"error|fail", line, re.IGNORECASE):
            assert line in out
    assert out.index("  --> src/main.rs:3:5") == out.index("warning: with its detail") + 1
    assert out[-1] == ('… 56 lines in, 17 shown, 39 left out: 30 "Compiling" lines, 4 more warning lines, '
                       "3 more deprecation lines, 2 blank lines (ECO)")


def test_a_count_that_does_not_add_up_sends_the_original(monkeypatch):
    text = SAMPLES["grep"]
    monkeypatch.setitem(eco_filters.FILTERS, "grep", lambda t: eco_filters._close(["src/a.py"], "", 31, 5, [(7, "matches")]))
    assert eco_filters.apply_filter("grep", text) == text


def test_shorter_in_characters_but_not_in_bytes_sends_the_original():
    # The mark's "…" is one character and three bytes.
    text = "x" * 26 + "\n" + "x" * 26
    assert len(eco_filters.dedup_log(text)) < len(text)
    assert eco_filters.apply_filter("dedup-log", text) == text


def test_a_hunk_with_more_lines_than_its_header_says_stays_as_printed():
    lines = _file("x.py", _hunk(20, 200, 3))
    assert eco_filters.apply_filter("git-diff", "\n".join(lines)) != "\n".join(lines)
    for header in ("@@ -1,3 +1,203 @@", "@@ -1,23 +1,3 @@"):
        text = "\n".join([*lines[:4], header, *lines[5:]])
        assert eco_filters.apply_filter("git-diff", text) == text


def test_any_mix_of_lines_is_shown_or_named():
    # Lines of every shape in one text, in runs, the way chained commands print them.
    rng = random.Random(20261224)
    pools = [text.split("\n")[:60] for text in SAMPLES.values()] + [["", "--", "plain words", "plain words", "exit 0"]]
    touched = Counter()
    for _ in range(3000):
        lines = []
        for _ in range(rng.randint(1, 3)):
            pool, start = rng.choice(pools), rng.randint(0, 20)
            lines += pool[start:start + rng.randint(1, 60)] * rng.choice((1, 1, 8))
        text = "\n".join(lines) + rng.choice(("", "\n"))
        for tier in TIERS:
            out, name = eco_filters.compact_text(text, tier)
            if name is None:
                assert out == text
            else:
                _assert_every_line_is_there_or_named(name, text, out)
                touched[name] += 1
    assert len(touched) >= 6, touched


# ---- ECO's five invariants hold for this form too ----

@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("name,text", CASES, ids=[f"{name}-{i}" for i, (name, _) in enumerate(CASES)])
def test_deterministic_idempotent_and_shorter_on_the_wire(name, text, tier):
    out, used = eco_filters.compact_text(text, tier)
    assert eco_filters.compact_text(text, tier) == (out, used)
    assert eco_filters.compact_text(out, tier) == (out, None)
    if used:
        assert eco_filters._wire(out) < eco_filters._wire(text)


def test_the_same_bytes_in_another_process():
    script = ("import json,sys;from claude_unlimited import eco_filters;"
              "print(json.dumps([eco_filters.compact_text(t, 'aggressive') for t in json.load(sys.stdin)]))")
    texts = json.dumps(sorted(SAMPLES.values()))
    runs = {subprocess.run([sys.executable, "-c", script], input=texts, capture_output=True, text=True, check=True,
                           env={"PYTHONHASHSEED": seed, "PATH": "/usr/bin:/bin"}).stdout for seed in ("0", "1", "random")}
    assert len(runs) == 1


# ---- a running conversation keeps the bytes it was sent ----

def _result(i, text):
    return [{"role": "assistant", "content": [{"type": "tool_use", "id": f"toolu_{i}", "name": "Bash", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": text}]}]


def _mixed(i):
    # shortened by form 1, and with lines lost; sent as printed by form 2
    return "\n".join([f"src/m{i}.py:{n}:    a matched line of some length" for n in range(12)]
                     + [f"row {n} of result {i}" for n in range(20)])


START = [{"role": "user", "content": [{"type": "text", "text": "go"}]}]


def _send(messages, tier="light"):
    raw = json.dumps({"model": "claude-sonnet-5", "messages": messages}, ensure_ascii=False, separators=(",", ":")).encode()
    return json.loads(gateway._eco_compact(raw, tier)[0])["messages"]


def _sent_by_the_build_before(messages, tier="light"):
    return eco.compact_request({"messages": messages}, tier)[0]["messages"]


@pytest.fixture
def restart():
    def forget():
        for held in (forms._kept, forms._unsaved, forms._unread, forms._untouched):
            held.clear()
    forget()
    yield forget
    forget()


@pytest.mark.parametrize("tier", TIERS)
def test_the_old_turns_of_a_running_conversation_stay_and_a_new_result_is_whole(restart, tier):
    history = START + [m for i, text in enumerate([_mixed(0), SAMPLES["git-status"], SAMPLES["dedup-log"], SAMPLES["grep"]])
                       for m in _result(i, text)] + [{"role": "assistant", "content": [{"type": "text", "text": "seen"}]}]
    before = _sent_by_the_build_before(history, tier)
    assert before != history
    now = history + [{"role": "user", "content": "next"}]
    assert _send(now, tier)[:len(history)] == before
    now = history + _result(9, _mixed(9))
    sent = _send(now, tier)
    assert sent[:len(history)] == before
    assert sent[-1]["content"][0]["content"] == _mixed(9)
    restart()
    assert _send(now, tier) == sent


def test_every_turn_begins_with_the_turn_before_it_over_a_restart(restart):
    messages, last = START, []
    texts = [_mixed(0), SAMPLES["grep"], "short", SAMPLES["dedup-log"], _mixed(4), SAMPLES["git-status"], _mixed(6)]
    for i, text in enumerate(texts):
        messages = messages + _result(i, text)
        if i in (3, 5):
            restart()
        sent = _send(messages)
        assert sent[:len(last)] == last
        assert sent[-1]["content"][0]["content"] == eco_filters.compact_text(text, "light")[0]
        last = sent


def test_a_fork_sends_what_its_parent_sent(restart):
    parent = START + _result(0, _mixed(0))
    sent = _send(parent)
    restart()
    fork = parent + [{"role": "assistant", "content": "a"}, {"role": "user", "content": "other way"}]
    assert _send(fork)[:len(parent)] == sent


def test_list_content_and_a_result_without_an_id(restart):
    parts = [{"type": "text", "text": _mixed(0)}, {"type": "text", "text": _mixed(1)}]
    block = {"type": "tool_result", "tool_use_id": "toolu_0", "content": parts}
    messages = START + [{"role": "assistant", "content": "a"}, {"role": "user", "content": [block]}]
    assert _send(messages) == messages
    assert _send(messages + [{"role": "assistant", "content": "b"}])[:3] == messages
    bare = [{"role": "user", "content": [{"type": "tool_result", "content": _mixed(2)}]}, {"role": "assistant", "content": "b"}]
    assert _send(bare) == bare


def test_a_file_that_cannot_be_written_is_written_later(restart, monkeypatch):
    first = START + _result(0, _mixed(0))
    with monkeypatch.context() as m:
        m.setattr(forms.os, "open", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        _send(first)
    assert not forms.path().exists()
    second = first + _result(1, _mixed(1))
    assert _send(second) == second
    assert len(forms.path().read_text().split()) == 6   # the tier it was begun under, two lines of a key and a form
    restart()
    assert _send(second + [{"role": "assistant", "content": "b"}])[:len(second)] == second


def test_a_file_that_cannot_be_read_loses_no_line_and_is_read_later(restart, monkeypatch):
    old = START + _result(0, _mixed(0)) + [{"role": "assistant", "content": "a"}]
    before = _send(old)
    assert before == _sent_by_the_build_before(old) != old
    restart()
    new = START + _result(1, _mixed(1)) + [{"role": "assistant", "content": "a"}]
    with monkeypatch.context() as m:
        m.setattr(forms, "open", lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "denied")), raising=False)
        assert _send(new) == new
    assert _send(old) == before
    assert _send(new) == new


def test_a_cut_write_costs_only_its_own_line_and_an_old_file_is_trimmed(restart, monkeypatch):
    one, two, three, four, five = (f"{n:016x}" for n in range(1, 6))
    forms.path().parent.mkdir(parents=True, exist_ok=True)
    forms.path().write_text(f"begun light\n{one} 1-light\n{two} 2-aggressive\n{three} 9-light\n{four} raw\n00000000000")
    assert forms.form_of(five, False, "light") == "2-light"
    restart()
    assert [forms.form_of(key, True, "off") for key in (one, two, three, four, five)] == \
        ["1-light", "2-aggressive", "1-light", "raw", "2-light"]
    restart()
    monkeypatch.setattr(forms, "_KEEP", 2)
    assert forms.form_of(five, True, "off") == "2-light"
    assert forms.path().read_text() == f"begun light\n{five} 2-light\n{three} 1-light\n"


def test_the_file_holds_no_text_and_is_the_users_own(restart):
    _send(START + _result(0, _mixed(0)))
    assert re.fullmatch(r"\s*begun light\s+[0-9a-f]{16} 2-light\s*", forms.path().read_text())


# ---- a switch, to "off" too, is for results that are new ----

def _made(text, tier):
    return text if tier == "off" else eco_filters.compact_text(text, tier)[0]


@pytest.mark.parametrize("begun", ["off", *TIERS])
def test_every_turn_begins_with_the_turn_before_it_over_every_switch(restart, begun):
    # Each result in the form of the tier it was first sent under, whatever is set later; a restart in every second turn.
    messages, last, texts = START, [], [_mixed(0), *SAMPLES.values(), _mixed(1)]
    tiers = [begun, "off", "light", "off", "aggressive", "light", "off", "off", "aggressive", "off", "light", "aggressive"]
    assert len(tiers) == len(texts) and {(a, b) for a, b in zip(tiers, tiers[1:])} >= {("light", "off"), ("off", "light")}
    for i, (text, tier) in enumerate(zip(texts, tiers)):
        messages = messages + _result(i, text)
        if i % 2:
            restart()
        sent = _send(messages, tier)
        assert sent[:len(last)] == last, f"turn {i} under {tier}"
        assert sent[-1]["content"][0]["content"] == _made(text, tier)
        last = sent
    for tier in ("off", *TIERS):
        restart()
        assert _send(messages, tier) == last


@pytest.mark.parametrize("name", ["dedup-log", "grep"])
def test_off_leaves_a_result_shortened_that_was_sent_shortened(restart, name):
    # "dedup-log" is one both forms shorten alike: it had no line in the file, and off had nothing to go by.
    history = START + _result(0, SAMPLES[name]) + [{"role": "assistant", "content": "seen"}, {"role": "user", "content": "on"}]
    sent = _send(history[:3])
    assert sent != history[:3]
    restart()
    now = _send(history + _result(1, SAMPLES[name]), "off")
    assert now[:3] == sent and now[-1]["content"][0]["content"] == SAMPLES[name]


def test_what_off_still_leaves_out_is_booked_without_a_tier(restart):
    body = json.dumps({"messages": START + _result(0, SAMPLES["grep"])}).encode()
    shortened, stats = gateway._eco_compact(body, "light")
    assert gateway._eco_mode_of(stats) == "light"
    again, kept = gateway._eco_compact(body, "off")
    assert again == shortened and kept.bytes_saved == stats.bytes_saved > 0 and gateway._eco_mode_of(kept) is None
    new = json.dumps({"messages": START + _result(1, SAMPLES["grep"])}).encode()
    assert gateway._eco_compact(new, "off") == (new, eco.CompactionStats())


@pytest.mark.parametrize("begun", ["off", *TIERS])
def test_a_result_older_than_the_file_goes_by_the_tier_the_file_was_begun_under(restart, begun):
    # The daemon begins the file at its start, before the first request and before anybody can switch.
    history = START + [m for i, name in enumerate(SAMPLES) for m in _result(i, SAMPLES[name])] + _result(99, _mixed(99)) \
        + [{"role": "assistant", "content": "seen"}]
    before = _sent_by_the_build_before(history, begun)
    forms.begin(begun)
    assert forms.path().read_text().split() == ["begun", begun]
    for tier in ("off", *TIERS):
        restart()
        forms.begin(tier)   # a later start changes nothing
        assert _send(history + [{"role": "user", "content": "next"}], tier)[:len(history)] == before


def test_the_daemon_begins_the_file_at_its_start(restart, monkeypatch):
    def stop_there():
        raise OSError("no further in this test")
    config.save_pool(config.Pool(settings=config.Settings(eco_tier="light")))
    monkeypatch.setattr(daemon, "make_server", lambda host, port: None)
    monkeypatch.setattr(daemon.model_catalogue, "initialize", stop_there)
    with pytest.raises(OSError, match="no further in this test"):
        daemon.run_foreground()
    assert forms.path().read_text().split() == ["begun", "light"]


def test_a_very_long_line_of_slashes_is_refused_at_once():
    text = "/" * 200_000 + " x\n"
    started = time.perf_counter()
    assert eco_filters.find_paths(text) == text
    assert time.perf_counter() - started < 2


def test_a_config_that_cannot_be_read_does_not_stop_the_daemon(restart, monkeypatch):
    def stop_there():
        raise OSError("no further in this test")
    config.ensure_app_dir()
    config.CONFIG_FILE.write_text("{not json")
    monkeypatch.setattr(daemon, "make_server", lambda host, port: None)
    monkeypatch.setattr(daemon.model_catalogue, "initialize", stop_there)
    with pytest.raises(OSError, match="no further in this test"):
        daemon.run_foreground()


def test_with_eco_never_on_a_request_is_not_even_parsed(restart, monkeypatch):
    body = json.dumps({"messages": START + _result(0, SAMPLES["grep"])}).encode()
    with monkeypatch.context() as m:
        m.setattr(gateway.eco, "compact_request", lambda *a, **k: pytest.fail("looked at"))
        assert gateway._eco_compact(body, "off")[0] is body
    assert forms.path().read_text().split() == ["begun", "off"]
    # Switched on: what went out as printed stays so, what is new is shortened.
    now = START + _result(0, SAMPLES["grep"]) + _result(1, SAMPLES["grep"])
    sent = _send(now, "light")
    assert sent[:3] == now[:3] and sent[4] != now[4]
    assert _send(now, "off") == sent


# ---- a form that was released never changes ----

def test_released_forms_make_what_they_always_made():
    """Running conversations were sent what these made, so a change here changes
    their old turns. Leave a form as it is, put the new one beside it in
    eco_forms.FORMS, and add its line here."""
    made = {form: hashlib.sha256(json.dumps(
        [compact(text, tier) for tier in TIERS for _, text in CASES]).encode()).hexdigest()[:16]
        for form, compact in forms.FORMS.items()}
    assert made == {1: "cf07b4b1e8ab5681", 2: "5d055e0d649f1cc4"}
    assert forms.CURRENT == 2


def test_the_settings_page_says_what_this_form_does():
    en = json.loads((Path(eco.__file__).parent / "locales" / "en.json").read_text(encoding="utf-8"))
    page = (Path(eco.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    build = en["settings.eco.f.build_desc"]
    assert build in page and "first 5 warnings and 3 deprecation" in build and '"Compiling …" lines are left out' in build
    for number, key in ((eco_filters._ITEMS, "grep"), (eco_filters._ITEMS, "git_status"), (eco_filters._HUNK_LINES, "git_diff"),
                        (eco_filters._LINES, "listing")):
        assert str(number) in en[f"settings.eco.f.{key}_desc"]
    assert "app.js  (37 matches)\n" in eco_filters.grep_matches("\n".join(f"app.js:{i}:hit" for i in range(37)))
    assert "… +27 more" in eco_filters.grep_matches("\n".join(f"app.js:{i}:hit" for i in range(37)))
