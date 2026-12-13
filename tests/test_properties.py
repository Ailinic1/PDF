"""End-to-end tests for the Document Properties and metadata editor dialog."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEvent, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import (  # noqa: E402
    DocumentMetadata,
    PdfDocument,
    format_file_size,
    format_page_size,
)
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.properties import DocumentPropertiesDialog  # noqa: E402
from test_highlight_tool import spin  # noqa: E402


def make_test_pdf(
    path: Path,
    *,
    pages: list[tuple[float, float]] = ((612, 792), (612, 792)),
    metadata: dict[str, str] | None = None,
    password: str | None = None,
) -> None:
    doc = pymupdf.open()
    for index, (w, h) in enumerate(pages, start=1):
        page = doc.new_page(width=w, height=h)
        page.insert_text((72, 72), f"Page {index}", fontsize=12)
    if metadata:
        doc.set_metadata(metadata)
    if password:
        doc.save(
            str(path),
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=password,
            owner_pw="owner-secret",
        )
    else:
        doc.save(str(path))
    doc.close()


def check_formatters() -> None:
    assert format_file_size(None) == "Not saved"
    assert format_file_size(512) == "512 B"
    assert "KB" in format_file_size(2048) and "2,048 bytes" in format_file_size(2048)
    assert "MB" in format_file_size(2 * 1024 * 1024)

    assert format_page_size([]) == "—"
    letter = format_page_size([(612, 792)])
    assert "8.50 × 11.00 in" in letter and "Letter" in letter and "varies" not in letter
    a4 = format_page_size([(595, 842)])
    assert "A4" in a4 and "210 × 297 mm" in a4
    mixed = format_page_size([(612, 792), (595, 842)])
    assert "Letter" in mixed and "(varies)" in mixed
    print("formatters OK")


def check_document_metadata_model(workdir: Path) -> None:
    pdf_path = workdir / "model.pdf"
    make_test_pdf(
        pdf_path,
        pages=[(612, 792), (612, 792), (612, 792)],
        metadata={
            "title": "Original Title",
            "author": "Alice",
            "subject": "Initial Subject",
            "keywords": "alpha, beta",
            "creator": "EmberleafTestSuite",
        },
    )

    doc = PdfDocument(pdf_path)
    props = doc.properties()
    assert props.filename == "model.pdf"
    assert props.page_count == 3
    assert "Letter" in props.page_size_label
    assert props.pdf_version.startswith("PDF ")
    assert props.file_size == pdf_path.stat().st_size
    assert props.metadata == DocumentMetadata(
        title="Original Title",
        author="Alice",
        subject="Initial Subject",
        keywords="alpha, beta",
    )
    assert not doc.dirty

    # No-op update must not mark dirty.
    assert not doc.set_metadata(
        title="Original Title",
        author="Alice",
        subject="Initial Subject",
        keywords="alpha, beta",
    )
    assert not doc.dirty

    # Real update marks dirty and preserves creator.
    assert doc.set_metadata(
        title="Revised Title — Café",
        author="Bob Ångström",
        subject="Updated Subject",
        keywords="gamma, delta",
    )
    assert doc.dirty
    assert doc.doc.metadata.get("creator") == "EmberleafTestSuite"

    # Save writes cleanly back to disk.
    doc.save()
    assert not doc.dirty
    doc.close()

    reopened = PdfDocument(pdf_path)
    assert reopened.metadata() == DocumentMetadata(
        title="Revised Title — Café",
        author="Bob Ångström",
        subject="Updated Subject",
        keywords="gamma, delta",
    )
    assert reopened.doc.metadata.get("creator") == "EmberleafTestSuite"

    # Clearing a field persists cleanly.
    assert reopened.set_metadata(subject="")
    assert reopened.dirty
    reopened.save()
    reopened.close()

    reopened2 = PdfDocument(pdf_path)
    assert reopened2.metadata().subject == ""
    assert reopened2.metadata().title == "Revised Title — Café"
    reopened2.close()

    # Password-protected PDF metadata update + save.
    enc_path = workdir / "encrypted.pdf"
    make_test_pdf(enc_path, metadata={"title": "Secret Doc"}, password="pw123")
    enc_doc = PdfDocument(enc_path, password="pw123")
    assert enc_doc.set_metadata(title="Unlocked Title", author="Vault")
    assert enc_doc.dirty
    enc_doc.save()
    enc_doc.close()

    enc_check = PdfDocument(enc_path, password="pw123")
    assert enc_check.metadata().title == "Unlocked Title"
    assert enc_check.metadata().author == "Vault"
    enc_check.close()
    print("document metadata model OK")


def check_ui_dialog_and_mainwindow(workdir: Path) -> None:
    pdf_path = workdir / "library_book.pdf"
    make_test_pdf(
        pdf_path,
        pages=[(595, 842), (595, 842)],
        metadata={
            "title": "Field Guide",
            "author": "Jane Doe",
            "subject": "Botany",
            "keywords": "flora, trees",
        },
    )

    store = StateStore(workdir / "props.db")
    win = MainWindow(store)
    win.resize(1180, 820)
    win.show()
    spin(100)

    # Disabled with no document open.
    assert not win.act_properties.isEnabled()

    # Present in File menu and FILE ribbon tab.
    file_labels = [a.text() for a in win.file_menu.actions() if a.text()]
    assert "Properties..." in file_labels
    ribbon_btn = win.ribbon.button_for_action(win.act_properties)
    assert ribbon_btn is not None

    # Hover readout reports Document Properties and Ctrl+D.
    win.ribbon.set_active_tab("FILE")
    spin(40)
    QApplication.sendEvent(ribbon_btn, QEvent(QEvent.Type.Enter))
    assert win.ribbon.hover_readout.hovered_name == "Document Properties"
    assert win.ribbon.hover_readout.shortcut_label.text() == "Ctrl+D"
    QApplication.sendEvent(ribbon_btn, QEvent(QEvent.Type.Leave))

    # Open document -> action enabled.
    assert win.open_path(pdf_path)
    spin(150)
    assert win.act_properties.isEnabled()
    assert not win.act_save.isEnabled()

    # Direct dialog inspection.
    dlg = DocumentPropertiesDialog(win.doc.properties(), win)
    assert dlg.file_label.text() == "library_book.pdf"
    assert dlg.pages_label.text() == "2"
    assert "A4" in dlg.page_size_label.text()
    assert dlg.pdf_version_label.text().startswith("PDF ")
    assert str(pdf_path.stat().st_size) in dlg.file_size_label.text().replace(",", "")
    assert dlg.title_edit.text() == "Field Guide"
    assert dlg.author_edit.text() == "Jane Doe"
    assert dlg.subject_edit.text() == "Botany"
    assert dlg.keywords_edit.text() == "flora, trees"
    assert not dlg.has_changes()
    dlg.title_edit.setText("Updated Field Guide")
    assert dlg.has_changes()
    dlg.close()

    # Cancelling via show_properties leaves document clean.
    with patch.object(DocumentPropertiesDialog, "exec", return_value=QDialog.DialogCode.Rejected):
        assert not win.show_properties()
    assert not win.doc.dirty
    assert not win.act_save.isEnabled()

    # Accepting unchanged dialog leaves document clean.
    with patch.object(DocumentPropertiesDialog, "exec", return_value=QDialog.DialogCode.Accepted):
        assert not win.show_properties()
    assert not win.doc.dirty
    assert not win.act_save.isEnabled()

    # Accepting edited dialog marks document dirty and enables Save.
    def _edit_and_accept(self: DocumentPropertiesDialog) -> int:
        self.title_edit.setText("Revised Field Guide")
        self.author_edit.setText("John Smith")
        self.subject_edit.setText("Forestry")
        self.keywords_edit.setText("pine, oak, maple")
        return QDialog.DialogCode.Accepted

    with patch.object(DocumentPropertiesDialog, "exec", _edit_and_accept):
        assert win.show_properties()

    assert win.doc.dirty
    assert win.act_save.isEnabled()
    assert win.windowTitle().startswith("* library_book.pdf")
    assert win.status_right.text() == "Document properties updated"

    # Saving writes changes cleanly back to the PDF and clears dirty state.
    assert win.save()
    spin(100)
    assert not win.doc.dirty
    assert not win.act_save.isEnabled()
    assert not win.windowTitle().startswith("* ")

    # Verify persisted on disk in a fresh PyMuPDF handle.
    verify = pymupdf.open(str(pdf_path))
    meta = verify.metadata or {}
    assert meta.get("title") == "Revised Field Guide"
    assert meta.get("author") == "John Smith"
    assert meta.get("subject") == "Forestry"
    assert meta.get("keywords") == "pine, oak, maple"
    verify.close()

    win.close()
    store.close()
    print("UI dialog and MainWindow integration OK")


def main() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    _ = app
    with tempfile.TemporaryDirectory(prefix="emberleaf-props-") as tmp:
        workdir = Path(tmp)
        check_formatters()
        check_document_metadata_model(workdir)
        check_ui_dialog_and_mainwindow(workdir)
    print("PROPERTIES TESTS OK")


if __name__ == "__main__":
    main()
