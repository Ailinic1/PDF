"""Undo/redo for annotation edits.

Commands do not store raw xrefs. Deleting an annotation and undoing that delete
re-creates it with a *new* object number, so every command that touches the same
logical annotation shares an :class:`AnnotRef` whose ``xref`` is updated in place.
Without that, undoing past a delete would leave earlier edits pointing at an object
number that no longer exists.

Xrefs themselves survive PyMuPDF *incremental* saves, which is what in-place saving
uses; a full rewrite may renumber objects, so the window clears the stack in that case.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, Signal

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Sequence

    import pymupdf

    from .document import MarkupAnnot, PdfDocument, RedactAnnot, TextAnnot
    from .textedit import PageState, Run, TextBlock

log = logging.getLogger(__name__)

UNDO_LIMIT = 120
#: Whole-document snapshots are kept until they add up to this many bytes; older
#: steps are then forgotten, so a long session on a big file cannot exhaust memory.
SNAPSHOT_BUDGET = 400 * 1024 * 1024
#: The ``pno`` of a command that changed the page list rather than one page.
WHOLE_DOCUMENT = -1


class AnnotRef:
    """A stable handle to one annotation, surviving delete/undo cycles."""

    __slots__ = ("pno", "xref")

    def __init__(self, pno: int, xref: int | None = None):
        self.pno = pno
        self.xref = xref

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"AnnotRef(pno={self.pno}, xref={self.xref})"


class RefRegistry:
    """Hands out one :class:`AnnotRef` per live annotation."""

    def __init__(self) -> None:
        self._refs: list[AnnotRef] = []

    def ref_for(self, pno: int, xref: int) -> AnnotRef:
        for ref in self._refs:
            if ref.pno == pno and ref.xref == xref:
                return ref
        ref = AnnotRef(pno, xref)
        self._refs.append(ref)
        return ref

    def track(self, ref: AnnotRef) -> AnnotRef:
        if ref not in self._refs:
            self._refs.append(ref)
        return ref

    def clear(self) -> None:
        del self._refs[:]


@dataclass
class AddFreeText:
    """Insert a FreeText annotation."""

    doc: "PdfDocument"
    ref: AnnotRef
    rect: "pymupdf.Rect"
    text: str
    fontsize: float
    color: tuple[float, float, float]
    fontname: str = "helv"
    label: str = "Add text"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        self.ref.xref = self.doc.add_freetext(
            self.ref.pno, self.rect, self.text, self.fontsize, self.color, self.fontname
        )

    def undo(self) -> None:
        if self.ref.xref is not None:
            self.doc.delete_annot(self.ref.pno, self.ref.xref)
            self.ref.xref = None


@dataclass
class UpdateFreeText:
    """Change a FreeText's geometry, content or styling.

    ``before`` and ``after`` are keyword dicts for ``PdfDocument.update_freetext``;
    whatever they omit is left alone.
    """

    doc: "PdfDocument"
    ref: AnnotRef
    before: dict
    after: dict
    label: str = "Edit text"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def _apply(self, values: dict) -> None:
        if self.ref.xref is None:
            return
        self.doc.update_freetext(self.ref.pno, self.ref.xref, **values)

    def do(self) -> None:
        self._apply(self.after)

    def undo(self) -> None:
        self._apply(self.before)


@dataclass
class DeleteFreeText:
    """Remove a text box, remembering enough to put it back."""

    doc: "PdfDocument"
    ref: AnnotRef
    snapshot: "TextAnnot"
    label: str = "Delete text box"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        if self.ref.xref is not None:
            self.doc.delete_annot(self.ref.pno, self.ref.xref)
            self.ref.xref = None

    def undo(self) -> None:
        snap = self.snapshot
        self.ref.xref = self.doc.add_freetext(
            self.ref.pno,
            snap.rect,
            snap.text,
            snap.fontsize,
            snap.color,
            snap.fontname,
            rotate=snap.rotation,
        )


@dataclass
class AddHighlight:
    """Insert a Highlight annotation over pre-computed text rectangles."""

    doc: "PdfDocument"
    ref: AnnotRef
    rects: list["pymupdf.Rect"]
    color: tuple[float, float, float]
    label: str = "Add highlight"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        self.ref.xref = self.doc.add_highlight(self.ref.pno, self.rects, self.color)

    def undo(self) -> None:
        if self.ref.xref is not None:
            self.doc.delete_annot(self.ref.pno, self.ref.xref)
            self.ref.xref = None


@dataclass
class AddStrikethrough:
    """Insert a StrikeOut annotation over pre-computed text rectangles."""

    doc: "PdfDocument"
    ref: AnnotRef
    rects: list["pymupdf.Rect"]
    color: tuple[float, float, float]
    label: str = "Add strikethrough"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        self.ref.xref = self.doc.add_strikethrough(self.ref.pno, self.rects, self.color)

    def undo(self) -> None:
        if self.ref.xref is not None:
            self.doc.delete_annot(self.ref.pno, self.ref.xref)
            self.ref.xref = None


AddStrikeout = AddStrikethrough


@dataclass
class AddUnderline:
    """Insert an Underline annotation over pre-computed text rectangles."""

    doc: "PdfDocument"
    ref: AnnotRef
    rects: list["pymupdf.Rect"]
    color: tuple[float, float, float]
    label: str = "Add underline"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        self.ref.xref = self.doc.add_underline(self.ref.pno, self.rects, self.color)

    def undo(self) -> None:
        if self.ref.xref is not None:
            self.doc.delete_annot(self.ref.pno, self.ref.xref)
            self.ref.xref = None


@dataclass
class AddSquiggly:
    """Insert a Squiggly underline annotation over pre-computed text rectangles."""

    doc: "PdfDocument"
    ref: AnnotRef
    rects: list["pymupdf.Rect"]
    color: tuple[float, float, float]
    label: str = "Add squiggly"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        self.ref.xref = self.doc.add_squiggly(self.ref.pno, self.rects, self.color)

    def undo(self) -> None:
        if self.ref.xref is not None:
            self.doc.delete_annot(self.ref.pno, self.ref.xref)
            self.ref.xref = None


@dataclass
class UpdateMarkup:
    """Change a Highlight or StrikeOut annotation's colour."""

    doc: "PdfDocument"
    ref: AnnotRef
    before: tuple[float, float, float]
    after: tuple[float, float, float]
    label: str = "Recolor markup"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        if self.ref.xref is not None:
            self.doc.update_markup(self.ref.pno, self.ref.xref, color=self.after)

    def undo(self) -> None:
        if self.ref.xref is not None:
            self.doc.update_markup(self.ref.pno, self.ref.xref, color=self.before)


