"""One open document per tab.

A :class:`DocumentTab` owns everything that belongs to a single document - the PDF
itself, its canvas, its rasteriser, its undo history and its chapter scan - so opening a
second file cannot disturb the first. The window keeps only what is genuinely shared:
the toolbars, the chapters dock and the status bar, all of which follow whichever tab is
in front.
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QLabel,
    QStackedLayout,
    QTabBar,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .commands import UndoStack
from .document import PdfDocument
from .outline import Chapter, ChapterFinder
from .render import PageRenderer
from .viewer import PdfView

log = logging.getLogger(__name__)

#: Page-bitmap budget for the tab you are looking at, and for the ones you are not.
#: Background tabs keep enough to come back instantly without holding a cache each.
ACTIVE_CACHE_BYTES = 160 * 1024 * 1024
BACKGROUND_CACHE_BYTES = 24 * 1024 * 1024

#: Size of the cross on each tab's close button, in pixels.
CLOSE_ICON_PX = 12


def close_icon(color: str) -> QIcon:
    """A small cross, drawn rather than shipped so it follows the theme."""
    pixmap = QPixmap(CLOSE_ICON_PX, CLOSE_ICON_PX)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color))
    pen.setWidthF(1.6)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    inset = 3
    far = CLOSE_ICON_PX - inset
    painter.drawLine(inset, inset, far, far)
    painter.drawLine(far, inset, inset, far)
    painter.end()
    return QIcon(pixmap)


class DocumentTab(QWidget):
    """One open PDF: its canvas, renderer, undo stack and chapter scan."""

    def __init__(self, doc: PdfDocument, parent: QWidget | None = None):
        super().__init__(parent)
        self.doc = doc
        self.renderer = PageRenderer(self, cache_bytes=BACKGROUND_CACHE_BYTES)
        self.view = PdfView(self)
        self.undo_stack = UndoStack(self)
        self.chapter_finder = ChapterFinder(self)
        self.chapters: list[Chapter] = []
        self.chapters_source = "loading"
        #: Page and zoom are restored the first time the tab is shown: a hidden
        #: canvas has no real size to fit to.
        self.restored = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view)

        self.renderer.set_document(doc)
        self.view.set_document(doc, self.renderer)

    # -- identity -----------------------------------------------------------

    @property
    def path(self) -> Path | None:
        return self.doc.path if self.doc is not None else None

    @property
    def title(self) -> str:
        """Tab label: the file name, marked when there is something unsaved."""
        name = self.doc.display_name if self.doc is not None else "Untitled"
        return f"*{name}" if self.doc is not None and self.doc.dirty else name

    @property
    def dirty(self) -> bool:
        return self.doc is not None and self.doc.dirty

    # -- lifecycle ----------------------------------------------------------

    def set_active(self, active: bool) -> None:
        """Give the visible tab the page cache; leave the others a small one."""
        self.renderer.set_cache_bytes(
            ACTIVE_CACHE_BYTES if active else BACKGROUND_CACHE_BYTES
        )

    def shutdown(self) -> None:
        """Stop this tab's threads and close its document."""
        self.view.cancel_text()
        self.chapter_finder.shutdown()
        self.renderer.shutdown()
        if self.doc is not None:
            self.doc.close()
            self.doc = None


