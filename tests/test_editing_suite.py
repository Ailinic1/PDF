"""End to end: the editing suite driven through the window, the way a person uses it.

Real mouse events on the canvas for every drawing tool, the pages panel, page
organisation with undo, rotated pages, signatures, redaction, saving, and a second
PDF implementation (poppler) reading the result back.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QKeyEvent, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.dialogs import SignatureDialog  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402

FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    print(f"  [{'ok  ' if condition else 'FAIL'}] {message}")
    if not condition:
        FAILURES.append(message)


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def send(view, kind, point: QPoint, buttons) -> None:
    event = QMouseEvent(
        kind,
        QPointF(point),
        view.viewport().mapToGlobal(QPointF(point)),
        Qt.MouseButton.LeftButton,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(view.viewport(), event)


def drag(view, start: QPoint, end: QPoint, steps: int = 6) -> None:
    send(view, QMouseEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton)
    for step in range(1, steps + 1):
        mid = QPoint(
            start.x() + (end.x() - start.x()) * step // steps,
            start.y() + (end.y() - start.y()) * step // steps,
        )
        send(view, QMouseEvent.Type.MouseMove, mid, Qt.MouseButton.LeftButton)
    send(view, QMouseEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton)


def click(view, point: QPoint) -> None:
    send(view, QMouseEvent.Type.MouseButtonPress, point, Qt.MouseButton.LeftButton)
    send(view, QMouseEvent.Type.MouseButtonRelease, point, Qt.MouseButton.NoButton)


def key(view, code) -> None:
    for kind in (QKeyEvent.Type.KeyPress, QKeyEvent.Type.KeyRelease):
        QApplication.sendEvent(view.viewport(), QKeyEvent(kind, code, Qt.KeyboardModifier.NoModifier))


def at(win, pno: int, x: float, y: float) -> QPoint:
    """The viewport point over page coordinates (x, y), in the page's own unrotated space."""
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def kinds(win, pno: int = 0) -> list[str]:
    return [a.kind for a in win.doc.annotations(pno)]


