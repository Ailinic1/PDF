"""Editing a note must look exactly like not editing it.

Emberleaf draws the text being edited itself, on top of a page MuPDF rasterised with
that same note hidden. This test holds the two side by side: it grabs the canvas with
the note rendered into the page, opens the in-place editor, grabs the canvas again, and
insists the pixels have not meaningfully changed - same ink, same position, same
baseline. A panel, a border, a background wash or a mismatched font would all fail it.
"""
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
from PySide6.QtCore import QEventLoop, QPointF, QRect, QTimer  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402

OUT = ROOT / "tests/out"

#: How far apart the two renderings may be before a reader would notice. Antialiasing
#: differs slightly between MuPDF's rasteriser and Qt's, so a handful of grey levels on
#: glyph edges is expected; a shifted baseline or a background wash is not.
MAX_MEAN_DIFF = 6.0
MAX_INK_SHIFT_PT = 0.5
MAX_INK_RATIO = 0.06


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def grab(view, rect: QRect) -> QImage:
    """The canvas, cropped to a region given in viewport pixels."""
    image = view.viewport().grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
    scale = image.width() / max(view.viewport().width(), 1)
    scaled = QRect(
        int(rect.left() * scale),
        int(rect.top() * scale),
        int(rect.width() * scale),
        int(rect.height() * scale),
    )
    return image.copy(scaled.intersected(image.rect()))


def ink_stats(image: QImage, threshold: int = 190) -> tuple[int, float, float, float, float]:
    """Count the dark pixels and find their bounding box, in image pixels."""
    count = 0
    left, top = image.width(), image.height()
    right = bottom = -1
    for y in range(image.height()):
        for x in range(image.width()):
            colour = image.pixelColor(x, y)
            if (colour.red() + colour.green() + colour.blue()) / 3 < threshold:
                count += 1
                left, top = min(left, x), min(top, y)
                right, bottom = max(right, x), max(bottom, y)
    return count, left, top, right, bottom


def mean_difference(a: QImage, b: QImage) -> float:
    assert a.size() == b.size(), (a.size(), b.size())
    total = 0
    for y in range(a.height()):
        for x in range(a.width()):
            first, second = a.pixelColor(x, y), b.pixelColor(x, y)
            total += (
                abs(first.red() - second.red())
                + abs(first.green() - second.green())
                + abs(first.blue() - second.blue())
            ) / 3
    return total / max(a.width() * a.height(), 1)


def region_for(win, pno: int, rect, pad: int = 10) -> QRect:
    """The viewport rectangle covering a page rectangle, with a little margin."""
    item = win.view._items[pno]
    top_left = win.view.mapFromScene(item.mapToScene(QPointF(rect.x0, rect.y0)))
    bottom_right = win.view.mapFromScene(item.mapToScene(QPointF(rect.x1, rect.y1)))
    return QRect(top_left, bottom_right).normalized().adjusted(-pad, -pad, pad, pad)


def check(win, zoom: float, font: str, fontsize: float, colour, text: str) -> None:
    win.view.set_zoom(zoom)
    spin(300)

    page_rect = win.doc.page_rect(0)
    # Keep the box narrow enough that the whole of it fits on screen at this zoom.
    width = min(300.0, 340.0 / zoom)
    box = win.doc.fit_text_rect(
        pymupdf.Rect(60, page_rect.y1 - 220, 60 + width, page_rect.y1 - 120),
        text,
        fontsize,
        font,
        grow_only=False,
    )
    xref = win.doc.add_freetext(0, box, text, fontsize, colour, font)
    win.doc.dirty = False
    win.view.invalidate_page(0)
    win.view.goto_position(0, max(box.y0 - 60.0, 0.0))
    win.view.horizontalScrollBar().setValue(int(max(box.x0 - 30.0, 0.0) * zoom))
    spin(400)

    region = region_for(win, 0, box)
    assert win.view.viewport().rect().contains(region), (
        "the box has to be fully on screen or the comparison is meaningless"
    )
    before = grab(win.view, region)

    annot = win.doc.find_text_annot(0, xref)
    win.view.select_annot(annot)
    win.view.edit_annot(annot)
    spin(400)
    editor = win.view.editor
    assert editor is not None, "the editor did not open"
    # The caret is the one thing that is meant to appear, so hold it off for the shot.
    editor.set_caret_visible(False)
    spin(120)
    during = grab(win.view, region)

    win.view.cancel_text()
    win.view.clear_selection()  # the frame is not part of what is being compared
    spin(400)
    after = grab(win.view, region)

    tag = f"{font}-{fontsize:g}pt-zoom{zoom:g}"
    before.save(str(OUT / f"inline-{tag}-idle.png"))
    during.save(str(OUT / f"inline-{tag}-editing.png"))

    mean = mean_difference(before, during)
    ink_before = ink_stats(before)
    ink_during = ink_stats(during)
    points_per_pixel = 1.0 / (zoom * (before.width() / max(region.width(), 1)))
    shifts = [
        abs(a - b) * points_per_pixel for a, b in zip(ink_before[1:], ink_during[1:])
    ]
    ratio = abs(ink_during[0] - ink_before[0]) / max(ink_before[0], 1)

    print(
        f"{tag}: mean pixel difference {mean:.2f}/255, ink {ink_before[0]} -> "
        f"{ink_during[0]} px ({ratio * 100:.1f}%), ink box shifted "
        f"{max(shifts):.2f}pt"
    )
    assert ink_before[0] > 200, f"nothing was rendered to compare ({ink_before[0]} px)"
    assert mean < MAX_MEAN_DIFF, f"editing changed the canvas: mean difference {mean:.2f}"
    assert ratio < MAX_INK_RATIO, f"ink coverage changed by {ratio * 100:.1f}%"
    assert max(shifts) <= MAX_INK_SHIFT_PT, f"the text moved by {max(shifts):.2f}pt"
    assert mean_difference(before, after) < 1.0, "cancelling did not restore the page"

    win.doc.delete_annot(0, xref)
    win.doc.dirty = False
    win.view.invalidate_page(0)
    spin(250)


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-inline-"))
    doc_path = workdir / "inline.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)
    OUT.mkdir(parents=True, exist_ok=True)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(doc_path)
    spin(400)

    check(win, 1.0, "helv", 14.0, (0.0, 0.0, 0.0), "Editing looks like reading.")
    check(win, 2.0, "helv", 11.0, (0.85, 0.15, 0.1), "Ink and position have to match.")
    check(win, 1.0, "tiro", 18.0, (0.1, 0.2, 0.6), "Times, wrapped over two lines here.")

    win.doc.dirty = False
    win.close()
    store.close()
    shutil.rmtree(workdir, ignore_errors=True)
    print("INLINE EDITING OK - the note looks the same whether or not it is being edited")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
