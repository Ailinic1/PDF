"""End-to-end tests for context-sensitive right-click menus on the PDF page canvas."""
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

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QContextMenuEvent, QGuiApplication  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QMenu  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.theme import HIGHLIGHT_COLORS, TEXT_COLORS, to_pdf_rgb  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402
from test_highlight_tool import drag, spin  # noqa: E402


def page_to_view(win: MainWindow, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def action_by_text(menu: QMenu, label: str):
    for action in menu.actions():
        if action.text() == label:
            return action
    return None


def menu_labels(menu: QMenu) -> list[str]:
    return [a.text() for a in menu.actions() if not a.isSeparator()]


def colors_close(rgb_a: tuple[float, float, float], rgb_b: tuple[float, float, float]) -> bool:
    return max(abs(a - b) for a, b in zip(rgb_a, rgb_b)) < 0.03


def check_text_selection_menu(win: MainWindow) -> None:
    doc = win.doc
    view = win.view
    words = doc.words(0)
    assert len(words) >= 6
    first, last = words[0], words[4]
    start = page_to_view(win, 0, first[0] + 1, (first[1] + first[3]) / 2)
    end = page_to_view(win, 0, last[2] - 1, (last[1] + last[3]) / 2)
    mid = page_to_view(win, 0, (first[0] + last[2]) / 2, (first[1] + first[3]) / 2)

    win.act_select.setChecked(True)
    drag(view, start, end)
    spin(40)
    assert view.has_text_selection, "expected active text selection"
    selected_text = view.selected_text

    menu = win.canvas_context_menu(mid)
    assert menu is not None
    labels = menu_labels(menu)
    assert labels == [
        "Copy",
        "Highlight",
        "Underline",
        "Strikethrough",
        "Squiggly",
        "Mark for redaction",
        "Clear selection",
    ], f"unexpected text-selection menu: {labels}"

    # Copy action writes selected text to clipboard.
    QGuiApplication.clipboard().setText("")
    action_by_text(menu, "Copy").trigger()
    spin(20)
    assert QGuiApplication.clipboard().text() == selected_text

    # Each markup action creates the right annotation kind and clears selection.
    expected_kinds = [
        ("Highlight", "Highlight"),
        ("Underline", "Underline"),
        ("Strikethrough", "StrikeOut"),
        ("Squiggly", "Squiggly"),
    ]
    for label, pdf_kind in expected_kinds:
        before_count = len(doc.markup_annots(0))
        drag(view, start, end)
        spin(30)
        assert view.has_text_selection
        m = win.canvas_context_menu(mid)
        assert m is not None
        action_by_text(m, label).trigger()
        spin(40)
        annots = doc.markup_annots(0)
        assert len(annots) == before_count + 1, f"{label} did not add markup annotation"
        assert annots[-1].kind == pdf_kind
        assert not view.has_text_selection, f"{label} should clear text selection"
        win.undo()
        spin(30)
        assert len(doc.markup_annots(0)) == before_count

    # Clear selection action clears text selection.
    drag(view, start, end)
    spin(30)
    assert view.has_text_selection
    m = win.canvas_context_menu(mid)
    action_by_text(m, "Clear selection").trigger()
    spin(20)
    assert not view.has_text_selection
    print("text-selection context menu verified (copy, 4 markups + undo, clear)")


def check_annotation_menus(win: MainWindow) -> None:
    doc = win.doc
    view = win.view
    words = doc.words(0)
    w = words[0]
    start = page_to_view(win, 0, w[0] + 1, (w[1] + w[3]) / 2)
    end = page_to_view(win, 0, w[2] - 1, (w[1] + w[3]) / 2)
    hl_pt = page_to_view(win, 0, (w[0] + w[2]) / 2, (w[1] + w[3]) / 2)

    # Create a highlight annotation via text selection menu.
    drag(view, start, end)
    spin(30)
    m = win.canvas_context_menu(hl_pt)
    action_by_text(m, "Highlight").trigger()
    spin(40)
    hl_annots = doc.markup_annots(0)
    assert len(hl_annots) == 1
    hl = hl_annots[0]
    view.clear_selection()

    # Right-click on the unselected highlight -> auto-selects it and offers Recolor & Delete (not Edit).
    menu = win.canvas_context_menu(hl_pt)
    assert menu is not None
    labels = menu_labels(menu)
    assert labels == ["Recolor", "Delete annotation"], f"unexpected markup menu: {labels}"
    assert view.selected_annot is not None and view.selected_annot.xref == hl.xref

    recolor_sub = action_by_text(menu, "Recolor").menu()
    assert recolor_sub is not None
    target_hex = HIGHLIGHT_COLORS[2]  # green
    recolor_act = action_by_text(recolor_sub, target_hex.upper())
    assert recolor_act is not None
    recolor_act.trigger()
    spin(40)
    updated_hl = doc.find_markup_annot(0, hl.xref)
    assert updated_hl is not None
    assert colors_close(updated_hl.color, to_pdf_rgb(target_hex))

    # Undo restores original highlight colour.
    win.undo()
    spin(30)
    restored_hl = doc.find_markup_annot(0, hl.xref)
    assert restored_hl is not None
    assert colors_close(restored_hl.color, hl.color)

    # Delete annotation removes the highlight (and undo restores it).
    menu = win.canvas_context_menu(hl_pt)
    action_by_text(menu, "Delete annotation").trigger()
    spin(40)
    assert len(doc.markup_annots(0)) == 0
    win.undo()
    spin(30)
    assert len(doc.markup_annots(0)) == 1
    # Clean up highlight for next check.
    win.redo()
    spin(30)
    assert len(doc.markup_annots(0)) == 0

    # Now test a FreeText (text box) annotation: Edit text box, Recolor, Delete.
    empty_pt = page_to_view(win, 0, 80.0, 560.0)
    page_menu = win.canvas_context_menu(empty_pt)
    assert page_menu is not None
    action_by_text(page_menu, "Insert text box").trigger()
    spin(40)
    assert view.text_editor_active
    QTest.keyClicks(view, "Context note")
    spin(30)
    view.commit_text()
    spin(50)
    text_annots = doc.text_annots(0)
    assert len(text_annots) == 1
    tb = text_annots[0]
    assert tb.text == "Context note"

    tb_center = page_to_view(
        win,
        0,
        (tb.rect.x0 + tb.rect.x1) / 2,
        (tb.rect.y0 + tb.rect.y1) / 2,
    )
    view.clear_selection()

    tb_menu = win.canvas_context_menu(tb_center)
    assert tb_menu is not None
    tb_labels = menu_labels(tb_menu)
    assert tb_labels == [
        "Edit text box",
        "Recolor",
        "Delete annotation",
    ], f"unexpected text box menu: {tb_labels}"
    assert view.selected_annot is not None and view.selected_annot.xref == tb.xref

    # Recolor text box via submenu.
    tb_recolor = action_by_text(tb_menu, "Recolor").menu()
    new_tb_hex = TEXT_COLORS[5]  # blue (#1565c0)
    action_by_text(tb_recolor, new_tb_hex.upper()).trigger()
    spin(40)
    updated_tb = doc.find_text_annot(0, tb.xref)
    assert updated_tb is not None
    assert colors_close(updated_tb.color, to_pdf_rgb(new_tb_hex))

    # Edit text box opens inline editor; right-clicking inside editor does NOT emit canvas menu.
    tb_menu = win.canvas_context_menu(tb_center)
    action_by_text(tb_menu, "Edit text box").trigger()
    spin(40)
    assert view.text_editor_active

    emitted: list[QPoint] = []
    view.contextMenuRequested.connect(emitted.append)
    ev_inside = QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse,
        tb_center,
        view.viewport().mapToGlobal(tb_center),
    )
    QApplication.sendEvent(view.viewport(), ev_inside)
    spin(20)
    assert not emitted, "right-click inside active inline editor should not emit canvas menu"

    # Right-clicking outside the open editor commits it and emits canvas menu.
    far_pt = page_to_view(win, 0, 420.0, 620.0)
    ev_outside = QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse,
        far_pt,
        view.viewport().mapToGlobal(far_pt),
    )
    QApplication.sendEvent(view.viewport(), ev_outside)
    spin(30)
    assert not view.text_editor_active
    assert len(emitted) == 1
    popup = QApplication.activePopupWidget()
    if popup is not None:
        popup.close()
        spin(20)
    view.contextMenuRequested.disconnect(emitted.append)

    # Delete text box via context menu.
    tb_menu = win.canvas_context_menu(tb_center)
    action_by_text(tb_menu, "Delete annotation").trigger()
    spin(40)
    assert len(doc.text_annots(0)) == 0
    print("annotation context menus verified (markup + text box: edit, recolor, delete)")


