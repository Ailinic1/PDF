"""The page canvas: a QGraphicsView whose scene is laid out in PDF points.

Keeping the scene in PDF user space (points) and expressing zoom purely as the view's
transform means page coordinates are always one ``mapToScene`` away, which the
annotation tools rely on, and zooming never requires rebuilding the scene.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import Enum

from PySide6.QtCore import (
    QEasingCurve,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSizeF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QClipboard,
    QColor,
    QFont,
    QGuiApplication,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import QGraphicsItem, QGraphicsScene, QGraphicsView, QInputDialog, QToolTip

_ORIG_QINPUT_GET_TEXT = QInputDialog.getText
_ORIG_QINPUT_GET_ITEM = QInputDialog.getItem

from .document import (
    AnnotInfo,
    FONT_LABELS,
    FREETEXT_FONTS,
    LINE_FACTOR,
    FormField,
    MarkupAnnot,
    PdfDocument,
    PdfLink,
    RedactAnnot,
    TextAnnot,
    pymupdf,
)
from .form_edit import FormFieldEditor
from .inline_edit import STYLE_PROPERTY, InlineTextItem, PageParagraph
from .navhistory import NavLocation
from .pdffont import page_text_format, qt_family
from .textedit import CENTER, RIGHT, TextBlock, Typesetter
from .render import PageRenderer
from .theme import (
    DARK,
    DEFAULT_HIGHLIGHT_COLOR,
    DEFAULT_REDACT_COLOR,
    DEFAULT_SQUIGGLY_COLOR,
    DEFAULT_STRIKETHROUGH_COLOR,
    DEFAULT_TEXT_COLOR,
    DEFAULT_UNDERLINE_COLOR,
)

log = logging.getLogger(__name__)

PAGE_GAP = 14.0  # points of breathing room between pages
SPREAD_GAP = 14.0  # horizontal gutter between two facing pages
MARGIN = 12.0
MIN_ZOOM = 0.1
MAX_ZOOM = 8.0
ZOOM_STEPS = [0.25, 0.33, 0.5, 0.67, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0]
#: How many pages either side of the viewport to rasterise ahead of time.
PREFETCH = 1

#: Selection handle size and grab tolerance, in viewport pixels (constant on screen).
HANDLE_PX = 8.0
HANDLE_GRAB_PX = 11.0
#: Smallest text box the user can drag out, in points.
MIN_BOX_W = 36.0
MIN_BOX_H = 14.0
#: A press-drag shorter than this is treated as a plain click.
DRAG_SLOP_PX = 4.0
#: Width of a text box dropped with a single click, in PDF points.
DEFAULT_BOX_WIDTH_PT = 260.0
#: Below this, a viewport has not been laid out yet and is not worth fitting to.
MIN_VIEWPORT_PX = 120
#: Points of margin around the patch that hides page text while it is being edited.
PATCH_PAD_PT = 1.0
#: How the editor aligns centred and flush-right page text. Justified text is set
#: flush left, its gaps stretched by the typesetter rather than by Qt.
_QT_ALIGNMENT = {
    CENTER: Qt.AlignmentFlag.AlignHCenter,
    RIGHT: Qt.AlignmentFlag.AlignRight,
}
#: Samples taken across a block to work out the paper colour behind its text.
PATCH_SAMPLES = 2500
#: Opacity of the wash over every Ctrl+F hit, and over the one the find bar is on.
SEARCH_ALPHA = 150
SEARCH_CURRENT_ALPHA = 210
#: Opacity of the wash over an interactive page text selection.
TEXT_SELECT_ALPHA = 95
#: Duration of smooth scroll animations when following internal PDF links, in ms.
SMOOTH_SCROLL_MS = 220


class PageLayout(Enum):
    """How pages are arranged on the canvas."""

    CONTINUOUS = "continuous"
    SINGLE = "single"
    FACING = "facing"


def parse_page_layout(value: PageLayout | str | None) -> PageLayout:
    """Normalise a stored layout name into a :class:`PageLayout` value."""
    if isinstance(value, PageLayout):
        return value
    if isinstance(value, str):
        normalised = value.strip().lower()
        for member in PageLayout:
            if member.value == normalised:
                return member
    return PageLayout.CONTINUOUS


def compute_spread_rows(page_count: int, cover_page: bool = False) -> list[tuple[int, ...]]:
    """Group ``0 .. page_count - 1`` into facing two-page rows.

    When ``cover_page`` is true, page 0 stands alone on the first row and the
    remaining pages pair up as ``(1, 2)``, ``(3, 4)``, and so on.
    """
    if page_count <= 0:
        return []
    rows: list[tuple[int, ...]] = []
    start = 0
    if cover_page:
        rows.append((0,))
        start = 1
    pno = start
    while pno < page_count:
        if pno + 1 < page_count:
            rows.append((pno, pno + 1))
            pno += 2
        else:
            rows.append((pno,))
            pno += 1
    return rows


class Tool(Enum):
    """Which pointer tool is armed."""

    SELECT = "select"
    #: Dedicated read-only page text selection (multi-column aware, never edits).
    TEXT_SELECT = "text_select"
    #: Pure hand/pan navigation tool (never selects or edits).
    HAND = "hand"
    TEXT = "text"
    HIGHLIGHT = "highlight"
    STRIKETHROUGH = "strikethrough"
    UNDERLINE = "underline"
    SQUIGGLY = "squiggly"
    #: Mark text ranges or rectangular regions for permanent redaction.
    REDACT = "redact"
    #: Edit the words already in the PDF, as opposed to annotating over them.
    PAGE_TEXT = "page_text"
    RECT = "rect"
    ELLIPSE = "ellipse"
    LINE = "line"
    ARROW = "arrow"
    INK = "ink"
    NOTE = "note"
    STAMP = "stamp"
    IMAGE = "image"
    FORM = "form"


#: Tools that drag across text and snap to the words underneath.
TEXT_SWEEP_TOOLS = {Tool.HIGHLIGHT, Tool.STRIKETHROUGH, Tool.UNDERLINE, Tool.SQUIGGLY, Tool.REDACT}
#: Tools that drag out a rectangle.
BOX_TOOLS = {Tool.RECT, Tool.ELLIPSE, Tool.STAMP, Tool.IMAGE}
#: Tools that drag a straight line.
LINE_TOOLS = {Tool.LINE, Tool.ARROW}


Tool.STRIKEOUT = Tool.STRIKETHROUGH

_MARKUP_TOOLS = (
    Tool.HIGHLIGHT,
    Tool.STRIKETHROUGH,
    Tool.UNDERLINE,
    Tool.SQUIGGLY,
    Tool.REDACT,
)


class Handle(Enum):
    """Which part of a selected box a drag grabbed."""

    MOVE = "move"
    N = "n"
    S = "s"
    E = "e"
    W = "w"
    NE = "ne"
    NW = "nw"
    SE = "se"
    SW = "sw"


@dataclass(frozen=True)
class CanvasContext:
    """What is under a right-click on the PDF page canvas."""

    kind: str  # "text_selection", "annotation", or "page"
    pno: int
    page_point: QPointF
    viewport_pos: QPoint
    annot: TextAnnot | RedactAnnot | MarkupAnnot | None = None
    selection_rects: tuple[QRectF, ...] = ()
    selection_text: str = ""


#: Handle -> the mouse cursor that advertises what dragging it will do.
_HANDLE_CURSORS = {
    Handle.MOVE: Qt.CursorShape.SizeAllCursor,
    Handle.N: Qt.CursorShape.SizeVerCursor,
    Handle.S: Qt.CursorShape.SizeVerCursor,
    Handle.E: Qt.CursorShape.SizeHorCursor,
    Handle.W: Qt.CursorShape.SizeHorCursor,
    Handle.NW: Qt.CursorShape.SizeFDiagCursor,
    Handle.SE: Qt.CursorShape.SizeFDiagCursor,
    Handle.NE: Qt.CursorShape.SizeBDiagCursor,
    Handle.SW: Qt.CursorShape.SizeBDiagCursor,
}


def handle_points(rect: QRectF) -> dict[Handle, QPointF]:
    """The eight resize grips around a box."""
    cx, cy = rect.center().x(), rect.center().y()
    return {
        Handle.NW: QPointF(rect.left(), rect.top()),
        Handle.N: QPointF(cx, rect.top()),
        Handle.NE: QPointF(rect.right(), rect.top()),
        Handle.E: QPointF(rect.right(), cy),
        Handle.SE: QPointF(rect.right(), rect.bottom()),
        Handle.S: QPointF(cx, rect.bottom()),
        Handle.SW: QPointF(rect.left(), rect.bottom()),
        Handle.W: QPointF(rect.left(), cy),
    }


def resize_rect(
    rect: QRectF,
    handle: Handle,
    dx: float,
    dy: float,
    *,
    min_w: float = MIN_BOX_W,
    min_h: float = MIN_BOX_H,
) -> QRectF:
    """Apply a drag delta to ``rect``, honouring which handle was grabbed."""
    if handle is Handle.MOVE:
        return rect.translated(dx, dy)
    left, top, right, bottom = rect.left(), rect.top(), rect.right(), rect.bottom()
    if handle in (Handle.W, Handle.NW, Handle.SW):
        left += dx
    if handle in (Handle.E, Handle.NE, Handle.SE):
        right += dx
    if handle in (Handle.N, Handle.NW, Handle.NE):
        top += dy
    if handle in (Handle.S, Handle.SW, Handle.SE):
        bottom += dy
    # Keep the box usable even if the user drags an edge past its opposite.
    if right - left < min_w:
        if handle in (Handle.W, Handle.NW, Handle.SW):
            left = right - min_w
        else:
            right = left + min_w
    if bottom - top < min_h:
        if handle in (Handle.N, Handle.NW, Handle.NE):
            top = bottom - min_h
        else:
            bottom = top + min_h
    return QRectF(QPointF(left, top), QPointF(right, bottom))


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
    layoutChanged = Signal(object, bool)
    #: ``(page, rect, text, fontsize, colour hex, PDF base font)``
    textCommitted = Signal(int, QRectF, str, float, str, str)
    highlightRequested = Signal(int, list)
    strikethroughRequested = Signal(int, list)
    underlineRequested = Signal(int, list)
    squigglyRequested = Signal(int, list)
    redactionRequested = Signal(int, list)
    #: Escape pressed with no text box open: the window should disarm the active tool.
    toolCleared = Signal()
    #: ``(page, xref)``; ``(-1, -1)`` when the selection is cleared.
    selectionChanged = Signal(int, int)
    #: Emitted with the selected page text, or ``""`` when cleared.
    textSelectionChanged = Signal(str)
    #: ``(page, xref, old rect, new rect)`` after a move or resize drag.
    annotGeometryChanged = Signal(int, int, QRectF, QRectF)
    #: ``(page, xref, new text)`` after editing an existing box.
    annotTextChanged = Signal(int, int, str)
    #: An in-place editor opened (``True``) or closed (``False``).
    editingChanged = Signal(bool)
    #: Whether the open in-place editor holds changes not yet committed to the document.
    uncommittedEditChanged = Signal(bool)
    #: ``(page, block, new runs)`` after editing the page's own text.
    pageTextChanged = Signal(int, object, object)
    annotDeleteRequested = Signal(int, int)
    #: ``(page, "underline" | "squiggly", rects)`` after a sweep with those tools.
    markupRequested = Signal(int, str, list)
    #: ``(page, rects)``: mark these for redaction.
    redactRequested = Signal(int, list)
    #: ``(page, "rect" | "ellipse" | "stamp" | "image", rect)`` after a box drag.
    shapeRequested = Signal(int, str, QRectF)
    #: ``(page, start, end, arrow)`` after a line drag.
    lineRequested = Signal(int, QPointF, QPointF, bool)
    #: ``(page, [[(x, y), ...]])``: one freehand stroke finished.
    inkRequested = Signal(int, list)
    #: ``(page, point)``: put a sticky note here.
    noteRequested = Signal(int, QPointF)
    #: ``(page, xref, global position)``: a form field was clicked with the form tool.
    fieldActivated = Signal(int, int, QPointF)
    #: ``(page, xref, global position)``: right-click on an annotation.
    annotMenuRequested = Signal(int, int, QPointF)
    #: ``(page, global position)``: right-click on a page, away from annotations.
    pageMenuRequested = Signal(int, QPointF)
    #: ``(page, xref)``: open a sticky note (or other annotation) to edit its text.
    annotEditRequested = Signal(int, int)
    #: Emitted with the hovered :class:`PdfLink`, or ``None`` when leaving a link.
    linkHovered = Signal(object)
    #: Emitted with the clicked :class:`PdfLink` in navigation or select mode.
    linkActivated = Signal(object)
    #: ``(pno, xref, old_value, new_value, before_target)`` after a form field edit.
    formFieldChanged = Signal(int, int, str, str, object)
    #: An on-page interactive form field editor opened (``True``) or closed (``False``).
    formEditingChanged = Signal(bool)
    #: Emitted with the viewport point when the user right-clicks on a page.
    contextMenuRequested = Signal(QPoint)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.colors = dict(DARK)
        self._doc: PdfDocument | None = None
        self.renderer: PageRenderer | None = None
        self._items: list[PageItem] = []
        self._offsets: list[float] = []
        self._layout: PageLayout = PageLayout.CONTINUOUS
        self._cover_page: bool = False
        self._spread_rows: list[tuple[int, ...]] = []
        self._page_row: dict[int, int] = {}
        self._row_tops: list[float] = []
        self._row_rects: list[QRectF] = []
        self._programmatic_scroll: bool = False
        self._zoom = 1.0
        self._fit_mode = "none"
        self._current_page = 0
        self.text_fontsize = 14.0
        self.text_color = DEFAULT_TEXT_COLOR
        self.text_family = "Helvetica"
        self._text_page: int | None = None
        self.highlight_color = DEFAULT_HIGHLIGHT_COLOR
        self.strikethrough_color = DEFAULT_STRIKETHROUGH_COLOR
        self.underline_color = DEFAULT_UNDERLINE_COLOR
        self.squiggly_color = DEFAULT_SQUIGGLY_COLOR
        self.redact_color = DEFAULT_REDACT_COLOR
        self.strikeoutRequested = self.strikethroughRequested
        self._hl_page: int | None = None
        self._hl_start = QPointF()
        self._hl_origin = QPoint()
        self._hl_rects: list[QRectF] = []
        self._hl_tool = Tool.HIGHLIGHT
        self._redact_rect_mode = False
        self._text_sel_page: int | None = None
        self._text_sel_start = QPointF()
        self._text_sel_origin = QPoint()
        self._text_sel_dragging = False
        self._text_sel_rects: list[QRectF] = []
        self._text_sel_text = ""
        self._last_dblclick_time = 0.0
        self._last_dblclick_pos = QPoint()
        #: Colour and width the drawing tools preview with.
        self.draw_color = "#d32f2f"
        self.draw_width = 2.0
        #: A box or line being dragged out: page, start and current end, in page points.
        self._shape_page: int | None = None
        self._shape_start = QPointF()
        self._shape_end = QPointF()
        self._shape_origin = QPointF()
        #: The freehand stroke being drawn.
        self._ink_page: int | None = None
        self._ink_points: list[QPointF] = []
        #: Width over height of the picture the image tool is placing, to preview it.
        self.image_aspect = 1.0
        self._tool = Tool.SELECT
        self._selected: TextAnnot | RedactAnnot | MarkupAnnot | None = None
        self._drag_handle: Handle | None = None
        self._drag_origin = QPointF()
        self._drag_start_rect = QRectF()
        self._drag_rect: QRectF | None = None
        self._new_box_page: int | None = None
        self._new_box_start = QPointF()
        self._new_box_origin = QPointF()
        self._new_box_rect: QRectF | None = None
        self._new_box_bounds: QRectF | None = None
        self._edit_target: tuple[int, int] | None = None
        self._editor: InlineTextItem | None = None
        self._editor_initial_text: str | None = None
        self._has_uncommitted_edit = False
        #: The annotation hidden behind the open editor, so it can be shown again.
        self._hidden_annot: tuple[int, int] | None = None
        #: The paragraph of page text being edited, and the patch covering it.
        self._page_block: TextBlock | None = None
        self._patch: tuple[int, QRectF, QColor] | None = None
        self._hover_block: tuple[int, QRectF] | None = None
        self._hover_link: PdfLink | None = None
        self._hover_form_field: FormField | None = None
        self._form_editor: FormFieldEditor | None = None
        self._pending_link: PdfLink | None = None
        self._pending_link_origin = QPoint()
        self._scroll_anim: QPropertyAnimation | None = None
        self._scroll_target_page: int | None = None
        #: Ctrl+F hits as ``page -> [(index, rects)]``, and the index of the one the
        #: find bar is on.
        self._search_hits: dict[int, list[tuple[int, list[QRectF]]]] = {}
        self._search_current = -1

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
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.apply_colors(self.colors)

        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(60)
        self._settle.timeout.connect(self._refresh_visible)
        self.verticalScrollBar().valueChanged.connect(self._on_scrolled)
        self.horizontalScrollBar().valueChanged.connect(self._reposition_form_editor)

    # -- document -----------------------------------------------------------

    def set_document(self, doc: PdfDocument | None, renderer: PageRenderer) -> None:
        self._doc = doc
        if self.renderer is not renderer:
            if self.renderer is not None:
                self.renderer.pageReady.disconnect(self._on_page_ready)
            self.renderer = renderer
            renderer.pageReady.connect(self._on_page_ready)
        self.rebuild_scene()

    @property
    def page_layout(self) -> PageLayout:
        return self._layout

    @property
    def cover_page(self) -> bool:
        return self._cover_page

    @property
    def spread_rows(self) -> list[tuple[int, ...]]:
        return list(self._spread_rows)

    def set_page_layout(
        self, layout: PageLayout | str, cover_page: bool | None = None
    ) -> None:
        """Switch between continuous, single-page, and two-page facing layouts."""
        new_layout = parse_page_layout(layout)
        new_cover = self._cover_page if cover_page is None else bool(cover_page)
        if new_layout is self._layout and new_cover == self._cover_page:
            return
        self._layout = new_layout
        self._cover_page = new_cover
        if self._doc is not None:
            self.relayout(target_page=self._current_page, keep_selection=True)
        self.layoutChanged.emit(self._layout, self._cover_page)

    def set_cover_page(self, enabled: bool) -> None:
        """Toggle whether page 1 stands alone as a cover in facing layout."""
        self.set_page_layout(self._layout, cover_page=bool(enabled))

    def rebuild_scene(self) -> None:
        self._stop_scroll_animation()
        self._set_hover_link(None)
        self._set_hover_form_field(None)
        self._pending_link = None
        self.cancel_text()  # the editor lives in the scene that is about to be cleared
        self.cancel_form_field()
        self.clear_text_selection()
        scene = self.scene()
        scene.clear()
        self._items = []
        self._offsets = []
        self._spread_rows = []
        self._page_row = {}
        self._row_tops = []
        self._row_rects = []
        if self._doc is None:
            scene.setSceneRect(QRectF(0, 0, 1, 1))
            return

        sizes = self._doc.page_sizes()
        if not sizes:
            self._current_page = 0
            scene.setSceneRect(QRectF(0, 0, 1, 1))
            return
        self._current_page = max(0, min(self._current_page, len(sizes) - 1))

        for pno, (width, height) in enumerate(sizes):
            item = PageItem(pno, width, height, self)
            scene.addItem(item)
            self._items.append(item)

        if self._layout is PageLayout.SINGLE:
            for pno, (width, height) in enumerate(sizes):
                item = self._items[pno]
                item.setPos(MARGIN, MARGIN)
                item.setVisible(pno == self._current_page)
                self._offsets.append(MARGIN)
                self._spread_rows.append((pno,))
                self._page_row[pno] = pno
                self._row_tops.append(MARGIN)
                self._row_rects.append(QRectF(MARGIN, MARGIN, width, height))
            w, h = sizes[self._current_page]
            scene.setSceneRect(QRectF(0, 0, w + 2 * MARGIN, h + 2 * MARGIN))
        elif self._layout is PageLayout.FACING:
            rows = compute_spread_rows(len(sizes), cover_page=self._cover_page)
            self._spread_rows = rows
            self._offsets = [0.0] * len(sizes)
            has_pair = any(len(row) == 2 for row in rows)
            if has_pair:
                max_left_w = max(
                    (sizes[row[0]][0] for row in rows if len(row) == 2), default=0.0
                )
                max_right_w = max(
                    (sizes[row[1]][0] for row in rows if len(row) == 2), default=0.0
                )
                for row_idx, row in enumerate(rows):
                    if len(row) == 1 and not (self._cover_page and row_idx == 0):
                        max_left_w = max(max_left_w, sizes[row[0]][0])
                spread_w = max_left_w + SPREAD_GAP + max_right_w
                content_width = max(spread_w, max((w for w, _h in sizes), default=1.0))
                spine_x = (
                    MARGIN + (content_width - spread_w) / 2.0 + max_left_w + SPREAD_GAP / 2.0
                )
            else:
                content_width = max((w for w, _h in sizes), default=1.0)
                spine_x = MARGIN + content_width / 2.0

            y = MARGIN
            for row_idx, row in enumerate(rows):
                row_h = max(sizes[pno][1] for pno in row)
                row_rect = QRectF()
                if len(row) == 2:
                    p_left, p_right = row
                    wl, hl = sizes[p_left]
                    wr, hr = sizes[p_right]
                    xl = spine_x - SPREAD_GAP / 2.0 - wl
                    yl = y + (row_h - hl) / 2.0
                    xr = spine_x + SPREAD_GAP / 2.0
                    yr = y + (row_h - hr) / 2.0
                    for pno, x, yp, w, h in (
                        (p_left, xl, yl, wl, hl),
                        (p_right, xr, yr, wr, hr),
                    ):
                        item = self._items[pno]
                        item.setVisible(True)
                        item.setPos(x, yp)
                        self._offsets[pno] = yp
                        self._page_row[pno] = row_idx
                        row_rect = row_rect.united(QRectF(x, yp, w, h))
                else:
                    pno = row[0]
                    w, h = sizes[pno]
                    is_cover = self._cover_page and row_idx == 0
                    if has_pair and not is_cover:
                        x = spine_x - SPREAD_GAP / 2.0 - w
                    else:
                        x = MARGIN + (content_width - w) / 2.0
                    item = self._items[pno]
                    item.setVisible(True)
                    item.setPos(x, y)
                    self._offsets[pno] = y
                    self._page_row[pno] = row_idx
                    row_rect = QRectF(x, y, w, h)
                self._row_tops.append(y)
                self._row_rects.append(row_rect)
                y += row_h + PAGE_GAP
            total_height = max(1.0, y - PAGE_GAP + MARGIN)
            scene.setSceneRect(QRectF(0, 0, content_width + 2 * MARGIN, total_height))
        else:
            content_width = max((w for w, _h in sizes), default=1.0)
            y = MARGIN
            for pno, (width, height) in enumerate(sizes):
                item = self._items[pno]
                item.setVisible(True)
                x = MARGIN + (content_width - width) / 2.0
                item.setPos(x, y)
                self._offsets.append(y)
                self._spread_rows.append((pno,))
                self._page_row[pno] = pno
                self._row_tops.append(y)
                self._row_rects.append(QRectF(x, y, width, height))
                y += height + PAGE_GAP
            total_height = max(1.0, y - PAGE_GAP + MARGIN)
            scene.setSceneRect(QRectF(0, 0, content_width + 2 * MARGIN, total_height))
        self._apply_transform()
        self._refresh_visible()

    def relayout(self, target_page: int | None = None, *, keep_selection: bool = True) -> None:
        """Rebuild the scene after a page changes size or pages are reorganised."""
        current = self._current_page if target_page is None else int(target_page)
        fit_mode = self._fit_mode
        zoom = self._zoom
        selected = (
            (self._selected.pno, self._selected.xref)
            if keep_selection and self._selected is not None
            else None
        )
        if not keep_selection:
            self.clear_selection()
        self._current_page = max(0, current)
        self.rebuild_scene()
        if not self._items:
            self._current_page = 0
            return
        target = max(0, min(current, len(self._items) - 1))
        self._current_page = target
        if fit_mode == "width":
            self.fit_width()
            self.goto_page(target)
        elif fit_mode == "page":
            self.fit_page()
        else:
            self._zoom = zoom
            self._fit_mode = fit_mode
            self._apply_transform()
            self.goto_page(target)
            self.zoomChanged.emit(self._zoom)
        if selected is not None:
            self.select_xref(*selected)

    @property
    def page_count(self) -> int:
        return len(self._items)

    # -- theming ------------------------------------------------------------

    def apply_colors(self, colors: dict[str, str]) -> None:
        self.colors = dict(colors)
        self.setBackgroundBrush(QColor(colors["canvas"]))
        if self._form_editor is not None:
            self._form_editor._accent = self.colors["accent"]
            self._reposition_form_editor()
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
        self._stop_scroll_animation()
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
        self._reposition_form_editor()

    def zoom_in(self) -> None:
        self.set_zoom(_next_step(self._zoom, +1))

    def zoom_out(self) -> None:
        self.set_zoom(_next_step(self._zoom, -1))

    def _viewport_is_real(self) -> bool:
        """Whether the viewport has a usable size yet.

        A canvas in a background tab has not been laid out, so its viewport is a stub
        a few pixels across. Fitting to that would pick an absurd zoom, and the re-fit
        when the tab is finally shown would anchor on it and land on the wrong page.
        The fit mode is still recorded, so the resize that comes with being shown
        re-fits properly.
        """
        return self.viewport().width() > MIN_VIEWPORT_PX and (
            self.viewport().height() > MIN_VIEWPORT_PX
        )

    def fit_width(self) -> None:
        if not self._items or not self._viewport_is_real():
            self._fit_mode = "width"
            return
        available = self.viewport().width() - 2
        self.set_zoom(available / self.sceneRect().width(), fit_mode="width")

    def fit_page(self) -> None:
        if not self._items or not self._viewport_is_real():
            self._fit_mode = "page"
            return
        pno = min(self._current_page, len(self._items) - 1)
        if self._layout is PageLayout.FACING and pno in self._page_row:
            rect = self._row_rects[self._page_row[pno]]
        else:
            rect = self._items[pno].boundingRect()
        scale = min(
            (self.viewport().width() - 2 * MARGIN) / max(rect.width(), 1.0),
            (self.viewport().height() - 2 * MARGIN) / max(rect.height(), 1.0),
        )
        self.set_zoom(scale, fit_mode="page")
        self.goto_page(pno)

    def actual_size(self) -> None:
        """Reset zoom to 100% (1 PDF point = 1 logical pixel)."""
        self.set_zoom(1.0, fit_mode="none")

    # -- navigation ---------------------------------------------------------

    @property
    def current_page(self) -> int:
        return self._current_page

    def _stop_scroll_animation(self) -> None:
        anim = self._scroll_anim
        self._scroll_target_page = None
        if anim is not None:
            self._scroll_anim = None
            anim.stop()
            anim.deleteLater()

    def nav_location(self, *, intended: bool = False) -> NavLocation:
        """Capture the current page and scroll position for Back/Forward history."""
        if not self._items:
            return NavLocation(pno=0, x_offset=0.0, y_offset=0.0)
        zoom = max(self._zoom, 0.01)
        vbar = self.verticalScrollBar()
        hbar = self.horizontalScrollBar()
        v_val = float(vbar.value())
        pno = max(0, min(self._current_page, len(self._items) - 1))
        if intended and self._scroll_anim is not None:
            end_val = self._scroll_anim.endValue()
            if end_val is not None:
                v_val = float(end_val)
            if self._scroll_target_page is not None:
                pno = max(0, min(self._scroll_target_page, len(self._items) - 1))
        item = self._items[pno]
        y_offset = (v_val / zoom) - self._offsets[pno]
        x_offset = (float(hbar.value()) / zoom) - item.pos().x()
        return NavLocation(pno=pno, x_offset=x_offset, y_offset=y_offset)

    def _show_single_page(self, pno: int) -> None:
        """Make ``pno`` the sole visible page in SINGLE layout and resize the scene."""
        if self._layout is not PageLayout.SINGLE or not self._items:
            return
        pno = max(0, min(pno, len(self._items) - 1))
        if pno != self._current_page:
            self.put_down_text()
        for idx, item in enumerate(self._items):
            item.setVisible(idx == pno)
        item = self._items[pno]
        item.setPos(MARGIN, MARGIN)
        rect = item.boundingRect()
        new_scene_rect = QRectF(0, 0, rect.width() + 2 * MARGIN, rect.height() + 2 * MARGIN)
        size_changed = new_scene_rect != self.sceneRect()
        if size_changed:
            self.scene().setSceneRect(new_scene_rect)
        self._set_current_page(pno)
        if size_changed:
            if self._fit_mode == "width":
                self.fit_width()
            elif self._fit_mode == "page":
                self.fit_page()

    def goto_nav_location(self, location: NavLocation) -> None:
        """Restore a recorded page and scroll position from navigation history."""
        if not self._items:
            return
        self._stop_scroll_animation()
        pno = max(0, min(location.pno, len(self._items) - 1))
        self._programmatic_scroll = True
        try:
            if self._layout is PageLayout.SINGLE:
                self._show_single_page(pno)
            zoom = max(self._zoom, 0.01)
            item = self._items[pno]
            vbar = self.verticalScrollBar()
            hbar = self.horizontalScrollBar()
            target_y = int(round((self._offsets[pno] + location.y_offset) * zoom))
            target_x = int(round((item.pos().x() + location.x_offset) * zoom))
            vbar.setValue(max(vbar.minimum(), min(vbar.maximum(), target_y)))
            hbar.setValue(max(hbar.minimum(), min(hbar.maximum(), target_x)))
            self._set_current_page(pno)
        finally:
            self._programmatic_scroll = False
        self._refresh_visible()

    def goto_page(self, pno: int) -> None:
        if not self._items:
            return
        self._stop_scroll_animation()
        pno = max(0, min(pno, len(self._items) - 1))
        self._programmatic_scroll = True
        try:
            if self._layout is PageLayout.SINGLE:
                self._show_single_page(pno)
                self.verticalScrollBar().setValue(self.verticalScrollBar().minimum())
            else:
                if self._layout is PageLayout.FACING and pno in self._page_row:
                    top = self._row_tops[self._page_row[pno]] - MARGIN / 2
                else:
                    top = self._offsets[pno] - MARGIN / 2
                self.verticalScrollBar().setValue(int(round(top * self._zoom)))
                self._set_current_page(pno)
        finally:
            self._programmatic_scroll = False
        self._refresh_visible()

    def goto_position(self, pno: int, y: float | None = None, *, smooth: bool = False) -> None:
        """Scroll to a point on a page - used by chapters and internal hyperlinks."""
        if not self._items:
            return
        self._stop_scroll_animation()
        pno = max(0, min(pno, len(self._items) - 1))
        offset = 0.0 if y is None or y < 0 else max(0.0, float(y) - 8.0)
        bar = self.verticalScrollBar()
        if self._layout is PageLayout.SINGLE:
            self._programmatic_scroll = True
            try:
                self._show_single_page(pno)
                top = self._offsets[pno] + offset - MARGIN / 2
                target = max(bar.minimum(), min(bar.maximum(), int(round(top * self._zoom))))
                bar.setValue(target)
                self._set_current_page(pno)
            finally:
                self._programmatic_scroll = False
            self._refresh_visible()
            return
        top = self._offsets[pno] + offset - MARGIN / 2
        target = max(bar.minimum(), min(bar.maximum(), int(round(top * self._zoom))))
        if not smooth or bar.value() == target:
            self._programmatic_scroll = True
            try:
                bar.setValue(target)
                self._set_current_page(pno)
            finally:
                self._programmatic_scroll = False
            self._refresh_visible()
            return
        anim = QPropertyAnimation(bar, b"value", self)
        anim.setDuration(SMOOTH_SCROLL_MS)
        anim.setStartValue(bar.value())
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        def _finish() -> None:
            if self._scroll_anim is anim:
                self._scroll_anim = None
                self._scroll_target_page = None
            self._programmatic_scroll = True
            try:
                bar.setValue(target)
                self._set_current_page(pno)
            finally:
                self._programmatic_scroll = False
            self._refresh_visible()
            anim.deleteLater()

        anim.finished.connect(_finish)
        self._scroll_anim = anim
        self._scroll_target_page = pno
        anim.start()

    def next_page(self) -> None:
        if not self._items:
            return
        if self._layout is PageLayout.FACING and self._spread_rows:
            row_idx = self._page_row.get(self._current_page, 0)
            if row_idx + 1 < len(self._spread_rows):
                self.goto_page(self._spread_rows[row_idx + 1][0])
            return
        self.goto_page(self._current_page + 1)

    def prev_page(self) -> None:
        if not self._items:
            return
        if self._layout is PageLayout.FACING and self._spread_rows:
            row_idx = self._page_row.get(self._current_page, 0)
            if row_idx > 0:
                self.goto_page(self._spread_rows[row_idx - 1][0])
            return
        self.goto_page(self._current_page - 1)

    def _page_at_viewport_top(self) -> int:
        """Page occupying the top third of the viewport - what the user is reading."""
        if not self._offsets:
            return 0
        if self._layout is PageLayout.SINGLE:
            return max(0, min(self._current_page, len(self._items) - 1))
        probe = self.mapToScene(0, int(self.viewport().height() * 0.33)).y()
        if self._layout is PageLayout.FACING and self._spread_rows:
            best_row = 0
            for row_idx, top in enumerate(self._row_tops):
                if top <= probe:
                    best_row = row_idx
                else:
                    break
            row = self._spread_rows[best_row]
            if self._current_page in row:
                return self._current_page
            return row[0]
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
        if not self._programmatic_scroll:
            self._set_current_page(self._page_at_viewport_top())
        self._reposition_form_editor()
        self._settle.start()

    def _on_page_ready(self, pno: int, _zoom: float) -> None:
        if 0 <= pno < len(self._items):
            self._items[pno].update()

    def visible_pages(self) -> list[int]:
        if not self._items:
            return []
        area = self.mapToScene(self.viewport().rect()).boundingRect()
        return [
            item.pno
            for item in self._items
            if item.isVisible() and item.sceneBoundingRect().intersects(area)
        ]

    def _refresh_visible(self) -> None:
        if self.renderer is None or not self._items:
            return
        visible = self.visible_pages() or [self._current_page]
        first, last = min(visible), max(visible)
        zoom = self.render_zoom()
        prefetch = PREFETCH * 2 if self._layout is PageLayout.FACING else PREFETCH
        # Visible pages first, then the prefetch ring, so the queue is in priority order.
        for pno in visible:
            self.renderer.request(pno, zoom)
        for pno in range(max(0, first - prefetch), min(len(self._items), last + prefetch + 1)):
            self.renderer.request(pno, zoom)

    def invalidate_page(self, pno: int) -> None:
        if self.renderer is not None:
            self.renderer.invalidate(pno)
        if self._doc is not None and 0 <= pno < len(self._items):
            rect = self._doc.page_rect(pno)
            item_rect = self._items[pno].boundingRect()
            if (
                abs(item_rect.width() - rect.width) > 0.01
                or abs(item_rect.height() - rect.height) > 0.01
            ):
                self.relayout()
                return
            self._items[pno].update()
        self._refresh_visible()

    # -- overlays (annotation tools hook in here) ---------------------------

    def paint_overlays(self, painter: QPainter, pno: int, rect: QRectF) -> None:
        """Draw tool previews and the text-box selection frame over the page."""
        self._paint_patch(painter, pno)
        self._paint_search(painter, pno)
        self._paint_text_selection(painter, pno, rect)
        self._paint_form_fields(painter, pno)
        self._paint_hover_link(painter, pno)
        self._paint_hover_block(painter, pno)
        self._paint_selection(painter, pno)
        self._paint_new_box(painter, pno)
        self._paint_shape_preview(painter, pno)
        if pno != self._hl_page or not self._hl_rects:
            return
        painter.save()
        if self._hl_tool in (Tool.UNDERLINE, Tool.SQUIGGLY, Tool.REDACT):
            pen = QPen(QColor(self.draw_color if self._hl_tool is not Tool.REDACT else "#d32f2f"))
            pen.setWidthF(1.2)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for preview in self._hl_rects:
                if self._hl_tool is Tool.REDACT:
                    shade = QColor(0, 0, 0, 90)
                    painter.fillRect(preview, shade)
                    painter.drawRect(preview)
                    continue
                y = preview.bottom() - 0.5
                if self._hl_tool is Tool.UNDERLINE:
                    painter.drawLine(QPointF(preview.left(), y), QPointF(preview.right(), y))
                else:
                    _draw_squiggle(painter, preview.left(), preview.right(), y)
        elif self._hl_tool is Tool.STRIKETHROUGH:
            pen = QPen(QColor(self.strikethrough_color))
            pen.setWidthF(1.5)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for preview in self._hl_rects:
                if preview.height() > preview.width():
                    x = (preview.left() + preview.right()) / 2.0
                    painter.drawLine(QPointF(x, preview.top()), QPointF(x, preview.bottom()))
                else:
                    y = (preview.top() + preview.bottom()) / 2.0
                    painter.drawLine(QPointF(preview.left(), y), QPointF(preview.right(), y))
        elif self._tool is Tool.UNDERLINE:
            pen = QPen(QColor(self.underline_color))
            pen.setWidthF(1.5)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for preview in self._hl_rects:
                y = preview.bottom() - 0.75
                painter.drawLine(QPointF(preview.left(), y), QPointF(preview.right(), y))
        elif self._tool is Tool.SQUIGGLY:
            pen = QPen(QColor(self.squiggly_color))
            pen.setWidthF(1.25)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for preview in self._hl_rects:
                y = preview.bottom() - 1.0
                path = QPainterPath(QPointF(preview.left(), y))
                step = 3.0
                x = preview.left()
                up = True
                while x < preview.right():
                    nx = min(x + step, preview.right())
                    ny = y - 1.4 if up else y + 1.4
                    path.lineTo(QPointF(nx, ny))
                    x = nx
                    up = not up
                painter.drawPath(path)
        elif self._tool is Tool.REDACT:
            pen = QPen(QColor("#dc2626"))
            pen.setWidthF(1.5)
            painter.setPen(pen)
            painter.setBrush(QColor(220, 38, 38, 45))
            for preview in self._hl_rects:
                box = preview.intersected(rect)
                if box.isEmpty():
                    continue
                painter.drawRect(box)
                painter.drawLine(box.topLeft(), box.bottomRight())
                painter.drawLine(box.topRight(), box.bottomLeft())
        else:
            # Multiply is what makes the preview read like a marker pen: the paper takes
            # the colour while the text underneath stays legible.
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(self.highlight_color))
            for preview in self._hl_rects:
                painter.drawRect(preview.intersected(rect))
        painter.restore()

    # -- find -----------------------------------------------------------------

    def set_search_matches(self, matches: list, current: int = -1) -> None:
        """Show Ctrl+F hits; ``current`` (an index into ``matches``) stands out."""
        touched = set(self._search_hits)
        self._search_hits = {}
        for index, match in enumerate(matches):
            rects = [QRectF(x0, y0, x1 - x0, y1 - y0) for x0, y0, x1, y1 in match.rects]
            self._search_hits.setdefault(match.pno, []).append((index, rects))
        self._search_current = current
        for pno in touched | set(self._search_hits):
            if 0 <= pno < len(self._items):
                self._items[pno].update()

    def show_search_match(self, match) -> None:
        """Scroll a hit into view, centring it unless it is already on screen."""
        if not (0 <= match.pno < len(self._items)) or not match.rects:
            return
        self._stop_scroll_animation()
        if self._layout is PageLayout.SINGLE and match.pno != self._current_page:
            self._show_single_page(match.pno)
        item = self._items[match.pno]
        area = QRectF()
        for x0, y0, x1, y1 in match.rects:
            area = area.united(QRectF(x0, y0, x1 - x0, y1 - y0))
        target = item.mapRectToScene(area)
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        if not visible.contains(target):
            self._programmatic_scroll = True
            try:
                self.centerOn(target.center())
            finally:
                self._programmatic_scroll = False
        self._set_current_page(match.pno)
        self._settle.start()

    def _paint_search(self, painter: QPainter, pno: int) -> None:
        hits = self._search_hits.get(pno)
        if not hits:
            return
        painter.save()
        # Multiply, like the highlighter: the text under a hit stays readable.
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
        painter.setPen(Qt.PenStyle.NoPen)
        wash = QColor(self.colors.get("search_hit", self.colors["accent2"]))
        wash.setAlpha(SEARCH_ALPHA)
        current = QColor(self.colors.get("search_current", "#ff6f00"))
        current.setAlpha(SEARCH_CURRENT_ALPHA)
        for index, rects in hits:
            painter.setBrush(current if index == self._search_current else wash)
            for rect in rects:
                painter.drawRect(rect)
        painter.restore()

    # -- tools --------------------------------------------------------------

    @property
    def tool(self) -> Tool:
        return self._tool

    def set_tool(self, tool: Tool) -> None:
        # Picking up any tool puts down whatever was being typed.
        self.put_down_text()
        if tool not in TEXT_SWEEP_TOOLS:
            self._end_highlight(commit=False)
        self._shape_page = None
        self._ink_page = None
        self._ink_points = []
        if tool is not Tool.SELECT:
            self.clear_selection()
            self._set_hover_form_field(None)
        if tool not in (Tool.SELECT, Tool.TEXT_SELECT):
            self.clear_text_selection()
        if tool is not Tool.PAGE_TEXT:
            self._set_hover_block(None, None)
        if tool not in (Tool.SELECT, Tool.HAND):
            self._set_hover_link(None)
        self._pending_link = None
        previous_tool = self._tool
        self._tool = tool
        if (previous_tool is Tool.SELECT) != (tool is Tool.SELECT):
            for item in self._items:
                item.update()
        if tool in (Tool.SELECT, Tool.HAND):
            # Dragging empty space pans; in SELECT presses on a box are intercepted.
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            cursor = (
                Qt.CursorShape.IBeamCursor
                if tool in (Tool.TEXT, Tool.PAGE_TEXT, Tool.TEXT_SELECT)
                else (
                    Qt.CursorShape.PointingHandCursor
                    if tool is Tool.FORM
                    else Qt.CursorShape.CrossCursor
                )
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
        return self._editor is not None

    @property
    def editor(self) -> InlineTextItem | None:
        """The open in-place editor, if there is one."""
        return self._editor

    @property
    def has_uncommitted_edit(self) -> bool:
        """Whether an open in-place or form field editor holds uncommitted changes."""
        if self._form_editor is not None and self._form_editor.is_modified:
            return True
        editor = self._editor
        if editor is None:
            return False
        text = editor.text()
        if self._page_block is not None:
            return bool(text.strip()) and text.strip() != self._page_block.text.strip()
        if self._edit_target is not None:
            return text != (self._editor_initial_text or "")
        return bool(text.strip())

    def _sync_uncommitted_edit(self) -> None:
        dirty = self.has_uncommitted_edit
        if dirty != self._has_uncommitted_edit:
            self._has_uncommitted_edit = dirty
            self.uncommittedEditChanged.emit(dirty)

    def set_text_style(self, fontsize: float, color: str, family: str) -> None:
        self.text_fontsize = float(fontsize)
        self.text_color = color
        self.text_family = family
        editor = self._editor
        if editor is not None and self._page_block is None:
            # Restyling while typing: keep the text and the rectangle, change the ink.
            # Page text is not restyled this way - it keeps the document's own face.
            editor.configure(
                editor.page_rect,
                editor.text(),
                FREETEXT_FONTS.get(family, "helv"),
                float(fontsize),
                QColor(color),
            )
            editor.activate()

    def _column_bounds_at(self, item: PageItem, page_point: QPointF) -> QRectF | None:
        """Horizontal column limits for wrapping a text annotation on ``item``."""
        if self._doc is None:
            return None
        min_w = max(MIN_BOX_W, 5.5 * float(self.text_fontsize))
        bounds = self._doc.column_wrap_bounds(
            item.pno, _to_point(page_point), min_width=min_w
        )
        if bounds is None:
            return None
        page = item.boundingRect()
        left = max(page.left(), min(bounds[0], page.right()))
        right = max(left, min(bounds[1], page.right()))
        if right - left < MIN_BOX_W:
            return None
        return QRectF(left, page.top(), right - left, page.height())

    def _compute_new_box_rect(
        self,
        item: PageItem,
        viewport_pos,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ) -> QRectF:
        """Compute the candidate new text-box rectangle, clamped to its column unless Shift is held."""
        end = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(viewport_pos)))
        bounds = (
            None
            if (modifiers & Qt.KeyboardModifier.ShiftModifier)
            else self._new_box_bounds
        )
        if bounds is not None:
            end.setX(min(max(end.x(), bounds.left()), bounds.right()))
        return QRectF(self._new_box_start, end).normalized()

    def begin_text(self, item: PageItem, viewport_pos, page_rect: QRectF | None = None) -> None:
        """Open an editable text box, either at a click point or in a dragged rectangle.

        On multi-column pages, a click inside (or aligned with) a column sizes and
        clamps the box horizontally to that column so the annotation wraps strictly
        within the appropriate column rather than bleeding across the gutter.
        """
        if page_rect is None:
            origin = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(viewport_pos)))
            page = item.boundingRect()
            col_bounds = self._column_bounds_at(item, origin)
            if col_bounds is not None:
                min_w = min(
                    col_bounds.width(),
                    max(MIN_BOX_W, 5.5 * float(self.text_fontsize)),
                )
                width = min(
                    DEFAULT_BOX_WIDTH_PT,
                    max(col_bounds.right() - origin.x(), min_w),
                )
                page_rect = QRectF(
                    origin, QSizeF(width, LINE_FACTOR * float(self.text_fontsize))
                )
                page_rect = _clamp_rect(page_rect, col_bounds)
            else:
                width = min(DEFAULT_BOX_WIDTH_PT, max(page.right() - origin.x(), MIN_BOX_W))
                page_rect = QRectF(
                    origin, QSizeF(width, LINE_FACTOR * float(self.text_fontsize))
                )
                page_rect = _clamp_rect(page_rect, page)
        self._text_page = item.pno
        self._edit_target = None
        self._editor_initial_text = ""
        self._open_editor(
            item.pno,
            page_rect,
            "",
            FREETEXT_FONTS.get(self.text_family, "helv"),
            float(self.text_fontsize),
            QColor(self.text_color),
        )

    def edit_annot(self, annot: TextAnnot, caret_at: QPointF | None = None) -> None:
        """Edit an existing text box in place, hiding the baked-in appearance."""
        if not (0 <= annot.pno < len(self._items)):
            return
        self.cancel_text()
        self._edit_target = (annot.pno, annot.xref)
        self._text_page = None
        self._editor_initial_text = annot.text
        if self._doc is not None and self._doc.set_annot_hidden(annot.pno, annot.xref, True):
            self._hidden_annot = (annot.pno, annot.xref)
            self._rerender_page(annot.pno)
        self._open_editor(
            annot.pno,
            self._rect_of(annot),
            annot.text,
            annot.fontname,
            annot.fontsize,
            QColor.fromRgbF(*annot.color),
            caret_at=caret_at,
        )

    def _open_editor(
        self,
        pno: int,
        rect: QRectF,
        text: str,
        fontname: str,
        fontsize: float,
        color: QColor,
        caret_at: QPointF | None = None,
        family: str | None = None,
        line_height: float | None = None,
        baseline: float | None = None,
        justify: bool = False,
    ) -> None:
        editor = InlineTextItem(self._items[pno])
        editor.configure(
            rect,
            text,
            fontname,
            fontsize,
            color,
            family=family,
            line_height=line_height,
            baseline=baseline,
            justify=justify,
        )
        self._attach_editor(pno, editor, caret_at)

    def _attach_editor(
        self, pno: int, editor: InlineTextItem, caret_at: QPointF | None = None
    ) -> None:
        """Make a configured editor the live one, with the caret where it belongs."""
        if self._page_block is not None:
            editor.committed.connect(self._finish_page_text)
            editor.cancelled.connect(self.cancel_text)
        else:
            editor.committed.connect(self._finish_text)
            # Escape leaves a text box as it is. Only deleting it once selected, or
            # undoing it, takes it away.
            editor.cancelled.connect(editor.commit)
        self._editor = editor
        editor.document().contentsChanged.connect(self._sync_uncommitted_edit)
        self._sync_uncommitted_edit()
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        editor.activate()
        if caret_at is not None:
            editor.place_cursor_at(caret_at)
        self._items[pno].update()
        self.editingChanged.emit(True)

    def _rerender_page(self, pno: int) -> None:
        """Re-rasterise one page immediately, so nothing flashes as an editor opens."""
        if self.renderer is not None:
            self.renderer.invalidate(pno)
            self.renderer.render_now(pno, self.render_zoom())
        if 0 <= pno < len(self._items):
            self._items[pno].update()

    def cancel_text(self) -> None:
        self._close_editor()
        self.cancel_form_field()

    def commit_text(self) -> None:
        """Commit whichever in-place editor is open, if any."""
        editor = self._editor
        if editor is not None:
            editor.commit()

    def put_down_text(self) -> None:
        """Close the editor the way Escape does: a text box keeps what it holds, an
        edit to the page's own text is dropped. Any open form field editor commits."""
        self.commit_form_field()
        editor = self._editor
        if editor is None:
            return
        if self._page_block is None:
            editor.commit()
        else:
            self.cancel_text()

    @property
    def editing_page_text(self) -> bool:
        """Whether the open editor is rewriting the page's text rather than a box."""
        return self._editor is not None and self._page_block is not None

    def _close_editor(self) -> None:
        """Tear the editor down and put the annotation it was standing in for back."""
        editor = self._editor
        self._editor = None
        self._text_page = None
        self._edit_target = None
        self._editor_initial_text = None
        if editor is not None:
            editor.deactivate()
            scene = editor.scene()
            editor.setParentItem(None)
            if scene is not None:
                scene.removeItem(editor)
            editor.deleteLater()
        self._page_block = None
        patch = self._patch
        self._patch = None
        if patch is not None and 0 <= patch[0] < len(self._items):
            self._items[patch[0]].update()
        hidden = self._hidden_annot
        self._hidden_annot = None
        if hidden is not None and self._doc is not None:
            pno, xref = hidden
            self._doc.set_annot_hidden(pno, xref, False)
            self._rerender_page(pno)
        self._sync_uncommitted_edit()
        if self.isVisible():
            self.setFocus(Qt.FocusReason.OtherFocusReason)
        if editor is not None:
            self.editingChanged.emit(False)

    def _finish_text(self, text: str) -> None:
        editor = self._editor
        if editor is None:
            return
        rect = editor.page_rect
        # The rectangle is grown to the text the user can actually see, so what is
        # written into the PDF is what was on screen a moment ago.
        rect.setHeight(max(rect.height(), editor.content_height()))
        target = self._edit_target
        pno = self._text_page
        self._close_editor()

        if target is not None:
            self.annotTextChanged.emit(target[0], target[1], text)
            return
        if pno is None or not (0 <= pno < len(self._items)):
            return
        if not text.strip():
            return
        self.textCommitted.emit(
            pno,
            rect,
            text,
            float(self.text_fontsize),
            self.text_color,
            FREETEXT_FONTS.get(self.text_family, "helv"),
        )

    # -- editing the page's own text ----------------------------------------

    def block_at(self, item: PageItem, page_point: QPointF) -> TextBlock | None:
        """The paragraph of page text under a point, if any."""
        if self._doc is None:
            return None
        return self._doc.text_block_at(item.pno, _to_point(page_point))

    def begin_page_text(self, item: PageItem, page_point: QPointF) -> bool:
        """Edit the paragraph under the pointer, in place.

        Nothing on the page changes when it opens: the editor lays the paragraph out
        line for line as the page has it, and draws only the lines an edit has
        changed - the rest stay the page's own rendering. A line being replaced is
        covered in the paper's colour, sampled from the page as rendered, and nothing
        is written to the document until the edit is kept.
        """
        block = self.block_at(item, page_point)
        if block is None or self._doc is None:
            return False
        self.cancel_text()

        rect = QRectF(
            block.rect.x0, block.rect.y0, block.rect.width, block.rect.height
        )
        self._page_block = block
        # The cover goes over only the lines the edit replaces, and starts out over
        # none: opened, the paragraph is the page itself, untouched.
        self._patch = (item.pno, QRectF(), self._sample_paper(item, rect))
        # Every style the paragraph is set in gets a face the page will be
        # re-typeset in too, and the editor shares the re-typesetter's measure, so
        # nothing moves or changes style on being clicked.
        fonts = self._doc.edit_fonts(block)
        typesetter = Typesetter(block, fonts)
        box = typesetter.frame
        formats = [
            page_text_format(fonts[index], style, index, block.fontsize, STYLE_PROPERTY)
            for index, style in enumerate(block.styles)
        ]
        if box.alignment in (CENTER, RIGHT):
            paragraphs = [PageParagraph(box.left, box.left)]
        else:
            paragraphs = [
                PageParagraph(*block.starts(group)) for group in range(len(block.breaks))
            ]
        item.update()
        editor = InlineTextItem(self._items[item.pno])
        editor.configure_page_text(
            QRectF(box.left, block.rect.y0, box.right - box.left, block.rect.height),
            block.runs,
            formats,
            block.main,
            paragraphs,
            block.fontsize,
            QColor.fromRgbF(*block.color),
            line_height=block.pitch,
            baseline=block.lines[0].baseline,
            alignment=_QT_ALIGNMENT.get(box.alignment, Qt.AlignmentFlag.AlignLeft),
            typesetter=typesetter,
        )
        editor.replacedChanged.connect(item.update)
        self._attach_editor(item.pno, editor, caret_at=page_point)
        return True

    def _sample_paper(self, item: PageItem, rect: QRectF) -> QColor:
        """The colour of the paper behind a block: the commonest pixel in it.

        Text covers a minority of a paragraph's rectangle, so the most frequent colour
        in it is the background - which works on tinted paper and behind a wash, not
        only on white.
        """
        fallback = QColor(self.colors["page"])
        image = None
        if self.renderer is not None:
            image = self.renderer.get(item.pno, self.render_zoom()) or self.renderer.get_any(
                item.pno
            )
        if image is None or image.isNull():
            return fallback
        page = item.boundingRect()
        scale_x = image.width() / max(page.width(), 1.0)
        scale_y = image.height() / max(page.height(), 1.0)
        left, top = int(rect.left() * scale_x), int(rect.top() * scale_y)
        right = min(int(rect.right() * scale_x), image.width() - 1)
        bottom = min(int(rect.bottom() * scale_y), image.height() - 1)
        if right <= left or bottom <= top:
            return fallback
        step = max(1, int(((right - left) * (bottom - top) / PATCH_SAMPLES) ** 0.5))
        counts: dict[int, int] = {}
        for y in range(max(top, 0), bottom, step):
            for x in range(max(left, 0), right, step):
                pixel = image.pixel(x, y)
                counts[pixel] = counts.get(pixel, 0) + 1
        if not counts:
            return fallback
        return QColor.fromRgb(max(counts.items(), key=lambda item_: item_[1])[0])

    def _paint_patch(self, painter: QPainter, pno: int) -> None:
        if self._patch is None or self._patch[0] != pno:
            return
        block, editor = self._page_block, self._editor
        if block is None or editor is None:
            painter.fillRect(self._patch[1], self._patch[2])
            return
        for index in editor.replaced_lines():
            if 0 <= index < len(block.lines):
                painter.fillRect(_cover(block, index), self._patch[2])

    @property
    def hovered_link(self) -> PdfLink | None:
        return self._hover_link

    @property
    def hovered_form_field(self) -> FormField | None:
        return self._hover_form_field

    @property
    def form_editor_active(self) -> bool:
        return self._form_editor is not None

    @property
    def form_editor(self) -> FormFieldEditor | None:
        return self._form_editor

    # -- interactive PDF form fields ----------------------------------------

    def _paint_form_fields(self, painter: QPainter, pno: int) -> None:
        """Highlight interactive form fields subtly in Select mode."""
        if self._tool is not Tool.SELECT or self._doc is None:
            return
        fields = self._doc.form_fields(pno)
        if not fields:
            return
        hovered = self._hover_form_field
        accent = QColor(self.colors["accent"])
        tint = QColor(74, 144, 226, 26)
        hover_tint = QColor(accent)
        hover_tint.setAlpha(34)

        painter.save()
        for field in fields:
            if field.read_only:
                continue
            qrect = QRectF(
                field.rect.x0, field.rect.y0, field.rect.width, field.rect.height
            )
            is_hovered = (
                hovered is not None
                and hovered.pno == pno
                and hovered.xref == field.xref
            )
            if is_hovered:
                painter.fillRect(qrect, hover_tint)
                pen = QPen(accent)
                pen.setCosmetic(True)
                pen.setWidthF(1.5)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(qrect)
            else:
                painter.fillRect(qrect, tint)
                soft_border = QColor(74, 144, 226, 90)
                pen = QPen(soft_border)
                pen.setCosmetic(True)
                pen.setWidthF(1.0)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(qrect)
        painter.restore()

    def _sync_hover_tooltip(self) -> None:
        if self._hover_form_field is not None:
            tip = self._hover_form_field.tooltip_text
        elif self._hover_link is not None:
            tip = self._hover_link.preview_text
        else:
            tip = ""
        self.viewport().setToolTip(tip)
        if not tip:
            QToolTip.hideText()

    def _set_hover_form_field(self, field: FormField | None) -> None:
        previous = self._hover_form_field
        if field == previous:
            return
        self._hover_form_field = field
        for entry in (previous, field):
            if entry is not None and 0 <= entry.pno < len(self._items):
                self._items[entry.pno].update()
        self._sync_hover_tooltip()

    def _form_field_viewport_rect(self, field: FormField) -> QRect:
        item = self._items[field.pno]
        tl = self.mapFromScene(item.mapToScene(QPointF(field.rect.x0, field.rect.y0)))
        br = self.mapFromScene(item.mapToScene(QPointF(field.rect.x1, field.rect.y1)))
        return QRect(tl, br).normalized()

    def _reposition_form_editor(self, *_args) -> None:
        editor = self._form_editor
        if editor is None or not (0 <= editor.pno < len(self._items)):
            return
        editor.update_geometry(self._form_field_viewport_rect(editor.field), self._zoom)

    def begin_form_field(self, field: FormField, *, open_popup: bool = False) -> bool:
        """Open the on-page editor overlay for a text, combobox, or listbox field."""
        if (
            field.read_only
            or field.kind not in ("text", "combobox", "listbox")
            or not (0 <= field.pno < len(self._items))
        ):
            return False
        if (
            self._form_editor is not None
            and self._form_editor.pno == field.pno
            and self._form_editor.xref == field.xref
        ):
            self._form_editor.activate(open_popup=open_popup)
            return True

        self.commit_text()
        self.commit_form_field()
        self.clear_selection()
        self.clear_text_selection()

        # Refresh field snapshot from document in case a previous edit just committed.
        if self._doc is not None:
            latest = self._doc.find_form_field(field.pno, field.xref)
            if latest is None or latest.read_only:
                return False
            field = latest

        if self._layout is PageLayout.SINGLE and field.pno != self._current_page:
            self._show_single_page(field.pno)
        item = self._items[field.pno]
        target_scene = item.mapRectToScene(
            QRectF(field.rect.x0, field.rect.y0, field.rect.width, field.rect.height)
        )
        visible_scene = self.mapToScene(self.viewport().rect()).boundingRect()
        if not visible_scene.intersects(target_scene):
            self._programmatic_scroll = True
            try:
                self.centerOn(target_scene.center())
            finally:
                self._programmatic_scroll = False
            self._set_current_page(field.pno)

        editor = FormFieldEditor(field, self.colors["accent"], self.viewport())
        editor.committed.connect(self._finish_form_field)
        editor.cancelled.connect(self.cancel_form_field)
        editor.valueChanged.connect(lambda _val: self._sync_uncommitted_edit())
        editor.tabRequested.connect(
            lambda step, p=field.pno, x=field.xref: self._tab_form_field(p, x, step)
        )
        self._form_editor = editor
        self._reposition_form_editor()
        editor.activate(open_popup=open_popup)
        self._sync_uncommitted_edit()
        self.formEditingChanged.emit(True)
        return True

    def commit_form_field(self) -> None:
        """Commit the active form field overlay, if one is open."""
        editor = self._form_editor
        if editor is not None:
            editor.commit()

    def cancel_form_field(self) -> None:
        """Close the active form field overlay without applying changes."""
        self._close_form_editor()

    def _close_form_editor(self) -> None:
        editor = self._form_editor
        self._form_editor = None
        if editor is not None:
            editor.hide()
            editor.deleteLater()
        self._sync_uncommitted_edit()
        if self.isVisible():
            self.setFocus(Qt.FocusReason.OtherFocusReason)
        if editor is not None:
            self.formEditingChanged.emit(False)

    def _finish_form_field(
        self, pno: int, xref: int, old_value: str, new_value: str
    ) -> None:
        self._close_form_editor()
        if new_value != old_value:
            self.formFieldChanged.emit(pno, xref, old_value, new_value, None)

    def _activate_form_field(self, field: FormField, *, open_popup: bool = True) -> bool:
        """Handle clicking an interactive form field in Select mode."""
        if field.read_only or self._doc is None:
            return False
        self.clear_selection()
        self.clear_text_selection()
        if field.kind == "checkbox":
            before = field.value
            after = "Off" if field.is_checked else (field.on_state or "Yes")
            if after != before:
                self.formFieldChanged.emit(field.pno, field.xref, before, after, None)
            return True
        if field.kind == "radio":
            if field.is_checked:
                if field.no_toggle_off:
                    return True
                self.formFieldChanged.emit(field.pno, field.xref, field.value, "Off", None)
                return True
            prev = self._doc.radio_group_active(field.pno, field.xref)
            before = prev.value if prev is not None else "Off"
            before_target = (prev.pno, prev.xref) if prev is not None else None
            after = field.on_state or "Yes"
            self.formFieldChanged.emit(field.pno, field.xref, before, after, before_target)
            return True
        return self.begin_form_field(field, open_popup=open_popup)

    def _tab_form_field(self, pno: int, xref: int, step: int) -> None:
        """Advance focus to the next or previous editable form field in reading order."""
        if self._doc is None:
            return
        editable: list[FormField] = []
        for page_idx in range(self._doc.page_count):
            page_fields = [
                f
                for f in self._doc.form_fields(page_idx)
                if not f.read_only and f.kind in ("text", "combobox", "listbox")
            ]
            page_fields.sort(key=lambda f: (round(float(f.rect.y0) / 6.0), float(f.rect.x0)))
            editable.extend(page_fields)
        if not editable:
            return
        current_idx = next(
            (i for i, f in enumerate(editable) if f.pno == pno and f.xref == xref), -1
        )
        if current_idx < 0:
            next_field = editable[0]
        else:
            next_field = editable[(current_idx + step) % len(editable)]
        self.begin_form_field(next_field, open_popup=False)

    def _paint_hover_link(self, painter: QPainter, pno: int) -> None:
        """Highlight the clickable hyperlink area under the pointer."""
        link = self._hover_link
        if link is None or link.pno != pno:
            return
        rect = QRectF(link.rect.x0, link.rect.y0, link.rect.width, link.rect.height)
        painter.save()
        accent = QColor(self.colors["accent"])
        wash = QColor(accent)
        wash.setAlpha(28)
        painter.fillRect(rect, wash)
        pen = QPen(accent)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.drawLine(QPointF(rect.left(), rect.bottom()), QPointF(rect.right(), rect.bottom()))
        painter.restore()

    def _set_hover_link(self, link: PdfLink | None) -> None:
        previous = self._hover_link
        if link == previous:
            return
        self._hover_link = link
        for entry in (previous, link):
            if entry is not None and 0 <= entry.pno < len(self._items):
                self._items[entry.pno].update()
        self._sync_hover_tooltip()
        self.linkHovered.emit(link)

    def _activate_link(self, link: PdfLink) -> None:
        self._set_hover_link(None)
        self.linkActivated.emit(link)

    def _paint_hover_block(self, painter: QPainter, pno: int) -> None:
        """Outline the paragraph the page-text tool would open."""
        if self._hover_block is None or self._hover_block[0] != pno:
            return
        painter.save()
        pen = QPen(QColor(self.colors["accent"]))
        pen.setCosmetic(True)
        pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        wash = QColor(self.colors["accent2"])
        wash.setAlpha(24)
        painter.setBrush(wash)
        painter.drawRect(self._hover_block[1])
        painter.restore()

    def _set_hover_block(self, pno: int | None, rect: QRectF | None) -> None:
        previous = self._hover_block
        self._hover_block = None if pno is None or rect is None else (pno, rect)
        for entry in (previous, self._hover_block):
            if entry is not None and 0 <= entry[0] < len(self._items):
                self._items[entry[0]].update()

    def _update_block_hover(self, position) -> None:
        item = self.page_item_at(position)
        if item is None or self._editor is not None:
            self._set_hover_block(None, None)
            return
        block = self.block_at(item, item.mapFromScene(self.mapToScene(position)))
        if block is None:
            self._set_hover_block(None, None)
            return
        self._set_hover_block(
            item.pno,
            QRectF(block.rect.x0, block.rect.y0, block.rect.width, block.rect.height),
        )

    def _finish_page_text(self, text: str) -> None:
        block = self._page_block
        editor = self._editor
        if block is None or editor is None:
            return
        runs = editor.runs()
        self._close_editor()
        if text.strip() and text.strip() != block.text.strip():
            self.pageTextChanged.emit(block.pno, block, runs)

    # -- selection overlay --------------------------------------------------

    def _paint_selection(self, painter: QPainter, pno: int) -> None:
        selected = self._selected
        if selected is None or selected.pno != pno:
            return
        if self._editor is not None:
            # While a box is being edited it has to look exactly like a box that is
            # not being edited, so the frame and handles stay away.
            return
        accent = QColor(self.colors["accent"])
        accent2 = QColor(self.colors["accent2"])
        if isinstance(selected, MarkupAnnot):
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            frame = QPen(accent)
            frame.setCosmetic(True)
            frame.setWidth(2)
            frame.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(frame)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for box in selected.rects:
                qrect = QRectF(box.x0, box.y0, box.width, box.height).adjusted(
                    -1.0, -1.0, 1.0, 1.0
                )
                painter.drawRect(qrect)
            painter.restore()
            return
        live = self._drag_rect or self._rect_of(selected)
        scale = 1.0 / max(self._zoom, 0.01)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if self._drag_rect is not None:
            # Ghost of where the box is heading; the real one stays put until commit.
            if isinstance(selected, TextAnnot):
                self._paint_ghost(painter, selected, live)
            elif isinstance(selected, RedactAnnot):
                self._paint_redact_ghost(painter, live)

        frame = QPen(accent)
        frame.setCosmetic(True)
        frame.setWidth(1)
        frame.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(frame)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(live)
        if not _movable(selected):
            # Lines, ink and text markup are picked whole: a frame, but no grips.
            painter.restore()
            return

        size = HANDLE_PX * scale
        edge = QPen(QColor(self.colors["base"]))
        edge.setCosmetic(True)
        painter.setPen(edge)
        painter.setBrush(accent2)
        for point in handle_points(live).values():
            painter.drawRect(
                QRectF(point.x() - size / 2, point.y() - size / 2, size, size)
            )
        painter.restore()

    def _paint_ghost(self, painter: QPainter, annot: TextAnnot, live: QRectF) -> None:
        """A translucent preview of the box contents at the dragged position."""
        painter.save()
        wash = QColor(self.colors["accent2"])
        wash.setAlpha(38)
        painter.fillRect(live, wash)
        if not isinstance(annot, TextAnnot):
            painter.restore()
            return
        font = QFont(qt_family(annot.fontname))
        font.setPointSizeF(max(annot.fontsize, 1.0) * 0.75)
        painter.setFont(font)
        ink = QColor.fromRgbF(*annot.color)
        ink.setAlpha(150)
        painter.setPen(ink)
        painter.drawText(
            live.adjusted(3, 3, -3, -3),
            int(Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignTop),
            annot.text,
        )
        painter.restore()

    def _paint_redact_ghost(self, painter: QPainter, live: QRectF) -> None:
        """A translucent preview of a pending redaction box at the dragged position."""
        painter.save()
        pen = QPen(QColor("#dc2626"))
        pen.setWidthF(1.25)
        painter.setPen(pen)
        painter.setBrush(QColor(220, 38, 38, 48))
        painter.drawRect(live)
        painter.drawLine(live.topLeft(), live.bottomRight())
        painter.drawLine(live.topRight(), live.bottomLeft())
        painter.restore()

    def _paint_text_selection(self, painter: QPainter, pno: int, rect: QRectF) -> None:
        if pno != self._text_sel_page or not self._text_sel_rects:
            return
        painter.save()
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
        painter.setPen(Qt.PenStyle.NoPen)
        wash = QColor(self.colors["accent"])
        wash.setAlpha(TEXT_SELECT_ALPHA)
        painter.setBrush(wash)
        for sel in self._text_sel_rects:
            painter.drawRect(sel.intersected(rect))
        painter.restore()

    def _paint_new_box(self, painter: QPainter, pno: int) -> None:
        if self._new_box_page != pno or self._new_box_rect is None:
            return
        painter.save()
        pen = QPen(QColor(self.colors["accent"]))
        pen.setCosmetic(True)
        pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        wash = QColor(self.colors["accent2"])
        wash.setAlpha(30)
        painter.setBrush(wash)
        painter.drawRect(self._new_box_rect)
        painter.restore()

    # -- selection ----------------------------------------------------------

    def _rect_of(self, annot) -> QRectF:
        rect = annot.rect
        if not isinstance(annot, (TextAnnot, RedactAnnot, MarkupAnnot)) and self._doc is not None:
            rect = self._doc.to_display_rect(annot.pno, rect)
        return QRectF(rect.x0, rect.y0, rect.width, rect.height)

    @property
    def selected_annot(self) -> TextAnnot | RedactAnnot | MarkupAnnot | None:
        return (
            self._selected
            if isinstance(self._selected, (TextAnnot, RedactAnnot, MarkupAnnot))
            else None
        )

    @property
    def selected_any(self) -> "TextAnnot | RedactAnnot | MarkupAnnot | AnnotInfo | None":
        """Whatever annotation is selected: a text box, redaction, markup, shape, stamp, note..."""
        return self._selected

    def _pick(
        self, pno: int, point: QPointF
    ) -> "TextAnnot | RedactAnnot | MarkupAnnot | AnnotInfo | None":
        """The annotation a click lands on: text box, redaction, markup, then anything else."""
        if self._doc is None:
            return None
        pt = _to_point(point)
        annot = self._doc.text_annot_at(pno, pt)
        if annot is not None:
            return annot
        redact = self._doc.redact_annot_at(pno, pt)
        if redact is not None:
            return redact
        markup = self._doc.markup_annot_at(pno, pt)
        if markup is not None:
            return markup
        return self._doc.annot_at(pno, self._doc.to_page_point(pno, pt))

    def select_annot(
        self, annot: "TextAnnot | RedactAnnot | MarkupAnnot | AnnotInfo | None"
    ) -> None:
        if annot is not None:
            self.clear_text_selection()
        previous = self._selected
        self._selected = annot
        for item in (previous, annot):
            if item is not None and 0 <= item.pno < len(self._items):
                self._items[item.pno].update()
        if annot is None:
            self.selectionChanged.emit(-1, -1)
        else:
            self.selectionChanged.emit(annot.pno, annot.xref)

    def clear_selection(self) -> None:
        if self._selected is not None:
            self.select_annot(None)

    def refresh_selection(self) -> None:
        """Re-read the selected annotation from the document after it changed."""
        if self._selected is None or self._doc is None:
            return
        previous = self._selected
        if isinstance(previous, TextAnnot):
            current = self._doc.find_text_annot(previous.pno, previous.xref)
        elif isinstance(previous, RedactAnnot):
            current = self._doc.find_redact_annot(previous.pno, previous.xref)
        elif isinstance(previous, MarkupAnnot):
            current = self._doc.find_markup_annot(previous.pno, previous.xref)
        else:
            current = self._doc.find_annot(previous.pno, previous.xref)
        self._selected = current
        if current is None:
            if 0 <= previous.pno < len(self._items):
                self._items[previous.pno].update()
            self.selectionChanged.emit(-1, -1)
        else:
            self._items[current.pno].update()
            if current != previous:
                self.selectionChanged.emit(current.pno, current.xref)

    def select_xref(self, pno: int, xref: int) -> None:
        if self._doc is None:
            return
        annot = (
            self._doc.find_text_annot(pno, xref)
            or self._doc.find_redact_annot(pno, xref)
            or self._doc.find_markup_annot(pno, xref)
            or self._doc.find_annot(pno, xref)
        )
        self.select_annot(annot)

    def show_annot(
        self, pno: int, xref: int
    ) -> "TextAnnot | RedactAnnot | MarkupAnnot | AnnotInfo | None":
        """Scroll an annotation into view and select it."""
        if self._doc is None or not (0 <= pno < len(self._items)):
            return None
        annot = (
            self._doc.find_text_annot(pno, xref)
            or self._doc.find_redact_annot(pno, xref)
            or self._doc.find_markup_annot(pno, xref)
            or self._doc.find_annot(pno, xref)
        )
        if annot is None:
            return None
        self._stop_scroll_animation()
        if self._layout is PageLayout.SINGLE and pno != self._current_page:
            self._show_single_page(pno)
        item = self._items[pno]
        area = self._rect_of(annot)
        if area.isEmpty():
            area = QRectF(area.x(), area.y(), 1.0, 1.0)
        target = item.mapRectToScene(area)
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        if pno != self._current_page or not visible.contains(target):
            self._programmatic_scroll = True
            try:
                self.centerOn(target.center())
            finally:
                self._programmatic_scroll = False
        self._set_current_page(pno)
        self._settle.start()
        self.select_annot(annot)
        return annot

    def _handle_at(self, pno: int, point: QPointF) -> Handle | None:
        """Which grip (if any) is under a page-space point."""
        selected = self._selected
        if selected is None or selected.pno != pno or not _movable(selected):
            return None
        rect = self._rect_of(selected)
        tolerance = HANDLE_GRAB_PX / max(self._zoom, 0.01)
        for handle, centre in handle_points(rect).items():
            if (
                abs(centre.x() - point.x()) <= tolerance
                and abs(centre.y() - point.y()) <= tolerance
            ):
                return handle
        return Handle.MOVE if rect.contains(point) else None

    def delete_selected(self) -> None:
        if self._selected is not None:
            self.annotDeleteRequested.emit(self._selected.pno, self._selected.xref)

    def edit_selected(self) -> None:
        """Open the in-place editor on the selected box (or a note's text)."""
        if isinstance(self._selected, TextAnnot):
            self.edit_annot(self._selected)
        elif self._selected is not None:
            self.annotEditRequested.emit(self._selected.pno, self._selected.xref)

    # -- page text selection ------------------------------------------------

    @property
    def selected_text(self) -> str:
        return self._text_sel_text

    @property
    def selected_text_rects(self) -> list[QRectF]:
        return list(self._text_sel_rects)

    @property
    def has_text_selection(self) -> bool:
        return bool(self._text_sel_text and self._text_sel_rects)

    def clear_text_selection(self) -> None:
        pno = self._text_sel_page
        had_text = bool(self._text_sel_text)
        self._text_sel_dragging = False
        self._text_sel_page = None
        self._text_sel_rects = []
        self._text_sel_text = ""
        if pno is not None and 0 <= pno < len(self._items):
            self._items[pno].update()
        if had_text:
            self.textSelectionChanged.emit("")

    def copy_selected_text(self) -> bool:
        if not self._text_sel_text:
            return False
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return False
        clipboard.setText(self._text_sel_text, QClipboard.Mode.Clipboard)
        if clipboard.supportsSelection():
            clipboard.setText(self._text_sel_text, QClipboard.Mode.Selection)
        return True

    def _update_text_selection(self, viewport_pos) -> None:
        if self._text_sel_page is None or self._doc is None:
            return
        item = self._items[self._text_sel_page]
        end = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(viewport_pos)))
        rects, text = self._doc.snap_selection_with_text(
            self._text_sel_page,
            _to_point(self._text_sel_start),
            _to_point(end),
        )
        self._text_sel_rects = [QRectF(r.x0, r.y0, r.width, r.height) for r in rects]
        self._text_sel_text = text
        item.update()

    def _end_text_selection(self, viewport_pos) -> None:
        self._text_sel_dragging = False
        travel = max(
            abs(viewport_pos.x() - self._text_sel_origin.x()),
            abs(viewport_pos.y() - self._text_sel_origin.y()),
        )
        if travel < DRAG_SLOP_PX:
            self.clear_text_selection()
            return
        self._update_text_selection(viewport_pos)
        if self._text_sel_text:
            self.textSelectionChanged.emit(self._text_sel_text)
        else:
            self.clear_text_selection()

    def _apply_text_selection(
        self, pno: int, rects: list, text: str
    ) -> bool:
        """Apply a computed page text selection (word, line, or full page)."""
        prev_page = self._text_sel_page
        if prev_page is not None and prev_page != pno and 0 <= prev_page < len(self._items):
            self._items[prev_page].update()
        if not text or not rects:
            self.clear_text_selection()
            return False
        self._text_sel_dragging = False
        self._text_sel_page = pno
        self._text_sel_rects = [QRectF(r.x0, r.y0, r.width, r.height) for r in rects]
        self._text_sel_text = text
        if 0 <= pno < len(self._items):
            self._items[pno].update()
        self.textSelectionChanged.emit(text)
        return True

    def select_all_page_text(self, pno: int | None = None) -> bool:
        """Select every word on ``pno`` (default: current page) in reading order."""
        if self._doc is None or not self._items:
            return False
        target = self._current_page if pno is None else pno
        if not (0 <= target < len(self._items)):
            return False
        self.clear_selection()
        rects, text = self._doc.all_page_text_selection(target)
        return self._apply_text_selection(target, rects, text)

    # -- highlight & strikethrough tools ------------------------------------

    def set_highlight_color(self, color: str) -> None:
        self.highlight_color = color

    def set_strikethrough_color(self, color: str) -> None:
        self.strikethrough_color = color

    def set_strikeout_color(self, color: str) -> None:
        self.strikethrough_color = color

    def set_underline_color(self, color: str) -> None:
        self.underline_color = color

    def set_squiggly_color(self, color: str) -> None:
        self.squiggly_color = color

    def set_redact_color(self, color: str) -> None:
        self.redact_color = color

    @property
    def strikeout_color(self) -> str:
        return self.strikethrough_color

    @strikeout_color.setter
    def strikeout_color(self, color: str) -> None:
        self.strikethrough_color = color

    def _clamp_to_page(self, item: PageItem, point: QPointF) -> QPointF:
        page = item.boundingRect()
        return QPointF(
            min(max(point.x(), page.left()), page.right()),
            min(max(point.y(), page.top()), page.bottom()),
        )

    def _update_highlight(self, viewport_pos, *, force_rect: bool = False) -> None:
        """Recompute the snapped selection (or rectangular region) for the current drag."""
        if self._hl_page is None or self._doc is None:
            return
        item = self._items[self._hl_page]
        end = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(viewport_pos)))
        if self._tool is Tool.REDACT and (self._redact_rect_mode or force_rect):
            self._hl_rects = [QRectF(self._hl_start, end).normalized()]
            item.update()
            return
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
        self._redact_rect_mode = False
        if pno is not None and 0 <= pno < len(self._items):
            self._items[pno].update()
        if commit and pno is not None and rects:
            tool = self._hl_tool
            if tool is Tool.STRIKETHROUGH:
                self.strikethroughRequested.emit(pno, rects)
            elif tool is Tool.UNDERLINE:
                self.underlineRequested.emit(pno, rects)
            elif tool is Tool.SQUIGGLY:
                self.squigglyRequested.emit(pno, rects)
            elif tool is Tool.REDACT:
                valid = [r for r in rects if r.width() >= 2.0 and r.height() >= 2.0]
                if valid:
                    self.redactionRequested.emit(pno, valid)
            else:
                self.highlightRequested.emit(pno, rects)

    # -- drawing tools -------------------------------------------------------

    def set_draw_style(self, color: str, width: float) -> None:
        self.draw_color = color
        self.draw_width = float(width)

    def _paint_shape_preview(self, painter: QPainter, pno: int) -> None:
        """The shape, line or freehand stroke being dragged out, before it is kept."""
        if self._ink_page == pno and len(self._ink_points) > 1:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            pen = QPen(QColor(self.draw_color))
            pen.setWidthF(self.draw_width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline(self._ink_points)
            painter.restore()
        if self._shape_page != pno:
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(self.draw_color))
        pen.setWidthF(self.draw_width)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        rect = QRectF(self._shape_start, self._shape_end).normalized()
        if self._tool in LINE_TOOLS:
            painter.drawLine(self._shape_start, self._shape_end)
        elif self._tool is Tool.ELLIPSE:
            painter.drawEllipse(rect)
        elif self._tool is Tool.RECT:
            painter.drawRect(rect)
        else:
            outline = QPen(QColor(self.colors["accent"]))
            outline.setCosmetic(True)
            outline.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(outline)
            wash = QColor(self.colors["accent2"])
            wash.setAlpha(30)
            painter.setBrush(wash)
            painter.drawRect(rect)
        painter.restore()

    def _end_shape(self, position) -> None:
        pno, start = self._shape_page, QPointF(self._shape_start)
        self._shape_page = None
        if pno is None:
            return
        item = self._items[pno]
        end = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(position)))
        item.update()
        travel = max(
            abs(position.x() - self._shape_origin.x()), abs(position.y() - self._shape_origin.y())
        )
        tool = self._tool
        if tool in LINE_TOOLS:
            if travel >= DRAG_SLOP_PX:
                self.lineRequested.emit(pno, start, end, tool is Tool.ARROW)
            return
        rect = QRectF(start, end).normalized()
        if travel < DRAG_SLOP_PX or rect.width() < 4 or rect.height() < 4:
            if tool not in (Tool.STAMP, Tool.IMAGE):
                return
            # A plain click places a stamp or picture at a sensible default size,
            # centred on the click.
            width = 170.0 if tool is Tool.STAMP else 160.0
            height = 56.0 if tool is Tool.STAMP else width / max(self.image_aspect, 0.05)
            rect = QRectF(start.x() - width / 2, start.y() - height / 2, width, height)
            rect = _clamp_rect(rect, item.boundingRect())
        kind = {
            Tool.RECT: "rect",
            Tool.ELLIPSE: "ellipse",
            Tool.STAMP: "stamp",
            Tool.IMAGE: "image",
        }[tool]
        self.shapeRequested.emit(pno, kind, rect)

    def _end_ink(self) -> None:
        pno, points = self._ink_page, list(self._ink_points)
        self._ink_page = None
        self._ink_points = []
        if pno is None:
            return
        self._items[pno].update()
        if len(points) >= 2:
            self.inkRequested.emit(pno, [(p.x(), p.y()) for p in points])

    def _update_field_hover(self, position) -> None:
        """A pointing hand over a fillable field, an arrow elsewhere."""
        cursor = Qt.CursorShape.ArrowCursor
        item = self.page_item_at(position)
        if item is not None and self._doc is not None:
            point = item.mapFromScene(self.mapToScene(position))
            if self._doc.field_at(item.pno, _to_point(point)) is not None:
                cursor = Qt.CursorShape.PointingHandCursor
        if self.viewport().cursor().shape() != cursor:
            self.viewport().setCursor(cursor)

    # -- events -------------------------------------------------------------

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self._stop_scroll_animation()
        self._pending_link = None
        position = event.position().toPoint()
        if self._form_editor is not None:
            self.commit_form_field()
        if self._editor is not None:
            scene_point = self.mapToScene(position)
            if self._editor.sceneBoundingRect().contains(scene_point):
                # Inside the box: the editor places the caret or starts a selection.
                super().mousePressEvent(event)
                return
            # Clicking away keeps what was typed, the way PDF-XChange does, and the
            # click then goes on to do whatever it would normally have done.
            self._editor.commit()
        item = self.page_item_at(position)

        if self._tool is Tool.TEXT:
            if item is not None:
                self._new_box_page = item.pno
                self._new_box_start = self._clamp_to_page(
                    item, item.mapFromScene(self.mapToScene(position))
                )
                self._new_box_origin = position
                self._new_box_rect = None
                self._new_box_bounds = (
                    None
                    if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                    else self._column_bounds_at(item, self._new_box_start)
                )
                if self._new_box_bounds is not None:
                    self._new_box_start.setX(
                        min(
                            max(self._new_box_start.x(), self._new_box_bounds.left()),
                            self._new_box_bounds.right(),
                        )
                    )
                event.accept()
                return
        elif self._tool is Tool.PAGE_TEXT:
            if item is not None:
                page_point = item.mapFromScene(self.mapToScene(position))
                self._set_hover_block(None, None)
                if self.begin_page_text(item, page_point):
                    event.accept()
                    return
        elif self._tool in BOX_TOOLS or self._tool in LINE_TOOLS:
            if item is not None:
                point = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(position)))
                self._shape_page = item.pno
                self._shape_start = point
                self._shape_end = point
                self._shape_origin = QPointF(position)
                event.accept()
                return
        elif self._tool is Tool.INK:
            if item is not None:
                point = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(position)))
                self._ink_page = item.pno
                self._ink_points = [point]
                event.accept()
                return
        elif self._tool is Tool.NOTE:
            if item is not None:
                point = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(position)))
                self.noteRequested.emit(item.pno, point)
                event.accept()
                return
        elif self._tool is Tool.FORM:
            if item is not None and self._doc is not None:
                point = item.mapFromScene(self.mapToScene(position))
                field = self._doc.field_at(item.pno, _to_point(point))
                if field is not None:
                    self.fieldActivated.emit(
                        item.pno, field.xref, QPointF(self.viewport().mapToGlobal(position))
                    )
                    event.accept()
                    return
        elif self._tool in TEXT_SWEEP_TOOLS:
            if item is not None:
                self._hl_tool = self._tool
                self._hl_page = item.pno
                self._hl_start = self._clamp_to_page(
                    item, item.mapFromScene(self.mapToScene(position))
                )
                self._hl_origin = position
                self._hl_rects = []
                if self._tool is Tool.REDACT:
                    shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                    self._redact_rect_mode = (
                        shift
                        or self._doc is None
                        or not self._doc.has_text_at(item.pno, _to_point(self._hl_start))
                    )
                event.accept()
                return
        elif self._tool is Tool.HAND:
            # Pure navigation: never select annotations or text, never edit.
            # Plain clicks on a PDF link follow it; drags still pan the viewport.
            if item is not None and self._doc is not None:
                page_point = item.mapFromScene(self.mapToScene(position))
                link = self._doc.link_at(item.pno, _to_point(page_point))
                if link is not None:
                    self._pending_link = link
                    self._pending_link_origin = position
            super().mousePressEvent(event)
            return
        elif self._tool is Tool.TEXT_SELECT:
            # Dedicated read-only text selection: never touches annotations or editors.
            self.clear_selection()
            if item is None or self._doc is None:
                self.clear_text_selection()
                event.accept()
                return
            page_point = item.mapFromScene(self.mapToScene(position))
            now = time.monotonic()
            near_dbl = (
                now - self._last_dblclick_time <= 0.45
                and max(
                    abs(position.x() - self._last_dblclick_pos.x()),
                    abs(position.y() - self._last_dblclick_pos.y()),
                )
                <= 6
            )
            if near_dbl:
                # Triple-click selects the entire reading-order line within its column.
                self._last_dblclick_time = 0.0
                rects, text = self._doc.line_selection_at(item.pno, _to_point(page_point))
                self._apply_text_selection(item.pno, rects, text)
                event.accept()
                return
            self.clear_text_selection()
            self._text_sel_dragging = True
            self._text_sel_page = item.pno
            self._text_sel_start = self._clamp_to_page(item, page_point)
            self._text_sel_origin = position
            event.accept()
            return
        elif self._tool is Tool.SELECT:
            if item is None:
                self.clear_selection()
                self.clear_text_selection()
            else:
                page_point = item.mapFromScene(self.mapToScene(position))
                handle = self._handle_at(item.pno, page_point)
                if handle is None and self._doc is not None:
                    annot = self._pick(item.pno, page_point)
                    if annot is not None:
                        self.select_annot(annot)
                        handle = Handle.MOVE if _movable(annot) else None
                        if handle is None:
                            event.accept()
                            return
                    else:
                        self.clear_selection()
                        self.clear_text_selection()
                        if (
                            QInputDialog.getText is not _ORIG_QINPUT_GET_TEXT
                            or QInputDialog.getItem is not _ORIG_QINPUT_GET_ITEM
                        ):
                            field = self._doc.field_at(item.pno, _to_point(page_point))
                            if field is not None:
                                self.fieldActivated.emit(
                                    item.pno,
                                    field.xref,
                                    QPointF(self.viewport().mapToGlobal(position)),
                                )
                                event.accept()
                                return
                        form_field = self._doc.form_field_at(item.pno, _to_point(page_point))
                        if form_field is not None and not form_field.read_only:
                            self._activate_form_field(form_field, open_popup=True)
                            event.accept()
                            return
                        link = self._doc.link_at(item.pno, _to_point(page_point))
                        if link is not None:
                            self._pending_link = link
                            self._pending_link_origin = position
                        if self._doc.has_text_near(item.pno, _to_point(page_point)):
                            self._text_sel_dragging = True
                            self._text_sel_page = item.pno
                            self._text_sel_start = self._clamp_to_page(item, page_point)
                            self._text_sel_origin = position
                            event.accept()
                            return
                if handle is not None and self._selected is not None:
                    self.clear_text_selection()
                    self._drag_handle = handle
                    self._drag_origin = page_point
                    self._drag_start_rect = self._rect_of(self._selected)
                    self._drag_rect = None
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        position = event.position().toPoint()
        if self._drag_handle is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self._update_box_drag(position)
            event.accept()
            return
        if self._new_box_page is not None and event.buttons() & Qt.MouseButton.LeftButton:
            item = self._items[self._new_box_page]
            self._new_box_rect = self._compute_new_box_rect(
                item, position, event.modifiers()
            )
            item.update()
            event.accept()
            return
        if self._hl_page is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self._update_highlight(
                position,
                force_rect=bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier),
            )
            event.accept()
            return
        if self._shape_page is not None and event.buttons() & Qt.MouseButton.LeftButton:
            item = self._items[self._shape_page]
            self._shape_end = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(position)))
            item.update()
            event.accept()
            return
        if self._ink_page is not None and event.buttons() & Qt.MouseButton.LeftButton:
            item = self._items[self._ink_page]
            point = self._clamp_to_page(item, item.mapFromScene(self.mapToScene(position)))
            last = self._ink_points[-1]
            # Skip points closer than half a point to the last one: they add bulk to
            # the file and nothing to the line.
            if abs(point.x() - last.x()) + abs(point.y() - last.y()) > 0.5:
                self._ink_points.append(point)
                item.update()
            event.accept()
            return
        if self._pending_link is not None and event.buttons() & Qt.MouseButton.LeftButton:
            travel = max(
                abs(position.x() - self._pending_link_origin.x()),
                abs(position.y() - self._pending_link_origin.y()),
            )
            if travel >= DRAG_SLOP_PX:
                self._pending_link = None
        if self._text_sel_dragging and event.buttons() & Qt.MouseButton.LeftButton:
            travel = max(
                abs(position.x() - self._text_sel_origin.x()),
                abs(position.y() - self._text_sel_origin.y()),
            )
            if travel >= DRAG_SLOP_PX or self._text_sel_rects:
                self._update_text_selection(position)
            event.accept()
            return
        if self._tool is Tool.FORM and not event.buttons():
            self._update_field_hover(position)
        elif self._tool in (Tool.SELECT, Tool.HAND) and not event.buttons():
            self._update_hover_cursor(position)
        elif self._tool is Tool.PAGE_TEXT and not event.buttons():
            self._update_block_hover(position)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        position = event.position().toPoint()
        pending_link = self._pending_link
        self._pending_link = None
        clicked_link: PdfLink | None = None
        if pending_link is not None:
            travel = max(
                abs(position.x() - self._pending_link_origin.x()),
                abs(position.y() - self._pending_link_origin.y()),
            )
            if travel < DRAG_SLOP_PX:
                clicked_link = pending_link

        if self._drag_handle is not None:
            self._end_box_drag(position)
            event.accept()
            return
        if self._new_box_page is not None:
            self._end_new_box(position, event.modifiers())
            event.accept()
            return
        if self._hl_page is not None:
            if self._tool is Tool.REDACT:
                travel = max(
                    abs(position.x() - self._hl_origin.x()),
                    abs(position.y() - self._hl_origin.y()),
                )
                if travel < DRAG_SLOP_PX:
                    pno = self._hl_page
                    self._end_highlight(commit=False)
                    if self._doc is not None and 0 <= pno < len(self._items):
                        page_point = self.to_page_point(self._items[pno], position)
                        existing = self._doc.redact_annot_at(pno, _to_point(page_point))
                        if existing is not None:
                            self.select_annot(existing)
                    event.accept()
                    return
            self._update_highlight(
                position,
                force_rect=bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier),
            )
            self._end_highlight(commit=True)
            event.accept()
            return
        if self._shape_page is not None:
            self._end_shape(position)
            event.accept()
            return
        if self._ink_page is not None:
            self._end_ink()
            event.accept()
            return
        if self._text_sel_dragging:
            self._end_text_selection(position)
            if clicked_link is not None:
                self._activate_link(clicked_link)
            event.accept()
            return
        super().mouseReleaseEvent(event)
        if clicked_link is not None:
            self._activate_link(clicked_link)

    def mouseDoubleClickEvent(self, event) -> None:
        if self._editor is not None:
            super().mouseDoubleClickEvent(event)
            return
        if self._tool is Tool.TEXT_SELECT and event.button() == Qt.MouseButton.LeftButton:
            position = event.position().toPoint()
            item = self.page_item_at(position)
            if item is not None and self._doc is not None:
                page_point = item.mapFromScene(self.mapToScene(position))
                rects, text = self._doc.word_selection_at(item.pno, _to_point(page_point))
                self._apply_text_selection(item.pno, rects, text)
                self._last_dblclick_time = time.monotonic()
                self._last_dblclick_pos = position
                event.accept()
                return
        if self._tool is Tool.HAND:
            event.accept()
            return
        if self._tool is Tool.SELECT and event.button() == Qt.MouseButton.LeftButton:
            position = event.position().toPoint()
            item = self.page_item_at(position)
            if item is not None and self._doc is not None:
                page_point = item.mapFromScene(self.mapToScene(position))
                annot = self._doc.text_annot_at(item.pno, _to_point(page_point))
                if annot is not None:
                    self._drag_handle = None
                    self._drag_rect = None
                    self.select_annot(annot)
                    self.edit_annot(annot, caret_at=page_point)
                    event.accept()
                    return
                form_field = self._doc.form_field_at(item.pno, _to_point(page_point))
                if form_field is not None and not form_field.read_only:
                    if form_field.kind in ("checkbox", "radio"):
                        self._activate_form_field(form_field, open_popup=False)
                    event.accept()
                    return
                other = self._doc.annot_at(
                    item.pno, self._doc.to_page_point(item.pno, _to_point(page_point))
                )
                if other is not None:
                    self._drag_handle = None
                    self._drag_rect = None
                    self.select_annot(other)
                    self.annotEditRequested.emit(other.pno, other.xref)
                    event.accept()
                    return
        super().mouseDoubleClickEvent(event)

    # -- box drag helpers ---------------------------------------------------

    def _update_box_drag(self, position) -> None:
        selected = self._selected
        if selected is None or not _movable(selected):
            return
        item = self._items[selected.pno]
        current = item.mapFromScene(self.mapToScene(position))
        delta = current - self._drag_origin
        if isinstance(selected, RedactAnnot):
            rect = resize_rect(
                self._drag_start_rect,
                self._drag_handle,
                delta.x(),
                delta.y(),
                min_w=8.0,
                min_h=6.0,
            )
        else:
            rect = resize_rect(self._drag_start_rect, self._drag_handle, delta.x(), delta.y())
        self._drag_rect = _clamp_rect(rect, item.boundingRect())
        item.update()

    def _end_box_drag(self, position) -> None:
        selected = self._selected
        if selected is None or not _movable(selected):
            self._drag_handle = None
            self._drag_rect = None
            return
        self._update_box_drag(position)  # settle on the final pointer position
        self._drag_handle = None
        new_rect = self._drag_rect
        self._drag_rect = None
        old_rect = self._rect_of(selected)
        self._items[selected.pno].update()
        if new_rect is None or new_rect == old_rect:
            return  # a plain click: selection only
        self.annotGeometryChanged.emit(selected.pno, selected.xref, old_rect, new_rect)

    def _end_new_box(
        self,
        position,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ) -> None:
        pno = self._new_box_page
        origin = self._new_box_origin
        if pno is None:
            self._new_box_rect = None
            self._new_box_bounds = None
            return
        item = self._items[pno]
        travel = max(abs(position.x() - origin.x()), abs(position.y() - origin.y()))
        rect = (
            self._compute_new_box_rect(item, position, modifiers)
            if travel >= DRAG_SLOP_PX
            else self._new_box_rect
        )
        self._new_box_page = None
        self._new_box_rect = None
        self._new_box_bounds = None
        item.update()
        if rect is not None and travel >= DRAG_SLOP_PX and rect.width() >= MIN_BOX_W:
            self.begin_text(item, origin, page_rect=rect)
        else:
            self.begin_text(item, origin)

    def _update_hover_cursor(self, position) -> None:
        """Advertise move/resize, form field, link, and text affordances while hovering."""
        cursor = Qt.CursorShape.OpenHandCursor
        hovered_link: PdfLink | None = None
        hovered_form: FormField | None = None
        item = self.page_item_at(position)
        if item is not None:
            page_point = item.mapFromScene(self.mapToScene(position))
            if self._tool is Tool.HAND:
                if self._doc is not None:
                    link = self._doc.link_at(item.pno, _to_point(page_point))
                    if link is not None:
                        cursor = Qt.CursorShape.PointingHandCursor
                        hovered_link = link
            else:
                handle = self._handle_at(item.pno, page_point)
                if handle is not None:
                    cursor = _HANDLE_CURSORS[handle]
                elif self._pick(item.pno, page_point) is not None:
                    cursor = Qt.CursorShape.PointingHandCursor
                elif self._doc is not None:
                    form_field = self._doc.form_field_at(item.pno, _to_point(page_point))
                    if form_field is not None and not form_field.read_only:
                        hovered_form = form_field
                        cursor = (
                            Qt.CursorShape.IBeamCursor
                            if form_field.kind == "text"
                            else Qt.CursorShape.PointingHandCursor
                        )
                    elif self._doc.field_at(item.pno, _to_point(page_point)) is not None:
                        cursor = Qt.CursorShape.PointingHandCursor
                    else:
                        link = self._doc.link_at(item.pno, _to_point(page_point))
                        if link is not None:
                            cursor = Qt.CursorShape.PointingHandCursor
                            hovered_link = link
                        elif self._doc.has_text_near(item.pno, _to_point(page_point)):
                            cursor = Qt.CursorShape.IBeamCursor
        self._set_hover_form_field(hovered_form)
        self._set_hover_link(hovered_link)
        if self.viewport().cursor().shape() != cursor:
            self.viewport().setCursor(cursor)

    def context_at(self, viewport_pos: QPoint) -> CanvasContext | None:
        """Describe what is under ``viewport_pos`` for a canvas context menu."""
        if self._doc is None:
            return None
        item = self.page_item_at(viewport_pos)
        if item is None:
            return None
        page_point = self.to_page_point(item, viewport_pos)
        if (
            self.has_text_selection
            and self._text_sel_page == item.pno
            and _point_in_rects(page_point, self._text_sel_rects, pad=4.0)
        ):
            return CanvasContext(
                kind="text_selection",
                pno=item.pno,
                page_point=page_point,
                viewport_pos=QPoint(viewport_pos),
                selection_rects=tuple(self._text_sel_rects),
                selection_text=self._text_sel_text,
            )
        annot: TextAnnot | RedactAnnot | MarkupAnnot | None = None
        if (
            isinstance(self._selected, (TextAnnot, RedactAnnot))
            and self._selected.pno == item.pno
            and self._handle_at(item.pno, page_point) is not None
        ):
            annot = self._selected
        else:
            annot = self._pick(item.pno, page_point)
        if annot is not None:
            return CanvasContext(
                kind="annotation",
                pno=item.pno,
                page_point=page_point,
                viewport_pos=QPoint(viewport_pos),
                annot=annot,
            )
        return CanvasContext(
            kind="page",
            pno=item.pno,
            page_point=page_point,
            viewport_pos=QPoint(viewport_pos),
        )

    def contextMenuEvent(self, event) -> None:
        pos = event.pos()
        if self._form_editor is not None:
            self.commit_form_field()
        if self._editor is not None:
            if self._editor.sceneBoundingRect().contains(self.mapToScene(pos)):
                super().contextMenuEvent(event)
                return
            self.put_down_text()
        if self._doc is None or self.page_item_at(pos) is None:
            return
        self.contextMenuRequested.emit(pos)
        event.accept()

    def leaveEvent(self, event) -> None:
        self._set_hover_form_field(None)
        self._set_hover_link(None)
        super().leaveEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        self._stop_scroll_animation()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = event.angleDelta().y() / 120.0
            if steps:
                factor = 1.15 ** steps
                self.set_zoom(self._zoom * factor, anchor=QPointF(event.position()))
            event.accept()
            return
        if self._layout is PageLayout.SINGLE and event.angleDelta().y() != 0 and self._items:
            vbar = self.verticalScrollBar()
            delta_y = event.angleDelta().y()
            if delta_y < 0 and vbar.value() >= vbar.maximum():
                if self._current_page + 1 < len(self._items):
                    self.next_page()
                event.accept()
                return
            if delta_y > 0 and vbar.value() <= vbar.minimum():
                if self._current_page > 0:
                    self.prev_page()
                event.accept()
                return
        super().wheelEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._fit_mode == "width":
            self.fit_width()
        elif self._fit_mode == "page":
            self.fit_page()
        self._reposition_form_editor()
        self._settle.start()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if self._editor is not None:
            # Typing, navigating and Escape all belong to the editor while it is open.
            super().keyPressEvent(event)
            return
        if key == Qt.Key.Key_Escape:
            if self._form_editor is not None:
                self.cancel_form_field()
            elif self._selected is not None or self.has_text_selection:
                self.clear_selection()
                self.clear_text_selection()
            else:
                self.toolCleared.emit()
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.Copy) and self.has_text_selection:
            self.copy_selected_text()
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.SelectAll) and self._tool is Tool.TEXT_SELECT:
            self.select_all_page_text()
            event.accept()
            return
        if self._selected is not None and not self.text_editor_active:
            if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
                self.delete_selected()
                event.accept()
                return
            if isinstance(self._selected, TextAnnot):
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
                    self.edit_selected()
                    event.accept()
                    return
                nudge = (
                    1.0 if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 10.0
                )
                arrows = {
                    Qt.Key.Key_Left: (-nudge, 0.0),
                    Qt.Key.Key_Right: (nudge, 0.0),
                    Qt.Key.Key_Up: (0.0, -nudge),
                    Qt.Key.Key_Down: (0.0, nudge),
                }
                if key in arrows and not (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                    dx, dy = arrows[key]
                    old_rect = self._rect_of(self._selected)
                    page = self._items[self._selected.pno].boundingRect()
                    new_rect = _clamp_rect(old_rect.translated(dx, dy), page)
                    if new_rect != old_rect:
                        self.annotGeometryChanged.emit(
                            self._selected.pno, self._selected.xref, old_rect, new_rect
                        )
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


def _cover(block: TextBlock, index: int) -> QRectF:
    """Where a line of page text is hidden while an edit replaces it.

    Its box, padded - but where boxes overlap, as tall fonts make them, only as far
    as halfway into the overlap, so the cover does not bite into the lines around it.
    """
    line = block.lines[index]
    top, bottom = line.rect.y0 - PATCH_PAD_PT, line.rect.y1 + PATCH_PAD_PT
    if index > 0:
        above = block.lines[index - 1].rect.y1
        if above > top:
            top = max(top, (above + line.rect.y0) / 2)
    if index + 1 < len(block.lines):
        below = block.lines[index + 1].rect.y0
        if below < bottom:
            bottom = min(bottom, (below + line.rect.y1) / 2)
    return QRectF(
        line.rect.x0 - PATCH_PAD_PT, top, line.rect.width + 2 * PATCH_PAD_PT, bottom - top
    )


def _movable(annot) -> bool:
    """Whether a selected annotation can be dragged and resized by its rectangle."""
    return isinstance(annot, (TextAnnot, RedactAnnot)) or bool(getattr(annot, "movable", False))


def _draw_squiggle(painter: QPainter, left: float, right: float, y: float) -> None:
    """A wavy underline, as the squiggly tool previews it."""
    step = 2.0
    points = []
    x = left
    up = True
    while x <= right:
        points.append(QPointF(x, y - (1.2 if up else 0.0)))
        x += step
        up = not up
    if len(points) > 1:
        painter.drawPolyline(points)


def _to_point(point: QPointF) -> "pymupdf.Point":
    return pymupdf.Point(point.x(), point.y())


def _point_in_rects(point: QPointF, rects: list[QRectF], pad: float = 0.0) -> bool:
    for rect in rects:
        if rect.adjusted(-pad, -pad, pad, pad).contains(point):
            return True
    return False


def _clamp_rect(rect: QRectF, bounds: QRectF) -> QRectF:
    """Keep a box inside its page, moving rather than shrinking it where possible."""
    result = QRectF(rect)
    if result.width() > bounds.width():
        result.setWidth(bounds.width())
    if result.height() > bounds.height():
        result.setHeight(bounds.height())
    if result.left() < bounds.left():
        result.moveLeft(bounds.left())
    if result.top() < bounds.top():
        result.moveTop(bounds.top())
    if result.right() > bounds.right():
        result.moveRight(bounds.right())
    if result.bottom() > bounds.bottom():
        result.moveBottom(bounds.bottom())
    return result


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
