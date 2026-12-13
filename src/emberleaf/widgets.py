"""Small shared widgets."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QMenu,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


def swatch_icon(color: str, size: int = 16) -> QIcon:
    """A crisp square colour chip, matching the flat square-cornered UI."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setBrush(QColor(color))
    painter.setPen(QColor("#00000088"))
    painter.drawRect(1, 1, size - 3, size - 3)
    painter.end()
    return QIcon(pixmap)


class ColorSwatchButton(QToolButton):
    """Drop-down colour picker: a row of presets plus a full colour dialog."""

    colorChanged = Signal(str)

    def __init__(self, color: str, presets: list[str], label: str, parent=None):
        super().__init__(parent)
        self.setObjectName("colorSwatchButton")
        self._color = color
        self._presets = presets
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setIconSize(QSize(12, 12))
        self.setToolTip(label)
        self._menu = QMenu(self)
        for preset in presets:
            action = self._menu.addAction(swatch_icon(preset, 14), preset.upper())
            action.triggered.connect(lambda _checked=False, value=preset: self.set_color(value))
        self._menu.addSeparator()
        custom = self._menu.addAction("Custom colour...")
        custom.triggered.connect(self._pick_custom)
        self.setMenu(self._menu)
        self._refresh()

    def color(self) -> str:
        return self._color

    def set_color(self, color: str) -> None:
        value = QColor(color)
        if not value.isValid():
            return
        self._color = value.name()
        self._refresh()
        self.colorChanged.emit(self._color)

    def _pick_custom(self) -> None:
        chosen = QColorDialog.getColor(QColor(self._color), self, "Choose colour")
        if chosen.isValid():
            self.set_color(chosen.name())

    def _refresh(self) -> None:
        self.setIcon(swatch_icon(self._color, 12))


class PasswordDialog(QDialog):
    """Prompt for a PDF password, retrying inline when authentication fails."""

    def __init__(
        self,
        filename: str,
        verify: Callable[[str], bool] | None = None,
        initial_error: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._verify = verify
        self.setObjectName("passwordDialog")
        self.setWindowTitle("Password Required")
        self.setModal(True)
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        self.prompt_label = QLabel(
            f'"{filename}" is password protected. Enter the password to open it.', self
        )
        self.prompt_label.setWordWrap(True)
        layout.addWidget(self.prompt_label)

        self.password_edit = QLineEdit(self)
        self.password_edit.setObjectName("passwordField")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Password")
        self.password_edit.textChanged.connect(self._clear_error)
        layout.addWidget(self.password_edit)

        self.show_password_box = QCheckBox("Show password", self)
        self.show_password_box.toggled.connect(self._toggle_echo)
        layout.addWidget(self.show_password_box)

        self.error_label = QLabel("", self)
        self.error_label.setObjectName("passwordError")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        self.unlock_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.unlock_button.setText("Unlock")
        self.unlock_button.setDefault(True)
        self.cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.submit)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if initial_error:
            self.show_error(initial_error)
        self.password_edit.setFocus()

    def password(self) -> str:
        return self.password_edit.text()

    def show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(True)
        self._set_failed(True)
        self.password_edit.selectAll()
        self.password_edit.setFocus()

    def submit(self) -> None:
        if self._verify is not None and not self._verify(self.password_edit.text()):
            self.show_error("Incorrect password. Please try again.")
            return
        self.accept()

    def _toggle_echo(self, shown: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if shown else QLineEdit.EchoMode.Password
        self.password_edit.setEchoMode(mode)

    def _clear_error(self) -> None:
        if self.error_label.isVisible():
            self.error_label.clear()
            self.error_label.setVisible(False)
        self._set_failed(False)

    def _set_failed(self, failed: bool) -> None:
        if bool(self.password_edit.property("failed")) == failed:
            return
        self.password_edit.setProperty("failed", failed)
        style = self.password_edit.style()
        if style is not None:
            style.unpolish(self.password_edit)
            style.polish(self.password_edit)
