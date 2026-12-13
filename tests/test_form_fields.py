"""End-to-end tests for interactive PDF form detection, filling, undo/redo, and saving."""
from __future__ import annotations

import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QKeyEvent, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QComboBox,
    QFileDialog,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
)

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402


def spin(ms: int = 80) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def send_mouse(view, kind, point: QPoint, button, buttons) -> None:
    QApplication.sendEvent(
        view.viewport(),
        QMouseEvent(
            kind,
            QPointF(point),
            view.viewport().mapToGlobal(QPointF(point)),
            button,
            buttons,
            Qt.KeyboardModifier.NoModifier,
        ),
    )


def click(view, point: QPoint) -> None:
    send_mouse(
        view,
        QMouseEvent.Type.MouseButtonPress,
        point,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
    )
    send_mouse(
        view,
        QMouseEvent.Type.MouseButtonRelease,
        point,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
    )


def move_mouse(view, point: QPoint) -> None:
    send_mouse(
        view,
        QMouseEvent.Type.MouseMove,
        point,
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
    )


def send_key(widget, key, modifiers=Qt.KeyboardModifier.NoModifier, text: str = "") -> None:
    QApplication.sendEvent(widget, QKeyEvent(QKeyEvent.Type.KeyPress, key, modifiers, text))
    QApplication.sendEvent(widget, QKeyEvent(QKeyEvent.Type.KeyRelease, key, modifiers, text))


