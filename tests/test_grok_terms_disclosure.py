"""The xAI terms disclosure has to reach the person adding the account, and
Help has to describe what the commands actually print.

The dashboard warning used to live only under Settings -> Routing -> Grok CLI,
which stays hidden until a Grok account exists, so someone adding a Grok
account from the Add-profile pane never saw it. And help.grok.body said both
commands show the warning first, which `cu grok` does not do.
"""

import json
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "claude_unlimited"
PAGE = (STATIC / "static" / "index.html").read_text(encoding="utf-8")
LOCALES = sorted(p.stem for p in (STATIC / "locales").glob("*.json"))


def _locale(code):
    return json.loads((STATIC / "locales" / f"{code}.json").read_text(encoding="utf-8"))


def _pane(section_id):
    """The markup from one Add-profile pane to the next, so an assertion cannot
    pass on a warning that sits in a different pane."""
    start = PAGE.index(f'id="{section_id}"')
    end = PAGE.index('id="manualPane"', start)
    return PAGE[start:end]


def test_the_add_profile_grok_pane_shows_the_terms_warning():
    pane = _pane("grokAddAccountPane")
    assert 'data-i18n="modal.add_profile.grok_pane_warning"' in pane


def test_every_locale_has_the_pane_warning_and_names_xai():
    for code in LOCALES:
        text = _locale(code)["modal.add_profile.grok_pane_warning"]
        assert text.strip(), code
        assert "xAI" in text, code


def test_the_grok_cli_pane_describes_the_grok_cli_rather_than_claude_code():
    # Under Settings -> Routing -> Grok CLI the client really is the grok CLI,
    # so the "this is Claude Code's traffic" sentence was wrong there. It now
    # belongs to the Add-profile warning, where the account is the one serving
    # Claude Code.
    for code in LOCALES:
        assert "Claude Code" not in _locale(code)["settings.grok_cli.identity"], code


def test_help_does_not_claim_cu_grok_prints_the_warning():
    # cu grok prints no terms warning (cli.grok); add-grok-account does.
    for code in LOCALES:
        body = _locale(code)["help.grok.body"]
        assert "add-grok-account" in body, code
    assert "Both commands show this warning" not in _locale("en")["help.grok.body"]
