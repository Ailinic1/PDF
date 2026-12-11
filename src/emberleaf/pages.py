"""The pages dock: thumbnails of every page, to pick, drag into a new order and organise."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDockWidget,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QVBoxLayout,
    QWidget,
)

from .document import PdfDocument

#: Longest side of a thumbnail, in pixels.
THUMB_PX = 132
#: Thumbnails rendered per timer tick, so a long document never freezes the window.
THUMBS_PER_TICK = 6
PAGE_ROLE = Qt.ItemDataRole.UserRole

#: What the page menu offers, in order: (action name, label). ``None`` is a separator.
PAGE_ACTIONS: tuple[tuple[str, str] | None, ...] = (
    ("rotate_right", "Rotate right"),
    ("rotate_left", "Rotate left"),
    ("rotate_180", "Rotate 180°"),
    None,
    ("duplicate", "Duplicate"),
    ("move_up", "Move up"),
    ("move_down", "Move down"),
    ("move_first", "Move to start"),
    ("move_last", "Move to end"),
    None,
    ("insert_blank_before", "Insert blank page before"),
    ("insert_blank_after", "Insert blank page after"),
    ("insert_file", "Insert pages from file..."),
    None,
    ("extract", "Extract to new PDF..."),
    ("export_images", "Export as pictures..."),
    ("crop", "Crop..."),
    None,
    ("delete", "Delete"),
)


class PageList(QListWidget):
    """Thumbnails in a column. Dragging one reorders the document."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("pageList")
        self.setViewMode(QListWidget.ViewMode.IconMode)
        self.setFlow(QListWidget.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.setMovement(QListWidget.Movement.Snap)
        self.setIconSize(QSize(THUMB_PX, THUMB_PX))
        self.setGridSize(QSize(THUMB_PX + 22, THUMB_PX + 30))
        self.setSpacing(4)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)


class PagesPanel(QDockWidget):
    """Every page as a thumbnail. Click to go there; drag to reorder; right-click to organise.

    The panel never changes the document itself: it reports what the user asked for
    and the window does it, through the undo stack, then calls :meth:`set_document`
    again so the thumbnails follow.
    """

    #: A page was clicked.
    navigate = Signal(int)
    #: The pages were dragged into this order (a list of old page numbers).
    reorderRequested = Signal(list)
    #: ``(action, pages)``: one of the names in :data:`PAGE_ACTIONS` for these pages.
    actionRequested = Signal(str, list)

    def __init__(self, parent=None):
        super().__init__("Pages", parent)
        self.setObjectName("pagesDock")
        self.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        body = QWidget(self)
        column = QVBoxLayout(body)
        column.setContentsMargins(6, 6, 6, 6)
        column.setSpacing(4)
        self.hint = QLabel("Drag pages to reorder. Right-click for more.", body)
        self.hint.setObjectName("pagesHint")
        self.hint.setWordWrap(True)
        column.addWidget(self.hint)
        self.list = PageList(body)
        column.addWidget(self.list, 1)
        self.setWidget(body)

        self._doc: PdfDocument | None = None
        self._pending: list[int] = []
        self._suppress = False
        self._timer = QTimer(self)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._render_some)

        self.list.itemClicked.connect(self._on_clicked)
        self.list.model().rowsMoved.connect(self._on_rows_moved)
        self.list.customContextMenuRequested.connect(self._on_menu)

    # -- contents -----------------------------------------------------------

    def set_document(self, doc: PdfDocument | None, current: int = 0) -> None:
        """Show ``doc``'s pages (or nothing), rendering thumbnails in the background."""
        self._timer.stop()
        self._suppress = True
        selected = set(self.selected_pages())
        self.list.clear()
        self._doc = doc
        self._pending = []
        if doc is not None:
            placeholder = _blank_icon()
            for pno in range(doc.page_count):
                item = QListWidgetItem(placeholder, str(pno + 1))
                item.setData(PAGE_ROLE, pno)
                item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                    | Qt.ItemFlag.ItemIsDragEnabled
                )
                self.list.addItem(item)
                if pno in selected:
                    item.setSelected(True)
            self._pending = list(range(doc.page_count))
            # Pages near the one in view first.
            self._pending.sort(key=lambda p: abs(p - current))
            self._timer.start()
        self._suppress = False
        self.set_current_page(current)

    def refresh_page(self, pno: int) -> None:
        """Redraw one thumbnail after its page changed."""
        if self._doc is None or not 0 <= pno < self.list.count():
            return
        if pno not in self._pending:
            self._pending.insert(0, pno)
        self._timer.start()

    def set_current_page(self, pno: int) -> None:
        if not 0 <= pno < self.list.count():
            return
        item = self.list.item(pno)
        if not item.isSelected() or len(self.list.selectedItems()) <= 1:
            self._suppress = True
            self.list.setCurrentItem(item)
            self._suppress = False
        self.list.scrollToItem(item)

    def selected_pages(self) -> list[int]:
        """The selected pages, in document order."""
        return sorted(int(item.data(PAGE_ROLE)) for item in self.list.selectedItems())

    def thumbnails_done(self) -> bool:
        return not self._pending

    # -- internals ------------------------------------------------------------

    def _render_some(self) -> None:
        doc = self._doc
        if doc is None or doc.closed:
            self._pending = []
        for _ in range(THUMBS_PER_TICK):
            if not self._pending:
                break
            pno = self._pending.pop(0)
            if pno >= self.list.count() or pno >= doc.page_count:
                continue
            try:
                data, width, height, stride = doc.render_thumbnail(pno, THUMB_PX)
            except Exception:  # pragma: no cover - a broken page keeps its placeholder
                continue
            image = QImage(data, width, height, stride, QImage.Format.Format_RGB888).copy()
            self.list.item(pno).setIcon(QIcon(QPixmap.fromImage(image)))
        if not self._pending:
            self._timer.stop()

    def _on_clicked(self, item: QListWidgetItem) -> None:
        if self._suppress:
            return
        self.navigate.emit(int(item.data(PAGE_ROLE)))

    def _on_rows_moved(self, *_args) -> None:
        if self._suppress:
            return
        order = [int(self.list.item(row).data(PAGE_ROLE)) for row in range(self.list.count())]
        if order != sorted(order):
            self.reorderRequested.emit(order)

    def _on_menu(self, position) -> None:
        item = self.list.itemAt(position)
        if item is None:
            return
        if not item.isSelected():
            self.list.clearSelection()
            item.setSelected(True)
        pages = self.selected_pages()
        menu = page_menu(self, pages, self.actionRequested.emit)
        menu.exec(self.list.viewport().mapToGlobal(position))


def page_menu(parent, pages: list[int], emit) -> QMenu:
    """The organise menu for ``pages``, shared by the pages dock and the canvas."""
    menu = QMenu(parent)
    count = len(pages)
    for entry in PAGE_ACTIONS:
        if entry is None:
            menu.addSeparator()
            continue
        name, label = entry
        if count > 1 and name in ("delete", "duplicate", "extract", "crop"):
            label = f"{label} ({count} pages)"
        action = QAction(label, menu)
        action.setObjectName(f"page_{name}")
        action.triggered.connect(lambda _checked=False, n=name, p=list(pages): emit(n, p))
        menu.addAction(action)
    return menu


def _blank_icon() -> QIcon:
    pixmap = QPixmap(int(THUMB_PX * 0.77), THUMB_PX)
    pixmap.fill(Qt.GlobalColor.white)
    return QIcon(pixmap)
