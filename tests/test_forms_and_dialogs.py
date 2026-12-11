"""Filling in PDF forms from the canvas, and the document dialogs' own checks."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QInputDialog  # noqa: E402

from emberleaf import dialogs  # noqa: E402
from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402

FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    print(f"  [{'ok  ' if condition else 'FAIL'}] {message}")
    if not condition:
        FAILURES.append(message)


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


def widget(page, kind, name, rect, **extra):
    w = pymupdf.Widget()
    w.field_type = kind
    w.field_name = name
    w.rect = pymupdf.Rect(rect)
    for key, value in extra.items():
        setattr(w, key, value)
    page.add_widget(w)
    return w


def make_form(path: Path) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 80), "Application form", fontsize=18)
    widget(page, pymupdf.PDF_WIDGET_TYPE_TEXT, "full_name", (72, 100, 300, 122))
    widget(page, pymupdf.PDF_WIDGET_TYPE_CHECKBOX, "agree", (72, 140, 90, 158))
    widget(
        page,
        pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
        "country",
        (72, 180, 250, 200),
        choice_values=["Canada", "Mexico", "United States"],
        field_value="Canada",
    )
    widget(
        page,
        pymupdf.PDF_WIDGET_TYPE_TEXT,
        "office_use",
        (72, 220, 300, 242),
        field_value="LOCKED",
        field_flags=1,
    )
    doc.save(path)


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="emberleaf-forms-"))
    path = work / "form.pdf"
    make_form(path)

    app = QApplication(sys.argv[:1])
    win = MainWindow(StateStore(work / "state.db"))
    win.resize(1000, 800)
    win.show()
    suite = win.suite

    print("forms")
    check(win.open_path(path), "open a form")
    spin(200)
    check(win.doc.has_forms and len(win.doc.form_fields(0)) == 4, "four fields found")
    check(suite.act_reset_form.isEnabled(), "Clear form is offered for a form")
    item = win.view._items[0]

    def at(x, y):
        return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))

    originals = (QInputDialog.getText, QInputDialog.getItem)
    QInputDialog.getText = staticmethod(lambda *a, **k: ("Ada Lovelace", True))
    QInputDialog.getItem = staticmethod(lambda *a, **k: ("Mexico", True))
    try:
        # Plain select tool: a click on a field fills it, as in any reader.
        click(win.view, at(150, 111))
        spin(30)
        click(win.view, at(81, 149))
        spin(30)
        # And the Fill form tool does the same.
        suite.act_fill.trigger()
        click(win.view, at(150, 190))
        spin(30)
        click(win.view, at(150, 231))
        spin(30)
    finally:
        QInputDialog.getText, QInputDialog.getItem = originals

    values = {f.name: f for f in win.doc.form_fields(0)}
    check(values["full_name"].value == "Ada Lovelace", "text field typed into")
    check(values["agree"].checked, "check box ticked")
    check(values["country"].value == "Mexico", "a choice picked from the list")
    check(values["office_use"].value == "LOCKED", "a read-only field is left alone")
    click(win.view, at(81, 149))
    spin(30)
    check(not {f.name: f for f in win.doc.form_fields(0)}["agree"].checked, "a second click unticks")
    win.undo()
    check({f.name: f for f in win.doc.form_fields(0)}["agree"].checked, "undo ticks it again")
    check(win.save(), "save the filled form")
    saved = pymupdf.open(path)
    on_disk = {w.field_name: w.field_value for w in saved[0].widgets()}
    check(on_disk["full_name"] == "Ada Lovelace" and on_disk["country"] == "Mexico", f"values on disk: {on_disk}")
    check(on_disk["agree"] not in ("Off", False, None), "tick on disk")
    saved.close()
    suite.reset_form()
    check(not {f.name: f for f in win.doc.form_fields(0)}["full_name"].value, "Clear form empties it")
    win.undo()

    print("dialogs")
    chooser = dialogs.PageChooser(10, 3, "current")
    check(chooser.pages() == [3], "page chooser: the current page")
    chooser.range_edit.setText("2-4, 9")
    chooser.range_edit.textEdited.emit("2-4, 9")
    check(chooser.pages() == [1, 2, 3, 8], "page chooser: a typed range")
    chooser.range_edit.setText("12")
    dialog = dialogs.PagesDialog("Delete", "Delete", 10, 0)
    dialog.pages.range_button.setChecked(True)
    dialog.pages.range_edit.setText("40")
    dialog.accept()
    check(dialog.result() == 0 and "outside" in dialog.error.text(), f"a bad range keeps the dialog open: {dialog.error.text()!r}")
    security = dialogs.SecurityDialog()
    security.user.setText("a")
    security.confirm.setText("b")
    security.accept()
    check(security.result() == 0 and "different" in security.error.text(), "mismatched passwords are caught")
    security.confirm.setText("a")
    security.allowed["copy"].setChecked(False)
    values = security.values()
    check("copy" not in values["permissions"] and "print" in values["permissions"], "permissions read from the boxes")
    split = dialogs.SplitDialog(12, str(work), "doc", False)
    split.ranges.setChecked(True)
    split.ranges_edit.setText("1-4; 5-12")
    check(split.values()["plan"].ranges == ["1-4", " 5-12"], "split ranges")
    check(not split.marks.isEnabled(), "split by bookmark is off without bookmarks")
    crop = dialogs.CropDialog(3, 0)
    crop.margins["left"].setValue(25.4)
    check(abs(crop.values()["left"] - 72) < 0.01, "crop margins are typed in millimetres")
    stamp = dialogs.StampTextDialog(4, 0, "numbers")
    check(stamp.values()["position"] == "bottom-center" and "{n}" in stamp.values()["template"], "page-number defaults")
    blank = dialogs.InsertBlankDialog(5, 2)
    check(blank.values() == {"at": 3, "count": 1, "size": None}, "insert blank defaults to after this page")
    merge = dialogs.MergeDialog(str(work), [str(path)])
    check(merge.values()["paths"] == [str(path)], "merge starts with the open file")
    for cls, args in (
        (dialogs.RotateDialog, (3, 0)),
        (dialogs.WatermarkDialog, (3, 0)),
        (dialogs.MetadataDialog, ({"title": "x"},)),
        (dialogs.OptimizeDialog, ()),
        (dialogs.ExportImagesDialog, (3, 0, str(work), "doc")),
        (dialogs.RedactSearchDialog, (3, 0)),
        (dialogs.StylePropertiesDialog, ("Square", "#ff0000", 1.0, "")),
    ):
        try:
            box = cls(*args)
            box.values() if cls is not dialogs.RedactSearchDialog else None
            ok = True
        except Exception as exc:  # pragma: no cover - reported
            print(exc)
            ok = False
        check(ok, f"{cls.__name__} builds and reads back")

    print()
    win.save()
    win.close()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("forms and dialogs passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
