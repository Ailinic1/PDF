"""Finding text in a document: what Ctrl+F runs.

MuPDF's own search reports one rectangle per line of a hit with nothing to say which
rectangles belong together, so a phrase that wraps would count as two matches and could
not be highlighted as one. Emberleaf builds its own per-page haystack from the
character layout instead: one string per page, with every character's box kept beside
it, so a hit maps straight back to the line rectangles it covers.

Only the strings are cached. Character boxes are rebuilt for the pages that actually
hit, which keeps a thousand-page document's index down to its text.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from PySide6.QtCore import QObject, QTimer, Signal

from .document import PdfDocument, pymupdf

#: Ligatures are expanded so that "fi" finds the "ﬁ" glyph; whitespace is kept so
#: that words stay apart and lines can be joined with a single space.
EXTRACT_FLAGS = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP
#: How long one slice of a background scan may hold the GUI thread.
SLICE_MS = 25


@dataclass(frozen=True)
class PageText:
    """One page's searchable text, as typed and case-folded."""

    text: str
    folded: str


@dataclass(frozen=True)
class Match:
    """One hit: its page, and one rectangle per line it covers, in PDF points."""

    pno: int
    rects: tuple[tuple[float, float, float, float], ...]


def fold(text: str) -> str:
    """Lower-case ``text`` one character at a time, so indices still line up.

    ``str.lower`` turns a handful of characters into two, which would shift every
    match after them; those are left as they are.
    """
    out = []
    for char in text:
        low = char.lower()
        out.append(low if len(low) == 1 else char)
    return "".join(out)


def normalize_query(query: str) -> str:
    """Collapse runs of whitespace, the same way the page text is collapsed."""
    return " ".join(query.split())


def layout(raw: dict) -> tuple[str, list[tuple[tuple, int] | None]]:
    """Page text with whitespace collapsed, and each character's ``(bbox, line)``.

    Line breaks become a single space, so a phrase that wraps onto the next line is
    still found. Spaces carry no box of their own.
    """
    chars: list[str] = []
    boxes: list[tuple[tuple, int] | None] = []

    def space() -> None:
        if chars and chars[-1] != " ":
            chars.append(" ")
            boxes.append(None)

    line_id = 0
    for block in raw.get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            line_id += 1
            for span in line.get("spans", ()):
                for char in span.get("chars", ()):
                    c = char.get("c", "")
                    if not c or c.isspace():
                        space()
                    else:
                        chars.append(c)
                        boxes.append((tuple(char["bbox"]), line_id))
            space()
    return "".join(chars), boxes


def find_all(haystack: str, needle: str) -> list[int]:
    """Start index of every non-overlapping occurrence of ``needle``."""
    found = []
    if not needle:
        return found
    start = haystack.find(needle)
    while start >= 0:
        found.append(start)
        start = haystack.find(needle, start + len(needle))
    return found


def rects_for(
    boxes: list[tuple[tuple, int] | None], start: int, length: int
) -> tuple[tuple[float, float, float, float], ...]:
    """The characters ``start..start+length`` merged into one rectangle per line."""
    merged: dict[int, list[float]] = {}
    for entry in boxes[start : start + length]:
        if entry is None:
            continue
        (x0, y0, x1, y1), line = entry
        rect = merged.get(line)
        if rect is None:
            merged[line] = [x0, y0, x1, y1]
        else:
            rect[0] = min(rect[0], x0)
            rect[1] = min(rect[1], y0)
            rect[2] = max(rect[2], x1)
            rect[3] = max(rect[3], y1)
    return tuple(tuple(rect) for rect in merged.values())


def page_text(doc: PdfDocument, pno: int) -> PageText:
    """The cached haystack for one page, built on first use."""
    cached = doc.search_cache.get(pno)
    if cached is None:
        text, _boxes = layout(doc.page_raw_text(pno, EXTRACT_FLAGS))
        cached = PageText(text, fold(text))
        doc.search_cache[pno] = cached
    return cached


def search_page(doc: PdfDocument, pno: int, query: str, match_case: bool) -> list[Match]:
    """Every match for ``query`` on one page, in reading order."""
    needle = normalize_query(query)
    if not needle:
        return []
    haystack = page_text(doc, pno)
    starts = (
        find_all(haystack.text, needle)
        if match_case
        else find_all(haystack.folded, fold(needle))
    )
    if not starts:
        return []
    # Only a page that hits pays for its character boxes.
    _text, boxes = layout(doc.page_raw_text(pno, EXTRACT_FLAGS))
    rotated = doc.page_rotation(pno) != 0
    matches = []
    for start in starts:
        rects = rects_for(boxes, start, len(needle))
        if rects and rotated:
            rects = tuple(
                (r.x0, r.y0, r.x1, r.y1)
                for r in (doc.to_display_rect(pno, pymupdf.Rect(*box)) for box in rects)
            )
        if rects:
            matches.append(Match(pno, rects))
    return matches


class DocumentSearch(QObject):
    """Searches one document a slice at a time, so typing never stalls the window.

    The scan starts on the page being read and wraps around, so the nearest match
    turns up first; :attr:`matches` is always kept in document order.
    """

    #: The match list grew or was reset; ``finished`` says whether the scan is done.
    updated = Signal(bool)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.doc: PdfDocument | None = None
        self.query = ""
        self.match_case = False
        self.matches: list[Match] = []
        self._by_page: dict[int, list[Match]] = {}
        self._pending: list[int] = []
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._step)

    @property
    def running(self) -> bool:
        return bool(self._pending)

    def start(
        self, doc: PdfDocument | None, query: str, match_case: bool, from_page: int = 0
    ) -> None:
        """Begin a new search, dropping whatever the last one found."""
        self.cancel()
        self.doc = doc
        self.query = query
        self.match_case = match_case
        self.matches = []
        self._by_page = {}
        if doc is None or not normalize_query(query):
            self.updated.emit(True)
            return
        count = doc.page_count
        first = max(0, min(from_page, count - 1))
        self._pending = [(first + offset) % count for offset in range(count)]
        self._step()

    def cancel(self) -> None:
        self._timer.stop()
        self._pending = []

    def clear(self) -> None:
        self.cancel()
        self.doc = None
        self.query = ""
        self.matches = []
        self._by_page = {}

    def refresh_page(self, pno: int) -> None:
        """Search one page again after it changed, leaving the rest alone."""
        doc = self.doc
        if doc is None or doc.closed or not normalize_query(self.query):
            return
        if pno in self._pending:
            return  # the scan has not reached it yet, and will see the new text
        hits = search_page(doc, pno, self.query, self.match_case)
        if hits:
            self._by_page[pno] = hits
        else:
            self._by_page.pop(pno, None)
        self._collect()
        self.updated.emit(not self._pending)

    def _collect(self) -> None:
        self.matches = [
            match for pno in sorted(self._by_page) for match in self._by_page[pno]
        ]

    def _step(self) -> None:
        doc = self.doc
        if doc is None or doc.closed:
            self.cancel()
            return
        deadline = time.monotonic() + SLICE_MS / 1000.0
        found = False
        while self._pending and time.monotonic() < deadline:
            pno = self._pending.pop(0)
            hits = search_page(doc, pno, self.query, self.match_case)
            if hits:
                self._by_page[pno] = hits
                found = True
        if found:
            self._collect()
        finished = not self._pending
        if found or finished:
            self.updated.emit(finished)
        if not finished:
            self._timer.start()
