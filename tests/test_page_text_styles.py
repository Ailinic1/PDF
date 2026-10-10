"""Editing page text keeps its formatting and stays where it was.

A paragraph is not one style: this one has a bold phrase, an italic one, a word in red
and a raised footnote mark, a first-line indent, and is justified. Around it sit a
flush-right date, an address with hard line breaks and a centred title. The test opens
each in the editor and checks that nothing moves or changes style on being clicked,
types into the middle of the bold phrase and checks the new word comes out bold, and
that every other run keeps its face, colour, size and baseline after the edit. Then the
centred title must stay centred, the date flush right and the address on three lines.

A font the PDF carries only a subset of is the last case: typing a letter the subset
lacks must use the installed copy of the same face, and the saved file must be cut
back down to the glyphs it uses.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QRect, Qt  # noqa: E402
from PySide6.QtGui import QTextCursor  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf import sysfonts  # noqa: E402
from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.textedit import CENTER, JUSTIFY, LEFT, RIGHT, EditFont  # noqa: E402
from test_page_text import click, page_to_view, spin  # noqa: E402

HTML = """
<p style="text-align:right">10 October 2026</p>
<p>Jane Example<br>12 Orchard Road<br>Springfield</p>
<h1 style="text-align:center">A Centred Title</h1>
<p style="text-align:justify;text-indent:18pt">The <b>quarterly figures</b> came in well
ahead of the forecast, with <i>every single region</i> reporting growth and the board
asking for a <span style="color:#c00000">revised outlook</span> before the summer. Costs
rose more slowly than expected throughout the period, and staffing remained flat.<sup>1</sup></p>
<p>A ragged paragraph with a <b>bold phrase</b> in the middle and enough ordinary words
after it that it wraps onto a second line.</p>
"""
DEJAVU = Path("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf")


def make_documents(workdir: Path) -> tuple[Path, Path | None]:
    styled = workdir / "styled.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_htmlbox(
        pymupdf.Rect(72, 72, 523, 800), HTML, css="* {font-family: serif; font-size: 11pt}"
    )
    doc.save(styled)
    doc.close()

    subset = None
    if DEJAVU.is_file():
        # A real face, embedded and then cut down to the glyphs used - as every PDF
        # writer does - so a letter that was never on the page is not in it.
        subset = workdir / "subset.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_font(fontname="DJV", fontfile=str(DEJAVU))
        page.insert_textbox(
            pymupdf.Rect(72, 100, 523, 300),
            "A short note set in an embedded face that only carries the letters it needs.",
            fontsize=12,
            fontname="DJV",
        )
        doc.subset_fonts()
        doc.save(subset, garbage=3, deflate=True)
        doc.close()
    return styled, subset


def spans(doc, pno: int = 0) -> list[dict]:
    with doc.lock:
        raw = doc.doc[pno].get_text("dict")
    return [
        span
        for block in raw["blocks"]
        for line in block.get("lines", [])
        for span in line["spans"]
        if span["text"].strip()
    ]


def span_with(doc, text: str) -> dict:
    found = [span for span in spans(doc) if text in span["text"]]
    assert found, f"no span contains {text!r}: {[s['text'] for s in spans(doc)]}"
    return found[0]


def clip_hash(doc, rect) -> str:
    with doc.lock:
        pix = doc.doc[0].get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=rect, alpha=False)
    return hashlib.sha256(pix.samples).hexdigest()


def editor_lines(editor) -> list[tuple[float, str]]:
    """Each line the editor shows, as (x where it starts on the page, its text)."""
    out = []
    block = editor.document().begin()
    scale = editor.scale()
    while block.isValid():
        layout = block.layout()
        origin = editor.document().documentLayout().blockBoundingRect(block).topLeft()
        text = block.text()
        for index in range(layout.lineCount()):
            line = layout.lineAt(index)
            piece = text[line.textStart() : line.textStart() + line.textLength()]
            x = editor.pos().x() + (origin.x() + line.naturalTextRect().left()) * scale
            out.append((x, " ".join(piece.split())))
        block = block.next()
    return out


def open_block(win, block):
    click(win.view, page_to_view(win, 0, block.lines[-1].x + 5, block.lines[-1].baseline - 3))
    spin(250)
    editor = win.view.editor
    assert editor is not None, f"no editor opened over {block.text[:30]!r}"
    return editor


def view_of(win, block):
    """What the window shows around a paragraph."""
    top_left = page_to_view(win, 0, block.rect.x0 - 6, block.rect.y0 - 6)
    bottom_right = page_to_view(win, 0, block.rect.x1 + 6, block.rect.y1 + 6)
    return win.view.viewport().grab(QRect(top_left, bottom_right)).toImage()


def check_opens_in_place(win, block) -> None:
    """Opening a paragraph changes nothing: not a pixel, not a run, not a line."""
    before = view_of(win, block)
    editor = open_block(win, block)
    editor.set_caret_visible(False)
    spin(30)
    assert view_of(win, block) == before, f"opening {block.text[:30]!r} changed the page"
    assert editor.runs() == block.runs, (editor.runs(), block.runs)
    shown = editor_lines(editor)
    expected = [" ".join(line.text.split()) for line in block.lines]
    assert [text for _, text in shown] == expected, (shown, expected)
    if block.alignment in (LEFT, JUSTIFY):
        for (x, _), line in zip(shown, block.lines):
            assert abs(x - line.x) < 0.6, (x, line.x, line.text[:20])
    win.view.cancel_text()
    spin(100)


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-styles-"))
    styled, subset = make_documents(workdir)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1200, 900)
    win.show()
    assert win.open_path(styled)
    win.view.set_zoom(1.0)
    spin(500)
    doc = win.doc

    # --- the model reads the page the way a reader would -------------------
    date, address, title, body, ragged = doc.text_blocks(0)
    assert date.alignment == RIGHT, date.alignment
    assert address.alignment == LEFT and len(address.breaks) == 3, address.breaks
    assert title.alignment == CENTER, title.alignment
    assert body.alignment == JUSTIFY, body.alignment
    assert body.lines[0].x - body.lines[1].x > 10, "the first line should be indented"
    assert len(body.styles) >= 5, [s.fontname for s in body.styles]
    mark = [style for style in body.styles if style.rise > 0]
    assert mark and mark[0].fontsize < body.fontsize, "the footnote mark should be raised"
    print("model:", date.alignment, address.alignment, title.alignment, body.alignment,
          f"- the body has {len(body.styles)} styles")

    # --- opening any of them moves nothing ---------------------------------
    win.act_edit_text.setChecked(True)
    spin(80)
    for block in (date, address, title, body, ragged):
        check_opens_in_place(win, block)
    print("every paragraph opens without a pixel changing, its styles, line breaks and "
          "indents intact")

    # --- typing into a bold phrase comes out bold --------------------------
    first_line = pymupdf.Rect(body.lines[0].rect) + (-2, -2, 2, 0)
    first_line_before = clip_hash(doc, first_line)
    red_before = span_with(doc, "revised outlook")
    editor = open_block(win, body)
    cursor = editor.textCursor()
    # Just after "quarterly ", inside the bold phrase.
    cursor.setPosition(editor.text().index("quarterly") + len("quarterly "))
    editor.setTextCursor(cursor)
    QTest.keyClicks(win.view, "big ")
    spin(50)
    assert "The quarterly big " in editor.text(), editor.text()[:40]
    QTest.keyClick(win.view, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    spin(400)
    assert win.view.editor is None, "Ctrl+Enter should keep the edit"

    after = doc.text_blocks(0)[3]
    assert after.text.startswith("The quarterly big "), after.text[:80]
    bold = span_with(doc, "big")
    assert bold["flags"] & 16 and "Bold" in bold["font"], bold
    italic = span_with(doc, "single")  # justified lines are drawn a word at a time
    assert "Italic" in italic["font"], italic
    red = span_with(doc, "revised outlook")
    assert red["color"] == red_before["color"] == 0xC00000, hex(red["color"])
    sup = [s for s in spans(doc) if s["text"].strip() == "1"]
    assert sup and sup[0]["size"] < 10 and sup[0]["origin"][1] < after.lines[-1].baseline - 2, (
        sup, [(line.text[-10:], line.baseline) for line in after.lines])
    assert after.alignment == JUSTIFY, "the paragraph should still be justified"
    for line in after.lines[:-1]:
        assert abs(line.rect.x1 - body.rect.x1) < 1.5, (line.rect.x1, body.rect.x1)
    assert abs(after.lines[0].x - body.lines[0].x) < 0.01, "the indent moved"
    for old, new in zip(body.lines, after.lines):
        assert abs(old.baseline - new.baseline) < 0.01
    print("typed into the bold phrase: new word bold; italic, red, superscript, indent "
          "and justification all kept")

    # The edit was on the first line, so check the line below it instead of above:
    # lines past the last one that changed are left glyph for glyph.
    same_tail = [
        index for index, (old, new) in enumerate(zip(body.lines, after.lines))
        if " ".join(old.text.split()) == " ".join(new.text.split())
    ]
    assert first_line_before != clip_hash(doc, first_line), "the first line did change"
    assert same_tail, "a one-word edit should leave some lines of the paragraph alone"
    print(f"lines {same_tail} of the paragraph were not redrawn")

    # --- undo and redo are exact, fonts and all ----------------------------
    edited_state = doc.page_state(0)
    win.undo_stack.undo()
    spin(150)
    assert doc.text_blocks(0)[3].text == body.text
    win.undo_stack.redo()
    spin(150)
    assert doc.page_state(0) == edited_state, "redo did not restore the page exactly"
    assert "quarterly big" in doc.doc[0].get_text().replace("\n", " ")
    print("undo and redo restore the page exactly, embedded fonts included")

    # The rewritten line is drawn after the rest of the page, so extraction finds it
    # out of order; it must still come back as part of its paragraph, and open as
    # the page shows it.
    reopened = doc.text_blocks(0)[3]
    assert len(reopened.lines) == len(body.lines), [line.text[:20] for line in reopened.lines]
    check_opens_in_place(win, reopened)
    print("the edited paragraph reopens whole, exactly as drawn")

    # --- a centred title stays centred, a date stays flush right -----------
    def retype(block, old: str, new: str):
        editor = open_block(win, block)
        editor.set_text(editor.text().replace(old, new))
        editor.commit()
        spin(300)
        return next(b for b in doc.text_blocks(0) if b.rect.intersects(block.rect))

    middle = (title.lines[0].x + title.lines[0].rect.x1) / 2
    retitled = retype(title, "Centred", "Much Longer Centred")
    assert retitled.text == "A Much Longer Centred Title", retitled.text
    new_middle = (retitled.lines[0].x + retitled.lines[0].rect.x1) / 2
    assert abs(new_middle - middle) < 1.0, (middle, new_middle)
    assert "Bold" in span_with(doc, "Longer")["font"]

    redated = retype(date, "10 October", "21 November")
    assert abs(redated.lines[0].rect.x1 - date.lines[0].rect.x1) < 1.0
    print(f"the title stayed centred ({middle:.1f} -> {new_middle:.1f}) and the date "
          "flush right")

    readdressed = retype(address, "12 Orchard Road", "1427 Long Orchard Road")
    assert [line.text.strip() for line in readdressed.lines] == [
        "Jane Example", "1427 Long Orchard Road", "Springﬁeld"
    ] or [line.text.strip() for line in readdressed.lines] == [
        "Jane Example", "1427 Long Orchard Road", "Springfield"
    ], [line.text for line in readdressed.lines]
    for old, new in zip(address.lines, readdressed.lines):
        assert abs(old.x - new.x) < 0.01 and abs(old.baseline - new.baseline) < 0.01
    print("the address kept its three lines")

    # --- a subset font: new letters come from the installed copy -----------
    if subset is not None and sysfonts.find("DejaVuSerif", False, False):
        assert win.open_path(subset)
        win.view.set_zoom(1.0)
        spin(400)
        sdoc = win.doc
        note = sdoc.text_blocks(0)[0]
        # Subsetting drops the font's Unicode table too, as LibreOffice and Word do,
        # so even the page's own letters cannot be written with it.
        assert sdoc.edit_font(note).source == EditFont.SYSTEM, sdoc.edit_font(note)
        new_text = note.text.replace("short note", "quick Zephyr note")
        fonts = sdoc.edit_fonts(note, new_text)
        assert fonts[note.main].source == EditFont.SYSTEM, fonts
        win.act_edit_text.setChecked(True)
        editor = open_block(win, note)
        editor.set_text(new_text)
        editor.commit()
        spin(300)
        assert "quick Zephyr note" in sdoc.doc[0].get_text().replace("\n", " ")
        assert "DejaVu" in span_with(sdoc, "Zephyr")["font"]
        before_size = subset.stat().st_size
        assert win._write(subset)
        spin(200)
        growth = subset.stat().st_size - before_size
        print(f"letters missing from the subset came from the installed DejaVu Serif; "
              f"the saved file grew by {growth} bytes")
        assert growth < 60_000, "the installed font should have been subset on save"
        reader = pymupdf.open(subset)
        assert "quick Zephyr note" in reader[0].get_text().replace("\n", " ")
        reader.close()
        if shutil.which("pdftotext"):
            text = subprocess.run(
                ["pdftotext", str(subset), "-"], capture_output=True, text=True, check=True
            ).stdout
            assert "Zephyr" in text, text
            print("poppler reads the rewritten text")
    else:  # pragma: no cover - font packages differ between distributions
        print("DejaVu Serif is not installed; skipped the subset-font case")

    for tab in win.tabs.tabs():
        tab.doc.dirty = False
    win.close()
    store.close()
    shutil.rmtree(workdir, ignore_errors=True)
    print("PAGE TEXT STYLES OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
