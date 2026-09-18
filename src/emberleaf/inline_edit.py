"""In-place text editing that looks exactly like the page underneath.

Emberleaf edits text where it lives. The editor is a scene item in the page's own
coordinate system, drawing with the same font program MuPDF writes into the PDF, at the
same size, colour, line spacing and starting baseline. There is no panel, no border and
no background wash, so a note looks identical whether or not you are typing in it - the
only thing that appears is the caret.

The item lays its text out at :data:`~emberleaf.pdffont.LAYOUT_PX` and is then scaled
down to PDF points, because Qt rounds font sizes to whole pixels: laying out directly at
11 pt would round every glyph advance to within ~4% of MuPDF's, and the text would visibly
re-space the moment the editor opened.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QPalette,
    QPen,
    QTextBlockFormat,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import QGraphicsItem, QGraphicsTextItem

from .document import FIRST_BASELINE_FACTOR, LINE_FACTOR
from .pdffont import LAYOUT_PX, layout_font

log = logging.getLogger(__name__)

#: Caret width in screen pixels, and how fast it blinks.
CARET_PX = 1.6
BLINK_MS = 530


class InlineTextItem(QGraphicsTextItem):
    """A caret-only text editor living inside a page.

    Everything it is given is in PDF user space: ``rect`` is the annotation (or text
    block) rectangle on the page, ``fontsize`` is in points. The item positions itself so
    its first baseline falls exactly where MuPDF will put the first baseline of the text
    it is standing in for.
    """

    committed = Signal(str)
    cancelled = Signal()

    def __init__(self, parent: QGraphicsItem | None = None):
        super().__init__(parent)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsFocusable, True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextEditorInteraction)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self._rect = QRectF()
        self._fontsize = 12.0
        self._color = QColor("#000000")
        self._caret_on = True
        self._blink = QTimer(self)
        self._blink.setInterval(BLINK_MS)
        self._blink.timeout.connect(self._toggle_caret)
        self.document().contentsChanged.connect(self._on_contents_changed)

    # -- setup --------------------------------------------------------------

    def configure(
        self,
        rect: QRectF,
        text: str,
        fontname: str,
        fontsize: float,
        color: QColor,
    ) -> None:
        """Lay the editor over ``rect`` with the styling of the text it replaces."""
        self._rect = QRectF(rect)
        self._fontsize = max(float(fontsize), 0.5)
        self._color = QColor(color)

        document = self.document()
        document.setDocumentMargin(0.0)
        document.setDefaultFont(layout_font(fontname))
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        document.setDefaultTextOption(options)

        self.setDefaultTextColor(self._color)
        self.setScale(self._fontsize / LAYOUT_PX)
        # Wrap where MuPDF wraps: the full rectangle width, no inset.
        document.setTextWidth(max(rect.width(), 1.0) / self.scale())

        self.setPlainText(text)
        self._apply_line_height()
        self._place()
        self.cursor_to_end()

    def _apply_line_height(self) -> None:
        """Force MuPDF's line advance (1.2 em) instead of Qt's font-derived spacing."""
        block_format = QTextBlockFormat()
        block_format.setLineHeight(
            LINE_FACTOR * LAYOUT_PX, QTextBlockFormat.LineHeightTypes.FixedHeight.value
        )
        cursor = QTextCursor(self.document())
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.mergeBlockFormat(block_format)

    def _place(self) -> None:
        """Position the item so its first baseline matches MuPDF's first baseline.

        MuPDF puts the first baseline of a text block ``FIRST_BASELINE_FACTOR`` ems
        below the top of the rectangle; Qt puts it wherever the fixed line height and
        the font's ascent leave it. The difference is the item's vertical offset.
        """
        top = self._rect.top() + FIRST_BASELINE_FACTOR * self._fontsize - self._baseline_offset()
        self.setPos(QPointF(self._rect.left(), top))

    def _baseline_offset(self) -> float:
        """Where Qt puts the first baseline, in points below the item's top edge.

        Measured rather than assumed: fixed line heights are honoured differently by
        different Qt versions, and the whole point of this editor is that the text does
        not move.
        """
        document = self.document()
        document.documentLayout().documentSize()  # make sure the text has been laid out
        block = document.firstBlock()
        layout = block.layout()
        if layout is None or layout.lineCount() == 0:
            return 0.0
        line = layout.lineAt(0)
        return (line.y() + line.ascent()) * self.scale()

    # -- state --------------------------------------------------------------

    @property
    def page_rect(self) -> QRectF:
        """The rectangle the editor was opened over, in page points."""
        return QRectF(self._rect)

    @property
    def fontsize(self) -> float:
        return self._fontsize

    def text(self) -> str:
        return self.toPlainText()

    def set_text(self, text: str) -> None:
        self.setPlainText(text)
        self._apply_line_height()
        self._place()

    def content_height(self) -> float:
        """Height in points the text currently needs, on MuPDF's line grid."""
        return self.line_count() * LINE_FACTOR * self._fontsize

    def line_count(self) -> int:
        document = self.document()
        block = document.firstBlock()
        lines = 0
        while block.isValid():
            layout = block.layout()
            lines += max(layout.lineCount() if layout is not None else 0, 1)
            block = block.next()
        return max(lines, 1)

    def select_all(self) -> None:
        cursor = self.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        self.setTextCursor(cursor)

    def cursor_to_end(self) -> None:
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.setTextCursor(cursor)

    def place_cursor_at(self, page_point: QPointF) -> None:
        """Put the caret under a point given in page coordinates."""
        position = self.mapFromParent(page_point)
        hit = self.document().documentLayout().hitTest(position, Qt.HitTestAccuracy.FuzzyHit)
        if hit < 0:
            self.cursor_to_end()
            return
        cursor = self.textCursor()
        cursor.setPosition(hit)
        self.setTextCursor(cursor)

    # -- lifecycle ----------------------------------------------------------

    def activate(self) -> None:
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._caret_on = True
        self._blink.start()
        self.update()

    def deactivate(self) -> None:
        self._blink.stop()

    def set_caret_visible(self, visible: bool) -> None:
        """Show or hide the caret, and stop it blinking while it is hidden."""
        if not visible:
            self._blink.stop()
        elif not self._blink.isActive():
            self._blink.start()
        self._caret_on = visible
        self.update()

    def commit(self) -> None:
        self.committed.emit(self.toPlainText())

    def cancel(self) -> None:
        self.cancelled.emit()

    # -- painting -----------------------------------------------------------

    def paint(self, painter, option, widget=None) -> None:  # noqa: ARG002
        """Draw only the text and the caret - no focus frame, no selection box."""
        context = QAbstractTextDocumentLayout.PaintContext()
        context.palette.setColor(QPalette.ColorRole.Text, self._color)
        cursor = self.textCursor()
        if cursor.hasSelection():
            selection = QAbstractTextDocumentLayout.Selection()
            selection.cursor = cursor
            selection.format.setBackground(QColor(255, 111, 0, 90))
            selection.format.setForeground(self._color)
            context.selections = [selection]
        painter.save()
        self.document().documentLayout().draw(painter, context)
        painter.restore()
        if self._caret_on and self.hasFocus():
            self._paint_caret(painter)

    def _paint_caret(self, painter) -> None:
        rect = self._caret_rect()
        if rect is None:
            return
        pen = QPen(self._color)
        pen.setCosmetic(True)  # constant width on screen, whatever the zoom
        pen.setWidthF(CARET_PX)
        painter.setPen(pen)
        painter.drawLine(rect.topLeft(), rect.bottomLeft())

    def _caret_rect(self) -> QRectF | None:
        """The caret's rectangle in item coordinates."""
        cursor = self.textCursor()
        block = cursor.block()
        layout = block.layout()
        if layout is None or layout.lineCount() == 0:
            return None
        offset = cursor.position() - block.position()
        line = layout.lineForTextPosition(offset)
        if not line.isValid():
            line = layout.lineAt(layout.lineCount() - 1)
        x = line.cursorToX(offset)
        if isinstance(x, tuple):  # PySide returns (x, edge) for cursorToX
            x = x[0]
        origin = self.document().documentLayout().blockBoundingRect(block).topLeft()
        return QRectF(origin.x() + x, origin.y() + line.y(), 0.0, line.height())

    def _toggle_caret(self) -> None:
        self._caret_on = not self._caret_on
        self.update()

    def _on_contents_changed(self) -> None:
        # New blocks inherit the line height of the block they were split from, so the
        # grid only has to be established once, in configure().
        self._caret_on = True
        self._place()
        self.update()

    # -- events -------------------------------------------------------------

    def keyPressEvent(self, event) -> None:
        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key.Key_Escape:
            self.cancel()
            event.accept()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and (
            modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.KeypadModifier)
            == Qt.KeyboardModifier.ControlModifier
        ):
            self.commit()
            event.accept()
            return
        super().keyPressEvent(event)
        self._caret_on = True
        self.update()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self._blink.stop()
        self.update()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self._caret_on = True
        self._blink.start()
        self.update()
