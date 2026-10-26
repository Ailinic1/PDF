"""In-place text editing that looks exactly like the page underneath.

Emberleaf edits text where it lives. The editor is a scene item in the page's own
coordinate system, drawing with the same font program MuPDF writes into the PDF, at the
same size, colour, line spacing and starting baseline. There is no panel, no border and
no background wash, so a note looks identical whether or not you are typing in it - the
only thing that appears is the caret.

Standing in for the page's own text it goes further: it lays the paragraph out line for
line as the page has it, styles and all, and draws only the lines an edit has changed -
the rest stay the page's own rendering, so clicking into a paragraph changes nothing.

The item lays its text out at :data:`~emberleaf.pdffont.LAYOUT_PX` and is then scaled
down to PDF points, because Qt rounds font sizes to whole pixels: laying out directly at
11 pt would round every glyph advance to within ~4% of MuPDF's, and the text would visibly
re-space the moment the editor opened.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QGuiApplication,
    QKeySequence,
    QPainterPath,
    QPalette,
    QPen,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
    QTextOption,
)
from PySide6.QtWidgets import QGraphicsItem, QGraphicsTextItem

from .document import FIRST_BASELINE_FACTOR, LINE_FACTOR
from .pdffont import LAYOUT_PX, layout_font
from .textedit import Run, Typesetter, changed_lines, merge, trim

log = logging.getLogger(__name__)

#: Caret width in screen pixels, and how fast it blinks.
CARET_PX = 1.6
BLINK_MS = 530

#: What a soft line break in page text is, inside the editor.
SOFT_BREAK = "\u2028"

#: Character property holding the index of the page-text style a character is set in.
#: Typed text inherits it from the text it is typed into, which is how a word added
#: to a bold phrase comes out bold.
STYLE_PROPERTY = int(QTextFormat.Property.UserProperty) + 1


class PageParagraph:
    """Where one hard paragraph of page text starts, in page points."""

    __slots__ = ("first", "body")

    def __init__(self, first: float, body: float):
        self.first = first
        self.body = body


class InlineTextItem(QGraphicsTextItem):
    """A caret-only text editor living inside a page.

    Everything it is given is in PDF user space: ``rect`` is the annotation (or text
    block) rectangle on the page, ``fontsize`` is in points. The item positions itself so
    its first baseline falls exactly where MuPDF will put the first baseline of the text
    it is standing in for.
    """

    committed = Signal(str)
    cancelled = Signal()
    #: Page text only: which of the original lines the edit now replaces changed.
    replacedChanged = Signal()

    def __init__(self, parent: QGraphicsItem | None = None):
        super().__init__(parent)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsFocusable, True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextEditorInteraction)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self._rect = QRectF()
        self._fontsize = 12.0
        self._line_height = LINE_FACTOR * 12.0
        self._baseline: float | None = None
        self._color = QColor("#000000")
        #: Set while standing in for page text: the formats of its styles, by index.
        self._styles: list[QTextCharFormat] = []
        self._main_style = 0
        self._paragraphs: list[PageParagraph] = []
        self._alignment = Qt.AlignmentFlag.AlignLeft
        self._typesetter: Typesetter | None = None
        self._relaying = False
        self._relayout_pending = False
        #: Page text only: lines (by index) that still match the page exactly, which
        #: the page underneath shows; and the original lines the edit replaces.
        self._kept: set[int] = set()
        self._replaced: list[int] = []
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
        family: str | None = None,
        line_height: float | None = None,
        baseline: float | None = None,
        justify: bool = False,
    ) -> None:
        """Lay the editor over ``rect`` with the styling of the text it replaces.

        ``family`` overrides the Base-14 face, for page text drawn in a font the
        document carries itself. ``line_height`` and ``baseline`` (both in points) come
        from the page when standing in for text that is already typeset; left out, they
        default to the grid MuPDF uses for annotations. ``justify`` stretches the lines
        the way a justified paragraph's are, so editing one does not make it go ragged
        under the caret.
        """
        self._rect = QRectF(rect)
        self._fontsize = max(float(fontsize), 0.5)
        self._color = QColor(color)
        self._line_height = float(line_height) if line_height else LINE_FACTOR * self._fontsize
        self._baseline = float(baseline) if baseline is not None else None

        document = self.document()
        document.setDocumentMargin(0.0)
        document.setDefaultFont(layout_font(fontname, family))
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        if justify:
            options.setAlignment(Qt.AlignmentFlag.AlignJustify)
        document.setDefaultTextOption(options)

        self.setDefaultTextColor(self._color)
        self.setScale(self._fontsize / LAYOUT_PX)
        # Wrap where MuPDF wraps: the full rectangle width, no inset.
        document.setTextWidth(max(rect.width(), 1.0) / self.scale())

        self.setPlainText(text)
        self._apply_line_height()
        self._place()
        self.cursor_to_end()

    def configure_page_text(
        self,
        rect: QRectF,
        runs: Sequence[Run],
        styles: Sequence[QTextCharFormat],
        main: int,
        paragraphs: Sequence[PageParagraph],
        fontsize: float,
        color: QColor,
        line_height: float,
        baseline: float,
        alignment: Qt.AlignmentFlag,
        typesetter: Typesetter,
    ) -> None:
        """Stand in for a paragraph of the page's own text, styles, lines and all.

        ``rect`` spans the paragraph's measure - from the leftmost place a line may
        start to where lines must end - and its top. ``styles`` holds one character
        format per style of the paragraph, laid out at :data:`LAYOUT_PX` for
        ``fontsize``; ``runs`` index into it. Each of ``paragraphs`` gives where a
        hard paragraph's first and later lines start, so indents survive.

        Qt does not wrap this text: ``typesetter`` decides every line break and, in
        a justified paragraph, every gap between words - the same decisions that
        will be written into the PDF. Opened, the paragraph is therefore laid out
        exactly as the page has it; typed into, it re-wraps exactly as it will be
        saved.
        """
        self._rect = QRectF(rect)
        self._fontsize = max(float(fontsize), 0.5)
        self._color = QColor(color)
        self._line_height = float(line_height)
        self._baseline = float(baseline)
        self._styles = list(styles)
        self._main_style = main
        self._paragraphs = list(paragraphs) or [PageParagraph(rect.left(), rect.left())]
        self._alignment = alignment
        self._typesetter = typesetter

        document = self.document()
        document.setDocumentMargin(0.0)
        document.setDefaultFont(self._styles[main].font())
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.NoWrap)
        document.setDefaultTextOption(options)
        self.setDefaultTextColor(self._color)
        self.setScale(self._fontsize / LAYOUT_PX)
        document.setTextWidth(max(rect.width(), 1.0) / self.scale())

        self._fill(runs)
        document.clearUndoRedoStacks()
        self._place()
        self.cursor_to_end()

    def _fill(self, runs: Sequence[Run]) -> None:
        """Replace the editor's contents with styled page text, and lay it out."""
        document = self.document()
        self._relaying = True
        try:
            document.clear()
            cursor = QTextCursor(document)
            cursor.beginEditBlock()
            paragraph = 0
            cursor.setBlockFormat(self._paragraph_format(paragraph))
            cursor.setBlockCharFormat(self._styles[self._main_style])
            for run in runs:
                fmt = self._styles[run.style] if 0 <= run.style < len(self._styles) else (
                    self._styles[self._main_style]
                )
                for index, part in enumerate(run.text.split("\n")):
                    if index:
                        paragraph += 1
                        cursor.insertBlock(self._paragraph_format(paragraph), fmt)
                    if part:
                        cursor.insertText(part, fmt)
            cursor.endEditBlock()
        finally:
            self._relaying = False
        self._relayout(join=False)

    def _paragraph_format(self, index: int) -> QTextBlockFormat:
        """Indents, alignment and line grid for hard paragraph ``index``."""
        spec = self._paragraphs[min(index, len(self._paragraphs) - 1)]
        scale = self._fontsize / LAYOUT_PX
        block_format = QTextBlockFormat()
        block_format.setAlignment(self._alignment)
        block_format.setLeftMargin((spec.body - self._rect.left()) / scale)
        block_format.setTextIndent((spec.first - spec.body) / scale)
        block_format.setLineHeight(
            self._line_height / self._fontsize * LAYOUT_PX,
            QTextBlockFormat.LineHeightTypes.FixedHeight.value,
        )
        return block_format

    def replaced_lines(self) -> list[int]:
        """Original lines of the paragraph the edit replaces, as it stands."""
        return list(self._replaced)

    def _logical_runs(self) -> list[Run]:
        """The text as the typesetter reads it: one character per document position.

        Line separators the editor put in are soft breaks, so they read as the
        spaces they stand for; the breaks between paragraphs read as newlines. A
        character with no style of its own takes the style of the one before it.
        """
        out: list[Run] = []
        style = self._main_style
        block = self.document().begin()
        first = True
        while block.isValid():
            if not first:
                out.append(Run("\n", style))
            first = False
            fragments = block.begin()
            while not fragments.atEnd():
                fragment = fragments.fragment()
                if fragment.isValid():
                    value = fragment.charFormat().property(STYLE_PROPERTY)
                    if isinstance(value, int) and 0 <= value < len(self._styles):
                        style = value
                    out.append(Run(fragment.text().replace(SOFT_BREAK, " "), style))
                fragments += 1
            block = block.next()
        return out

    def runs(self) -> tuple[Run, ...]:
        """The text as styled runs; hard line breaks are newlines."""
        return merge(trim(self._logical_runs()))

    def _schedule_relayout(self) -> None:
        if self._typesetter is None or self._relaying or self._relayout_pending:
            return
        self._relayout_pending = True
        QTimer.singleShot(0, self._relayout)

    def _relayout(self, join: bool = True) -> None:
        """Break lines and space words where the typesetter says.

        Only characters are swapped - a space for a line separator or back - and
        spacing changed, so every position in the text, and the caret with it,
        stays where it was. The changes join the edit that caused them in the undo
        history, so undoing a keystroke undoes its re-wrap too.
        """
        self._relayout_pending = False
        typesetter = self._typesetter
        if typesetter is None or self._relaying:
            return
        document = self.document()
        placed = typesetter.plan(self._logical_runs())
        replaced, _ = changed_lines(typesetter.block, placed)
        self._kept = {index for index, line in enumerate(placed) if line.origin == index}
        if replaced != self._replaced:
            self._replaced = replaced
            self.replacedChanged.emit()

        breaks: set[int] = set()
        spacing: dict[int, float] = {}
        for index, line in enumerate(placed):
            if index + 1 < len(placed) and not placed[index + 1].opens:
                breaks.add(placed[index + 1].words[0].start - 1)
            if line.stretch_to is None:
                continue
            for word, gap in zip(line.words[1:], typesetter.gaps(line)):
                position = word.start - 1
                style = word.gap if word.gap is not None else word.pieces[0].style
                spacing[position] = gap - typesetter.width(" ", style)

        text = document.toRawText()
        user = self.textCursor()
        anchor, position = user.anchor(), user.position()
        cursor = QTextCursor(document)
        self._relaying = True
        try:
            if join:
                cursor.joinPreviousEditBlock()
            else:
                cursor.beginEditBlock()
            scale = self._fontsize / LAYOUT_PX
            for offset, ch in enumerate(text):
                if ch not in (SOFT_BREAK, " "):
                    continue
                cursor.setPosition(offset + 1)
                fmt = cursor.charFormat()
                want = SOFT_BREAK if offset in breaks else " "
                extra = spacing.get(offset, 0.0) / scale if want == " " else 0.0
                if ch != want:
                    cursor.setPosition(offset)
                    cursor.setPosition(offset + 1, QTextCursor.MoveMode.KeepAnchor)
                    fmt.setFontWordSpacing(extra)
                    cursor.insertText(want, fmt)
                elif abs(fmt.fontWordSpacing() - extra) > 1e-3:
                    cursor.setPosition(offset)
                    cursor.setPosition(offset + 1, QTextCursor.MoveMode.KeepAnchor)
                    change = QTextCharFormat()
                    change.setFontWordSpacing(extra)
                    cursor.mergeCharFormat(change)
            cursor.endEditBlock()
        finally:
            self._relaying = False
        restored = self.textCursor()
        restored.setPosition(anchor)
        restored.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(restored)
        self._place()
        self.update()

    def _apply_line_height(self) -> None:
        """Force the page's own line advance instead of Qt's font-derived spacing."""
        block_format = QTextBlockFormat()
        block_format.setLineHeight(
            self._line_height / self._fontsize * LAYOUT_PX,
            QTextBlockFormat.LineHeightTypes.FixedHeight.value,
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
        first = self._baseline
        if first is None:
            first = self._rect.top() + FIRST_BASELINE_FACTOR * self._fontsize
        self.setPos(QPointF(self._rect.left(), first - self._baseline_offset()))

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
        if self._typesetter is not None:
            return "".join(run.text for run in self.runs())
        return self.toPlainText()

    def set_text(self, text: str) -> None:
        if self._typesetter is not None:
            # Page text keeps its styles: each character takes the style of the
            # one it replaces, as if it had been typed.
            self._fill(self._typesetter.restyle(text))
        else:
            self.setPlainText(text)
            self._apply_line_height()
        self._place()

    def content_height(self) -> float:
        """Height in points the text currently needs, on the line grid in use."""
        return self.line_count() * self._line_height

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
        self.committed.emit(self.text())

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
            background = QGuiApplication.palette().color(QPalette.ColorRole.Highlight)
            background.setAlpha(90)
            selection.format.setBackground(background)
            if not self._styles:
                selection.format.setForeground(self._color)
            context.selections = [selection]
        painter.save()
        if self._typesetter is not None:
            # Lines the edit has not touched are left to the page underneath, which
            # shows them exactly as they are - their own font, kerning and all. Only
            # the lines that will be rewritten are drawn here.
            self._paint_kept_selection(painter, cursor)
            painter.setClipPath(self._changed_area())
        self.document().documentLayout().draw(painter, context)
        painter.restore()
        if self._caret_on and self.hasFocus():
            self._paint_caret(painter)

    def _lines(self):
        """Every laid-out line, in order, with the top-left of its block."""
        document = self.document()
        layout = document.documentLayout()
        block = document.begin()
        while block.isValid():
            text_layout = block.layout()
            origin = layout.blockBoundingRect(block).topLeft()
            if text_layout is not None:
                for index in range(text_layout.lineCount()):
                    yield block, text_layout.lineAt(index), origin
            block = block.next()

    def _changed_area(self) -> QPainterPath:
        """The part of the item showing lines that differ from the page."""
        path = QPainterPath()
        for index, (_, line, origin) in enumerate(self._lines()):
            if index in self._kept:
                continue
            # Generous above and below: glyphs can reach past a fixed line height.
            reach = line.height() * 0.25
            path.addRect(
                QRectF(-1e6, origin.y() + line.y() - reach, 2e6, line.height() + 2 * reach)
            )
        return path

    def _paint_kept_selection(self, painter, cursor: QTextCursor) -> None:
        """Selection highlight over lines the page itself is showing."""
        if not cursor.hasSelection():
            return
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        colour = QGuiApplication.palette().color(QPalette.ColorRole.Highlight)
        colour.setAlpha(90)
        for index, (block, line, origin) in enumerate(self._lines()):
            if index not in self._kept:
                continue
            first = block.position() + line.textStart()
            last = first + line.textLength()
            if end <= first or start >= last:
                continue
            x0 = line.cursorToX(max(start, first) - block.position())
            x1 = line.cursorToX(min(end, last) - block.position())
            x0 = x0[0] if isinstance(x0, tuple) else x0
            x1 = x1[0] if isinstance(x1, tuple) else x1
            painter.fillRect(
                QRectF(origin.x() + x0, origin.y() + line.y(), x1 - x0, line.height()), colour
            )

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
        self._schedule_relayout()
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
        if event.matches(QKeySequence.StandardKey.Paste):
            # Plain text only, in the style of the text it is pasted into: a page
            # paragraph cannot take on formatting from another application.
            text = QGuiApplication.clipboard().text()
            if text:
                self.textCursor().insertText(text)
            self._caret_on = True
            self.update()
            event.accept()
            return
        if (
            self._typesetter is not None
            and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and modifiers & Qt.KeyboardModifier.ShiftModifier
            and not modifiers & Qt.KeyboardModifier.ControlModifier
        ):
            # Qt would insert a line separator, which here means a soft break; a
            # line broken by hand is a hard break.
            self.textCursor().insertBlock()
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
