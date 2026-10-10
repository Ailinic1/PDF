"""Reading order for a page's words, column by column.

A highlight drag takes every word between the two it starts and ends on, so the order
words come in decides what gets highlighted. Sorting them top to bottom, left to right
reads straight across a two-column page: a paragraph in the left column would drag in
whatever sits beside it in the right one.

The page is cut into horizontal bands, the way a reader sees a research article: a
title and abstract across the page, then two columns, then perhaps a full-width figure
caption and two more columns. A band is a run of lines that leaves a vertical gutter
free from top to bottom, and each of its columns is read to the end before the next
one starts.

Only running text - lines of a few words or more - decides where the bands and gutters
are. Author lists, figure labels, headings and equations leave gaps that line up by
chance; they are filed into whichever column they sit in afterwards. A table leaves
gutters between its cells as well, and reading it column by column would make a row
impossible to highlight, so a gutter only counts when the columns either side are wide
and at least one is set as running text, mostly lines that fill it, and as long as
the cells either side do not start row after row level with each other. Everything outside
a set of columns keeps the top-to-bottom, left-to-right order.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from statistics import median

#: Words a line needs to count as running text when finding columns.
PROSE_WORDS = 4
#: Narrowest gutter, as a share of the typical line height. LaTeX's default column gap
#: is 10 pt against a 12 pt line; word gaps never reach this, since PyMuPDF already
#: breaks a line where the text jumps.
MIN_GUTTER = 0.6
#: Lines sharing this much of their height are on the same row.
ROW_SHARE = 0.5
#: Empty space, in line heights, that ends a band even with a gutter on both sides: a
#: running header is not the top of a column.
BAND_BREAK = 2.5
#: A heading or an equation this close (in line heights) above or below a set of
#: columns is filed into the column it sits over.
NEAR = 1.5
#: In a band with no gutter yet, a row that starts this far in from the band's left
#: edge (as a share of its width) might be the first row of a set of columns. One
#: that only stops short is a paragraph's last line.
EDGE_SLACK = 0.25
#: Columns are at least this share of their band's width - a three-column page gives
#: about a third, the cells of most tables much less. A narrower strip still counts
#: beside a column of running text, down to SIDE_SHARE: a sidebar of editors and
#: dates next to an abstract, say.
COLUMN_SHARE = 0.28
SIDE_SHARE = 0.15
#: A strip beside the columns is read on its own - a sidebar - when this share of its
#: lines sit beside the column's, and no more than one of its items starts level with
#: one of the column's paragraphs. Table cells and definition-list terms fail one or
#: the other: they start level with what they describe, or sit in the gaps between.
SIDEBAR_BESIDE = 0.7
#: Space above a line, in line heights, that makes it the start of a paragraph or item.
PARAGRAPH_GAP = 0.5
#: Two sides of a gutter are a table's cells rather than columns when this many of
#: their items start level, and most of the items on either side do: a table's rows
#: line up, while the paragraphs of neighbouring columns only now and then.
TABLE_ROWS = 3
TABLE_SHARE = 0.75
#: Lines this many times taller than the usual, and taller than wide, run sideways
#: even when PyMuPDF does not say so. Sideways text - arXiv's identifier down the
#: margin, say - is read last, so it can neither hold a band together nor end one.
SIDEWAYS = 3.0
#: Running text: at least TEXT_LINES lines, most of them (TEXT_FULL) reaching across
#: TEXT_FILL of the column. Paragraphs' last lines and headings are the exceptions.
TEXT_LINES = 3
TEXT_FULL = 0.6
TEXT_FILL = 0.7
#: A line set this far in from both sides of its text, as a share of the width, is
#: centred - a title, an author list, a displayed equation - rather than running text.
CENTRED = 0.05


@dataclass(eq=False)
class _Line:
    """One PyMuPDF text line: its box and its words in order."""

    x0: float
    y0: float
    x1: float
    y1: float
    words: list[tuple]

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def middle(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def prose(self) -> bool:
        return len(self.words) >= PROSE_WORDS


@dataclass(eq=False)
class _Region:
    """Part of a page set as columns of running text.

    ``edges`` runs from the left edge of the first column, through the middle of each
    gutter, to the right edge of the last. Lines wholly outside the outer edges - a
    sidebar, margin line numbers - are kept apart from the columns, in a strip of
    their own either side.
    """

    top: float
    bottom: float
    edges: list[float]
    lines: list[_Line] = field(default_factory=list)

    def slot(self, line: _Line) -> int | None:
        """0 for the left strip, 1.. for the columns, then the right strip.

        ``None`` when the line crosses a gutter: a full-width line ends the columns.
        Overhanging an outer edge is fine; an equation or a URL often does.
        """
        if line.x1 <= self.edges[0]:
            return 0
        if line.x0 >= self.edges[-1]:
            return len(self.edges)
        inner = self.edges[1:-1]
        if any(line.x0 < cut < line.x1 for cut in inner):
            return None
        return 1 + sum(1 for cut in inner if line.x0 >= cut)

    @property
    def columns(self) -> int:
        return len(self.edges) - 1


@dataclass(frozen=True)
class Reading:
    """A page's words in reading order, and where its columns are.

    ``columns`` are ``(x0, y0, x1, y1)`` boxes, one per column of running text,
    reaching to the middle of the gutters either side. The first ``upright`` words
    run left to right; any after them run sideways.
    """

    words: list[tuple]
    columns: list[tuple[float, float, float, float]]
    upright: int


def read(words: list[tuple], sideways: Collection[tuple[int, int]] = ()) -> Reading:
    """Order ``words`` (PyMuPDF ``get_text("words")`` tuples) and find the columns.

    ``sideways`` holds the ``(block, line)`` numbers of lines not written left to
    right, which PyMuPDF knows and the word boxes alone do not show.
    """
    grouped: dict[tuple[int, int], list[tuple]] = defaultdict(list)
    for word in words:
        grouped[(word[5], word[6])].append(word)
    lines = []
    for members in grouped.values():
        members.sort(key=lambda w: w[7])
        lines.append(
            _Line(
                min(w[0] for w in members),
                min(w[1] for w in members),
                max(w[2] for w in members),
                max(w[3] for w in members),
                members,
            )
        )
    if not lines:
        return Reading([], [], 0)
    turned = [line for line in lines if (line.words[0][5], line.words[0][6]) in sideways]
    level = [line for line in lines if (line.words[0][5], line.words[0][6]) not in sideways]
    height = median(line.height for line in level or lines) or 1.0
    upright: list[_Line] = []
    for line in level:
        tall = line.height > max(SIDEWAYS * height, line.width)
        (turned if tall else upright).append(line)
    columns: list[tuple[float, float, float, float]] = []
    ordered = _arrange(upright, height, columns)
    count = sum(len(line.words) for line in ordered)
    ordered += _rows(turned)
    return Reading([word for line in ordered for word in line.words], columns, count)


def _arrange(lines: list[_Line], height: float, columns: list) -> list[_Line]:
    regions = _regions(lines, height)
    loose: list[_Line] = []
    near: list[tuple[_Line, _Region]] = []
    for line in lines:
        home, inside = _home(line, regions, height)
        if home is None:
            loose.append(line)
        elif inside:
            home.lines.append(line)
        else:
            near.append((line, home))
    # A heading just over a column only joins it when nothing level with it stays
    # outside: a table's header row is not split between two places.
    while True:
        level = [(line, home) for line, home in near if any(_level(line, o) for o in loose)]
        if not level:
            break
        loose.extend(line for line, _home_region in level)
        near = [pair for pair in near if pair not in level]
    for line, home in near:
        home.lines.append(line)
    items: list[tuple[float, int, _Region | _Line]] = [
        (min(line.y0 for line in region.lines), 0, region)
        for region in regions
        if region.lines
    ]
    items += [(line.y0, 1, line) for line in loose]
    items.sort(key=lambda item: (item[0], item[1]))
    ordered: list[_Line] = []
    run: list[_Line] = []
    for _top, _kind, item in items:
        if isinstance(item, _Line):
            run.append(item)
            continue
        ordered.extend(_rows(run))
        run = []
        ordered.extend(_read(item, len(lines), height, columns))
    ordered.extend(_rows(run))
    return ordered


def _read(region: _Region, total: int, height: float, columns: list) -> list[_Line]:
    """A region's lines: its strips and columns, left to right, each read through."""
    slots: list[list[_Line]] = [[] for _ in range(region.columns + 2)]
    for line in region.lines:
        index = region.slot(line)
        slots[index if index is not None else 1].append(line)
    for strip, edge, column in ((0, region.edges[0], 1), (-1, region.edges[-1], -2)):
        if slots[strip] and not _sidebar(slots[strip], slots[column], edge, region.lines):
            slots[column] = slots[column] + slots[strip]
            slots[strip] = []
    top = min(line.y0 for line in region.lines)
    bottom = max(line.y1 for line in region.lines)
    for left, right in zip(region.edges, region.edges[1:]):
        columns.append((left, top, right, bottom))
    ordered: list[_Line] = []
    for index, slot in enumerate(slots):
        column = 0 < index <= region.columns
        if column and region.columns > 1 and len(slot) < total:
            # A column can hold columns of its own.
            ordered.extend(_arrange(slot, height, columns))
        else:
            ordered.extend(_rows(slot))
    return ordered


