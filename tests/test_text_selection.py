"""End-to-end check of layout-aware text selection and clipboard copy on PDF pages."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication, QMouseEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402
from test_columns import centre, lines_of, make_article, overshoot  # noqa: E402
from test_highlight_tool import drag, send, spin  # noqa: E402


def page_to_view(win: MainWindow, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def expected_text(words: list[tuple]) -> str:
    lines: list[list[str]] = []
    current_key: tuple[int, int] | None = None
    for word in words:
        key = (word[5], word[6])
        if key != current_key:
            lines.append([word[4]])
            current_key = key
        else:
            lines[-1].append(word[4])
    return "\n".join(" ".join(line) for line in lines)


def click(view, point: QPoint) -> None:
    send(view, QMouseEvent.Type.MouseButtonPress, point, Qt.MouseButton.LeftButton)
    send(view, QMouseEvent.Type.MouseButtonRelease, point, Qt.MouseButton.NoButton)


def check_single_column_and_textbox(workdir: Path) -> None:
    doc_path = workdir / "single.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

    store = StateStore(workdir / "single.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(doc_path)
    win.view.set_zoom(1.0)
    spin(350)

    assert win.view.tool is Tool.SELECT
    assert not win.view.has_text_selection
    assert not win.act_copy.isEnabled()

    words = win.doc.words(0)
    start_idx, end_idx = 12, 30
    start_w, end_w = words[start_idx], words[end_idx]
    start = page_to_view(win, 0, (start_w[0] + start_w[2]) / 2, (start_w[1] + start_w[3]) / 2)
    end = page_to_view(win, 0, (end_w[0] + end_w[2]) / 2, (end_w[1] + end_w[3]) / 2)

    before_img = win.view.viewport().grab().toImage()
    drag(win.view, start, end)
    spin(120)

    assert win.view.has_text_selection, "dragging over single-column text should select it"
    assert len(win.view.selected_text_rects) >= 2, win.view.selected_text_rects
    assert win.act_copy.isEnabled(), "Copy action should be enabled when text is selected"

    # Confirm the selection highlight is visibly painted on the canvas.
    after_img = win.view.viewport().grab().toImage()
    first_rect = win.view.selected_text_rects[0]
    tl = page_to_view(win, 0, first_rect.left(), first_rect.top())
    br = page_to_view(win, 0, first_rect.right(), first_rect.bottom())
    changed = sum(
        1
        for y in range(max(0, tl.y()), min(after_img.height(), br.y() + 1))
        for x in range(max(0, tl.x()), min(after_img.width(), br.x() + 1))
        if before_img.pixel(x, y) != after_img.pixel(x, y)
    )
    assert changed > 50, f"expected painted selection highlight, only {changed} px changed"

    want = expected_text(words[start_idx : end_idx + 1])
    clipboard = QGuiApplication.clipboard()
    clipboard.clear()
    win.view.setFocus()
    QTest.keyClick(win.view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    spin(60)
    assert clipboard.text() == want, (clipboard.text(), want)
    print("single-column Ctrl+C copied", len(want.split()), "words across", len(want.splitlines()), "lines")

    # Copy action also copies the selection.
    clipboard.clear()
    win.act_copy.trigger()
    spin(60)
    assert clipboard.text() == want, (clipboard.text(), want)
    print("Copy action verified")

    # Escape clears the text selection and disables Copy.
    QTest.keyClick(win.view, Qt.Key.Key_Escape)
    spin(60)
    assert not win.view.has_text_selection
    assert win.view.selected_text == ""
    assert win.view.selected_text_rects == []
    assert not win.act_copy.isEnabled()
    print("Escape cleared text selection")

    # --- text box selection still works alongside page text selection -------
    win.act_text.setChecked(True)
    spin(60)
    drag(win.view, page_to_view(win, 0, 70, 560), page_to_view(win, 0, 260, 600))
    spin(120)
    assert win.view.text_editor_active
    win.view.editor.set_text("Note beside selectable text")
    win.view.editor.commit()
    spin(150)

    boxes = win.doc.text_annots(0)
    assert len(boxes) == 1
    box = boxes[0]
    assert win.view.tool is Tool.SELECT
    assert win.view.selected_annot is not None

    # Selecting page text clears text box selection.
    drag(win.view, start, end)
    spin(100)
    assert win.view.has_text_selection
    assert win.view.selected_annot is None

    # Clicking the text box selects it again and clears page text selection.
    box_centre = page_to_view(
        win, 0, (box.rect.x0 + box.rect.x1) / 2, (box.rect.y0 + box.rect.y1) / 2
    )
    click(win.view, box_centre)
    spin(100)
    assert win.view.selected_annot is not None
    assert not win.view.has_text_selection
    assert not win.act_copy.isEnabled()

    # Dragging the text box moves it without triggering page text selection.
    before_rect = pymupdf.Rect(box.rect)
    drag(win.view, box_centre, QPoint(box_centre.x() + 90, box_centre.y() + 25))
    spin(150)
    moved_rect = win.doc.text_annots(0)[0].rect
    assert abs(moved_rect.x0 - (before_rect.x0 + 90)) < 4, (moved_rect, before_rect)
    assert abs(moved_rect.y0 - (before_rect.y0 + 25)) < 4, (moved_rect, before_rect)
    assert not win.view.has_text_selection

    # Double-clicking the text box still opens its inline editor.
    moved_centre = page_to_view(
        win, 0, (moved_rect.x0 + moved_rect.x1) / 2, (moved_rect.y0 + moved_rect.y1) / 2
    )
    click(win.view, moved_centre)
    send(win.view, QMouseEvent.Type.MouseButtonDblClick, moved_centre, Qt.MouseButton.LeftButton)
    spin(120)
    assert win.view.text_editor_active
    assert win.view.editor.text() == "Note beside selectable text"
    win.view.editor.commit()
    spin(80)
    print("text box selection, move, and double-click edit unaffected")

    win.doc.dirty = False
    win.close()
    store.close()


def check_multi_column(workdir: Path) -> None:
    doc_path = workdir / "article.pdf"
    boxes = make_article(doc_path)

    store = StateStore(workdir / "multi.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(doc_path)
    win.view.set_zoom(1.0)
    spin(350)

    assert win.view.tool is Tool.SELECT
    words = win.doc.words(0)
    clipboard = QGuiApplication.clipboard()

    # 1. Drag across one column (right column RA): must not pull in left column.
    ra_start, ra_end = overshoot(words, boxes["RA"])
    drag(
        win.view,
        page_to_view(win, 0, ra_start.x, ra_start.y),
        page_to_view(win, 0, ra_end.x, ra_end.y),
    )
    spin(120)
    assert win.view.has_text_selection
    clipboard.clear()
    win.view.setFocus()
    QTest.keyClick(win.view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    spin(60)

    ra_lines = lines_of(words, boxes["RA"])
    want_ra = expected_text([w for line in ra_lines for w in line])
    assert clipboard.text() == want_ra, (clipboard.text(), want_ra)
    print("right-column selection copied in exact reading order without left-column bleed")

    # 2. Drag across the gutter from left column LB into right column RA:
    # must follow column reading order (tail of LB, then head of RA).
    left = lines_of(words, boxes["LB"])
    right = lines_of(words, boxes["RA"])
    start_w, end_w = left[3][2], right[2][3]
    start_pt, end_pt = centre(start_w), centre(end_w)
    drag(
        win.view,
        page_to_view(win, 0, start_pt.x, start_pt.y),
        page_to_view(win, 0, end_pt.x, end_pt.y),
    )
    spin(120)
    assert win.view.has_text_selection
    clipboard.clear()
    win.view.setFocus()
    QTest.keyClick(win.view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    spin(60)

    tail = [w for line in left[3:] for w in line][2:]
    head = [w for line in right[:3] for w in line][: len(right[0]) + len(right[1]) + 4]
    want_across = expected_text(tail + head)
    assert clipboard.text() == want_across, (clipboard.text(), want_across)
    print("cross-column selection copied in reading order (tail of left column -> head of right)")

    # 3. Escape clears selection.
    QTest.keyClick(win.view, Qt.Key.Key_Escape)
    spin(60)
    assert not win.view.has_text_selection
    assert not win.act_copy.isEnabled()

    win.close()
    store.close()


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-textsel-"))
    QApplication.instance() or QApplication(sys.argv[:1])
    try:
        check_single_column_and_textbox(workdir)
        check_multi_column(workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print("TEXT SELECTION OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