@dataclass
class DeleteMarkup:
    """Remove a Highlight or StrikeOut annotation, remembering enough to put it back."""

    doc: "PdfDocument"
    ref: AnnotRef
    snapshot: "MarkupAnnot"
    label: str = "Delete markup"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        if self.ref.xref is not None:
            self.doc.delete_annot(self.ref.pno, self.ref.xref)
            self.ref.xref = None

    def undo(self) -> None:
        snap = self.snapshot
        rects = list(snap.rects)
        if snap.kind == "StrikeOut":
            self.ref.xref = self.doc.add_strikethrough(self.ref.pno, rects, snap.color)
        elif snap.kind == "Underline":
            self.ref.xref = self.doc.add_underline(self.ref.pno, rects, snap.color)
        elif snap.kind == "Squiggly":
            self.ref.xref = self.doc.add_squiggly(self.ref.pno, rects, snap.color)
        else:
            self.ref.xref = self.doc.add_highlight(self.ref.pno, rects, snap.color)


@dataclass
class AddRedaction:
    """Insert one or more pending Redact annotations as a single undoable step."""

    doc: "PdfDocument"
    pno: int
    refs: list[AnnotRef]
    rects: list["pymupdf.Rect"]
    fill_color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    overlay_text: str = ""
    label: str = "Mark for redaction"

    def do(self) -> None:
        for ref, rect in zip(self.refs, self.rects):
            ref.xref = self.doc.add_redaction(
                self.pno, rect, self.fill_color, self.overlay_text
            )

    def undo(self) -> None:
        for ref in self.refs:
            if ref.xref is not None:
                self.doc.delete_annot(ref.pno, ref.xref)
                ref.xref = None


@dataclass
class UpdateRedaction:
    """Change a pending Redact annotation's geometry, fill colour, or overlay text."""

    doc: "PdfDocument"
    ref: AnnotRef
    before: dict
    after: dict
    label: str = "Edit redaction"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def _apply(self, values: dict) -> None:
        if self.ref.xref is None:
            return
        self.doc.update_redaction(self.ref.pno, self.ref.xref, **values)

    def do(self) -> None:
        self._apply(self.after)

    def undo(self) -> None:
        self._apply(self.before)


