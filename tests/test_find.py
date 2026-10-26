"""Ctrl+F: the find bar, its match counter, stepping between hits, and following tabs.

The counts are checked against MuPDF's own search, a phrase that wraps onto the next
line has to come back as one match covering both lines, and the current hit has to be
visibly on screen in the current gray theme.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, Qt, QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def settle(win) -> None:
    """Wait for the typing pause and the background scan to finish."""
    for _ in range(200):
        spin(20)
        if not win.find_bar._pause.isActive() and not win.search.running:
            break
    spin(60)


def search(win, text: str) -> None:
    win.find_bar.field.setText(text)
    settle(win)


def changed_gray_pixels(before, after) -> int:
    count = 0
    for y in range(0, before.height(), 2):
        for x in range(0, before.width(), 2):
            previous = before.pixelColor(x, y)
            color = after.pixelColor(x, y)
            if (
                previous != color
                and color.red() == color.green() == color.blue()
                and 50 < color.red() < 245
            ):
                count += 1
    return count


def mupdf_count(path: Path, needle: str) -> int:
    doc = pymupdf.open(path)
    total = sum(len(page.search_for(needle)) for page in doc)
    doc.close()
    return total


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-find-"))
    sample = workdir / "sample.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", sample)

    wrapped = workdir / "wrapped.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "the quick brown fox", fontsize=12)
    page.insert_text((72, 116), "jumps over the lazy dog", fontsize=12)
    page.insert_text((72, 140), "Fox and FOX and fox", fontsize=12)
    page.insert_text((72, 164), "Emberleaf once", fontsize=12)
    doc.save(wrapped)
    doc.close()

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    win.activateWindow()
    spin(150)

    # --- 1. nothing open: Ctrl+F does nothing -------------------------------
    assert not win.act_find.isEnabled(), "Find must be off with nothing open"
    win.open_find()
    assert not win.find_bar.isVisible(), "the find bar needs a document"

    assert win.open_path(sample)
    spin(400)
    view = win.view

    # --- 2. Ctrl+F opens the bar with the field focused ----------------------
    QTest.keyClick(view, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    spin(50)
    assert win.find_bar.isVisible(), "Ctrl+F should open the find bar"
    assert win.find_bar.field.hasFocus(), "the query field should take the focus"

    # Single-letter tool shortcuts must not swallow letters typed into the field.
    win.act_text.setChecked(True)
    QTest.keyClicks(win.find_bar.field, "st")
    assert win.find_bar.query == "st", f"typed text went astray: {win.find_bar.query!r}"
    assert view.tool is Tool.TEXT, "typing 's' in the find bar switched tools"
    win.find_bar.field.clear()
    win.act_select.setChecked(True)

    # --- 3. counts agree with MuPDF, and the first hit is selected -----------
    win.find_bar.field.clear()
    settle(win)
    before_search = view.viewport().grab().toImage()
    search(win, "Emberleaf")
    expected = mupdf_count(sample, "Emberleaf")
    assert expected > 5, expected
    assert len(win.search.matches) == expected, (len(win.search.matches), expected)
    assert win.find_bar.status.text() == f"1 of {expected}", win.find_bar.status.text()
    assert win._find_current == win.search.matches[0]
    assert view._search_hits, "the canvas should be showing the hits"
    after_search = view.viewport().grab().toImage()
    assert changed_gray_pixels(before_search, after_search) > 20, (
        "the current hit should be visible in the gray theme"
    )

    # Case folding is on by default, and Match case turns it off.
    search(win, "emberleaf")
    assert len(win.search.matches) == expected, "search should ignore case by default"
    win.find_bar.case_box.setChecked(True)
    settle(win)
    assert win.search.matches == [], "no lower-case 'emberleaf' in the sample"
    assert win.find_bar.status.text() == "No matches"
    assert win.find_bar.field.property("failed") is True
    win.find_bar.case_box.setChecked(False)
    settle(win)
    assert len(win.search.matches) == expected
    assert win.find_bar.field.property("failed") is False

    # --- 4. next / previous step through hits and wrap ----------------------
    win.find_next()
    assert win.find_bar.status.text() == f"2 of {expected}", win.find_bar.status.text()
    win.find_previous()
    win.find_previous()
    assert win.find_bar.status.text() == f"{expected} of {expected}", "previous should wrap"
    last = win.search.matches[-1]
    spin(100)
    assert view.current_page == last.pno, (view.current_page, last.pno)
    assert win.page_spin.value() == last.pno + 1, "the page box should follow the hit"
    win.find_next()
    assert win.find_bar.status.text() == f"1 of {expected}", "next should wrap"
    assert view.current_page == win.search.matches[0].pno

    # Enter and Shift+Enter in the field do the same.
    QTest.keyClick(win.find_bar.field, Qt.Key.Key_Return)
    assert win.find_bar.status.text() == f"2 of {expected}"
    QTest.keyClick(win.find_bar.field, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert win.find_bar.status.text() == f"1 of {expected}"

    # --- 5. a search starts from the page being read --------------------------
    view.goto_page(3)
    spin(100)
    search(win, "renders this page")
    current = win._find_current
    assert current is not None and current.pno == 3, (
        "the first hit chosen should be on the page being read, not page 1"
    )

    # --- 6. editing a page keeps the hit the bar is on ------------------------
    from emberleaf.commands import AddHighlight, AnnotRef

    before = list(win.search.matches)
    win.undo_stack.push(
        AddHighlight(
            doc=win.doc,
            ref=AnnotRef(3),
            rects=[pymupdf.Rect(72, 120, 300, 134)],
            color=(1.0, 0.8, 0.3),
        )
    )
    spin(100)
    assert win.search.matches == before, "a highlight does not change the text"
    assert win._find_current == current, "the current hit should survive the edit"

    # --- 7. a phrase that wraps is one match over two lines -----------------
    assert win.open_path(wrapped)
    spin(400)
    assert win.find_bar.isVisible(), "the bar stays open across tabs"
    search(win, "fox jumps")
    assert len(win.search.matches) == 1, win.search.matches
    assert len(win.search.matches[0].rects) == 2, "one rectangle per line"
    sample_tab = win.tabs.tab_at(0)
    assert not sample_tab.view._search_hits, "the background tab's hits should go"

    search(win, "fox")
    assert len(win.search.matches) == 4, len(win.search.matches)
    win.find_bar.case_box.setChecked(True)
    settle(win)
    assert len(win.search.matches) == 2, "only the two lower-case 'fox'es"
    win.find_bar.case_box.setChecked(False)
    search(win, "Emberleaf")
    assert len(win.search.matches) == 1

    # Switching back searches the tab now in front.
    win.tabs.setCurrentIndex(0)
    settle(win)
    assert win._find_tab is sample_tab
    assert win.search.doc is sample_tab.doc
    assert len(win.search.matches) == expected, "the tab in front gets its own hits"
    assert sample_tab.view._search_hits, "the tab in front should show its hits"
    assert not win.tabs.tab_at(1).view._search_hits, "and the other tab's are gone"

    # --- 8. Esc closes the bar and wipes the hits ---------------------------
    win.find_bar.field.setFocus()
    QTest.keyClick(win.find_bar.field, Qt.Key.Key_Escape)
    spin(50)
    assert not win.find_bar.isVisible()
    assert not sample_tab.view._search_hits, "closing the bar should clear the hits"
    assert not win.view._search_hits, "no find highlight should remain on the page"

    # F3 with the bar closed brings it back, query intact.
    win.find_next()
    settle(win)
    assert win.find_bar.isVisible() and win.find_bar.query == "Emberleaf"
    assert len(win.search.matches) == expected

    # --- 9. closing the searched tab leaves nothing dangling -----------------
    for tab in win.tabs.tabs():
        tab.doc.dirty = False  # skip the unsaved-highlight prompt from step 6
    while win.tabs.count():
        assert win.close_current_tab()
        spin(50)
    assert not win.find_bar.isVisible(), "the bar goes when the last document does"
    assert win.search.doc is None

    win.close()
    store.close()
    app.processEvents()
    print("find: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
