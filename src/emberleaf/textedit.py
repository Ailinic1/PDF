"""Editing the text that is already in the PDF, rather than annotating over it.

A PDF does not store paragraphs; it stores instructions to draw glyphs at positions.
Changing a word therefore means taking the paragraph apart, re-typesetting it and putting
it back on the page in the same place, in the same faces, at the same sizes and on the
same baselines. That is what this module works out; :mod:`emberleaf.document` performs it.

The unit of editing is one text block - what a reader would call a paragraph - but a
paragraph is not one style. It is a sequence of *runs*: a bold phrase, an italic title,
a word in red, a raised footnote mark. Every run keeps its own face, size, colour and
baseline shift through an edit; new words take the style of the text they were typed
into. Lines before the first change and after the last one are left strictly alone,
glyph for glyph: only the part of the paragraph that actually moved is redrawn.
"""

from __future__ import annotations

import difflib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from statistics import median

try:  # PyMuPDF >= 1.24 prefers the `pymupdf` name; `fitz` is the legacy alias.
    import pymupdf
except ImportError:  # pragma: no cover - older PyMuPDF
    import fitz as pymupdf

log = logging.getLogger(__name__)

#: Baseline-to-baseline distance to assume for a one-line paragraph, which gives no
#: evidence of its own. Every paragraph with two or more lines is measured instead.
DEFAULT_PITCH_FACTOR = 1.2

#: Bits PyMuPDF sets in a span's ``flags``.
ITALIC_FLAG = 1 << 1
SERIF_FLAG = 1 << 2
MONO_FLAG = 1 << 3
BOLD_FLAG = 1 << 4

#: (serif, mono) -> (regular, bold, italic, bold-italic) Base-14 short names.
_BASE14 = {
    (False, False): ("helv", "hebo", "heit", "hebi"),
    (True, False): ("tiro", "tibo", "tiit", "tibi"),
    (False, True): ("cour", "cobo", "coit", "cobi"),
    (True, True): ("cour", "cobo", "coit", "cobi"),
}

#: How a paragraph's lines sit between its margins.
LEFT, CENTER, RIGHT, JUSTIFY = "left", "center", "right", "justify"

#: A justified paragraph's lines end within this share of its width of each other,
#: and fill at least this much of it. Ragged-right text varies by a whole word.
JUSTIFY_SPREAD = 0.04
JUSTIFY_SHARE = 0.9
#: Two baselines closer together than this are treated as one line's worth of noise.
MIN_PITCH = 1.0
#: Line edges (in ems) that agree this closely count as aligned. Generous enough to
#: absorb a trailing space that one line's box includes and the next one's does not.
ALIGN_SLACK = 0.3
#: A line of a justified paragraph meets the edge to within this many ems.
FULL_LINE = 0.1
#: A line is taken to end in a hard break when the next line's first word would have
#: fitted after it with this much to spare, in ems - generous, since the word's width
#: is only estimated from the average character width of its line.
HARD_BREAK_SPARE = 0.5
HARD_BREAK_ESTIMATE = 1.5
#: Paragraphs whose left edges are within this many ems share a column: the same
#: margin, give or take a first-line indent.
COLUMN_REACH = 3.0
#: A shift of a span's baseline smaller than this share of its size is noise, not a
#: superscript.
RISE_NOISE = 0.05
#: Characters that separate words. A no-break space deliberately is not one.
BREAKS = " \t"
#: However tightly a justified paragraph is set, its spaces are never squeezed to
#: less than this share of their natural width when it is re-wrapped.
MIN_SHRINK = 0.3


def base14_for(flags: int) -> str:
    """The Base-14 face that best stands in for a span Emberleaf cannot embed."""
    variants = _BASE14[(bool(flags & SERIF_FLAG), bool(flags & MONO_FLAG))]
    index = (1 if flags & BOLD_FLAG else 0) + (2 if flags & ITALIC_FLAG else 0)
    return variants[index]


def rgb_from_int(value: int) -> tuple[float, float, float]:
    """PyMuPDF reports a span's colour as a packed sRGB integer."""
    return (
        ((value >> 16) & 0xFF) / 255.0,
        ((value >> 8) & 0xFF) / 255.0,
        (value & 0xFF) / 255.0,
    )


@dataclass(frozen=True)
class TextStyle:
    """How one run of a paragraph is set."""

    fontsize: float
    fontname: str  # the span's own font name
    flags: int
    color: tuple[float, float, float]
    #: How far the run sits above the line's baseline, in points (a superscript is
    #: positive, a subscript negative).
    rise: float = 0.0

    @property
    def base14(self) -> str:
        return base14_for(self.flags)

    @property
    def bold(self) -> bool:
        return bool(self.flags & BOLD_FLAG)

    @property
    def italic(self) -> bool:
        return bool(self.flags & ITALIC_FLAG)


@dataclass(frozen=True)
class Run:
    """A stretch of text in one style; ``style`` indexes the block's ``styles``."""

    text: str
    style: int


