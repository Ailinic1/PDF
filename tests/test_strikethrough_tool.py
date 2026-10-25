"""End-to-end check of the strikethrough tool, including menu button, shortcut, appearance, and snapping."""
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
from PySide6.QtWidgets import QApplication, QToolBar  # noqa: E402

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
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-strike-"))
    doc_path = workdir / "strike.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1000, 780)
    win.show()

    # --- 1. menu button next to highlight and shortcut support ---------------
    assert hasattr(win, "act_strikethrough"), "MainWindow must have act_strikethrough"
    assert win.act_strikethrough.isCheckable(), "act_strikethrough must be checkable"
    assert win.act_strikethrough.shortcut().toString() in ("K", "Shift+S", "X"), (
        f"Unexpected shortcut: {win.act_strikethrough.shortcut().toString()}"
    )
    assert "(K)" in win.act_strikethrough.toolTip() or "strike" in win.act_strikethrough.toolTip().lower()

    # Check that strikethrough action is on the annotate toolbar next to highlight
    toolbar_actions = win.annotate_toolbar.actions()
    assert win.act_strikethrough in toolbar_actions, "act_strikethrough must be in the annotate toolbar"
    # Find text action order
    text_actions = [a for a in toolbar_actions if a.text()]
    assert win.act_highlight in text_actions
    assert win.act_strikethrough in text_actions
    hl_idx = text_actions.index(win.act_highlight)
    strike_idx = text_actions.index(win.act_strikethrough)
    assert strike_idx == hl_idx + 1, (
        f"Strikethrough button must be next to highlight on the toolbar: {text_actions}"
    )

    # --- 2. opening document and tool toggling ------------------------------
    assert win.open_path(doc_path)
    spin(400)

    # Triggering shortcut activates the tool
    win.act_select.setChecked(True)
    assert win.view.tool is Tool.SELECT
    win.act_strikethrough.trigger()
    spin(80)
    assert win.view.tool is Tool.STRIKETHROUGH
    assert win.act_strikethrough.isChecked()
    assert not win.act_highlight.isChecked()

    # Color button setup
    assert hasattr(win, "strikethrough_color_button")
    win.strikethrough_color_button.set_color("#d32f2f")
    spin(80)

    # --- 3. snapping: rectangles line up with text spans in reading order ---
    item = win.view._items[0]
    words = win.doc.words(0)
    start_word = words[12]
    end_word = words[30]

    def to_viewport(x, y):
        return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))

    start = to_viewport((start_word[0] + start_word[2]) / 2, (start_word[1] + start_word[3]) / 2)
    end = to_viewport((end_word[0] + end_word[2]) / 2, (end_word[1] + end_word[3]) / 2)

    # Live preview check during drag
    send(win.view, QMouseEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton)
    send(win.view, QMouseEvent.Type.MouseMove, end, Qt.MouseButton.LeftButton)
    assert win.view._hl_rects, "Live preview rects must be populated during drag"
    # End drag and commit
    send(win.view, QMouseEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton)
    spin(200)

    assert win.doc.annot_count(0) == 1, f"expected 1 annotation, got {win.doc.annot_count(0)}"
    on_disk = pymupdf.open(doc_path)
    assert next(on_disk[0].annots(), None) is None, "should not be on disk before saving"
    on_disk.close()

    with win.doc.lock:
        page = win.doc.doc[0]
        annot = next(page.annots())
        quad_count = len(annot.vertices) // 4
        strike_rect = annot.rect
        annot_type = annot.type[1]
    print(f"created {annot_type} covering {quad_count} line(s); rect = {strike_rect}")
    assert annot_type == "StrikeOut", f"expected StrikeOut annotation, got {annot_type}"
    assert quad_count >= 2, "a multi-line drag should produce one quad per line"

    # Snapped bounds hug the text lines
    assert strike_rect.y0 <= start_word[1] + 1, (strike_rect.y0, start_word[1])
    assert strike_rect.y1 >= end_word[3] - 1, (strike_rect.y1, end_word[3])

    # --- 4. undo / redo -----------------------------------------------------
    win.undo_stack.undo(); spin(100)
    assert win.doc.annot_count(0) == 0, "undo should remove the strikethrough"
    win.undo_stack.redo(); spin(100)
    assert win.doc.annot_count(0) == 1, "redo should restore the strikethrough"
    print("undo/redo verified")

    # --- 5. save and verify with fresh reader -------------------------------
    assert win._write(doc_path)
    spin(150)
    win.close(); store.close()

    check = pymupdf.open(doc_path)
    kinds = [a.type[1] for a in check[0].annots()]
    print("annotations as seen by an independent reader:", kinds)
    assert kinds == ["StrikeOut"], kinds

    # Verify strikethrough ink renders in independent viewer
    pix = check[0].get_pixmap(dpi=100, annots=True)
    px = pix.samples
    # Red stroke pixels from #d32f2f
    red = sum(
        1
        for i in range(0, len(px), 3)
        if px[i] > 180 and px[i + 1] < 80 and px[i + 2] < 80
    )
    print("strikethrough pixels rendered by a fresh reader:", red)
    assert red > 100, f"expected red strikethrough pixels, got {red}"
    check.close()

    # --- 6. textless page fallback ------------------------------------------
    blank_path = workdir / "blank.pdf"
    blank = pymupdf.open()
    blank.new_page(width=400, height=400)
    blank.save(str(blank_path))
    blank.close()
    from emberleaf.document import PdfDocument  # noqa: PLC0415

    empty = PdfDocument(blank_path)
    assert empty.snap_selection(0, pymupdf.Point(10, 10), pymupdf.Point(200, 200)) == []
    empty.close()
    print("textless page: snapping falls back gracefully")

    shutil.rmtree(workdir, ignore_errors=True)
    print("STRIKETHROUGH TOOL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
