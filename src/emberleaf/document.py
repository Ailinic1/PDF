"""PDF model layer: a thin, thread-safe wrapper around PyMuPDF."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path

try:  # PyMuPDF >= 1.24 prefers the `pymupdf` name; `fitz` is the legacy alias.
    import pymupdf
except ImportError:  # pragma: no cover - older PyMuPDF
    import fitz as pymupdf

from .config import file_hash

log = logging.getLogger(__name__)

#: Base fonts guaranteed to be present in every PDF consumer, keyed by UI label.
FREETEXT_FONTS = {"Helvetica": "helv", "Times": "tiro", "Courier": "cour"}

#: Words closer than this (in points) to the drag point are treated as "hit".
_SNAP_SLOP = 36.0


@dataclass(frozen=True)
class LineSpan:
    """One highlightable run of text, already merged to a single line rectangle."""

    rect: "pymupdf.Rect"
    text: str


class PdfError(RuntimeError):
    """Raised for document-level failures we want to show the user verbatim."""


class PdfDocument:
    """Owns a :class:`pymupdf.Document` and serialises every access to it.

    PyMuPDF documents are not thread-safe, and Emberleaf renders pages on a worker
    thread while the GUI thread edits annotations, so every entry point here takes
    :attr:`lock`. Callers that need a page object directly must hold the lock too.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.lock = threading.RLock()
        self.path: Path | None = Path(path).resolve() if path else None
        self._words: dict[int, list[tuple]] = {}
        self.dirty = False
        try:
            if self.path is None:
                self.doc = pymupdf.open()
            else:
                self.doc = pymupdf.open(str(self.path))
        except Exception as exc:  # pymupdf raises a variety of types
            raise PdfError(str(exc)) from exc
        if self.doc.needs_pass:
            self.doc.close()
            raise PdfError("This PDF is password protected; Emberleaf cannot open it.")
        self.content_hash = file_hash(self.path) if self.path else ""

    # -- basics -------------------------------------------------------------

    @property
    def page_count(self) -> int:
        with self.lock:
            return self.doc.page_count

    @property
    def display_name(self) -> str:
        return self.path.name if self.path else "Untitled"

    def page_rect(self, pno: int) -> "pymupdf.Rect":
        with self.lock:
            return self.doc[pno].rect

    def page_sizes(self) -> list[tuple[float, float]]:
        """(width, height) in points for every page, in one locked pass."""
        with self.lock:
            return [(p.rect.width, p.rect.height) for p in self.doc]

    def render(self, pno: int, zoom: float) -> tuple[bytes, int, int, int]:
        """Rasterise a page, returning ``(samples, width, height, stride)`` RGB888."""
        matrix = pymupdf.Matrix(zoom, zoom)
        with self.lock:
            pix = self.doc[pno].get_pixmap(matrix=matrix, alpha=False, annots=True)
        return pix.samples, pix.width, pix.height, pix.stride

    def close(self) -> None:
        with self.lock:
            try:
                self.doc.close()
            except Exception:  # pragma: no cover - already closed
                pass

    # -- text geometry ------------------------------------------------------

    def words(self, pno: int) -> list[tuple]:
        """Cached ``get_text("words")`` output in reading order for one page."""
        cached = self._words.get(pno)
        if cached is None:
            with self.lock:
                cached = self.doc[pno].get_text("words", sort=True)
            self._words[pno] = cached
        return cached

    def line_spans(self, pno: int) -> list[LineSpan]:
        """Words merged into per-line rectangles, in reading order.

        Highlighting whole lines (rather than individual word boxes) is what makes the
        result look like a real marker pen: the gaps between words get covered too.
        """
        spans: list[LineSpan] = []
        current_key: tuple[int, int] | None = None
        for x0, y0, x1, y1, word, block, line, _wno in self.words(pno):
            key = (block, line)
            rect = pymupdf.Rect(x0, y0, x1, y1)
            if key != current_key:
                spans.append(LineSpan(rect, word))
                current_key = key
            else:
                previous = spans[-1]
                spans[-1] = LineSpan(previous.rect | rect, f"{previous.text} {word}")
        return spans

    def snap_selection(
        self, pno: int, start: "pymupdf.Point", end: "pymupdf.Point"
    ) -> list["pymupdf.Rect"]:
        """Text-selection rectangles between two points, snapped to real text.

        Finds the word nearest each endpoint, takes every word in between in reading
        order, then merges them per line. Returns ``[]`` when the page has no text
        near the drag (scanned pages); callers fall back to a plain rectangle.
        """
        words = self.words(pno)
        if not words:
            return []
        first = _nearest_word(words, start)
        last = _nearest_word(words, end)
        if first is None or last is None:
            return []
        low, high = sorted((first, last))
        selected = words[low : high + 1]

        rects: list["pymupdf.Rect"] = []
        current_key: tuple[int, int] | None = None
        for x0, y0, x1, y1, _word, block, line, _wno in selected:
            key = (block, line)
            rect = pymupdf.Rect(x0, y0, x1, y1)
            if key != current_key:
                rects.append(rect)
                current_key = key
            else:
                rects[-1] = rects[-1] | rect
        return rects

    # -- annotations --------------------------------------------------------

    def add_freetext(
        self,
        pno: int,
        rect: "pymupdf.Rect",
        text: str,
        fontsize: float,
        color: tuple[float, float, float],
        fontname: str = "helv",
        fill: tuple[float, float, float] | None = None,
    ) -> int:
        """Insert a real FreeText annotation and return its xref."""
        with self.lock:
            page = self.doc[pno]
            annot = page.add_freetext_annot(
                rect,
                text,
                fontsize=fontsize,
                fontname=fontname,
                text_color=color,
                fill_color=fill,
                border_width=0,
            )
            annot.set_info(title="Emberleaf")
            annot.update()
            self._touch(pno)
            return annot.xref

    def add_highlight(
        self,
        pno: int,
        rects: list["pymupdf.Rect"],
        color: tuple[float, float, float],
    ) -> int:
        """Insert a real Highlight annotation covering ``rects``; return its xref."""
        quads = [pymupdf.Rect(r).quad for r in rects]
        with self.lock:
            page = self.doc[pno]
            annot = page.add_highlight_annot(quads=quads)
            annot.set_colors(stroke=color)
            annot.set_info(title="Emberleaf")
            annot.update()
            self._touch(pno)
            return annot.xref

    def delete_annot(self, pno: int, xref: int) -> bool:
        """Remove the annotation with ``xref`` from ``pno``; report whether it was there."""
        with self.lock:
            page = self.doc[pno]
            for annot in page.annots():
                if annot.xref == xref:
                    page.delete_annot(annot)
                    self._touch(pno)
                    return True
        return False

    def annot_count(self, pno: int) -> int:
        with self.lock:
            return sum(1 for _ in self.doc[pno].annots())

    def _touch(self, pno: int) -> None:
        self.dirty = True
        self._words.pop(pno, None)

    # -- saving -------------------------------------------------------------

    def can_save_incrementally(self) -> bool:
        with self.lock:
            try:
                return bool(self.doc.can_save_incrementally())
            except Exception:  # pragma: no cover - defensive
                return False

    def save(self, path: str | Path | None = None) -> bool:
        """Save the document. Returns ``True`` if xrefs survived (incremental save).

        A ``False`` return means the file was rewritten and object numbers may have
        been renumbered, so any xref-keyed undo history must be discarded.
        """
        target = Path(path).resolve() if path else self.path
        if target is None:
            raise PdfError("No destination given for save.")

        in_place = self.path is not None and target == self.path
        try:
            with self.lock:
                if in_place and self.can_save_incrementally():
                    self.doc.save(
                        str(target), incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP
                    )
                    self.dirty = False
                    self.content_hash = file_hash(target)
                    return True

                self.doc.save(str(target), garbage=3, deflate=True)
                # Re-open from the file we just wrote so later in-place saves can be
                # incremental again, and so our view of the xref table is accurate.
                self.doc.close()
                self.doc = pymupdf.open(str(target))
        except Exception as exc:
            raise PdfError(str(exc)) from exc

        self.path = target
        self.dirty = False
        self._words.clear()
        self.content_hash = file_hash(target)
        return False


def _nearest_word(words: list[tuple], point: "pymupdf.Point") -> int | None:
    """Index of the word whose rectangle is closest to ``point``, or ``None``.

    A point inside a word wins outright; otherwise the closest word within
    :data:`_SNAP_SLOP` points is used, preferring words on the same text line.
    """
    best_index: int | None = None
    best_score = float("inf")
    for index, (x0, y0, x1, y1, *_rest) in enumerate(words):
        dx = max(x0 - point.x, 0.0, point.x - x1)
        dy = max(y0 - point.y, 0.0, point.y - y1)
        if dx == 0.0 and dy == 0.0:
            return index
        # Vertical distance dominates: staying on the pointed-at line matters more
        # than being horizontally close to a word on the line above.
        score = (dy * 4.0) ** 2 + dx**2
        if score < best_score:
            best_score = score
            best_index = index
    if best_index is None:
        return None
    x0, y0, x1, y1, *_ = words[best_index]
    dx = max(x0 - point.x, 0.0, point.x - x1)
    dy = max(y0 - point.y, 0.0, point.y - y1)
    if dy > _SNAP_SLOP or dx > _SNAP_SLOP * 4:
        return None
    return best_index
