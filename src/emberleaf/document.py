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

#: Reverse lookup from the short PDF base-font name back to the UI label.
FONT_LABELS = {short: label for label, short in FREETEXT_FONTS.items()}

#: Line height as a multiple of the font size, matching MuPDF's FreeText layout.
LINE_FACTOR = 1.2
#: Where MuPDF puts the first baseline, in ems below the top of the rectangle. Its
#: appearance stream starts the text at ``height + 0.4 * fontsize`` measured up from the
#: rectangle's bottom edge and then steps down one line before drawing, which works out
#: as ``LINE_FACTOR - 0.4`` ems below the top. Emberleaf's in-place editor uses the same
#: figure so the caret sits on the same baseline the PDF will use.
FIRST_BASELINE_FACTOR = LINE_FACTOR - 0.4
#: MuPDF wraps FreeText at the full rectangle width and starts the text flush with its
#: left edge, so there is no inset to subtract.
TEXT_INSET = 0.0

#: PDF annotation flag bit 2: "do not display". Used while a note is being edited
#: in place, so its baked-in appearance does not show through the live text.
HIDDEN_FLAG = 1 << 1

#: Words closer than this (in points) to the drag point are treated as "hit".
_SNAP_SLOP = 36.0


@dataclass(frozen=True)
class TextAnnot:
    """A FreeText annotation, as Emberleaf's canvas needs to know it."""

    xref: int
    pno: int
    rect: "pymupdf.Rect"
    text: str
    fontsize: float
    fontname: str
    color: tuple[float, float, float]

    @property
    def font_label(self) -> str:
        return FONT_LABELS.get(self.fontname, "Helvetica")


@dataclass(frozen=True)
class LineSpan:
    """One highlightable run of text, already merged to a single line rectangle."""

    rect: "pymupdf.Rect"
    text: str


def wrap_text(text: str, width: float, fontname: str, fontsize: float) -> list[str]:
    """Greedily wrap ``text`` to ``width`` points, the way MuPDF lays FreeText out.

    Used to work out how tall a text box has to be. MuPDF clips a FreeText appearance
    to its rectangle, so text that does not fit would simply vanish; Emberleaf sizes the
    rectangle to the content instead.
    """
    usable = max(width - 2 * TEXT_INSET, 1.0)
    lines: list[str] = []
    for paragraph in text.split("\n"):
        if not paragraph:
            lines.append("")
            continue
        current = ""
        for word in paragraph.split(" "):
            candidate = f"{current} {word}" if current else word
            if pymupdf.get_text_length(candidate, fontname=fontname, fontsize=fontsize) <= usable:
                current = candidate
                continue
            if current:
                lines.append(current)
            # A single word too wide for the box: break it character by character.
            while pymupdf.get_text_length(word, fontname=fontname, fontsize=fontsize) > usable:
                cut = len(word)
                while cut > 1 and (
                    pymupdf.get_text_length(word[:cut], fontname=fontname, fontsize=fontsize)
                    > usable
                ):
                    cut -= 1
                lines.append(word[:cut])
                word = word[cut:]
            current = word
        lines.append(current)
    return lines or [""]


def required_height(text: str, width: float, fontname: str, fontsize: float) -> float:
    """Height in points a FreeText rectangle needs to hold ``text`` at ``width``.

    One line box per wrapped line is enough: the deepest Base-14 descender reaches
    ``FIRST_BASELINE_FACTOR + 0.3`` ems, which still fits inside ``LINE_FACTOR`` ems.
    """
    lines = wrap_text(text, width, fontname, fontsize)
    return len(lines) * fontsize * LINE_FACTOR


