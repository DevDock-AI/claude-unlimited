"""ECO's filters, second form: nothing is left out without being named.

The first form (eco.py) cut some lines without a word: `grep_matches` kept 5 of
the lines that were no match, `git_status` skipped every line that was no
status line, `git_log` dropped whatever was printed after a diff. A model that
is not told has no reason to look again. Two rules here:

1. A filter for a list rewrites a text only when it knows the shape of EVERY
   line. One line it does not know, and it leaves the text alone. A build log
   always shows the lines it does not know.
2. What it leaves out is counted and named in the text itself, in the last line:

       … 90 lines in, 50 shown, 40 left out: 40 matches past the first 10 of a file (ECO)

   `_close` refuses numbers that do not add up, and that filter then leaves
   the text alone.

Detection, tiers and limits stay eco.py's. dedup-log and smart-truncate already
say in place what went, so they keep their wording ("… (39 duplicate lines,
ECO)", "… +4820 lines truncated (ECO)"); only the count of the first one's cap
is made exact.

Pure, like eco.py. A form that was released never changes: conversations that
got it are sent the same bytes on every later turn (eco_forms.py). A better
filter is a new form.
"""

from __future__ import annotations

import json
import re
from typing import Callable, Iterable, Optional

from . import eco
from .eco import MARKER, _plural

_ITEMS = 10          # shown per file, status group and folder
_FOLDERS = 20
_LINES = 200         # tree, ls and git log
_HUNK_LINES = 100


def _lines(text: str) -> tuple[list[str], str]:
    """The lines, and the newline the text ends with (which is no line)."""
    return (text[:-1].split("\n"), "\n") if text.endswith("\n") else (text.split("\n"), "")


def _close(out: list[str], end: str, lines_in: int, shown: int, left: Iterable[tuple[int, str]], note: str = "") -> str:
    left = [(n, what) for n, what in left if n]
    gone = sum(n for n, _ in left)
    if shown + gone != lines_in:
        raise ValueError(f"{lines_in} lines in, {shown} shown, {gone} named as left out")
    named = ": " + ", ".join(f"{n} {what}" for n, what in left) if left else ""
    last = f"… {_plural(lines_in, 'line')} in, {shown} shown, {gone} left out{named}{note} ({MARKER})"
    return "\n".join([*out, last]) + end


# ---- grep ---------------------------------------------------------------------------------------------------------

def grep_matches(text: str) -> str:
    """`path:line:content`, grouped while the path stays the same: the order is
    the tool's, so two searches printed one after the other stay two."""
    lines, end = _lines(text)
    files: list[tuple[str, list[str]]] = []
    for line in lines:
        m = eco._GREP_LINE.match(line)
        if m is None:
            return text
        path = m.group("path")
        if not files or files[-1][0] != path:
            files.append((path, []))
        files[-1][1].append(line[len(path) + 1:])
    out: list[str] = []
    left = 0
    for path, hits in files:
        out.append(f"{path}  ({_plural(len(hits), 'match')})")
        out.extend(f"    {hit}" for hit in hits[:_ITEMS])
        if len(hits) > _ITEMS:
            out.append(f"    … +{len(hits) - _ITEMS} more")
            left += len(hits) - _ITEMS
    return _close(out, end, len(lines), len(lines) - left, [(left, f"matches past the first {_ITEMS} of a file")])


# ---- git status ---------------------------------------------------------------------------------------------------

_STATUS_LINE = re.compile(r"^(\?\?|!!|(?!  )[ MTADRCU]{2}) (\S.*)$")
_STATUS_HEAD = re.compile(r"^(?:## |On branch )\S")


def _status_name(code: str) -> str:
    named = {"??": "? Untracked", "!!": "! Ignored", " M": "~ Modified", " D": "~ Deleted"}.get(code)
    if named:
        return named
    if "U" in code or code in ("AA", "DD"):
        return "! Conflict"
    return "+ Staged" if code[1] == " " else "~ Modified" if code[0] == " " else "~ Staged and modified"