@dataclass(frozen=True)
class TextLine:
    """One laid-out line of page text."""

    rect: "pymupdf.Rect"
    text: str
    x: float  # where the line's glyphs start
    baseline: float
    runs: tuple[Run, ...] = ()
    #: Where its last visible glyph ends. The line's box can reach further: some
    #: writers count a trailing space as part of the line, others do not.
    end: float | None = None

    @property
    def width(self) -> float:
        return self.rect.width

    @property
    def right(self) -> float:
        return self.rect.x1 if self.end is None else self.end


@dataclass(frozen=True)
class TextBlock:
    """A paragraph of page text, and everything needed to put it back.

    ``key`` identifies the block well enough to find it again after the page has been
    re-extracted, which matters because every edit invalidates the extraction.
    """

    pno: int
    number: int
    rect: "pymupdf.Rect"
    lines: tuple[TextLine, ...]
    styles: tuple[TextStyle, ...]
    #: The paragraph as styled text: the lines' runs, joined by single spaces.
    runs: tuple[Run, ...]
    #: Index of the style most of the paragraph is set in.
    main: int
    alignment: str
    pitch: float
    #: The horizontal room the paragraph has on the page - its column - as
    #: ``(left, right)``. A line may grow into it; nothing else on the page is in it.
    column: tuple[float, float]
    #: Indices of the lines that start after a hard line break - a new paragraph
    #: inside the block, or the next line of an address. Always starts with 0.
    breaks: tuple[int, ...] = (0,)

    @property
    def key(self) -> tuple[int, int, int, int]:
        return (self.pno, int(self.rect.x0), int(self.rect.y0), int(self.rect.y1))

    @property
    def text(self) -> str:
        """The paragraph as text: soft line breaks are layout, not content, and
        become spaces; hard ones are kept as newlines."""
        return "".join(run.text for run in self.runs)

    @property
    def body_x(self) -> float:
        """Where lines that do not open a paragraph start."""
        rest = [line.x for index, line in enumerate(self.lines) if index not in self.breaks]
        return float(median(rest)) if rest else self.lines[0].x

    def starts(self, group: int) -> tuple[float, float]:
        """Where the first and the following lines of hard paragraph ``group`` start.

        A paragraph typed past the last one the block had starts like that last one.
        """
        group = min(group, len(self.breaks) - 1)
        first = self.breaks[group]
        end = self.breaks[group + 1] if group + 1 < len(self.breaks) else len(self.lines)
        body = self.lines[first + 1].x if end - first > 1 else self.body_x
        return self.lines[first].x, body

    @property
    def style(self) -> TextStyle:
        return self.styles[self.main]

    @property
    def fontsize(self) -> float:
        return self.style.fontsize

    @property
    def fontname(self) -> str:
        return self.style.fontname

    @property
    def flags(self) -> int:
        return self.style.flags

    @property
    def color(self) -> tuple[float, float, float]:
        return self.style.color

    @property
    def base14(self) -> str:
        return self.style.base14

    @property
    def justified(self) -> bool:
        return self.alignment == JUSTIFY

    @property
    def right(self) -> float:
        return self.rect.x1

    def contains(self, point: "pymupdf.Point") -> bool:
        return bool(self.rect.contains(point))


# -- reading paragraphs off the page -----------------------------------------


@dataclass
class _RawBlock:
    number: int
    rect: "pymupdf.Rect"
    lines: list[TextLine]
    styles: list[TextStyle]
    weights: list[int]

    @property
    def right(self) -> float:
        """Where the paragraph's ink ends on the right."""
        return max(line.right for line in self.lines)


def blocks_from_dict(pno: int, raw: dict) -> list[TextBlock]:
    """Turn ``page.get_text("dict")`` into the blocks Emberleaf will edit.

    Anything that is not ordinary horizontal text - images, rotated lines, empty
    blocks - is left out, so the text tool simply does not offer to edit it.
    """
    found = _rejoin(
        [
            parsed
            for raw_block in raw.get("blocks", [])
            if (parsed := _parse_block(raw_block)) is not None
        ]
    )
    page_width = float(raw.get("width") or 0.0)
    blocks: list[TextBlock] = []
    for parsed in found:
        main = max(range(len(parsed.styles)), key=lambda index: parsed.weights[index])
        size = parsed.styles[main].fontsize
        column = _column(parsed, found, page_width, size)
        alignment = _alignment(
            parsed.lines, parsed.rect, column, size, _shares_edge(parsed, found, size)
        )
        breaks = _hard_breaks(parsed.lines, parsed.rect, column, alignment, size)
        blocks.append(
            TextBlock(
                pno=pno,
                number=parsed.number,
                rect=parsed.rect,
                lines=tuple(parsed.lines),
                styles=tuple(parsed.styles),
                runs=_join_lines(parsed.lines, breaks),
                main=main,
                alignment=alignment,
                pitch=_pitch(parsed.lines, size),
                column=column,
                breaks=breaks,
            )
        )
    # Reading order, not content-stream order: a rewritten paragraph is appended to
    # the stream, and would otherwise jump to the end of the list after every edit.
    blocks.sort(key=lambda block: (round(block.rect.y0, 1), round(block.rect.x0, 1)))
    return blocks


