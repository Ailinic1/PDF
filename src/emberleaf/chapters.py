"""The chapters dock: a navigable tree of the document's sections."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDockWidget,
    QLabel,
    QLineEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .outline import Chapter

#: Roles used to stash a chapter's destination on its tree item.
PAGE_ROLE = Qt.ItemDataRole.UserRole
Y_ROLE = Qt.ItemDataRole.UserRole + 1

_SOURCE_LABELS = {
    "outline": "Document outline",
    "detected": "Detected headings",
    "none": "No chapters found",
}


class ChaptersPanel(QDockWidget):
    """Lists the document's chapters and navigates to them."""

    #: ``(page, y)``; ``y`` is -1 when the entry has no vertical position.
    navigate = Signal(int, float)

    def __init__(self, parent=None):
        super().__init__("Chapters", parent)
        self.setObjectName("chaptersDock")
        self.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetClosable
        )

        self._chapters: list[Chapter] = []
        self._items: list[QTreeWidgetItem] = []
        self._current: QTreeWidgetItem | None = None

        body = QWidget(self)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        self.filter_box = QLineEdit(body)
        self.filter_box.setObjectName("chapterFilter")
        self.filter_box.setPlaceholderText("Filter chapters...")
        self.filter_box.setClearButtonEnabled(True)
        self.filter_box.textChanged.connect(self._apply_filter)
        layout.addWidget(self.filter_box)

        self.tree = QTreeWidget(body)
        self.tree.setObjectName("chapterTree")
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setAnimated(False)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.itemClicked.connect(self._on_item_activated)
        self.tree.itemActivated.connect(self._on_item_activated)
        layout.addWidget(self.tree, 1)

        self.status = QLabel("No document", body)
        self.status.setObjectName("chapterStatus")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.setWidget(body)

    # -- population ---------------------------------------------------------

    def set_loading(self) -> None:
        self.tree.clear()
        self._items = []
        self._chapters = []
        self._current = None
        self.status.setText("Looking for chapters...")

    def set_chapters(self, chapters: list[Chapter], source: str) -> None:
        self.tree.clear()
        self._items = []
        self._current = None
        self._chapters = list(chapters)

        # Nest by level, tolerating outlines that skip a level or start deep.
        stack: list[tuple[int, QTreeWidgetItem]] = []
        for chapter in self._chapters:
            while stack and stack[-1][0] >= chapter.level:
                stack.pop()
            parent = stack[-1][1] if stack else None
            item = QTreeWidgetItem([chapter.title])
            item.setData(0, PAGE_ROLE, chapter.page)
            item.setData(0, Y_ROLE, -1.0 if chapter.y is None else float(chapter.y))
            item.setToolTip(0, f"{chapter.title}\nPage {chapter.page + 1}")
            if parent is None:
                self.tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
            stack.append((chapter.level, item))
            self._items.append(item)

        self.tree.expandAll()
        label = _SOURCE_LABELS.get(source, source)
        if self._chapters:
            count = len(self._chapters)
            self.status.setText(f"{label} - {count} entr{'y' if count == 1 else 'ies'}")
        else:
            self.status.setText(
                "No chapters found - this PDF has no outline and no headings "
                "that stand out from its body text."
            )
        self._apply_filter(self.filter_box.text())

    def clear(self) -> None:
        self.tree.clear()
        self._items = []
        self._chapters = []
        self._current = None
        self.status.setText("No document")

    # -- navigation ---------------------------------------------------------

    def _on_item_activated(self, item: QTreeWidgetItem, _column: int = 0) -> None:
        page = item.data(0, PAGE_ROLE)
        if page is None:
            return
        self.navigate.emit(int(page), float(item.data(0, Y_ROLE)))

    def set_current_page(self, pno: int) -> None:
        """Highlight the last chapter that starts at or before ``pno``."""
        best: QTreeWidgetItem | None = None
        for chapter, item in zip(self._chapters, self._items):
            if chapter.page <= pno:
                best = item
            else:
                break
        if best is self._current:
            return
        self._current = best
        self.tree.setCurrentItem(best)
        if best is not None:
            self.tree.scrollToItem(best)

    # -- filtering ----------------------------------------------------------

    def _apply_filter(self, text: str) -> None:
        needle = text.strip().lower()
        if not needle:
            for item in self._items:
                item.setHidden(False)
            return
        # Show a match plus every ancestor, so matches keep their context.
        for item in self._items:
            item.setHidden(True)
        for item in self._items:
            if needle in item.text(0).lower():
                node: QTreeWidgetItem | None = item
                while node is not None:
                    node.setHidden(False)
                    node = node.parent()
