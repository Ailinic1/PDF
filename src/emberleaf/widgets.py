"""Small shared widgets."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QColorDialog, QMenu, QToolButton


def swatch_icon(color: str, size: int = 16) -> QIcon:
    """A rounded colour chip, used for every colour control in the app."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(QColor(color))
    painter.setPen(QColor("#00000066"))
    painter.drawRoundedRect(1, 1, size - 3, size - 3, 3, 3)
    painter.end()
    return QIcon(pixmap)


class ColorSwatchButton(QToolButton):
    """Drop-down colour picker: a row of presets plus a full colour dialog."""

    colorChanged = Signal(str)

    def __init__(self, color: str, presets: list[str], label: str, parent=None):
        super().__init__(parent)
        self._color = color
        self._presets = presets
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setIconSize(QSize(16, 16))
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
        self.setIcon(swatch_icon(self._color))
