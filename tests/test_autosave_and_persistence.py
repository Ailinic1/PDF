"""Regression tests for robust annotation persistence across saves and autosave.

Covers:
1. Repeated in-place saves of highlights, strikethroughs, underlines, squigglies, and
   FreeText annotations without losing earlier annotations (the MuPDF multi-incremental
   overwrite bug).
2. Tricky PDF structures: object streams, indirect /Annots, multi-revision PDFs,
   repaired xref tables, dangling /Annots refs, null /Annots, rotated pages,
   non-zero CropBox, password-protected PDFs, owner-only restricted PDFs, symlinks,
   and file mode preservation.
3. Atomic save verification: a failed verification never corrupts or overwrites the
   original file on disk and cleans up temporary scratch files.
4. MainWindow autosave: default-on debounced autosave, undo/redo and selection
   preservation across autosaves, flush-on-close, inline editor deferral (no hidden
   annotations written), background tab autosave, max-wait flush under continuous
   edits, persistent toggle, graceful failure on unwritable targets, and permanent
   redaction purge.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

import emberleaf.document as doc_mod  # noqa: E402
from emberleaf.commands import AddHighlight, AddStrikethrough, AnnotRef  # noqa: E402
from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import HIDDEN_FLAG, PdfDocument, PdfError  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.theme import to_pdf_rgb  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def send_mouse(view, kind, point: QPoint, buttons) -> None:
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


def click(view, point: QPoint) -> None:
    send_mouse(view, QMouseEvent.Type.MouseButtonPress, point, Qt.MouseButton.LeftButton)
    send_mouse(view, QMouseEvent.Type.MouseButtonRelease, point, Qt.MouseButton.NoButton)


def double_click(view, point: QPoint) -> None:
    click(view, point)
    send_mouse(view, QMouseEvent.Type.MouseButtonDblClick, point, Qt.MouseButton.LeftButton)
    send_mouse(view, QMouseEvent.Type.MouseButtonRelease, point, Qt.MouseButton.NoButton)


def page_to_view(win: MainWindow, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def make_text_pdf(path: Path, pages: int = 2) -> Path:
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page(width=595, height=842)
        for line in range(6):
            page.insert_text(
                (72, 100 + line * 36),
                f"Page {index + 1} line {line + 1}: Alpha beta gamma delta epsilon.",
                fontsize=12,
                fontname="helv",
            )
    doc.save(str(path))
    doc.close()
    return path


def read_disk_annots(path: Path, password: str | None = None) -> dict[int, list[tuple[str, tuple]]]:
    raw = pymupdf.open(str(path))
    try:
        if raw.needs_pass and password:
            assert raw.authenticate(password)
        result: dict[int, list[tuple[str, tuple]]] = {}
        for pno in range(raw.page_count):
            items = []
            for annot in raw[pno].annots() or ():
                stroke = tuple((annot.colors or {}).get("stroke") or ())
                items.append((annot.type[1], stroke))
            if items:
                result[pno] = items
        return result
    finally:
        raw.close()


def rgb_close(actual: tuple, hex_color: str, tol: float = 0.02) -> bool:
    expected = to_pdf_rgb(hex_color)
    return len(actual) >= 3 and max(abs(a - b) for a, b in zip(actual[:3], expected)) <= tol


def test_repeated_saves_preserve_all_annotations(workdir: Path) -> None:
    """Multiple sequential saves in one session must never drop earlier markups."""
    pdf = make_text_pdf(workdir / "multi_save.pdf", pages=2)
    doc = PdfDocument(pdf)
    try:
        expected_kinds_p0: list[str] = []
        xrefs: list[tuple[int, int]] = []

        # 1. Highlight -> save
        x1 = doc.add_highlight(0, [pymupdf.Rect(72, 88, 260, 104)], to_pdf_rgb("#ffd54f"))
        expected_kinds_p0.append("Highlight")
        xrefs.append((0, x1))
        assert doc.save() is True

        # 2. Strikethrough -> save (previously wiped x1!)
        x2 = doc.add_strikethrough(0, [pymupdf.Rect(72, 124, 260, 140)], to_pdf_rgb("#d32f2f"))
        expected_kinds_p0.append("StrikeOut")
        xrefs.append((0, x2))
        assert doc.save() is True

        # 3. Underline -> save
        x3 = doc.add_underline(0, [pymupdf.Rect(72, 160, 260, 176)], to_pdf_rgb("#2e7d32"))
        expected_kinds_p0.append("Underline")
        xrefs.append((0, x3))
        assert doc.save() is True

        # 4. Squiggly -> save
        x4 = doc.add_squiggly(0, [pymupdf.Rect(72, 196, 260, 212)], to_pdf_rgb("#ef6c00"))
        expected_kinds_p0.append("Squiggly")
        xrefs.append((0, x4))
        assert doc.save() is True

        # 5. FreeText + second page highlight & strikethrough -> save
        x5 = doc.add_freetext(0, pymupdf.Rect(72, 260, 300, 290), "Kept note", 12.0, (0.1, 0.1, 0.1))
        expected_kinds_p0.append("FreeText")
        xrefs.append((0, x5))
        x6 = doc.add_highlight(1, [pymupdf.Rect(72, 88, 260, 104)], to_pdf_rgb("#4fc3f7"))
        x7 = doc.add_strikethrough(1, [pymupdf.Rect(72, 124, 260, 140)], to_pdf_rgb("#1565c0"))
        xrefs.extend([(1, x6), (1, x7)])
        assert doc.save() is True

        # 6. Recolor earlier highlight using its original xref -> save
        assert doc.update_markup(0, x1, color=to_pdf_rgb("#aed581"))
        assert doc.save() is True

        # Verify all xrefs survived in-memory too
        for pno, xref in xrefs:
            found = [a.xref for a in doc.annotations(pno)]
            assert xref in found, f"xref {xref} missing on page {pno}: {found}"
    finally:
        doc.close()

    # Reopen independently from disk and check every single annotation
    disk = read_disk_annots(pdf)
    assert [k for k, _ in disk[0]] == expected_kinds_p0, disk[0]
    assert rgb_close(disk[0][0][1], "#aed581"), disk[0][0]
    assert rgb_close(disk[0][1][1], "#d32f2f"), disk[0][1]
    assert [k for k, _ in disk[1]] == ["Highlight", "StrikeOut"], disk[1]

    # Verify Poppler reads the saved file cleanly without errors
    if shutil.which("pdftoppm"):
        res = subprocess.run(
            ["pdftoppm", "-png", "-r", "72", "-f", "1", "-l", "1", str(pdf), str(workdir / "pop_multi")],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        assert "Error" not in res.stderr, res.stderr
    print("repeated saves preserve all highlights/strikethroughs/markups/text OK")


def test_tricky_pdf_structures_and_permissions(workdir: Path) -> None:
    """Annotations survive multiple saves across diverse and quirky PDF structures."""

    def make_objstms(p: Path) -> None:
        d = pymupdf.open()
        pg = d.new_page()
        pg.insert_text((72, 100), "Object stream PDF text")
        d.save(str(p), garbage=4, deflate=True, use_objstms=True)
        d.close()

    def make_indirect_annots_objstm(p: Path) -> None:
        d = pymupdf.open()
        pg = d.new_page()
        pg.insert_text((72, 100), "Indirect annots inside objstm")
        arr = d.get_new_xref()
        d.update_object(arr, "[]")
        d.xref_set_key(pg.xref, "Annots", f"{arr} 0 R")
        d.save(str(p), garbage=4, deflate=True, use_objstms=True)
        d.close()

    def make_multi_rev(p: Path) -> None:
        make_text_pdf(p, pages=1)
        for idx in range(2):
            d = pymupdf.open(str(p))
            pg = d[0]
            a = pg.add_highlight_annot(quads=[pymupdf.Rect(72, 88 + idx * 36, 200, 102 + idx * 36).quad])
            a.set_colors(stroke=(1.0, 0.85, 0.3))
            a.update()
            d.save(str(p), incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
            d.close()

    def make_repaired(p: Path) -> None:
        make_text_pdf(p, pages=1)
        data = p.read_bytes().replace(b"startxref\n", b"startxref\n999999")
        p.write_bytes(data)

    def make_dangling(p: Path) -> None:
        d = pymupdf.open()
        pg = d.new_page()
        pg.insert_text((72, 100), "Previously damaged dangling annots")
        d.xref_set_key(pg.xref, "Annots", "[999 0 R]")
        d.save(str(p))
        d.close()

    def make_null_annots(p: Path) -> None:
        d = pymupdf.open()
        pg = d.new_page()
        pg.insert_text((72, 100), "Null annots entry")
        d.xref_set_key(pg.xref, "Annots", "null")
        d.save(str(p))
        d.close()

    def make_rotated(rot: int):
        def _fn(p: Path) -> None:
            d = pymupdf.open()
            pg = d.new_page()
            pg.insert_text((100, 150), f"Rotated {rot} degrees text")
            pg.set_rotation(rot)
            d.save(str(p))
            d.close()
        return _fn

    def make_cropbox(p: Path) -> None:
        d = pymupdf.open()
        pg = d.new_page(width=612, height=792)
        pg.insert_text((150, 200), "Non-zero cropbox text")
        pg.set_cropbox(pymupdf.Rect(80, 100, 520, 680))
        d.save(str(p))
        d.close()

    def make_owner_only(p: Path) -> None:
        d = pymupdf.open()
        pg = d.new_page()
        pg.insert_text((72, 100), "Owner password restricted PDF")
        d.save(
            str(p),
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw="owner-only",
            user_pw="",
            permissions=pymupdf.PDF_PERM_PRINT,
        )
        d.close()

    def make_user_pw(p: Path) -> None:
        d = pymupdf.open()
        pg = d.new_page()
        pg.insert_text((72, 100), "User password protected PDF")
        d.save(
            str(p),
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw="owner-secret",
            user_pw="open-me",
        )
        d.close()

    cases = [
        ("objstms", make_objstms, None, 0),
        ("indirect_objstm", make_indirect_annots_objstm, None, 0),
        ("multi_rev", make_multi_rev, None, 2),
        ("repaired", make_repaired, None, 0),
        ("dangling", make_dangling, None, 0),
        ("null_annots", make_null_annots, None, 0),
        ("rot90", make_rotated(90), None, 0),
        ("rot180", make_rotated(180), None, 0),
        ("rot270", make_rotated(270), None, 0),
        ("cropbox", make_cropbox, None, 0),
        ("owner_only", make_owner_only, None, 0),
        ("user_pw", make_user_pw, "open-me", 0),
    ]

    for name, make_fn, pw, initial_count in cases:
        pdf = workdir / f"tricky_{name}.pdf"
        make_fn(pdf)
        os.chmod(pdf, 0o640)
        doc = PdfDocument(pdf, password=pw)
        try:
            words = doc.words(0)
            assert words, f"{name}: expected words"
            r1 = pymupdf.Rect(words[0][:4])
            r2 = pymupdf.Rect(words[-1][:4])
            # Save 1: highlight
            doc.add_highlight(0, [r1], to_pdf_rgb("#ffd54f"))
            doc.save()
            # Save 2: strikethrough
            doc.add_strikethrough(0, [r2], to_pdf_rgb("#d32f2f"))
            doc.save()
            # Save 3: second highlight
            doc.add_highlight(0, [r2], to_pdf_rgb("#4fc3f7"))
            doc.save()
        finally:
            doc.close()

        # File permissions preserved across atomic replace
        mode = stat.S_IMODE(pdf.stat().st_mode)
        assert mode == 0o640, f"{name}: expected mode 0640, got {oct(mode)}"

        # No leftover scratch files
        leftovers = list(workdir.glob(f".{pdf.name}.*"))
        assert not leftovers, f"{name}: leftover scratch files: {leftovers}"

        # All initial + 3 new annotations survived on disk
        disk = read_disk_annots(pdf, password=pw)
        kinds = [k for k, _ in disk.get(0, [])]
        assert len(kinds) == initial_count + 3, f"{name}: expected {initial_count + 3}, got {kinds}"
        assert kinds.count("Highlight") >= 2, f"{name}: highlights lost: {kinds}"
        assert kinds.count("StrikeOut") == 1, f"{name}: strikethrough lost: {kinds}"

    # Symlink target test
    real_pdf = make_text_pdf(workdir / "real_target.pdf", pages=1)
    link_pdf = workdir / "link_target.pdf"
    link_pdf.symlink_to(real_pdf)
    doc = PdfDocument(link_pdf)
    try:
        doc.add_highlight(0, [pymupdf.Rect(72, 88, 220, 104)], to_pdf_rgb("#ffd54f"))
        doc.save()
        doc.add_strikethrough(0, [pymupdf.Rect(72, 124, 220, 140)], to_pdf_rgb("#d32f2f"))
        doc.save()
    finally:
        doc.close()
    assert link_pdf.is_symlink(), "symlink itself must stay intact"
    disk = read_disk_annots(real_pdf)
    assert [k for k, _ in disk[0]] == ["Highlight", "StrikeOut"], disk
    print("tricky PDF structures, encryption, permissions, and symlinks OK")


def test_verification_failure_protects_original_file(workdir: Path) -> None:
    """If save verification fails, the original file on disk stays untouched."""
    pdf = make_text_pdf(workdir / "protected_orig.pdf", pages=1)
    original_bytes = pdf.read_bytes()
    doc = PdfDocument(pdf)
    doc.add_highlight(0, [pymupdf.Rect(72, 88, 220, 104)], to_pdf_rgb("#ffd54f"))

    orig_verify = PdfDocument._write_and_verify
    PdfDocument._write_and_verify = lambda self, *a, **kw: (False, False)
    try:
        try:
            doc.save()
            raise AssertionError("Expected PdfError when verification fails")
        except PdfError as exc:
            assert "verification" in str(exc).lower()
    finally:
        PdfDocument._write_and_verify = orig_verify

    assert pdf.read_bytes() == original_bytes, "original PDF must not be modified on verify failure"
    assert not list(workdir.glob(f".{pdf.name}.*")), "scratch file must be cleaned up"
    assert doc.dirty, "document must stay dirty after failed save"
    assert not doc.closed, "document must remain usable after failed save"
    # Real save now succeeds
    assert doc.save() is True
    doc.close()
    assert [k for k, _ in read_disk_annots(pdf)[0]] == ["Highlight"]
    print("verification failure protection and cleanup OK")


def test_mainwindow_autosave_lifecycle(workdir: Path) -> None:
    """End-to-end autosave: debounce, undo/redo, selection, close flush, editor guard, bg tab, toggle, failure."""
    pdf1 = make_text_pdf(workdir / "auto1.pdf", pages=1)
    pdf2 = make_text_pdf(workdir / "auto2.pdf", pages=1)
    store = StateStore(workdir / "autosave.db")
    win = MainWindow(store)
    win.autosave_delay_ms = 120
    win.autosave_max_wait_ms = 400
    win.resize(1000, 760)
    win.show()

    try:
        assert win.autosave_enabled is True
        assert win.act_autosave.isChecked() is True
        assert win.open_path(pdf1)
        win.view.set_zoom(1.0)
        spin(200)

        # 1. Highlight autosaves automatically and preserves undo + selection
        ref_hl = AnnotRef(0)
        win.undo_stack.push(
            AddHighlight(
                doc=win.doc,
                ref=ref_hl,
                rects=[pymupdf.Rect(72, 88, 240, 104)],
                color=to_pdf_rgb("#ffd54f"),
            )
        )
        win.view.select_xref(0, ref_hl.xref)
        assert win.doc.dirty
        spin(250)
        assert not win.doc.dirty, "highlight should have autosaved"
        assert win.status_right.text() == "Autosaved", win.status_right.text()
        assert win.undo_stack.can_undo, "autosave must preserve undo history"
        assert win.view.selected_annot is not None and win.view.selected_annot.xref == ref_hl.xref
        assert [k for k, _ in read_disk_annots(pdf1)[0]] == ["Highlight"]

        # 2. Strikethrough autosaves and preserves earlier highlight on disk
        ref_st = AnnotRef(0)
        win.undo_stack.push(
            AddStrikethrough(
                doc=win.doc,
                ref=ref_st,
                rects=[pymupdf.Rect(72, 124, 240, 140)],
                color=to_pdf_rgb("#d32f2f"),
            )
        )
        spin(250)
        assert not win.doc.dirty
        assert [k for k, _ in read_disk_annots(pdf1)[0]] == ["Highlight", "StrikeOut"]

        # 3. Undo + Redo also autosave cleanly
        win.undo()
        spin(250)
        assert not win.doc.dirty
        assert [k for k, _ in read_disk_annots(pdf1)[0]] == ["Highlight"]
        win.redo()
        spin(250)
        assert not win.doc.dirty
        assert [k for k, _ in read_disk_annots(pdf1)[0]] == ["Highlight", "StrikeOut"]

        # 4. Inline editor open: autosave must defer and never save a hidden annotation
        note_xref = win.doc.add_freetext(
            0, pymupdf.Rect(72, 260, 260, 290), "Visible box", 12.0, (0.1, 0.1, 0.1)
        )
        assert win.save()
        spin(60)
        box = win.doc.find_text_annot(0, note_xref)
        assert box is not None
        win.act_select.setChecked(True)
        spin(40)
        win.view.edit_annot(box)
        spin(40)
        assert win.view.text_editor_active
        win.view.editor.set_text("Typing live text")
        spin(250)  # longer than autosave_delay_ms!
        assert win.view.text_editor_active, "autosave must not close an active inline editor"
        raw = pymupdf.open(str(pdf1))
        try:
            page = raw[0]
            ft = [a for a in page.annots() if a.type[1] == "FreeText"]
            assert len(ft) == 1 and not (ft[0].flags & HIDDEN_FLAG), "must never save HIDDEN_FLAG"
            assert ft[0].info.get("content") == "Visible box"
        finally:
            raw.close()
        win.view.commit_text()
        spin(250)
        assert not win.doc.dirty
        raw = pymupdf.open(str(pdf1))
        try:
            page = raw[0]
            ft = [a for a in page.annots() if a.type[1] == "FreeText"]
            assert len(ft) == 1 and not (ft[0].flags & HIDDEN_FLAG)
            assert ft[0].info.get("content") == "Typing live text"
        finally:
            raw.close()

        # 5. Background tab autosave without disturbing active tab
        assert win.open_path(pdf2)
        spin(150)
        win.tabs.setCurrentIndex(0)  # pdf1
        spin(60)
        win.undo_stack.push(
            AddHighlight(
                doc=win.doc,
                ref=AnnotRef(0),
                rects=[pymupdf.Rect(72, 160, 240, 176)],
                color=to_pdf_rgb("#4fc3f7"),
            )
        )
        win.tabs.setCurrentIndex(1)  # switch immediately to pdf2
        win.status_right.setText("Viewing pdf2")
        spin(250)
        assert not win.tabs.tab_at(0).doc.dirty, "background tab should autosave"
        assert win.status_right.text() == "Viewing pdf2", "background autosave must not clobber active status"
        assert len(read_disk_annots(pdf1)[0]) == 4

        # 6. Immediate tab close before debounce flushes autosave without prompting
        win.autosave_delay_ms = 5000  # long delay so close triggers the flush
        win.tabs.setCurrentIndex(1)  # pdf2
        win.undo_stack.push(
            AddStrikethrough(
                doc=win.doc,
                ref=AnnotRef(0),
                rects=[pymupdf.Rect(72, 88, 240, 104)],
                color=to_pdf_rgb("#d32f2f"),
            )
        )
        assert win.doc.dirty
        prompts: list[str] = []
        orig_q = QMessageBox.question
        QMessageBox.question = staticmethod(lambda *a, **kw: (prompts.append(str(a)), QMessageBox.StandardButton.Cancel)[1])
        try:
            assert win.close_current_tab() is True
        finally:
            QMessageBox.question = orig_q
        assert not prompts, f"autosave flush on close should not prompt: {prompts}"
        assert [k for k, _ in read_disk_annots(pdf2)[0]] == ["StrikeOut"]

        # 7. Disabling autosave persists and stops automatic writes
        win.autosave_delay_ms = 100
        win.set_autosave_enabled(False)
        assert store.get_setting("autosave") == "0"
        assert not win.act_autosave.isChecked()
        win.undo_stack.push(
            AddHighlight(
                doc=win.doc,
                ref=AnnotRef(0),
                rects=[pymupdf.Rect(72, 196, 240, 212)],
                color=to_pdf_rgb("#ffd54f"),
            )
        )
        spin(250)
        assert win.doc.dirty, "must remain dirty when autosave is disabled"
        # Re-enabling autosave flushes dirty tabs
        win.set_autosave_enabled(True)
        assert store.get_setting("autosave") == "1"
        spin(250)
        assert not win.doc.dirty, "re-enabling autosave should flush dirty tab"
        assert len(read_disk_annots(pdf1)[0]) == 5

        # 8. Autosave failure on unwritable target: no modal dialog, stays dirty
        ro_dir = workdir / "readonly_dir"
        ro_dir.mkdir()
        ro_pdf = make_text_pdf(ro_dir / "ro.pdf", pages=1)
        assert win.open_path(ro_pdf)
        spin(120)
        os.chmod(ro_pdf, 0o444)
        os.chmod(ro_dir, 0o555)
        crit_calls: list[str] = []
        orig_crit = QMessageBox.critical
        QMessageBox.critical = staticmethod(lambda *a, **kw: crit_calls.append(str(a)))
        try:
            win.undo_stack.push(
                AddHighlight(
                    doc=win.doc,
                    ref=AnnotRef(0),
                    rects=[pymupdf.Rect(72, 88, 220, 104)],
                    color=to_pdf_rgb("#ffd54f"),
                )
            )
            spin(250)
            assert not crit_calls, f"autosave failure must not open modal dialog: {crit_calls}"
            assert win.doc.dirty, "failed autosave must leave document dirty"
            assert "Autosave failed" in win.status_right.text(), win.status_right.text()
        finally:
            QMessageBox.critical = orig_crit
            os.chmod(ro_dir, 0o755)
            os.chmod(ro_pdf, 0o644)
            win.doc.dirty = False

        # 9. Continuous edits max-wait bound still flushes regularly
        burst_pdf = make_text_pdf(workdir / "burst_auto.pdf", pages=1)
        assert win.open_path(burst_pdf)
        spin(100)
        win.autosave_delay_ms = 200
        win.autosave_max_wait_ms = 320
        for step in range(4):
            win.undo_stack.push(
                AddHighlight(
                    doc=win.doc,
                    ref=AnnotRef(0),
                    rects=[pymupdf.Rect(72, 88 + step * 36, 220, 104 + step * 36)],
                    color=to_pdf_rgb("#ffd54f"),
                )
            )
            spin(110)
        # By ~440ms > max_wait (320ms), at least one autosave must have already flushed
        assert len(read_disk_annots(burst_pdf).get(0, [])) >= 1, "max-wait should flush continuous edits"
        spin(250)
        assert not win.doc.dirty
        assert len(read_disk_annots(burst_pdf)[0]) == 4

        # 10. Permanent redaction autosave still purges underlying text
        win.autosave_delay_ms = 120
        red_pdf = make_text_pdf(workdir / "redact_auto.pdf", pages=1)
        assert win.open_path(red_pdf)
        spin(120)
        win.doc.add_redaction(0, pymupdf.Rect(65, 80, 520, 115))
        assert win.apply_redactions(confirm=False)
        spin(250)
        assert not win.doc.dirty, "applied redaction should autosave"
        check = pymupdf.open(str(red_pdf))
        try:
            assert "Page 1 line 1" not in check[0].get_text()
            assert "Page 1 line 2" in check[0].get_text()
        finally:
            check.close()
    finally:
        for tab in win.tabs.tabs():
            tab.view.cancel_text()
            if tab.doc is not None:
                tab.doc.dirty = False
        win.close()
        store.close()
        spin(50)
    print("MainWindow autosave lifecycle OK")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-autosave-"))
    _app = QApplication(sys.argv[:1])
    try:
        test_repeated_saves_preserve_all_annotations(workdir)
        test_tricky_pdf_structures_and_permissions(workdir)
        test_verification_failure_protects_original_file(workdir)
        test_mainwindow_autosave_lifecycle(workdir)
        print("AUTOSAVE AND PERSISTENCE OK")
        return 0
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
