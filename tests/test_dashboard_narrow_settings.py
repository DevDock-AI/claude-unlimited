"""`.section` clips what is wider than itself, so a wide control in Settings has
to wrap or scroll, or its right end cannot be reached at all."""
import re
from pathlib import Path

PAGE = (Path(__file__).resolve().parent.parent / "claude_unlimited" / "static" / "index.html").read_text(encoding="utf-8")


def test_the_models_parity_table_scrolls_inside_its_card():
    assert re.search(r'<div class="parity-scroll">\s*<table[^>]* id="parityTable">', PAGE)
    assert re.search(r"\.parity-scroll \{[^}]*overflow-x: auto", PAGE)


def test_button_rows_in_settings_wrap_on_a_narrow_screen():
    narrow = re.search(r"@media \(max-width: 860px\) \{(.*?)\n  \}", PAGE, re.S)[1]
    assert re.search(r"\.set-panes \.seg-row, \.section-head\.with-actions \{ flex-wrap: wrap; \}", narrow)
