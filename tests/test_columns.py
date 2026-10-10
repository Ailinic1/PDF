"""Highlighting in a two-column article stays in the column it was dragged in.

Builds a page laid out like a research paper - a title, authors and abstract across
the page, an arXiv stamp up the margin, two columns, a full-width figure caption and
two more columns - plus a page with a sidebar beside an abstract and a table, then
drags over them the way a reader would.
"""
from __future__ import annotations

import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QPointF  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import PdfDocument  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402
from test_highlight_tool import drag, spin  # noqa: E402

VOCAB = (
    "model data layer result method sample signal network training measure value "
    "error feature region column reading order paper section figure table analysis "
    "estimate baseline corpus metric weight gradient update kernel noise process "
    "system output input study effect trial cohort dose response rate"
).split()
SIZE = 9.5
LEFT, RIGHT = (72, 300), (312, 540)
GUTTER = 306


def prose(rng: random.Random, count: int) -> str:
    return " ".join(rng.choice(VOCAB) for _ in range(count)).capitalize() + "."


def write(page, rect, text, **kwargs) -> pymupdf.Rect:
    """Set ``text`` in ``rect`` and return the part of it the text fills."""
    left = page.insert_textbox(rect, text, **kwargs)
    assert left >= 0, f"text does not fit in {rect}"
    return pymupdf.Rect(rect.x0, rect.y0, rect.x1, rect.y1 - left)


def make_article(path: Path) -> dict:
    rng = random.Random(7)
    doc = pymupdf.open()
    body = {"fontsize": SIZE, "fontname": "tiro", "align": pymupdf.TEXT_ALIGN_JUSTIFY}
    page = doc.new_page(width=612, height=792)
    write(page, pymupdf.Rect(72, 50, 540, 80), "Reading Order in Two Column Articles",
          fontsize=16, fontname="tibo", align=pymupdf.TEXT_ALIGN_CENTER)
    write(page, pymupdf.Rect(72, 82, 540, 100), "Ada Lovelace    Alan Turing    Grace Hopper",
          fontsize=10, fontname="tiro", align=pymupdf.TEXT_ALIGN_CENTER)
    boxes = {"abstract": write(page, pymupdf.Rect(72, 106, 540, 176), prose(rng, 75), **body)}
    page.insert_text((40, 560), "arXiv:2610.01234v1  [cs.CL]  10 Oct 2026",
                     fontsize=14, rotate=90, color=(0.5, 0.5, 0.5))
    for top, length, names in ((182, 62, ("A", "B")), (556, 50, ("C", "D"))):
        for side, (x0, x1) in zip("LR", (LEFT, RIGHT)):
            y = top
            for name in names:
                box = write(page, pymupdf.Rect(x0, y, x1, y + 120), prose(rng, length), **body)
                boxes[side + name] = box
                y = box.y1 + 6
    page.draw_rect(pymupdf.Rect(140, 430, 472, 510), color=(0, 0, 0))
    for x, label in ((160, "input"), (290, "encoder"), (420, "output")):
        page.insert_text((x, 472), label, fontsize=8)
    boxes["caption"] = write(page, pymupdf.Rect(72, 516, 540, 546),
                             "Figure 1: " + prose(rng, 28), fontsize=8.5, fontname="tiro",
                             align=pymupdf.TEXT_ALIGN_JUSTIFY)

    page = doc.new_page(width=612, height=792)
    for index, item in enumerate(("Keywords", "reading order", "page layout",
                                  "two columns", "highlighting", "text selection")):
        page.insert_text((72, 84 + index * 11.6), item, fontsize=8.5, fontname="tiro")
    boxes["sidebar"] = pymupdf.Rect(72, 74, 180, 150)
    boxes["summary"] = write(page, pymupdf.Rect(200, 74, 540, 170), prose(rng, 70), **body)
    cells = (72, 190, 330, 540)
    for column, title in enumerate(("Attribute", "Value", "Notes")):
        page.insert_text((cells[column], 208), title, fontsize=SIZE, fontname="tibo")
    y = 218
    for row in range(4):
        bottom = y
        for column, length in enumerate((3, 8, 12)):
            rect = pymupdf.Rect(cells[column], y, cells[column + 1] - 10, y + 60)
            bottom = max(bottom, write(page, rect, prose(rng, length),
                                       fontsize=SIZE, fontname="tiro").y1)
        boxes[f"row{row}"] = pymupdf.Rect(72, y, 540, bottom)
        y = bottom + 8
    doc.save(str(path))
    doc.close()
    return boxes


def centre(word) -> pymupdf.Point:
    return pymupdf.Point((word[0] + word[2]) / 2, (word[1] + word[3]) / 2)


def inside(words, box: pymupdf.Rect) -> set:
    grown = box + (-1, -1, 1, 1)
    return {word[:5] for word in words if centre(word) in grown}


def selected(doc: PdfDocument, pno: int, start, end) -> set:
    """The words a drag from ``start`` to ``end`` highlights."""
    rects = [rect + (-0.5, -0.5, 0.5, 0.5) for rect in doc.snap_selection(pno, start, end)]
    return {word[:5] for word in doc.words(pno) if any(centre(word) in r for r in rects)}


def lines_of(words, box: pymupdf.Rect) -> list[list]:
    """The words in ``box`` grouped into lines, top to bottom."""
    found = sorted((w for w in words if centre(w) in box + (-1, -1, 1, 1)),
                   key=lambda w: (round(w[3]), w[0]))
    lines: list[list] = []
    for word in found:
        if lines and abs(lines[-1][0][3] - word[3]) < 1:
            lines[-1].append(word)
        else:
            lines.append([word])
    return lines


