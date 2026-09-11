"""Undo/redo for annotation edits.

Each command knows how to re-create its annotation and how to remove it again by
xref. Xrefs stay valid across PyMuPDF *incremental* saves, which is what Emberleaf
uses for in-place saves; a full rewrite may renumber objects, so the window clears the
stack in that case.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal

if TYPE_CHECKING:  # pragma: no cover
    import pymupdf

    from .document import PdfDocument

log = logging.getLogger(__name__)

UNDO_LIMIT = 120


@dataclass
class AddFreeText:
    """Insert a FreeText annotation."""

    doc: "PdfDocument"
    pno: int
    rect: "pymupdf.Rect"
    text: str
    fontsize: float
    color: tuple[float, float, float]
    fontname: str = "helv"
    label: str = "Add text"
    xref: int | None = field(default=None, repr=False)

    def do(self) -> None:
        self.xref = self.doc.add_freetext(
            self.pno, self.rect, self.text, self.fontsize, self.color, self.fontname
        )

    def undo(self) -> None:
        if self.xref is not None:
            self.doc.delete_annot(self.pno, self.xref)
            self.xref = None


@dataclass
class AddHighlight:
    """Insert a Highlight annotation over pre-computed text rectangles."""

    doc: "PdfDocument"
    pno: int
    rects: list["pymupdf.Rect"]
    color: tuple[float, float, float]
    label: str = "Add highlight"
    xref: int | None = field(default=None, repr=False)

    def do(self) -> None:
        self.xref = self.doc.add_highlight(self.pno, self.rects, self.color)

    def undo(self) -> None:
        if self.xref is not None:
            self.doc.delete_annot(self.pno, self.xref)
            self.xref = None


class UndoStack(QObject):
    """A plain two-list undo stack; emits which page needs re-rendering."""

    changed = Signal()
    pageDirty = Signal(int)

    def __init__(self, parent: QObject | None = None, limit: int = UNDO_LIMIT):
        super().__init__(parent)
        self._limit = limit
        self._undo: list = []
        self._redo: list = []

    def push(self, command) -> None:
        command.do()
        self._undo.append(command)
        del self._redo[:]
        if len(self._undo) > self._limit:
            del self._undo[0 : len(self._undo) - self._limit]
        self.pageDirty.emit(command.pno)
        self.changed.emit()

    def undo(self) -> None:
        if not self._undo:
            return
        command = self._undo.pop()
        command.undo()
        self._redo.append(command)
        self.pageDirty.emit(command.pno)
        self.changed.emit()

    def redo(self) -> None:
        if not self._redo:
            return
        command = self._redo.pop()
        command.do()
        self._undo.append(command)
        self.pageDirty.emit(command.pno)
        self.changed.emit()

    def clear(self) -> None:
        del self._undo[:]
        del self._redo[:]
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
