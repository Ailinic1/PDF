"""The page canvas: a QGraphicsView whose scene is laid out in PDF points.

Keeping the scene in PDF user space (points) and expressing zoom purely as the view's
transform means page coordinates are always one ``mapToScene`` away, which the
annotation tools rely on, and zooming never requires rebuilding the scene.
"""

from __future__ import annotations

import logging
from enum import Enum

from PySide6.QtCore import QPointF, QRectF, QSizeF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QTransform, QWheelEvent
from PySide6.QtWidgets import QGraphicsItem, QGraphicsScene, QGraphicsView

from .document import FREETEXT_FONTS, PdfDocument, pymupdf
from .render import PageRenderer
from .textbox import TextBoxEditor
from .theme import DARK, DEFAULT_HIGHLIGHT_COLOR, DEFAULT_TEXT_COLOR

log = logging.getLogger(__name__)

PAGE_GAP = 14.0  # points of breathing room between pages
MARGIN = 12.0
MIN_ZOOM = 0.1
MAX_ZOOM = 8.0
ZOOM_STEPS = [0.25, 0.33, 0.5, 0.67, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0]
#: How many pages either side of the viewport to rasterise ahead of time.
PREFETCH = 1


class Tool(Enum):
    """Which pointer tool is armed."""

    NONE = "none"
    TEXT = "text"
    HIGHLIGHT = "highlight"


class PageItem(QGraphicsItem):
    """One page, sized in points, painted from the renderer's cache."""

    def __init__(self, pno: int, width: float, height: float, view: "PdfView"):
        super().__init__()
        self._pno = pno
        self._rect = QRectF(0.0, 0.0, width, height)
        self._view = view
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemUsesExtendedStyleOption, True)

    @property
    def pno(self) -> int:
        return self._pno

    def boundingRect(self) -> QRectF:
        return self._rect

    def paint(self, painter: QPainter, option, widget=None) -> None:  # noqa: ARG002
        colors = self._view.colors
        painter.fillRect(self._rect, QColor(colors["page"]))

        zoom = self._view.render_zoom()
        renderer = self._view.renderer
        image = renderer.get(self._pno, zoom) if renderer else None
        if image is None:
            if renderer:
                renderer.request(self._pno, zoom)
                # Re-use a bitmap from another zoom level so the page never blinks
                # to blank white while the correct one is being rasterised.
                stand_in = renderer.get_any(self._pno)
                if stand_in is not None:
                    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                    painter.drawImage(self._rect, stand_in)
        else:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawImage(self._rect, image)

        self._view.paint_overlays(painter, self._pno, self._rect)

        pen = QPen(QColor(colors["page_edge"]))
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(self._rect)


