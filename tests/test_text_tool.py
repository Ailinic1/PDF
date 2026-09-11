"""End-to-end check of the text tool: click, type, place, save, reopen elsewhere."""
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
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def click(view, point: QPoint) -> None:
    for kind in (QMouseEvent.Type.MouseButtonPress, QMouseEvent.Type.MouseButtonRelease):
        event = QMouseEvent(
            kind,
            QPointF(point),
            view.viewport().mapToGlobal(QPointF(point)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(view.viewport(), event)


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-text-"))
    doc_path = workdir / "text.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", doc_path)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1000, 780)
    win.show()
    assert win.open_path(doc_path)
    spin(400)

    win.act_text.setChecked(True)
    spin(50)
    assert win.view.tool is Tool.TEXT, win.view.tool
    win.size_spin.setValue(18)
    win.text_color_button.set_color("#ff6f00")
    spin(50)

    click(win.view, QPoint(220, 300))
    spin(150)
    assert win.view.text_editor_active, "text box did not open"

    win.view._editor.edit.setPlainText("Hello from Emberleaf")
    spin(50)
    win.view._editor._commit()
    spin(200)
    assert not win.view.text_editor_active
    assert win.doc.annot_count(win.view.current_page) == 1, "annotation not created"
    assert win.doc.dirty and win.act_save.isEnabled()
    print("placed annotation on page", win.view.current_page + 1)

    # undo / redo
    win.undo_stack.undo(); spin(120)
    assert win.doc.annot_count(win.view.current_page) == 0, "undo did not remove it"
    win.undo_stack.redo(); spin(120)
    assert win.doc.annot_count(win.view.current_page) == 1, "redo did not restore it"
    print("undo/redo verified")

    page_no = win.view.current_page
    assert win._write(doc_path), "save failed"
    spin(150)
    assert not win.doc.dirty
    win.close(); store.close()

    # Reopen with a bare PyMuPDF reader - i.e. as any other PDF viewer would.
    check = pymupdf.open(doc_path)
    found = [
        (a.type[1], a.info.get("content"), a.rect)
        for a in check[page_no].annots()
    ]
    print("annotations as seen by an independent reader:", found)
    assert found and found[0][0] == "FreeText"
    assert found[0][1] == "Hello from Emberleaf", found[0][1]
    check.close()

    shutil.rmtree(workdir, ignore_errors=True)
    print("TEXT TOOL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