@dataclass
class DeleteRedaction:
    """Remove a pending Redact annotation, remembering enough to put it back."""

    doc: "PdfDocument"
    ref: AnnotRef
    snapshot: "RedactAnnot"
    label: str = "Delete redaction"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        if self.ref.xref is not None:
            self.doc.delete_annot(self.ref.pno, self.ref.xref)
            self.ref.xref = None

    def undo(self) -> None:
        snap = self.snapshot
        self.ref.xref = self.doc.add_redaction(
            self.ref.pno,
            snap.rect,
            snap.fill_color,
            snap.overlay_text,
        )


@dataclass
class ReplacePageText:
    """Rewrite a paragraph of the page's own text.

    Undo restores the page's content stream and resources verbatim rather than
    typesetting the old words again, so undoing an edit leaves the page byte-for-byte
    as it was - which re-typesetting could only approximate. ``text`` is plain text or
    styled runs, as :meth:`PdfDocument.replace_block_text` takes it.
    """

    doc: "PdfDocument"
    pno: int
    block: "TextBlock"
    text: "str | Sequence[Run]"
    before: "PageState | None" = None
    after: "PageState | None" = None
    #: How many lines the paragraph gained, for the window to mention.
    lines_added: int = 0
    label: str = "Edit page text"
    #: Whether the edit has been performed once. The block description is only valid
    #: against the page as it was, so it is never re-typeset: a redo replays the
    #: page state the first attempt produced.
    applied: bool = False

    def do(self) -> None:
        if self.after is not None:
            self.doc.set_page_state(self.pno, self.after)
            return
        if self.applied:
            return
        self.applied = True
        result = self.doc.replace_block_text(self.block, self.text)
        if result is not None:
            self.before, self.after = result.before, result.after
            self.lines_added = result.lines_added

    def undo(self) -> None:
        if self.before is not None:
            self.doc.set_page_state(self.pno, self.before)


@dataclass
class AddAnnot:
    """Insert any annotation; undone by deleting it again.

    ``create`` makes the annotation and returns its xref. It is called again on redo,
    which gives the annotation a new object number - hence the shared :class:`AnnotRef`.
    """

    doc: "PdfDocument"
    ref: AnnotRef
    create: Callable[[], int]
    label: str = "Add annotation"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        self.ref.xref = self.create()

    def undo(self) -> None:
        if self.ref.xref is not None:
            self.doc.delete_annot(self.ref.pno, self.ref.xref)
            self.ref.xref = None


@dataclass
class UpdateAnnotRect:
    """Move or resize a shape, stamp, picture or note."""

    doc: "PdfDocument"
    ref: AnnotRef
    before: "pymupdf.Rect"
    after: "pymupdf.Rect"
    label: str = "Move annotation"

    @property
    def pno(self) -> int:
        return self.ref.pno

    def do(self) -> None:
        if self.ref.xref is not None:
            self.doc.set_annot_rect(self.ref.pno, self.ref.xref, self.after)

    def undo(self) -> None:
        if self.ref.xref is not None:
            self.doc.set_annot_rect(self.ref.pno, self.ref.xref, self.before)


@dataclass
class DocumentEdit:
    """Any change at all, undone by putting the whole document back as it was.

    Used for what cannot be reversed piece by piece: deleting, reordering or turning
    pages, filling a form field, deleting someone else's annotation, stamping page
    numbers. The snapshot keeps object numbers, so the commands below this one on the
    stack still find their annotations once it is undone.

    ``operation`` receives the live :class:`pymupdf.Document`. ``pno`` is the page to
    redraw, or :data:`WHOLE_DOCUMENT` when the page list itself may have changed.
    """

    doc: "PdfDocument"
    operation: Callable[[Any], Any]
    label: str = "Edit document"
    pno: int = WHOLE_DOCUMENT
    before: bytes | None = None
    after: bytes | None = None
    #: What ``operation`` returned the first time, for the window to report.
    result: Any = None
    applied: bool = field(default=False, repr=False)

    @property
    def weight(self) -> int:
        return len(self.before or b"") + len(self.after or b"")

    def do(self) -> None:
        if self.applied:
            if self.after is not None:
                self.doc.restore(self.after)
            return
        self.before = self.doc.snapshot()
        try:
            self.result = self.doc.apply(self.operation)
        except Exception:
            # Leave nothing half-done behind a failed edit.
            self.doc.restore(self.before)
            raise
        self.applied = True

    def undo(self) -> None:
        if self.before is None:
            return
        if self.after is None:
            # Taken lazily: most edits are never undone, and this halves their cost.
            self.after = self.doc.snapshot()
        self.doc.restore(self.before)


