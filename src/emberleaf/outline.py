"""Chapter detection: the document's own outline, or headings inferred from layout.

Most PDFs that matter carry a real outline (bookmarks), and that is always preferred.
Plenty do not, so Emberleaf falls back to inferring headings from font size and weight.
Detection runs on a worker thread and takes the document lock one page at a time, so a
long scan interleaves with page rendering instead of blocking it.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from .document import PdfDocument

log = logging.getLogger(__name__)

#: Pages to scan when inferring headings. Keeps the scan bounded on huge documents.
MAX_SCAN_PAGES = 400
#: A heading must be at least this much larger than body text.
SIZE_RATIO = 1.15
#: ...or this much larger, if it is also bold.
BOLD_SIZE_RATIO = 1.02
#: Bit 4 of a span's flags marks a bold face in PyMuPDF.
BOLD_FLAG = 1 << 4
MIN_TITLE_CHARS = 2
MAX_TITLE_CHARS = 120
#: A line repeated on more than this share of pages is a running header, not a chapter.
REPEAT_SHARE = 0.3
MAX_LEVELS = 3


@dataclass(frozen=True)
class Chapter:
    """One navigable location in the document."""

    title: str
    page: int  # 0-based
    level: int  # 1 = top level
    y: float | None = None  # vertical position on the page, in points


def from_toc(doc: PdfDocument) -> list[Chapter]:
    """The document's own outline, if it has one."""
    with doc.lock:
        try:
            raw = doc.doc.get_toc(simple=False)
        except Exception as exc:  # pragma: no cover - malformed outlines
            log.warning("could not read the document outline: %s", exc)
            return []

    chapters: list[Chapter] = []
    for entry in raw:
        level, title, page = entry[0], entry[1], entry[2]
        if page is None or page < 1:
            continue
        y = None
        if len(entry) > 3 and isinstance(entry[3], dict):
            point = entry[3].get("to")
            if point is not None:
                y = float(getattr(point, "y", 0.0))
        title = " ".join(str(title).split())
        if not title:
            continue
        chapters.append(
            Chapter(title=title, page=page - 1, level=max(1, int(level)), y=y)
        )
    return chapters


def _lines_of(doc: PdfDocument, pno: int) -> list[tuple[str, float, bool, float]]:
    """``(text, size, bold, y)`` for each text line on a page."""
    try:
        data = doc.page_text_dict(pno)
    except Exception as exc:  # pragma: no cover - damaged pages
        log.debug("text extraction failed on page %s: %s", pno, exc)
        return []

    lines = []
    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue  # image block
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            if not spans:
                continue
            text = " ".join(span.get("text", "") for span in spans)
            text = " ".join(text.split())
            if not text:
                continue
            size = max(float(span.get("size", 0.0)) for span in spans)
            bold = any(int(span.get("flags", 0)) & BOLD_FLAG for span in spans)
            y = float(line.get("bbox", (0, 0, 0, 0))[1])
            lines.append((text, size, bold, y))
    return lines


def _looks_like_heading(text: str) -> bool:
    if not (MIN_TITLE_CHARS <= len(text) <= MAX_TITLE_CHARS):
        return False
    if not any(char.isalpha() for char in text):
        return False  # page numbers, rules, dingbats
    letters = sum(char.isalpha() for char in text)
    return letters >= len(text) * 0.4


def detect(doc: PdfDocument, max_pages: int = MAX_SCAN_PAGES) -> list[Chapter]:
    """Infer chapters from font size and weight when there is no outline."""
    page_count = min(doc.page_count, max_pages)
    if page_count == 0:
        return []

    scanned: list[list[tuple[str, float, bool, float]]] = []
    weights: Counter[float] = Counter()
    for pno in range(page_count):
        lines = _lines_of(doc, pno)
        scanned.append(lines)
        for text, size, _bold, _y in lines:
            # Weight by length so body text dominates, not a few large words.
            weights[round(size, 1)] += len(text)
    if not weights:
        return []
    body_size = weights.most_common(1)[0][0]

    # Drop running headers and footers: the same line on many pages is furniture.
    repeats = Counter(
        text for lines in scanned for text, _s, _b, _y in lines
    )
    repeat_limit = max(2, int(page_count * REPEAT_SHARE))

    # (title, page, size, y) for each line that reads like a heading.
    candidates: list[tuple[str, int, float, float]] = []
    for pno, lines in enumerate(scanned):
        for text, size, bold, y in lines:
            threshold = BOLD_SIZE_RATIO if bold else SIZE_RATIO
            if size < body_size * threshold:
                continue
            if not _looks_like_heading(text):
                continue
            if page_count > 3 and repeats[text] > repeat_limit:
                continue
            candidates.append((text, pno, round(size, 1), y))

    if not candidates:
        return []

    # Bigger type means a higher level, capped so the tree stays shallow.
    ranked = sorted({size for _t, _p, size, _y in candidates}, reverse=True)
    levels = {size: min(index + 1, MAX_LEVELS) for index, size in enumerate(ranked)}
    return [
        Chapter(title=title, page=pno, level=levels[size], y=y)
        for title, pno, size, y in candidates
    ]


class ChapterFinder(QObject):
    """Runs outline lookup and heading detection off the GUI thread."""

    #: ``(chapters, source)`` where source is ``"outline"``, ``"detected"`` or ``"none"``.
    ready = Signal(list, str)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._generation = 0

    def start(self, doc: PdfDocument | None) -> None:
        self._generation += 1
        if doc is None:
            self.ready.emit([], "none")
            return
        self._pool.start(_FindTask(self, doc, self._generation))

    def cancel(self) -> None:
        self._generation += 1
        self._pool.clear()

    def shutdown(self) -> None:
        self.cancel()
        self._pool.waitForDone(3000)

    def _deliver(self, chapters: list[Chapter], source: str, generation: int) -> None:
        if generation == self._generation:
            self.ready.emit(chapters, source)


class _FindTask(QRunnable):
    def __init__(self, sink: ChapterFinder, doc: PdfDocument, generation: int):
        super().__init__()
        self._sink = sink
        self._doc = doc
        self._generation = generation

    def run(self) -> None:  # pragma: no cover - worker thread
        try:
            chapters = from_toc(self._doc)
            source = "outline"
            if not chapters:
                chapters = detect(self._doc)
                source = "detected" if chapters else "none"
        except Exception as exc:
            log.warning("chapter detection failed: %s", exc)
            chapters, source = [], "none"
        self._sink._deliver(chapters, source, self._generation)