def _sidebar(strip: list[_Line], column: list[_Line], edge: float, lines: list[_Line]) -> bool:
    """Whether a strip beside a column reads on its own rather than with it."""
    if len(strip) < TEXT_LINES or any(line.x0 < edge < line.x1 for line in lines):
        return False
    beside = sum(1 for line in strip if any(_level(line, other) for other in column))
    if beside < SIDEBAR_BESIDE * len(strip):
        return False
    starts = _starts(column)
    level = sum(1 for line in _starts(strip) if any(_level(line, o) for o in starts))
    return level <= 1


def _level(a: _Line, b: _Line) -> bool:
    return min(a.y1, b.y1) - max(a.y0, b.y0) > ROW_SHARE * min(a.height, b.height)


def _starts(lines: list[_Line]) -> list[_Line]:
    """Lines with space above them: the first lines of paragraphs, items or cells.

    The space is measured against these lines' own height; a page's typical line can
    be a figure's tiny labels.
    """
    if not lines:
        return []
    height = median(line.height for line in lines)
    starts: list[_Line] = []
    bottom = None
    for line in sorted(lines, key=lambda line: line.y0):
        if bottom is None or line.y0 - bottom > PARAGRAPH_GAP * height:
            starts.append(line)
        bottom = line.y1 if bottom is None else max(bottom, line.y1)
    return starts