def _parse_block(raw_block: dict) -> _RawBlock | None:
    if raw_block.get("type") != 0:
        return None
    styles: list[TextStyle] = []
    weights: list[int] = []
    lookup: dict[tuple, int] = {}
    lines: list[TextLine] = []
    for raw_line in raw_block.get("lines", []):
        direction = tuple(raw_line.get("dir", (1.0, 0.0)))
        if abs(direction[0] - 1.0) > 1e-3 or abs(direction[1]) > 1e-3:
            return None
        spans = [_span_text(span) for span in raw_line.get("spans", [])]
        spans = [span for span in spans if span["text"]]
        if not "".join(span["text"] for span in spans).strip():
            continue
        baseline = _line_baseline(spans, raw_line["bbox"][3])
        first = next(span for span in spans if span["text"].strip())
        runs: list[Run] = []
        for span in spans:
            size = round(float(span.get("size", 10.0)), 2)
            origin_y = float(span.get("origin", (0.0, baseline))[1])
            rise = round(baseline - origin_y, 2)
            if abs(rise) < RISE_NOISE * size:
                rise = 0.0
            key = (size, span.get("font", ""), int(span.get("flags", 0)),
                   int(span.get("color", 0)), rise)
            index = lookup.get(key)
            if index is None:
                index = lookup[key] = len(styles)
                styles.append(
                    TextStyle(
                        fontsize=size,
                        fontname=key[1],
                        flags=key[2],
                        color=rgb_from_int(key[3]),
                        rise=rise,
                    )
                )
                weights.append(0)
            weights[index] += len(span["text"].strip()) or 0
            runs.append(Run(span["text"], index))
        ink = [
            char["bbox"][2]
            for span in spans
            for char in span.get("chars", ())
            if not char["c"].isspace()
        ]
        lines.append(
            TextLine(
                rect=pymupdf.Rect(raw_line["bbox"]),
                text="".join(run.text for run in runs),
                x=float(first.get("origin", (raw_line["bbox"][0], 0))[0]),
                baseline=baseline,
                runs=merge(runs),
                end=float(max(ink)) if ink else None,
            )
        )
    if not lines or not any(weights):
        return None
    return _RawBlock(
        number=int(raw_block.get("number", 0)),
        rect=pymupdf.Rect(raw_block["bbox"]),
        lines=lines,
        styles=styles,
        weights=weights,
    )


def _span_text(span: dict) -> dict:
    """A span from ``dict`` or ``rawdict`` extraction, with its ``text`` filled in."""
    if "text" not in span:
        span = dict(span, text="".join(char["c"] for char in span.get("chars", ())))
    return span


def _main_size(block: _RawBlock) -> float:
    return block.styles[max(range(len(block.styles)), key=lambda i: block.weights[i])].fontsize


def _rejoin(blocks: list[_RawBlock]) -> list[_RawBlock]:
    """Put back together paragraphs that text extraction split.

    MuPDF groups lines into blocks in the order the page draws them, so a paragraph
    whose middle was rewritten - the new lines are drawn last - comes back in pieces.
    Pieces that continue each other's line grid, in the same column at the same size,
    are one paragraph again. Separate paragraphs set with no space between them are
    joined too, which is harmless: the break between them is kept as a hard one.
    """
    blocks = sorted(blocks, key=lambda block: (block.lines[0].baseline, block.rect.x0))
    out: list[_RawBlock] = []
    for block in blocks:
        size = _main_size(block)
        best: _RawBlock | None = None
        best_error = None
        for previous in out:
            last = previous.lines[-1].baseline
            gap = block.lines[0].baseline - last
            if gap <= MIN_PITCH:
                continue
            prev_size = _main_size(previous)
            if abs(prev_size - size) > 0.1 * prev_size:
                continue
            if len(previous.lines) > 1:
                expected = _pitch(previous.lines, prev_size)
            elif len(block.lines) > 1:
                expected = _pitch(block.lines, size)
            else:
                expected = DEFAULT_PITCH_FACTOR * size
            error = abs(gap - expected)
            if error > 0.15 * expected:
                continue
            a, b = previous.rect, block.rect
            overlap = min(a.x1, b.x1) - max(a.x0, b.x0)
            aligned = abs(a.x0 - b.x0) <= COLUMN_REACH * size
            if not aligned and overlap < 0.6 * min(a.width, b.width):
                continue
            if best_error is None or error < best_error:
                best, best_error = previous, error
        if best is None:
            out.append(block)
            continue
        remap: list[int] = []
        for style, weight in zip(block.styles, block.weights):
            if style in best.styles:
                index = best.styles.index(style)
            else:
                index = len(best.styles)
                best.styles.append(style)
                best.weights.append(0)
            best.weights[index] += weight
            remap.append(index)
        for line in block.lines:
            best.lines.append(
                TextLine(
                    rect=line.rect,
                    text=line.text,
                    x=line.x,
                    baseline=line.baseline,
                    runs=tuple(Run(run.text, remap[run.style]) for run in line.runs),
                    end=line.end,
                )
            )
        best.rect = pymupdf.Rect(best.rect) | block.rect
    return out


