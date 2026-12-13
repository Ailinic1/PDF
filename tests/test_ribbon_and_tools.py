"""End-to-end tests for IndependentCAD-style ribbon, color-coded icons, hover tool
readout, dedicated multi-column text selection without editing, and new tools
(Hand, Underline, Squiggly, Actual Size).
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
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.icons import icon_color  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.theme import build_qss  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402
from test_columns import centre, lines_of, make_article, overshoot  # noqa: E402
from test_highlight_tool import drag, send, spin  # noqa: E402
from test_text_selection import click, expected_text, page_to_view  # noqa: E402


def make_three_column_pdf(path: Path) -> dict[str, pymupdf.Rect]:
    """Build a clean three-column page to stress-test multi-column text selection."""
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((50, 62), "Three-Column Layout Verification Document", fontsize=15)

    cols = {
        "C1": pymupdf.Rect(42, 95, 202, 420),
        "C2": pymupdf.Rect(226, 95, 386, 420),
        "C3": pymupdf.Rect(410, 95, 570, 420),
    }
    bodies = {
        "C1": (
            "Alpha column opens with steady prose sentences arranged to fill each line "
            "cleanly across the narrow column width without crossing into the neighbour. "
            "Every line in alpha belongs only to the first column from top to bottom."
        ),
        "C2": (
            "Bravo middle column carries independent prose lines separated by clear "
            "vertical gutters on both sides. Selecting inside bravo must never bleed "
            "into alpha on the left or charlie on the right."
        ),
        "C3": (
            "Charlie right column finishes the three-column band with distinct words "
            "so cross-column selection order can be verified unambiguously from start "
            "to end across all three columns."
        ),
    }
    for key, rect in cols.items():
        page.insert_textbox(rect, bodies[key], fontsize=10, fontname="helv")
    doc.save(path)
    doc.close()
    return cols


def check_ribbon_and_hover(workdir: Path) -> None:
    doc_path = workdir / "sample.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

    store = StateStore(workdir / "ribbon.db")
    win = MainWindow(store)
    win.resize(1180, 820)
    win.show()
    assert win.open_path(doc_path)
    spin(250)

    # 1. Flat square-corner stylesheet check
    for theme_name in ("dark", "light"):
        qss = build_qss(theme_name)
        assert "qlineargradient" not in qss, f"{theme_name}: flat CAD theme must not use linear gradients"
        assert "border-radius: 0px;" in qss

    # 2. AppBar menus & document name
    file_labels = [a.text() for a in win.file_menu.actions() if a.text()]
    assert "Open" in file_labels and "Save" in file_labels and "Print" in file_labels
    view_labels = [a.text() for a in win.view_menu.actions() if a.text()]
    assert "Chapters" in view_labels and "Actual size" in view_labels
    assert win.app_bar.doc_label.text() == "sample.pdf"

    # 3. Ribbon tabs & shared widget hosting
    assert win.ribbon.tab_names() == ["HOME", "ANNOTATE", "VIEW", "FILE"]
    assert win.ribbon.active_tab == "HOME"
    for tab_name in ("ANNOTATE", "VIEW", "FILE", "HOME"):
        win.ribbon.set_active_tab(tab_name)
        spin(30)
        assert win.ribbon.active_tab == tab_name
    assert win.zoom_box.isVisible()
    assert win.font_box.isVisible()

    # 4. Color-coded icons across tool categories
    palette_colors = {
        icon_color("select", "dark"),
        icon_color("highlight", "dark"),
        icon_color("strikethrough", "dark"),
        icon_color("underline", "dark"),
        icon_color("squiggly", "dark"),
        icon_color("text_box", "dark"),
        icon_color("edit_text", "dark"),
        icon_color("open", "dark"),
        icon_color("rotate_right", "dark"),
    }
    assert len(palette_colors) >= 8, f"expected distinct category icon colours, got {palette_colors}"

    # Verify rendered button pixmap actually contains its color-coded ink
    for action, icon_name in (
        (win.act_text_select, "text_select"),
        (win.act_highlight, "highlight"),
        (win.act_underline, "underline"),
        (win.act_edit_text, "edit_text"),
    ):
        btn = win.ribbon.button_for_action(action)
        assert btn is not None
        img = btn.icon().pixmap(20, 20).toImage()
        target = QColor(icon_color(icon_name, "dark"))
        hits = sum(
            1
            for y in range(img.height())
            for x in range(img.width())
            if img.pixelColor(x, y).alpha() > 80
            and abs(img.pixelColor(x, y).red() - target.red()) <= 35
            and abs(img.pixelColor(x, y).green() - target.green()) <= 35
            and abs(img.pixelColor(x, y).blue() - target.blue()) <= 35
        )
        assert hits > 15, f"icon {icon_name} did not render in its category colour ({hits} px)"

    # 5. Dedicated hover tool-name area updates on enter/leave and active tool change
    readout = win.ribbon.hover_readout
    assert readout.isVisible()
    assert readout.displayed_name == "Select"

    for action, want_name, want_key in (
        (win.act_text_select, "Select Text", "I"),
        (win.act_hand, "Hand", "G"),
        (win.act_underline, "Underline", "U"),
        (win.act_squiggly, "Squiggly", "Q"),
        (win.act_edit_text, "Edit Text", "E"),
        (win.act_rotate_right, "Rotate Right", "Ctrl+R"),
    ):
        btn = win.ribbon.button_for_action(action)
        assert btn is not None
        QApplication.sendEvent(btn, QEvent(QEvent.Type.Enter))
        assert readout.hovered_name == want_name, (readout.hovered_name, want_name)
        assert readout.displayed_name == want_name
        assert readout.shortcut_label.text() == want_key
        assert bool(readout.hint_label.text())
        QApplication.sendEvent(btn, QEvent(QEvent.Type.Leave))
        assert readout.hovered_name == ""
        assert readout.displayed_name == "Select"

    # Switching active tool updates resting display in the hover readout
    win.act_text_select.trigger()
    spin(40)
    assert readout.displayed_name == "Select Text"
    assert readout.shortcut_label.text() == "I"
    print("ribbon, AppBar, color-coded icons, and hover tool name area OK")

    win.close()
    store.close()


def check_dedicated_text_select_tool(workdir: Path) -> None:
    article_path = workdir / "article.pdf"
    boxes = make_article(article_path)

    store = StateStore(workdir / "textsel_tool.db")
    win = MainWindow(store)
    win.resize(1180, 820)
    win.show()
    assert win.open_path(article_path)
    win.view.set_zoom(1.0)
    spin(300)

    # Add a FreeText box on the page (below the left column paragraph) so we can
    # prove Tool.TEXT_SELECT never selects, moves, or opens inline editing on it.
    words = win.doc.words(0)
    la_lines = lines_of(words, boxes["LA"])
    target_word = la_lines[1][2]
    box_rect = pymupdf.Rect(70, 680, 230, 710)
    xref = win.doc.add_freetext(0, box_rect, "Overlay note", 11.0, (0.9, 0.2, 0.1), "helv")
    win.view.invalidate_page(0)
    spin(120)

    # Arm dedicated Text Select tool via keyboard shortcut 'I'
    win.view.setFocus()
    QTest.keyClick(win, Qt.Key.Key_I)
    spin(60)
    assert win.view.tool is Tool.TEXT_SELECT
    assert win.view.viewport().cursor().shape() == Qt.CursorShape.IBeamCursor

    # Click, drag, and double-click right on the FreeText box: MUST NEVER select,
    # move, or open inline editing on the annotation.
    box_center = page_to_view(
        win, 0, (box_rect.x0 + box_rect.x1) / 2, (box_rect.y0 + box_rect.y1) / 2
    )
    click(win.view, box_center)
    spin(40)
    assert win.view.selected_annot is None, "TEXT_SELECT must never select annotations"
    assert not win.view.text_editor_active, "TEXT_SELECT must never open inline editor"
    send(win.view, QMouseEvent.Type.MouseButtonDblClick, box_center, Qt.MouseButton.LeftButton)
    spin(40)
    assert win.view.selected_annot is None
    assert not win.view.text_editor_active
    drag(win.view, box_center, QPoint(box_center.x() + 50, box_center.y() + 10))
    spin(60)
    assert win.view.selected_annot is None
    assert not win.view.text_editor_active
    assert win.doc.find_text_annot(0, xref).rect == box_rect

    # Double-click selects a single word; triple-click selects that column's line.
    w_pt = centre(target_word)
    w_view = page_to_view(win, 0, w_pt.x, w_pt.y)
    send(win.view, QMouseEvent.Type.MouseButtonDblClick, w_view, Qt.MouseButton.LeftButton)
    spin(60)
    assert win.view.selected_annot is None
    assert not win.view.text_editor_active
    assert win.view.selected_text == target_word[4], (win.view.selected_text, target_word[4])

    # Triple-click immediately selects the whole line in that column (no right-column bleed)
    click(win.view, w_view)
    spin(60)
    want_line = " ".join(w[4] for w in la_lines[1])
    assert win.view.selected_text == want_line, (win.view.selected_text, want_line)
    assert not win.view.text_editor_active

    # Multi-column drag inside right column RA: zero left-column bleed
    clipboard = QGuiApplication.clipboard()
    ra_start, ra_end = overshoot(words, boxes["RA"])
    drag(
        win.view,
        page_to_view(win, 0, ra_start.x, ra_start.y),
        page_to_view(win, 0, ra_end.x, ra_end.y),
    )
    spin(100)
    assert win.view.has_text_selection
    assert not win.view.text_editor_active
    ra_lines = lines_of(words, boxes["RA"])
    want_ra = expected_text([w for line in ra_lines for w in line])
    clipboard.clear()
    win.view.setFocus()
    QTest.keyClick(win.view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    spin(50)
    assert clipboard.text() == want_ra, (clipboard.text(), want_ra)

    # Cross-column drag from left column LB into right column RA
    left = lines_of(words, boxes["LB"])
    start_w, end_w = left[2][1], ra_lines[1][2]
    drag(
        win.view,
        page_to_view(win, 0, centre(start_w).x, centre(start_w).y),
        page_to_view(win, 0, centre(end_w).x, centre(end_w).y),
    )
    spin(100)
    tail = [w for line in left[2:] for w in line][1:]
    head = [w for line in ra_lines[:2] for w in line][: len(ra_lines[0]) + 3]
    want_across = expected_text(tail + head)
    assert win.view.selected_text == want_across

    # Ctrl+A selects all page text in reading order
    QTest.keyClick(win.view, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    spin(60)
    assert win.view.has_text_selection
    assert len(win.view.selected_text.split()) == len(win.doc.words(0))

    win.doc.dirty = False
    win.close()
    store.close()

    # Three-column layout test
    tri_path = workdir / "three_col.pdf"
    cols = make_three_column_pdf(tri_path)
    store3 = StateStore(workdir / "tri.db")
    win3 = MainWindow(store3)
    win3.resize(1180, 820)
    win3.show()
    assert win3.open_path(tri_path)
    win3.view.set_zoom(1.0)
    spin(300)

    win3.act_text_select.trigger()
    spin(50)
    w3 = win3.doc.words(0)
    c2_lines = lines_of(w3, cols["C2"])
    assert len(c2_lines) >= 3
    s2, e2 = centre(c2_lines[0][0]), centre(c2_lines[-1][-1])
    drag(
        win3.view,
        page_to_view(win3, 0, s2.x, s2.y),
        page_to_view(win3, 0, e2.x, e2.y),
    )
    spin(100)
    sel_c2 = win3.view.selected_text
    assert "Bravo" in sel_c2 and "bravo" in sel_c2
    assert "Alpha" not in sel_c2 and "Charlie" not in sel_c2, sel_c2
    print("dedicated text selection tool (no editing, 2-col & 3-col, dbl/triple-click, Ctrl+A) OK")

    win3.close()
    store3.close()


def check_hand_underline_squiggly_and_actual_size(workdir: Path) -> None:
    doc_path = workdir / "tools.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

    store = StateStore(workdir / "tools.db")
    win = MainWindow(store)
    win.resize(1180, 820)
    win.show()
    assert win.open_path(doc_path)
    win.view.set_zoom(1.0)
    spin(300)

    words = win.doc.words(0)
    w1, w2 = words[8], words[18]
    w3, w4 = words[22], words[32]

    # 1. Hand tool: never selects text or annotations
    win.act_hand.trigger()
    spin(40)
    assert win.view.tool is Tool.HAND
    drag(
        win.view,
        page_to_view(win, 0, (w1[0] + w1[2]) / 2, (w1[1] + w1[3]) / 2),
        page_to_view(win, 0, (w2[0] + w2[2]) / 2, (w2[1] + w2[3]) / 2),
    )
    spin(60)
    assert not win.view.has_text_selection
    assert win.view.selected_annot is None
    assert not win.view.text_editor_active

    # 2. Underline tool (shortcut U) + undo/redo + recolor + save
    win.act_underline.trigger()
    spin(40)
    assert win.view.tool is Tool.UNDERLINE
    drag(
        win.view,
        page_to_view(win, 0, (w1[0] + w1[2]) / 2, (w1[1] + w1[3]) / 2),
        page_to_view(win, 0, (w2[0] + w2[2]) / 2, (w2[1] + w2[3]) / 2),
    )
    spin(120)
    markups = win.doc.markup_annots(0)
    assert len(markups) == 1 and markups[0].kind == "Underline", markups

    # 3. Squiggly tool (shortcut Q)
    win.act_squiggly.trigger()
    spin(40)
    assert win.view.tool is Tool.SQUIGGLY
    drag(
        win.view,
        page_to_view(win, 0, (w3[0] + w3[2]) / 2, (w3[1] + w3[3]) / 2),
        page_to_view(win, 0, (w4[0] + w4[2]) / 2, (w4[1] + w4[3]) / 2),
    )
    spin(120)
    kinds = [m.kind for m in win.doc.markup_annots(0)]
    assert kinds == ["Underline", "Squiggly"], kinds

    # Undo & redo squiggly
    win.undo()
    spin(60)
    assert [m.kind for m in win.doc.markup_annots(0)] == ["Underline"]
    win.redo()
    spin(60)
    assert [m.kind for m in win.doc.markup_annots(0)] == ["Underline", "Squiggly"]

    # Recolor underline via Select tool + swatch
    win.act_select.trigger()
    ul = win.doc.markup_annots(0)[0]
    win.view.select_xref(0, ul.xref)
    win.underline_color_button.set_color("#1565c0")
    spin(80)
    updated_ul = win.doc.find_markup_annot(0, ul.xref)
    assert updated_ul is not None and updated_ul.color[2] > 0.6

    # Save and verify with fresh PyMuPDF reader
    assert win.save()
    spin(80)
    fresh = pymupdf.open(doc_path)
    saved_types = [a.type[1] for a in fresh[0].annots()]
    fresh.close()
    assert "Underline" in saved_types and "Squiggly" in saved_types, saved_types

    # 4. Actual size (Ctrl+0)
    win.view.set_zoom(1.75)
    spin(40)
    win.act_actual_size.trigger()
    spin(40)
    assert abs(win.view.zoom - 1.0) < 1e-4

    print("Hand, Underline, Squiggly, and Actual Size tools OK")
    win.close()
    store.close()


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-ribbon-tools-"))
    QApplication.instance() or QApplication(sys.argv[:1])
    try:
        check_ribbon_and_hover(workdir)
        check_dedicated_text_select_tool(workdir)
        check_hand_underline_squiggly_and_actual_size(workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print("RIBBON AND TOOLS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
