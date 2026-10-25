"""PDF model layer: a thin, thread-safe wrapper around PyMuPDF."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

try:  # PyMuPDF >= 1.24 prefers the `pymupdf` name; `fitz` is the legacy alias.
    import pymupdf
except ImportError:  # pragma: no cover - older PyMuPDF
    import fitz as pymupdf

from . import sysfonts
from .config import file_hash
from .reading import Reading, read
from .textedit import (
    EditFont,
    EditResult,
    PageState,
    Run,
    TextBlock,
    TextLine,
    blocks_from_dict,
    changed_lines,
    choose_font,
    measurer,
    plan,
    restyle,
    segments,
)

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

#: Prefix of the resource names Emberleaf gives fonts it embeds to rewrite text
#: with. The rest of the name is a digest of the font program, so one page can carry
#: several - a paragraph with a bold phrase needs two - and the same font embedded
#: again by a later edit is found under the name it already has.
EMBED_ALIAS = "EmberleafEdit"

#: Words closer than this (in points) to the drag point are treated as "hit".
_SNAP_SLOP = 36.0
#: A text line whose direction leans further than this (the sine of its angle) from
#: the horizontal runs sideways.
_LEVEL = 0.1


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
        self._readings: dict[int, Reading] = {}
        self._text_annots: dict[int, list[TextAnnot]] = {}
        self._blocks: dict[int, list[TextBlock]] = {}
        #: Per-page search text, owned by :mod:`emberleaf.search`.
        self.search_cache: dict[int, object] = {}
        #: Whether an edit has embedded a whole font program, which is worth cutting
        #: down to the glyphs used before the file is written.
        self.embedded_fonts = False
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

    @property
    def closed(self) -> bool:
        with self.lock:
            return self.doc.is_closed

    def close(self) -> None:
        with self.lock:
            try:
                self.doc.close()
            except Exception:  # pragma: no cover - already closed
                pass

    # -- text geometry ------------------------------------------------------

    def words(self, pno: int) -> list[tuple]:
        """Cached ``get_text("words")`` output in reading order for one page.

        The order goes down one column before starting the next (see
        :mod:`emberleaf.reading`), so a drag inside one column stays in it.
        """
        return self.reading(pno).words

    def reading(self, pno: int) -> Reading:
        """A page's words in reading order and the boxes of its columns, cached."""
        cached = self._readings.get(pno)
        if cached is None:
            with self.lock:
                page = self.doc[pno]
                textpage = page.get_textpage(flags=pymupdf.TEXTFLAGS_WORDS)
                found = page.get_text("words", textpage=textpage)
                layout = page.get_text("dict", textpage=textpage)
            sideways = {
                (block["number"], index)
                for block in layout["blocks"]
                for index, line in enumerate(block.get("lines", ()))
                if abs(line["dir"][1]) > _LEVEL
            }
            cached = read(found, sideways)
            self._readings[pno] = cached
        return cached

    def page_text_dict(self, pno: int) -> dict:
        """Full layout dictionary for a page. Locked per call so long scans interleave."""
        with self.lock:
            return self.doc[pno].get_text("dict")

    def page_raw_text(self, pno: int, flags: int) -> dict:
        """Character-level layout for a page (``rawdict``), uncached."""
        with self.lock:
            return self.doc[pno].get_text("rawdict", flags=flags)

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
        reading = self.reading(pno)
        words = reading.words
        if not words:
            return []
        first = _nearest_word(words, start, reading.columns, reading.upright)
        last = _nearest_word(words, end, reading.columns, reading.upright)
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

    def add_strikethrough(
        self,
        pno: int,
        rects: list["pymupdf.Rect"],
        color: tuple[float, float, float],
    ) -> int:
        """Insert a real StrikeOut annotation covering ``rects``; return its xref."""
        quads = [pymupdf.Rect(r).quad for r in rects]
        with self.lock:
            page = self.doc[pno]
            annot = page.add_strikeout_annot(quads=quads)
            annot.set_colors(stroke=color)
            annot.set_info(title="Emberleaf")
            annot.update()
            self._touch(pno)
            return annot.xref

    def add_strikeout(
        self,
        pno: int,
        rects: list["pymupdf.Rect"],
        color: tuple[float, float, float],
    ) -> int:
        return self.add_strikethrough(pno, rects, color)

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
        self._readings.pop(pno, None)
        self._text_annots.pop(pno, None)
        self._blocks.pop(pno, None)
        self.search_cache.pop(pno, None)

    # -- editing the page's own text ----------------------------------------

    def text_blocks(self, pno: int) -> list[TextBlock]:
        """The editable paragraphs on a page, cached until the page changes."""
        cached = self._blocks.get(pno)
        if cached is None:
            # Character by character, to know where each line's ink really ends.
            cached = blocks_from_dict(pno, self.page_raw_text(pno, pymupdf.TEXTFLAGS_DICT))
            self._blocks[pno] = cached
        return cached

    def text_block_at(self, pno: int, point: "pymupdf.Point") -> TextBlock | None:
        """The smallest paragraph containing ``point``.

        Smallest, because block rectangles can nest - a heading sitting inside a
        column's bounding box, say - and the tighter one is what was pointed at.
        """
        hits = [block for block in self.text_blocks(pno) if block.contains(point)]
        if not hits:
            return None
        return min(hits, key=lambda block: block.rect.get_area())

    def font_program(self, pno: int, fontname: str) -> bytes | None:
        """The embedded program for a span's font, if the PDF carries one.

        A page's font table and its text spans routinely spell the same face
        differently - ``DejaVu Serif Book`` in the table against ``DejaVuSerif`` in the
        span - so names are compared with the punctuation and subset prefix stripped,
        preferring an exact match before a prefix one. That preference matters where a
        family ships several weights: ``Helvetica`` must not be handed out for a span
        set in ``Helvetica-Bold``. Nor may a prefix match add a weight or a slant the
        span's name does not have - ``Charis SIL Bold`` is not the program for a span
        in plain ``CharisSIL``, however close the names.
        """
        wanted = _normalise_font_name(fontname)
        with self.lock:
            candidates = [
                (entry[0], entry[3])
                for entry in self.doc[pno].get_fonts(full=False)
                if entry[0] > 0
            ]
            best: int | None = None
            best_distance = None
            for xref, basefont in candidates:
                name = _normalise_font_name(basefont)
                if name == wanted:
                    best = xref
                    break
                if name.startswith(wanted) or wanted.startswith(name):
                    longer, shorter = (name, wanted) if len(name) > len(wanted) else (wanted, name)
                    if _STYLE_WORDS.search(longer[len(shorter):]):
                        continue  # a different weight or slant of the family
                    distance = abs(len(name) - len(wanted))
                    if best_distance is None or distance < best_distance:
                        best, best_distance = xref, distance
            if best is None:
                return None
            try:
                buffer = self.doc.extract_font(best)[3]
            except Exception as exc:  # pragma: no cover - damaged fonts
                log.warning("could not extract font %s: %s", fontname, exc)
                return None
            return bytes(buffer) if buffer else None

    def edit_fonts(
        self, block: TextBlock, runs: str | Sequence[Run] | None = None
    ) -> dict[int, EditFont]:
        """The face each of a paragraph's styles would be written in.

        Each is chosen for the text it would have to set: the document's own program
        if it has the glyphs, else the installed copy of the same face, else Base-14.
        Styles the text no longer uses still get a face, for the editor to show them in.
        """
        styled = block.runs if runs is None else (
            restyle(block, runs) if isinstance(runs, str) else tuple(runs)
        )
        texts: dict[int, str] = {index: "" for index in range(len(block.styles))}
        for run in styled:
            texts[run.style] = texts.get(run.style, "") + run.text
        fonts: dict[int, EditFont] = {}
        for index, style in enumerate(block.styles):
            program = self.font_program(block.pno, style.fontname)
            # The installed copy stands in for a font the PDF carries only a subset of.
            # A font it does not embed at all is drawn by every viewer with a Base-14
            # substitute, so that is what new words should be set in too.
            path = sysfonts.find(style.fontname, style.bold, style.italic) if program else None
            fonts[index] = choose_font(
                style,
                program,
                texts.get(index, ""),
                installed=sysfonts.load(path) if path else None,
                installed_label=Path(path).stem if path else "",
            )
        return fonts

    def edit_font(self, block: TextBlock, text: str | Sequence[Run] | None = None) -> EditFont:
        """The face the bulk of a paragraph would be written in."""
        return self.edit_fonts(block, text)[block.main]

    def replace_block_text(
        self, block: TextBlock, new_text: str | Sequence[Run]
    ) -> EditResult | None:
        """Re-typeset one paragraph in place.

        ``new_text`` is plain text, in which case each character keeps the style of
        the character it replaced (see :func:`~emberleaf.textedit.restyle`), or styled
        runs. Returns the page's content stream before and after the edit, which is how
        the undo stack puts it back: restoring the bytes is exact, where reversing the
        edit by re-typesetting it again would only be close.

        ``None`` means the text is unchanged and nothing was touched.
        """
        runs = restyle(block, new_text) if isinstance(new_text, str) else tuple(new_text)
        fonts = self.edit_fonts(block, runs)
        placed = plan(block, runs, fonts)
        doomed_lines, fresh_lines = changed_lines(block, placed)
        doomed = [block.lines[index] for index in doomed_lines]
        fresh = [placed[index] for index in fresh_lines]
        if not doomed and not fresh:
            return None
        measure = measurer(block, fonts)

        with self.lock:
            before = self._page_state(block.pno)
            page = self.doc[block.pno]

            kept = [
                line for index, line in enumerate(block.lines) if index not in doomed_lines
            ]
            neighbours = kept + [
                line
                for other in self.text_blocks(block.pno)
                if other.key != block.key
                for line in other.lines
            ]
            for line in doomed:
                page.add_redact_annot(
                    _redaction_rect(line, block.fontsize, neighbours), fill=None
                )
            if doomed:
                # Take out the old glyphs and nothing else: no white box painted over
                # the page, and images and vector art underneath left alone.
                page.apply_redactions(
                    images=pymupdf.PDF_REDACT_IMAGE_NONE,
                    graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                    text=pymupdf.PDF_REDACT_TEXT_REMOVE,
                )
                # Redaction rewrites the page; the old object is stale from here on.
                page = self.doc.reload_page(page)

            names: dict[int, str] = {}
            for line in fresh:
                for x, text, index in segments(line, measure):
                    style = block.styles[index]
                    font = fonts[index]
                    name = names.get(index)
                    if name is None:
                        name = font.short
                        if font.embedded:
                            name = f"{EMBED_ALIAS}{hashlib.sha1(font.buffer).hexdigest()[:10]}"
                            page.insert_font(fontname=name, fontbuffer=font.buffer)
                            self.embedded_fonts = True
                        names[index] = name
                    page.insert_text(
                        pymupdf.Point(x, line.baseline - style.rise),
                        text,
                        fontsize=style.fontsize,
                        fontname=name,
                        color=style.color,
                    )
            after = self._page_state(block.pno)
            self._touch(block.pno)
        return EditResult(
            before=before, after=after, lines_added=max(len(placed) - len(block.lines), 0)
        )

    def _page_state(self, pno: int) -> PageState:
        """Snapshot a page's content stream and resources. Caller holds the lock."""
        page = self.doc[pno]
        # One content stream, so a snapshot is one blob. Not sanitised: that would
        # drop resources the undo history may still need.
        page.clean_contents(sanitize=False)
        kind, value = self.doc.xref_get_key(page.xref, "Resources")
        return PageState(
            content=self.doc.xref_stream(page.get_contents()[0]),
            resources=value if kind != "null" else "null",
        )

    def page_state(self, pno: int) -> PageState:
        """The page's content stream and resources, as one snapshot."""
        with self.lock:
            return self._page_state(pno)

    def set_page_state(self, pno: int, state: PageState) -> None:
        """Put a page back exactly as a snapshot had it, undoing a text edit."""
        with self.lock:
            page = self.doc[pno]
            page.clean_contents(sanitize=False)
            self.doc.xref_set_key(page.xref, "Resources", state.resources)
            contents = page.get_contents()
            if contents:
                self.doc.update_stream(contents[0], state.content)
            self._touch(pno)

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
                if in_place and not self.embedded_fonts and self.can_save_incrementally():
                    self.doc.save(
                        str(target), incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP
                    )
                    self.dirty = False
                    self.content_hash = file_hash(target)
                    return True

                if self.embedded_fonts:
                    self._subset_fonts()
                if in_place:
                    # MuPDF will not rewrite the file it has open, and editing the
                    # page's own text rules out an incremental save. Write beside it
                    # and move the finished file into place: an interrupted save then
                    # leaves the original untouched rather than half-written.
                    scratch = target.with_name(f".{target.name}.emberleaf-save")
                    try:
                        self.doc.save(str(scratch), garbage=3, deflate=True)
                        self.doc.close()
                        os.replace(scratch, target)
                    except Exception:
                        scratch.unlink(missing_ok=True)
                        raise
                else:
                    self.doc.save(str(target), garbage=3, deflate=True)
                    self.doc.close()
                # Re-open from the file we just wrote so later in-place saves can be
                # incremental again, and so our view of the xref table is accurate.
                self.doc = pymupdf.open(str(target))
        except Exception as exc:
            raise PdfError(str(exc)) from exc

        self.path = target
        self.dirty = False
        self.embedded_fonts = False
        self._readings.clear()
        self._text_annots.clear()
        self._blocks.clear()
        self.search_cache.clear()
        self.content_hash = file_hash(target)
        return False


    def _subset_fonts(self) -> None:
        """Cut fonts down to the glyphs the pages use. Caller holds the lock.

        A word rewritten in an installed face embeds the whole font program - a few
        hundred kilobytes per face - and only a handful of its glyphs are used. Only
        done on a full rewrite, after which the undo history (which might need glyphs
        that are about to go) is discarded anyway.
        """
        try:
            self.doc.subset_fonts()
        except Exception as exc:  # pragma: no cover - MuPDF's subsetter is new
            log.warning("could not subset fonts; saving them whole: %s", exc)