def _line_baseline(spans: list[dict], fallback: float) -> float:
    """The baseline most of a line's characters sit on.

    Not simply the first span's: a line that opens with a footnote mark or a drop of
    smaller type would otherwise put the whole line on the wrong baseline.
    """
    tally: dict[float, int] = {}
    for span in spans:
        origin = span.get("origin")
        if origin is None:
            continue
        y = round(float(origin[1]), 2)
        tally[y] = tally.get(y, 0) + max(len(span["text"].strip()), 1)
    if not tally:
        return float(fallback)
    return max(tally.items(), key=lambda item: item[1])[0]


def _join_lines(lines: Sequence[TextLine], breaks: Sequence[int] = (0,)) -> tuple[Run, ...]:
    """A paragraph's lines as one run of text: soft breaks become spaces, hard ones
    newlines."""
    joined: list[Run] = []
    for index, line in enumerate(lines):
        runs = trim(line.runs)
        if not runs:
            continue
        if joined:
            joined.append(Run("\n" if index in breaks else " ", joined[-1].style))
        joined.extend(runs)
    return merge(joined)


def trim(runs: Sequence[Run]) -> list[Run]:
    """Runs with the whitespace at either end of the whole sequence taken off."""
    out = [run for run in runs if run.text]
    while out and not out[0].text.strip():
        out.pop(0)
    while out and not out[-1].text.strip():
        out.pop()
    if out:
        out[0] = Run(out[0].text.lstrip(), out[0].style)
        out[-1] = Run(out[-1].text.rstrip(), out[-1].style)
    return out


def merge(runs: Sequence[Run]) -> tuple[Run, ...]:
    """Adjacent runs in the same style made into one; empty ones dropped."""
    out: list[Run] = []
    for run in runs:
        if not run.text:
            continue
        if out and out[-1].style == run.style:
            out[-1] = Run(out[-1].text + run.text, run.style)
        else:
            out.append(run)
    return tuple(out)


def _pitch(lines: list[TextLine], fontsize: float) -> float:
    """Distance between baselines, taken from the document rather than assumed."""
    if len(lines) < 2:
        return fontsize * DEFAULT_PITCH_FACTOR
    steps = [
        b.baseline - a.baseline
        for a, b in zip(lines, lines[1:])
        if b.baseline - a.baseline > MIN_PITCH
    ]
    return float(median(steps)) if steps else fontsize * DEFAULT_PITCH_FACTOR


def _column(
    block: _RawBlock, others: list[_RawBlock], page_width: float, fontsize: float
) -> tuple[float, float]:
    """The horizontal room a paragraph has: the extent of the column it is set in.

    The paragraphs that start at (about) the same left edge share its column, and
    the widest of them shows how far its lines may run; a paragraph with no such
    company - a date, a title - gets the page's text area. Anything set beside the
    paragraph - the next column over - is a hard limit either way.
    """
    reach = COLUMN_REACH * fontsize
    rect = block.rect
    peers = [
        other for other in others
        if other is not block and abs(other.rect.x0 - rect.x0) <= reach
    ]
    left = min(other.rect.x0 for other in others)
    if peers:
        right = max(peer.right for peer in peers)
    else:
        right = max(other.right for other in others)
    for other in others:
        o = other.rect
        if other is block or o.y1 <= rect.y0 or o.y0 >= rect.y1:
            continue  # not beside this paragraph
        if o.x0 >= rect.x1 - 1.0:
            right = min(right, o.x0 - fontsize)
        elif o.x1 <= rect.x0 + 1.0:
            left = max(left, o.x1 + fontsize)
    if page_width > 0:
        right = min(right, page_width)
    return (min(left, rect.x0), max(right, block.right))


def _shares_edge(block: _RawBlock, others: list[_RawBlock], fontsize: float) -> bool:
    """Whether the paragraph's first line ends exactly where another paragraph in
    its column ends - the mark of a justified two-liner."""
    reach = COLUMN_REACH * fontsize
    end = block.lines[0].right
    return any(
        other is not block
        and len(other.lines) > 1
        and abs(other.rect.x0 - block.rect.x0) <= reach
        and abs(other.right - end) <= FULL_LINE * fontsize
        for other in others
    )