class PdfView(QGraphicsView):
    """Scrollable, zoomable page canvas."""

    pageChanged = Signal(int)
    zoomChanged = Signal(float)
    #: ``(page, rect, text, fontsize, colour hex, PDF base font)``
    textCommitted = Signal(int, QRectF, str, float, str, str)
    highlightRequested = Signal(int, list)
    #: Escape pressed with no text box open: the window should disarm the active tool.
    toolCleared = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.colors = dict(DARK)
        self._doc: PdfDocument | None = None
        self.renderer: PageRenderer | None = None
        self._items: list[PageItem] = []
        self._offsets: list[float] = []
        self._zoom = 1.0
        self._fit_mode = "none"
        self._current_page = 0
        self._tool = Tool.NONE
        self.text_fontsize = 14.0
        self.text_color = DEFAULT_TEXT_COLOR
        self.text_family = "Helvetica"
        self._text_page: int | None = None
        self.highlight_color = DEFAULT_HIGHLIGHT_COLOR
        self._hl_page: int | None = None
        self._hl_start = QPointF()
        self._hl_rects: list[QRectF] = []

        self.setScene(QGraphicsScene(self))
        self.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.MinimalViewportUpdate)
        # Always-on vertical bar keeps fit-width stable instead of oscillating as the
        # bar appears and disappears.
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.apply_colors(self.colors)

        self._editor = TextBoxEditor(self.viewport())
        self._editor.committed.connect(self._finish_text)
        self._editor.cancelled.connect(self.cancel_text)

        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(60)
        self._settle.timeout.connect(self._refresh_visible)
        self.verticalScrollBar().valueChanged.connect(self._on_scrolled)

    # -- document -----------------------------------------------------------

    def set_document(self, doc: PdfDocument | None, renderer: PageRenderer) -> None:
        self._doc = doc
        if self.renderer is not renderer:
            if self.renderer is not None:
                self.renderer.pageReady.disconnect(self._on_page_ready)
            self.renderer = renderer
            renderer.pageReady.connect(self._on_page_ready)
        self.rebuild_scene()

    def rebuild_scene(self) -> None:
        scene = self.scene()
        scene.clear()
        self._items = []
        self._offsets = []
        if self._doc is None:
            scene.setSceneRect(QRectF(0, 0, 1, 1))
            return

        sizes = self._doc.page_sizes()
        content_width = max((w for w, _h in sizes), default=1.0)
        y = MARGIN
        for pno, (width, height) in enumerate(sizes):
            item = PageItem(pno, width, height, self)
            item.setPos(MARGIN + (content_width - width) / 2.0, y)
            scene.addItem(item)
            self._items.append(item)
            self._offsets.append(y)
            y += height + PAGE_GAP
        total_height = y - PAGE_GAP + MARGIN
        scene.setSceneRect(QRectF(0, 0, content_width + 2 * MARGIN, total_height))
        self._apply_transform()
        self._refresh_visible()

    @property
    def page_count(self) -> int:
        return len(self._items)

    # -- theming ------------------------------------------------------------

    def apply_colors(self, colors: dict[str, str]) -> None:
        self.colors = dict(colors)
        self.setBackgroundBrush(QColor(colors["canvas"]))
        self.viewport().update()

    # -- zoom ---------------------------------------------------------------

    @property
    def zoom(self) -> float:
        return self._zoom

    @property
    def fit_mode(self) -> str:
        return self._fit_mode

    def render_zoom(self) -> float:
        """Zoom to rasterise at, including the screen's device pixel ratio."""
        return self._zoom * self.devicePixelRatioF()

    def set_zoom(self, zoom: float, fit_mode: str = "none", anchor: QPointF | None = None) -> None:
        zoom = max(MIN_ZOOM, min(MAX_ZOOM, float(zoom)))
        self._fit_mode = fit_mode
        if abs(zoom - self._zoom) < 1e-6:
            self.zoomChanged.emit(self._zoom)
            return

        keep = anchor or QPointF(self.viewport().rect().center())
        scene_anchor = self.mapToScene(keep.toPoint())
        self._zoom = zoom
        self._apply_transform()
        # Put the anchored scene point back under the same viewport pixel.
        delta = self.mapFromScene(scene_anchor) - keep.toPoint()
        self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() + delta.x())
        self.verticalScrollBar().setValue(self.verticalScrollBar().value() + delta.y())
        self.zoomChanged.emit(self._zoom)
        self._settle.start()

    def _apply_transform(self) -> None:
        self.setTransform(QTransform().scale(self._zoom, self._zoom))
        for item in self._items:
            item.update()

    def zoom_in(self) -> None:
        self.set_zoom(_next_step(self._zoom, +1))

    def zoom_out(self) -> None:
        self.set_zoom(_next_step(self._zoom, -1))

    def fit_width(self) -> None:
        if not self._items:
            return
        available = self.viewport().width() - 2
        self.set_zoom(available / self.sceneRect().width(), fit_mode="width")

    def fit_page(self) -> None:
        if not self._items:
            return
        item = self._items[min(self._current_page, len(self._items) - 1)]
        rect = item.boundingRect()
        scale = min(
            (self.viewport().width() - 2 * MARGIN) / rect.width(),
            (self.viewport().height() - 2 * MARGIN) / rect.height(),
        )
        self.set_zoom(scale, fit_mode="page")
        self.goto_page(item.pno)

    # -- navigation ---------------------------------------------------------

    @property
    def current_page(self) -> int:
        return self._current_page

    def goto_page(self, pno: int) -> None:
        if not self._items:
            return
        pno = max(0, min(pno, len(self._items) - 1))
        top = self._offsets[pno] - MARGIN / 2
        self.verticalScrollBar().setValue(int(round(top * self._zoom)))
        self._set_current_page(pno)

    def next_page(self) -> None:
        self.goto_page(self._current_page + 1)

    def prev_page(self) -> None:
        self.goto_page(self._current_page - 1)

    def _page_at_viewport_top(self) -> int:
        """Page occupying the top third of the viewport - what the user is reading."""
        if not self._offsets:
            return 0
        probe = self.mapToScene(0, int(self.viewport().height() * 0.33)).y()
        best = 0
        for pno, offset in enumerate(self._offsets):
            if offset <= probe:
                best = pno
            else:
                break
        return best

    def _set_current_page(self, pno: int) -> None:
        if pno != self._current_page:
            self._current_page = pno
            self.pageChanged.emit(pno)

    # -- rendering ----------------------------------------------------------

    def _on_scrolled(self) -> None:
        self._set_current_page(self._page_at_viewport_top())
        self._settle.start()

    def _on_page_ready(self, pno: int, _zoom: float) -> None:
        if 0 <= pno < len(self._items):
            self._items[pno].update()

    def visible_pages(self) -> list[int]:
        if not self._items:
            return []
        area = self.mapToScene(self.viewport().rect()).boundingRect()
        return [item.pno for item in self._items if item.sceneBoundingRect().intersects(area)]

    def _refresh_visible(self) -> None:
        if self.renderer is None or not self._items:
            return
        visible = self.visible_pages() or [self._current_page]
        first, last = min(visible), max(visible)
        zoom = self.render_zoom()
        # Visible pages first, then the prefetch ring, so the queue is in priority order.
        for pno in visible:
            self.renderer.request(pno, zoom)
        for pno in range(max(0, first - PREFETCH), min(len(self._items), last + PREFETCH + 1)):
            self.renderer.request(pno, zoom)

    def invalidate_page(self, pno: int) -> None:
        if self.renderer is not None:
            self.renderer.invalidate(pno)
        if 0 <= pno < len(self._items):
            self._items[pno].update()
        self._refresh_visible()

    # -- overlays (annotation tools hook in here) ---------------------------

    def paint_overlays(self, painter: QPainter, pno: int, rect: QRectF) -> None:
        """Draw the live highlight preview over the rasterised page."""
        if pno != self._hl_page or not self._hl_rects:
            return
        painter.save()
        # Multiply is what makes the preview read like a marker pen: the paper takes
        # the colour while the text underneath stays legible.
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self.highlight_color))
        for preview in self._hl_rects:
            painter.drawRect(preview.intersected(rect))
        painter.restore()

    # -- tools --------------------------------------------------------------

    @property
    def tool(self) -> Tool:
        return self._tool

    def set_tool(self, tool: Tool) -> None:
        if tool is not Tool.TEXT:
            self.cancel_text()
        if tool is not Tool.HIGHLIGHT:
            self._end_highlight(commit=False)
        self._tool = tool
        if tool is Tool.NONE:
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            cursor = (
                Qt.CursorShape.IBeamCursor if tool is Tool.TEXT else Qt.CursorShape.CrossCursor
            )
            self.viewport().setCursor(cursor)

    def page_item_at(self, viewport_pos) -> PageItem | None:
        """The page under the pointer, or ``None`` in the gap between pages."""
        for item in self.items(viewport_pos):
            if isinstance(item, PageItem):
                return item
        return None

    def to_page_point(self, item: PageItem, viewport_pos) -> QPointF:
        """Viewport pixel -> PDF user-space point within ``item``'s page."""
        return item.mapFromScene(self.mapToScene(viewport_pos))

    # -- text tool ----------------------------------------------------------

    @property
    def text_editor_active(self) -> bool:
        return self._text_page is not None

    def set_text_style(self, fontsize: float, color: str, family: str) -> None:
        self.text_fontsize = float(fontsize)
        self.text_color = color
        self.text_family = family
        if self.text_editor_active:
            self._editor.apply_style(fontsize, color, family)

    def begin_text(self, item: PageItem, viewport_pos) -> None:
        """Open an editable text box with its first character at the click point."""
        self._text_page = item.pno
        self._editor.begin(
            viewport_pos, self._zoom, self.text_fontsize, self.text_color, self.text_family
        )

    def cancel_text(self) -> None:
        self._text_page = None
        self._editor.finish()

    def _finish_text(self, text: str) -> None:
        pno = self._text_page
        if pno is None or not (0 <= pno < len(self._items)):
            self.cancel_text()
            return
        # Derive the annotation rectangle from where the text area actually ended up,
        # so a box nudged away from the viewport edge still lands where the user sees it.
        area = self._editor.text_area_rect()
        item = self._items[pno]
        origin = item.mapFromScene(self.mapToScene(area.topLeft()))
        size = QSizeF(area.width() / self._zoom, area.height() / self._zoom)
        self.cancel_text()
        fontname = FREETEXT_FONTS.get(self.text_family, "helv")
        self.textCommitted.emit(
            pno,
            QRectF(origin, size),
            text,
            float(self.text_fontsize),
            self.text_color,
            fontname,
        )

    # -- highlight tool -----------------------------------------------------

    def set_highlight_color(self, color: str) -> None:
        self.highlight_color = color

    def _clamp_to_page(self, item: PageItem, point: QPointF) -> QPointF:
        page = item.boundingRect()
        return QPointF(
            min(max(point.x(), page.left()), page.right()),
            min(max(point.y(), page.top()), page.bottom()),
        )

    def _update_highlight(self, viewport_pos) -> None:
        """Recompute the snapped selection for the current drag."""
        if self._hl_page is None or self._doc is None:
            return
        item = self._items[self._hl_page]
        end = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(viewport_pos)))
        rects = self._doc.snap_selection(
            self._hl_page,
            pymupdf.Point(self._hl_start.x(), self._hl_start.y()),
            pymupdf.Point(end.x(), end.y()),
        )
        if rects:
            self._hl_rects = [QRectF(r.x0, r.y0, r.width, r.height) for r in rects]
        else:
            # No text near the drag (scanned page): fall back to the swept rectangle.
            self._hl_rects = [QRectF(self._hl_start, end).normalized()]
        item.update()

    def _end_highlight(self, commit: bool) -> None:
        pno, rects = self._hl_page, list(self._hl_rects)
        self._hl_page = None
        self._hl_rects = []
        if pno is not None and 0 <= pno < len(self._items):
            self._items[pno].update()
        if commit and pno is not None and rects:
            self.highlightRequested.emit(pno, rects)

    # -- events -------------------------------------------------------------

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            position = event.position().toPoint()
            if self._tool is Tool.TEXT:
                item = self.page_item_at(position)
                if item is not None:
                    self.begin_text(item, position)
                    event.accept()
                    return
            elif self._tool is Tool.HIGHLIGHT:
                item = self.page_item_at(position)
                if item is not None:
                    self._hl_page = item.pno
                    self._hl_start = self._clamp_to_page(
                        item, item.mapFromScene(self.mapToScene(position))
                    )
                    self._hl_rects = []
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._hl_page is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self._update_highlight(event.position().toPoint())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._hl_page is not None and event.button() == Qt.MouseButton.LeftButton:
            self._update_highlight(event.position().toPoint())
            self._end_highlight(commit=True)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = event.angleDelta().y() / 120.0
            if steps:
                factor = 1.15 ** steps
                self.set_zoom(self._zoom * factor, anchor=QPointF(event.position()))
            event.accept()
            return
        super().wheelEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._fit_mode == "width":
            self.fit_width()
        elif self._fit_mode == "page":
            self.fit_page()
        self._settle.start()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key == Qt.Key.Key_Escape:
            if self.text_editor_active:
                self.cancel_text()
            else:
                self.toolCleared.emit()
            event.accept()
            return
        if key in (Qt.Key.Key_PageDown, Qt.Key.Key_Space):
            self.next_page()
            event.accept()
            return
        if key == Qt.Key.Key_PageUp:
            self.prev_page()
            event.accept()
            return
        if key == Qt.Key.Key_Home:
            self.goto_page(0)
            event.accept()
            return
        if key == Qt.Key.Key_End:
            self.goto_page(self.page_count - 1)
            event.accept()
            return
        super().keyPressEvent(event)


def _next_step(zoom: float, direction: int) -> float:
    """Walk the preset zoom ladder, so repeated clicks land on round numbers."""
    if direction > 0:
        for step in ZOOM_STEPS:
            if step > zoom + 1e-6:
                return step
        return MAX_ZOOM
    for step in reversed(ZOOM_STEPS):
        if step < zoom - 1e-6:
            return step
    return MIN_ZOOM