@dataclass
class RotatePage:
    """Rotate one page to a new clockwise angle (a multiple of 90 degrees)."""

    doc: "PdfDocument"
    pno: int
    before: int
    after: int
    label: str = "Rotate page"

    def do(self) -> None:
        self.doc.set_page_rotation(self.pno, self.after)

    def undo(self) -> None:
        self.doc.set_page_rotation(self.pno, self.before)


@dataclass
class UpdateFormField:
    """Change the value of an interactive PDF form field, with undo/redo support.

    For radio button groups, ``before_target`` records the previously selected
    button ``(pno, xref)`` so undoing restores that exact button even across pages.
    """

    doc: "PdfDocument"
    pno: int
    xref: int
    before: str
    after: str
    before_target: tuple[int, int] | None = None
    label: str = "Edit form field"
    affected_pages: tuple[int, ...] = ()

    def _apply(self, target_pno: int, target_xref: int, value: str) -> None:
        pages = self.doc.set_form_field_value(target_pno, target_xref, value)
        combined = set(self.affected_pages) | set(pages) | {self.pno, target_pno}
        self.affected_pages = tuple(sorted(combined))

    def do(self) -> None:
        self._apply(self.pno, self.xref, self.after)

    def undo(self) -> None:
        if self.before_target is not None:
            prev_pno, prev_xref = self.before_target
            self._apply(prev_pno, prev_xref, self.before)
        else:
            self._apply(self.pno, self.xref, self.before)


@dataclass
class UpdateXfaField:
    """Change the value of one XFA form field, with undo/redo support."""

    doc: "PdfDocument"
    data_path: tuple[tuple[str, int], ...]
    before: str
    after: str
    label: str = "Edit XFA field"
    affected_pages: tuple[int, ...] = ()

    def do(self) -> None:
        self.doc.set_xfa_field_value(self.data_path, self.after)

    def undo(self) -> None:
        self.doc.set_xfa_field_value(self.data_path, self.before)


class UndoStack(QObject):
    """A plain two-list undo stack; emits which page needs re-rendering."""

    changed = Signal()
    pageDirty = Signal(int)

    def __init__(self, parent: QObject | None = None, limit: int = UNDO_LIMIT):
        super().__init__(parent)
        self._limit = limit
        self._undo: list = []
        self._redo: list = []
        self.refs = RefRegistry()

    def _emit_dirty(self, command) -> None:
        pages = getattr(command, "affected_pages", None)
        if pages:
            for pno in pages:
                self.pageDirty.emit(pno)
        else:
            self.pageDirty.emit(command.pno)

    def push(self, command) -> None:
        command.do()
        ref = getattr(command, "ref", None)
        if ref is not None:  # page-text edits are not tied to an annotation
            self.refs.track(ref)
        for extra_ref in getattr(command, "refs", ()):
            self.refs.track(extra_ref)
        self._undo.append(command)
        del self._redo[:]
        if len(self._undo) > self._limit:
            del self._undo[0 : len(self._undo) - self._limit]
        self._trim_snapshots()
        self._emit_dirty(command)
        self.changed.emit()

    def undo(self) -> None:
        if not self._undo:
            return
        command = self._undo.pop()
        command.undo()
        self._redo.append(command)
        self._emit_dirty(command)
        self.changed.emit()

    def redo(self) -> None:
        if not self._redo:
            return
        command = self._redo.pop()
        command.do()
        self._undo.append(command)
        self._emit_dirty(command)
        self.changed.emit()

    def _trim_snapshots(self) -> None:
        """Forget the oldest steps once their document snapshots grow too large."""
        total = sum(getattr(command, "weight", 0) for command in self._undo)
        while self._undo and total > SNAPSHOT_BUDGET:
            total -= getattr(self._undo.pop(0), "weight", 0)

    def clear(self) -> None:
        del self._undo[:]
        del self._redo[:]
        self.refs.clear()
        self.changed.emit()

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    @property
    def undo_label(self) -> str:
        return f"Undo {self._undo[-1].label.lower()}" if self._undo else "Undo"

    @property
    def redo_label(self) -> str:
        return f"Redo {self._redo[-1].label.lower()}" if self._redo else "Redo"
