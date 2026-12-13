"""End-to-end check of selecting, recoloring, and deleting highlights and strikethroughs."""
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
from PySide6.QtGui import QColor, QMouseEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import MarkupAnnot  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.theme import DARK, to_pdf_rgb  # noqa: E402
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


def click(view, point: QPoint) -> None:
    send(view, QMouseEvent.Type.MouseButtonPress, point, Qt.MouseButton.LeftButton)
    send(view, QMouseEvent.Type.MouseButtonRelease, point, Qt.MouseButton.NoButton)


def drag(view, start: QPoint, end: QPoint) -> None:
    send(view, QMouseEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton)
    for step in range(1, 6):
        mid = QPoint(
            start.x() + (end.x() - start.x()) * step // 5,
            start.y() + (end.y() - start.y()) * step // 5,
        )
        send(view, QMouseEvent.Type.MouseMove, mid, Qt.MouseButton.LeftButton)
    send(view, QMouseEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton)


def page_to_view(win: MainWindow, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def rgb_close(actual: tuple[float, float, float], hex_color: str, tol: float = 0.02) -> bool:
    expected = to_pdf_rgb(hex_color)
    return max(abs(a - b) for a, b in zip(actual, expected)) <= tol


def count_accent_pixels(view, region_top_left: QPoint, region_bottom_right: QPoint) -> int:
    image = view.viewport().grab().toImage()
    target = QColor(DARK["accent"])
    x0 = max(0, min(region_top_left.x(), region_bottom_right.x()) - 8)
    y0 = max(0, min(region_top_left.y(), region_bottom_right.y()) - 8)
    x1 = min(image.width() - 1, max(region_top_left.x(), region_bottom_right.x()) + 8)
    y1 = min(image.height() - 1, max(region_top_left.y(), region_bottom_right.y()) + 8)
    hits = 0
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            px = image.pixelColor(x, y)
            if (
                abs(px.red() - target.red()) <= 25
                and abs(px.green() - target.green()) <= 25
                and abs(px.blue() - target.blue()) <= 25
            ):
                hits += 1
    return hits


def open_window(store: StateStore, doc_path: Path) -> MainWindow:
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(doc_path)
    win.view.set_zoom(1.0)
    spin(350)
    return win


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-markup-"))
    doc_path = workdir / "markup.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")

    # --- 1. create a multi-line highlight and strikethrough, save, and reopen ---
    win = open_window(store, doc_path)
    words = win.doc.words(0)

    # Multi-line highlight starting mid-line on line 0 and ending mid-line on line 1.
    hl_start_word = words[14]
    hl_end_word = words[24]
    win.act_highlight.setChecked(True)
    win.highlight_color_button.set_color("#ffd54f")
    spin(60)
    drag(
        win.view,
        page_to_view(
            win,
            0,
            (hl_start_word[0] + hl_start_word[2]) / 2,
            (hl_start_word[1] + hl_start_word[3]) / 2,
        ),
        page_to_view(
            win,
            0,
            (hl_end_word[0] + hl_end_word[2]) / 2,
            (hl_end_word[1] + hl_end_word[3]) / 2,
        ),
    )
    spin(150)

    # Multi-line strikethrough further down on the same page (block 3).
    st_start_word = words[88]
    st_end_word = words[106]
    win.act_strikethrough.setChecked(True)
    win.strikethrough_color_button.set_color("#d32f2f")
    spin(60)
    drag(
        win.view,
        page_to_view(
            win,
            0,
            (st_start_word[0] + st_start_word[2]) / 2,
            (st_start_word[1] + st_start_word[3]) / 2,
        ),
        page_to_view(
            win,
            0,
            (st_end_word[0] + st_end_word[2]) / 2,
            (st_end_word[1] + st_end_word[3]) / 2,
        ),
    )
    spin(150)

    assert len(win.doc.markup_annots(0)) == 2
    assert win.save()
    spin(100)
    win.close()
    spin(80)

    # Reopen in a brand-new window so undo history is empty and annotations come from disk.
    win = open_window(store, doc_path)
    win.act_select.setChecked(True)
    spin(80)
    assert win.view.tool is Tool.SELECT
    assert not win.doc.dirty
    assert not win.act_delete.isEnabled()

    markups = win.doc.markup_annots(0)
    hl = next(a for a in markups if a.kind == "Highlight")
    st = next(a for a in markups if a.kind == "StrikeOut")
    assert len(hl.rects) >= 2, f"expected multi-line highlight, got {hl.rects}"
    assert len(st.rects) >= 2, f"expected multi-line strikethrough, got {st.rects}"
    assert rgb_close(hl.color, "#ffd54f"), hl.color
    assert rgb_close(st.color, "#d32f2f"), st.color

    # --- 2. hit-testing: per-quad hits succeed; empty corner of bbox misses ---
    # Line 0 of the highlight starts mid-line, so x=80 on line 0's y is inside hl.rect
    # (the coarse bounding box) but outside every quad rect.
    first_quad = hl.rects[0]
    assert first_quad.x0 > 120, f"expected mid-line highlight start, got {first_quad}"
    bbox_gap_pt = page_to_view(
        win, 0, first_quad.x0 - 30, (first_quad.y0 + first_quad.y1) / 2
    )
    click(win.view, bbox_gap_pt)
    spin(80)
    assert win.view.selected_annot is None, "clicking outside markup quads must not select"

    # Measure outline pixels before selecting the highlight.
    hl_tl = page_to_view(win, 0, hl.rect.x0, hl.rect.y0)
    hl_br = page_to_view(win, 0, hl.rect.x1, hl.rect.y1)
    before_outline = count_accent_pixels(win.view, hl_tl, hl_br)

    # Click directly inside the highlight's second line quad.
    hl_hit = page_to_view(
        win,
        0,
        (hl.rects[1].x0 + hl.rects[1].x1) / 2,
        (hl.rects[1].y0 + hl.rects[1].y1) / 2,
    )
    click(win.view, hl_hit)
    spin(100)
    assert isinstance(win.view.selected_annot, MarkupAnnot)
    assert win.view.selected_annot.xref == hl.xref
    assert win.view.selected_annot.kind == "Highlight"
    assert win.act_delete.isEnabled(), "Delete action must be enabled for selected highlight"
    assert not win.act_edit_box.isEnabled(), "Edit box must stay disabled for markup"
    assert win.highlight_color_button.color() == "#ffd54f"
    assert not win.doc.dirty, "Selecting an annotation must not mark the document dirty"

    after_outline = count_accent_pixels(win.view, hl_tl, hl_br)
    assert after_outline > before_outline + 20, (
        f"expected visible selection outline around highlight ({before_outline} -> {after_outline})"
    )
    print(f"highlight selected with outline ({before_outline} -> {after_outline} accent px)")

    # Escape clears selection and removes the outline.
    QTest.keyClick(win.view, Qt.Key.Key_Escape)
    spin(80)
    assert win.view.selected_annot is None
    assert not win.act_delete.isEnabled()
    cleared_outline = count_accent_pixels(win.view, hl_tl, hl_br)
    assert cleared_outline < after_outline - 20, (cleared_outline, after_outline)

    # --- 3. recolor highlight from toolbar swatch + undo / redo --------------
    click(win.view, hl_hit)
    spin(80)
    assert win.view.selected_annot is not None and win.view.selected_annot.xref == hl.xref

    # Changing the strikethrough swatch while a highlight is selected must not touch the highlight.
    win.strikethrough_color_button.set_color("#388e3c")
    spin(60)
    assert rgb_close(win.doc.find_markup_annot(0, hl.xref).color, "#ffd54f")
    assert not win.undo_stack.can_undo

    # Changing the highlight swatch recolors the selected highlight.
    win.highlight_color_button.set_color("#4fc3f7")
    spin(120)
    updated_hl = win.doc.find_markup_annot(0, hl.xref)
    assert updated_hl is not None and rgb_close(updated_hl.color, "#4fc3f7"), updated_hl
    assert win.view.selected_annot is not None and win.view.selected_annot.xref == hl.xref
    assert win.doc.dirty
    assert "highlight" in win.undo_stack.undo_label.lower()

    # Undo / redo highlight recolor.
    win.undo()
    spin(100)
    assert rgb_close(win.doc.find_markup_annot(0, hl.xref).color, "#ffd54f")
    assert win.highlight_color_button.color() == "#ffd54f"
    win.redo()
    spin(100)
    assert rgb_close(win.doc.find_markup_annot(0, hl.xref).color, "#4fc3f7")
    assert win.highlight_color_button.color() == "#4fc3f7"
    print("highlight recolor + undo/redo verified")

    # --- 4. delete highlight with Delete key + undo past delete + redo -------
    QTest.keyClick(win.view, Qt.Key.Key_Delete)
    spin(120)
    assert win.view.selected_annot is None
    assert not win.act_delete.isEnabled()
    remaining_hl = [a for a in win.doc.markup_annots(0) if a.kind == "Highlight"]
    assert remaining_hl == [], f"Delete key did not remove highlight: {remaining_hl}"

    # Undo delete restores the highlight with its recolored colour and quad count.
    win.undo()
    spin(120)
    restored_hl = [a for a in win.doc.markup_annots(0) if a.kind == "Highlight"]
    assert len(restored_hl) == 1
    assert rgb_close(restored_hl[0].color, "#4fc3f7")
    assert len(restored_hl[0].rects) == len(hl.rects)

    # Undo again past the delete: AnnotRef must still revert the earlier recolor.
    win.undo()
    spin(120)
    reverted_hl = [a for a in win.doc.markup_annots(0) if a.kind == "Highlight"]
    assert len(reverted_hl) == 1 and rgb_close(reverted_hl[0].color, "#ffd54f")

    # Redo recolor, redo delete, then undo delete so the recolored highlight stays for saving.
    win.redo()
    spin(80)
    assert rgb_close([a for a in win.doc.markup_annots(0) if a.kind == "Highlight"][0].color, "#4fc3f7")
    win.redo()
    spin(80)
    assert [a for a in win.doc.markup_annots(0) if a.kind == "Highlight"] == []
    win.undo()
    spin(100)
    assert len([a for a in win.doc.markup_annots(0) if a.kind == "Highlight"]) == 1
    print("highlight Delete key + undo/redo across delete verified")

    # --- 5. select strikethrough, verify outline, recolor + undo / redo ------
    st_tl = page_to_view(win, 0, st.rect.x0, st.rect.y0)
    st_br = page_to_view(win, 0, st.rect.x1, st.rect.y1)
    before_st_outline = count_accent_pixels(win.view, st_tl, st_br)

    st_hit = page_to_view(
        win,
        0,
        (st.rects[0].x0 + st.rects[0].x1) / 2,
        (st.rects[0].y0 + st.rects[0].y1) / 2,
    )
    click(win.view, st_hit)
    spin(100)
    assert isinstance(win.view.selected_annot, MarkupAnnot)
    assert win.view.selected_annot.xref == st.xref
    assert win.view.selected_annot.kind == "StrikeOut"
    assert win.act_delete.isEnabled()
    assert not win.act_edit_box.isEnabled()
    assert win.strikethrough_color_button.color() == "#d32f2f"

    after_st_outline = count_accent_pixels(win.view, st_tl, st_br)
    assert after_st_outline > before_st_outline + 20, (
        f"expected visible selection outline around strikethrough ({before_st_outline} -> {after_st_outline})"
    )
    print(f"strikethrough selected with outline ({before_st_outline} -> {after_st_outline} accent px)")

    # Changing the highlight swatch while a strikethrough is selected must not touch the strikethrough.
    win.highlight_color_button.set_color("#aed581")
    spin(60)
    assert rgb_close(win.doc.find_markup_annot(0, st.xref).color, "#d32f2f")

    # Recolor strikethrough via its toolbar swatch.
    win.strikethrough_color_button.set_color("#1565c0")
    spin(120)
    updated_st = win.doc.find_markup_annot(0, st.xref)
    assert updated_st is not None and rgb_close(updated_st.color, "#1565c0"), updated_st
    assert "strikethrough" in win.undo_stack.undo_label.lower()

    # Undo / redo strikethrough recolor.
    win.undo()
    spin(100)
    assert rgb_close(win.doc.find_markup_annot(0, st.xref).color, "#d32f2f")
    assert win.strikethrough_color_button.color() == "#d32f2f"
    win.redo()
    spin(100)
    assert rgb_close(win.doc.find_markup_annot(0, st.xref).color, "#1565c0")
    assert win.strikethrough_color_button.color() == "#1565c0"
    print("strikethrough recolor + undo/redo verified")

    # --- 6. delete strikethrough with toolbar button + undo / redo -----------
    win.act_delete.trigger()
    spin(120)
    assert win.view.selected_annot is None
    assert not win.act_delete.isEnabled()
    assert [a for a in win.doc.markup_annots(0) if a.kind == "StrikeOut"] == []

    win.undo()
    spin(120)
    restored_st = [a for a in win.doc.markup_annots(0) if a.kind == "StrikeOut"]
    assert len(restored_st) == 1 and rgb_close(restored_st[0].color, "#1565c0")
    assert len(restored_st[0].rects) == len(st.rects)

    win.redo()
    spin(100)
    assert [a for a in win.doc.markup_annots(0) if a.kind == "StrikeOut"] == []
    win.undo()
    spin(100)
    assert len([a for a in win.doc.markup_annots(0) if a.kind == "StrikeOut"]) == 1
    print("strikethrough toolbar delete + undo/redo verified")

    # --- 7. save, reopen, verify recolors persist, then delete & persist -----
    assert win.save()
    spin(100)
    win.close()
    spin(80)

    check = pymupdf.open(doc_path)
    saved = {a.type[1]: tuple(a.colors["stroke"]) for a in check[0].annots()}
    check.close()
    assert sorted(saved) == ["Highlight", "StrikeOut"], saved
    assert rgb_close(saved["Highlight"], "#4fc3f7"), saved["Highlight"]
    assert rgb_close(saved["StrikeOut"], "#1565c0"), saved["StrikeOut"]

    # Reopen once more, delete the highlight, save, and verify only StrikeOut remains.
    win = open_window(store, doc_path)
    win.act_select.setChecked(True)
    spin(80)
    hl_after = next(a for a in win.doc.markup_annots(0) if a.kind == "Highlight")
    click(
        win.view,
        page_to_view(
            win,
            0,
            (hl_after.rects[0].x0 + hl_after.rects[0].x1) / 2,
            (hl_after.rects[0].y0 + hl_after.rects[0].y1) / 2,
        ),
    )
    spin(80)
    assert win.view.selected_annot is not None and win.view.selected_annot.kind == "Highlight"
    win.act_delete.trigger()
    spin(100)
    assert win.save()
    spin(100)
    win.close()
    store.close()

    final = pymupdf.open(doc_path)
    kinds = [a.type[1] for a in final[0].annots()]
    final.close()
    assert kinds == ["StrikeOut"], kinds
    print("save/reopen persistence of recolor and delete verified")

    shutil.rmtree(workdir, ignore_errors=True)
    print("MARKUP EDITING OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
