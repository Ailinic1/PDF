"""The page thumbnails dock: miniature page previews and page-organisation controls."""

from __future__ import annotations

import json
import logging
from collections import OrderedDict
from collections.abc import Sequence

from PySide6.QtCore import (
    QByteArray,
    QItemSelectionModel,
    QMimeData,
    QObject,
    QPoint,
    QRect,
    QRectF,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .document import PdfDocument
from .icons import tool_icon
from .printing import parse_page_ranges
from .theme import DARK

log = logging.getLogger(__name__)

#: Item data roles attached to each thumbnail row.
PAGE_ROLE = Qt.ItemDataRole.UserRole
SIZE_ROLE = Qt.ItemDataRole.UserRole + 1

#: Internal drag-and-drop MIME type carrying JSON-encoded 0-based page indices.
THUMB_MIME = "application/x-emberleaf-pages"

#: Logical dimensions of each thumbnail tile and its page-preview box.
THUMB_MAX_W = 136
THUMB_MAX_H = 148
THUMB_TILE_H = 186
THUMB_FOOTER_H = 22
THUMB_CACHE_BYTES = 24 * 1024 * 1024
THUMB_PREFETCH = 4

#: Standard blank-page paper presets ``(label, (width_pt, height_pt) | None)``.
BLANK_PAGE_SIZES: tuple[tuple[str, tuple[float, float] | None], ...] = (
    ("Match reference page", None),
    ("A4 (210 \u00d7 297 mm)", (595.0, 842.0)),
    ("Letter (8.5 \u00d7 11 in)", (612.0, 792.0)),
    ("Legal (8.5 \u00d7 14 in)", (612.0, 1008.0)),
    ("A5 (148 \u00d7 210 mm)", (420.0, 595.0)),
    ("A3 (297 \u00d7 420 mm)", (842.0, 1191.0)),
)


def _fitted_preview_rect(box: QRectF, page_w: float, page_h: float) -> QRectF:
    """Fit ``(page_w, page_h)`` inside ``box`` preserving exact aspect ratio."""
    pw = max(float(page_w), 1.0)
    ph = max(float(page_h), 1.0)
    scale = min(box.width() / pw, box.height() / ph)
    w = max(8.0, pw * scale)
    h = max(8.0, ph * scale)
    x = box.left() + (box.width() - w) / 2.0
    y = box.top() + (box.height() - h) / 2.0
    return QRectF(x, y, w, h)


class _ThumbnailTask(QRunnable):
    def __init__(
        self,
        sink: "ThumbnailRenderer",
        doc: PdfDocument,
        pno: int,
        page_size: tuple[float, float],
        dpr: float,
        gen: int,
    ) -> None:
        super().__init__()
        self._sink = sink
        self._doc = doc
        self._pno = pno
        self._page_size = page_size
        self._dpr = max(1.0, float(dpr))
        self._gen = gen

    def run(self) -> None:  # pragma: no cover - worker thread
        try:
            if self._doc.closed or not (0 <= self._pno < self._doc.page_count):
                self._sink.thumbnailFailed.emit(self._pno, self._gen)
                return
            pw, ph = self._page_size
            zoom = min(
                (THUMB_MAX_W * self._dpr) / max(float(pw), 1.0),
                (THUMB_MAX_H * self._dpr) / max(float(ph), 1.0),
            )
            zoom = max(0.05, min(2.0, zoom))
            samples, width, height, stride = self._doc.render(self._pno, zoom)
            image = QImage(samples, width, height, stride, QImage.Format.Format_RGB888).copy()
            image.setDevicePixelRatio(self._dpr)
        except Exception as exc:
            log.debug("thumbnail render failed for page %s: %s", self._pno, exc)
            self._sink.thumbnailFailed.emit(self._pno, self._gen)
            return
        self._sink.thumbnailRendered.emit(self._pno, self._gen, image)


class ThumbnailRenderer(QObject):
    """Single-worker asynchronous thumbnail rasteriser with an LRU bitmap cache."""

    thumbnailRendered = Signal(int, int, QImage)
    thumbnailFailed = Signal(int, int)
    thumbnailReady = Signal(int)

    def __init__(self, parent: QObject | None = None, cache_bytes: int = THUMB_CACHE_BYTES) -> None:
        super().__init__(parent)
        self._doc: PdfDocument | None = None
        self._cache: OrderedDict[int, QImage] = OrderedDict()
        self._bytes = 0
        self._cache_bytes = max(int(cache_bytes), 1)
        self._pending: set[int] = set()
        self._generation = 0
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self.thumbnailRendered.connect(self._on_rendered)
        self.thumbnailFailed.connect(self._on_failed)

    def set_document(self, doc: PdfDocument | None) -> None:
        self._doc = doc
        self.invalidate()

    def invalidate(self, pno: int | None = None) -> None:
        self._generation += 1
        self._pending.clear()
        if pno is None:
            self._cache.clear()
            self._bytes = 0
            return
        image = self._cache.pop(pno, None)
        if image is not None:
            self._bytes -= image.sizeInBytes()

    def release_document(self, doc: PdfDocument | None) -> None:
        """Stop any in-flight thumbnail work referencing ``doc`` before it closes."""
        if doc is None or self._doc is not doc:
            return
        self._generation += 1
        self._pending.clear()
        self._pool.clear()
        self._pool.waitForDone(2000)
        self._cache.clear()
        self._bytes = 0
        self._doc = None

    def shutdown(self) -> None:
        self._generation += 1
        self._pending.clear()
        self._pool.clear()
        self._pool.waitForDone(2000)
        self._cache.clear()
        self._bytes = 0
        self._doc = None

    def get(self, pno: int) -> QImage | None:
        image = self._cache.get(pno)
        if image is not None:
            self._cache.move_to_end(pno)
        return image

    def request(self, pno: int, page_size: tuple[float, float], dpr: float = 1.0) -> None:
        if self._doc is None or self._doc.closed:
            return
        if pno in self._cache or pno in self._pending:
            return
        self._pending.add(pno)
        self._pool.start(
            _ThumbnailTask(self, self._doc, pno, page_size, dpr, self._generation)
        )

    def _on_rendered(self, pno: int, generation: int, image: QImage) -> None:
        self._pending.discard(pno)
        if generation != self._generation:
            return
        existing = self._cache.pop(pno, None)
        if existing is not None:
            self._bytes -= existing.sizeInBytes()
        self._cache[pno] = image
        self._bytes += image.sizeInBytes()
        self._cache.move_to_end(pno)
        self._trim(protect=pno)
        self.thumbnailReady.emit(pno)

    def _on_failed(self, pno: int, _generation: int) -> None:
        self._pending.discard(pno)

    def _trim(self, protect: int) -> None:
        while self._bytes > self._cache_bytes and len(self._cache) > 1:
            key, image = next(iter(self._cache.items()))
            if key == protect:
                break
            self._cache.pop(key)
            self._bytes -= image.sizeInBytes()


class ThumbnailDelegate(QStyledItemDelegate):
    """Paints miniature page previews with crisp borders and 1-based page numbers."""

    def __init__(self, panel: "ThumbnailsPanel", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._panel = panel

    def sizeHint(self, option, index) -> QSize:  # noqa: ARG002
        width = max(option.rect.width(), THUMB_MAX_W + 24)
        return QSize(width, THUMB_TILE_H)

    def paint(self, painter: QPainter, option, index) -> None:
        pno = index.data(PAGE_ROLE)
        if pno is None:
            return
        pno = int(pno)
        page_size = index.data(SIZE_ROLE) or (595.0, 842.0)
        colors = self._panel.colors

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        card = option.rect.adjusted(4, 3, -4, -3)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        is_current = pno == self._panel.current_page

        if selected:
            painter.fillRect(card, QColor(colors["accent_dim"]))
            painter.setPen(QPen(QColor(colors["accent"]), 1))
            painter.drawRect(card.adjusted(0, 0, -1, -1))
        elif hovered:
            painter.fillRect(card, QColor(colors["hover"]))
            painter.setPen(QPen(QColor(colors["border"]), 1))
            painter.drawRect(card.adjusted(0, 0, -1, -1))
        elif is_current:
            painter.setPen(QPen(QColor(colors["accent"]), 1))
            painter.drawRect(card.adjusted(0, 0, -1, -1))

        preview_area = QRectF(
            card.left() + 8,
            card.top() + 8,
            max(16, card.width() - 16),
            max(16, card.height() - THUMB_FOOTER_H - 12),
        )
        # Keep the miniature preview bounded to THUMB_MAX_W x THUMB_MAX_H so wide docks
        # do not stretch low-res thumbnails.
        if preview_area.width() > THUMB_MAX_W:
            inset = (preview_area.width() - THUMB_MAX_W) / 2.0
            preview_area = preview_area.adjusted(inset, 0, -inset, 0)
        if preview_area.height() > THUMB_MAX_H:
            inset = (preview_area.height() - THUMB_MAX_H) / 2.0
            preview_area = preview_area.adjusted(0, inset, 0, -inset)

        paper = _fitted_preview_rect(preview_area, page_size[0], page_size[1])
        painter.fillRect(paper, QColor(colors["page"]))

        image = self._panel.renderer.get(pno)
        if image is not None:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawImage(paper, image)
        elif self._panel.isVisible():
            dpr = self._panel.devicePixelRatioF() if hasattr(self._panel, "devicePixelRatioF") else 1.0
            self._panel.renderer.request(pno, page_size, dpr)

        border_color = colors["accent"] if (selected or is_current) else colors["page_edge"]
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        painter.setPen(QPen(QColor(border_color), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(paper)

        footer = QRect(
            card.left() + 4,
            card.bottom() - THUMB_FOOTER_H,
            card.width() - 8,
            THUMB_FOOTER_H,
        )
        font = QFont(option.font)
        font.setPixelSize(11)
        font.setBold(selected or is_current)
        painter.setFont(font)
        painter.setPen(QColor(colors["text"] if (selected or is_current) else colors["text_dim"]))
        painter.drawText(footer, Qt.AlignmentFlag.AlignCenter, str(pno + 1))

        painter.restore()


class ThumbnailListWidget(QListWidget):
    """Multi-select thumbnail list with custom gap-based drag-to-reorder."""

    pagesMoved = Signal(list, int)
    externalPdfDropped = Signal(list, int)
    deleteShortcutPressed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("thumbnailsList")
        self.setViewMode(QListView.ViewMode.ListMode)
        self.setFlow(QListView.Flow.TopToBottom)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDropIndicatorShown(False)
        self.setUniformItemSizes(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self._drop_gap: int | None = None
        self.accent_color = DARK["accent"]

    def selected_pages(self) -> list[int]:
        pages: list[int] = []
        for item in self.selectedItems():
            pno = item.data(PAGE_ROLE)
            if pno is not None:
                pages.append(int(pno))
        return sorted(set(pages))

    def drop_gap_for_pos(self, pos: QPoint) -> int:
        """Compute insertion gap ``0..count`` for viewport position ``pos``."""
        total = self.count()
        if total == 0:
            return 0
        y = pos.y()
        for row in range(total):
            rect = self.visualItemRect(self.item(row))
            if not rect.isValid():
                continue
            if y < rect.center().y():
                return row
        return total

    def mimeTypes(self) -> list[str]:
        return [THUMB_MIME, "text/uri-list"]

    def mimeData(self, items: list[QListWidgetItem]) -> QMimeData:
        mime = QMimeData()
        pages = sorted(
            {int(item.data(PAGE_ROLE)) for item in items if item.data(PAGE_ROLE) is not None}
        )
        mime.setData(THUMB_MIME, QByteArray(json.dumps(pages).encode("utf-8")))
        return mime

    def _pdf_urls_from_mime(self, mime: QMimeData) -> list[str]:
        if not mime.hasUrls():
            return []
        paths: list[str] = []
        for url in mime.urls():
            local = url.toLocalFile()
            if local and local.lower().endswith(".pdf"):
                paths.append(local)
        return paths

    def dragEnterEvent(self, event) -> None:
        mime = event.mimeData()
        if mime.hasFormat(THUMB_MIME):
            self._drop_gap = self.drop_gap_for_pos(event.position().toPoint())
            self.viewport().update()
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        if self._pdf_urls_from_mime(mime):
            self._drop_gap = self.drop_gap_for_pos(event.position().toPoint())
            self.viewport().update()
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:
        mime = event.mimeData()
        if mime.hasFormat(THUMB_MIME):
            self._drop_gap = self.drop_gap_for_pos(event.position().toPoint())
            self.viewport().update()
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        if self._pdf_urls_from_mime(mime):
            self._drop_gap = self.drop_gap_for_pos(event.position().toPoint())
            self.viewport().update()
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._drop_gap = None
        self.viewport().update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        mime = event.mimeData()
        gap = self.drop_gap_for_pos(event.position().toPoint())
        self._drop_gap = None
        self.viewport().update()

        if mime.hasFormat(THUMB_MIME):
            raw = bytes(mime.data(THUMB_MIME)).decode("utf-8", errors="ignore")
            try:
                pages = [int(p) for p in json.loads(raw)]
            except (TypeError, ValueError):
                pages = []
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            if pages:
                self.pagesMoved.emit(sorted(set(pages)), gap)
            return

        pdf_paths = self._pdf_urls_from_mime(mime)
        if pdf_paths:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.externalPdfDropped.emit(pdf_paths, gap)
            return

        event.ignore()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._drop_gap is None or self.count() == 0:
            return
        gap = max(0, min(self._drop_gap, self.count()))
        if gap < self.count():
            rect = self.visualItemRect(self.item(gap))
            y = max(1, rect.top())
        else:
            rect = self.visualItemRect(self.item(self.count() - 1))
            y = min(self.viewport().height() - 2, rect.bottom())
        painter = QPainter(self.viewport())
        painter.fillRect(QRect(6, y - 1, max(0, self.viewport().width() - 12), 3), QColor(self.accent_color))
        painter.end()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            if self.selected_pages():
                self.deleteShortcutPressed.emit()
                event.accept()
                return
        super().keyPressEvent(event)


class InsertBlankPageDialog(QDialog):
    """Choose where to insert a blank page and what paper size to use."""

    def __init__(self, page_count: int, anchor_page: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Insert Blank Page")
        self.setObjectName("insertBlankPageDialog")
        self.setMinimumWidth(320)

        safe_anchor = max(0, min(int(anchor_page), max(0, page_count - 1)))

        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(8)

        self.position_box = QComboBox(self)
        if page_count > 0:
            self.position_box.addItem(f"After page {safe_anchor + 1}", safe_anchor + 1)
            self.position_box.addItem(f"Before page {safe_anchor + 1}", safe_anchor)
            self.position_box.addItem("At beginning (page 1)", 0)
            self.position_box.addItem(f"At end (after page {page_count})", page_count)
        else:
            self.position_box.addItem("Page 1", 0)
        form.addRow("Position:", self.position_box)

        self.size_box = QComboBox(self)
        for label, dims in BLANK_PAGE_SIZES:
            self.size_box.addItem(label, dims)
        self.size_box.currentIndexChanged.connect(self._update_orientation_enabled)
        form.addRow("Page size:", self.size_box)

        self.orientation_box = QComboBox(self)
        self.orientation_box.addItem("Portrait", "portrait")
        self.orientation_box.addItem("Landscape", "landscape")
        form.addRow("Orientation:", self.orientation_box)

        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("Insert")
            ok_btn.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._update_orientation_enabled()

    def _update_orientation_enabled(self) -> None:
        self.orientation_box.setEnabled(self.size_box.currentData() is not None)

    def insert_index(self) -> int:
        data = self.position_box.currentData()
        return 0 if data is None else int(data)

    def page_dimensions(self) -> tuple[float | None, float | None]:
        dims = self.size_box.currentData()
        if dims is None:
            return None, None
        w, h = float(dims[0]), float(dims[1])
        if self.orientation_box.currentData() == "landscape":
            return max(w, h), min(w, h)
        return min(w, h), max(w, h)


class InsertPdfPagesDialog(QDialog):
    """Choose which pages to import from another PDF and where to insert them."""

    def __init__(
        self,
        source_name: str,
        source_page_count: int,
        target_page_count: int,
        anchor_page: int,
        default_insert_index: int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Insert Pages from PDF")
        self.setObjectName("insertPdfPagesDialog")
        self.setMinimumWidth(360)
        self._source_count = max(1, int(source_page_count))
        self._parsed_pages: list[int] = list(range(self._source_count))

        safe_anchor = max(0, min(int(anchor_page), max(0, target_page_count - 1)))

        layout = QVBoxLayout(self)
        noun = "page" if self._source_count == 1 else "pages"
        self.summary = QLabel(f"Source: {source_name} ({self._source_count} {noun})", self)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        form = QFormLayout()
        form.setSpacing(8)

        self.range_edit = QLineEdit(self)
        self.range_edit.setObjectName("printRange")
        self.range_edit.setPlaceholderText(f"All (1-{self._source_count}) or e.g. 1-3, 5")
        self.range_edit.setText(f"1-{self._source_count}" if self._source_count > 1 else "1")
        self.range_edit.textChanged.connect(self._validate)
        form.addRow("Pages:", self.range_edit)

        self.position_box = QComboBox(self)
        if target_page_count > 0:
            self.position_box.addItem(f"After page {safe_anchor + 1}", safe_anchor + 1)
            self.position_box.addItem(f"Before page {safe_anchor + 1}", safe_anchor)
            self.position_box.addItem("At beginning (page 1)", 0)
            self.position_box.addItem(f"At end (after page {target_page_count})", target_page_count)
            if default_insert_index is not None:
                idx = self.position_box.findData(int(default_insert_index))
                if idx >= 0:
                    self.position_box.setCurrentIndex(idx)
                else:
                    self.position_box.addItem(
                        f"Before page {default_insert_index + 1}", int(default_insert_index)
                    )
                    self.position_box.setCurrentIndex(self.position_box.count() - 1)
        else:
            self.position_box.addItem("Page 1", 0)
        form.addRow("Position:", self.position_box)
        layout.addLayout(form)

        self.error_label = QLabel("", self)
        self.error_label.setObjectName("passwordError")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        self._ok_btn = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        if self._ok_btn is not None:
            self._ok_btn.setText("Insert")
            self._ok_btn.setDefault(True)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._buttons)

        self._validate()

    def _validate(self) -> None:
        raw = self.range_edit.text().strip()
        if not raw:
            self._parsed_pages = list(range(self._source_count))
            error = ""
        else:
            try:
                self._parsed_pages = parse_page_ranges(raw, self._source_count)
                error = ""
            except ValueError as exc:
                self._parsed_pages = []
                error = str(exc)

        failed = bool(error)
        self.range_edit.setProperty("failed", failed)
        self.range_edit.style().unpolish(self.range_edit)
        self.range_edit.style().polish(self.range_edit)
        self.error_label.setText(error)
        self.error_label.setVisible(failed)
        if self._ok_btn is not None:
            self._ok_btn.setEnabled(not failed and bool(self._parsed_pages))

    def selected_pages(self) -> list[int]:
        return list(self._parsed_pages)

    def insert_index(self) -> int:
        data = self.position_box.currentData()
        return 0 if data is None else int(data)


class ThumbnailsPanel(QDockWidget):
    """Visual page thumbnails sidebar with drag-to-reorder and page organisation tools."""

    #: User clicked/activated a page thumbnail to jump to it.
    pageActivated = Signal(int)
    #: User dragged one or more selected pages to a target insertion gap ``0..N``.
    pagesMoved = Signal(list, int)
    #: User asked to insert a blank page using the dialog (``anchor_page``).
    insertBlankRequested = Signal(int)
    #: User asked to insert a blank page directly at ``insert_index``.
    insertBlankAtRequested = Signal(int)
    #: User asked to insert pages from another PDF (``default_insert_index``).
    insertPdfRequested = Signal(int)
    #: User asked to delete the selected 0-based page indices.
    deleteRequested = Signal(list)
    #: User asked to extract the selected 0-based page indices to a new PDF.
    extractRequested = Signal(list)
    #: User asked to rotate selected pages by ``delta`` degrees (+90 / -90).
    rotateRequested = Signal(list, int)
    #: User dropped external PDF file paths onto a gap in the thumbnail list.
    externalPdfDropped = Signal(list, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("Thumbnails", parent)
        self.setObjectName("thumbnailsDock")
        self.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetClosable
        )

        self.colors: dict[str, str] = dict(DARK)
        self._theme = "dark"
        self._doc: PdfDocument | None = None
        self._page_sizes: list[tuple[float, float]] = []
        self._current_page = 0
        self._syncing = False
        self._navigating_from_panel = False

        self.renderer = ThumbnailRenderer(self)
        self.renderer.thumbnailReady.connect(self._on_thumbnail_ready)

        body = QWidget(self)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        # Compact page-management action bar at the top of the dock
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(4)

        self.btn_insert_blank = self._make_button(
            "page_add", "Insert blank page...", self._on_insert_blank_clicked
        )
        self.btn_insert_pdf = self._make_button(
            "page_import", "Insert pages from another PDF...", self._on_insert_pdf_clicked
        )
        self.btn_extract = self._make_button(
            "page_extract", "Extract selected pages to a new PDF...", self._on_extract_clicked
        )
        self.btn_delete = self._make_button(
            "delete", "Delete selected pages (Del)", self._on_delete_clicked
        )
        for button in (
            self.btn_insert_blank,
            self.btn_insert_pdf,
            self.btn_extract,
            self.btn_delete,
        ):
            bar.addWidget(button)
        bar.addStretch(1)
        layout.addLayout(bar)

        self.list = ThumbnailListWidget(body)
        self.delegate = ThumbnailDelegate(self, self.list)
        self.list.setItemDelegate(self.delegate)
        self.list.itemClicked.connect(self._on_item_clicked)
        self.list.itemActivated.connect(self._on_item_clicked)
        self.list.itemSelectionChanged.connect(self._on_selection_changed)
        self.list.pagesMoved.connect(self.pagesMoved)
        self.list.externalPdfDropped.connect(self.externalPdfDropped)
        self.list.deleteShortcutPressed.connect(self._on_delete_clicked)
        self.list.verticalScrollBar().valueChanged.connect(self._on_scrolled)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._on_context_menu)
        layout.addWidget(self.list, 1)

        self.status = QLabel("No document", body)
        self.status.setObjectName("thumbnailsStatus")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.setWidget(body)
        self._update_controls()

    def _make_button(self, icon_name: str, tooltip: str, slot) -> QToolButton:
        button = QToolButton(self)
        button.setObjectName("thumbAction")
        button.setToolTip(tooltip)
        button.setIcon(tool_icon(icon_name, self._theme, size=15))
        button.setIconSize(QSize(15, 15))
        button.setFixedSize(26, 24)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.clicked.connect(slot)
        button.setProperty("icon_name", icon_name)
        return button

    # -- theme --------------------------------------------------------------

    def apply_theme(self, theme_name: str, colors: dict[str, str]) -> None:
        self._theme = theme_name
        self.colors = dict(colors)
        self.list.accent_color = self.colors["accent"]
        for button in (
            self.btn_insert_blank,
            self.btn_insert_pdf,
            self.btn_extract,
            self.btn_delete,
        ):
            icon_name = str(button.property("icon_name") or "")
            if icon_name:
                button.setIcon(tool_icon(icon_name, theme_name, size=15))
        self.list.viewport().update()

    # -- population ---------------------------------------------------------

    @property
    def current_page(self) -> int:
        return self._current_page

    def page_count(self) -> int:
        return self.list.count()

    def selected_pages(self) -> list[int]:
        return self.list.selected_pages()

    def thumbnail_image(self, pno: int) -> QImage | None:
        return self.renderer.get(pno)

    def set_document(
        self,
        doc: PdfDocument | None,
        current_page: int = 0,
        selected_pages: Sequence[int] | None = None,
    ) -> None:
        """Rebuild the thumbnail list for ``doc``."""
        self._doc = doc if (doc is not None and not doc.closed) else None
        self.renderer.set_document(self._doc)
        self._syncing = True
        try:
            self.list.clear()
            self._page_sizes = []
            if self._doc is None:
                self._current_page = 0
                self._update_controls()
                return
            self._page_sizes = self._doc.page_sizes()
            for pno, size in enumerate(self._page_sizes):
                item = QListWidgetItem()
                item.setData(PAGE_ROLE, pno)
                item.setData(SIZE_ROLE, size)
                item.setToolTip(f"Page {pno + 1}")
                item.setSizeHint(QSize(THUMB_MAX_W + 24, THUMB_TILE_H))
                self.list.addItem(item)
            count = len(self._page_sizes)
            self._current_page = max(0, min(int(current_page), count - 1)) if count else 0
            targets = (
                [p for p in selected_pages if 0 <= int(p) < count]
                if selected_pages is not None
                else ([self._current_page] if count else [])
            )
            if not targets and count:
                targets = [self._current_page]
            self.list.clearSelection()
            for pno in targets:
                item = self.list.item(int(pno))
                if item is not None:
                    item.setSelected(True)
            anchor = self.list.item(self._current_page)
            if anchor is not None:
                self.list.setCurrentItem(
                    anchor, QItemSelectionModel.SelectionFlag.NoUpdate
                )
                self.list.scrollToItem(anchor)
        finally:
            self._syncing = False
        self._update_controls()
        self.request_visible_thumbnails()

    def refresh_page(self, doc: PdfDocument | None, pno: int) -> None:
        """Invalidate and re-render one page's thumbnail after an edit or rotation."""
        if doc is None or doc.closed or doc is not self._doc:
            return
        if not (0 <= pno < self.list.count()):
            return
        rect = doc.page_rect(pno)
        size = (float(rect.width), float(rect.height))
        if pno < len(self._page_sizes):
            self._page_sizes[pno] = size
        item = self.list.item(pno)
        if item is not None:
            item.setData(SIZE_ROLE, size)
        self.renderer.invalidate(pno)
        if self.isVisible():
            self.renderer.request(pno, size, self.devicePixelRatioF())
        self.list.viewport().update()

    def invalidate_all(self) -> None:
        self.renderer.invalidate()
        self.request_visible_thumbnails()
        self.list.viewport().update()

    def clear(self) -> None:
        self.set_document(None)

    def release_document(self, doc: PdfDocument | None) -> None:
        """Release ``doc`` safely before its underlying PyMuPDF handle is closed."""
        if doc is not None and self._doc is doc:
            self.renderer.release_document(doc)
            self._doc = None
            self.list.clear()
            self._page_sizes = []
            self._current_page = 0
            self._update_controls()

    def shutdown(self) -> None:
        self.renderer.shutdown()

    # -- selection & navigation ---------------------------------------------

    def set_current_page(self, pno: int) -> None:
        """Mirror canvas page changes into the thumbnail list without re-emitting."""
        count = self.list.count()
        if count <= 0:
            self._current_page = 0
            return
        target = max(0, min(int(pno), count - 1))
        self._current_page = target
        if self._navigating_from_panel:
            self.list.viewport().update()
            return
        self._syncing = True
        try:
            self.list.clearSelection()
            item = self.list.item(target)
            if item is not None:
                item.setSelected(True)
                self.list.setCurrentItem(item)
                self.list.scrollToItem(item)
        finally:
            self._syncing = False
        self._update_controls()
        self.list.viewport().update()
        self.request_visible_thumbnails()

    def select_pages(self, pages: Sequence[int]) -> None:
        """Programmatically select a set of 0-based page indices."""
        count = self.list.count()
        valid = sorted({int(p) for p in pages if 0 <= int(p) < count})
        self._syncing = True
        try:
            self.list.clearSelection()
            for pno in valid:
                item = self.list.item(pno)
                if item is not None:
                    item.setSelected(True)
            if valid:
                item = self.list.item(valid[0])
                if item is not None:
                    self.list.setCurrentItem(
                        item, QItemSelectionModel.SelectionFlag.NoUpdate
                    )
        finally:
            self._syncing = False
        self._update_controls()
        self.list.viewport().update()

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        if self._syncing or item is None:
            return
        pno = item.data(PAGE_ROLE)
        if pno is None:
            return
        self._current_page = int(pno)
        self.list.viewport().update()
        self._navigating_from_panel = True
        try:
            self.pageActivated.emit(int(pno))
        finally:
            self._navigating_from_panel = False

    def _on_selection_changed(self) -> None:
        if self._syncing:
            return
        self._update_controls()
        self.list.viewport().update()

    # -- lazy rendering -----------------------------------------------------

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.request_visible_thumbnails()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.request_visible_thumbnails()

    def _on_scrolled(self, _value: int) -> None:
        self.request_visible_thumbnails()

    def request_visible_thumbnails(self) -> None:
        """Queue renders for thumbnails inside (and just outside) the viewport."""
        if self._doc is None or self._doc.closed or not self.isVisible():
            return
        count = self.list.count()
        if count <= 0:
            return
        vp = self.list.viewport().rect()
        top_item = self.list.itemAt(QPoint(8, max(2, vp.top() + 2)))
        bottom_item = self.list.itemAt(QPoint(8, max(2, vp.bottom() - 2)))
        first = self.list.row(top_item) if top_item is not None else 0
        last = self.list.row(bottom_item) if bottom_item is not None else min(count - 1, 6)
        start = max(0, first - THUMB_PREFETCH)
        end = min(count - 1, last + THUMB_PREFETCH)
        dpr = self.devicePixelRatioF()
        for pno in range(start, end + 1):
            if pno < len(self._page_sizes):
                self.renderer.request(pno, self._page_sizes[pno], dpr)

    def _on_thumbnail_ready(self, pno: int) -> None:
        item = self.list.item(pno)
        if item is not None:
            rect = self.list.visualItemRect(item)
            if rect.isValid():
                self.list.viewport().update(rect)
                return
        self.list.viewport().update()

    # -- actions & context menu ---------------------------------------------

    def _anchor_page(self) -> int:
        selected = self.selected_pages()
        if selected:
            return selected[-1]
        return self._current_page

    def _on_insert_blank_clicked(self) -> None:
        if self._doc is None:
            return
        self.insertBlankRequested.emit(self._anchor_page())

    def _on_insert_pdf_clicked(self) -> None:
        if self._doc is None:
            return
        anchor = self._anchor_page()
        default_pos = anchor + 1 if self.list.count() > 0 else 0
        self.insertPdfRequested.emit(default_pos)

    def _on_extract_clicked(self) -> None:
        pages = self.selected_pages()
        if not pages and self.list.count() > 0:
            pages = [self._current_page]
        if pages:
            self.extractRequested.emit(pages)

    def _on_delete_clicked(self) -> None:
        pages = self.selected_pages()
        if not pages:
            return
        if len(pages) >= self.list.count():
            return
        self.deleteRequested.emit(pages)

    def _on_context_menu(self, point: QPoint) -> None:
        if self._doc is None or self.list.count() <= 0:
            return
        item = self.list.itemAt(point)
        if item is not None and not item.isSelected():
            self.list.clearSelection()
            item.setSelected(True)
            self.list.setCurrentItem(item)
        selected = self.selected_pages()
        if not selected:
            selected = [self._current_page]
        count = self.list.count()
        first_sel = selected[0]
        last_sel = selected[-1]
        noun = "page" if len(selected) == 1 else f"{len(selected)} pages"

        menu = QMenu(self)
        menu.addAction(f"Insert blank page before page {first_sel + 1}").triggered.connect(
            lambda _checked=False, idx=first_sel: self.insertBlankAtRequested.emit(idx)
        )
        menu.addAction(f"Insert blank page after page {last_sel + 1}").triggered.connect(
            lambda _checked=False, idx=last_sel + 1: self.insertBlankAtRequested.emit(idx)
        )
        menu.addAction("Insert blank page...").triggered.connect(
            lambda _checked=False, anchor=last_sel: self.insertBlankRequested.emit(anchor)
        )
        menu.addAction("Insert pages from PDF...").triggered.connect(
            lambda _checked=False, idx=last_sel + 1: self.insertPdfRequested.emit(idx)
        )
        menu.addSeparator()

        act_up = menu.addAction("Move up")
        act_up.setEnabled(first_sel > 0)
        act_up.triggered.connect(
            lambda _checked=False, pgs=list(selected), gap=max(0, first_sel - 1): (
                self.pagesMoved.emit(pgs, gap)
            )
        )

        act_down = menu.addAction("Move down")
        act_down.setEnabled(last_sel < count - 1)
        act_down.triggered.connect(
            lambda _checked=False, pgs=list(selected), gap=min(count, last_sel + 2): (
                self.pagesMoved.emit(pgs, gap)
            )
        )
        menu.addSeparator()

        menu.addAction(f"Rotate {noun} left").triggered.connect(
            lambda _checked=False, pgs=list(selected): self.rotateRequested.emit(pgs, -90)
        )
        menu.addAction(f"Rotate {noun} right").triggered.connect(
            lambda _checked=False, pgs=list(selected): self.rotateRequested.emit(pgs, 90)
        )
        menu.addSeparator()

        menu.addAction(f"Extract {noun}...").triggered.connect(
            lambda _checked=False, pgs=list(selected): self.extractRequested.emit(pgs)
        )
        menu.addSeparator()

        act_del = menu.addAction(f"Delete {noun}")
        act_del.setEnabled(len(selected) < count)
        act_del.triggered.connect(
            lambda _checked=False, pgs=list(selected): self.deleteRequested.emit(pgs)
        )

        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        menu.popup(self.list.viewport().mapToGlobal(point))

    def _update_controls(self) -> None:
        has_doc = self._doc is not None and not self._doc.closed
        count = self.list.count()
        selected = self.selected_pages()
        self.btn_insert_blank.setEnabled(has_doc)
        self.btn_insert_pdf.setEnabled(has_doc)
        self.btn_extract.setEnabled(has_doc and count > 0)
        self.btn_delete.setEnabled(has_doc and bool(selected) and len(selected) < count)

        if not has_doc:
            self.status.setText("No document")
            return
        noun = "page" if count == 1 else "pages"
        if len(selected) > 1:
            self.status.setText(f"{count} {noun} ({len(selected)} selected)")
        else:
            self.status.setText(f"{count} {noun}")