def parse_da(da: str) -> tuple[str, float, tuple[float, float, float]]:
    """Pull the font, size and colour out of a PDF default-appearance string.

    A ``/DA`` looks like ``1 0.43 0 rg /Helv 11 Tf``. Parsing it means Emberleaf can
    edit FreeText annotations written by any application, not just its own.
    """
    fontname, fontsize, color = "helv", 12.0, (0.0, 0.0, 0.0)
    tokens = (da or "").split()
    for index, token in enumerate(tokens):
        if token == "Tf" and index >= 2:
            raw = tokens[index - 2].lstrip("/").lower()
            for short in FREETEXT_FONTS.values():
                if raw.startswith(short) or (short == "tiro" and raw.startswith("times")):
                    fontname = short
                    break
            try:
                fontsize = float(tokens[index - 1])
            except ValueError:
                pass
        elif token == "rg" and index >= 3:
            try:
                color = tuple(float(v) for v in tokens[index - 3 : index])
            except ValueError:
                pass
        elif token == "g" and index >= 1:
            try:
                grey = float(tokens[index - 1])
                color = (grey, grey, grey)
            except ValueError:
                pass
    return fontname, max(fontsize, 1.0), color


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
        self._text_annots: dict[int, list[TextAnnot]] = {}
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

    def page_text_dict(self, pno: int) -> dict:
        """Full layout dictionary for a page. Locked per call so long scans interleave."""
        with self.lock:
            return self.doc[pno].get_text("dict")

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

    def set_annot_hidden(self, pno: int, xref: int, hidden: bool) -> bool:
        """Show or hide one annotation without counting as an edit.

        The in-place editor draws the note itself while you type, so the baked-in
        appearance underneath has to get out of the way or the text would be drawn
        twice. Hiding is a display flag, it is always put back, and it deliberately
        leaves :attr:`dirty` alone so opening an editor never makes the document look
        unsaved.
        """
        with self.lock:
            page = self.doc[pno]
            for annot in page.annots():
                if annot.xref != xref:
                    continue
                flags = annot.flags
                updated = flags | HIDDEN_FLAG if hidden else flags & ~HIDDEN_FLAG
                if updated != flags:
                    was_dirty = self.dirty
                    annot.set_flags(updated)
                    self._touch(pno)
                    self.dirty = was_dirty
                return True
        return False

    def text_annots(self, pno: int) -> list[TextAnnot]:
        """Every FreeText annotation on a page, newest last. Cached per page."""
        cached = self._text_annots.get(pno)
        if cached is not None:
            return cached
        found: list[TextAnnot] = []
        with self.lock:
            page = self.doc[pno]  # keep the page alive: annots are bound to it
            for annot in page.annots():
                if annot.type[1] != "FreeText":
                    continue
                da = self.doc.xref_get_key(annot.xref, "DA")
                fontname, fontsize, color = parse_da(da[1] if da and da[0] == "string" else "")
                found.append(
                    TextAnnot(
                        xref=annot.xref,
                        pno=pno,
                        rect=pymupdf.Rect(annot.rect),
                        text=annot.info.get("content", ""),
                        fontsize=fontsize,
                        fontname=fontname,
                        color=color,
                    )
                )
        self._text_annots[pno] = found
        return found

    def text_annot_at(self, pno: int, point: "pymupdf.Point") -> TextAnnot | None:
        """Topmost text box containing ``point``; later annotations win."""
        for annot in reversed(self.text_annots(pno)):
            if annot.rect.contains(point):
                return annot
        return None

    def find_text_annot(self, pno: int, xref: int) -> TextAnnot | None:
        return next((a for a in self.text_annots(pno) if a.xref == xref), None)

    def update_freetext(
        self,
        pno: int,
        xref: int,
        rect: "pymupdf.Rect | None" = None,
        text: str | None = None,
        fontsize: float | None = None,
        color: tuple[float, float, float] | None = None,
        fontname: str | None = None,
    ) -> bool:
        """Modify an existing FreeText in place and regenerate its appearance.

        Everything left as ``None`` keeps its current value. Returns whether the
        annotation was found.
        """
        current = self.find_text_annot(pno, xref)
        if current is None:
            return False
        new_rect = pymupdf.Rect(rect) if rect is not None else pymupdf.Rect(current.rect)
        new_text = current.text if text is None else text
        new_size = current.fontsize if fontsize is None else float(fontsize)
        new_font = current.fontname if fontname is None else fontname
        new_color = current.color if color is None else color

        with self.lock:
            page = self.doc[pno]
            target = next((a for a in page.annots() if a.xref == xref), None)
            if target is None:
                return False
            target.set_rect(new_rect)
            if text is not None:
                target.set_info(content=new_text)
            target.update(fontsize=new_size, fontname=new_font, text_color=new_color)
            self._touch(pno)
        return True

    def fit_text_rect(
        self,
        rect: "pymupdf.Rect",
        text: str,
        fontsize: float,
        fontname: str,
        grow_only: bool = True,
    ) -> "pymupdf.Rect":
        """Grow ``rect`` downwards so the wrapped text fits inside it.

        MuPDF lets overflowing FreeText spill past its rectangle rather than clipping,
        which looks broken once the box is selected, so the box is always sized to hold
        its content.
        """
        needed = required_height(text, rect.width, fontname, fontsize)
        height = max(rect.height, needed) if grow_only else needed
        return pymupdf.Rect(rect.x0, rect.y0, rect.x1, rect.y0 + height)

    def annot_count(self, pno: int) -> int:
        with self.lock:
            return sum(1 for _ in self.doc[pno].annots())

    def _touch(self, pno: int) -> None:
        self.dirty = True
        self._words.pop(pno, None)
        self._text_annots.pop(pno, None)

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