def _regions(lines: list[_Line], height: float) -> list[_Region]:
    """Where the running text is set in columns, cut short by any line crossing them."""
    regions: list[_Region] = []
    for band in _bands([line for line in lines if line.prose], height):
        columns = _columns(band, height)
        if len(columns) < 2 and not _is_text(band):
            continue
        edges = [min(line.x0 for line in band)]
        for left, right in zip(columns, columns[1:]):
            edges.append((max(line.x1 for line in left) + min(line.x0 for line in right)) / 2)
        edges.append(max(line.x1 for line in band))
        top = min(line.y0 for line in band)
        bottom = max(line.y1 for line in band)
        region = _Region(top, bottom, edges)
        cutters = sorted(
            (
                line
                for line in lines
                if top < line.middle < bottom and region.slot(line) is None
            ),
            key=lambda line: line.y0,
        )
        for cutter in cutters:
            if cutter.y0 > region.top:
                regions.append(_Region(region.top, cutter.y0, edges))
            region = _Region(max(region.top, cutter.y1), bottom, edges)
        if region.top < region.bottom:
            regions.append(region)
    return regions


def _home(line: _Line, regions: list[_Region], height: float) -> tuple[_Region | None, bool]:
    """The region a line belongs to, and whether it sits inside it.

    Failing that, the region with a column the line sits just above or below.
    """
    best: _Region | None = None
    best_gap = NEAR * height
    for region in regions:
        if region.top <= line.middle <= region.bottom:
            return (region if region.slot(line) is not None else None), True
        gap = max(region.top - line.y1, line.y0 - region.bottom)
        slot = region.slot(line)
        if gap <= best_gap and slot is not None and 0 < slot <= region.columns:
            best, best_gap = region, gap
    return best, False


def _slices(lines: list[_Line]) -> list[list[_Line]]:
    """Lines grouped into rows: lines that sit beside one another share a slice."""
    slices: list[list[_Line]] = []
    bottom = top = 0.0
    for line in sorted(lines, key=lambda line: (line.y0, line.x0)):
        if slices and min(bottom, line.y1) - max(top, line.y0) > ROW_SHARE * line.height:
            slices[-1].append(line)
            top, bottom = min(top, line.y0), max(bottom, line.y1)
        else:
            slices.append([line])
            top, bottom = line.y0, line.y1
    return slices


