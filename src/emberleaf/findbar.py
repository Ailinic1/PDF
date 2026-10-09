"""The find bar: a slim strip over the pages that Ctrl+F opens."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QToolButton,
    QWidget,
)

#: Pause after the last keystroke before searching, so typing a word is one search.
TYPING_PAUSE_MS = 180


class FindBar(QWidget):
    """Query box, match counter, previous/next and a match-case switch.

    The bar only asks; :class:`~emberleaf.mainwindow.MainWindow` runs the search
    against whichever tab is in front and reports back through :meth:`set_status`.
    """

    #: ``(query, match case)`` once typing has paused, or the case switch changed.
    searchRequested = Signal(str, bool)
    nextRequested = Signal()
    previousRequested = Signal()
    closed = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("findBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(6)

        self.field = QLineEdit(self)
        self.field.setObjectName("findField")
        self.field.setPlaceholderText("Find in document...")
        self.field.setClearButtonEnabled(True)
        self.field.setMinimumWidth(260)
        self.field.textChanged.connect(self._on_text_changed)
        self.field.installEventFilter(self)
        layout.addWidget(self.field)

        self.previous_button = self._button("Previous", "Previous match (Shift+Enter, Shift+F3)")
        self.previous_button.clicked.connect(self.previousRequested)
        layout.addWidget(self.previous_button)

        self.next_button = self._button("Next", "Next match (Enter, F3)")
        self.next_button.clicked.connect(self.nextRequested)
        layout.addWidget(self.next_button)

        # A toggle rather than a checkbox, so it lights up like the armed tool does.
        self.case_box = self._button("Match case", "Only find text in the same case")
        self.case_box.setObjectName("findCase")
        self.case_box.setCheckable(True)
        self.case_box.toggled.connect(self._search_now)
        layout.addWidget(self.case_box)

        self.status = QLabel("", self)
        self.status.setObjectName("findStatus")
        layout.addWidget(self.status, 1)

        close = self._button("Close", "Close the find bar (Esc)")
        close.clicked.connect(self.close_bar)
        layout.addWidget(close)

        self._pause = QTimer(self)
        self._pause.setSingleShot(True)
        self._pause.setInterval(TYPING_PAUSE_MS)
        self._pause.timeout.connect(self._search_now)

        self.hide()

    def _button(self, text: str, tip: str) -> QToolButton:
        button = QToolButton(self)
        button.setText(text)
        button.setToolTip(tip)
        button.setAutoRaise(True)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return button

    # -- state --------------------------------------------------------------

    @property
    def query(self) -> str:
        return self.field.text()

    @property
    def match_case(self) -> bool:
        return self.case_box.isChecked()

    @property
    def active(self) -> bool:
        """Open, with something to look for."""
        return self.isVisible() and bool(self.query.strip())

    def open_bar(self) -> None:
        """Show the bar with its text selected, ready to type over."""
        self.show()
        self.field.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.field.selectAll()

    def close_bar(self) -> None:
        self._pause.stop()
        self.hide()
        self.closed.emit()

    def set_status(self, text: str, failed: bool = False) -> None:
        self.status.setText(text)
        # Read by the stylesheet, which tints a fruitless search.
        self.field.setProperty("failed", failed)
        self.field.style().unpolish(self.field)
        self.field.style().polish(self.field)

    # -- input --------------------------------------------------------------

    def _on_text_changed(self, _text: str) -> None:
        self._pause.start()

    def _search_now(self) -> None:
        self._pause.stop()
        self.searchRequested.emit(self.query, self.match_case)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.field and event.type() == event.Type.KeyPress:
            key = event.key()
            if key == Qt.Key.Key_Escape:
                self.close_bar()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if self._pause.isActive():
                    # Enter straight after typing searches first; the window then
                    # lands on the first match by itself.
                    self._search_now()
                elif event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self.previousRequested.emit()
                else:
                    self.nextRequested.emit()
                return True
        return super().eventFilter(watched, event)
