"""Grab offscreen screenshots of both themes (also a quick theming smoke test)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import pymupdf  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.theme import to_pdf_rgb  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def main() -> int:
    out = ROOT / "tests/out"
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv[:1])
    (out / "shots.db").unlink(missing_ok=True)
    store = StateStore(out / "shots.db")
    win = MainWindow(store)
    win.resize(1180, 860)
    win.show()
    # Two documents, so the tab strip shows what it is for.
    win.open_path(ROOT / "tests/out/sample.pdf")
    win.open_path(ROOT / "tests/out/book.pdf")
    spin(1200)

    # Show the tools in action rather than a bare page.
    doc = win.doc
    doc.add_highlight(
        0,
        doc.snap_selection(0, pymupdf.Point(75, 168), pymupdf.Point(500, 200)),
        to_pdf_rgb("#ffd54f"),
    )
    xref = doc.add_freetext(
        0,
        doc.fit_text_rect(
            pymupdf.Rect(300, 300, 520, 320),
            "Text boxes are live: drag to move, resize from any handle, "
            "double-click to re-edit. The text re-wraps as you go.",
            12,
            "helv",
        ),
        "Text boxes are live: drag to move, resize from any handle, "
        "double-click to re-edit. The text re-wraps as you go.",
        12,
        to_pdf_rgb("#ff6f00"),
    )
    win.view.invalidate_page(0)
    win.view.select_xref(0, xref)
    spin(600)
    for tab in win.tabs.tabs():
        tab.doc.dirty = False  # nothing here is worth saving; skip the close prompts
    for theme in ("dark", "light"):
        win.apply_theme(theme)
        spin(700)
        target = out / f"theme-{theme}.png"
        win.grab().save(str(target))
        print("wrote", target)
    win.close()
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
