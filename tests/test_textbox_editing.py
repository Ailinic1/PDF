"""Text boxes as live objects: drag to create, move, resize, re-edit, restyle, delete."""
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
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402

LONG = (
    "This sentence is deliberately long so that it has to wrap onto several lines "
    "inside the annotation box, which is exactly what a real editor must do."
)


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def send(view, kind, point: QPoint, buttons) -> None:
    QApplication.sendEvent(
        view.viewport(),
        QMouseEvent(
            kind,
            QPointF(point),
            view.viewport().mapToGlobal(QPointF(point)),
            Qt.MouseButton.LeftButton,
            buttons,
            Qt.KeyboardModifier.NoModifier,
        ),
    )


def drag(view, start: QPoint, end: QPoint) -> None:
    send(view, QMouseEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton)
    for step in range(1, 6):
        mid = QPoint(
            start.x() + (end.x() - start.x()) * step // 5,
            start.y() + (end.y() - start.y()) * step // 5,
        )
        send(view, QMouseEvent.Type.MouseMove, mid, Qt.MouseButton.LeftButton)
    send(view, QMouseEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton)


def page_to_view(win, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def only_box(win, pno: int = 0):
    boxes = win.doc.text_annots(pno)
    assert len(boxes) == 1, f"expected exactly one text box, got {len(boxes)}"
    return boxes[0]


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-box-"))
    doc_path = workdir / "boxes.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(doc_path)
    win.view.set_zoom(1.0)
    spin(400)

    # --- 1. drag out a box with the text tool -------------------------------
    win.act_text.setChecked(True)
    win.size_spin.setValue(11)
    win.font_box.setCurrentText("Helvetica")
    spin(60)
    assert win.view.tool is Tool.TEXT

    drag(win.view, page_to_view(win, 0, 70, 560), page_to_view(win, 0, 250, 600))
    spin(150)
    assert win.view.text_editor_active, "dragging with the text tool did not open an editor"
    win.view.editor.set_text(LONG)
    spin(50)
    win.view.editor.commit()
    spin(200)

    box = only_box(win)
    print(f"created: rect={box.rect}  width={box.rect.width:.0f}pt")
    # The box was dragged ~180pt wide; at 11pt the text wraps to four lines, so the
    # height must have grown from the 40pt dragged out to four lines of MuPDF's
    # 1.2 em grid (52.8pt).
    assert 150 < box.rect.width < 220, box.rect.width
    assert box.rect.height > 50, f"box did not grow to fit wrapped text: {box.rect.height}"
    assert win.view.tool is Tool.SELECT, "should return to the select tool after placing"
    assert win.view.selected_annot is not None, "new box should be selected"
    print(f"wrapped height = {box.rect.height:.0f}pt -> auto-fitted to content")

    # --- 2. move it by dragging the body ------------------------------------
    before = pymupdf.Rect(box.rect)
    centre = page_to_view(win, 0, (before.x0 + before.x1) / 2, (before.y0 + before.y1) / 2)
    drag(win.view, centre, QPoint(centre.x() + 120, centre.y() + 40))
    spin(200)
    moved = only_box(win).rect
    print(f"moved:   {before} -> {moved}")
    assert abs(moved.x0 - (before.x0 + 120)) < 4, (moved.x0, before.x0)
    assert abs(moved.y0 - (before.y0 + 40)) < 4, (moved.y0, before.y0)
    assert abs(moved.width - before.width) < 1, "a move must not resize"

    # --- 3. resize by dragging the east handle ------------------------------
    east = page_to_view(win, 0, moved.x1, (moved.y0 + moved.y1) / 2)
    drag(win.view, east, QPoint(east.x() + 150, east.y()))
    spin(200)
    widened = only_box(win).rect
    print(f"resized: width {moved.width:.0f} -> {widened.width:.0f}pt, "
          f"height {moved.height:.0f} -> {widened.height:.0f}pt")
    assert widened.width > moved.width + 100, "east handle did not widen the box"
    assert widened.height < moved.height, "a wider box should need fewer wrapped lines"

    # --- 4. edit the text after the fact ------------------------------------
    centre = page_to_view(win, 0, (widened.x0 + widened.x1) / 2, (widened.y0 + widened.y1) / 2)
    send(win.view, QMouseEvent.Type.MouseButtonPress, centre, Qt.MouseButton.LeftButton)
    send(win.view, QMouseEvent.Type.MouseButtonRelease, centre, Qt.MouseButton.NoButton)
    send(win.view, QMouseEvent.Type.MouseButtonDblClick, centre, Qt.MouseButton.LeftButton)
    spin(150)
    assert win.view.text_editor_active, "double-click did not open the editor"
    assert win.view.editor.text() == LONG, "editor was not pre-filled"
    win.view.editor.set_text("Edited after the fact.")
    win.view.editor.commit()
    spin(200)
    edited = only_box(win)
    print(f"edited:  {edited.text!r}, height now {edited.rect.height:.0f}pt")
    assert edited.text == "Edited after the fact."
    assert edited.rect.height < widened.height, "shorter text should shrink the box"

    # --- 5. restyle from the toolbar ----------------------------------------
    win.view.select_xref(0, edited.xref)
    spin(60)
    win.size_spin.setValue(20)
    win.text_color_button.set_color("#1565c0")
    spin(200)
    styled = only_box(win)
    print(f"restyled: {styled.fontsize}pt, colour {tuple(round(c, 2) for c in styled.color)}")
    assert styled.fontsize == 20.0, styled.fontsize
    assert styled.color[2] > 0.6 and styled.color[0] < 0.3, styled.color

    # --- 6. undo all the way back -------------------------------------------
    steps = 0
    while win.undo_stack.can_undo:
        win.undo_stack.undo()
        steps += 1
    spin(150)
    print(f"undid {steps} operations -> {len(win.doc.text_annots(0))} boxes remain")
    assert win.doc.text_annots(0) == [], "undo did not unwind cleanly"

    while win.undo_stack.can_redo:
        win.undo_stack.redo()
    spin(150)
    restored = only_box(win)
    assert restored.fontsize == 20.0 and restored.text == "Edited after the fact."
    print("redo restored the final state")

    # --- 7. delete, then undo the delete ------------------------------------
    win.view.select_xref(0, restored.xref)
    win.view.delete_selected()
    spin(150)
    assert win.doc.text_annots(0) == [], "delete did not remove the box"
    win.undo_stack.undo()
    spin(150)
    assert len(win.doc.text_annots(0)) == 1, "undo did not restore the deleted box"
    print("delete + undo verified")

    # --- 8. Escape leaves a box as it is ------------------------------------
    # Only deleting a selected box, or undoing it, takes it away - not Escape, and
    # not picking up another tool halfway through typing.
    win.act_text.setChecked(True)
    spin(60)
    drag(win.view, page_to_view(win, 0, 70, 120), page_to_view(win, 0, 250, 150))
    spin(150)
    assert win.view.text_editor_active
    QTest.keyClicks(win.view, "Kept by Escape")
    QTest.keyClick(win.view, Qt.Key.Key_Escape)
    spin(200)
    assert not win.view.text_editor_active, "Escape should close the editor"
    kept = [b for b in win.doc.text_annots(0) if b.text == "Kept by Escape"]
    assert len(kept) == 1, [b.text for b in win.doc.text_annots(0)]
    assert win.view.tool is Tool.SELECT, "should return to the select tool after placing"
    assert win.view.selected_annot is not None, "the kept box should be selected"
    QTest.keyClick(win.view, Qt.Key.Key_Escape)
    spin(100)
    assert win.view.selected_annot is None, "a second Escape lets go of the box"
    assert len(win.doc.text_annots(0)) == 2, "and the box stays"
    print("Escape while adding a box keeps it")

    box = kept[0].rect
    centre = page_to_view(win, 0, (box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
    send(win.view, QMouseEvent.Type.MouseButtonPress, centre, Qt.MouseButton.LeftButton)
    send(win.view, QMouseEvent.Type.MouseButtonRelease, centre, Qt.MouseButton.NoButton)
    send(win.view, QMouseEvent.Type.MouseButtonDblClick, centre, Qt.MouseButton.LeftButton)
    spin(150)
    assert win.view.text_editor_active, "double-click did not open the editor"
    win.view.editor.set_text("Kept by Escape, edited")
    QTest.keyClick(win.view, Qt.Key.Key_Escape)
    spin(200)
    assert not win.view.text_editor_active
    texts = sorted(b.text for b in win.doc.text_annots(0))
    assert "Kept by Escape, edited" in texts and len(texts) == 2, texts
    print("Escape while editing a box keeps the edit")

    win.act_text.setChecked(True)
    spin(60)
    drag(win.view, page_to_view(win, 0, 300, 120), page_to_view(win, 0, 480, 150))
    spin(150)
    QTest.keyClicks(win.view, "Kept by switching")
    win.act_highlight.setChecked(True)
    spin(200)
    assert not win.view.text_editor_active
    assert win.view.tool is Tool.HIGHLIGHT, "the tool picked up should stay picked up"
    texts = sorted(b.text for b in win.doc.text_annots(0))
    assert "Kept by switching" in texts and len(texts) == 3, texts
    print("picking up another tool while typing keeps the box")

    for _ in range(3):
        win.undo_stack.undo()
    spin(150)
    assert only_box(win).text == "Edited after the fact.", "undo should take the boxes away"
    win.act_select.setChecked(True)
    spin(60)
    print("undo removes them again")

    # --- 9. it survives a save/reload round trip ----------------------------
    assert win._write(doc_path)
    spin(150)
    win.doc.dirty = False
    win.close()
    store.close()

    check = pymupdf.open(doc_path)
    page = check[0]
    saved = [(a.type[1], a.info.get("content")) for a in page.annots()]
    print("independent reader sees:", saved)
    assert saved == [("FreeText", "Edited after the fact.")], saved
    check.close()

    shutil.rmtree(workdir, ignore_errors=True)
    print("TEXT BOX EDITING OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