def git_status(text: str) -> str:
    """Short format, with or without its branch line. Grouped by git's own two
    letters, which stay in the heading."""
    lines, end = _lines(text)
    out = lines[:1] if _STATUS_HEAD.match(lines[0]) else []
    shown = len(out)
    groups: dict[str, list[str]] = {}
    for line in lines[shown:]:
        m = _STATUS_LINE.match(line)
        if m is None:
            return text
        groups.setdefault(m.group(1), []).append(m.group(2))
    left = 0
    for code, paths in groups.items():
        out.append(f"{_status_name(code)} [{code}]: {len(paths)}")
        out.extend(f"    {path}" for path in paths[:_ITEMS])
        shown += len(paths[:_ITEMS])
        if len(paths) > _ITEMS:
            out.append(f"    … +{len(paths) - _ITEMS} more")
            left += len(paths) - _ITEMS
    return _close(out, end, len(lines), shown, [(left, f"paths past the first {_ITEMS} of a group")])


# ---- build and test logs ------------------------------------------------------------------------------------------

_FAILURE = re.compile(r"\b(?:errors?|fail(?:s|ed|ures?)?|fatal|panic(?:ked)?|exception|traceback)\b", re.IGNORECASE)


def _build_kind(line: str) -> str:
    if not line.strip():
        return "blank"
    if _FAILURE.search(line):
        return "failure"
    if eco._DEPRECATION.search(line):
        return "deprecation"
    if eco._WARN_LINE.search(line):
        return "warning"
    return "compiling" if line.lstrip().startswith("Compiling ") else "other"


def build_output(text: str) -> str:
    """Every line is one of six kinds, and "other" and "failure" are always
    shown, in place. A warning that a line of another kind follows is shown too:
    that line may be its detail, and would read as the warning before it."""
    lines, end = _lines(text)
    kinds = [_build_kind(line) for line in lines]
    room = {"warning": 5, "deprecation": 3, "compiling": 0, "blank": 0}
    left = dict.fromkeys(room, 0)
    out: list[str] = []
    for at, (line, kind) in enumerate(zip(lines, kinds)):
        followed = kind in ("warning", "deprecation") and kinds[at + 1:at + 2] == ["other"]
        if kind in room and not followed:
            if not room[kind]:
                left[kind] += 1
                continue
            room[kind] -= 1
        out.append(line)
    return _close(out, end, len(lines), len(out), [
        (left["compiling"], '"Compiling" lines'), (left["warning"], "more warning lines"),
        (left["deprecation"], "more deprecation lines"), (left["blank"], "blank lines")])


# ---- tree, ls, find -----------------------------------------------------------------------------------------------

_TREE_ROW = re.compile(r"^[│\s]*[├└]── ")
_TREE_FOOTER = re.compile(r"^\s*\d+ director(?:y|ies)(?:, \d+ files?)?\s*$")


def tree(text: str) -> str:
    lines, end = _lines(text)
    footer = lines[-1:] if _TREE_FOOTER.match(lines[-1]) else []
    body = lines[:len(lines) - len(footer)]
    blank = 1 if footer and body and not body[-1].strip() else 0
    rows = body[:len(body) - blank]
    if len(rows) <= _LINES or not all(_TREE_ROW.match(row) for row in rows[1:]):
        return text
    left = len(rows) - _LINES
    return _close([*rows[:_LINES], f"… +{left} more", *footer], end, len(lines), _LINES + len(footer),
                  [(left, f"entries past the first {_LINES} lines"), (blank, "blank line")])


# Mode, links, owner, group, size (or a device's two numbers) and one of ls's
# three ways to write a time.
_LS_ROW = re.compile(r"^(?P<type>[-dlbcps])[rwxsStT-]{9}[.+@]?\s+\d+\s+\S+\s+\S+\s+(?:\d+,\s*)?[\d.,]+[KMGTPE]?\s+"
                     r"(?:[^\W\d]{3,}\.?\s+\d{1,2}\s+(?:\d{2}:\d{2}|\d{4})"
                     r"|\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2}(?:\.\d+)? [+-]\d{4})?) (?P<name>.+)$")


