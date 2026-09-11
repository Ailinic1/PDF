"""The chapters panel: real outlines, detected headings, navigation and filtering."""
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
from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import PdfDocument  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.outline import detect, from_toc  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_for_chapters(win, timeout_ms: int = 5000) -> None:
    """The finder runs on a worker thread; give it a moment to report back."""
    waited = 0
    while waited < timeout_ms and win.chapters.tree.topLevelItemCount() == 0:
        spin(100)
        waited += 100


def tree_titles(win) -> list[tuple[int, str]]:
    """(depth, title) for every visible row, in order."""
    rows = []

    def walk(item, depth):
        rows.append((depth, item.text(0)))
        for index in range(item.childCount()):
            walk(item.child(index), depth + 1)

    for index in range(win.chapters.tree.topLevelItemCount()):
        walk(win.chapters.tree.topLevelItem(index), 0)
    return rows


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-chapters-"))
    book = workdir / "book.pdf"
    shutil.copy(ROOT / "tests/out/book.pdf", book)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1200, 840)
    win.show()

    # --- 1. a document with a real outline ----------------------------------
    assert win.open_path(book)
    spin(300)
    wait_for_chapters(win)
    rows = tree_titles(win)
    print("outline tree:")
    for depth, title in rows:
        print("   " + "  " * depth + title)
    assert win.chapters.tree.topLevelItemCount() == 3, "expected three parts"
    assert rows[0] == (0, "Part One: Foundations"), rows[0]
    assert rows[1] == (1, "What a PDF really is"), rows[1]
    assert "Document outline" in win.chapters.status.text(), win.chapters.status.text()

    # --- 2. clicking an entry navigates -------------------------------------
    target = win.chapters.tree.topLevelItem(2)  # Part Three, page 3
    win.chapters._on_item_activated(target, 0)
    spin(250)
    print("clicked 'Part Three: Rendering' -> now on page", win.view.current_page + 1)
    assert win.view.current_page == 2, win.view.current_page
    assert win.page_spin.value() == 3, win.page_spin.value()

    # --- 3. the current chapter tracks scrolling ----------------------------
    # The highlight follows the *last* chapter that has started, i.e. the deepest
    # section the reader is currently inside, not its parent part.
    win.view.goto_page(1)
    spin(250)
    current = win.chapters.tree.currentItem()
    print("scrolled to page 2 -> highlighted chapter:", current.text(0))
    assert current.text(0) == "Highlights and quads", current.text(0)
    win.view.goto_page(0)
    spin(250)
    current = win.chapters.tree.currentItem()
    print("scrolled to page 1 -> highlighted chapter:", current.text(0))
    assert current.text(0) == "Objects and streams", current.text(0)

    # --- 4. filtering keeps ancestors ---------------------------------------
    win.chapters.filter_box.setText("freetext")
    spin(120)
    visible = [t for _d, t in tree_titles(win) if not _hidden(win, t)]
    print("filter 'freetext' shows:", visible)
    assert "FreeText" in visible
    assert "Part Two: Annotations" in visible, "a match should keep its parent visible"
    assert "Rasterising a page" not in visible
    win.chapters.filter_box.clear()
    spin(120)

    # --- 5. a document with no outline falls back to detection --------------
    plain = workdir / "plain.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", plain)
    assert win.open_path(plain)
    spin(300)
    wait_for_chapters(win)
    rows = tree_titles(win)
    print("detected tree:", [t for _d, t in rows])
    assert len(rows) == 5, rows
    assert "Detected headings" in win.chapters.status.text(), win.chapters.status.text()
    assert rows[0][1] == "Sample document - page 1"

    # --- 6. a document with neither says so ---------------------------------
    blank_path = workdir / "blank.pdf"
    blank = pymupdf.open()
    for _ in range(2):
        page = blank.new_page(width=400, height=400)
        page.insert_textbox(pymupdf.Rect(40, 40, 360, 360), "flat body text " * 40, fontsize=11)
    blank.save(str(blank_path))
    blank.close()
    assert win.open_path(blank_path)
    spin(600)
    assert win.chapters.tree.topLevelItemCount() == 0
    print("uniform document ->", win.chapters.status.text().split(" - ")[0])
    assert "No chapters found" in win.chapters.status.text()

    # --- 7. the toggle persists ---------------------------------------------
    win.act_chapters.setChecked(False)
    spin(80)
    assert not win.chapters.isVisible()
    assert store.get_setting("chapters_visible") == "0"
    win.act_chapters.setChecked(True)
    spin(80)
    assert store.get_setting("chapters_visible") == "1"
    print("panel toggle persists")

    win.close()
    store.close()

    # --- 8. the two sources agree on structure for the same file ------------
    doc = PdfDocument(book)
    toc = [(c.level, c.title) for c in from_toc(doc)]
    guessed = [(c.level, c.title) for c in detect(doc)]
    doc.close()
    print("outline vs detection agree:", toc == guessed)
    assert toc == guessed, (toc, guessed)

    shutil.rmtree(workdir, ignore_errors=True)
    print("CHAPTERS OK")
    return 0


def _hidden(win, title: str) -> bool:
    for item in win.chapters._items:
        if item.text(0) == title:
            return item.isHidden()
    return True


if __name__ == "__main__":
    raise SystemExit(main())