def _alignment(
    lines: list[TextLine],
    rect: "pymupdf.Rect",
    column: tuple[float, float],
    fontsize: float,
    shares_edge: bool = False,
) -> str:
    """Whether a paragraph is set ragged right, centred, flush right or justified.

    Justification is tested by evenness, not fullness: a justified paragraph's lines
    end within a point or two of each other, while ragged-right lines end wherever the
    last word that fitted happened to end - a whole word apart. Its last line is
    excluded, since it is short either way.
    """
    slack = ALIGN_SLACK * fontsize
    edge = max(line.right for line in lines)
    starts = [line.x for line in lines]
    ends = [line.right for line in lines]
    mids = [(line.x + line.right) / 2 for line in lines]

    def even(values: list[float]) -> bool:
        return max(values) - min(values) <= slack

    if len(lines) >= 3:
        body = lines[:-1]
        width = max(rect.width, 1.0)
        body_ends = [line.right for line in body]
        if (max(body_ends) - min(body_ends)) <= JUSTIFY_SPREAD * width and all(
            (line.right - line.x) >= JUSTIFY_SHARE * (edge - line.x) for line in body
        ):
            return JUSTIFY
        # Several justified paragraphs run together in one block, as books set them:
        # most lines meet the edge exactly, and each one that falls short ends a
        # paragraph, so the line after it is indented.
        full = [abs(line.right - edge) <= FULL_LINE * fontsize for line in body]
        short = [index for index, is_full in enumerate(full) if not is_full]
        if (
            sum(full) >= 2
            and sum(full) >= 0.6 * len(body)
            and all(starts[index + 1] - min(starts) > slack for index in short)
        ):
            return JUSTIFY
    if len(lines) == 2 and shares_edge and lines[1].right < lines[0].right - slack:
        return JUSTIFY
    if len(lines) >= 2:
        if even(starts):
            return LEFT
        if even(mids):
            return CENTER
        # Flush right, unless this is only a first-line indent over a long last line.
        if even(ends) and (len(lines) > 2 or starts[0] < starts[1]):
            return RIGHT
        return LEFT
    # One line is little evidence: it is centred only if it sits in the middle of its
    # column well clear of its left edge, and flush right only if it is short and
    # stops exactly where the column does.
    left, right = column
    if starts[0] - left > 2 * fontsize and abs(mids[0] - (left + right) / 2) <= slack:
        return CENTER
    if (
        abs(ends[0] - right) <= slack
        and starts[0] - left > 0.3 * (right - left)
    ):
        return RIGHT
    return LEFT


def _hard_breaks(
    lines: list[TextLine],
    rect: "pymupdf.Rect",
    column: tuple[float, float],
    alignment: str,
    fontsize: float,
) -> tuple[int, ...]:
    """The lines that follow a hard line break rather than a wrap.

    A line that wrapped stopped because the next word would not fit; one that stops
    with room to spare for it was broken on purpose - the end of a paragraph, or the
    next line of an address or a title. Re-typesetting must keep those breaks, or an
    edit would run separate lines together.
    """
    breaks = [0]
    left, right = column
    edge = max(line.right for line in lines)
    for index in range(len(lines) - 1):
        line, after = lines[index], lines[index + 1]
        following = after.text.strip()
        if not following:
            continue
        first_word = following.split()[0]
        per_char = (after.right - after.x) / max(len(after.text.rstrip()), 1)
        needed = per_char * (len(first_word) + 1) * HARD_BREAK_ESTIMATE
        spare = HARD_BREAK_SPARE * fontsize
        if alignment == JUSTIFY:
            hard = line.right + needed + spare < edge
        elif alignment in (CENTER, RIGHT):
            hard = (line.right - line.x) + needed + spare < right - left
        else:
            hard = line.right + needed + spare < right
        if hard:
            breaks.append(index + 1)
    return tuple(breaks)


# -- fonts -------------------------------------------------------------------


class EditFont:
    """The face a run is re-typeset with, and the means to measure it.

    Emberleaf prefers the document's own font program, so replaced text matches its
    neighbours exactly. That is only possible when the program can be extracted *and*
    it has a glyph for everything being written - subset fonts routinely do not, and a
    missing glyph would come out as a blank box. The installed copy of the same face
    comes next, and only then the nearest Base-14 face, chosen from the span's
    serif/monospace/bold/italic flags.
    """

    DOCUMENT, SYSTEM, BASE14 = "document", "system", "base14"

    def __init__(
        self,
        short: str,
        buffer: bytes | None = None,
        label: str = "",
        source: str | None = None,
    ):
        self.short = short
        self.buffer = buffer
        self.label = label or short
        self.source = source or (self.DOCUMENT if buffer else self.BASE14)
        self.font = (
            pymupdf.Font(fontbuffer=buffer) if buffer else pymupdf.Font(fontname=short)
        )

    @property
    def embedded(self) -> bool:
        """Whether the font program has to be embedded to write with it."""
        return self.buffer is not None

    @property
    def bold(self) -> bool:
        return bool(self.font.is_bold)

    @property
    def italic(self) -> bool:
        return bool(self.font.is_italic)

    def text_length(self, text: str, fontsize: float) -> float:
        return float(self.font.text_length(text, fontsize))

    def covers(self, text: str) -> bool:
        return all(self.font.has_glyph(ord(ch)) for ch in set(text) if ch not in " \t\n")

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"EditFont({self.label}, {self.source})"


def choose_font(
    style: TextStyle,
    program: bytes | None,
    text: str,
    installed: bytes | None = None,
    installed_label: str = "",
) -> EditFont:
    """Pick the face to re-typeset a run with, preferring the document's own."""
    candidates = []
    if program:
        candidates.append((program, style.fontname, EditFont.DOCUMENT))
    if installed:
        candidates.append((installed, installed_label or style.fontname, EditFont.SYSTEM))
    for buffer, label, source in candidates:
        try:
            candidate = EditFont(style.base14, buffer, label=label, source=source)
        except Exception as exc:  # pragma: no cover - damaged font programs
            log.warning("could not use the %s font %s: %s", source, label, exc)
            continue
        if candidate.covers(text):
            return candidate
        log.debug("%s font %s lacks glyphs for the new text", source, label)
    return EditFont(style.base14)


#: Measures a piece of text set in one of a block's styles: ``(text, style) -> points``.
Measure = Callable[[str, int], float]


