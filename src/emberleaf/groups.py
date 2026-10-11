"""Tab groups: a run of tabs gathered under a coloured, named chip, as in Chrome.

A :class:`TabGroup` is only a name, a colour and whether it is folded away. Which tabs
belong to it is recorded on the tabs themselves, and the tab strip keeps every group's
tabs side by side, so a group is always one unbroken run. Its chip sits on the left of
the first tab of the run; clicking it folds the group down to the chip, dragging it
moves the whole group and right-clicking it opens the editor.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .widgets import swatch_icon

#: The colours a group can take, in the order new groups use them. Mid-tones, so the
#: chip's dark lettering reads on every one and the underline shows on both themes.
GROUP_COLORS = {
    "blue": "#64b5f6",
    "red": "#ef5350",
    "yellow": "#ffd54f",
    "green": "#81c784",
    "pink": "#f48fb1",
    "purple": "#b39ddb",
    "cyan": "#4dd0e1",
    "orange": "#ffb74d",
    "grey": "#b0a69a",
}
#: Lettering on a chip, the same dark brown the accent buttons use.
CHIP_TEXT = "#2b1a10"
#: Height of a chip, and the diameter of the dot an unnamed, open group shows.
CHIP_HEIGHT = 18
DOT = 12


@dataclass(eq=False)
class TabGroup:
    """A name, a colour and whether the group is folded down to its chip."""

    name: str = ""
    color: str = "blue"
    collapsed: bool = False
    chip: GroupChip | None = field(default=None, repr=False)

    @property
    def hex(self) -> str:
        return GROUP_COLORS.get(self.color, GROUP_COLORS["grey"])

    @property
    def label(self) -> str:
        """How the group is named in menus and tooltips."""
        return self.name or f"Unnamed {self.color} group"


class GroupChip(QWidget):
    """The coloured label at the head of a group: click, drag or right-click it."""

    #: A plain click: fold or unfold the group.
    toggled = Signal()
    #: Right-click: open the group's editor.
    menuRequested = Signal()
    #: The chip is being dragged; the position is in the tab bar's coordinates.
    dragged = Signal(QPoint)
    #: The drag ended here, in the tab bar's coordinates.
    dropped = Signal(QPoint)

    def __init__(self, group: TabGroup, parent: QWidget | None = None):
        super().__init__(parent)
        self.group = group
        self.count = 0
        self._press: QPoint | None = None
        self._dragging = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh(0)

    def text(self) -> str:
        """The name, followed by how many tabs it holds while folded."""
        if self.group.collapsed:
            return f"{self.group.name}  {self.count}" if self.group.name else str(self.count)
        return self.group.name

    def _font(self) -> QFont:
        font = QFont(self.font())
        font.setBold(True)
        return font

    def sizeHint(self) -> QSize:
        text = self.text()
        if not text:
            return QSize(DOT + 2, CHIP_HEIGHT)
        # A little over the measured width: eliding to the exact advance can round the
        # last letter away.
        width = QFontMetrics(self._font()).horizontalAdvance(text) + 2
        return QSize(min(width, 160) + 14, CHIP_HEIGHT)

    def refresh(self, count: int) -> None:
        """Pick up a new name, colour, fold or member count."""
        self.count = count
        self.resize(self.sizeHint())
        action = "expand" if self.group.collapsed else "collapse"
        tabs = "tab" if count == 1 else "tabs"
        self.setToolTip(
            f"{self.group.label} - {count} {tabs}\n"
            f"Click to {action}, drag to move the group, right-click to edit it"
        )
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self.group.hex))
        text = self.text()
        if not text:
            top = (self.height() - DOT) / 2
            painter.drawEllipse(QRectF(1, top, DOT, DOT))
            return
        painter.drawRoundedRect(QRectF(self.rect()), 5, 5)
        painter.setPen(QColor(CHIP_TEXT))
        painter.setFont(self._font())
        inner = self.rect().adjusted(7, 0, -7, 0)
        shown = QFontMetrics(self._font()).elidedText(
            text, Qt.TextElideMode.ElideRight, inner.width()
        )
        painter.drawText(inner, Qt.AlignmentFlag.AlignCenter, shown)

    # Every button is taken here, so a click on the chip never reaches the tab under it
    # (which would select that tab, or close it on a middle-click).
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = event.position().toPoint()
            self._dragging = False
        elif event.button() == Qt.MouseButton.RightButton:
            self.menuRequested.emit()
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._press is None:
            return
        point = event.position().toPoint()
        distance = (point - self._press).manhattanLength()
        if not self._dragging and distance >= QApplication.startDragDistance():
            self._dragging = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        if self._dragging:
            self.dragged.emit(self.mapToParent(point))
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._press is not None:
            dragging, self._press, self._dragging = self._dragging, None, False
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            if dragging:
                self.dropped.emit(self.mapToParent(event.position().toPoint()))
            else:
                self.toggled.emit()
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:
        # A second click toggles again, rather than doing nothing.
        self.mousePressEvent(event)


class GroupEditor(QFrame):
    """The bubble a group's chip opens: its name, its colour and what to do with it."""

    renamed = Signal(str)
    recolored = Signal(str)
    openRequested = Signal()
    foldRequested = Signal()
    ungroupRequested = Signal()
    closeRequested = Signal()

    def __init__(self, group: TabGroup, parent: QWidget | None = None):
        super().__init__(parent, Qt.WindowType.Popup)
        self.setObjectName("groupEditor")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.group = group

        self.name_edit = QLineEdit(group.name, self)
        self.name_edit.setPlaceholderText("Name this group")
        self.name_edit.setMinimumWidth(220)
        self.name_edit.textChanged.connect(self.renamed)
        self.name_edit.returnPressed.connect(self.close)

        swatches = QHBoxLayout()
        swatches.setSpacing(4)
        self.swatches: dict[str, QToolButton] = {}
        for key, value in GROUP_COLORS.items():
            button = QToolButton(self)
            button.setObjectName("groupSwatch")
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.setChecked(key == group.color)
            button.setIcon(swatch_icon(value, 18))
            button.setIconSize(QSize(18, 18))
            button.setToolTip(key.capitalize())
            button.clicked.connect(lambda _checked=False, name=key: self.recolored.emit(name))
            swatches.addWidget(button)
            self.swatches[key] = button

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 6)
        layout.setSpacing(6)
        layout.addWidget(self.name_edit)
        layout.addLayout(swatches)
        fold = "Expand group" if group.collapsed else "Collapse group"
        self.items: dict[str, QPushButton] = {}
        for text, signal in (
            ("Open PDF in this group...", self.openRequested),
            (fold, self.foldRequested),
            ("Ungroup", self.ungroupRequested),
            ("Close group", self.closeRequested),
        ):
            # A push button, because only it honours a stylesheet's text-align.
            button = QPushButton(text, self)
            button.setObjectName("groupEditorItem")
            button.setFlat(True)
            button.setAutoDefault(False)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            # Close first: what the item does may close tabs, or open a file dialog
            # that must not sit under a popup.
            button.clicked.connect(self.close)
            button.clicked.connect(signal)
            layout.addWidget(button)
            self.items[text] = button

    def show_at(self, point: QPoint) -> None:
        """Open below ``point`` (global), kept on the screen, with the name ready to type."""
        self.adjustSize()
        screen = QApplication.screenAt(point) or QApplication.primaryScreen()
        if screen is not None:
            room = screen.availableGeometry()
            point = QPoint(
                max(room.left(), min(point.x(), room.right() - self.width())),
                max(room.top(), min(point.y(), room.bottom() - self.height())),
            )
        self.move(point)
        self.show()
        self.name_edit.setFocus(Qt.FocusReason.PopupFocusReason)
        self.name_edit.selectAll()
