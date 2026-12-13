"""End-to-end tests for page rotation controls, rendering, layout, annotations and printing."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QKeySequence, QMouseEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.printing import PDF_PRINTER  # noqa: E402
from emberleaf.search import search_page  # noqa: E402
from emberleaf.viewer import MARGIN, Tool  # noqa: E402

RED = (0.95, 0.05, 0.05)
BLUE = (0.05, 0.25, 0.95)
HIGHLIGHT_HEX = "#ffd54f"
HIGHLIGHT_RGB = (1.0, 0.835, 0.31)
TEXT_COLOR_HEX = "#1565c0"
TEXT_COLOR_RGB = (0.082, 0.396, 0.753)


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def make_document(path: Path) -> None:
    """Create a 2-page portrait PDF with corner markers and multi-line text."""
    doc = pymupdf.open()
    for index in range(2):
        page = doc.new_page(width=595, height=842)
        # Distinct corner markers: red top-left, blue bottom-right.
        page.draw_rect(pymupdf.Rect(30, 30, 120, 120), color=RED, fill=RED)
        page.draw_rect(pymupdf.Rect(475, 722, 565, 812), color=BLUE, fill=BLUE)
        page.insert_text((80, 220), f"Alpha Bravo Charlie page {index + 1}", fontsize=18)
        page.insert_text((80, 255), "Delta Echo Foxtrot rotated text line", fontsize=18)
        page.insert_text((80, 290), "Golf Hotel India selection alignment", fontsize=18)
    doc.save(path)
    doc.close()


def color_bbox(pix: pymupdf.Pixmap, rgb: tuple[float, float, float], tolerance: int = 55):
    """Bounding box ``(x0, y0, x1, y1)`` of pixels matching ``rgb`` in ``pix``."""
    target = [round(c * 255) for c in rgb]
    n = pix.n
    samples = pix.samples
    xs: list[int] = []
    ys: list[int] = []
    for y in range(0, pix.height, 2):
        row = y * pix.stride
        for x in range(0, pix.width, 2):
            off = row + x * n
            if all(abs(samples[off + c] - target[c]) <= tolerance for c in range(3)):
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def quadrant_of(bbox: tuple[int, int, int, int], width: int, height: int) -> str:
    cx = (bbox[0] + bbox[2]) / 2.0
    cy = (bbox[1] + bbox[3]) / 2.0
    vertical = "top" if cy < height / 2.0 else "bottom"
    horizontal = "left" if cx < width / 2.0 else "right"
    return f"{vertical}-{horizontal}"


def send_mouse(view, kind, point: QPoint, buttons) -> None:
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
    send_mouse(view, QMouseEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton)
    steps = 6
    for step in range(1, steps + 1):
        mid = QPoint(
            start.x() + (end.x() - start.x()) * step // steps,
            start.y() + (end.y() - start.y()) * step // steps,
        )
        send_mouse(view, QMouseEvent.Type.MouseMove, mid, Qt.MouseButton.LeftButton)
    send_mouse(view, QMouseEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton)


def click(view, point: QPoint) -> None:
    send_mouse(view, QMouseEvent.Type.MouseButtonPress, point, Qt.MouseButton.LeftButton)
    send_mouse(view, QMouseEvent.Type.MouseButtonRelease, point, Qt.MouseButton.NoButton)


def to_viewport(view, pno: int, x: float, y: float) -> QPoint:
    item = view._items[pno]
    return view.mapFromScene(item.mapToScene(QPointF(x, y)))


def render_page_pixmap(doc, pno: int) -> pymupdf.Pixmap:
    with doc.lock:
        return doc.doc[pno].get_pixmap(matrix=pymupdf.Matrix(1.0, 1.0), alpha=False, annots=True)


def check_orientation_and_layout(win: MainWindow) -> None:
    """Rotate CW and CCW via toolbar buttons and shortcuts; check orientation and fit-width."""
    assert win.act_rotate_right.isEnabled()
    assert win.act_rotate_left.isEnabled()
    assert QKeySequence("Ctrl+R") in win.act_rotate_right.shortcuts()
    assert QKeySequence("Ctrl+Shift+R") in win.act_rotate_left.shortcuts()

    # Toolbar buttons exist for both rotate actions.
    assert win.toolbar.widgetForAction(win.act_rotate_right) is not None
    assert win.toolbar.widgetForAction(win.act_rotate_left) is not None

    win.view.fit_width()
    spin(250)
    assert win.view.fit_mode == "width"
    zoom_0 = win.view.zoom
    scene_w_0 = win.view.sceneRect().width()
    assert abs(scene_w_0 - (595 + 2 * MARGIN)) < 1.0, scene_w_0

    pix0 = render_page_pixmap(win.doc, 0)
    assert pix0.height > pix0.width
    red0 = color_bbox(pix0, RED)
    assert red0 is not None and quadrant_of(red0, pix0.width, pix0.height) == "top-left"

    # 0 -> 90 CW via toolbar button click
    btn_cw = win.toolbar.widgetForAction(win.act_rotate_right)
    btn_cw.click()
    spin(250)
    assert win.doc.page_rotation(0) == 90
    assert win.doc.page_rotation(1) == 0  # only current page rotated
    assert win.view.fit_mode == "width"
    assert abs(win.view.sceneRect().width() - (842 + 2 * MARGIN)) < 1.0
    assert win.view.zoom < zoom_0 * 0.85, (win.view.zoom, zoom_0)
    item0 = win.view._items[0]
    assert item0.boundingRect().width() > item0.boundingRect().height()
    # Rendered page fits within viewport width.
    mapped_w = win.view.mapFromScene(item0.sceneBoundingRect()).boundingRect().width()
    assert mapped_w <= win.view.viewport().width() + 2, (mapped_w, win.view.viewport().width())

    pix90 = render_page_pixmap(win.doc, 0)
    assert pix90.width > pix90.height
    red90 = color_bbox(pix90, RED)
    assert red90 is not None and quadrant_of(red90, pix90.width, pix90.height) == "top-right"

    # 90 -> 180 CW via keyboard shortcut (Ctrl+R)
    QTest.keyClick(win, Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)
    spin(250)
    assert win.doc.page_rotation(0) == 180
    assert win.view.fit_mode == "width"
    assert abs(win.view.zoom - zoom_0) < 0.02, (win.view.zoom, zoom_0)
    pix180 = render_page_pixmap(win.doc, 0)
    assert pix180.height > pix180.width
    red180 = color_bbox(pix180, RED)
    assert red180 is not None and quadrant_of(red180, pix180.width, pix180.height) == "bottom-right"

    # 180 -> 270 CW via action trigger
    win.act_rotate_right.trigger()
    spin(250)
    assert win.doc.page_rotation(0) == 270
    pix270 = render_page_pixmap(win.doc, 0)
    assert pix270.width > pix270.height
    red270 = color_bbox(pix270, RED)
    assert red270 is not None and quadrant_of(red270, pix270.width, pix270.height) == "bottom-left"

    # 270 -> 180 CCW via keyboard shortcut (Ctrl+Shift+R)
    QTest.keyClick(
        win,
        Qt.Key.Key_R,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )
    spin(250)
    assert win.doc.page_rotation(0) == 180

    # 180 -> 90 CCW via toolbar button click
    btn_ccw = win.toolbar.widgetForAction(win.act_rotate_left)
    btn_ccw.click()
    spin(250)
    assert win.doc.page_rotation(0) == 90

    # Undo/redo rotation
    win.undo()
    spin(150)
    assert win.doc.page_rotation(0) == 180
    win.redo()
    spin(150)
    assert win.doc.page_rotation(0) == 90

    print("orientation, shortcuts, toolbar, undo/redo and fit-to-width layout OK")


def check_text_selection_search_and_markup(win: MainWindow) -> None:
    """Confirm text selection, search, highlight and strikeout stay aligned on rotated pages."""
    # Page 0 is currently at 90 degrees CW.
    assert win.doc.page_rotation(0) == 90

    words = win.doc.words(0)
    assert words, "expected words on rotated page"
    alpha = next(w for w in words if w[4] == "Alpha")
    charlie = next(w for w in words if w[4] == "Charlie")
    # At 90 CW, original horizontal line (y~220) sits around x ~ 842 - 220 = 622, running vertically.
    assert alpha[0] > 550 and alpha[2] < 660, alpha
    assert charlie[1] > alpha[1], (alpha, charlie)

    # Search match rectangles must also be in display space.
    matches = search_page(win.doc, 0, "Bravo", match_case=False)
    assert len(matches) == 1
    mx0, my0, mx1, my1 = matches[0].rects[0]
    bravo = next(w for w in words if w[4] == "Bravo")
    assert abs(mx0 - bravo[0]) < 2.0 and abs(my0 - bravo[1]) < 2.0, (matches[0].rects[0], bravo)

    # Highlight drag across "Alpha" -> "Charlie" on the 90-degree rotated page.
    win.act_highlight.setChecked(True)
    win.highlight_color_button.set_color(HIGHLIGHT_HEX)
    spin(80)
    start = to_viewport(win.view, 0, (alpha[0] + alpha[2]) / 2, (alpha[1] + alpha[3]) / 2)
    end = to_viewport(win.view, 0, (charlie[0] + charlie[2]) / 2, (charlie[1] + charlie[3]) / 2)
    drag(win.view, start, end)
    spin(250)

    markups = win.doc.markup_annots(0)
    assert len(markups) == 1 and markups[0].kind == "Highlight"
    hl = markups[0]
    # Rendered yellow pixels must overlap the display-space highlight rect!
    pix = render_page_pixmap(win.doc, 0)
    yellow = color_bbox(pix, HIGHLIGHT_RGB, tolerance=65)
    assert yellow is not None, "highlight did not render on rotated page"
    assert abs(yellow[0] - hl.rect.x0) < 12 and abs(yellow[1] - hl.rect.y0) < 12, (yellow, hl.rect)
    assert abs(yellow[2] - hl.rect.x1) < 12 and abs(yellow[3] - hl.rect.y1) < 12, (yellow, hl.rect)

    # Clicking the highlight with Select tool must hit and select it in display space.
    win.act_select.setChecked(True)
    spin(80)
    click(win.view, to_viewport(win.view, 0, (bravo[0] + bravo[2]) / 2, (bravo[1] + bravo[3]) / 2))
    spin(100)
    assert win.view.selected_annot is not None
    assert win.view.selected_annot.xref == hl.xref

    # Strikethrough drag on the second line ("Delta" -> "Foxtrot") at 90 degrees.
    delta = next(w for w in words if w[4] == "Delta")
    foxtrot = next(w for w in words if w[4] == "Foxtrot")
    win.act_strikethrough.setChecked(True)
    spin(80)
    drag(
        win.view,
        to_viewport(win.view, 0, (delta[0] + delta[2]) / 2, (delta[1] + delta[3]) / 2),
        to_viewport(win.view, 0, (foxtrot[0] + foxtrot[2]) / 2, (foxtrot[1] + foxtrot[3]) / 2),
    )
    spin(250)
    markups = win.doc.markup_annots(0)
    assert len(markups) == 2 and any(m.kind == "StrikeOut" for m in markups)
    strike = next(m for m in markups if m.kind == "StrikeOut")
    assert abs(strike.rect.x0 - delta[0]) < 15 and abs(strike.rect.y0 - delta[1]) < 15

    print("text selection, search, highlight and strikethrough alignment at 90 deg OK")


def check_freetext_on_rotated_page(win: MainWindow) -> None:
    """Place, select and move a FreeText annotation on a rotated page."""
    assert win.doc.page_rotation(0) == 90
    win.act_text.setChecked(True)
    win.size_spin.setValue(18.0)
    win.text_color_button.set_color(TEXT_COLOR_HEX)
    spin(80)
    assert win.view.tool is Tool.TEXT

    # Click in open space on the 90-degree rotated page: display (180, 180).
    click(win.view, to_viewport(win.view, 0, 180, 180))
    spin(100)
    assert win.view.text_editor_active
    QTest.keyClicks(win.view, "ROTATED NOTE")
    win.view.commit_text()
    spin(250)

    annots = win.doc.text_annots(0)
    assert len(annots) == 1
    note = annots[0]
    assert note.text == "ROTATED NOTE"
    assert abs(note.rect.x0 - 180) < 5 and abs(note.rect.y0 - 180) < 5, note.rect

    # Verify the blue text ink renders inside the display-space box and horizontally.
    pix = render_page_pixmap(win.doc, 0)
    # Exclude the blue corner marker by checking pixels inside the note box.
    note_pix = pymupdf.Pixmap(pix, 0)
    xs, ys = [], []
    x_start = max(0, int(note.rect.x0) - 2)
    x_end = min(note_pix.width, int(note.rect.x1) + 2)
    y_start = max(0, int(note.rect.y0) - 2)
    y_end = min(note_pix.height, int(note.rect.y1) + 2)
    target = [round(c * 255) for c in TEXT_COLOR_RGB]
    for y in range(y_start, y_end):
        for x in range(x_start, x_end):
            px = note_pix.pixel(x, y)
            if all(abs(px[i] - target[i]) <= 65 for i in range(3)):
                xs.append(x)
                ys.append(y)
    assert xs, "FreeText ink did not render inside its display rectangle on rotated page"
    assert (max(xs) - min(xs)) > (max(ys) - min(ys)), "FreeText should render upright horizontally"

    # Drag the FreeText box by (+60, +40) in display space and verify it moves accordingly.
    # Grab away from the centre N/S resize handles so it triggers Handle.MOVE.
    win.act_select.setChecked(True)
    spin(80)
    old_rect = pymupdf.Rect(note.rect)
    gx, gy = old_rect.x0 + 45.0, (old_rect.y0 + old_rect.y1) / 2
    drag(
        win.view,
        to_viewport(win.view, 0, gx, gy),
        to_viewport(win.view, 0, gx + 60, gy + 40),
    )
    spin(250)
    moved = win.doc.find_text_annot(0, note.xref)
    assert moved is not None
    assert abs((moved.rect.x0 - old_rect.x0) - 60) < 4, (old_rect, moved.rect)
    assert abs((moved.rect.y0 - old_rect.y0) - 40) < 4, (old_rect, moved.rect)

    # Rotate further (90 -> 180 -> 270 -> 90) and verify annotations stay aligned with hit-testing.
    win.act_rotate_right.trigger()  # 180
    spin(200)
    assert win.doc.page_rotation(0) == 180
    moved_180 = win.doc.find_text_annot(0, note.xref)
    assert moved_180 is not None
    assert win.doc.text_annot_at(0, pymupdf.Point(moved_180.rect.x0 + 10, moved_180.rect.y0 + 10)) is not None

    win.act_rotate_right.trigger()  # 270
    spin(200)
    assert win.doc.page_rotation(0) == 270
    words_270 = win.doc.words(0)
    alpha_270 = next(w for w in words_270 if w[4] == "Alpha")
    assert alpha_270[0] < 260, alpha_270  # at 270 CW, y~220 maps to x~220

    # Return to 90 CW for the print and save checks.
    win.act_rotate_left.trigger()  # 180
    win.act_rotate_left.trigger()  # 90
    spin(250)
    assert win.doc.page_rotation(0) == 90

    print("FreeText placement, rendering, dragging and cross-rotation alignment OK")


def check_printing_rotated_page(win: MainWindow, out_pdf: Path) -> None:
    """Print the 90-degree rotated page to PDF and verify orientation and annotations."""
    assert win.doc.page_rotation(0) == 90
    dialog = win.print_document(pages="current", to_pdf=True, exec_dialog=False)
    assert dialog is not None
    index = dialog.printer_box.findData(PDF_PRINTER)
    assert index >= 0
    dialog.printer_box.setCurrentIndex(index)
    dialog.file_edit.setText(str(out_pdf))
    dialog.paper_box.setCurrentIndex(dialog.paper_box.findData("A4"))
    dialog.orientation_box.setCurrentIndex(dialog.orientation_box.findData("auto"))
    dialog.annots_check.setChecked(True)
    dialog.refresh()
    spin(100)
    assert dialog.job is not None and dialog.job.ok
    assert dialog.print_now(), "printing rotated page to PDF should succeed"
    dialog.close()
    spin(100)

    assert out_pdf.is_file()
    printed = pymupdf.open(out_pdf)
    try:
        assert printed.page_count == 1
        page = printed[0]
        assert page.rect.width > page.rect.height, f"expected landscape print, got {page.rect}"
        pix = page.get_pixmap(matrix=pymupdf.Matrix(1.0, 1.0), alpha=False)
        red = color_bbox(pix, RED)
        assert red is not None and quadrant_of(red, pix.width, pix.height) == "top-right", red
        yellow = color_bbox(pix, HIGHLIGHT_RGB, tolerance=70)
        assert yellow is not None, "highlight missing from printed rotated page"
        # Yellow highlight on a 90-CW page must sit in the right half of the printed sheet.
        assert (yellow[0] + yellow[2]) / 2.0 > pix.width * 0.55, (yellow, pix.width)
    finally:
        printed.close()
    print("printing rotated page orientation and annotations OK")


def check_save_and_reopen(win: MainWindow, doc_path: Path) -> None:
    """Save rotated document and verify a fresh reader sees the rotation and annotations."""
    assert win.save()
    spin(150)
    fresh = pymupdf.open(doc_path)
    try:
        assert fresh[0].rotation == 90
        assert fresh[1].rotation == 0
        types = sorted(a.type[1] for a in fresh[0].annots())
        assert types == ["FreeText", "Highlight", "StrikeOut"], types
    finally:
        fresh.close()
    print("save and reopen rotated document OK")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-rot-"))
    doc_path = workdir / "rotated.pdf"
    out_pdf = workdir / "printed_rotated.pdf"
    make_document(doc_path)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(doc_path)
    spin(400)

    check_orientation_and_layout(win)
    check_text_selection_search_and_markup(win)
    check_freetext_on_rotated_page(win)
    check_printing_rotated_page(win, out_pdf)
    check_save_and_reopen(win, doc_path)

    win.close()
    store.close()
    app.quit()
    print("ROTATION OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
