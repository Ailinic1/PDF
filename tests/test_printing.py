"""Ctrl+P: the print dialog, its preview, and what actually comes out of the printer.

No printer is needed: the dialog's "Save as PDF file" printer goes through exactly
the same painting code as a CUPS printer, so the file it writes is checked with a
fresh MuPDF reader - page count, paper size and orientation, n-up layout, ranges,
copies, greyscale and whether annotations made it onto the paper.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtGui import QKeySequence  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.printing import (  # noqa: E402
    PDF_PRINTER,
    SETTINGS_KEY,
    PrintSettings,
    grid_for,
    parse_page_ranges,
    select_pages,
)

#: One fill colour per page, so a printed sheet says which pages it holds.
COLORS = [
    (1.0, 0.0, 0.0),
    (0.0, 0.7, 0.0),
    (0.0, 0.0, 1.0),
    (1.0, 0.0, 1.0),
    (0.0, 0.8, 0.8),
    (0.5, 0.3, 0.0),
]
HIGHLIGHT = (1.0, 0.85, 0.0)


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def make_document(path: Path) -> None:
    doc = pymupdf.open()
    for index, color in enumerate(COLORS):
        # Page 5 is landscape, to exercise auto-rotation and orientation.
        width, height = (842, 595) if index == 4 else (595, 842)
        page = doc.new_page(width=width, height=height)
        page.draw_rect(pymupdf.Rect(60, 60, width - 60, height / 2), color=color, fill=color)
        page.insert_text((72, height - 100), f"Page {index + 1}", fontsize=24)
    # A highlight in empty space on page 1, so it is easy to look for.
    first = doc[0]
    annot = first.add_highlight_annot(pymupdf.Rect(60, 600, 535, 700))
    annot.set_colors(stroke=HIGHLIGHT)
    annot.update()
    doc.save(path)
    doc.close()


def has_color(pix: pymupdf.Pixmap, rgb, tolerance: int = 40, step: int = 3) -> bool:
    target = [round(c * 255) for c in rgb]
    n = pix.n
    samples = pix.samples
    for y in range(0, pix.height, step):
        row = y * pix.stride
        for x in range(0, pix.width, step):
            offset = row + x * n
            pixel = samples[offset:offset + 3] if n >= 3 else samples[offset:offset + 1] * 3
            if all(abs(pixel[i] - target[i]) <= tolerance for i in range(3)):
                return True
    return False


def image_has_color(image, rgb, tolerance: int = 40) -> bool:
    for y in range(0, image.height(), 3):
        for x in range(0, image.width(), 3):
            color = image.pixelColor(x, y)
            if (abs(color.red() - round(rgb[0] * 255)) <= tolerance
                    and abs(color.green() - round(rgb[1] * 255)) <= tolerance
                    and abs(color.blue() - round(rgb[2] * 255)) <= tolerance):
                return True
    return False


def open_dialog(win: MainWindow, out: Path, **changes):
    dialog = win.print_document(exec_dialog=False)
    assert dialog is not None
    index = dialog.printer_box.findData(PDF_PRINTER)
    dialog.printer_box.setCurrentIndex(index)
    dialog.file_edit.setText(str(out))
    dialog.paper_box.setCurrentIndex(dialog.paper_box.findData("A4"))
    for name, value in changes.items():
        apply_change(dialog, name, value)
    dialog.refresh()
    return dialog


def apply_change(dialog, name: str, value) -> None:
    combos = {
        "per_sheet": dialog.per_sheet_box,
        "subset": dialog.subset_box,
        "orientation": dialog.orientation_box,
        "scaling": dialog.scaling_box,
        "color": dialog.color_box,
        "dpi": dialog.quality_box,
        "order": dialog.order_box,
    }
    if name in combos:
        box = combos[name]
        index = box.findData(value)
        assert index >= 0, (name, value)
        box.setCurrentIndex(index)
    elif name == "range":
        dialog.radio_range.setChecked(True)
        dialog.range_edit.setText(value)
    elif name == "current":
        dialog.radio_current.setChecked(True)
    elif name == "reverse":
        dialog.reverse_check.setChecked(value)
    elif name == "copies":
        dialog.copies_spin.setValue(value)
    elif name == "collate":
        dialog.collate_check.setChecked(value)
    elif name == "annotations":
        dialog.annots_check.setChecked(value)
    elif name == "borders":
        dialog.borders_check.setChecked(value)
    else:
        raise KeyError(name)


def printed(path: Path) -> pymupdf.Document:
    assert path.exists() and path.stat().st_size > 0, f"nothing written to {path}"
    return pymupdf.open(path)


def sheet_colors(page: pymupdf.Page) -> list[int]:
    pix = page.get_pixmap(matrix=pymupdf.Matrix(0.4, 0.4))
    return [index for index, color in enumerate(COLORS) if has_color(pix, color)]


def check_pure_functions() -> None:
    assert parse_page_ranges("1-3, 5, 8-", 10) == [0, 1, 2, 4, 7, 8, 9]
    assert parse_page_ranges("1 - 3; 7", 10) == [0, 1, 2, 6]
    assert parse_page_ranges("-2", 10) == [0, 1]
    assert parse_page_ranges("4-2", 10) == [3, 2, 1]
    for bad in ("0", "11", "abc", "1--2", "", "  "):
        try:
            parse_page_ranges(bad, 10)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} should be refused")

    settings = PrintSettings(subset="odd")
    assert select_pages(settings, 6, 0) == [0, 2, 4], "odd = page numbers 1, 3, 5"
    settings = PrintSettings(subset="even", reverse=True)
    assert select_pages(settings, 6, 0) == [5, 3, 1]
    settings = PrintSettings(pages="current")
    assert select_pages(settings, 6, 3) == [3]

    assert grid_for(1, False) == (1, 1)
    assert grid_for(2, True) == (2, 1), "2-up on landscape paper is side by side"
    assert grid_for(2, False) == (1, 2)
    assert grid_for(6, False) == (2, 3)
    assert grid_for(16, True) == (4, 4)

    saved = PrintSettings(per_sheet=4, copies=3, pages="range", range_text="2", dpi=600,
                          reverse=True, subset="odd")
    restored = PrintSettings.from_json(saved.to_json())
    assert restored.per_sheet == 4 and restored.dpi == 600
    assert not restored.reverse and restored.subset == "all", "reverse/odd are per job"
    assert restored.copies == 1 and restored.pages == "all" and restored.range_text == "", (
        "copies and the page range belong to one job, not to the next one"
    )
    assert PrintSettings.from_json("{not json").per_sheet == 1
    assert PrintSettings.from_json('{"per_sheet": 5, "dpi": "x"}').per_sheet == 1


def main() -> int:
    check_pure_functions()

    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-print-"))
    sample = workdir / "colours.pdf"
    make_document(sample)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    spin(100)

    # --- 1. Ctrl+P and the toolbar menu, off with nothing open --------------
    assert win.act_print.shortcut() == QKeySequence(QKeySequence.StandardKey.Print)
    assert win.act_print.shortcut().toString() == "Ctrl+P", win.act_print.shortcut().toString()
    assert not win.act_print.isEnabled(), "nothing to print yet"
    assert win.print_document(exec_dialog=False) is None
    menu = [action.text() for action in win.print_menu.actions()]
    assert menu == ["Print", "Print current page...", "Print to PDF file..."], menu

    assert win.open_path(sample)
    spin(300)
    assert win.act_print.isEnabled() and win.print_button.isEnabled()

    # --- 2. the whole document, one page per sheet --------------------------
    out = workdir / "all.pdf"
    dialog = open_dialog(win, out)
    assert dialog.job.ok and dialog.job.sheet_count == 6
    assert dialog.print_button.text() == "Save"
    assert "6 pages on 6 sheets" in dialog.summary.text(), dialog.summary.text()
    image = dialog.preview.sheet_image()
    assert image is not None and image_has_color(image, COLORS[0]), "preview shows page 1"
    assert image_has_color(image, HIGHLIGHT), "the preview carries the highlight"
    dialog.preview.set_sheet(2)
    assert dialog.sheet_spin.value() == 3 and dialog.sheet_info.text() == "Page 3"
    assert image_has_color(dialog.preview.sheet_image(), COLORS[2])
    assert dialog.print_now(), "printing to a PDF file should succeed"
    doc = printed(out)
    assert doc.page_count == 6, doc.page_count
    a4 = pymupdf.paper_rect("a4")
    first = doc[0].rect
    assert abs(first.width - a4.width) < 2 and abs(first.height - a4.height) < 2, first
    landscape = doc[4].rect
    assert landscape.width < landscape.height, (
        "auto orientation picks one paper orientation for the job, and auto-rotate "
        "turns the landscape page to fit it"
    )
    for index in range(6):
        assert sheet_colors(doc[index]) == [index], (index, sheet_colors(doc[index]))
    pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(0.4, 0.4))
    assert has_color(pix, HIGHLIGHT), "annotations print by default"
    doc.close()
    remembered = PrintSettings.from_json(store.get_setting(SETTINGS_KEY))
    assert remembered.printer == PDF_PRINTER, "the printer used is remembered"
    assert "Printed 6 sheet(s)" in win.status_right.text(), win.status_right.text()

    # --- 3. four pages per sheet --------------------------------------------
    out = workdir / "four-up.pdf"
    dialog = open_dialog(win, out, per_sheet=4, borders=True)
    assert dialog.job.sheet_count == 2
    assert dialog.sheet_info.text() == "Pages 1, 2, 3, 4", dialog.sheet_info.text()
    assert dialog.order_box.isEnabled()
    assert dialog.print_now()
    doc = printed(out)
    assert doc.page_count == 2
    assert sheet_colors(doc[0]) == [0, 1, 2, 3], sheet_colors(doc[0])
    assert sheet_colors(doc[1]) == [4, 5], sheet_colors(doc[1])
    doc.close()
    assert PrintSettings.from_json(store.get_setting(SETTINGS_KEY)).per_sheet == 4
    # The next dialog starts from the remembered layout.
    dialog = win.print_document(exec_dialog=False)
    assert dialog.per_sheet_box.currentData() == 4, "pages per sheet should be remembered"
    dialog.deleteLater()

    # --- 4. a range, reversed ----------------------------------------------
    out = workdir / "range.pdf"
    dialog = open_dialog(win, out, per_sheet=1, range="2-4", reverse=True)
    assert dialog.job.pages == [3, 2, 1], dialog.job.pages
    assert dialog.print_now()
    doc = printed(out)
    assert [sheet_colors(page) for page in doc] == [[3], [2], [1]]
    doc.close()

    # --- 5. a bad range blocks printing and says why --------------------------
    dialog = open_dialog(win, workdir / "never.pdf", per_sheet=1, range="2-99")
    assert not dialog.print_button.isEnabled(), "an impossible range must not print"
    assert not dialog.range_error.isHidden() and "99" in dialog.range_error.text()
    assert dialog.range_edit.property("failed") is True
    assert not dialog.print_now()
    assert not (workdir / "never.pdf").exists()
    dialog.range_edit.setText("1, 3")
    dialog.refresh()
    assert dialog.print_button.isEnabled() and dialog.range_error.isHidden()
    dialog.deleteLater()

    # --- 6. odd pages only, two collated copies --------------------------------
    out = workdir / "copies.pdf"
    dialog = open_dialog(win, out, per_sheet=1, subset="odd", copies=2, collate=True)
    assert dialog.collate_check.isEnabled()
    assert dialog.print_now()
    doc = printed(out)
    assert [sheet_colors(page) for page in doc] == [[0], [2], [4], [0], [2], [4]], (
        [sheet_colors(page) for page in doc]
    )
    doc.close()
    out = workdir / "uncollated.pdf"
    dialog = open_dialog(win, out, per_sheet=1, range="1-2", copies=2, collate=False)
    assert dialog.print_now()
    doc = printed(out)
    assert [sheet_colors(page) for page in doc] == [[0], [0], [1], [1]]
    doc.close()

    # --- 7. greyscale, no annotations, current page only ----------------------
    win.view.goto_page(0)
    spin(100)
    out = workdir / "plain.pdf"
    dialog = open_dialog(win, out, current=True, color=False, annotations=False)
    assert dialog.job.pages == [0]
    image = dialog.preview.sheet_image()
    assert not image_has_color(image, COLORS[0]), "the greyscale preview has no red"
    assert dialog.print_now()
    doc = printed(out)
    assert doc.page_count == 1
    pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(0.4, 0.4))
    assert not has_color(pix, COLORS[0]), "greyscale output should have no red"
    assert not has_color(pix, HIGHLIGHT), "annotations were switched off"
    doc.close()

    # --- 8. orientation, scaling and the menu entries -------------------------
    out = workdir / "landscape.pdf"
    dialog = open_dialog(win, out, range="5", orientation="auto", color=True)
    assert dialog.print_now()
    doc = printed(out)
    rect = doc[0].rect
    assert rect.width > rect.height, "a landscape page alone prints on landscape paper"
    doc.close()

    out = workdir / "actual.pdf"
    dialog = open_dialog(win, out, range="1", scaling="actual")
    assert dialog.job.placements(
        0, dialog.preview.paper_rect(), 72.0
    )[0].scale == 1.0, "actual size is one device point per PDF point"
    assert not dialog.scale_spin.isEnabled()
    apply_change(dialog, "scaling", "custom")
    dialog.refresh()
    assert dialog.scale_spin.isEnabled()
    dialog.deleteLater()

    dialog = win.print_document(pages="current", exec_dialog=False)
    assert dialog.radio_current.isChecked()
    dialog.deleteLater()
    dialog = win.print_document(to_pdf=True, exec_dialog=False)
    assert dialog.printer_box.currentData() == PDF_PRINTER
    assert not dialog.file_widget.isHidden()
    dialog.deleteLater()

    # Printing over the document itself is refused rather than clobbering it.
    dialog = open_dialog(win, sample)
    before = sample.read_bytes()
    from PySide6.QtWidgets import QMessageBox

    original = QMessageBox.warning
    QMessageBox.warning = staticmethod(lambda *args, **kwargs: None)
    try:
        assert not dialog.print_now()
    finally:
        QMessageBox.warning = original
    assert sample.read_bytes() == before
    dialog.deleteLater()

    for tab in win.tabs.tabs():
        tab.doc.dirty = False
    win.close()
    spin(50)
    print("printing: all checks passed")
    app.quit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
