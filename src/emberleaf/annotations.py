"""The annotations dock: a searchable, page-grouped inspector for all markups."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QEvent, QPoint, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QDockWidget,
    QLabel,
    QLineEdit,
    QMenu,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .document import PdfDocument, pymupdf
from .widgets import swatch_icon

#: Roles used to attach annotation metadata to tree items.
PAGE_ROLE = Qt.ItemDataRole.UserRole
XREF_ROLE = Qt.ItemDataRole.UserRole + 1
Y_ROLE = Qt.ItemDataRole.UserRole + 2
KIND_ROLE = Qt.ItemDataRole.UserRole + 3
SEARCH_ROLE = Qt.ItemDataRole.UserRole + 4

#: Human-readable names for every annotation subtype Emberleaf inspects.
KIND_LABELS: dict[str, str] = {
    "FreeText": "Text box",
    "Highlight": "Highlight",
    "StrikeOut": "Strikethrough",
    "Underline": "Underline",
    "Squiggly": "Squiggly",
    "Redact": "Redaction",
}

#: Filter dropdown options as ``(label, kind)``; empty kind matches every type.
KIND_FILTERS: tuple[tuple[str, str], ...] = (
    ("All types", ""),
    ("Text boxes", "FreeText"),
    ("Highlights", "Highlight"),
    ("Strikethroughs", "StrikeOut"),
    ("Underlines", "Underline"),
    ("Squigglies", "Squiggly"),
    ("Redactions", "Redact"),
)

#: Maximum preview length shown inline in the tree row; full text stays searchable.
_PREVIEW_LIMIT = 80


@dataclass(frozen=True)
class AnnotEntry:
    """One annotation entry displayed in the inspector."""

    pno: int
    xref: int
    kind: str
    label: str
    text: str
    color: tuple[float, float, float]
    y: float
    x: float


def _color_hex(rgb: tuple[float, float, float]) -> str:
    r, g, b = (max(0.0, min(1.0, float(channel))) for channel in rgb)
    return QColor.fromRgbF(r, g, b).name()


def _preview_text(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + "..."


def _reading_sort_key(
    doc: PdfDocument,
    pno: int,
    entry: AnnotEntry,
    anchor_rect: "pymupdf.Rect",
) -> tuple[float, int, float, float, int]:
    """Sort key ordering annotations by multi-column reading order on ``pno``."""
    ey = round(entry.y, 1)
    ex = round(entry.x, 1)
    cols = doc.columns(pno)
    multi = [c for c in cols if c.column_count >= 2]
    if not multi:
        return (ey, -1, ey, ex, entry.xref)
    ay = float(anchor_rect.y0) + min(4.0, max(0.0, float(anchor_rect.height) / 2.0))
    col = doc.column_at(
        pno,
        pymupdf.Point(
            (float(anchor_rect.x0) + float(anchor_rect.x1)) / 2.0,
            ay,
        ),
    )
    if col is None:
        return (ey, -1, ey, ex, entry.xref)
    # Full-width boxes explicitly spanning across a gutter stay at their own y.
    if (
        float(anchor_rect.x0) < col.zone_x0 - 8.0
        or float(anchor_rect.x1) > col.zone_x1 + 8.0
    ):
        return (ey, -1, ey, ex, entry.xref)
    return (round(col.band_top, 1), col.column_index, ey, ex, entry.xref)


def collect_page_annotations(doc: PdfDocument | None, pno: int) -> list[AnnotEntry]:
    """Collect all supported annotations on ``pno``, sorted in reading order."""
    if doc is None or doc.closed or not (0 <= pno < doc.page_count):
        return []

    keyed: list[tuple[tuple[float, int, float, float, int], AnnotEntry]] = []
    for annot in doc.text_annots(pno):
        entry = AnnotEntry(
            pno=pno,
            xref=annot.xref,
            kind="FreeText",
            label=KIND_LABELS["FreeText"],
            text=annot.text,
            color=annot.color,
            y=float(annot.rect.y0),
            x=float(annot.rect.x0),
        )
        keyed.append((_reading_sort_key(doc, pno, entry, annot.rect), entry))

    markups = doc.markup_annots(pno)
    for annot in markups:
        covered = doc.text_in_rects(pno, annot.rects)
        note = annot.content.strip()
        if covered and note and note.lower() != covered.lower():
            text = f"{covered} - {note}"
        else:
            text = covered or note
        anchor = annot.rects[0] if annot.rects else annot.rect
        entry = AnnotEntry(
            pno=pno,
            xref=annot.xref,
            kind=annot.kind,
            label=KIND_LABELS.get(annot.kind, annot.kind),
            text=text,
            color=annot.color,
            y=float(annot.rect.y0),
            x=float(annot.rect.x0),
        )
        keyed.append((_reading_sort_key(doc, pno, entry, anchor), entry))

    for annot in doc.redact_annots(pno):
        covered = doc.text_in_rects(pno, (annot.rect,))
        note = annot.overlay_text.strip() or annot.content.strip()
        if covered and note and note.lower() != covered.lower():
            text = f"{covered} - {note}"
        else:
            text = covered or note or "Area redaction"
        entry = AnnotEntry(
            pno=pno,
            xref=annot.xref,
            kind="Redact",
            label=KIND_LABELS["Redact"],
            text=text,
            color=annot.fill_color,
            y=float(annot.rect.y0),
            x=float(annot.rect.x0),
        )
        keyed.append((_reading_sort_key(doc, pno, entry, annot.rect), entry))

    keyed.sort(key=lambda item: item[0])
    return [entry for _key, entry in keyed]


def collect_annotations(doc: PdfDocument | None) -> list[AnnotEntry]:
    """Collect all supported annotations across every page of ``doc``."""
    if doc is None or doc.closed:
        return []
    found: list[AnnotEntry] = []
    for pno in range(doc.page_count):
        found.extend(collect_page_annotations(doc, pno))
    return found


class AnnotationsPanel(QDockWidget):
    """Lists all document annotations grouped by page with live search filtering."""

    #: ``(pno, xref)`` when the user selects an annotation entry to jump to.
    annotationActivated = Signal(int, int)
    #: ``pno`` when the user clicks a page group header.
    pageActivated = Signal(int)
    #: ``(pno, xref)`` when the user requests deleting an entry from the inspector.
    deleteRequested = Signal(int, int)
    #: ``(pno, xref)`` when the user requests editing a text box from the inspector.
    editRequested = Signal(int, int)

    def __init__(self, parent=None):
        super().__init__("Annotations", parent)
        self.setObjectName("annotationsDock")
        self.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetClosable
        )

        self._has_document = False
        self._entries_by_page: dict[int, list[AnnotEntry]] = {}
        self._page_items: dict[int, QTreeWidgetItem] = {}
        self._entry_items: dict[tuple[int, int], QTreeWidgetItem] = {}
        self._syncing_selection = False

        body = QWidget(self)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        self.filter_box = QLineEdit(body)
        self.filter_box.setObjectName("annotationsFilter")
        self.filter_box.setPlaceholderText("Filter annotations...")
        self.filter_box.setClearButtonEnabled(True)
        self.filter_box.textChanged.connect(self._apply_filter)
        layout.addWidget(self.filter_box)

        self.kind_filter = QComboBox(body)
        self.kind_filter.setObjectName("annotationsKindFilter")
        for label, kind in KIND_FILTERS:
            self.kind_filter.addItem(label, kind)
        self.kind_filter.currentIndexChanged.connect(self._apply_filter)
        layout.addWidget(self.kind_filter)

        self.tree = QTreeWidget(body)
        self.tree.setObjectName("annotationsTree")
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setAnimated(False)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.itemClicked.connect(self._on_item_activated)
        self.tree.itemActivated.connect(self._on_item_activated)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._on_context_menu)
        self.tree.installEventFilter(self)
        layout.addWidget(self.tree, 1)

        self.status = QLabel("No document", body)
        self.status.setObjectName("annotationsStatus")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.setWidget(body)

    # -- population ---------------------------------------------------------

    def set_document(self, doc: PdfDocument | None) -> None:
        """Rebuild the inspector tree from ``doc``."""
        self.tree.clear()
        self._entries_by_page.clear()
        self._page_items.clear()
        self._entry_items.clear()
        self._has_document = doc is not None and not doc.closed
        if not self._has_document or doc is None:
            self.status.setText("No document")
            return

        for pno in range(doc.page_count):
            entries = collect_page_annotations(doc, pno)
            if not entries:
                continue
            self._entries_by_page[pno] = entries
            page_item = self._make_page_item(pno, len(entries))
            self.tree.addTopLevelItem(page_item)
            self._page_items[pno] = page_item
            self._populate_page_item(page_item, entries)
            page_item.setExpanded(True)

        self._apply_filter()

    def refresh_page(self, doc: PdfDocument | None, pno: int) -> None:
        """Update only page ``pno`` in place, preserving order and expansion state."""
        if doc is None or doc.closed:
            self.clear()
            return
        self._has_document = True

        current = self.tree.currentItem()
        selected_key = self._item_key(current) if current is not None else None

        entries = collect_page_annotations(doc, pno)
        for key in [k for k in self._entry_items if k[0] == pno]:
            self._entry_items.pop(key, None)

        existing = self._page_items.get(pno)
        if not entries:
            self._entries_by_page.pop(pno, None)
            if existing is not None:
                index = self.tree.indexOfTopLevelItem(existing)
                if index >= 0:
                    self.tree.takeTopLevelItem(index)
                self._page_items.pop(pno, None)
        else:
            self._entries_by_page[pno] = entries
            if existing is not None:
                expanded = existing.isExpanded()
                existing.takeChildren()
                page_item = existing
            else:
                expanded = True
                page_item = self._make_page_item(pno, len(entries))
                insert_at = sum(1 for other_pno in self._page_items if other_pno < pno)
                self.tree.insertTopLevelItem(insert_at, page_item)
                self._page_items[pno] = page_item
            self._populate_page_item(page_item, entries)
            page_item.setExpanded(expanded)

        self._apply_filter()
        if selected_key is not None and selected_key in self._entry_items:
            self.select_annotation(*selected_key)

    def clear(self) -> None:
        self.tree.clear()
        self._entries_by_page.clear()
        self._page_items.clear()
        self._entry_items.clear()
        self._has_document = False
        self.status.setText("No document")

    # -- queries ------------------------------------------------------------

    def entry_count(self) -> int:
        return len(self._entry_items)

    def visible_entry_count(self) -> int:
        return sum(1 for item in self._entry_items.values() if not item.isHidden())

    def item_for(self, pno: int, xref: int) -> QTreeWidgetItem | None:
        return self._entry_items.get((pno, xref))

    def entries_for_page(self, pno: int) -> list[AnnotEntry]:
        return list(self._entries_by_page.get(pno, ()))

    # -- selection & navigation ---------------------------------------------

    def select_annotation(self, pno: int, xref: int) -> None:
        """Mirror canvas selection into the tree without emitting navigation."""
        self._syncing_selection = True
        try:
            if pno < 0 or xref < 0:
                self.tree.clearSelection()
                self.tree.setCurrentItem(None)
                return
            item = self._entry_items.get((pno, xref))
            if item is None:
                self.tree.clearSelection()
                self.tree.setCurrentItem(None)
                return
            parent = item.parent()
            if parent is not None and not parent.isExpanded():
                parent.setExpanded(True)
            self.tree.setCurrentItem(item)
            if not item.isHidden():
                self.tree.scrollToItem(item)
        finally:
            self._syncing_selection = False

    def _on_item_activated(self, item: QTreeWidgetItem, _column: int = 0) -> None:
        if self._syncing_selection or item is None:
            return
        page = item.data(0, PAGE_ROLE)
        if page is None:
            return
        xref = item.data(0, XREF_ROLE)
        if xref is None:
            self.pageActivated.emit(int(page))
            return
        self.annotationActivated.emit(int(page), int(xref))

    def eventFilter(self, watched, event) -> bool:
        if watched is self.tree and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
                key = self._item_key(self.tree.currentItem())
                if key is not None:
                    self.deleteRequested.emit(key[0], key[1])
                    return True
        return super().eventFilter(watched, event)

    def _on_context_menu(self, point: QPoint) -> None:
        item = self.tree.itemAt(point)
        if item is None:
            return
        page = item.data(0, PAGE_ROLE)
        if page is None:
            return
        xref = item.data(0, XREF_ROLE)
        menu = QMenu(self)
        if xref is None:
            menu.addAction(f"Go to page {int(page) + 1}").triggered.connect(
                lambda _checked=False, pno=int(page): self.pageActivated.emit(pno)
            )
            menu.addSeparator()
            menu.addAction("Expand all").triggered.connect(self.tree.expandAll)
            menu.addAction("Collapse all").triggered.connect(self.tree.collapseAll)
        else:
            pno, axref = int(page), int(xref)
            kind = item.data(0, KIND_ROLE)
            menu.addAction("Jump to annotation").triggered.connect(
                lambda _checked=False, p=pno, x=axref: self.annotationActivated.emit(p, x)
            )
            if kind == "FreeText":
                menu.addAction("Edit text box").triggered.connect(
                    lambda _checked=False, p=pno, x=axref: self.editRequested.emit(p, x)
                )
            menu.addSeparator()
            menu.addAction("Delete annotation").triggered.connect(
                lambda _checked=False, p=pno, x=axref: self.deleteRequested.emit(p, x)
            )
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        menu.popup(self.tree.viewport().mapToGlobal(point))

    # -- filtering ----------------------------------------------------------

    def _apply_filter(self, *_args) -> None:
        needle = self.filter_box.text().strip().lower()
        wanted_kind = str(self.kind_filter.currentData() or "")
        filtering = bool(needle or wanted_kind)

        total_annots = 0
        matched_annots = 0
        total_pages = 0

        for pno in sorted(self._page_items):
            page_item = self._page_items[pno]
            page_total = page_item.childCount()
            total_annots += page_total
            if page_total:
                total_pages += 1

            page_matched = 0
            for index in range(page_total):
                child = page_item.child(index)
                kind = str(child.data(0, KIND_ROLE) or "")
                haystack = str(child.data(0, SEARCH_ROLE) or "")
                visible = (not wanted_kind or kind == wanted_kind) and (
                    not needle or needle in haystack
                )
                child.setHidden(not visible)
                if visible:
                    page_matched += 1

            matched_annots += page_matched
            page_item.setHidden(page_matched == 0)
            if filtering:
                page_item.setText(0, f"Page {pno + 1} ({page_matched} of {page_total})")
            else:
                page_item.setText(0, f"Page {pno + 1} ({page_total})")

        if not self._has_document:
            self.status.setText("No document")
        elif total_annots == 0:
            self.status.setText("No annotations in this document")
        elif filtering:
            if matched_annots == 0:
                self.status.setText("No matching annotations")
            else:
                noun = "annotation" if total_annots == 1 else "annotations"
                self.status.setText(f"Showing {matched_annots} of {total_annots} {noun}")
        else:
            ann_noun = "annotation" if total_annots == 1 else "annotations"
            page_noun = "page" if total_pages == 1 else "pages"
            self.status.setText(f"{total_annots} {ann_noun} on {total_pages} {page_noun}")

    # -- item builders ------------------------------------------------------

    def _make_page_item(self, pno: int, count: int) -> QTreeWidgetItem:
        item = QTreeWidgetItem([f"Page {pno + 1} ({count})"])
        item.setData(0, PAGE_ROLE, pno)
        item.setData(0, XREF_ROLE, None)
        font = item.font(0)
        font.setBold(True)
        item.setFont(0, font)
        return item

    def _populate_page_item(
        self, page_item: QTreeWidgetItem, entries: list[AnnotEntry]
    ) -> None:
        for entry in entries:
            preview = _preview_text(entry.text)
            title = f"{entry.label}: {preview}" if preview else entry.label
            child = QTreeWidgetItem([title])
            child.setIcon(0, swatch_icon(_color_hex(entry.color), 12))
            child.setData(0, PAGE_ROLE, entry.pno)
            child.setData(0, XREF_ROLE, entry.xref)
            child.setData(0, Y_ROLE, entry.y)
            child.setData(0, KIND_ROLE, entry.kind)
            search_blob = " ".join(
                part
                for part in (
                    entry.label,
                    entry.kind,
                    entry.text,
                    f"page {entry.pno + 1}",
                )
                if part
            ).lower()
            child.setData(0, SEARCH_ROLE, search_blob)
            tooltip = (
                f"{entry.label} - Page {entry.pno + 1}\n{entry.text}"
                if entry.text.strip()
                else f"{entry.label} - Page {entry.pno + 1}"
            )
            child.setToolTip(0, tooltip)
            page_item.addChild(child)
            self._entry_items[(entry.pno, entry.xref)] = child

    @staticmethod
    def _item_key(item: QTreeWidgetItem | None) -> tuple[int, int] | None:
        if item is None:
            return None
        page = item.data(0, PAGE_ROLE)
        xref = item.data(0, XREF_ROLE)
        if page is None or xref is None:
            return None
        return (int(page), int(xref))
