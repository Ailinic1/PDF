"""End-to-end tests for the page thumbnails panel and page organisation workflow."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import (  # noqa: E402
    QByteArray,
    QEventLoop,
    QMimeData,
    QPointF,
    Qt,
    QTimer,
    QUrl,
)
from PySide6.QtGui import QColor, QDropEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import PdfError  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.theme import build_qss  # noqa: E402
from emberleaf.thumbnails import (  # noqa: E402
    THUMB_MIME,
    InsertBlankPageDialog,
    InsertPdfPagesDialog,
)

PAGE_SPECS = [
    ("Alpha Page One", (0.90, 0.12, 0.12), 595.0, 842.0),
    ("Bravo Page Two", (0.12, 0.72, 0.22), 595.0, 842.0),
    ("Charlie Page Three", (0.12, 0.30, 0.90), 842.0, 595.0),  # landscape
    ("Delta Page Four", (0.95, 0.65, 0.08), 595.0, 842.0),
]


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_for_thumbnails(win: MainWindow, indices: list[int], timeout_ms: int = 4000) -> None:
    waited = 0
    while waited < timeout_ms:
        if all(win.thumbnails.thumbnail_image(i) is not None for i in indices):
            return
        spin(40)
        waited += 40
    missing = [i for i in indices if win.thumbnails.thumbnail_image(i) is None]
    raise AssertionError(f"thumbnails did not render within {timeout_ms} ms: missing {missing}")


def make_colored_pdf(path: Path) -> None:
    doc = pymupdf.open()
    for label, rgb, w, h in PAGE_SPECS:
        page = doc.new_page(width=w, height=h)
        page.draw_rect(pymupdf.Rect(40, 40, w - 40, 220), color=rgb, fill=rgb)
        page.insert_text((72, 300), label, fontsize=22)
    doc.save(str(path))
    doc.close()


def make_source_pdf(path: Path, prefix: str = "Source", count: int = 3, password: str | None = None) -> None:
    doc = pymupdf.open()
    for index in range(count):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 120), f"{prefix}-{index + 1}", fontsize=20)
    if password:
        doc.save(
            str(path),
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=password,
            owner_pw=f"{password}-owner",
        )
    else:
        doc.save(str(path))
    doc.close()


def page_texts(doc_or_path) -> list[str]:
    if isinstance(doc_or_path, (str, Path)):
        raw = pymupdf.open(str(doc_or_path))
        try:
            return [page.get_text("text").strip() for page in raw]
        finally:
            raw.close()
    with doc_or_path.lock:
        return [page.get_text("text").strip() for page in doc_or_path.doc]


def image_has_rgb(image, rgb: tuple[float, float, float], tolerance: int = 50) -> bool:
    target = QColor.fromRgbF(*rgb)
    hits = 0
    for y in range(0, image.height(), 2):
        for x in range(0, image.width(), 2):
            c = image.pixelColor(x, y)
            if (
                abs(c.red() - target.red()) <= tolerance
                and abs(c.green() - target.green()) <= tolerance
                and abs(c.blue() - target.blue()) <= tolerance
            ):
                hits += 1
                if hits >= 20:
                    return True
    return False


def simulate_thumb_drop(win: MainWindow, pages: list[int], pos: QPointF) -> None:
    mime = QMimeData()
    mime.setData(THUMB_MIME, QByteArray(json.dumps(pages).encode("utf-8")))
    event = QDropEvent(
        pos,
        Qt.DropAction.MoveAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    win.thumbnails.list.dropEvent(event)
    assert event.isAccepted()


def main() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-thumbnails-"))
    try:
        main_pdf = workdir / "pages.pdf"
        source_pdf = workdir / "external.pdf"
        protected_pdf = workdir / "protected.pdf"
        drop_pdf = workdir / "dropped.pdf"
        second_pdf = workdir / "second.pdf"
        extracted_pdf = workdir / "extracted.pdf"

        make_colored_pdf(main_pdf)
        make_source_pdf(source_pdf, prefix="Ext", count=3)
        make_source_pdf(protected_pdf, prefix="Secret", count=2, password="open-sesame")
        make_source_pdf(drop_pdf, prefix="Dropped", count=2)
        make_source_pdf(second_pdf, prefix="TabTwo", count=2)

        store = StateStore(workdir / "state.db")
        win = MainWindow(store)
        win.resize(1200, 840)
        win.show()
        spin(120)

        # --- 1. Empty state, visibility persistence, ribbon & QSS checks -----
        assert win.thumbnails.page_count() == 0
        assert win.thumbnails.status.text() == "No document"
        assert not win.thumbnails.isVisible()
        assert not win.act_thumbnails.isChecked()
        assert not win.thumbnails.btn_insert_blank.isEnabled()
        assert not win.thumbnails.btn_insert_pdf.isEnabled()
        assert not win.thumbnails.btn_extract.isEnabled()
        assert not win.thumbnails.btn_delete.isEnabled()
        assert win.ribbon.button_for_action(win.act_thumbnails) is not None
        assert any(a is win.act_thumbnails for a in win.view_menu.actions())

        for theme_name in ("dark", "light"):
            qss = build_qss(theme_name)
            assert "qlineargradient" not in qss
            assert "thumbnailsList" in qss
            assert "thumbnailsStatus" in qss
            assert "thumbAction" in qss

        win.act_thumbnails.setChecked(True)
        spin(80)
        assert win.thumbnails.isVisible()
        assert store.get_setting("thumbnails_visible") == "1"

        # --- 2. Open PDF, render miniature previews, check colours & aspect --
        assert win.open_path(main_pdf)
        spin(150)
        assert win.thumbnails.page_count() == 4
        assert win.thumbnails.status.text() == "4 pages"
        assert win.page_spin.maximum() == 4
        assert win.page_total.text() == " / 4"
        assert not win.doc.dirty

        wait_for_thumbnails(win, [0, 1, 2, 3])
        for index, (_label, rgb, w, h) in enumerate(PAGE_SPECS):
            img = win.thumbnails.thumbnail_image(index)
            assert img is not None and not img.isNull()
            assert image_has_rgb(img, rgb), f"thumbnail {index} missing expected page colour"
            if w > h:
                assert img.width() > img.height(), f"landscape page {index} thumbnail wrong aspect"
            else:
                assert img.height() > img.width(), f"portrait page {index} thumbnail wrong aspect"

        # Verify dark and light theme painting of the dock succeeds cleanly
        for theme_name in ("light", "dark"):
            win.apply_theme(theme_name)
            spin(60)
            shot = win.thumbnails.grab().toImage()
            assert shot.width() > 0 and shot.height() > 0
        print("thumbnails render, colours, aspect ratios and themes OK")

        # --- 3. Click navigation, canvas sync, and multi-select guards -------
        win.thumbnails._on_item_clicked(win.thumbnails.list.item(2))
        spin(80)
        assert win.view.current_page == 2
        assert win.page_spin.value() == 3
        assert win.thumbnails.current_page == 2

        win.view.goto_page(1)
        spin(80)
        assert win.thumbnails.current_page == 1
        assert win.thumbnails.selected_pages() == [1]

        win.thumbnails.select_pages([0, 2])
        assert win.thumbnails.selected_pages() == [0, 2]
        assert win.thumbnails.status.text() == "4 pages (2 selected)"
        assert win.thumbnails.btn_delete.isEnabled()

        win.thumbnails.select_pages([0, 1, 2, 3])
        assert not win.thumbnails.btn_delete.isEnabled(), "cannot delete all pages"
        win.thumbnails.select_pages([1])
        assert win.thumbnails.btn_delete.isEnabled()
        print("navigation sync and selection guards OK")

        # --- 4. Drag-to-reorder (single & multi-page) + zoom/dirty/page sync -
        win.view.set_zoom(1.5)
        spin(80)
        assert abs(win.view.zoom - 1.5) < 1e-4
        assert win.view.fit_mode == "none"
        assert win.zoom_box.currentText() == "150%"

        # No-op reorder must leave a clean document clean
        assert not win.move_pages([1], 1)
        assert not win.move_pages([1], 2)
        assert not win.doc.dirty

        # Drag page 3 ("Delta") above page 0 via real QDropEvent
        first_rect = win.thumbnails.list.visualItemRect(win.thumbnails.list.item(0))
        simulate_thumb_drop(win, [3], QPointF(first_rect.center().x(), first_rect.top() + 2))
        spin(120)
        assert page_texts(win.doc) == [
            "Delta Page Four",
            "Alpha Page One",
            "Bravo Page Two",
            "Charlie Page Three",
        ]
        assert win.doc.dirty
        assert win.tab.title.startswith("*")
        assert win.windowTitle().startswith("* ")
        assert win.act_save.isEnabled()
        assert win.view.current_page == 0
        assert win.page_spin.value() == 1
        assert win.page_spin.maximum() == 4
        assert win.page_total.text() == " / 4"
        assert abs(win.view.zoom - 1.5) < 1e-4, f"zoom drifted: {win.view.zoom}"
        assert win.view.fit_mode == "none"
        assert win.zoom_box.currentText() == "150%"

        wait_for_thumbnails(win, [0, 1])
        assert image_has_rgb(win.thumbnails.thumbnail_image(0), PAGE_SPECS[3][1])
        assert image_has_rgb(win.thumbnails.thumbnail_image(1), PAGE_SPECS[0][1])

        # Multi-page drag: move pages [0, 2] ("Delta", "Bravo") to the end
        last_rect = win.thumbnails.list.visualItemRect(win.thumbnails.list.item(3))
        simulate_thumb_drop(win, [0, 2], QPointF(last_rect.center().x(), last_rect.bottom() + 4))
        spin(120)
        assert page_texts(win.doc) == [
            "Alpha Page One",
            "Charlie Page Three",
            "Delta Page Four",
            "Bravo Page Two",
        ]
        assert win.thumbnails.selected_pages() == [2, 3]
        assert abs(win.view.zoom - 1.5) < 1e-4
        print("drag-to-reorder (single & multi-page) OK")

        # --- 5. Insert blank page (match reference + dialog custom size) -----
        win.view.fit_width()
        spin(80)
        assert win.view.fit_mode == "width"
        assert win.zoom_box.currentText() == "Fit width"

        pos = win.insert_blank_page(index=2)
        spin(120)
        assert pos == 2
        assert win.doc.page_count == 5
        assert win.page_spin.maximum() == 5
        assert win.page_total.text() == " / 5"
        assert win.view.current_page == 2
        assert win.page_spin.value() == 3
        assert win.thumbnails.page_count() == 5
        assert win.thumbnails.selected_pages() == [2]
        assert page_texts(win.doc)[2] == ""
        assert win.view.fit_mode == "width"
        assert win.zoom_box.currentText() == "Fit width"

        # Dialog preset: A4 Landscape at beginning
        blank_dlg = InsertBlankPageDialog(win.doc.page_count, anchor_page=2, parent=win)
        begin_idx = blank_dlg.position_box.findData(0)
        assert begin_idx >= 0
        blank_dlg.position_box.setCurrentIndex(begin_idx)
        blank_dlg.size_box.setCurrentIndex(1)  # A4
        blank_dlg.orientation_box.setCurrentIndex(1)  # Landscape
        assert blank_dlg.insert_index() == 0
        w_pt, h_pt = blank_dlg.page_dimensions()
        assert (w_pt, h_pt) == (842.0, 595.0)
        blank_dlg.close()

        pos0 = win.insert_blank_page(index=0, width=w_pt, height=h_pt)
        spin(100)
        assert pos0 == 0
        assert win.doc.page_count == 6
        rect0 = win.doc.page_rect(0)
        assert abs(rect0.width - 842.0) < 1.0 and abs(rect0.height - 595.0) < 1.0
        assert win.view.fit_mode == "width"
        print("insert blank page (matched & custom size) OK")

        # --- 6. Insert pages from another PDF (dialog range + protected + drop)
        win.view.fit_page()
        spin(80)
        assert win.view.fit_mode == "page"
        assert win.zoom_box.currentText() == "Fit page"

        pdf_dlg = InsertPdfPagesDialog(
            source_pdf.name, 3, win.doc.page_count, anchor_page=1, default_insert_index=2, parent=win
        )
        pdf_dlg.range_edit.setText("99")
        assert not pdf_dlg._ok_btn.isEnabled()
        assert pdf_dlg.range_edit.property("failed") is True
        pdf_dlg.range_edit.setText("1, 3")
        assert pdf_dlg._ok_btn.isEnabled()
        assert pdf_dlg.selected_pages() == [0, 2]
        assert pdf_dlg.insert_index() == 2
        pdf_dlg.close()

        added = win.insert_pages_from_pdf(source_pdf, start_at=2, pages=[0, 2])
        spin(120)
        assert added == 2
        assert win.doc.page_count == 8
        assert win.page_spin.maximum() == 8
        assert win.page_total.text() == " / 8"
        assert win.thumbnails.page_count() == 8
        assert win.thumbnails.selected_pages() == [2, 3]
        texts = page_texts(win.doc)
        assert texts[2] == "Ext-1" and texts[3] == "Ext-3"
        assert win.view.fit_mode == "page"
        assert win.zoom_box.currentText() == "Fit page"

        # Insert from password-protected PDF
        added_pw = win.insert_pages_from_pdf(
            protected_pdf, start_at=win.doc.page_count, password="open-sesame"
        )
        spin(100)
        assert added_pw == 2
        assert win.doc.page_count == 10
        assert page_texts(win.doc)[-2:] == ["Secret-1", "Secret-2"]

        # Drop external PDF file onto thumbnail list gap 0
        url_mime = QMimeData()
        url_mime.setUrls([QUrl.fromLocalFile(str(drop_pdf))])
        first_rect = win.thumbnails.list.visualItemRect(win.thumbnails.list.item(0))
        drop_ev = QDropEvent(
            QPointF(first_rect.center().x(), first_rect.top() + 2),
            Qt.DropAction.CopyAction,
            url_mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        win.thumbnails.list.dropEvent(drop_ev)
        spin(120)
        assert win.doc.page_count == 12
        assert page_texts(win.doc)[:2] == ["Dropped-1", "Dropped-2"]
        print("insert pages from PDF (range, protected, external drop) OK")

        # --- 7. Delete pages (single, Delete key multi-select, guardrail) ----
        win.view.set_zoom(1.25)
        spin(60)
        assert win.zoom_box.currentText() == "125%"

        assert win.delete_pages([0, 1])  # remove Dropped-1, Dropped-2
        spin(100)
        assert win.doc.page_count == 10
        assert win.page_spin.maximum() == 10
        assert win.page_total.text() == " / 10"
        assert win.thumbnails.page_count() == 10
        assert abs(win.view.zoom - 1.25) < 1e-4
        assert win.zoom_box.currentText() == "125%"

        # Delete via Delete key on multi-selection in the thumbnail list
        win.thumbnails.select_pages([8, 9])  # Secret-1, Secret-2
        QTest.keyClick(win.thumbnails.list, Qt.Key.Key_Delete)
        spin(100)
        assert win.doc.page_count == 8
        assert "Secret-1" not in page_texts(win.doc)
        assert "Secret-2" not in page_texts(win.doc)

        # Guardrail: deleting all pages is rejected
        raised = False
        try:
            win.doc.delete_pages(list(range(win.doc.page_count)))
        except PdfError:
            raised = True
        assert raised, "doc.delete_pages must refuse deleting all pages"
        assert win.doc.page_count == 8
        print("delete pages (programmatic, keyboard, guardrail) OK")

        # --- 8. Save structural edits, verify on disk, then extract cleanly --
        expected_saved = page_texts(win.doc)
        assert win.save()
        spin(120)
        assert not win.doc.dirty
        assert not win.tab.title.startswith("*")
        assert not win.windowTitle().startswith("* ")
        assert not win.act_save.isEnabled()
        assert page_texts(main_pdf) == expected_saved

        # Extract selected pages to a brand-new PDF without dirtying source
        written = win.extract_pages([1, 2, 3], extracted_pdf)
        spin(60)
        assert written == 3
        assert extracted_pdf.is_file()
        assert page_texts(extracted_pdf) == [expected_saved[1], expected_saved[2], expected_saved[3]]
        assert not win.doc.dirty, "extracting pages must not mark the source document dirty"
        assert not win.tab.title.startswith("*")
        assert not win.act_save.isEnabled()

        # Guardrail: cannot overwrite open document while extracting
        overwrite_blocked = False
        try:
            win.doc.extract_pages([0], main_pdf)
        except PdfError:
            overwrite_blocked = True
        assert overwrite_blocked, "extract_pages must refuse overwriting open PDF"
        print("save persistence and non-destructive page extraction OK")

        # --- 9. Live rotation sync & multi-tab switching ---------------------
        before_rot = win.doc.page_rotation(1)
        win.thumbnails.rotateRequested.emit([1], 90)
        spin(100)
        assert win.doc.page_rotation(1) == (before_rot + 90) % 360
        assert win.doc.dirty
        win.undo()
        spin(100)
        assert win.doc.page_rotation(1) == before_rot
        # Clear dirty so tab close does not prompt
        win.doc.dirty = False

        assert win.open_path(second_pdf)
        spin(120)
        assert win.thumbnails.page_count() == 2
        wait_for_thumbnails(win, [0, 1])

        assert win.close_current_tab()
        spin(100)
        assert win.thumbnails.page_count() == 8

        assert win.close_current_tab()
        spin(100)
        assert win.thumbnails.page_count() == 0
        assert win.thumbnails.status.text() == "No document"
        print("rotation sync and multi-tab lifecycle OK")

        win.close()
        store.close()
        print("THUMBNAILS PANEL OK")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    main()