def overshoot(words, box: pymupdf.Rect) -> tuple[pymupdf.Point, pymupdf.Point]:
    """A drag from just before a paragraph to past the end of its short last line."""
    lines = lines_of(words, box)
    first, last = lines[0][0], lines[-1][-1]
    return (pymupdf.Point(first[0] - 3, centre(first).y),
            pymupdf.Point(box.x1 - 2, centre(last).y))


def check_paragraphs(doc: PdfDocument, boxes: dict) -> None:
    words = doc.words(0)
    for name in ("LA", "LB", "RA", "RB", "LC", "LD", "RC", "RD", "abstract", "caption"):
        start, end = overshoot(words, boxes[name])
        got, want = selected(doc, 0, start, end), inside(words, boxes[name])
        assert got == want, (name, sorted(w[4] for w in got ^ want))
    print("every paragraph highlights exactly, in either column")


def check_across(doc: PdfDocument, boxes: dict) -> None:
    words = doc.words(0)
    left = lines_of(words, boxes["LB"])
    right = lines_of(words, boxes["RA"])
    start, end = left[3][2], right[2][3]
    got = selected(doc, 0, centre(start), centre(end))
    tail = [w for line in left[3:] for w in line][2:]
    head = [w for line in right[:3] for w in line][: len(right[0]) + len(right[1]) + 4]
    want = {w[:5] for w in tail + head}
    assert got == want, sorted(w[4] for w in got ^ want)
    print("a drag across the gutter takes the end of one column and the top of the next")


def check_stamp(doc: PdfDocument, boxes: dict) -> None:
    reading = doc.reading(0)
    stamp = [w for w in reading.words if w[2] < 60]
    assert stamp and reading.words[reading.upright:] == stamp, "the stamp reads last"
    assert len(reading.columns) >= 4, reading.columns
    words = reading.words
    first = lines_of(words, boxes["LA"])[0]
    got = selected(doc, 0, pymupdf.Point(60, centre(first[0]).y), centre(first[-1]))
    assert got == {w[:5] for w in first}, sorted(w[4] for w in got)
    on_stamp = selected(doc, 0, centre(stamp[0]), centre(stamp[-1]))
    assert on_stamp == {w[:5] for w in stamp}, sorted(w[4] for w in on_stamp)
    print("the margin stamp reads last and is only picked up by dragging on it")


def check_sidebar_and_table(doc: PdfDocument, boxes: dict) -> None:
    words = doc.words(1)
    start, end = overshoot(words, boxes["summary"])
    got = selected(doc, 1, start, end)
    assert got == inside(words, boxes["summary"]), sorted(w[4] for w in got)
    assert not got & inside(words, boxes["sidebar"])
    for row in range(4):
        box = boxes[f"row{row}"]
        lines = lines_of(words, box)
        first = min((line[0] for line in lines), key=lambda w: w[0])
        last = max((line[-1] for line in lines), key=lambda w: (w[3], w[2]))
        got = selected(doc, 1, centre(first), centre(last))
        assert got == inside(words, box), (row, sorted(w[4] for w in got ^ inside(words, box)))
    print("the sidebar stays out of the abstract, and a table row stays one row")


def check_gui(doc_path: Path, workdir: Path, boxes: dict) -> None:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1000, 780)
    win.show()
    assert win.open_path(doc_path)
    spin(400)
    win.act_highlight.setChecked(True)
    spin(80)
    assert win.view.tool is Tool.HIGHLIGHT

    item = win.view._items[0]
    words = win.doc.words(0)
    box = boxes["RA"]
    start, end = overshoot(words, box)

    def to_viewport(point):
        return win.view.mapFromScene(item.mapToScene(QPointF(point.x, point.y)))

    drag(win.view, to_viewport(start), to_viewport(end))
    spin(200)
    assert win.doc.annot_count(0) == 1, win.doc.annot_count(0)
    with win.doc.lock:
        page = win.doc.doc[0]
        annot = next(page.annots())
        quads = [pymupdf.Quad(annot.vertices[i:i + 4]).rect
                 for i in range(0, len(annot.vertices), 4)]
    lines = lines_of(words, box)
    assert len(quads) == len(lines), (len(quads), len(lines))
    for quad, line in zip(sorted(quads, key=lambda quad: quad.y0), lines):
        text = pymupdf.Rect(line[0][:4]) | pymupdf.Rect(line[-1][:4])
        assert quad.x0 >= GUTTER and abs(quad.y0 - text.y0) < 1 and abs(quad.y1 - text.y1) < 1, (
            quad, text)
    print("a highlight dragged in the right-hand column covers", len(quads), "lines of it only")

    win.undo_stack.undo()
    spin(100)
    assert win.doc.annot_count(0) == 0
    win.undo_stack.redo()
    spin(100)
    assert win.doc.annot_count(0) == 1
    assert win._write(doc_path)
    spin(150)
    win.close()
    store.close()
    app.processEvents()

    check = pymupdf.open(doc_path)
    first = check[0]  # keep the page alive; annots are bound to it
    saved = next(first.annots())
    assert saved.type[1] == "Highlight", saved.type
    assert saved.rect.x0 >= GUTTER - 1, saved.rect
    check.close()
    print("undo, redo and save keep the highlight in its column")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-columns-"))
    doc_path = workdir / "article.pdf"
    boxes = make_article(doc_path)

    doc = PdfDocument(doc_path)
    check_paragraphs(doc, boxes)
    check_across(doc, boxes)
    check_stamp(doc, boxes)
    check_sidebar_and_table(doc, boxes)
    doc.close()

    check_gui(doc_path, workdir, boxes)
    shutil.rmtree(workdir, ignore_errors=True)
    print("COLUMNS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