def measurer(block: TextBlock, fonts: dict[int, EditFont]) -> Measure:
    def measure(text: str, style: int) -> float:
        return fonts[style].text_length(text, block.styles[style].fontsize)

    return measure


# -- re-typesetting ----------------------------------------------------------


@dataclass(frozen=True)
class PageState:
    """Everything a page's text is drawn from: its content stream, and the resources
    that stream names its fonts in.

    The two only make sense together. Rewriting text can embed a font, and both
    redaction and content cleaning drop the fonts a page no longer uses - so putting
    back an older content stream without the resources it was written against would
    leave it naming fonts that are not there.
    """

    content: bytes
    #: The page's ``/Resources`` entry as PDF source; ``"null"`` when inherited.
    resources: str


@dataclass(frozen=True)
class EditResult:
    """What a rewritten paragraph cost: the page before and after, and how many lines
    it gained. A paragraph that grew runs on past where it used to end, which the
    window mentions, since whatever sits below it will not have moved."""

    before: PageState
    after: PageState
    lines_added: int


@dataclass(frozen=True)
class Word:
    """A word, which may change style part-way through (``*bold*ly``)."""

    pieces: tuple[Run, ...]
    #: Style of the space in front of it; ``None`` for the first word of a paragraph.
    gap: int | None
    #: Offset of its first character in the text it was read from.
    start: int = 0

    @property
    def text(self) -> str:
        return "".join(piece.text for piece in self.pieces)


#: Stands for a hard line break in a stream of words.
PARA = None


@dataclass(frozen=True)
class PlacedLine:
    """One line of laid-out text, ready to be drawn."""

    words: tuple[Word, ...]
    x: float
    baseline: float
    #: Width to stretch the line to, when the paragraph is justified.
    stretch_to: float | None = None
    #: The line of the original paragraph this one repeats word for word, if any.
    origin: int | None = None
    #: Whether it opens a paragraph - the first line, or one after a hard break.
    opens: bool = True

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words)


@dataclass(frozen=True)
class Frame:
    """The measure a paragraph is set to; the editor and the re-typesetter share it.

    Ragged and justified lines start where their paragraph's lines start (see
    :meth:`TextBlock.starts`) and must end by ``right`` - for justified text, the
    edge its lines are stretched to. Centred and flush-right lines sit wherever their
    width puts them between ``left`` and ``right``. ``shrink`` is how far a justified
    paragraph's spaces may be squeezed, as a share of their natural width: some
    writers (TeX among them) fit a word onto a line that way rather than wrap it.
    """

    left: float
    right: float
    alignment: str
    shrink: float = 1.0

    @property
    def middle(self) -> float:
        return (self.left + self.right) / 2


def tokens(runs: Sequence[Run]) -> list[Word | None]:
    """Styled text as words, with :data:`PARA` at each hard line break.

    Each word records where it starts in the text, and the style of the space before
    it, so a line can be drawn - and broken - exactly where the text says.
    """
    out: list[Word | None] = []
    chars: list[Run] = []
    start = 0
    gap: int | None = None  # style of the first space since the last word
    word_gap: int | None = None
    position = 0

    def flush() -> None:
        nonlocal chars
        if chars:
            out.append(Word(merge(chars), word_gap, start))
            chars = []

    for run in runs:
        for ch in run.text:
            if ch == "\n":
                flush()
                out.append(PARA)
                gap = None
            elif ch in BREAKS:
                if chars:
                    flush()
                    gap = run.style
                elif gap is None and out and out[-1] is not PARA:
                    gap = run.style
            else:
                if not chars:
                    start = position
                    word_gap = gap if out and out[-1] is not PARA else None
                    gap = None
                chars.append(Run(ch, run.style))
            position += 1
    flush()
    return out


def words(runs: Sequence[Run]) -> list[Word]:
    """Styled text as words, hard line breaks ignored."""
    return [token for token in tokens(runs) if token is not PARA]


def word_width(word: Word, measure: Measure) -> float:
    return sum(measure(piece.text, piece.style) for piece in word.pieces)


def gap_width(word: Word, measure: Measure) -> float:
    """The natural width of the space in front of a word."""
    return measure(" ", word.gap if word.gap is not None else word.pieces[0].style)


def line_width(line_words: Sequence[Word], measure: Measure, shrink: float = 1.0) -> float:
    total = 0.0
    for index, word in enumerate(line_words):
        if index:
            total += gap_width(word, measure) * shrink
        total += word_width(word, measure)
    return total


def _ink_end(line: TextLine, measure: Measure) -> float:
    """Where a line's last glyph ends: its box, less any trailing spaces in it."""
    if line.end is not None:
        return line.end
    trailing = len(line.text) - len(line.text.rstrip())
    if not trailing or not line.runs:
        return line.right
    return line.right - measure(" " * trailing, line.runs[-1].style)