#: Words in a font name that make it a different face of its family.
_STYLE_WORDS = re.compile(r"bold|black|heavy|semi|demi|light|thin|italic|oblique|condensed")


def _normalise_font_name(name: str) -> str:
    """Font name with its subset prefix, spaces and punctuation taken out."""
    return name.split("+")[-1].replace(" ", "").replace("-", "").replace("_", "").lower()


def _redaction_rect(
    line: TextLine, fontsize: float, neighbours: Sequence[TextLine] = ()
) -> "pymupdf.Rect":
    """The rectangle to clear for one line of replaced text.

    MuPDF removes every character whose box so much as touches the rectangle, and
    line boxes come from the font's ascent and descent - in a face with tall ones
    they overlap the lines above and below. So the rectangle keeps to the band only
    this line occupies: below the bottom of whatever line sits above it, above the
    top of whatever sits below. That still crosses every one of its own characters.
    """
    pad = fontsize * 0.08
    rect = pymupdf.Rect(line.rect)
    top, bottom = rect.y0 + pad, rect.y1 - pad
    for other in neighbours:
        if other.rect.x1 <= rect.x0 or other.rect.x0 >= rect.x1:
            continue  # beside it, not above or below
        if other.baseline < line.baseline - 0.01:
            top = max(top, other.rect.y1 + 0.01)
        elif other.baseline > line.baseline + 0.01:
            bottom = min(bottom, other.rect.y0 - 0.01)
    if bottom - top < 0.5:
        # Lines packed tighter than their boxes: a sliver across the middle of the
        # glyphs still meets every one of them.
        middle = line.baseline - 0.3 * fontsize
        top, bottom = middle - 0.25, middle + 0.25
    return pymupdf.Rect(rect.x0 - pad, top, rect.x1 + pad, bottom)