def ls_listing(text: str) -> str:
    lines, end = _lines(text)
    total = lines[:1] if re.match(r"^total \S+$", lines[0]) else []
    names: list[str] = []
    folders: list[str] = []
    counts: dict[str, int] = {}
    for line in lines[len(total):]:
        m = _LS_ROW.match(line)
        if m is None:
            return text
        name = m.group("name")
        if m.group("type") == "d" and name.rstrip("/") in eco._NOISY_DIRS:
            folders.append(name.rstrip("/"))
            continue
        names.append(name + "/" if m.group("type") == "d" and not name.endswith("/") else name)
        ext = name.rpartition(".")[2] if "." in name[1:] else "(no ext)"
        counts[ext] = counts.get(ext, 0) + 1
    past = max(len(names) - _LINES, 0)
    out = [*total, *names[:_LINES], *([f"… +{past} more"] if past else []),
           *(["— " + ", ".join(f"{ext} {n}" for ext, n in sorted(counts.items()))] if counts else [])]
    return _close(out, end, len(lines), len(total) + len(names) - past,
                  [(past, f"entries past the first {_LINES}"), (len(folders), f"build folders ({', '.join(folders)})")],
                  "; only names shown, without the mode, links, owner, size and date columns")


# One search per line. A pattern anchored at both ends goes quadratic on a long
# line of slashes, and every other request waits for it.
_NOT_PATH = re.compile(r"[\s:]")


def find_paths(text: str) -> str:
    lines, end = _lines(text)
    folders: dict[str, list[str]] = {}
    for line in lines:
        cut = line.rstrip("/").rfind("/") + 1
        if not cut or _NOT_PATH.search(line):
            return text
        folders.setdefault(line[:cut], []).append(line[cut:])
    out: list[str] = []
    shown = left = 0
    for folder, names in list(folders.items())[:_FOLDERS]:
        out.append(f"{folder}  ({_plural(len(names), 'entry')})")
        out.extend(f"    {name}" for name in names[:_ITEMS])
        shown += len(names[:_ITEMS])
        if len(names) > _ITEMS:
            out.append(f"    … +{len(names) - _ITEMS} more")
            left += len(names) - _ITEMS
    more = list(folders.values())[_FOLDERS:]
    return _close(out, end, len(lines), shown,
                  [(left, f"paths past the first {_ITEMS} of a folder"),
                   (sum(map(len, more)), f"paths in {len(more)} more folders")],
                  "; grouped by folder, not in the order printed")


# ---- git log and git diff -----------------------------------------------------------------------------------------

_DIFF_HEAD = re.compile(r"^(?:old mode|new mode|deleted file mode|new file mode|copy from|copy to|rename from"
                        r"|rename to|similarity index|dissimilarity index|index) ")
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


class _Unknown(Exception):
    """A line this filter does not know: the text stays as it is."""


def _file_diff(lines: list[str], at: int) -> tuple[int, list[tuple[int, int]]]:
    """lines[at] is a `diff --git` line. Where this file's diff ends, and where
    each hunk starts and ends: a hunk says itself how many lines it has, so
    whatever is printed after the diff is never taken for a part of it."""
    at += 1
    while at < len(lines) and _DIFF_HEAD.match(lines[at]):
        at += 1
    if at < len(lines) and re.match(r"^Binary files .* differ$", lines[at]):
        return at + 1, []
    if at + 1 < len(lines) and lines[at].startswith("--- ") and lines[at + 1].startswith("+++ "):
        at += 2
    hunks = []
    while at < len(lines) and (m := _HUNK.match(lines[at])):
        old, new = int(m.group(1) or 1), int(m.group(2) or 1)
        start = at
        at += 1
        while old or new:
            sign = lines[at][:1] if at < len(lines) else None
            if sign == "\\":
                pass
            elif sign in ("-", "+", " ", ""):   # an empty line is an empty context line whose space was trimmed
                old -= sign != "+"
                new -= sign != "-"
            else:
                raise _Unknown
            if old < 0 or new < 0:
                raise _Unknown
            at += 1
        if at < len(lines) and lines[at].startswith("\\ "):
            at += 1
        hunks.append((start, at))
    return at, hunks


def git_diff(text: str) -> str:
    lines, end = _lines(text)
    out: list[str] = []
    at = left = 0
    while at < len(lines):
        if not eco._DIFF_HEADER.match(lines[at]):
            raise _Unknown
        stop, hunks = _file_diff(lines, at)
        body = [line for a, b in hunks for line in lines[a + 1:b]]
        out.append(f"{lines[at][len('diff --git '):]}  +{sum(line.startswith('+') for line in body)}"
                   f" -{sum(line.startswith('-') for line in body)}")
        out.extend(lines[at + 1:hunks[0][0] if hunks else stop])
        for a, b in hunks:
            kept = min(b, a + 1 + _HUNK_LINES)
            out.extend(lines[a:kept])
            if kept < b:
                out.append(f"… +{_plural(b - kept, 'line')} of hunk omitted ({MARKER})")
                left += b - kept
        at = stop
    if not left:
        return text
    return _close(out, end, len(lines), len(lines) - left, [(left, f"lines past the first {_HUNK_LINES} of a hunk")])


