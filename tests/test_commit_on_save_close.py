"""Active inline text edits must commit before Save, Save As, Close Tab, or window close.

Covers all three inline editors:
1. A new FreeText box (Text tool).
2. An existing FreeText box (Select tool double-click, which hides the baked-in
   annotation while the editor is open).
3. A page-text paragraph editor (Edit text tool).

For each editor and each lifecycle trigger (Save, Save As, Close Tab, window close),
the test asserts that:
- Save is enabled while the editor holds uncommitted changes (and disabled when clean).
- Typed changes are committed and saved to disk rather than dropped.
- No FreeText annotation is saved with the PDF Hidden flag set or dropped.
"""
from __future__ import annotations

import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import HIDDEN_FLAG  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402

ORIGINAL_PARAGRAPH = (
    "Emberleaf commits active inline edits before saving or closing a document. "
    "This paragraph exists so the test can rewrite its words in place."
)
EXISTING_BOX_TEXT = "Existing saved note"


def spin(ms: int = 80) -> None:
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
    send_mouse(
        view, QMouseEvent.Type.MouseButtonDblClick, point, Qt.MouseButton.LeftButton
    )
    send_mouse(view, QMouseEvent.Type.MouseButtonRelease, point, Qt.MouseButton.NoButton)


def page_to_view(win: MainWindow, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def make_pdf(path: Path, existing_text: str = EXISTING_BOX_TEXT) -> Path:
    """Create a clean PDF containing one paragraph and one saved FreeText annotation."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 80), "Commit On Save/Close Test", fontsize=18, fontname="helv")
    page.insert_textbox(
        pymupdf.Rect(72, 120, 523, 240),
        ORIGINAL_PARAGRAPH,
        fontsize=12,
        fontname="helv",
    )
    annot = page.add_freetext_annot(
        pymupdf.Rect(72, 320, 280, 350),
        existing_text,
        fontsize=12,
        fontname="helv",
        text_color=(0.1, 0.1, 0.1),
    )
    annot.update()
    doc.save(path)
    doc.close()
    return path


def read_pdf_state(path: Path) -> tuple[str, list[tuple[str, bool]]]:
    """Return ``(page_text, [(annot_content, is_hidden), ...])`` from disk."""
    doc = pymupdf.open(path)
    try:
        page = doc[0]
        text = page.get_text("text")
        annots = []
        for annot in page.annots() or []:
            if annot.type[1] == "FreeText":
                annots.append((annot.info.get("content", ""), bool(annot.flags & HIDDEN_FLAG)))
        return text, annots
    finally:
        doc.close()


@contextmanager
def patch_save_dialog(target: Path):
    original = QFileDialog.getSaveFileName
    QFileDialog.getSaveFileName = staticmethod(lambda *_a, **_kw: (str(target), "PDF (*.pdf)"))
    try:
        yield
    finally:
        QFileDialog.getSaveFileName = original


@contextmanager
def patch_question(button: QMessageBox.StandardButton):
    calls: list[str] = []
    original = QMessageBox.question

    def fake(_parent, _title, text, *_args, **_kwargs):
        calls.append(text)
        return button

    QMessageBox.question = staticmethod(fake)
    try:
        yield calls
    finally:
        QMessageBox.question = original


def open_window(workdir: Path, pdf_path: Path, db_name: str) -> MainWindow:
    store = StateStore(workdir / db_name)
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(pdf_path)
    win.view.set_zoom(1.0)
    spin(200)
    return win


def open_editor(win: MainWindow, mode: str, typed_text: str) -> None:
    """Open the requested inline editor via the GUI and type ``typed_text`` into it."""
    if mode == "new_box":
        win.act_text.setChecked(True)
        spin(40)
        click(win.view, page_to_view(win, 0, 80, 440))
        spin(80)
        assert win.view.text_editor_active and not win.view.editing_page_text
        assert not win.act_save.isEnabled(), "empty new box should not enable Save"
        win.view.editor.set_text(typed_text)
        spin(40)
    elif mode == "existing_box":
        win.act_select.setChecked(True)
        spin(40)
        box = win.doc.text_annots(0)[0]
        centre = page_to_view(
            win, 0, (box.rect.x0 + box.rect.x1) / 2, (box.rect.y0 + box.rect.y1) / 2
        )
        double_click(win.view, centre)
        spin(80)
        assert win.view.text_editor_active and not win.view.editing_page_text
        assert not win.act_save.isEnabled(), "unchanged existing box should not enable Save"
        if typed_text != EXISTING_BOX_TEXT:
            win.view.editor.set_text(typed_text)
            spin(40)
    elif mode == "page_text":
        win.act_edit_text.setChecked(True)
        spin(40)
        click(win.view, page_to_view(win, 0, 120, 132))
        spin(80)
        assert win.view.text_editor_active and win.view.editing_page_text
        assert not win.act_save.isEnabled(), "unchanged page text should not enable Save"
        win.view.editor.set_text(typed_text)
        spin(40)
    else:
        raise ValueError(mode)


def assert_saved_result(path: Path, mode: str, expected_text: str) -> None:
    page_text, annots = read_pdf_state(path)
    assert all(not hidden for _content, hidden in annots), (
        f"{mode}: annotation saved hidden: {annots}"
    )
    contents = [content for content, _hidden in annots]
    if mode == "new_box":
        assert EXISTING_BOX_TEXT in contents, f"existing box dropped: {contents}"
        assert expected_text in contents, f"new box not saved: {contents}"
    elif mode == "existing_box":
        assert contents == [expected_text], f"existing box not updated: {contents}"
    elif mode == "page_text":
        assert contents == [EXISTING_BOX_TEXT], f"existing box dropped: {contents}"
        assert expected_text in " ".join(page_text.split()), (
            f"page text edit not saved: {page_text!r}"
        )


def test_save_action_state_and_save(workdir: Path) -> None:
    cases = [
        ("new_box", "Typed in new box before Save"),
        ("existing_box", "Updated existing box before Save"),
        ("page_text", "Rewritten paragraph committed directly on Save."),
    ]
    for idx, (mode, typed) in enumerate(cases):
        pdf = make_pdf(workdir / f"save_{mode}.pdf")
        win = open_window(workdir, pdf, f"save_{idx}.db")
        try:
            open_editor(win, mode, typed)
            assert win.act_save.isEnabled(), f"{mode}: Save must be enabled with uncommitted edit"

            # Reverting back to clean text disables Save again.
            if mode == "new_box":
                win.view.editor.set_text("   ")
            elif mode == "existing_box":
                win.view.editor.set_text(EXISTING_BOX_TEXT)
            else:
                win.view.editor.set_text(ORIGINAL_PARAGRAPH)
            spin(40)
            assert not win.act_save.isEnabled(), f"{mode}: Save must disable when reverted"

            # Re-apply edit and trigger Save via the action.
            win.view.editor.set_text(typed)
            spin(40)
            assert win.act_save.isEnabled(), f"{mode}: Save must re-enable after edit"

            win.act_save.trigger()
            spin(120)
            assert not win.view.text_editor_active, f"{mode}: editor should close on Save"
            assert not win.doc.dirty, f"{mode}: document should be clean after Save"
            assert not win.act_save.isEnabled(), f"{mode}: Save should disable after Save"
            assert_saved_result(pdf, mode, typed)
        finally:
            win.close()
            spin(50)
    print("Save action state + Save while editing OK (all 3 editors)")


def test_save_as(workdir: Path) -> None:
    cases = [
        ("new_box", "Typed in new box before Save As"),
        ("existing_box", "Updated existing box before Save As"),
        ("existing_box", EXISTING_BOX_TEXT),  # unchanged: must still un-hide before saving
        ("page_text", "Rewritten paragraph committed directly on Save As."),
    ]
    for idx, (mode, typed) in enumerate(cases):
        src = make_pdf(workdir / f"save_as_src_{idx}.pdf")
        dst = workdir / f"save_as_dst_{idx}.pdf"
        win = open_window(workdir, src, f"save_as_{idx}.db")
        try:
            open_editor(win, mode, typed)
            with patch_save_dialog(dst):
                win.act_save_as.trigger()
            spin(120)
            assert not win.view.text_editor_active, f"{mode}: editor should close on Save As"
            assert dst.is_file(), f"{mode}: Save As did not write {dst}"
            assert_saved_result(dst, mode, typed)
        finally:
            win.close()
            spin(50)
    print("Save As while editing OK (all 3 editors + unchanged hidden-box check)")


def test_close_tab(workdir: Path) -> None:
    cases = [
        ("new_box", "Typed in new box before Close Tab"),
        ("existing_box", "Updated existing box before Close Tab"),
        ("page_text", "Rewritten paragraph committed before Close Tab."),
    ]
    for idx, (mode, typed) in enumerate(cases):
        # 1. Close Tab -> Cancel keeps the tab open and keeps the committed edit.
        pdf_cancel = make_pdf(workdir / f"close_tab_cancel_{idx}.pdf")
        win = open_window(workdir, pdf_cancel, f"close_tab_cancel_{idx}.db")
        try:
            open_editor(win, mode, typed)
            with patch_question(QMessageBox.StandardButton.Cancel) as prompts:
                win.act_close_tab.trigger()
            spin(100)
            assert len(prompts) == 1, f"{mode}: Close Tab must prompt when editor had changes"
            assert win.tabs.count() == 1, f"{mode}: Cancel must keep the tab open"
            assert not win.view.text_editor_active
            assert win.doc.dirty
            assert win.act_save.isEnabled()
            # Saving now must write the kept edit and no hidden annotation.
            assert win.save()
            spin(80)
            assert_saved_result(pdf_cancel, mode, typed)
        finally:
            win.close()
            spin(50)

        # 2. Close Tab -> Save writes the edit and closes the tab.
        pdf_save = make_pdf(workdir / f"close_tab_save_{idx}.pdf")
        win = open_window(workdir, pdf_save, f"close_tab_save_{idx}.db")
        try:
            open_editor(win, mode, typed)
            with patch_question(QMessageBox.StandardButton.Save) as prompts:
                win.act_close_tab.trigger()
            spin(100)
            assert len(prompts) == 1, f"{mode}: Close Tab must prompt before saving"
            assert win.tabs.count() == 0, f"{mode}: Save must close the tab"
            assert_saved_result(pdf_save, mode, typed)
        finally:
            win.close()
            spin(50)
    print("Close Tab while editing OK (Save + Cancel, all 3 editors)")


def test_window_close(workdir: Path) -> None:
    cases = [
        ("new_box", "Typed in new box before window close"),
        ("existing_box", "Updated existing box before window close"),
        ("page_text", "Rewritten paragraph committed before window close."),
    ]
    for idx, (mode, typed) in enumerate(cases):
        # 1. Window close -> Cancel keeps window open with edit committed.
        pdf_cancel = make_pdf(workdir / f"win_close_cancel_{idx}.pdf")
        win = open_window(workdir, pdf_cancel, f"win_close_cancel_{idx}.db")
        try:
            open_editor(win, mode, typed)
            with patch_question(QMessageBox.StandardButton.Cancel) as prompts:
                closed = win.close()
            spin(100)
            assert not closed, f"{mode}: Cancel must abort window close"
            assert len(prompts) == 1, f"{mode}: window close must prompt when editor had changes"
            assert not win.view.text_editor_active
            assert win.doc.dirty
            assert win.save()
            spin(80)
            assert_saved_result(pdf_cancel, mode, typed)
        finally:
            win.close()
            spin(50)

        # 2. Window close -> Save writes the edit and closes the window.
        pdf_save = make_pdf(workdir / f"win_close_save_{idx}.pdf")
        win = open_window(workdir, pdf_save, f"win_close_save_{idx}.db")
        open_editor(win, mode, typed)
        with patch_question(QMessageBox.StandardButton.Save) as prompts:
            closed = win.close()
        spin(100)
        assert closed, f"{mode}: Save must allow window close"
        assert len(prompts) == 1, f"{mode}: window close must prompt before saving"
        assert_saved_result(pdf_save, mode, typed)

    # 3. Window close with an active editor in a background tab.
    bg_pdf = make_pdf(workdir / "win_close_bg.pdf")
    fg_pdf = make_pdf(workdir / "win_close_fg.pdf")
    win = open_window(workdir, bg_pdf, "win_close_bg.db")
    open_editor(win, "existing_box", "Background tab box edit")
    assert win.open_path(fg_pdf)
    spin(150)
    assert win.tabs.currentIndex() == 1
    assert win.tabs.tab_at(0).view.text_editor_active
    with patch_question(QMessageBox.StandardButton.Save) as prompts:
        closed = win.close()
    spin(100)
    assert closed, "background tab editor should commit and save on window close"
    assert len(prompts) == 1, prompts
    assert_saved_result(bg_pdf, "existing_box", "Background tab box edit")
    print("Window close while editing OK (Save + Cancel + background tab, all 3 editors)")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-commit-"))
    _app = QApplication(sys.argv[:1])
    test_save_action_state_and_save(workdir)
    test_save_as(workdir)
    test_close_tab(workdir)
    test_window_close(workdir)
    print("COMMIT ON SAVE/CLOSE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