def check_page_area_menu_and_edges(win: MainWindow) -> None:
    doc = win.doc
    view = win.view
    empty_pt = page_to_view(win, 0, 420.0, 620.0)

    menu = win.canvas_context_menu(empty_pt)
    assert menu is not None
    labels = menu_labels(menu)
    assert labels == [
        "Insert text box",
        "Rotate page left",
        "Rotate page right",
        "Print current page...",
        "Select all text",
    ], f"unexpected page menu: {labels}"

    # Rotate right and left (undoable).
    assert doc.page_rotation(0) == 0
    action_by_text(menu, "Rotate page right").trigger()
    spin(40)
    assert doc.page_rotation(0) == 90

    empty_pt_rot = page_to_view(win, 0, 420.0, 420.0)
    menu = win.canvas_context_menu(empty_pt_rot)
    action_by_text(menu, "Rotate page left").trigger()
    spin(40)
    assert doc.page_rotation(0) == 0

    # Print current page invokes print_document(pages="current", current_page=0).
    captured: list[tuple[str | None, int | None]] = []
    orig_print = win.print_document

    def fake_print(pages=None, to_pdf=False, exec_dialog=True, current_page=None):
        captured.append((pages, current_page))
        return orig_print(
            pages=pages, to_pdf=to_pdf, exec_dialog=False, current_page=current_page
        )

    win.print_document = fake_print  # type: ignore[method-assign]
    try:
        menu = win.canvas_context_menu(empty_pt)
        action_by_text(menu, "Print current page...").trigger()
        spin(30)
    finally:
        win.print_document = orig_print  # type: ignore[method-assign]
    assert captured == [("current", 0)], f"unexpected print call: {captured}"

    # Select all text selects page text.
    view.clear_text_selection()
    menu = win.canvas_context_menu(empty_pt)
    action_by_text(menu, "Select all text").trigger()
    spin(30)
    assert view.has_text_selection
    view.clear_text_selection()

    # Right-clicking outside any page (gutter) returns None.
    gutter_pt = QPoint(2, 2)
    assert view.page_item_at(gutter_pt) is None
    assert win.canvas_context_menu(gutter_pt) is None
    print("page area context menu and gutter edge case verified")


def main() -> None:
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        doc_path = workdir / "sample.pdf"
        shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

        store = StateStore(workdir / "state.db")
        win = MainWindow(store)
        win.resize(1100, 820)
        win.show()
        assert win.open_path(doc_path)
        win.view.set_zoom(1.0)
        spin(120)

        check_text_selection_menu(win)
        check_annotation_menus(win)
        check_page_area_menu_and_edges(win)

        assert win.save()
        win.close()
        store.close()
    print("CANVAS CONTEXT MENU OK")


if __name__ == "__main__":
    main()