def red_pixels(pix: pymupdf.Pixmap, rect: pymupdf.IRect) -> int:
    count = 0
    for x in range(max(0, rect.x0), min(pix.width, rect.x1)):
        for y in range(max(0, rect.y0), min(pix.height, rect.y1)):
            r, g, b = pix.pixel(x, y)[:3]
            if r > 170 and g < 90 and b < 90:
                count += 1
    return count


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-suite-"))
    doc_path = workdir / "suite.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

    app = QApplication(sys.argv[:1])
    win = MainWindow(StateStore(workdir / "state.db"))
    win.resize(1100, 900)
    win.show()
    suite = win.suite

    print("menus and tools")
    titles = [menu.title().replace("&", "") for menu in suite.menus.values()]
    check(titles == ["File", "Edit", "View", "Pages", "Annotate", "Document", "Help"], f"menu bar: {titles}")
    check(not suite.act_rotate_right.isEnabled(), "page commands are off with nothing open")
    check(win.open_path(doc_path), "open the sample")
    spin(300)
    check(suite.act_rotate_right.isEnabled() and suite.act_rect.isEnabled(), "and on once a document is open")
    win.view.fit_width()
    spin(200)
    for action, tool in suite.tool_actions.items():
        if action in (suite.act_image, suite.act_signature):
            continue
        action.trigger()
        spin(10)
        if win.view.tool is not tool:
            check(False, f"{action.text()} picks up {tool}")
            break
    else:
        check(True, "every drawing tool can be picked up from its button")
    win.clear_tool()

    print("drawing on the page")
    suite.draw_color_button.set_color("#d32f2f")
    suite.width_spin.setValue(3.0)
    suite.act_rect.trigger()
    drag(win.view, at(win, 0, 100, 720), at(win, 0, 220, 790))
    spin(100)
    check(kinds(win) == ["Square"], f"rectangle drawn ({kinds(win)})")
    square = win.doc.annotations(0)[0]
    check(abs(square.rect.x0 - 100) < 2.5 and abs(square.rect.y1 - 790) < 2.5, f"where it was dragged ({square.rect})")
    check(win.view.tool is Tool.SELECT and win.view.selected_any is not None, "the new shape is selected, ready to move")

    suite.act_ellipse.trigger()
    drag(win.view, at(win, 0, 260, 720), at(win, 0, 360, 790))
    suite.act_line.trigger()
    drag(win.view, at(win, 0, 380, 720), at(win, 0, 480, 760))
    suite.act_arrow.trigger()
    drag(win.view, at(win, 0, 380, 780), at(win, 0, 480, 800))
    suite.act_pen.trigger()
    drag(win.view, at(win, 0, 80, 60), at(win, 0, 200, 75), steps=12)
    spin(100)
    check(kinds(win) == ["Square", "Circle", "Line", "Line", "Ink"], f"ellipse, line, arrow, pen ({kinds(win)})")
    check(win.view.tool is Tool.INK, "the pen stays picked up for the next stroke")
    arrow = win.doc.annotations(0)[3]
    with win.doc.lock:
        page = win.doc.doc[0]
        ends = page.load_annot(arrow.xref).line_ends
    check(ends[1] == pymupdf.PDF_ANNOT_LE_CLOSED_ARROW, "the arrow has a head")

    original = QInputDialog.getMultiLineText
    QInputDialog.getMultiLineText = staticmethod(lambda *a, **k: ("Check this figure", True))
    try:
        suite.act_note.trigger()
        click(win.view, at(win, 0, 540, 110))
        spin(50)
    finally:
        QInputDialog.getMultiLineText = original
    note = [a for a in win.doc.annotations(0) if a.kind == "Text"]
    check(len(note) == 1 and note[0].content == "Check this figure", "sticky note with its text")

    suite.choose_stamp(1)  # "Approved"
    click(win.view, at(win, 0, 450, 60))
    spin(50)
    check("Stamp" in kinds(win), "a stamp placed with one click")

    print("text markup")
    words = win.doc.words(0)
    first, last = words[14], words[20]

    def mid(word):
        return at(win, 0, (word[0] + word[2]) / 2, (word[1] + word[3]) / 2)

    suite.act_underline.trigger()
    drag(win.view, mid(first), mid(last))
    suite.act_squiggly.trigger()
    drag(win.view, mid(words[40]), mid(words[44]))
    spin(80)
    check("Underline" in kinds(win) and "Squiggly" in kinds(win), "underline and squiggly snap to words")

    print("select, move, resize, restyle, delete")
    win.clear_tool()
    square = next(a for a in win.doc.annotations(0) if a.kind == "Square")
    start = square.rect
    centre = at(win, 0, (start.x0 + start.x1) / 2, start.y0 + 1.5)  # on the border
    drag(win.view, centre, centre + QPoint(40, -30))
    spin(80)
    moved = win.doc.find_annot(0, square.xref).rect
    dx, dy = moved.x0 - start.x0, moved.y0 - start.y0
    check(dx > 5 and dy < -5, f"dragged the rectangle (moved by {dx:.1f}, {dy:.1f} pt)")
    check(abs(moved.width - start.width) < 0.6, "moving keeps its size")
    win.undo()
    spin(30)
    back = win.doc.find_annot(0, square.xref).rect
    check(abs(back.x0 - start.x0) < 0.6, "undo puts it back")
    win.redo()
    suite.edit_annotation(0, square.xref, {"color": (0.1, 0.3, 0.9), "opacity": 0.5, "content": "box"})
    restyled = win.doc.find_annot(0, square.xref)
    check(restyled.color[2] > 0.8 and abs(restyled.opacity - 0.5) < 0.01, "recoloured and made see-through")
    line = next(a for a in win.doc.annotations(0) if a.kind == "Line")
    win.view.select_xref(0, line.xref)
    key(win.view, Qt.Key.Key_Delete)
    spin(50)
    check(win.doc.find_annot(0, line.xref) is None, "Delete removes the selected line")
    win.undo()
    check(win.doc.find_annot(0, line.xref) is not None, "and undo brings it back")

    print("pictures and signatures")
    dialog = SignatureDialog(str(workdir))
    dialog.pad.add_stroke([(30, 120), (60, 60), (90, 130), (130, 50), (170, 120), (260, 90)])
    png = dialog.png()
    check(png[:4] == b"\x89PNG", "a drawn signature becomes a PNG")
    suite.use_signature(png)
    check(win.view.tool is Tool.IMAGE, "the sign tool is picked up")
    before = kinds(win).count("Stamp")
    drag(win.view, at(win, 0, 300, 800), at(win, 0, 420, 835))
    spin(50)
    check(kinds(win).count("Stamp") == before + 1, "signature placed")

    print("redaction")
    suite.act_redact.trigger()
    target = words[60]
    drag(win.view, mid(target), mid(words[62]))
    spin(50)
    check("Redact" in kinds(win), "the redact tool marks text")
    secret = target[4]
    clicked = []
    original_question = QMessageBox.question
    QMessageBox.question = staticmethod(lambda *a, **k: (clicked.append(a[2]), QMessageBox.StandardButton.Ok)[1])
    try:
        applied = suite.apply_redactions()
    finally:
        QMessageBox.question = original_question
    check(applied >= 1 and clicked and "Permanently" in clicked[0], "applying asks first, then removes")
    remaining = [w[4] for w in win.doc.words(0) if abs(w[0] - target[0]) < 1 and abs(w[1] - target[1]) < 1]
    check(secret not in remaining, f"the word {secret!r} is gone from the page text")

    print("pages panel and page organisation")
    suite.act_pages_panel.setChecked(True)
    spin(300)
    panel = suite.pages
    check(panel.list.count() == 5, "a thumbnail per page")
    for _ in range(30):
        if panel.thumbnails_done():
            break
        spin(50)
    check(panel.thumbnails_done(), "thumbnails rendered")
    first_text = win.doc.words(1)[3][4]
    # Drag page 2 to the top, as the list widget does when a thumbnail is dropped.
    panel.list.model().moveRow(panel.list.rootIndex(), 1, panel.list.rootIndex(), 0)
    spin(100)
    check(win.doc.words(0)[3][4] == first_text and "page 2" in " ".join(w[4] for w in win.doc.words(0)[:6]), "dragging a thumbnail reorders the pages")
    check(kinds(win, 1)[:1] == ["Square"], "annotations travel with their page")
    win.undo()
    spin(50)
    check(kinds(win, 0)[:1] == ["Square"], "undo restores the order")
    suite.page_action("rotate_right", [0])
    check(win.doc.rotation(0) == 90, "rotate from the page menu")
    suite.page_action("insert_blank_after", [0])
    check(win.doc.page_count == 6, "insert a blank page")
    suite.page_action("duplicate", [2])
    check(win.doc.page_count == 7, "duplicate a page")
    suite.page_action("delete", [1, 3])
    check(win.doc.page_count == 5, "delete two pages")
    check(win.view.page_count == 5 and win.page_total.text().strip() == "/ 5", "canvas and page counter follow")
    check(panel.list.count() == 5, "the panel follows")
    for _ in range(4):
        win.undo()
    check(win.doc.page_count == 5 and win.doc.rotation(0) == 0, "four undos take it all back")

    print("drawing on a turned page")
    suite.rotate(90, [0])
    spin(200)
    win.view.goto_page(0)
    spin(100)
    item = win.view._items[0]
    shown = item.mapRectToScene(item.boundingRect())
    check(shown.width() > shown.height(), "the canvas shows the turned page landscape")
    suite.draw_color_button.set_color("#ff0000")
    suite.act_rect.trigger()
    # Drag in the top-left corner as the page is seen.
    vp_start = win.view.mapFromScene(QPointF(shown.left() + 40, shown.top() + 40))
    vp_end = win.view.mapFromScene(QPointF(shown.left() + 140, shown.top() + 100))
    drag(win.view, vp_start, vp_end)
    spin(80)
    newest = win.doc.annotations(0)[-1]
    check(newest.kind == "Square", "rectangle on the turned page")
    with win.doc.lock:
        page = win.doc.doc[0]
        seen = newest.rect * page.rotation_matrix
    check(seen.x0 < 80 and seen.y0 < 80, f"it lands where it was drawn, as seen ({seen})")

    print("page numbers and watermark through the window")
    suite.stamp_text(pages=list(range(5)), template="{n} of {total}", position="bottom-center", start=1, fontsize=10, color=(0, 0, 0))
    check(all(win.doc.doc[p].search_for(f"{p + 1} of 5") for p in range(5)), "every page numbered")
    suite.watermark(pages=[1], text="DRAFT", fontsize=60, angle=45, opacity=0.3, color=(0.5, 0.5, 0.5), behind=False)
    check(bool(win.doc.doc[1].search_for("DRAFT")), "watermark on page 2")
    suite.set_metadata({"title": "Suite test", "author": "Emberleaf"})
    check(win.doc.metadata["title"] == "Suite test", "document properties")

    print("saving, and reading it back elsewhere")
    check(win.save(), "save")
    check(not win.doc.dirty, "nothing left unsaved")
    saved = pymupdf.open(doc_path)
    saved_kinds = [a.type[1] for a in saved[0].annots()]
    check(saved.page_count == 5 and saved[0].rotation == 90, "pages and rotation on disk")
    for kind in ("Square", "Circle", "Line", "Ink", "Text", "Stamp", "Underline", "Squiggly"):
        if kind not in saved_kinds:
            check(False, f"{kind} saved")
            break
    else:
        check(True, f"every annotation type saved ({len(saved_kinds)} on page 1)")
    check(saved.metadata["title"] == "Suite test", "metadata saved")
    pix = saved[0].get_pixmap(dpi=72)
    check(red_pixels(pix, pymupdf.IRect(30, 30, 160, 120)) > 40, "the red rectangle is drawn top-left on the turned page")
    saved.close()
    if shutil.which("pdftoppm"):
        out = workdir / "poppler"
        result = subprocess.run(
            ["pdftoppm", "-r", "50", "-png", str(doc_path), str(out)], capture_output=True, text=True
        )
        pictures = sorted(workdir.glob("poppler*.png"))
        check(result.returncode == 0 and len(pictures) == 5, f"poppler renders all 5 pages ({result.stderr.strip()[:80]})")
        info = subprocess.run(["pdfinfo", str(doc_path)], capture_output=True, text=True).stdout
        check("Suite test" in info and "Pages:           5" in info, "poppler reads the title and page count")
    else:
        print("  (poppler not installed: skipped)")

    print("new files from the open document")
    extracted = workdir / "two.pdf"
    check(suite.extract_pages([0, 2], str(extracted), open_it=False), "extract pages")
    check(pymupdf.open(extracted).page_count == 2, "two pages extracted")
    pieces = suite.split_document(__import__("emberleaf.ops", fromlist=["SplitPlan"]).SplitPlan(every=2), str(workdir / "parts"), "part")
    check([p.name for p in pieces] == ["part-01.pdf", "part-02.pdf", "part-03.pdf"], "split into three files")
    protected = suite.protect_copy({"user_password": "pw", "owner_password": "", "permissions": ("print",)}, str(workdir / "locked.pdf"))
    check(protected is not None and pymupdf.open(protected).needs_pass, "password-protected copy")
    smaller = suite.optimize_copy({"image_dpi": 100, "image_quality": 70, "subset_fonts": True, "scrub": False}, str(workdir / "small.pdf"))
    check(smaller is not None and pymupdf.open(smaller).page_count == 5, "optimised copy")
    images = suite.export_page_images({"pages": [0], "fmt": "png", "dpi": 40, "folder": str(workdir / "png"), "stem": "p"})
    check(len(images) == 1 and images[0].exists(), "page exported as a picture")
    text = suite.export_text(str(workdir / "all.txt"))
    check(text is not None and "Sample document" in text.read_text(), "text exported")

    print("combine files opens the result")
    tabs_before = win.tabs.count()
    combined = workdir / "combined.pdf"
    check(suite.combine_files([str(doc_path), str(extracted)], str(combined)), "combine two files")
    spin(200)
    check(win.tabs.count() == tabs_before + 1 and win.doc.page_count == 7, "the combined PDF opens in a new tab")

    print("print to a file")
    from PySide6.QtPrintSupport import QPrinter

    printer = QPrinter(QPrinter.PrinterMode.ScreenResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printed = workdir / "printed.pdf"
    printer.setOutputFileName(str(printed))
    check(suite.print_document(printer), "print")
    check(printed.exists() and pymupdf.open(printed).page_count == 7, "every page printed")

    print("password-protected files")
    asked = []

    def answer(name, wrong=False):
        asked.append((name, wrong))
        return "nope" if len(asked) == 1 else "pw"

    suite.ask_password = answer
    check(win.open_path(protected), "a locked file opens once the password is given")
    check(asked == [("locked.pdf", False), ("locked.pdf", True)], f"a wrong password is asked again ({asked})")
    check(win.doc.page_count == 5, "and shows its pages")
    turned = (win.doc.rotation(0) + 180) % 360
    suite.rotate(180, [0])
    check(win.save(), "saving an unlocked file")
    reopened = pymupdf.open(protected)
    check(
        reopened.needs_pass and reopened.authenticate("pw") and reopened[0].rotation == turned,
        "keeps its password and the edit",
    )

    print()
    win.close()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("editing suite passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
