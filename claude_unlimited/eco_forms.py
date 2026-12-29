"""Which form of ECO's filters each tool result was first sent in.

Every request carries the whole conversation, and ECO shortens every tool
result in it again. So a filter that changes, and a change of ECO's mode,
rewrites the old turns of every conversation that is running, and their prompt
cache is lost. Each result is therefore sent in one form, chosen once: as
printed, or what a form of the filters makes of it under a mode.

* A result the conversation has not gone on past (no assistant message after
  it) is new: the current form under the mode that is set, or as printed with
  ECO off.
* A result it has gone on past, and that is not in the file, was sent before
  there was a file: the first form under the mode that was set when the file
  was begun, or as printed when ECO was off then.
* Either way the choice goes into the file, and every later turn, resumed
  session and restart sends the same bytes.

The file, eco_forms.txt, has a line for each result that ECO would shorten: a
hash and the form, no text of a conversation. With ECO never switched on it
holds one line, and requests are not looked at.
"""

from __future__ import annotations

import hashlib
import os
import sys
import threading
from pathlib import Path
from typing import Optional

from . import config, eco, eco_filters

FORMS = {1: eco.compact_text, 2: eco_filters.compact_text}
CURRENT = max(FORMS)
RAW = "raw"
_BEGUN = "begun"       # the line that names the mode the file was begun under
_KEEP = 300_000        # lines, the newest: 7 MB on disk
_UNTOUCHED = 100_000

_lock = threading.Lock()
_kept: dict[Path, dict[str, str]] = {}      # the file as this process knows it
_unsaved: dict[Path, dict[str, str]] = {}   # chosen, but the file could not be written yet
_unread: set[Path] = set()                  # there is a file, and it could not be read
_untouched: set[int] = set()                # results no form shortens, so later turns need not try again


def path() -> Path:
    return config.APP_DIR / "eco_forms.txt"


def _name(form: int, tier: str) -> str:
    return RAW if tier == "off" else f"{form}-{tier}"


_MADE = {_name(form, tier): (compact, tier) for tier in eco.TIERS if tier != "off" for form, compact in FORMS.items()}


def _rows(forms: dict[str, str]) -> str:
    return "".join(f"{key} {form}\n" for key, form in forms.items())


def _load(target: Path) -> dict[str, str]:
    kept: dict[str, str] = {}
    try:
        with open(target, encoding="ascii", errors="replace") as fh:
            for line in fh:
                key, _, form = line.strip().partition(" ")
                if (len(key) == 16 and (form == RAW or form in _MADE)) or (key == _BEGUN and form in eco.TIERS):
                    kept[key] = sys.intern(form)   # any other line is a write cut short
        _unread.discard(target)
        if len(kept) > _KEEP:
            begun = {key: kept[key] for key in (_BEGUN,) if key in kept}
            kept = {**begun, **dict(list(kept.items())[-_KEEP:])}
            tmp = target.with_suffix(".txt.tmp")
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="ascii") as fh:
                fh.write(_rows(kept))
            tmp.replace(target)
    except FileNotFoundError:
        _unread.discard(target)
    except OSError:
        if not kept:
            _unread.add(target)
    return kept


def _save(target: Path) -> None:
    waiting = _unsaved.get(target)
    if not waiting:
        return
    try:
        config.ensure_app_dir()
        with open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w", encoding="ascii") as fh:
            fh.write("\n" + _rows(waiting))   # a line of its own, whatever a full disk left of the last write
    except OSError:
        return   # with the next choice again; until then this process remembers it
    _unsaved[target] = {}


def _file(target: Path, tier: str) -> dict[str, str]:
    if target not in _kept or target in _unread:
        _kept[target] = {**_load(target), **_kept.get(target, {})}
    kept = _kept[target]
    if _BEGUN not in kept and target not in _unread:
        kept[_BEGUN] = _unsaved.setdefault(target, {})[_BEGUN] = tier
    return kept


def begin(tier: str) -> None:
    """Begins the file, when there is none yet, under the mode that is set. The
    daemon does it at its start: the results that running conversations already
    hold were sent under that mode, whatever is set a moment later."""
    target = path()
    with _lock:
        _file(target, tier)
        _save(target)


def nothing_to_do(tier: str) -> bool:
    """ECO is off and has never shortened anything, so no request needs a look."""
    if tier != "off":
        return False
    target = path()
    with _lock:
        kept = _file(target, tier)
        _save(target)
        return target not in _unread and kept == {_BEGUN: "off"}


def form_of(key: str, gone_past: bool, tier: str) -> str:
    target = path()
    with _lock:
        kept = _file(target, tier)
        form = kept.get(key)
        if form is None:
            # A file that is there but cannot be read says nothing about this
            # result; most are of the current form.
            form = _name(1, kept[_BEGUN]) if gone_past and target not in _unread else _name(CURRENT, tier)
            kept[key] = _unsaved.setdefault(target, {})[key] = form
        _save(target)
        return form


def _known(key: str, tier: str) -> tuple[Optional[str], str]:
    """The form this result was sent in, or None, and the mode the file was
    begun under."""
    with _lock:
        kept = _file(path(), tier)
        _save(path())
        return kept.get(key), kept.get(_BEGUN, tier)


def shorten(tool_use_id, gone_past: bool, text: str, tier: str) -> tuple[str, Optional[str]]:
    """eco.compact_request's `shorten`."""
    if not eco.MIN_COMPACT_SIZE <= len(text) <= eco.RAW_CAP:
        return text, None
    if not isinstance(tool_use_id, str):   # nothing to know it by later
        return FORMS[CURRENT](text, tier)
    # With the text: a client may number its tool calls from 1 in every conversation.
    key = hashlib.sha256(f"{tool_use_id}\0{text}".encode("utf-8", "surrogatepass")).hexdigest()[:16]
    form, begun = _known(key, tier)
    if form is None:
        looked_at = hash((key, tier, begun))
        if looked_at in _untouched:
            return text, None
        if all(compact(text, each)[1] is None for each in {tier, begun} for compact in FORMS.values()):
            if len(_untouched) >= _UNTOUCHED:
                _untouched.clear()
            _untouched.add(looked_at)
            return text, None
        form = form_of(key, gone_past, tier)
    if form == RAW:
        return text, None
    compact, sent_under = _MADE[form]
    return compact(text, sent_under)
