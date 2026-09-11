"""End-to-end check of the highlight tool, including snapping to text spans."""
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
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def send(view, kind, point: QPoint, buttons) -> None:
    event = QMouseEvent(
        kind,
        QPointF(point),
        view.viewport().mapToGlobal(QPointF(point)),
        Qt.MouseButton.LeftButton,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(view.viewport(), event)


def drag(view, start: QPoint, end: QPoint) -> None:
    send(view, QMouseEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton)
    steps = 5
    for step in range(1, steps + 1):
        mid = QPoint(
            start.x() + (end.x() - start.x()) * step // steps,
            start.y() + (end.y() - start.y()) * step // steps,
        )
        send(view, QMouseEvent.Type.MouseMove, mid, Qt.MouseButton.LeftButton)
    send(view, QMouseEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton)


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-hl-"))
    doc_path = workdir / "hl.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1000, 780)
    win.show()
    assert win.open_path(doc_path)
    spin(400)

    win.act_highlight.setChecked(True)
    win.highlight_color_button.set_color("#ffd54f")
    spin(80)
    assert win.view.tool is Tool.HIGHLIGHT

    # --- snapping: the rectangles must line up with real text, not the raw drag ---
    item = win.view._items[0]
    words = win.doc.words(0)
    # Pick a word mid-paragraph and drag from its middle to a word two lines down.
    start_word = words[12]
    end_word = words[30]
    def to_viewport(x, y):
        return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))

    start = to_viewport((start_word[0] + start_word[2]) / 2, (start_word[1] + start_word[3]) / 2)
    end = to_viewport((end_word[0] + end_word[2]) / 2, (end_word[1] + end_word[3]) / 2)
    drag(win.view, start, end)
    spin(200)

    assert win.doc.annot_count(0) == 1, f"expected 1 highlight, got {win.doc.annot_count(0)}"
    on_disk = pymupdf.open(doc_path)
    assert next(on_disk[0].annots(), None) is None, "should not be on disk before saving"
    on_disk.close()

    with win.doc.lock:
        page = win.doc.doc[0]  # keep the page alive; annots are bound to it
        annot = next(page.annots())
        quad_count = len(annot.vertices) // 4
        hl_rect = annot.rect
    print("highlight covers", quad_count, "line(s); rect =", hl_rect)
    assert quad_count >= 2, "a multi-line drag should produce one quad per line"

    # Snapped top/bottom must hug the text lines, not the arbitrary drag y positions.
    assert hl_rect.y0 <= start_word[1] + 1, (hl_rect.y0, start_word[1])
    assert hl_rect.y1 >= end_word[3] - 1, (hl_rect.y1, end_word[3])
    print("snapped to text spans (drag y", round(start.y()), "->", round(end.y()), ")")

    # --- undo / redo ---
    win.undo_stack.undo(); spin(100)
    assert win.doc.annot_count(0) == 0
    win.undo_stack.redo(); spin(100)
    assert win.doc.annot_count(0) == 1
    print("undo/redo verified")

    assert win._write(doc_path)
    spin(150)
    win.close(); store.close()

    check = pymupdf.open(doc_path)
    kinds = [a.type[1] for a in check[0].annots()]
    print("annotations as seen by an independent reader:", kinds)
    assert kinds == ["Highlight"], kinds

    # The highlight colour must actually render for other viewers.
    pix = check[0].get_pixmap(dpi=100, annots=True)
    px = pix.samples
    yellow = sum(
        1
        for i in range(0, len(px), 3)
        if px[i] > 230 and px[i + 1] > 190 and px[i + 2] < 130
    )
    print("highlighted pixels rendered by a fresh reader:", yellow)
    assert yellow > 500, yellow
    check.close()

    # --- a page with no text falls back to the swept rectangle ---------------
    blank_path = workdir / "blank.pdf"
    blank = pymupdf.open()
    blank.new_page(width=400, height=400)
    blank.save(str(blank_path))
    blank.close()
    from emberleaf.document import PdfDocument  # noqa: PLC0415

    empty = PdfDocument(blank_path)
    assert empty.snap_selection(0, pymupdf.Point(10, 10), pymupdf.Point(200, 200)) == []
    empty.close()
    print("textless page: snapping declines, caller falls back to a rectangle")

    shutil.rmtree(workdir, ignore_errors=True)
    print("HIGHLIGHT TOOL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