_LOG_LINE = re.compile(r"^(?:commit [0-9a-f]{7,40}(?: \(.*\))?"
                       r"|(?:Merge|Author|AuthorDate|Date|Commit|CommitDate|Reflog(?: message)?|Notes(?: \(.*\))?): ?.*"
                       r"|    .*|\s*|---"
                       r"| .* \| +(?:\d+(?: [+-]+)?|Bin(?: .*)?|Unmerged)"
                       r"| \d+ files? changed.*"
                       r"| (?:create|delete) mode \d+ .*| mode change .*| (?:rename|copy) .*"
                       r"|[MTADRCUX]\d*\t.*)$")


def git_log(text: str) -> str:
    lines, end = _lines(text)
    out: list[tuple[str, int]] = []   # a line, and how many lines it says are left out (0: it is itself one of them)
    at = 0
    while at < len(lines):
        if eco._DIFF_HEADER.match(lines[at]):
            start = at
            while at < len(lines) and eco._DIFF_HEADER.match(lines[at]):
                at, _ = _file_diff(lines, at)
            out.append((f"… diff body omitted, {_plural(at - start, 'line')} ({MARKER})", at - start))
        elif _LOG_LINE.match(lines[at]):
            out.append((lines[at], 0))
            at += 1
        else:
            raise _Unknown
    kept, cut = out[:_LINES], out[_LINES:]
    diffs = sum(n for _, n in kept)
    past = sum(n or 1 for _, n in cut)
    if not diffs and not past:
        return text
    rows = [line for line, _ in kept] + ([f"… +{past} more"] if cut else [])
    return _close(rows, end, len(lines), sum(not n for _, n in kept),
                  [(diffs, "lines of diff"), (past, f"lines past the first {_LINES}")])


# ---- any text -----------------------------------------------------------------------------------------------------

def dedup_log(text: str) -> str:
    """eco.dedup_log, whose cap counted the lines it had left after collapsing
    instead of the lines that were printed."""
    out = eco.dedup_log(text)
    if len(out.split("\n")) <= eco.MAX_LINES:
        return out
    lines, end = _lines(text)
    kept: list[str] = []
    at = 0
    while at < len(lines) and len(kept) < eco.MAX_LINES:
        run = 1
        while lines[at].strip() and at + run < len(lines) and lines[at + run] == lines[at]:
            run += 1
        kept.append(lines[at])
        if run > 1 and len(kept) < eco.MAX_LINES:
            kept.append(f"… ({_plural(run - 1, 'duplicate line')}, {MARKER})")
            at += run
        else:
            at += 1
    if at < len(lines):
        kept.append(f"… +{_plural(len(lines) - at, 'line')} truncated ({MARKER})")
    return "\n".join(kept) + end


FILTERS: dict[str, Callable[[str], str]] = {
    "git-diff": git_diff,
    "smart-truncate": eco.smart_truncate,
    "build-output": build_output,
    "tree": tree,
    "git-status": git_status,
    "git-log": git_log,
    "find": find_paths,
    "grep": grep_matches,
    "ls": ls_listing,
    "dedup-log": dedup_log,
}


def _wire(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8", "surrogatepass"))


def apply_filter(name: str, text: str) -> str:
    try:
        out = eco.never_worse(text, FILTERS[name](text))
        # Marked, so that a second pass leaves it alone (eco.already_compacted).
        # Shorter in bytes too: the gateway sends the whole request as it came
        # when shortening did not make it smaller, and would then shorten this
        # text a turn later, once another result does.
        return out if out != text and eco.already_compacted(out) and _wire(out) < _wire(text) else text
    except Exception:
        # _Unknown, a count that does not add up, or a bug: the original is
        # always right.
        return text


def compact_text(text: str, tier: str) -> tuple[str, Optional[str]]:
    allowed = eco.TIERS.get(tier, ())
    if not allowed or not text or not eco.MIN_COMPACT_SIZE <= len(text) <= eco.RAW_CAP:
        return text, None
    for name in eco.detect_all(text):
        if name in allowed:
            out = apply_filter(name, text)
            if out != text:
                return out, name
    return text, None
