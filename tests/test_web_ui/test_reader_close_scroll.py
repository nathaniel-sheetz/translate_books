"""Closing the reader's sheet leaves the page where the reader left it.

The close used to scroll the tapped sentence to the top, which lost the place
after a stray tap. The one scroll left undoes what a soft keyboard did to the
page, and it has two ways to go wrong: on desktop, where the classic sheet
focuses its textarea on open, it would undo the reader's own scrolling; and
after Remove text or Retranslate, its delayed half would land after the reload
and pull the page off the sentence the reload scrolled to.

JS has no runner here, so the wiring is asserted by reading the source (the
pattern in test_reader_bookmark_state.py).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "web_ui" / "static"
READER_JS = (STATIC / "reader.js").read_text(encoding="utf-8")


def _block(start: str, end: str) -> str:
    """The source from ``start`` up to the next ``end``."""
    assert READER_JS.count(start) == 1, f"expected exactly one {start!r}"
    at = READER_JS.index(start)
    return READER_JS[at:READER_JS.index(end, at)]


@pytest.fixture
def close_sheet() -> str:
    return _block("function closeSheet(", "\n    }\n")


@pytest.fixture
def focusin() -> str:
    return _block("document.addEventListener('focusin'", "\n    });\n")


class TestClose:
    def test_takes_no_sentence_to_scroll_to(self, close_sheet):
        assert close_sheet.startswith("function closeSheet() {")
        assert not re.search(r"closeSheet\([^)\s]", READER_JS)

    def test_scrolls_only_to_undo_the_keyboard(self, close_sheet):
        before, guard, after = close_sheet.partition("if (keyboardScrollY !== null) {")
        assert guard
        assert "scroll" not in re.sub(r"//.*", "", before)
        guarded, _, rest = after.partition("\n        }")
        assert guarded.count("window.scrollTo({ top: y,") == 2
        assert "keyboardScrollY = null;" in guarded
        assert "scroll" not in rest


class TestSavingThePosition:
    def test_desktop_never_saves_one(self, focusin):
        guard = re.search(r"if \(isDesktop \|\| keyboardScrollY !== null\) return;", focusin)
        assert guard
        assert guard.start() < focusin.index("keyboardScrollY = window.scrollY;")

    def test_first_position_wins_and_other_fields_are_ignored(self, focusin):
        save = focusin.index("keyboardScrollY = window.scrollY;")
        assert focusin.index("keyboardScrollY !== null) return;") < save
        assert focusin.index("t.tagName !== 'TEXTAREA' && t.tagName !== 'INPUT'") < save
        assert focusin.index("if (!t.closest('#bottom-sheet, #reader-sheet-v2')) return;") < save


@pytest.mark.parametrize("modal_close", ["closeRemoveModal();", "closeRetransModal();"])
def test_a_reload_that_scrolls_drops_the_saved_position_first(modal_close):
    commit = re.search(
        re.escape(modal_close) + r"(?:\s*//[^\n]*)*\s*"
        r"if \(scrollAnchor\) keyboardScrollY = null;\s*"
        r"closeSheet\(\);.*?loadAndRender\(scrollAnchor\)",
        READER_JS, re.S)
    assert commit, f"{modal_close} closes the sheet with the saved position still set"