class DocumentTabs(QTabWidget):
    """The tab strip, plus the placeholder shown when nothing is open."""

    #: The user asked to close a tab; the window decides whether it may.
    closeRequested = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("documentTabs")
        self.setDocumentMode(True)
        self.setMovable(True)
        self.setTabsClosable(True)
        self.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.setUsesScrollButtons(True)
        # Qt's own close button is drawn by the style and disappears under a
        # stylesheet, so each tab gets one Emberleaf draws itself.
        self.setTabsClosable(False)
        self._close_color = "#c9a980"
        self.tabCloseRequested.connect(self.closeRequested)
        self.tabBar().setChangeCurrentOnDrag(True)
        # Middle-click closes, the way every other tabbed application behaves.
        self.tabBar().setMouseTracking(True)
        self.tabBar().installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.tabBar() and event.type() == event.Type.MouseButtonRelease:
            if event.button() == Qt.MouseButton.MiddleButton:
                index = self.tabBar().tabAt(event.position().toPoint())
                if index >= 0:
                    self.closeRequested.emit(index)
                    return True
        return super().eventFilter(watched, event)

    # -- access -------------------------------------------------------------

    def current_tab(self) -> DocumentTab | None:
        widget = self.currentWidget()
        return widget if isinstance(widget, DocumentTab) else None

    def tab_at(self, index: int) -> DocumentTab | None:
        widget = self.widget(index)
        return widget if isinstance(widget, DocumentTab) else None

    def tabs(self) -> list[DocumentTab]:
        found = [self.tab_at(index) for index in range(self.count())]
        return [tab for tab in found if tab is not None]

    def find_path(self, path: Path) -> int:
        """Index of the tab already showing ``path``, or -1."""
        target = Path(path).expanduser().resolve()
        for index, tab in enumerate(self.tabs()):
            if tab.path is not None and tab.path == target:
                return index
        return -1

    def add_document(self, tab: DocumentTab) -> int:
        index = self.addTab(tab, tab.title)
        self.setTabToolTip(index, str(tab.path or tab.title))
        self.tabBar().setTabButton(
            index, QTabBar.ButtonPosition.RightSide, self._close_button(tab)
        )
        return index

    def _close_button(self, tab: DocumentTab) -> QToolButton:
        button = QToolButton(self)
        button.setObjectName("tabClose")
        button.setAutoRaise(True)
        button.setCursor(Qt.CursorShape.ArrowCursor)
        button.setIcon(close_icon(self._close_color))
        button.setIconSize(QSize(CLOSE_ICON_PX, CLOSE_ICON_PX))
        button.setFixedSize(QSize(CLOSE_ICON_PX + 6, CLOSE_ICON_PX + 6))
        button.setToolTip("Close this document")
        # Look the tab up by widget: closing or dragging tabs renumbers them.
        button.clicked.connect(lambda: self.closeRequested.emit(self.indexOf(tab)))
        return button

    def set_colors(self, colors: dict[str, str]) -> None:
        """Re-draw the close crosses when the theme changes."""
        self._close_color = colors.get("text_dim", self._close_color)
        for index in range(self.count()):
            button = self.tabBar().tabButton(index, QTabBar.ButtonPosition.RightSide)
            if isinstance(button, QToolButton):
                button.setIcon(close_icon(self._close_color))

    def refresh_title(self, tab: DocumentTab) -> None:
        index = self.indexOf(tab)
        if index >= 0:
            self.setTabText(index, tab.title)
            self.setTabToolTip(index, str(tab.path or tab.title))

    def step(self, delta: int) -> None:
        """Move to the next or previous tab, wrapping around."""
        if self.count() > 1:
            self.setCurrentIndex((self.currentIndex() + delta) % self.count())


class EmptyState(QWidget):
    """What the window shows when every tab has been closed."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("emptyState")
        label = QLabel(
            "No document open\n\nCtrl+O to open a PDF, or drop one here", self
        )
        label.setObjectName("emptyStateLabel")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout = QVBoxLayout(self)
        layout.addWidget(label)


class Workspace(QWidget):
    """Swaps between the tab strip and the empty state."""

    def __init__(self, tabs: DocumentTabs, parent: QWidget | None = None):
        super().__init__(parent)
        self.tabs = tabs
        self.empty = EmptyState(self)
        self._layout = QStackedLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.addWidget(self.empty)
        self._layout.addWidget(tabs)
        self.refresh()

    def refresh(self) -> None:
        self._layout.setCurrentWidget(self.tabs if self.tabs.count() else self.empty)