def frame(block: TextBlock, measure: Measure) -> Frame:
    """The measure a paragraph is re-typeset to, taken from how it is set now.

    A ragged paragraph may run as far as its column allows; a justified one exactly
    to the edge its lines are stretched to, its spaces squeezed no further than its
    own lines already squeeze them.
    """
    lines = block.lines
    column_left, column_right = block.column
    alignment = block.alignment
    if alignment == CENTER:
        axis = median((line.x + line.right) / 2 for line in lines)
        half = max(
            min(axis - column_left, column_right - axis),
            max(max(axis - line.x, line.right - axis) for line in lines),
        )
        return Frame(axis - half, axis + half, alignment)
    if alignment == RIGHT:
        return Frame(column_left, median(line.right for line in lines), alignment)
    left = min(line.x for line in lines)
    if alignment != JUSTIFY:
        return Frame(left, column_right, alignment)

    full = [
        index for index in range(len(lines) - 1) if index + 1 not in block.breaks
    ] or list(range(len(lines)))
    edge = median(_ink_end(lines[index], measure) for index in full)
    shrink = 1.0
    for index in full:
        line_words = words(trim(lines[index].runs))
        if len(line_words) < 2:
            continue
        natural_gaps = sum(gap_width(word, measure) for word in line_words[1:])
        ink = sum(word_width(word, measure) for word in line_words)
        actual = _ink_end(lines[index], measure) - lines[index].x - ink
        if natural_gaps > 0:
            shrink = min(shrink, actual / natural_gaps)
    return Frame(left, edge, alignment, max(min(shrink, 1.0), MIN_SHRINK))


class Typesetter:
    """One paragraph's fonts, measure and frame, for laying out edits to it.

    The in-place editor and the writer share one, so the lines on screen while
    typing are the lines that end up in the PDF.
    """

    def __init__(self, block: TextBlock, fonts: dict[int, EditFont]):
        self.block = block
        self.fonts = fonts
        self.measure = measurer(block, fonts)
        self.frame = frame(block, self.measure)

    def plan(self, runs: Sequence[Run]) -> list[PlacedLine]:
        return plan(self.block, runs, self.fonts, self.measure, self.frame)

    def gaps(self, line: PlacedLine) -> list[float]:
        return gaps(line, self.measure)

    def width(self, text: str, style: int) -> float:
        return self.measure(text, style)

    def restyle(self, text: str) -> tuple[Run, ...]:
        return restyle(self.block, text)


def plan(
    block: TextBlock,
    runs: Sequence[Run],
    fonts: dict[int, EditFont],
    measure: Measure | None = None,
    box: Frame | None = None,
) -> list[PlacedLine]:
    """Lay styled text out on the block's own grid: its frame and its baselines.

    Lines are not simply re-wrapped. Every line of the original whose words come
    through an edit unchanged - and in the same place in the text - keeps its line
    break, however its writer chose it; only the stretch from the first changed
    line is wrapped afresh, and as soon as the wrap meets the original's line breaks
    again it falls back in with them. That is what keeps an edited paragraph - and
    one merely opened in the editor - from re-flowing anywhere but where it changed.
    """
    measure = measure or measurer(block, fonts)
    box = box or frame(block, measure)
    new = tokens(runs)
    old_lines = [words(trim(line.runs)) for line in block.lines]
    count = len(old_lines)
    breaks = set(block.breaks)

    def opens_old(k: int) -> bool:
        return k == 0 or k in breaks

    def closes_old(k: int) -> bool:
        return k + 1 == count or (k + 1) in breaks

    # The original as one stream too, to find where an edit's tail rejoins it.
    old: list[Word | None] = []
    starts_at: dict[int, int] = {}
    for k, line_words in enumerate(old_lines):
        if k and k in breaks:
            old.append(PARA)
        starts_at[len(old)] = k
        old.extend(line_words)
    common = 0
    while (
        common < min(len(old), len(new))
        and _same(old[len(old) - 1 - common], new[len(new) - 1 - common])
    ):
        common += 1

    last_baseline = block.lines[-1].baseline
    placed: list[PlacedLine] = []

    def baseline(index: int) -> float:
        if index < count:
            return block.lines[index].baseline
        return last_baseline + block.pitch * (index - count + 1)

    def place(line_words: Sequence[Word], group: int, opens: bool, closes: bool,
              origin: int | None) -> None:
        index = len(placed)
        stretch = None
        if origin is not None:
            source = block.lines[origin]
            x = source.x
            if box.alignment == JUSTIFY and not closes:
                stretch = _ink_end(source, measure) - x
        else:
            natural = line_width(line_words, measure)
            first_x, body_x = block.starts(group)
            if box.alignment == CENTER:
                x = box.middle - natural / 2
            elif box.alignment == RIGHT:
                x = box.right - natural
            else:
                x = first_x if opens else body_x
                if box.alignment == JUSTIFY and not closes:
                    stretch = box.right - x
        placed.append(
            PlacedLine(tuple(line_words), x, baseline(index), stretch, origin, opens)
        )

    def ends_paragraph(position: int) -> bool:
        return position == len(new) or new[position] is PARA

    # 1. Lines that come through unchanged, from the top.
    position = 0
    group = 0
    for k, line_words in enumerate(old_lines):
        opens = position == 0 or new[position - 1] is PARA
        if opens != opens_old(k):
            break
        stop = position + len(line_words)
        if stop > len(new) or not all(
            _same(a, b) for a, b in zip(line_words, new[position:stop])
        ):
            break
        if closes_old(k) != ends_paragraph(stop):
            break
        place(new[position:stop], group, opens, closes_old(k), k)
        position = stop
        if position < len(new) and new[position] is PARA:
            position += 1
            group += 1

    # 2. The rest, wrapped afresh until it rejoins the original.
    opens = position == 0 or new[position - 1] is PARA
    while position < len(new):
        if new[position] is PARA:
            if opens:  # two breaks in a row: an empty paragraph
                place([], group, True, True, None)
            position += 1
            group += 1
            opens = True
            continue
        remaining = len(new) - position
        k = starts_at.get(len(old) - remaining)
        if remaining <= common and k is not None and opens_old(k) == opens:
            for k2 in range(k, count):
                line_words = old_lines[k2]
                place(new[position:position + len(line_words)], group, opens_old(k2),
                      closes_old(k2), k2)
                position += len(line_words)
                if position < len(new) and new[position] is PARA:
                    position += 1
                    group += 1
            break
        first_x, body_x = block.starts(group)
        if box.alignment in (CENTER, RIGHT):
            width = box.right - box.left
        else:
            width = box.right - (first_x if opens else body_x)
        line_words = [new[position]]
        position += 1
        while position < len(new) and new[position] is not PARA:
            if line_width([*line_words, new[position]], measure, box.shrink) > width:
                break
            line_words.append(new[position])
            position += 1
        place(line_words, group, opens, ends_paragraph(position), None)
        opens = False
        if position < len(new) and new[position] is PARA:
            position += 1
            group += 1
            opens = True
    return placed