def page_to_view(win: MainWindow, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def field_center(win: MainWindow, field) -> QPoint:
    return page_to_view(
        win,
        field.pno,
        (field.rect.x0 + field.rect.x1) / 2.0,
        (field.rect.y0 + field.rect.y1) / 2.0,
    )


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


def make_form_pdf(path: Path) -> Path:
    """Create a 2-page PDF containing all standard interactive AcroForm widget types."""
    doc = pymupdf.open()
    doc.new_page(width=612, height=792)
    doc.new_page(width=612, height=792)

    p0 = doc[0]
    p0.insert_text((72, 54), "Interactive Application Form", fontsize=18, fontname="helv")

    # 1. Single-line text input (initially populated so clearing to "" can also be tested)
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w.field_name = "full_name"
    w.field_label = "Full Name"
    w.field_value = "Initial Name"
    w.rect = pymupdf.Rect(72, 80, 320, 106)
    w.text_fontsize = 12
    w.text_maxlen = 40
    p0.add_widget(w)

    # 2. Multiline text input
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w.field_name = "comments"
    w.field_label = "Comments"
    w.field_flags = pymupdf.PDF_TX_FIELD_IS_MULTILINE
    w.field_value = ""
    w.rect = pymupdf.Rect(72, 125, 320, 185)
    w.text_fontsize = 11
    p0.add_widget(w)

    # 3. Password text input
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w.field_name = "pin_code"
    w.field_label = "PIN Code"
    w.field_flags = pymupdf.PDF_TX_FIELD_IS_PASSWORD
    w.field_value = ""
    w.rect = pymupdf.Rect(350, 80, 500, 106)
    w.text_fontsize = 12
    p0.add_widget(w)

    # 4. Checkbox
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_CHECKBOX
    w.field_name = "accept_terms"
    w.field_label = "Accept Terms"
    w.field_value = False
    w.rect = pymupdf.Rect(72, 205, 92, 225)
    p0.add_widget(w)

    # 5. Same-page radio button group (3 options, Basic selected initially, NoToggleToOff)
    for idx, (opt, x0) in enumerate((("Basic", 72), ("Pro", 140), ("Enterprise", 210))):
        r = pymupdf.Widget()
        r.field_type = pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON
        r.field_name = "plan_tier"
        r.field_label = f"Plan {opt}"
        r.field_flags = pymupdf.PDF_BTN_FIELD_IS_RADIO | pymupdf.PDF_BTN_FIELD_IS_NO_TOGGLE_TO_OFF
        r.rect = pymupdf.Rect(x0, 245, x0 + 20, 265)
        r.field_value = opt
        p0.add_widget(r)

    # 6. Dropdown ComboBox with (export, display) pairs
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_COMBOBOX
    w.field_name = "state"
    w.field_label = "State"
    w.choice_values = [("CA", "California"), ("NY", "New York"), ("TX", "Texas")]
    w.field_value = "CA"
    w.rect = pymupdf.Rect(72, 285, 250, 311)
    w.text_fontsize = 12
    p0.add_widget(w)

    # 7. Editable ComboBox
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_COMBOBOX
    w.field_name = "department"
    w.field_label = "Department"
    w.field_flags = pymupdf.PDF_CH_FIELD_IS_COMBO | pymupdf.PDF_CH_FIELD_IS_EDIT
    w.choice_values = ["Engineering", "Design", "Support"]
    w.field_value = "Engineering"
    w.rect = pymupdf.Rect(280, 285, 460, 311)
    w.text_fontsize = 12
    p0.add_widget(w)

    # 8. ListBox
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_LISTBOX
    w.field_name = "priority"
    w.field_label = "Priority"
    w.choice_values = ["Low", "Medium", "High"]
    w.field_value = "Low"
    w.rect = pymupdf.Rect(72, 330, 220, 395)
    w.text_fontsize = 11
    p0.add_widget(w)

    # 9. Read-only text field (must not be editable)
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w.field_name = "locked_id"
    w.field_flags = pymupdf.PDF_FIELD_IS_READ_ONLY
    w.field_value = "LOCKED-001"
    w.rect = pymupdf.Rect(280, 330, 460, 356)
    w.text_fontsize = 11
    p0.add_widget(w)

    # 10. Hidden widget (must be skipped)
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w.field_name = "hidden_secret"
    w.field_display = 1
    w.field_value = "Hidden"
    w.rect = pymupdf.Rect(280, 370, 460, 396)
    p0.add_widget(w)

    # 11. Cross-page radio button group (option A on page 0, option B on page 1)
    r_p0 = pymupdf.Widget()
    r_p0.field_type = pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON
    r_p0.field_name = "delivery_mode"
    r_p0.rect = pymupdf.Rect(72, 420, 92, 440)
    r_p0.field_value = "Email"
    p0.add_widget(r_p0)

    p1 = doc[1]
    p1.insert_text((72, 54), "Page 2 - Delivery Details", fontsize=16, fontname="helv")
    r_p1 = pymupdf.Widget()
    r_p1.field_type = pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON
    r_p1.field_name = "delivery_mode"
    r_p1.rect = pymupdf.Rect(72, 100, 92, 120)
    r_p1.field_value = "Mail"
    p1.add_widget(r_p1)

    doc.save(path)
    doc.close()
    return path


def read_disk_widgets(path: Path) -> dict[tuple[int, str, str], str]:
    """Read ``(pno, field_name, on_state) -> field_value`` directly from disk."""
    doc = pymupdf.open(path)
    out: dict[tuple[int, str, str], str] = {}
    try:
        for pno in range(doc.page_count):
            page = doc[pno]
            for w in page.widgets() or ():
                on = ""
                if w.field_type in (
                    pymupdf.PDF_WIDGET_TYPE_CHECKBOX,
                    pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON,
                ):
                    try:
                        on = str(w.on_state() or "")
                    except Exception:
                        on = ""
                out[(pno, str(w.field_name or ""), on)] = (
                    "" if w.field_value is None else str(w.field_value)
                )
        return out
    finally:
        doc.close()


def open_window(workdir: Path, pdf_path: Path, db_name: str) -> MainWindow:
    store = StateStore(workdir / db_name)
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(pdf_path)
    win.view.set_zoom(1.0)
    spin(180)
    return win


def by_name(win: MainWindow, pno: int, name: str):
    return [f for f in win.doc.form_fields(pno) if f.name == name]


def test_detection_and_hover(workdir: Path) -> None:
    pdf = make_form_pdf(workdir / "detect.pdf")
    win = open_window(workdir, pdf, "detect.db")
    try:
        p0_fields = win.doc.form_fields(0)
        names = [f.name for f in p0_fields]
        assert "hidden_secret" not in names, "hidden widget must not be interactive"
        for expected in (
            "full_name",
            "comments",
            "pin_code",
            "accept_terms",
            "plan_tier",
            "state",
            "department",
            "priority",
            "locked_id",
            "delivery_mode",
        ):
            assert expected in names, f"missing field {expected}: {names}"

        # Check detected metadata
        name_field = by_name(win, 0, "full_name")[0]
        assert name_field.kind == "text" and not name_field.multiline and name_field.maxlen == 40
        comments_field = by_name(win, 0, "comments")[0]
        assert comments_field.kind == "text" and comments_field.multiline
        pin_field = by_name(win, 0, "pin_code")[0]
        assert pin_field.kind == "text" and pin_field.password
        cb_field = by_name(win, 0, "accept_terms")[0]
        assert cb_field.kind == "checkbox" and not cb_field.is_checked
        radios = by_name(win, 0, "plan_tier")
        assert len(radios) == 3
        assert sum(1 for r in radios if r.is_checked) == 1
        state_field = by_name(win, 0, "state")[0]
        assert state_field.kind == "combobox" and state_field.display_value == "California"
        dept_field = by_name(win, 0, "department")[0]
        assert dept_field.kind == "combobox" and dept_field.editable
        prio_field = by_name(win, 0, "priority")[0]
        assert prio_field.kind == "listbox" and prio_field.value == "Low"
        locked_field = by_name(win, 0, "locked_id")[0]
        assert locked_field.read_only

        # Hover affordances in Select mode
        assert win.view.tool is Tool.SELECT
        move_mouse(win.view, field_center(win, name_field))
        assert win.view.hovered_form_field == name_field
        assert win.view.viewport().cursor().shape() == Qt.CursorShape.IBeamCursor
        assert win.view.viewport().toolTip() == "Full Name"

        move_mouse(win.view, field_center(win, cb_field))
        assert win.view.hovered_form_field == cb_field
        assert win.view.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor

        # Read-only field should not show interactive hover or open an editor
        move_mouse(win.view, field_center(win, locked_field))
        assert win.view.hovered_form_field is None
        click(win.view, field_center(win, locked_field))
        spin(40)
        assert not win.view.form_editor_active
        assert not win.doc.dirty
    finally:
        win.close()
        spin(40)
    print("detection, hover, and read-only guard OK")


def test_filling_undo_redo_and_saving(workdir: Path) -> None:
    pdf = make_form_pdf(workdir / "fill.pdf")
    win = open_window(workdir, pdf, "fill.db")
    try:
        assert not win.doc.dirty
        assert not win.act_save.isEnabled()

        # 1. Single-line text edit + Escape cancel first
        name_field = by_name(win, 0, "full_name")[0]
        click(win.view, field_center(win, name_field))
        spin(40)
        assert win.view.form_editor_active
        assert isinstance(win.view.form_editor.control, QLineEdit)
        assert not win.act_save.isEnabled(), "unchanged form editor must not enable Save"
        win.view.form_editor.set_value("Cancelled Text")
        spin(30)
        assert win.view.has_uncommitted_edit
        assert win.act_save.isEnabled(), "modified form editor must enable Save"
        send_key(win.view.form_editor.control, Qt.Key.Key_Escape)
        spin(40)
        assert not win.view.form_editor_active
        assert not win.doc.dirty
        assert by_name(win, 0, "full_name")[0].value == "Initial Name"

        # 2. Single-line text edit + Enter commit
        click(win.view, field_center(win, name_field))
        spin(40)
        win.view.form_editor.set_value("Ada Lovelace")
        send_key(win.view.form_editor.control, Qt.Key.Key_Return)
        spin(60)
        assert not win.view.form_editor_active
        assert win.doc.dirty
        assert win.act_save.isEnabled()
        assert win.windowTitle().startswith("* ")
        assert win.tab.title.startswith("*")
        assert by_name(win, 0, "full_name")[0].value == "Ada Lovelace"
        assert win.undo_stack.can_undo

        # 3. Multiline text edit + Ctrl+Enter commit
        comments_field = by_name(win, 0, "comments")[0]
        click(win.view, field_center(win, comments_field))
        spin(40)
        assert isinstance(win.view.form_editor.control, QPlainTextEdit)
        win.view.form_editor.set_value("First line\nSecond line")
        send_key(
            win.view.form_editor.control,
            Qt.Key.Key_Return,
            Qt.KeyboardModifier.ControlModifier,
        )
        spin(60)
        assert not win.view.form_editor_active
        assert by_name(win, 0, "comments")[0].value == "First line\nSecond line"

        # 4. Password field echo mode + Tab navigation to next editable field
        pin_field = by_name(win, 0, "pin_code")[0]
        click(win.view, field_center(win, pin_field))
        spin(40)
        assert isinstance(win.view.form_editor.control, QLineEdit)
        assert win.view.form_editor.control.echoMode() == QLineEdit.EchoMode.Password
        win.view.form_editor.set_value("9876")
        send_key(win.view.form_editor.control, Qt.Key.Key_Tab)
        spin(60)
        assert by_name(win, 0, "pin_code")[0].value == "9876"
        assert win.view.form_editor_active, "Tab should move focus to the next editable field"
        assert win.view.form_editor.field.name != "pin_code"
        win.view.cancel_form_field()
        spin(40)

        # 5. Checkbox toggle on
        cb_field = by_name(win, 0, "accept_terms")[0]
        click(win.view, field_center(win, cb_field))
        spin(60)
        assert by_name(win, 0, "accept_terms")[0].is_checked

        # 6. Radio button switch (Basic -> Enterprise) + NoToggleToOff check
        radios = {r.on_state: r for r in by_name(win, 0, "plan_tier")}
        assert radios["Basic"].is_checked and not radios["Enterprise"].is_checked
        click(win.view, field_center(win, radios["Enterprise"]))
        spin(60)
        radios_after = {r.on_state: r for r in by_name(win, 0, "plan_tier")}
        assert radios_after["Enterprise"].is_checked
        assert not radios_after["Basic"].is_checked
        assert not radios_after["Pro"].is_checked

        # Clicking already-selected NoToggleToOff radio keeps it selected
        undo_depth = len(win.undo_stack._undo)
        click(win.view, field_center(win, radios_after["Enterprise"]))
        spin(40)
        assert len(win.undo_stack._undo) == undo_depth
        assert {r.on_state: r.is_checked for r in by_name(win, 0, "plan_tier")}["Enterprise"]

        # 7. Dropdown ComboBox with (export, display) pair
        state_field = by_name(win, 0, "state")[0]
        click(win.view, field_center(win, state_field))
        spin(40)
        assert isinstance(win.view.form_editor.control, QComboBox)
        combo = win.view.form_editor.control
        ny_idx = combo.findText("New York")
        assert ny_idx >= 0
        combo.setCurrentIndex(ny_idx)
        combo.activated.emit(ny_idx)
        spin(60)
        assert not win.view.form_editor_active
        assert by_name(win, 0, "state")[0].value == "NY"
        assert by_name(win, 0, "state")[0].display_value == "New York"

        # 8. Editable ComboBox custom text
        dept_field = by_name(win, 0, "department")[0]
        click(win.view, field_center(win, dept_field))
        spin(40)
        assert isinstance(win.view.form_editor.control, QComboBox)
        assert win.view.form_editor.control.isEditable()
        win.view.form_editor.set_value("Research")
        send_key(win.view.form_editor.control.lineEdit(), Qt.Key.Key_Return)
        spin(60)
        assert by_name(win, 0, "department")[0].value == "Research"

        # 9. ListBox selection
        prio_field = by_name(win, 0, "priority")[0]
        click(win.view, field_center(win, prio_field))
        spin(40)
        assert isinstance(win.view.form_editor.control, QListWidget)
        win.view.form_editor.set_value("High")
        send_key(win.view.form_editor.control, Qt.Key.Key_Return)
        spin(60)
        assert by_name(win, 0, "priority")[0].value == "High"

        # 10. Cross-page radio switch (page 0 Email -> page 1 Mail)
        p1_radio = by_name(win, 1, "delivery_mode")[0]
        assert by_name(win, 0, "delivery_mode")[0].is_checked
        assert not p1_radio.is_checked
        win.view.goto_page(1)
        spin(100)
        click(win.view, field_center(win, p1_radio))
        spin(60)
        assert by_name(win, 1, "delivery_mode")[0].is_checked
        assert not by_name(win, 0, "delivery_mode")[0].is_checked

        # --- Undo / Redo verification across all edited widget types ---
        # Undo cross-page radio -> restores page 0 Email and clears page 1 Mail
        win.undo()
        spin(50)
        assert by_name(win, 0, "delivery_mode")[0].is_checked
        assert not by_name(win, 1, "delivery_mode")[0].is_checked
        # Redo cross-page radio -> restores page 1 Mail
        win.redo()
        spin(50)
        assert by_name(win, 1, "delivery_mode")[0].is_checked
        assert not by_name(win, 0, "delivery_mode")[0].is_checked

        # Undo ListBox -> restores Low; redo -> High
        win.undo()  # undo cross-page radio
        win.undo()  # undo listbox
        spin(40)
        assert by_name(win, 0, "priority")[0].value == "Low"
        win.redo()  # redo listbox -> High
        win.redo()  # redo cross-page radio -> Mail
        spin(40)
        assert by_name(win, 0, "priority")[0].value == "High"

        # Test undoing same-page radio button restores Basic (not all-Off!)
        # Undo back past cross-page radio, listbox, editable combo, dropdown, radio
        for _ in range(5):
            win.undo()
        spin(50)
        radios_undone = {r.on_state: r for r in by_name(win, 0, "plan_tier")}
        assert radios_undone["Basic"].is_checked, "undoing radio switch must restore Basic"
        assert not radios_undone["Enterprise"].is_checked
        # Redo all 5 back!
        for _ in range(5):
            win.redo()
        spin(50)
        assert {r.on_state: r.is_checked for r in by_name(win, 0, "plan_tier")}["Enterprise"]

        # --- Save incrementally and reload from disk ---
        assert win.save()
        spin(100)
        assert not win.doc.dirty
        assert not win.act_save.isEnabled()
        assert win.undo_stack.can_undo, "incremental save must preserve undo stack"

        saved = read_disk_widgets(pdf)
        assert saved[(0, "full_name", "")] == "Ada Lovelace"
        assert saved[(0, "comments", "")] == "First line\nSecond line"
        assert saved[(0, "pin_code", "")] == "9876"
        assert saved[(0, "accept_terms", "Yes")] == "Yes"
        assert saved[(0, "plan_tier", "Basic")] == "Off"
        assert saved[(0, "plan_tier", "Pro")] == "Off"
        assert saved[(0, "plan_tier", "Enterprise")] == "Enterprise"
        assert saved[(0, "state", "")] == "NY"
        assert saved[(0, "department", "")] == "Research"
        assert saved[(0, "priority", "")] == "High"
        assert saved[(0, "locked_id", "")] == "LOCKED-001"
        assert saved[(0, "delivery_mode", "Email")] == "Off"
        assert saved[(1, "delivery_mode", "Mail")] == "Mail"

        # --- Clear a text field to empty string, save incrementally, verify reload ---
        win.view.goto_page(0)
        spin(80)
        name_field = by_name(win, 0, "full_name")[0]
        click(win.view, field_center(win, name_field))
        spin(40)
        win.view.form_editor.set_value("")
        send_key(win.view.form_editor.control, Qt.Key.Key_Return)
        spin(60)
        assert by_name(win, 0, "full_name")[0].value == ""
        assert win.save()
        spin(80)
        saved_cleared = read_disk_widgets(pdf)
        assert saved_cleared[(0, "full_name", "")] == "", (
            f"cleared text field must persist as empty, got {saved_cleared[(0, 'full_name', '')]!r}"
        )

        # Undo clearing restores "Ada Lovelace" even after incremental save!
        win.undo()
        spin(60)
        assert by_name(win, 0, "full_name")[0].value == "Ada Lovelace"

        # --- Save As (full rewrite) preserves all values ---
        copy_path = workdir / "fill_save_as.pdf"
        with patch_save_dialog(copy_path):
            assert win.save_as()
        spin(100)
        rewritten = read_disk_widgets(copy_path)
        assert rewritten[(0, "full_name", "")] == "Ada Lovelace"
        assert rewritten[(0, "accept_terms", "Yes")] == "Yes"
        assert rewritten[(0, "plan_tier", "Enterprise")] == "Enterprise"
        assert rewritten[(0, "state", "")] == "NY"
        assert rewritten[(1, "delivery_mode", "Mail")] == "Mail"
    finally:
        win.close()
        spin(40)
    print("filling, undo/redo, clear-to-empty, incremental save, and Save As OK")


def test_commit_on_save_and_close_and_non_select_tools(workdir: Path) -> None:
    pdf = make_form_pdf(workdir / "lifecycle.pdf")
    win = open_window(workdir, pdf, "lifecycle.db")
    try:
        # 1. Non-Select tools (HAND, TEXT_SELECT) must not activate form fields
        cb_field = by_name(win, 0, "accept_terms")[0]
        name_field = by_name(win, 0, "full_name")[0]
        for action in (win.act_hand, win.act_text_select):
            action.setChecked(True)
            spin(30)
            click(win.view, field_center(win, cb_field))
            click(win.view, field_center(win, name_field))
            spin(40)
            assert not win.view.form_editor_active
            assert not by_name(win, 0, "accept_terms")[0].is_checked
            assert not win.doc.dirty

        # 2. Switch back to Select mode, type into text field, trigger Save directly
        win.act_select.setChecked(True)
        spin(30)
        click(win.view, field_center(win, name_field))
        spin(40)
        win.view.form_editor.set_value("Committed On Save")
        spin(30)
        assert win.act_save.isEnabled()
        win.act_save.trigger()
        spin(100)
        assert not win.view.form_editor_active
        assert not win.doc.dirty
        assert read_disk_widgets(pdf)[(0, "full_name", "")] == "Committed On Save"

        # 3. Type into text field, trigger Close Tab -> Save prompts and saves
        click(win.view, field_center(win, name_field))
        spin(40)
        win.view.form_editor.set_value("Committed On Close")
        spin(30)
        with patch_question(QMessageBox.StandardButton.Save) as prompts:
            win.act_close_tab.trigger()
        spin(100)
        assert len(prompts) == 1
        assert win.tabs.count() == 0
        assert read_disk_widgets(pdf)[(0, "full_name", "")] == "Committed On Close"
    finally:
        win.close()
        spin(40)
    print("commit on Save/Close and non-Select tool isolation OK")


def test_rotated_page_form_fields(workdir: Path) -> None:
    pdf = make_form_pdf(workdir / "rotated.pdf")
    win = open_window(workdir, pdf, "rotated.db")
    try:
        win.rotate_clockwise()
        spin(150)
        assert win.doc.page_rotation(0) == 90

        cb_field = by_name(win, 0, "accept_terms")[0]
        click(win.view, field_center(win, cb_field))
        spin(60)
        assert by_name(win, 0, "accept_terms")[0].is_checked

        name_field = by_name(win, 0, "full_name")[0]
        click(win.view, field_center(win, name_field))
        spin(40)
        assert win.view.form_editor_active
        win.view.form_editor.set_value("Rotated Value")
        send_key(win.view.form_editor.control, Qt.Key.Key_Return)
        spin(60)
        assert by_name(win, 0, "full_name")[0].value == "Rotated Value"

        assert win.save()
        spin(100)
        reloaded = read_disk_widgets(pdf)
        assert reloaded[(0, "accept_terms", "Yes")] == "Yes"
        assert reloaded[(0, "full_name", "")] == "Rotated Value"
    finally:
        win.close()
        spin(40)
    print("rotated page form interaction and save OK")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-forms-"))
    _app = QApplication(sys.argv[:1])
    test_detection_and_hover(workdir)
    test_filling_undo_redo_and_saving(workdir)
    test_commit_on_save_and_close_and_non_select_tools(workdir)
    test_rotated_page_form_fields(workdir)
    print("FORM FIELDS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
