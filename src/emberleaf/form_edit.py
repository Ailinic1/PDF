"""On-page interactive form field editor overlays for PDF AcroForm widgets.

Text inputs, dropdown lists (ComboBoxes) and list boxes open a native Qt editor
aligned over the PDF widget rectangle on the canvas viewport. Checkboxes and
radio buttons toggle directly on click without needing an overlay widget.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QComboBox,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from .document import FormField
from .pdffont import qt_family


class FormFieldEditor(QWidget):
    """Viewport-aligned Qt input standing in for one PDF form field while active."""

    #: ``(pno, xref, old_value, new_value)``
    committed = Signal(int, int, str, str)
    cancelled = Signal()
    valueChanged = Signal(str)
    #: ``+1`` for Tab, ``-1`` for Shift+Tab (emitted after committing this field).
    tabRequested = Signal(int)

    def __init__(
        self,
        field: FormField,
        accent: str,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("formFieldEditor")
        self._field = field
        self._accent = accent
        self._initial_value = field.value
        self._closed = False
        self._enforcing_maxlen = False
        self._control: QWidget

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        if field.kind == "text" and field.multiline:
            edit = QPlainTextEdit(self)
            edit.setObjectName("formPlainText")
            edit.setPlainText(field.value)
            cursor = edit.textCursor()
            cursor.movePosition(cursor.MoveOperation.End)
            edit.setTextCursor(cursor)
            edit.setTabChangesFocus(False)
            edit.textChanged.connect(self._on_multiline_changed)
            edit.installEventFilter(self)
            self._control = edit
        elif field.kind == "text":
            line = QLineEdit(self)
            line.setObjectName("formLineEdit")
            if field.password:
                line.setEchoMode(QLineEdit.EchoMode.Password)
            if field.maxlen > 0:
                line.setMaxLength(field.maxlen)
            line.setText(field.value)
            line.setCursorPosition(len(field.value))
            line.textChanged.connect(self._on_value_changed)
            line.installEventFilter(self)
            self._control = line
        elif field.kind == "combobox":
            combo = QComboBox(self)
            combo.setObjectName("formComboBox")
            combo.setEditable(field.editable)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            for export, display in field.choices:
                combo.addItem(display, export)
            matched = self._match_choice_index(field.value)
            if matched >= 0:
                combo.setCurrentIndex(matched)
            elif field.editable:
                combo.setCurrentIndex(-1)
                combo.setEditText(field.value)
            else:
                combo.setCurrentIndex(-1)
            combo.activated.connect(self._on_combo_activated)
            combo.currentIndexChanged.connect(lambda _idx: self._on_value_changed())
            if field.editable and combo.lineEdit() is not None:
                combo.editTextChanged.connect(lambda _txt: self._on_value_changed())
                combo.lineEdit().installEventFilter(self)
            combo.installEventFilter(self)
            self._control = combo
        elif field.kind == "listbox":
            lst = QListWidget(self)
            lst.setObjectName("formListWidget")
            for export, display in field.choices:
                item = QListWidgetItem(display, lst)
                item.setData(Qt.ItemDataRole.UserRole, export)
            matched = self._match_choice_index(field.value)
            if matched >= 0:
                lst.setCurrentRow(matched)
            lst.itemClicked.connect(lambda _item: self.commit())
            lst.currentRowChanged.connect(lambda _row: self._on_value_changed())
            lst.installEventFilter(self)
            self._control = lst
        else:  # pragma: no cover - defensive fallback
            raise ValueError(f"Unsupported form editor kind: {field.kind}")

        layout.addWidget(self._control)
        self._apply_style(1.0)

    # -- properties ---------------------------------------------------------

    @property
    def field(self) -> FormField:
        return self._field

    @property
    def pno(self) -> int:
        return self._field.pno

    @property
    def xref(self) -> int:
        return self._field.xref

    @property
    def initial_value(self) -> str:
        return self._initial_value

    @property
    def control(self) -> QWidget:
        return self._control

    @property
    def is_modified(self) -> bool:
        return self.value() != self._initial_value

    # -- value access -------------------------------------------------------

    def _match_choice_index(self, target: str) -> int:
        for index, (export, display) in enumerate(self._field.choices):
            if target == export:
                return index
        for index, (export, display) in enumerate(self._field.choices):
            if target == display:
                return index
        return -1

    def value(self) -> str:
        """Current canonical value (export value for choice fields, text for inputs)."""
        ctrl = self._control
        if isinstance(ctrl, QLineEdit):
            return ctrl.text()
        if isinstance(ctrl, QPlainTextEdit):
            return ctrl.toPlainText()
        if isinstance(ctrl, QComboBox):
            if ctrl.isEditable():
                text = ctrl.currentText()
                idx = ctrl.currentIndex()
                if idx >= 0 and text == ctrl.itemText(idx):
                    data = ctrl.itemData(idx)
                    return str(data) if data is not None else text
                matched = self._match_choice_index(text)
                if matched >= 0:
                    return self._field.choices[matched][0]
                return text
            idx = ctrl.currentIndex()
            if idx >= 0:
                data = ctrl.itemData(idx)
                return str(data) if data is not None else ctrl.itemText(idx)
            return ""
        if isinstance(ctrl, QListWidget):
            item = ctrl.currentItem()
            if item is None:
                return ""
            data = item.data(Qt.ItemDataRole.UserRole)
            return str(data) if data is not None else item.text()
        return ""

    def set_value(self, value: str) -> None:
        """Set the editor's value programmatically (normalised to field choices)."""
        ctrl = self._control
        if isinstance(ctrl, QLineEdit):
            ctrl.setText(value)
        elif isinstance(ctrl, QPlainTextEdit):
            ctrl.setPlainText(value)
        elif isinstance(ctrl, QComboBox):
            matched = self._match_choice_index(value)
            if matched >= 0:
                ctrl.setCurrentIndex(matched)
            elif ctrl.isEditable():
                ctrl.setCurrentIndex(-1)
                ctrl.setEditText(value)
            else:
                ctrl.setCurrentIndex(-1)
        elif isinstance(ctrl, QListWidget):
            matched = self._match_choice_index(value)
            ctrl.setCurrentRow(matched)

    # -- lifecycle ----------------------------------------------------------

    def update_geometry(self, viewport_rect: QRect, zoom: float) -> None:
        """Align the overlay with ``viewport_rect`` and scale its font for ``zoom``."""
        min_w = 24
        if self._field.kind == "combobox":
            min_h = 22
        elif self._field.kind == "listbox":
            min_h = 48
        else:
            min_h = 18
        rect = QRect(viewport_rect)
        if rect.width() < min_w:
            rect.setWidth(min_w)
        if rect.height() < min_h:
            rect.setHeight(min_h)
        self.setGeometry(rect)
        self._apply_style(zoom)

    def activate(self, open_popup: bool = False) -> None:
        """Show and focus the inner control."""
        self.show()
        self.raise_()
        ctrl = self._control
        ctrl.setFocus(Qt.FocusReason.MouseFocusReason)
        if isinstance(ctrl, QLineEdit):
            ctrl.setCursorPosition(len(ctrl.text()))
        elif isinstance(ctrl, QComboBox):
            if ctrl.isEditable() and ctrl.lineEdit() is not None:
                ctrl.lineEdit().selectAll()
            if open_popup and not ctrl.isEditable():
                ctrl.showPopup()

    def commit(self) -> None:
        """Emit ``committed`` once with the initial and final values."""
        if self._closed:
            return
        self._closed = True
        self.committed.emit(
            self._field.pno,
            self._field.xref,
            self._initial_value,
            self.value(),
        )

    def cancel(self) -> None:
        """Close without modifying the PDF field."""
        if self._closed:
            return
        self._closed = True
        self.cancelled.emit()

    # -- styling & internals ------------------------------------------------

    def _font_px(self, zoom: float) -> int:
        if self._field.fontsize > 0.0:
            pt = self._field.fontsize
        elif self._field.multiline or self._field.kind == "listbox":
            pt = 11.0
        else:
            pt = max(8.0, min(16.0, float(self._field.rect.height) * 0.62))
        return max(8, int(round(pt * max(float(zoom), 0.25))))

    def _apply_style(self, zoom: float) -> None:
        px = self._font_px(zoom)
        font = QFont(qt_family(self._field.fontname))
        font.setPixelSize(px)
        self._control.setFont(font)

        bg = (
            QColor.fromRgbF(*self._field.fill_color).name()
            if self._field.fill_color is not None
            else "#ffffff"
        )
        fg = QColor.fromRgbF(*self._field.color).name()
        accent = self._accent

        if isinstance(self._control, QLineEdit):
            self._control.setStyleSheet(
                f"QLineEdit#formLineEdit {{"
                f" background: {bg}; color: {fg};"
                f" border: 1.5px solid {accent}; border-radius: 1px;"
                f" padding: 0px 3px;"
                f" selection-background-color: {accent}; selection-color: #ffffff;"
                f" }}"
            )
        elif isinstance(self._control, QPlainTextEdit):
            self._control.setStyleSheet(
                f"QPlainTextEdit#formPlainText {{"
                f" background: {bg}; color: {fg};"
                f" border: 1.5px solid {accent}; border-radius: 1px;"
                f" padding: 1px 3px;"
                f" selection-background-color: {accent}; selection-color: #ffffff;"
                f" }}"
            )
        elif isinstance(self._control, QComboBox):
            self._control.setStyleSheet(
                f"QComboBox#formComboBox {{"
                f" background: {bg}; color: {fg};"
                f" border: 1.5px solid {accent}; border-radius: 1px;"
                f" padding: 0px 4px;"
                f" }}"
                f"QComboBox#formComboBox QAbstractItemView {{"
                f" background: #ffffff; color: #1e1e1e;"
                f" selection-background-color: {accent}; selection-color: #ffffff;"
                f" border: 1px solid {accent};"
                f" }}"
            )
        elif isinstance(self._control, QListWidget):
            self._control.setStyleSheet(
                f"QListWidget#formListWidget {{"
                f" background: {bg}; color: {fg};"
                f" border: 1.5px solid {accent}; border-radius: 1px;"
                f" }}"
                f"QListWidget#formListWidget::item:selected {{"
                f" background: {accent}; color: #ffffff;"
                f" }}"
            )

    def _on_value_changed(self, *_args) -> None:
        if not self._closed:
            self.valueChanged.emit(self.value())

    def _on_multiline_changed(self) -> None:
        if self._enforcing_maxlen:
            return
        ctrl = self._control
        if isinstance(ctrl, QPlainTextEdit) and self._field.maxlen > 0:
            text = ctrl.toPlainText()
            if len(text) > self._field.maxlen:
                self._enforcing_maxlen = True
                try:
                    pos = min(ctrl.textCursor().position(), self._field.maxlen)
                    ctrl.setPlainText(text[: self._field.maxlen])
                    cursor = ctrl.textCursor()
                    cursor.setPosition(pos)
                    ctrl.setTextCursor(cursor)
                finally:
                    self._enforcing_maxlen = False
        self._on_value_changed()

    def _on_combo_activated(self, _index: int) -> None:
        if not self._closed:
            self.commit()

    def eventFilter(self, watched, event) -> bool:
        etype = event.type()
        if etype == QEvent.Type.ShortcutOverride:
            key = event.key()
            mods = event.modifiers()
            # Keep single-key window shortcuts (T, H, S, E, etc.) from hijacking typing
            # inside the form field, while still allowing Ctrl+S / Ctrl+Z / Ctrl+C etc.
            if key in (
                Qt.Key.Key_Escape,
                Qt.Key.Key_Return,
                Qt.Key.Key_Enter,
                Qt.Key.Key_Tab,
                Qt.Key.Key_Backtab,
                Qt.Key.Key_Backspace,
                Qt.Key.Key_Delete,
                Qt.Key.Key_Space,
                Qt.Key.Key_Up,
                Qt.Key.Key_Down,
                Qt.Key.Key_Left,
                Qt.Key.Key_Right,
                Qt.Key.Key_Home,
                Qt.Key.Key_End,
            ):
                if not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
                    event.accept()
                    return True
            if not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
                if event.text():
                    event.accept()
                    return True
        elif etype == QEvent.Type.KeyPress:
            key = event.key()
            mods = event.modifiers()
            if key == Qt.Key.Key_Escape:
                self.cancel()
                event.accept()
                return True
            if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                step = -1 if (key == Qt.Key.Key_Backtab or mods & Qt.KeyboardModifier.ShiftModifier) else 1
                self.commit()
                self.tabRequested.emit(step)
                event.accept()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if isinstance(self._control, QPlainTextEdit):
                    if mods & Qt.KeyboardModifier.ControlModifier:
                        self.commit()
                        event.accept()
                        return True
                else:
                    self.commit()
                    event.accept()
                    return True
        return super().eventFilter(watched, event)
