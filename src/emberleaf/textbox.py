"""The on-canvas text box used by the text tool.

A frameless panel parented to the view's viewport. Its text area is sized and
styled to match the final annotation at the current zoom, so what you type is what
gets written into the PDF.
"""

from __future__ import annotations

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

#: Nominal text-box width in PDF points; scaled by zoom and clamped to the viewport.
DEFAULT_WIDTH_PT = 260.0
MIN_WIDGET_WIDTH = 190
MIN_LINES = 2
MAX_LINES = 14


class TextBoxEditor(QFrame):
    """In-place editor for a new FreeText annotation."""

    committed = Signal(str)
    cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("textBoxEditor")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAutoFillBackground(True)

        self.edit = QPlainTextEdit(self)
        self.edit.setObjectName("textBoxInput")
        self.edit.setFrameShape(QFrame.Shape.NoFrame)
        self.edit.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.edit.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.edit.setPlaceholderText("Type here...")
        self.edit.textChanged.connect(self._fit_height)

        self.hint = QLabel("Ctrl+Enter to place, Esc to cancel", self)
        self.hint.setObjectName("textBoxHint")
        self.btn_ok = QPushButton("Place", self)
        self.btn_ok.setObjectName("textBoxPlace")
        self.btn_ok.setDefault(True)
        self.btn_ok.clicked.connect(self._commit)
        self.btn_cancel = QPushButton("Cancel", self)
        self.btn_cancel.clicked.connect(self._cancel)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(6)
        controls.addWidget(self.hint, 1)
        controls.addWidget(self.btn_cancel)
        controls.addWidget(self.btn_ok)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        layout.addWidget(self.edit)
        layout.addLayout(controls)

        for sequence in (QKeySequence("Ctrl+Return"), QKeySequence("Ctrl+Enter")):
            QShortcut(sequence, self, self._commit)
        QShortcut(QKeySequence("Esc"), self, self._cancel)

        self._zoom = 1.0
        self._min_height = 0
        self.hide()

    # -- lifecycle ----------------------------------------------------------

    def begin(
        self,
        viewport_point,
        zoom: float,
        fontsize: float,
        color: str,
        font_family: str,
        text: str = "",
        size_px: tuple[int, int] | None = None,
    ) -> None:
        """Show the editor with its text area's top-left at ``viewport_point``.

        ``size_px`` sizes the text area to an existing box (or to a rectangle the user
        just dragged out); without it the box takes a comfortable default width.
        ``text`` pre-fills it when an existing annotation is being edited.
        """
        self._zoom = max(zoom, 0.01)
        self.btn_ok.setText("Save" if text else "Place")

        viewport = self.parentWidget()
        if size_px is not None:
            width, self._min_height = size_px
        else:
            width = int(round(DEFAULT_WIDTH_PT * self._zoom))
            self._min_height = 0
        width = max(MIN_WIDGET_WIDTH, min(int(width), viewport.width() - 24))
        self.setFixedWidth(width)

        self.edit.setPlainText(text)
        self.apply_style(fontsize, color, font_family)
        cursor = self.edit.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.edit.setTextCursor(cursor)

        self.show()  # realise the layout so the text-area offset is known
        offset = self.edit.mapTo(self, self.edit.rect().topLeft())
        x = viewport_point.x() - offset.x()
        y = viewport_point.y() - offset.y()
        x = max(0, min(int(x), viewport.width() - self.width()))
        y = max(0, min(int(y), viewport.height() - self.height()))
        self.move(x, y)
        self.raise_()
        self.edit.setFocus(Qt.FocusReason.OtherFocusReason)

    def apply_style(self, fontsize: float, color: str, font_family: str) -> None:
        """Match the editor's appearance to the annotation that will be created."""
        font = QFont(font_family)
        font.setPointSizeF(max(5.0, float(fontsize) * self._zoom * 0.75))
        self.edit.setFont(font)
        ink = QColor(color)
        self.edit.setStyleSheet(
            f"#textBoxInput {{ color: {ink.name()}; background: rgba(255,255,255,235); }}"
        )
        self._fit_height()

    def text_area_rect(self) -> QRect:
        """The text area's rectangle in viewport coordinates."""
        top_left = self.edit.mapTo(self.parentWidget(), self.edit.rect().topLeft())
        return QRect(top_left, self.edit.size())

    def text(self) -> str:
        return self.edit.toPlainText()

    def finish(self) -> None:
        self.hide()
        self.edit.clear()
        self._min_height = 0

    # -- internals ----------------------------------------------------------

    def _fit_height(self) -> None:
        """Grow the text area to its content, never below the box being edited."""
        metrics = self.edit.fontMetrics()
        line_height = max(metrics.lineSpacing(), 8)
        # documentLayout height accounts for wrapped lines, not just paragraphs.
        wrapped = self.edit.document().documentLayout().documentSize().height()
        lines = max(MIN_LINES, min(int(wrapped / line_height) + 1, MAX_LINES))
        height = max(lines * line_height + 8, self._min_height)
        self.edit.setFixedHeight(int(height))
        self.adjustSize()
        self.setFixedWidth(self.width())

    def _commit(self) -> None:
        text = self.edit.toPlainText().strip()
        if not text:
            self._cancel()
            return
        self.committed.emit(text)

    def _cancel(self) -> None:
        self.cancelled.emit()
