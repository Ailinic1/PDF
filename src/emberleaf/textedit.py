"""Editing the text that is already in the PDF, rather than annotating over it.

A PDF does not store paragraphs; it stores instructions to draw glyphs at positions.
Changing a word therefore means taking the paragraph apart, re-typesetting it and putting
it back on the page in the same place, in the same face, at the same size and on the same
baselines. That is what this module works out; :mod:`emberleaf.document` performs it.

The unit of editing is one text block - what a reader would call a paragraph. Lines above
the first change are left strictly alone, glyph for glyph: only the part of the paragraph
that actually moved is redrawn.
"""

from __future__ import annotations

import logging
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

#: A justified paragraph's lines end within this share of its width of each other,
#: and fill at least this much of it. Ragged-right text varies by a whole word.
JUSTIFY_SPREAD = 0.04
JUSTIFY_SHARE = 0.9
#: Two baselines closer together than this are treated as one line's worth of noise.
MIN_PITCH = 1.0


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
class TextLine:
    """One laid-out line of page text."""

    rect: "pymupdf.Rect"
    text: str
    x: float  # where the line's glyphs start
    baseline: float

    @property
    def width(self) -> float:
        return self.rect.width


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
    fontsize: float
    fontname: str  # the span's own font name, subset prefix and all
    flags: int
    color: tuple[float, float, float]
    justified: bool
    pitch: float

    @property
    def key(self) -> tuple[int, int, int, int]:
        return (self.pno, int(self.rect.x0), int(self.rect.y0), int(self.rect.y1))

    @property
    def text(self) -> str:
        """The paragraph as text: line breaks are layout, not content."""
        return " ".join(line.text.strip() for line in self.lines if line.text.strip())

    @property
    def base14(self) -> str:
        return base14_for(self.flags)

    @property
    def right(self) -> float:
        return self.rect.x1

    def contains(self, point: "pymupdf.Point") -> bool:
        return bool(self.rect.contains(point))


def blocks_from_dict(pno: int, raw: dict) -> list[TextBlock]:
    """Turn ``page.get_text("dict")`` into the blocks Emberleaf will edit.

    Anything that is not ordinary horizontal text - images, rotated lines, empty
    blocks - is left out, so the text tool simply does not offer to edit it.
    """
    blocks: list[TextBlock] = []
    for raw_block in raw.get("blocks", []):
        if raw_block.get("type") != 0:
            continue
        lines: list[TextLine] = []
        weights: dict[tuple[float, str, int, int], int] = {}
        horizontal = True
        for raw_line in raw_block.get("lines", []):
            direction = tuple(raw_line.get("dir", (1.0, 0.0)))
            if abs(direction[0] - 1.0) > 1e-3 or abs(direction[1]) > 1e-3:
                horizontal = False
                break
            spans = raw_line.get("spans", [])
            text = "".join(span.get("text", "") for span in spans)
            if not text.strip():
                continue
            first = spans[0]
            for span in spans:
                style = (
                    round(float(span.get("size", 10.0)), 2),
                    span.get("font", ""),
                    int(span.get("flags", 0)),
                    int(span.get("color", 0)),
                )
                weights[style] = weights.get(style, 0) + len(span.get("text", ""))
            lines.append(
                TextLine(
                    rect=pymupdf.Rect(raw_line["bbox"]),
                    text=text,
                    x=float(first.get("origin", (raw_line["bbox"][0], 0))[0]),
                    baseline=float(first.get("origin", (0, raw_line["bbox"][3]))[1]),
                )
            )
        if not horizontal or not lines or not weights:
            continue

        size, fontname, flags, color = max(weights.items(), key=lambda item: item[1])[0]
        rect = pymupdf.Rect(raw_block["bbox"])
        blocks.append(
            TextBlock(
                pno=pno,
                number=int(raw_block.get("number", len(blocks))),
                rect=rect,
                lines=tuple(lines),
                fontsize=size,
                fontname=fontname,
                flags=flags,
                color=rgb_from_int(color),
                justified=_is_justified(lines, rect),
                pitch=_pitch(lines, size),
            )
        )
    # Reading order, not content-stream order: a rewritten paragraph is appended to
    # the stream, and would otherwise jump to the end of the list after every edit.
    blocks.sort(key=lambda block: (round(block.rect.y0, 1), round(block.rect.x0, 1)))
    return blocks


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


def _is_justified(lines: list[TextLine], rect: "pymupdf.Rect") -> bool:
    """Whether the paragraph's lines all stop at the same right-hand edge.

    Evenness is the test, not fullness: a justified paragraph's lines end within a
    point or two of each other, while ragged-right lines end wherever the last word
    that fitted happened to end - a whole word apart. The last line is excluded, since
    it is short in both cases.
    """
    if len(lines) < 3:
        return False  # two lines are not enough evidence to stretch anything
    body = lines[:-1]
    width = max(rect.width, 1.0)
    ends = [line.rect.x1 for line in body]
    if (max(ends) - min(ends)) > JUSTIFY_SPREAD * width:
        return False
    return all((line.rect.x1 - line.x) >= JUSTIFY_SHARE * (rect.x1 - line.x) for line in body)


