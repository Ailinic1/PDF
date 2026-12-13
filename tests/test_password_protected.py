"""Password-protected PDFs: dialog authentication, retry/cancel, and encrypted saves."""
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
from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox  # noqa: E402

from emberleaf.commands import AddFreeText, AnnotRef  # noqa: E402
from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import PdfDocument, PdfPasswordRequired  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.widgets import PasswordDialog  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def make_encrypted_pdf(
    path: Path,
    *,
    user_pw: str,
    owner_pw: str = "owner-secret",
    encryption: int = pymupdf.PDF_ENCRYPT_AES_256,
    text: str = "Confidential contract text",
) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text, fontsize=12)
    doc.save(
        str(path),
        encryption=encryption,
        user_pw=user_pw,
        owner_pw=owner_pw,
    )
    doc.close()


def find_active_password_dialog() -> PasswordDialog | None:
    for widget in QApplication.topLevelWidgets():
        if isinstance(widget, PasswordDialog) and widget.isVisible():
            return widget
    return None


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-password-"))
    try:
        # --- 1. PdfDocument authentication API ------------------------------
        enc_path = workdir / "contract.pdf"
        make_encrypted_pdf(enc_path, user_pw="open-sesame", owner_pw="master-key")

        try:
            PdfDocument(enc_path)
            raise AssertionError("Expected PdfPasswordRequired when no password is given")
        except PdfPasswordRequired as exc:
            assert not exc.wrong_password

        try:
            PdfDocument(enc_path, password="wrong")
            raise AssertionError("Expected PdfPasswordRequired for wrong password")
        except PdfPasswordRequired as exc:
            assert exc.wrong_password

        # User password succeeds
        doc = PdfDocument(enc_path, password="open-sesame")
        assert doc.is_password_protected
        assert doc.page_count == 1
        text = doc.doc[0].get_text()
        assert "Confidential" in text, f"Unexpected text: {text!r}, perms={doc.doc.permissions}"
        doc.close()
        assert doc._password is None

        # Owner password succeeds
        doc_owner = PdfDocument(enc_path, password="master-key")
        assert doc_owner.is_password_protected
        assert doc_owner.page_count == 1
        doc_owner.close()
        print("PdfDocument auth (missing, wrong, user, owner): OK")

        # --- 2. Incremental save keeps encryption intact --------------------
        doc = PdfDocument(enc_path, password="open-sesame")
        doc.add_freetext(0, pymupdf.Rect(72, 110, 260, 140), "Signed", 12.0, (0.8, 0.1, 0.1))
        xrefs_kept = doc.save()
        assert xrefs_kept, "Expected incremental save on encrypted PDF"
        doc.close()

        raw = pymupdf.open(str(enc_path))
        assert raw.needs_pass, "Incremental save must keep encryption intact"
        assert not raw.authenticate("wrong")
        assert raw.authenticate("open-sesame")
        annots = [a.info.get("content") for a in raw[0].annots()]
        assert "Signed" in annots, f"Expected annotation after incremental save, got {annots}"
        raw.close()
        print("Incremental save preserves encryption and annotations: OK")

        # --- 3. Save As / full rewrite keeps encryption & re-authenticates --
        copy_path = workdir / "contract-copy.pdf"
        doc = PdfDocument(enc_path, password="open-sesame")
        xrefs_kept = doc.save(copy_path)
        assert not xrefs_kept, "Save As should rewrite"
        # Document must remain usable (re-authenticated) after rewrite
        assert doc.is_password_protected
        text = doc.doc[0].get_text()
        assert "Confidential" in text, f"Unexpected text: {text!r}, perms={doc.doc.permissions}"
        pix = doc.render(0, 1.0)
        assert pix[1] > 0 and pix[2] > 0
        doc.close()

        raw_copy = pymupdf.open(str(copy_path))
        assert raw_copy.needs_pass, "Save As rewrite must keep encryption intact"
        assert not raw_copy.authenticate("wrong")
        assert raw_copy.authenticate("open-sesame")
        assert any(a.info.get("content") == "Signed" for a in raw_copy[0].annots())
        raw_copy.close()
        print("Save As rewrite preserves encryption and stays authenticated: OK")

        # --- 4. AES-128 and RC4-128 also work -------------------------------
        for name, alg in (
            ("aes128.pdf", pymupdf.PDF_ENCRYPT_AES_128),
            ("rc4.pdf", pymupdf.PDF_ENCRYPT_RC4_128),
        ):
            p = workdir / name
            make_encrypted_pdf(p, user_pw="pw123", encryption=alg)
            d = PdfDocument(p, password="pw123")
            d.add_freetext(0, pymupdf.Rect(72, 110, 220, 140), "Check", 11.0, (0.0, 0.0, 0.0))
            assert d.save() is True
            d.close()
            check = pymupdf.open(str(p))
            assert check.needs_pass and check.authenticate("pw123")
            assert len(list(check[0].annots())) == 1
            check.close()
        print("AES-128 and RC4-128 incremental saves: OK")

        # --- 5. GUI PasswordDialog: cancel, wrong retry, and unlock ---------
        app = QApplication(sys.argv[:1])
        store = StateStore(workdir / "state.db")
        win = MainWindow(store)
        win.resize(1000, 720)
        win.show()
        spin(100)

        gui_pdf = workdir / "statement.pdf"
        make_encrypted_pdf(gui_pdf, user_pw="s3cr3t!", text="Monthly statement")

        # 5a. Cancel cleanly -> no tab opened, no error message box
        seen_msgbox = []
        orig_critical = QMessageBox.critical
        QMessageBox.critical = lambda *a, **kw: seen_msgbox.append((a, kw))  # type: ignore[assignment]
        try:
            def cancel_dialog() -> None:
                dlg = find_active_password_dialog()
                assert dlg is not None, "Expected PasswordDialog to be visible"
                assert dlg.password_edit.echoMode() == QLineEdit.EchoMode.Password
                # Toggle show password works
                dlg.show_password_box.setChecked(True)
                assert dlg.password_edit.echoMode() == QLineEdit.EchoMode.Normal
                dlg.show_password_box.setChecked(False)
                assert dlg.password_edit.echoMode() == QLineEdit.EchoMode.Password
                dlg.cancel_button.click()

            QTimer.singleShot(50, cancel_dialog)
            assert win.open_path(gui_pdf) is False
            assert win.tabs.count() == 0
            assert not seen_msgbox, f"Unexpected error dialog on cancel: {seen_msgbox}"
            print("Cancel password dialog cleanly: OK")

            # 5b. Retry after cancel: wrong password -> inline error -> right password -> opens
            attempts = {"wrong_checked": False}

            def drive_retry_then_unlock() -> None:
                dlg = find_active_password_dialog()
                assert dlg is not None, "Expected PasswordDialog on retry"
                # Submit wrong password
                dlg.password_edit.setText("bad-guess")
                dlg.unlock_button.click()
                # Dialog must remain open with inline error
                assert dlg.isVisible(), "Dialog should stay open after wrong password"
                assert dlg.error_label.isVisible()
                assert "Incorrect password" in dlg.error_label.text()
                assert dlg.password_edit.property("failed") is True
                attempts["wrong_checked"] = True
                # Typing clears the error state
                dlg.password_edit.setText("s3cr3t!")
                assert not dlg.error_label.isVisible()
                assert not dlg.password_edit.property("failed")
                # Submit right password
                dlg.unlock_button.click()

            QTimer.singleShot(50, drive_retry_then_unlock)
            assert win.open_path(gui_pdf) is True
            assert attempts["wrong_checked"]
            assert win.tabs.count() == 1
            assert win.doc is not None and win.doc.is_password_protected
            assert not seen_msgbox, f"Unexpected error dialog on unlock: {seen_msgbox}"
            print("Wrong password retry inline then unlock: OK")

            # 5c. Opening the already-open encrypted PDF focuses tab without prompting
            assert win.open_path(gui_pdf) is True
            assert win.tabs.count() == 1

            # 5d. Annotate and save through MainWindow -> incremental save keeps encryption
            ref = AnnotRef(0)
            win.undo_stack.push(
                AddFreeText(
                    doc=win.doc,
                    ref=ref,
                    rect=pymupdf.Rect(72, 120, 260, 150),
                    text="Approved",
                    fontsize=12.0,
                    color=(0.1, 0.5, 0.1),
                )
            )
            spin(100)
            assert win.save() is True
            assert "incremental" in win.status_right.text()
            win.close()
            spin(50)
        finally:
            QMessageBox.critical = orig_critical  # type: ignore[assignment]

        # Verify saved file is still encrypted and contains the annotation
        verify_doc = pymupdf.open(str(gui_pdf))
        assert verify_doc.needs_pass
        assert not verify_doc.authenticate("bad-guess")
        assert verify_doc.authenticate("s3cr3t!")
        assert any(a.info.get("content") == "Approved" for a in verify_doc[0].annots())
        verify_doc.close()
        print("MainWindow annotate + incremental save preserves encryption: OK")

        print("PASSWORD PROTECTED OK")
        return 0
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