def _nearest_word(
    words: list[tuple],
    point: "pymupdf.Point",
    columns: Sequence[tuple[float, float, float, float]] = (),
    upright: int | None = None,
) -> int | None:
    """Index of the word whose rectangle is closest to ``point``, or ``None``.

    A point inside a word wins outright; otherwise the closest word within
    :data:`_SNAP_SLOP` points is used, preferring words on the same text line. A
    point inside one of ``columns`` only snaps to that column's words: dragging past
    the short last line of a paragraph must not land in the column beside it. Words
    from ``upright`` on run sideways and are only taken when the point is on one -
    a drag starting in the margin is not after arXiv's stamp.
    """
    upright = len(words) if upright is None else upright
    for index in range(upright, len(words)):
        x0, y0, x1, y1, *_rest = words[index]
        if x0 <= point.x <= x1 and y0 <= point.y <= y1:
            return index
    candidates: Sequence[int] = range(upright)
    inside = [box for box in columns if box[0] <= point.x <= box[2] and box[1] <= point.y <= box[3]]
    if inside:
        x0, y0, x1, y1 = min(inside, key=lambda box: (box[2] - box[0]) * (box[3] - box[1]))
        own = [
            index
            for index, word in enumerate(words[:upright])
            if x0 <= (word[0] + word[2]) / 2 <= x1 and y0 <= (word[1] + word[3]) / 2 <= y1
        ]
        candidates = own or candidates
    best_index: int | None = None
    best_score = (True, float("inf"))
    for index in candidates:
        x0, y0, x1, y1, *_rest = words[index]
        dx = max(x0 - point.x, 0.0, point.x - x1)
        dy = max(y0 - point.y, 0.0, point.y - y1)
        if dx == 0.0 and dy == 0.0:
            return index
        if dy > _SNAP_SLOP or (dx > _SNAP_SLOP * 4 and dy > 0.0 and not inside):
            continue
        # The pointed-at line wins outright: past the end of a short line means that
        # line, however far short of the column's edge it stops, not the one below
        # that happens to reach further. Between lines,
        # vertical distance dominates, so the pointer stays on the nearer line.
        score = (dy > 0.0, dx if dy == 0.0 else (dy * 4.0) ** 2 + dx**2)
        if score < best_score:
            best_score = score
            best_index = index
    return best_index