class EditFont:
    """The face a replacement is written with, and the means to measure it.

    Emberleaf prefers the document's own font program, so replaced text matches its
    neighbours exactly. That is only possible when the program can be extracted *and*
    it has a glyph for everything being written - subset fonts routinely do not, and a
    missing glyph would come out as a blank box. Otherwise the nearest Base-14 face
    stands in, chosen from the span's serif/monospace/bold/italic flags.
    """

    def __init__(self, short: str, buffer: bytes | None = None, label: str = ""):
        self.short = short
        self.buffer = buffer
        self.label = label or short
        self.font = (
            pymupdf.Font(fontbuffer=buffer) if buffer else pymupdf.Font(fontname=short)
        )

    @property
    def embedded(self) -> bool:
        return self.buffer is not None

    def text_length(self, text: str, fontsize: float) -> float:
        return float(self.font.text_length(text, fontsize))

    def covers(self, text: str) -> bool:
        return all(self.font.has_glyph(ord(ch)) for ch in set(text) if ch not in " \t\n")

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        kind = "embedded" if self.embedded else "base-14"
        return f"EditFont({self.label}, {kind})"


def choose_font(block: TextBlock, program: bytes | None, text: str) -> EditFont:
    """Pick the face to re-typeset ``block`` with, preferring its own."""
    if program:
        try:
            candidate = EditFont(block.base14, program, label=block.fontname)
            if candidate.covers(text):
                return candidate
            log.debug("%s lacks glyphs for the new text; using a Base-14 face", block.fontname)
        except Exception as exc:  # pragma: no cover - damaged font programs
            log.warning("could not use the embedded font %s: %s", block.fontname, exc)
    return EditFont(block.base14)


@dataclass(frozen=True)
class EditResult:
    """What a rewritten paragraph cost: the page content before and after, and how
    many lines it gained. A paragraph that grew runs on past where it used to end,
    which the window mentions, since whatever sits below it will not have moved."""

    before: bytes
    after: bytes
    lines_added: int


@dataclass(frozen=True)
class PlacedLine:
    """One line of replacement text, ready to be drawn."""

    text: str
    x: float
    baseline: float
    #: Width to stretch the line to, when the paragraph is justified.
    stretch_to: float | None = None


def wrap(text: str, font: EditFont, fontsize: float, widths: list[float]) -> list[str]:
    """Greedily wrap ``text`` so line *i* fits in ``widths[i]``.

    The last entry of ``widths`` is reused for any lines beyond the paragraph's
    original length, which is what happens when the edit makes it longer.
    """
    words = [word for word in text.replace("\n", " ").split(" ") if word]
    if not words:
        return [""]
    lines: list[str] = []
    current = ""
    for word in words:
        limit = widths[min(len(lines), len(widths) - 1)]
        candidate = f"{current} {word}" if current else word
        if not current or font.text_length(candidate, fontsize) <= limit:
            current = candidate
            continue
        lines.append(current)
        current = word
    lines.append(current)
    return lines


def plan(block: TextBlock, new_text: str, font: EditFont) -> list[PlacedLine]:
    """Lay ``new_text`` out on the block's own grid: its x positions and baselines."""
    size = block.fontsize
    starts = [line.x for line in block.lines]
    widths = [block.right - x for x in starts]
    wrapped = wrap(new_text, font, size, widths)

    # Lines beyond the original paragraph continue below it on the same pitch,
    # indented like the body of the paragraph rather than like its first line.
    body_x = starts[1] if len(starts) > 1 else starts[0]
    last_baseline = block.lines[-1].baseline

    placed: list[PlacedLine] = []
    for index, text in enumerate(wrapped):
        if index < len(block.lines):
            x = block.lines[index].x
            baseline = block.lines[index].baseline
        else:
            x = body_x
            baseline = last_baseline + block.pitch * (index - len(block.lines) + 1)
        stretch = None
        if block.justified and index < len(wrapped) - 1:
            stretch = block.right - x
        placed.append(PlacedLine(text=text, x=x, baseline=baseline, stretch_to=stretch))
    return placed


def first_change(block: TextBlock, placed: list[PlacedLine]) -> int:
    """Index of the first line that differs; everything before it is left untouched.

    Callers redact ``block.lines[index:]`` and draw ``placed[index:]``, which also
    disposes of any surplus lines when the edit made the paragraph shorter.
    """
    for index, line in enumerate(placed):
        if index >= len(block.lines):
            return index
        if line.text.strip() != block.lines[index].text.strip():
            return index
    return len(placed)


def word_positions(
    line: PlacedLine, font: EditFont, fontsize: float
) -> list[tuple[float, str]]:
    """Where each word of a line goes, stretching the gaps if it is justified."""
    words = [word for word in line.text.split(" ") if word]
    if not words:
        return []
    if line.stretch_to is None or len(words) == 1:
        return [(line.x, line.text)]
    ink = sum(font.text_length(word, fontsize) for word in words)
    gap = max((line.stretch_to - ink) / (len(words) - 1), 0.0)
    # A gap far wider than a space means the line was never really full; leave it be.
    if gap > font.text_length(" ", fontsize) * 4:
        return [(line.x, line.text)]
    positions: list[tuple[float, str]] = []
    x = line.x
    for word in words:
        positions.append((x, word))
        x += font.text_length(word, fontsize) + gap
    return positions
