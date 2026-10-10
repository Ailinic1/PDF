"""Editing the words that are already in the PDF.

Driven through the tool, not the model: arm the edit-text tool, click a paragraph, type,
commit - then check the page really says something different, that its neighbours were
left alone glyph for glyph, that undo puts the page back exactly, and that an independent
reader sees the change after a save. A justified paragraph and a document with an
embedded font are both exercised, because those are where re-typesetting goes wrong.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402

LOREM = (
    "Emberleaf edits the words a PDF already contains, not just the notes written over "
    "them. A paragraph is taken apart, re-typeset in the document's own face and put "
    "back on the very baselines it came from, so the page does not shift underneath the "
    "reader. Lines above the first change are never redrawn at all."
)


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def click(view, point: QPoint) -> None:
    for kind, buttons in (
        (QMouseEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
        (QMouseEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
    ):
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


def page_to_view(win, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def page_hash(doc, pno: int, clip=None) -> str:
    """A fingerprint of how a page (or part of one) renders."""
    with doc.lock:
        pix = doc.doc[pno].get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=clip, alpha=False)
    return hashlib.sha256(pix.samples).hexdigest()


def make_documents(workdir: Path) -> tuple[Path, Path]:
    """A left-aligned document, and a justified one in an embedded TrueType face."""
    plain = workdir / "plain.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 90), "A document to edit", fontsize=20, fontname="helv")
    page.insert_textbox(pymupdf.Rect(72, 120, 523, 260), LOREM, fontsize=11, fontname="helv")
    page.insert_textbox(
        pymupdf.Rect(72, 300, 523, 440),
        "A second paragraph that must not be touched when the first one is edited. "
        "It is here purely so the test can prove that nothing else moved.",
        fontsize=11,
        fontname="helv",
    )
    doc.save(plain)
    doc.close()

    fancy = workdir / "justified.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    # A real font file, embedded and subset by MuPDF, set justified.
    font_file = "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"
    if Path(font_file).is_file():
        page.insert_font(fontname="DJV", fontfile=font_file)
        page.insert_textbox(
            pymupdf.Rect(72, 120, 523, 320), LOREM, fontsize=11, fontname="DJV", align=3
        )
    else:  # pragma: no cover - font packages differ between distributions
        page.insert_textbox(
            pymupdf.Rect(72, 120, 523, 320), LOREM, fontsize=11, fontname="tiro", align=3
        )
    doc.save(fancy)
    doc.close()
    return plain, fancy


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-pagetext-"))
    plain, fancy = make_documents(workdir)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1200, 900)
    win.show()
    assert win.open_path(plain)
    win.view.set_zoom(1.0)
    spin(500)

    doc = win.doc
    blocks = doc.text_blocks(0)
    print(f"{len(blocks)} editable paragraphs found")
    assert len(blocks) == 3, [b.text[:20] for b in blocks]
    body, other = blocks[1], blocks[2]
    print("target paragraph:", repr(body.text[:60]), f"({len(body.lines)} lines)")

    # Fingerprint the paragraph that must not move.
    untouched_clip = pymupdf.Rect(other.rect) + (-4, -4, 4, 4)
    untouched_before = page_hash(doc, 0, untouched_clip)
    whole_before = page_hash(doc, 0)

    # --- 1. the tool opens the paragraph under the pointer ------------------
    win.act_edit_text.setChecked(True)
    spin(80)
    assert win.view.tool is Tool.PAGE_TEXT

    inside = page_to_view(win, 0, body.rect.x0 + 40, body.lines[1].baseline - 3)
    click(win.view, inside)
    spin(250)
    editor = win.view.editor
    assert editor is not None, "clicking a paragraph did not open an editor"
    assert editor.text() == body.text, "the editor should hold the paragraph's own text"
    assert win.view._patch is not None, "the original text must be covered while editing"
    print("editor opened over the paragraph, pre-filled with its text")

    # The editor stands on the paragraph's own baseline and line pitch.
    assert abs(editor.page_rect.top() - body.rect.y0) < 0.01
    assert abs(editor._line_height - body.pitch) < 0.01, (editor._line_height, body.pitch)
    print(f"editor grid: pitch {editor._line_height:.2f}pt, first baseline "
          f"{body.lines[0].baseline:.2f}pt - both taken from the page")

    # --- 1b. thinking better of it leaves the document alone ---------------
    editor.set_text("Something typed and then abandoned.")
    win.view.cancel_text()
    spin(250)
    assert win.view.editor is None and win.view._patch is None
    assert not doc.dirty, "cancelling an edit must not touch the document"
    assert page_hash(doc, 0) == whole_before, "cancelling changed the page"
    print("Escape leaves the page exactly as it was")

    click(win.view, inside)
    spin(250)
    editor = win.view.editor
    assert editor is not None

    # --- 2. rewrite it ------------------------------------------------------
    replacement = body.text.replace(
        "Emberleaf edits the words a PDF already contains",
        "Emberleaf rewrites the words a PDF already carries",
    )
    assert replacement != body.text
    editor.set_text(replacement)
    editor.commit()
    spin(400)

    assert win.view.editor is None, "committing should close the editor"
    assert win.view._patch is None, "the cover must go once the real text is back"
    after_blocks = doc.text_blocks(0)
    edited = after_blocks[1]
    print("paragraph now reads:", repr(edited.text[:70]))
    assert "rewrites the words a PDF already carries" in edited.text
    assert "Emberleaf edits the words" not in doc.doc[0].get_text()
    assert doc.dirty, "editing page text must mark the document unsaved"

    # --- 3. the rest of the page is untouched, to the pixel -----------------
    assert page_hash(doc, 0, untouched_clip) == untouched_before, (
        "editing one paragraph re-rendered another"
    )
    print("the neighbouring paragraph is pixel-identical")

    # The first line was the one that changed, so the paragraph kept its line count
    # and its baselines.
    assert len(edited.lines) == len(body.lines), (len(edited.lines), len(body.lines))
    for before_line, after_line in zip(body.lines, edited.lines):
        assert abs(before_line.baseline - after_line.baseline) < 0.01
    print("all", len(edited.lines), "baselines unchanged")

    # --- 4. undo is exact ---------------------------------------------------
    assert win.undo_stack.can_undo
    win.undo_stack.undo()
    spin(250)
    assert page_hash(doc, 0) == whole_before, "undo did not restore the page exactly"
    assert doc.text_blocks(0)[1].text == body.text
    print("undo restored the page byte for byte")

    win.undo_stack.redo()
    spin(250)
    assert "rewrites the words a PDF already carries" in doc.text_blocks(0)[1].text
    print("redo put the edit back")

    # --- 5. it survives a save ---------------------------------------------
    assert win._write(plain)
    spin(200)
    reader = pymupdf.open(plain)
    text = reader[0].get_text()
    assert "rewrites the words a PDF already carries" in text
    assert "must not be touched" in text, "the other paragraph was lost in the save"
    reader.close()
    print("an independent reader sees the edit")

    # --- 6. a justified paragraph in the document's own embedded font -------
    assert win.open_path(fancy)
    win.view.set_zoom(1.0)
    spin(500)
    fancy_doc = win.doc
    block = fancy_doc.text_blocks(0)[0]
    font = fancy_doc.edit_font(block, block.text)
    print(f"justified={block.justified}, font={font}, embedded={font.embedded}")
    assert block.justified, "the second document should be detected as justified"

    win.act_edit_text.setChecked(True)
    click(win.view, page_to_view(win, 0, block.rect.x0 + 40, block.lines[0].baseline - 3))
    spin(250)
    assert win.view.editor is not None
    win.view.editor.set_text(
        block.text.replace("Emberleaf edits", "Emberleaf carefully edits")
    )
    win.view.editor.commit()
    spin(400)
    rewritten = fancy_doc.text_blocks(0)[0]
    assert "carefully edits" in rewritten.text, rewritten.text[:80]
    # Justification is preserved: every line but the last still ends at one margin.
    edges = [line.right for line in rewritten.lines[:-1]]
    print("right edges of the justified lines after the edit:", [round(e, 1) for e in edges])
    assert max(edges) - min(edges) < 1.0, "a justified paragraph came back ragged"
    assert rewritten.alignment == "justify"
    if font.embedded:
        assert rewritten.fontname.split("+")[-1] == block.fontname.split("+")[-1], (
            "the replacement should be set in the document's own font"
        )
        print("replacement kept the document's embedded font:", rewritten.fontname)

    for tab in win.tabs.tabs():
        tab.doc.dirty = False
    win.close()
    store.close()
    shutil.rmtree(workdir, ignore_errors=True)
    print("PAGE TEXT EDITING OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