def _gutters(lines: list[_Line], height: float) -> list[tuple[float, float]]:
    """Vertical strips no line crosses, between the leftmost and rightmost text."""
    gutters: list[tuple[float, float]] = []
    reach = None
    for line in sorted(lines, key=lambda line: line.x0):
        if reach is not None and line.x0 - reach >= MIN_GUTTER * height:
            gutters.append((reach, line.x0))
        reach = line.x1 if reach is None else max(reach, line.x1)
    return gutters


def _bands(lines: list[_Line], height: float) -> list[list[_Line]]:
    """Consecutive rows that share a gutter, or that share none."""
    bands: list[list[_Line]] = []
    band: list[_Line] = []
    split = False
    bottom = 0.0
    for row in _slices(lines):
        top = min(line.y0 for line in row)
        if band and top - bottom <= BAND_BREAK * height:
            joined = _gutters(band + row, height)
            if split:
                keep = bool(joined)
            elif joined:
                # Everything so far sits to one side of a gutter: the first rows of
                # a set of columns whose neighbour starts lower down.
                keep = split = True
            else:
                keep = not _gutters(row, height) and _aligned(band, row)
            if keep:
                band.extend(row)
                bottom = max(bottom, max(line.y1 for line in row))
                continue
        if band:
            bands.append(band)
        band = list(row)
        split = bool(_gutters(band, height))
        bottom = max(line.y1 for line in row)
    if band:
        bands.append(band)
    return bands


def _aligned(band: list[_Line], row: list[_Line]) -> bool:
    """Whether ``row`` starts where the band's lines do."""
    left = min(line.x0 for line in band)
    right = max(line.x1 for line in band)
    return min(line.x0 for line in row) <= left + EDGE_SLACK * (right - left)


def _columns(band: list[_Line], height: float) -> list[list[_Line]]:
    """The band's columns, left to right; a single entry when it has none."""
    gutters = _gutters(band, height)
    if not gutters:
        return [band]
    parts: list[list[_Line]] = [[] for _ in range(len(gutters) + 1)]
    for line in band:
        index = sum(1 for _left, right in gutters if line.x0 >= right)
        parts[index].append(line)
    width = max(line.x1 for line in band) - min(line.x0 for line in band)
    columns = [parts[0]]
    for part in parts[1:]:
        if _is_column_pair(columns[-1], part, width) and not _is_table(columns[-1], part):
            columns.append(part)
        else:
            columns[-1] = columns[-1] + part
    return columns


def _is_column_pair(left: list[_Line], right: list[_Line], width: float) -> bool:
    for main, side in ((left, right), (right, left)):
        if (
            _is_text(main)
            and _extent(main) >= COLUMN_SHARE * width
            and _extent(side) >= SIDE_SHARE * width
        ):
            return True
    return False


def _is_table(left: list[_Line], right: list[_Line]) -> bool:
    ours, theirs = _starts(left), _starts(right)
    level = sum(1 for line in ours if any(_level(line, other) for other in theirs))
    return level >= max(TABLE_ROWS, TABLE_SHARE * max(len(ours), len(theirs)))


def _extent(lines: list[_Line]) -> float:
    return max(line.x1 for line in lines) - min(line.x0 for line in lines)


def _is_text(lines: list[_Line]) -> bool:
    """Whether most lines fill the width, leaving out centred ones: a title over an
    abstract does not make it any less a paragraph."""
    left = min(line.x0 for line in lines)
    right = max(line.x1 for line in lines)
    inset = CENTRED * (right - left)
    body = [line for line in lines if line.x0 - left <= inset or right - line.x1 <= inset]
    if len(body) < TEXT_LINES:
        return False
    full = sum(1 for line in body if line.width >= TEXT_FILL * (right - left))
    return full >= TEXT_FULL * len(body)


def _rows(band: list[_Line]) -> list[_Line]:
    """Top to bottom; within a row, side-by-side cells left to right."""
    ordered: list[_Line] = []
    for row in _slices(band):
        stacks: list[list[_Line]] = []
        for line in sorted(row, key=lambda line: line.x0):
            stack = stacks[-1] if stacks else None
            if stack is not None and line.x0 < max(other.x1 for other in stack):
                stack.append(line)
            else:
                stacks.append([line])
        for stack in stacks:
            ordered.extend(sorted(stack, key=lambda line: line.y0))
    return ordered
