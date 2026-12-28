"""End-to-end tests for multi-column text detection and column-confined annotation wrapping."""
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
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.annotations import collect_page_annotations  # noqa: E402
from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import PdfDocument  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402
from test_columns import GUTTER, VOCAB, inside, lines_of, make_article, prose, selected  # noqa: E402

NOTE_TEXT = (
    "This multi-line annotation comment must wrap cleanly inside the target column "
    "only and never bleed across the gutter into neighbouring column text."
)


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def send_mouse(
    view,
    kind,
    point: QPoint,
    buttons,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    event = QMouseEvent(
        kind,
        QPointF(point),
        view.viewport().mapToGlobal(QPointF(point)),
        Qt.MouseButton.LeftButton,
        buttons,
        modifiers,
    )
    QApplication.sendEvent(view.viewport(), event)


def click(view, point: QPoint) -> None:
    send_mouse(view, QMouseEvent.Type.MouseButtonPress, point, Qt.MouseButton.LeftButton)
    send_mouse(view, QMouseEvent.Type.MouseButtonRelease, point, Qt.MouseButton.NoButton)


def drag(
    view,
    start: QPoint,
    end: QPoint,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    send_mouse(
        view, QMouseEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, modifiers
    )
    for step in range(1, 7):
        mid = QPoint(
            start.x() + (end.x() - start.x()) * step // 6,
            start.y() + (end.y() - start.y()) * step // 6,
        )
        send_mouse(view, QMouseEvent.Type.MouseMove, mid, Qt.MouseButton.LeftButton, modifiers)
    send_mouse(
        view, QMouseEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton, modifiers
    )


def page_to_view(win: MainWindow, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def check_diverse_multicolumn_detection(workdir: Path) -> None:
    """Verify 2/3/4-column, ragged-right, tight-gutter merged-line, overhanging URL,
    unequal-height column overshoot, and pre-rotated landscape column detection."""
    rng = random.Random(19)
    pdf_path = workdir / "layouts.pdf"
    doc = pymupdf.open()

    # Page 0: Ragged-right 2-column with 2-3 words per line.
    p0 = doc.new_page(width=612, height=792)
    ragged = (
        "Supercalifragilistic comprehension of multidimensional layout.\n"
        "Short conclusion.\n"
        "Another extraordinarily long analytical observation here.\n"
        "Brief note.\n"
        "Understanding annotations across columns."
    )
    p0.insert_textbox(pymupdf.Rect(72, 100, 290, 480), ragged, fontsize=11, fontname="helv")
    p0.insert_textbox(pymupdf.Rect(320, 100, 540, 480), ragged, fontsize=11, fontname="helv")

    # Page 1: 3-column newsletter layout.
    p1 = doc.new_page(width=612, height=792)
    col3_specs = ((48, 206), (226, 384), (404, 562))
    col3_boxes = []
    for x0, x1 in col3_specs:
        r = pymupdf.Rect(x0, 90, x1, 460)
        rem = p1.insert_textbox(
            r, prose(rng, 65), fontsize=9.5, fontname="tiro", align=pymupdf.TEXT_ALIGN_JUSTIFY
        )
        assert rem >= 0
        col3_boxes.append(pymupdf.Rect(r.x0, r.y0, r.x1, r.y1 - rem))

    # Page 2: 4-column landscape datasheet.
    p2 = doc.new_page(width=792, height=612)
    for x0 in (42, 222, 402, 582):
        rem = p2.insert_textbox(
            pymupdf.Rect(x0, 80, x0 + 160, 480),
            prose(rng, 55),
            fontsize=9.0,
            fontname="helv",
        )
        assert rem >= 0

    # Page 3: Tight 6pt gutter in one content stream where PyMuPDF merges both columns
    # into a single (block, line) per row.
    p3 = doc.new_page(width=612, height=792)
    font = pymupdf.Font("tiro")
    tw = pymupdf.TextWriter(p3.rect)
    left_line = "Left column analysis method result data line alpha."
    left_w = font.text_length(left_line, fontsize=10)
    right_x = 72.0 + left_w + 6.0
    for row in range(10):
        y = 100.0 + row * 12.5
        tw.append((72.0, y), left_line, font=font, fontsize=10)
        tw.append(
            (right_x, y),
            "Right column network signal layer model line omega.",
            font=font,
            fontsize=10,
        )
    tw.write_text(p3)

    # Page 4: Two columns where left column has an overhanging URL AND is shorter than right column.
    p4 = doc.new_page(width=612, height=792)
    p4.insert_textbox(
        pymupdf.Rect(72, 100, 300, 260),
        prose(rng, 35),
        fontsize=10,
        fontname="tiro",
        align=pymupdf.TEXT_ALIGN_JUSTIFY,
    )
    p4.insert_text(
        (72, 192),
        "See https://github.com/emberleaf/repository/documentation/col",
        fontsize=10,
        fontname="tiro",
    )
    rem_short = p4.insert_textbox(
        pymupdf.Rect(72, 200, 300, 340),
        prose(rng, 25),
        fontsize=10,
        fontname="tiro",
        align=pymupdf.TEXT_ALIGN_JUSTIFY,
    )
    assert rem_short >= 0
    left_short_bottom = 340.0 - rem_short
    rem_tall = p4.insert_textbox(
        pymupdf.Rect(312, 100, 540, 620),
        prose(rng, 145),
        fontsize=10,
        fontname="tiro",
        align=pymupdf.TEXT_ALIGN_JUSTIFY,
    )
    assert rem_tall >= 0
    right_tall_bottom = 620.0 - rem_tall
    assert right_tall_bottom > left_short_bottom + 70

    # Page 5: Pre-rotated (/Rotate 90) 2-column page whose text is horizontal on screen.
    p5 = doc.new_page(width=612, height=792)
    p5.set_rotation(90)
    dm = p5.derotation_matrix
    for disp_x0, disp_x1, tag in ((60, 370, "left"), (410, 720, "right")):
        for idx in range(8):
            disp_pt = pymupdf.Point(disp_x0, 110 + idx * 14)
            p5.insert_text(
                disp_pt * dm,
                f"Rotated {tag} column running text sentence number {idx} here.",
                fontsize=10,
                fontname="helv",
                rotate=90,
            )

    doc.save(str(pdf_path))
    doc.close()

    pdf = PdfDocument(pdf_path)
    try:
        # 1. Ragged 2-col
        cols0 = [c for c in pdf.columns(0) if c.column_count >= 2]
        assert len(cols0) == 2, cols0
        hl0 = pdf.snap_selection(0, pymupdf.Point(75, 108), pymupdf.Point(280, 260))
        assert hl0 and all(r.x1 < 305 for r in hl0), hl0

        # 2. 3-col: selecting middle column stays strictly inside middle column (226..384)
        cols1 = [c for c in pdf.columns(1) if c.column_count == 3]
        assert len(cols1) == 3, cols1
        mid_box = col3_boxes[1]
        mid_words = pdf.words(1)
        mid_lines = lines_of(mid_words, mid_box)
        s_pt = pymupdf.Point(mid_lines[0][0][0] - 2, (mid_lines[0][0][1] + mid_lines[0][0][3]) / 2)
        e_pt = pymupdf.Point(mid_box.x1 - 2, (mid_lines[-1][-1][1] + mid_lines[-1][-1][3]) / 2)
        assert selected(pdf, 1, s_pt, e_pt) == inside(mid_words, mid_box)
        bounds_mid = pdf.column_wrap_bounds(1, pymupdf.Point(250, 140))
        assert bounds_mid is not None and bounds_mid[0] >= 220 and bounds_mid[1] <= 390, bounds_mid

        # 3. 4-col landscape
        cols2 = [c for c in pdf.columns(2) if c.column_count == 4]
        assert len(cols2) == 4, cols2
        bounds_c3 = pdf.column_wrap_bounds(2, pymupdf.Point(420, 140))
        assert bounds_c3 is not None and 400 <= bounds_c3[0] and bounds_c3[1] <= 575, bounds_c3

        # 4. Tight 6pt gutter merged lines: highlights and triple-click line selection never cross gutter
        cols3 = [c for c in pdf.columns(3) if c.column_count == 2]
        assert len(cols3) == 2, cols3
        cut_x = cols3[0].zone_x1
        rects3, text3 = pdf.snap_selection_with_text(
            3, pymupdf.Point(75, 96), pymupdf.Point(72 + left_w - 4, 215)
        )
        assert len(rects3) == 10, len(rects3)
        assert all(r.x1 < cut_x for r in rects3), (rects3, cut_x)
        assert "Right" not in text3 and text3.count("Left") == 10
        line_rects, line_txt = pdf.line_selection_at(3, pymupdf.Point(90, 96))
        assert len(line_rects) == 1 and line_rects[0].x1 < cut_x, line_rects
        assert "Right" not in line_txt and "Left" in line_txt

        # 5. Overhanging URL + shorter left column overshoot
        cols4 = [c for c in pdf.columns(4) if c.column_count == 2]
        assert len(cols4) == 2, cols4
        # Column wrap bounds ignore the 1-line URL overhang and stop at the 300pt margin.
        b4_left = pdf.column_wrap_bounds(4, pymupdf.Point(100, 140))
        assert b4_left is not None and abs(b4_left[1] - 300.0) <= 2.0, b4_left
        # Dragging from top of left column deep into the empty space below left column
        # (beside right column, and even slightly below right_tall_bottom on left side)
        # stays strictly inside left column!
        for end_y in (left_short_bottom + 55.0, right_tall_bottom + 12.0):
            r_overshoot = pdf.snap_selection(
                4, pymupdf.Point(76, 106), pymupdf.Point(220, end_y)
            )
            assert len(r_overshoot) >= 6, (end_y, r_overshoot)
            assert all(r.x0 < GUTTER for r in r_overshoot), (end_y, r_overshoot)
            assert sum(1 for r in r_overshoot if r.x1 > 301.0) == 1, (end_y, r_overshoot)

        # 6. Pre-rotated /Rotate 90 landscape 2-column page
        cols5 = [c for c in pdf.columns(5) if c.column_count == 2]
        assert len(cols5) == 2, cols5
        b5_left = pdf.column_wrap_bounds(5, pymupdf.Point(100, 140))
        assert b5_left is not None and b5_left[1] < 400.0, b5_left
        r5 = pdf.snap_selection(5, pymupdf.Point(70, 106), pymupdf.Point(340, 205))
        assert len(r5) == 8 and all(r.x1 < 400.0 for r in r5), r5
    finally:
        pdf.close()
    print("diverse multi-column layouts (ragged, 3-col, 4-col, 6pt merged, URL overhang, rotated) OK")


def check_gui_column_annotation_wrapping(workdir: Path) -> None:
    """Verify FreeText annotations, markup tools, sidebar notes, 180-deg rotation,
    and the Annotations panel wrap and order strictly by column."""
    doc_path = workdir / "article_annot.pdf"
    make_article(doc_path)

    app = QApplication.instance() or QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1120, 840)
    win.show()
    assert win.open_path(doc_path)
    win.view.set_zoom(1.0)
    spin(300)

    try:
        win.size_spin.setValue(11.0)
        win.font_box.setCurrentText("Helvetica")
        win.text_color_button.set_color("#1565c0")
        spin(40)

        # 1. Single-click in Left Column (x=95, y=210): live editor and saved FreeText
        # must wrap strictly within Left Column (x1 <= 300 < GUTTER=306), across multiple lines.
        win.act_text.setChecked(True)
        spin(40)
        assert win.view.tool is Tool.TEXT
        click(win.view, page_to_view(win, 0, 95, 210))
        spin(80)
        assert win.view.text_editor_active
        live_left_rect = win.view.editor.page_rect
        assert live_left_rect.left() >= 72.0 - 1.0, live_left_rect
        assert live_left_rect.right() <= 300.5, (
            f"live editor crossed left column into gutter/right column: {live_left_rect}"
        )
        win.view.editor.set_text(NOTE_TEXT)
        spin(40)
        assert win.view.editor.line_count() >= 3, win.view.editor.line_count()
        win.view.commit_text()
        spin(120)

        left_notes = win.doc.text_annots(0)
        assert len(left_notes) == 1
        left_note = left_notes[0]
        assert left_note.rect.x0 >= 71.0 and left_note.rect.x1 <= 301.0 < GUTTER, left_note.rect
        assert left_note.rect.height >= 3 * 11.0 * 1.15, left_note.rect

        # Verify rendered blue pixels of the FreeText note do NOT cross GUTTER (306).
        with win.doc.lock:
            pix = win.doc.doc[0].get_pixmap(matrix=pymupdf.Matrix(1.0, 1.0), alpha=False, annots=True)
        blue_xs = []
        for y in range(max(0, int(left_note.rect.y0) - 2), min(pix.height, int(left_note.rect.y1) + 4)):
            for x in range(60, 560):
                r, g, b = pix.pixel(x, y)
                if b > 140 and b > r + 60:
                    blue_xs.append(x)
        assert blue_xs, "expected rendered blue pixels for left-column FreeText annotation"
        assert max(blue_xs) < GUTTER, f"rendered FreeText ink crossed gutter: max_x={max(blue_xs)}"

        # 2. Single-click near right edge of Left Column (x=288, y=310):
        # box nudges left inside Left Column and still never crosses GUTTER.
        win.act_text.setChecked(True)
        spin(40)
        click(win.view, page_to_view(win, 0, 288, 310))
        spin(80)
        assert win.view.text_editor_active
        win.view.editor.set_text("Edge click wraps inside left column only without spilling.")
        spin(40)
        assert win.view.editor.line_count() >= 2
        win.view.commit_text()
        spin(100)
        edge_note = win.doc.text_annots(0)[-1]
        assert edge_note.rect.x0 >= 71.0 and edge_note.rect.x1 <= 301.0 < GUTTER, edge_note.rect

        # 3. Single-click in Right Column (x=330, y=200): wraps strictly within Right Column (312..540).
        win.act_text.setChecked(True)
        spin(40)
        click(win.view, page_to_view(win, 0, 330, 200))
        spin(80)
        assert win.view.text_editor_active
        win.view.editor.set_text(NOTE_TEXT)
        spin(40)
        win.view.commit_text()
        spin(100)
        right_note = win.doc.text_annots(0)[-1]
        assert right_note.rect.x0 >= 311.0 > GUTTER and right_note.rect.x1 <= 541.0, right_note.rect
        assert right_note.rect.height >= 3 * 11.0 * 1.15, right_note.rect

        # 4. Drag-creating a text box starting in Left Column and overshooting into Right Column
        # clamps to Left Column unless Shift is held.
        win.act_text.setChecked(True)
        spin(40)
        drag(
            win.view,
            page_to_view(win, 0, 82, 580),
            page_to_view(win, 0, 440, 610),
        )
        spin(80)
        assert win.view.text_editor_active
        win.view.editor.set_text("Dragged across gutter stays clamped to starting column.")
        win.view.commit_text()
        spin(100)
        clamped_drag_note = win.doc.text_annots(0)[-1]
        assert clamped_drag_note.rect.x0 >= 71.0 and clamped_drag_note.rect.x1 <= 301.0 < GUTTER, (
            clamped_drag_note.rect
        )

        # Holding Shift while dragging explicitly allows spanning across columns.
        win.act_text.setChecked(True)
        spin(40)
        drag(
            win.view,
            page_to_view(win, 0, 82, 650),
            page_to_view(win, 0, 480, 680),
            Qt.KeyboardModifier.ShiftModifier,
        )
        spin(80)
        assert win.view.text_editor_active
        win.view.editor.set_text("Explicit Shift-drag banner spans columns.")
        win.view.commit_text()
        spin(100)
        banner_note = win.doc.text_annots(0)[-1]
        assert banner_note.rect.x1 > 460.0, banner_note.rect
        # Remove the Shift-drag banner so upper/lower column notes stay clean for order check.
        win.undo()
        spin(60)

        # 5. Single-click in full-width Abstract (x=120, y=130) is NOT confined to 300pt:
        # it gets the full 260pt default width (120..380) across x=306.
        win.act_text.setChecked(True)
        spin(40)
        click(win.view, page_to_view(win, 0, 120, 130))
        spin(80)
        assert win.view.text_editor_active
        abs_rect = win.view.editor.page_rect
        assert abs(abs_rect.width() - 260.0) < 2.0 and abs_rect.right() > 370.0, abs_rect
        win.view.editor.set_text("Abstract full-width note.")
        win.view.commit_text()
        spin(100)

        # 6. Restyling left_note to a larger font size re-wraps vertically while staying in Left Column.
        win.view.select_xref(0, left_note.xref)
        spin(40)
        old_h = left_note.rect.height
        win.size_spin.setValue(15.0)
        spin(100)
        restyled_left = win.doc.find_text_annot(0, left_note.xref)
        assert restyled_left is not None
        assert restyled_left.rect.x1 <= 301.0 < GUTTER, restyled_left.rect
        assert restyled_left.rect.height > old_h, (restyled_left.rect.height, old_h)

        # 7. Annotations panel lists annotations in multi-column reading order:
        # Abstract (y=130) -> Left Column (y=210, y=310) -> Right Column (y=200) -> Lower Left (y=580)!
        entries = collect_page_annotations(win.doc, 0)
        texts = [e.text for e in entries]
        idx_abs = next(i for i, t in enumerate(texts) if "Abstract full-width" in t)
        idx_left1 = next(i for i, t in enumerate(texts) if t == NOTE_TEXT and entries[i].x < GUTTER)
        idx_left2 = next(i for i, t in enumerate(texts) if "Edge click wraps" in t)
        idx_right = next(i for i, t in enumerate(texts) if t == NOTE_TEXT and entries[i].x > GUTTER)
        idx_lower_left = next(i for i, t in enumerate(texts) if "Dragged across gutter" in t)
        assert idx_abs < idx_left1 < idx_left2 < idx_right < idx_lower_left, texts

        # 8. Page 1 Sidebar: clicking in sidebar (x=76, y=92) wraps inside sidebar (< 200pt),
        # never bleeding into the summary column (200..540).
        win.view.goto_page(1)
        spin(120)
        win.size_spin.setValue(10.0)
        win.act_text.setChecked(True)
        spin(40)
        click(win.view, page_to_view(win, 1, 76, 92))
        spin(80)
        assert win.view.text_editor_active
        win.view.editor.set_text("Sidebar annotation wraps strictly within the narrow sidebar strip.")
        win.view.commit_text()
        spin(100)
        sb_note = win.doc.text_annots(1)[-1]
        assert sb_note.rect.x0 >= 71.0 and sb_note.rect.x1 < 195.0, sb_note.rect

        # 9. Rotate Page 0 by 180 degrees: horizontal columns swap sides in display space,
        # and clicking in the display-left column still wraps strictly left of GUTTER.
        win.view.goto_page(0)
        spin(80)
        win.rotate_clockwise()
        win.rotate_clockwise()
        spin(120)
        assert win.doc.page_rotation(0) == 180
        win.act_text.setChecked(True)
        spin(40)
        click(win.view, page_to_view(win, 0, 95, 220))
        spin(80)
        assert win.view.text_editor_active
        rot180_rect = win.view.editor.page_rect
        assert rot180_rect.right() <= GUTTER, rot180_rect
        win.view.editor.set_text("180-degree rotated column note wraps inside its column.")
        win.view.commit_text()
        spin(100)
        rot180_note = win.doc.text_annots(0)[-1]
        assert rot180_note.rect.x1 <= GUTTER, rot180_note.rect

        # Save and verify persistence in an independent PyMuPDF reader.
        assert win.save()
        spin(100)
    finally:
        win.close()
        store.close()
        app.processEvents()

    fresh = pymupdf.open(str(doc_path))
    try:
        fp0, fp1 = fresh[0], fresh[1]  # keep pages alive: PyMuPDF annots bind to their page
        freetexts_p0 = [pymupdf.Rect(a.rect) for a in fp0.annots() if a.type[1] == "FreeText"]
        assert len(freetexts_p0) == 6, len(freetexts_p0)
        freetexts_p1 = [pymupdf.Rect(a.rect) for a in fp1.annots() if a.type[1] == "FreeText"]
        assert len(freetexts_p1) == 1 and freetexts_p1[0].x1 < 195.0, freetexts_p1[0]
    finally:
        fresh.close()
    print("GUI FreeText column wrapping, sidebar wrapping, 180-deg rotation, and panel order OK")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-multicol-annot-"))
    try:
        check_diverse_multicolumn_detection(workdir)
        check_gui_column_annotation_wrapping(workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print("MULTICOLUMN ANNOTATIONS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