def _same(a: Word | None, b: Word | None) -> bool:
    if a is PARA or b is PARA:
        return a is b
    return a.pieces == b.pieces


def changed_lines(block: TextBlock, placed: Sequence[PlacedLine]) -> tuple[list[int], list[int]]:
    """Which lines an edit actually touches: ``(old lines to remove, new to draw)``.

    A line that repeats the original line in the same place is left exactly as it is,
    glyph for glyph - before the edit and, once the wrap has rejoined the original,
    after it.
    """
    kept = {index for index, line in enumerate(placed) if line.origin == index}
    doomed = [index for index in range(len(block.lines)) if index not in kept]
    fresh = [index for index in range(len(placed)) if index not in kept]
    return doomed, fresh


def gaps(line: PlacedLine, measure: Measure) -> list[float]:
    """The width of each space between a line's words, stretched if it is justified."""
    natural = [gap_width(word, measure) for word in line.words[1:]]
    if line.stretch_to is None or len(line.words) < 2:
        return natural
    ink = sum(word_width(word, measure) for word in line.words)
    even = (line.stretch_to - ink) / (len(line.words) - 1)
    # A gap far wider than a space means the line was never really full.
    if even > max(natural) * 4:
        return natural
    return [max(even, 0.0)] * len(natural)


def segments(line: PlacedLine, measure: Measure) -> list[tuple[float, str, int]]:
    """Where each piece of a line goes, as ``(x, text, style)``.

    Pieces in the same style are drawn as one string, spaces and all, unless the line
    is justified - then every word is placed on its own, at the gaps that make the
    line meet the margin.
    """
    if not line.words:
        return []
    spacing = gaps(line, measure)
    stretched = line.stretch_to is not None and len(line.words) > 1
    out: list[tuple[float, str, int]] = []
    x = line.x
    for index, word in enumerate(line.words):
        if index:
            if stretched:
                x += spacing[index - 1]
            else:
                style = word.gap if word.gap is not None else word.pieces[0].style
                if out and out[-1][2] == style:
                    start, text, _ = out[-1]
                    out[-1] = (start, text + " ", style)
                else:
                    out.append((x, " ", style))
                x += measure(" ", style)
        for piece in word.pieces:
            if not stretched and out and out[-1][2] == piece.style:
                start, text, _ = out[-1]
                out[-1] = (start, text + piece.text, piece.style)
            else:
                out.append((x, piece.text, piece.style))
            x += measure(piece.text, piece.style)
    return [(x, text, style) for x, text, style in out if text.strip()]


def restyle(block: TextBlock, new_text: str) -> tuple[Run, ...]:
    """Styled text for an edit given as plain text.

    The new text is aligned with the old character by character. What survived keeps
    its style; what was typed takes the style of the text it was typed after (or,
    at the very start, before), and what replaced something takes the style of what
    it replaced - so retyping a bold word leaves it bold.
    """
    new_text = new_text.replace("\u2028", "\n").replace("\u2029", "\n").strip()
    old_text = block.text
    old_styles = [run.style for run in block.runs for _ in run.text]
    if not old_styles:
        return merge([Run(new_text, block.main)])
    new_styles: list[int] = []
    matcher = difflib.SequenceMatcher(None, old_text, new_text, autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            new_styles.extend(old_styles[i1:i2])
        elif op == "replace":
            new_styles.extend([old_styles[i1]] * (j2 - j1))
        elif op == "insert":
            source = old_styles[i1 - 1] if i1 > 0 else old_styles[min(i1, len(old_styles) - 1)]
            new_styles.extend([source] * (j2 - j1))
    return merge([Run(ch, style) for ch, style in zip(new_text, new_styles)])
