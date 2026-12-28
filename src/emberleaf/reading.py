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
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from statistics import median

#: Words a line needs to count as running text when finding columns. Shorter lines
#: of two or three longer words in narrow columns also qualify (see ``_Line.prose``).
PROSE_WORDS = 4
#: Minimum non-space character counts for 2-word and 3-word lines in narrow columns.
PROSE_CHARS_TWO = 13
PROSE_CHARS_THREE = 9
#: Narrowest gutter, as a share of the typical word-box height (~1.38x font size).
#: Supports tight 5-10 pt academic, newspaper, and multi-column gutters while staying
#: well wider than ordinary inter-word spaces.
MIN_GUTTER = 0.35
#: Lines sharing this much of their height are on the same row.
ROW_SHARE = 0.5
#: Empty space, in line heights, that ends a band even with a gutter on both sides: a
#: running header is not the top of a column.
BAND_BREAK = 2.5
#: A heading or an equation this close (in line heights) above or below a set of
#: columns is filed into the column it sits over.
NEAR = 1.8
#: In a band with no gutter yet, a row that starts this far in from the band's left
#: edge (as a share of its width) might be the first row of a set of columns. One
#: that only stops short is a paragraph's last line.
EDGE_SLACK = 0.25
#: Columns are at least this share of their band's width - supporting two-, three-,
#: and four-column layouts while keeping narrow table cells out. A narrower strip
#: still counts beside a column of running text, down to SIDE_SHARE: a sidebar of
#: editors and dates next to an abstract, say.
COLUMN_SHARE = 0.18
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
#: TEXT_FILL of the column, or ragged-right continuation lines reaching RAGGED_FILL.
TEXT_LINES = 3
TEXT_FULL = 0.6
TEXT_FILL = 0.7
RAGGED_FILL = 0.52
RAGGED_FULL = 0.65
#: A line set this far in from both sides of its text, as a share of the width, is
#: centred - a title, an author list, a displayed equation - rather than running text.
CENTRED = 0.05
#: Slight overhang allowed across a gutter midpoint for a long URL or equation that
#: clearly belongs to one column rather than spanning across columns.
OVERHANG_COL_SHARE = 0.15
OVERHANG_LINE_SHARE = 0.85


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
    def chars(self) -> int:
        return sum(len(str(w[4])) for w in self.words)

    @property
    def prose(self) -> bool:
        count = len(self.words)
        if count >= PROSE_WORDS:
            return True
        if count == 3:
            return self.chars >= PROSE_CHARS_THREE
        if count == 2:
            return self.chars >= PROSE_CHARS_TWO
        return False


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
        Overhanging an outer edge or poking slightly past a gutter midpoint (such as a
        long URL in one column) stays in the column that holds the body of the line.
        """
        if line.x1 <= self.edges[0]:
            return 0
        if line.x0 >= self.edges[-1]:
            return len(self.edges)
        inner = self.edges[1:-1]
        crossed = [idx for idx, cut in enumerate(inner) if line.x0 < cut < line.x1]
        if not crossed:
            return 1 + sum(1 for cut in inner if line.x0 >= cut)
        if len(crossed) == 1 and line.width > 0:
            idx = crossed[0]
            cut = inner[idx]
            left_col_w = max(cut - self.edges[idx], 1.0)
            right_col_w = max(self.edges[idx + 2] - cut, 1.0)
            in_left = cut - line.x0
            in_right = line.x1 - cut
            if (
                in_left >= OVERHANG_LINE_SHARE * line.width
                and in_right <= OVERHANG_COL_SHARE * right_col_w
            ):
                return idx + 1
            if (
                in_right >= OVERHANG_LINE_SHARE * line.width
                and in_left <= OVERHANG_COL_SHARE * left_col_w
            ):
                return idx + 2
        return None

    @property
    def columns(self) -> int:
        return len(self.edges) - 1


@dataclass(frozen=True)
class ColumnBox:
    """One detected column within a horizontal band on a page.

    ``x0, y0, x1, y1`` bound the column's actual text margins (ink bounds).
    ``zone_x0, zone_x1`` reach to the gutter midpoints on either side (or the band's
    outer text edges for outer columns). ``band_top, band_bottom`` bound the vertical
    span of the whole band. ``band_index`` identifies the band, ``column_index`` is
    the 0-based left-to-right column position within that band, and ``column_count``
    is the total number of side-by-side columns (including sidebars) in that band.
    """

    x0: float
    y0: float
    x1: float
    y1: float
    zone_x0: float
    zone_x1: float
    band_top: float
    band_bottom: float
    band_index: int
    column_index: int
    column_count: int


@dataclass(frozen=True)
class Reading:
    """A page's words in reading order, and where its columns are.

    ``columns`` are ``(x0, y0, x1, y1)`` boxes, one per column of running text (or
    sidebar), reaching to the middle of the gutters either side. ``column_boxes``
    carries the full per-band geometry (both ink margins and gutter zones) used to
    constrain and wrap annotations inside the appropriate column. The first
    ``upright`` words run left to right; any after them run sideways.
    """

    words: list[tuple]
    columns: list[tuple[float, float, float, float]]
    upright: int
    column_boxes: tuple[ColumnBox, ...] = ()


def _make_line(members: list[tuple]) -> _Line:
    return _Line(
        min(w[0] for w in members),
        min(w[1] for w in members),
        max(w[2] for w in members),
        max(w[3] for w in members),
        members,
    )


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
        lines.append(_make_line(members))
    if not lines:
        return Reading([], [], 0, ())
    turned = [line for line in lines if (line.words[0][5], line.words[0][6]) in sideways]
    level = [line for line in lines if (line.words[0][5], line.words[0][6]) not in sideways]
    height = median(line.height for line in level or lines) or 1.0
    upright: list[_Line] = []
    for line in level:
        tall = line.height > max(SIDEWAYS * height, line.width)
        (turned if tall else upright).append(line)
    upright = _split_merged_lines(upright, height)
    columns: list[tuple[float, float, float, float]] = []
    column_boxes: list[ColumnBox] = []
    band_seq = [0]
    ordered = _arrange(upright, height, columns, column_boxes, band_seq)
    count = sum(len(line.words) for line in ordered)
    ordered += _rows(turned)
    return Reading(
        [word for line in ordered for word in line.words],
        columns,
        count,
        tuple(column_boxes),
    )


def _word_gutters(words: list[tuple], height: float) -> list[tuple[float, float]]:
    """Vertical strips no individual word box crosses, at least ``MIN_GUTTER`` wide."""
    gutters: list[tuple[float, float]] = []
    reach = None
    for word in sorted(words, key=lambda w: w[0]):
        if reach is not None and word[0] - reach >= MIN_GUTTER * height:
            gutters.append((reach, word[0]))
        reach = word[2] if reach is None else max(reach, word[2])
    return gutters


def _split_line_at_cuts(line: _Line, cuts: Sequence[float]) -> list[_Line]:
    """Split ``line`` wherever consecutive words jump across one of ``cuts``."""
    if not cuts or len(line.words) < 2:
        return [line]
    ordered_words = sorted(line.words, key=lambda w: (w[0], w[7]))
    buckets: dict[int, list[tuple]] = defaultdict(list)
    for word in ordered_words:
        mid = (word[0] + word[2]) / 2.0
        col_idx = sum(1 for cut in cuts if mid >= cut)
        buckets[col_idx].append(word)
    if len(buckets) <= 1:
        return [line]
    out: list[_Line] = []
    for col_idx in sorted(buckets):
        members = buckets[col_idx]
        members.sort(key=lambda w: (w[0], w[7]))
        out.append(_make_line(members))
    return out


def _split_merged_lines(lines: list[_Line], height: float) -> list[_Line]:
    """Break lines where PyMuPDF merged side-by-side columns across a tight gutter.

    A single line with wide word spaces (such as an author row or loose justification)
    is never split: a split only happens across a persistent vertical word-free gutter
    spanning at least :data:`TEXT_LINES` consecutive rows whose separated halves form
    genuine non-table columns.
    """
    if len(lines) < TEXT_LINES:
        return lines
    rows = _slices(lines)
    if len(rows) < TEXT_LINES:
        return lines

    # Group consecutive rows that have no vertical band break and contain at least one
    # internal word gap wide enough to be a tight column gutter.
    min_gap = MIN_GUTTER * height

    def row_has_internal_gap(row: list[_Line]) -> bool:
        for line in row:
            ws = sorted(line.words, key=lambda w: w[0])
            if any(ws[k + 1][0] - ws[k][2] >= min_gap for k in range(len(ws) - 1)):
                return True
        return False

    result: list[_Line] = []
    idx = 0
    n_rows = len(rows)
    while idx < n_rows:
        if not row_has_internal_gap(rows[idx]):
            result.extend(rows[idx])
            idx += 1
            continue
        # Grow a maximal run of vertically close rows sharing at least one word gutter.
        run_end = idx
        best_end = -1
        best_gutters: list[tuple[float, float]] = []
        run_words: list[tuple] = []
        prev_bottom = max(l.y1 for l in rows[idx])
        while run_end < n_rows:
            row_top = min(l.y0 for l in rows[run_end])
            if run_end > idx and row_top - prev_bottom > BAND_BREAK * height:
                break
            new_words = [w for l in rows[run_end] for w in l.words]
            candidate_words = run_words + new_words
            wg = _word_gutters(candidate_words, height)
            if not wg:
                break
            run_words = candidate_words
            prev_bottom = max(prev_bottom, max(l.y1 for l in rows[run_end]))
            if run_end - idx + 1 >= TEXT_LINES:
                best_end = run_end
                best_gutters = wg
            run_end += 1

        if best_end < 0:
            result.extend(rows[idx])
            idx += 1
            continue

        span_lines = [l for r in rows[idx : best_end + 1] for l in r]
        # Only split across word gutters that actually divide merged lines into real
        # columns (not tables or random aligned spaces).
        all_cuts = [(g0 + g1) / 2.0 for g0, g1 in best_gutters]
        needs_split = any(
            any(l.x0 < cut < l.x1 for cut in all_cuts) for l in span_lines
        )
        if needs_split:
            trial_lines = [
                sub for l in span_lines for sub in _split_line_at_cuts(l, all_cuts)
            ]
            prose_trial = [l for l in trial_lines if l.prose]
            if len(prose_trial) >= TEXT_LINES and len(_columns(prose_trial, height)) >= 2:
                col_groups = _columns(prose_trial, height)
                valid_cuts = [
                    (max(l.x1 for l in left) + min(l.x0 for l in right)) / 2.0
                    for left, right in zip(col_groups, col_groups[1:])
                ]
                for l in span_lines:
                    result.extend(_split_line_at_cuts(l, valid_cuts))
                idx = best_end + 1
                continue

        for r in rows[idx : best_end + 1]:
            result.extend(r)
        idx = best_end + 1

    return result


def _arrange(
    lines: list[_Line],
    height: float,
    columns: list,
    column_boxes: list[ColumnBox] | None = None,
    band_seq: list[int] | None = None,
) -> list[_Line]:
    if column_boxes is None:
        column_boxes = []
    if band_seq is None:
        band_seq = [0]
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
        ordered.extend(_read(item, len(lines), height, columns, column_boxes, band_seq))
    ordered.extend(_rows(run))
    return ordered


def _read(
    region: _Region,
    total: int,
    height: float,
    columns: list,
    column_boxes: list[ColumnBox],
    band_seq: list[int],
) -> list[_Line]:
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

    active = [idx for idx, slot in enumerate(slots) if slot]
    col_count = len(active)
    band_id = band_seq[0]
    band_seq[0] += 1

    # Compute zone boundaries (reaching to the gutter midpoints between active slots).
    zone_cuts: list[float] = []
    if active:
        first_slot = slots[active[0]]
        first_left = min(l.x0 for l in first_slot)
        zone_cuts.append(min(first_left, region.edges[0]) if active[0] == 0 else region.edges[0])
        for left_idx, right_idx in zip(active, active[1:]):
            if 0 < left_idx < right_idx <= region.columns and right_idx == left_idx + 1:
                zone_cuts.append(region.edges[left_idx])
            else:
                left_reach = max(l.x1 for l in slots[left_idx])
                right_start = min(l.x0 for l in slots[right_idx])
                zone_cuts.append((left_reach + right_start) / 2.0)
        last_slot = slots[active[-1]]
        last_right = max(l.x1 for l in last_slot)
        zone_cuts.append(
            max(last_right, region.edges[-1])
            if active[-1] == len(slots) - 1
            else region.edges[-1]
        )

    ordered: list[_Line] = []
    pos_map = {idx: pos for pos, idx in enumerate(active)}
    for index, slot in enumerate(slots):
        if not slot:
            continue
        pos = pos_map[index]
        z_left, z_right = zone_cuts[pos], zone_cuts[pos + 1]
        within = [
            l
            for l in slot
            if (pos == 0 or l.x0 >= z_left) and (pos + 1 == col_count or l.x1 <= z_right)
        ]
        x_lines = within if len(within) >= 2 else slot
        ix0 = min(l.x0 for l in x_lines)
        iy0 = min(l.y0 for l in slot)
        ix1 = max(l.x1 for l in x_lines)
        iy1 = max(l.y1 for l in slot)
        if pos > 0 and ix1 > z_left:
            ix0 = max(ix0, z_left)
        if pos + 1 < col_count and ix0 < z_right:
            ix1 = min(ix1, z_right)

        is_main_col = 0 < index <= region.columns
        if is_main_col and region.columns > 1 and len(slot) < total:
            # A column can hold sub-columns of its own.
            sub_cols: list[tuple[float, float, float, float]] = []
            sub_boxes: list[ColumnBox] = []
            sub_ordered = _arrange(slot, height, sub_cols, sub_boxes, band_seq)
            if any(b.column_count >= 2 for b in sub_boxes):
                columns.extend(sub_cols)
                column_boxes.extend(sub_boxes)
                ordered.extend(sub_ordered)
                continue
            ordered.extend(sub_ordered)
        else:
            ordered.extend(_rows(slot))

        columns.append((z_left, top, z_right, bottom))
        column_boxes.append(
            ColumnBox(
                x0=ix0,
                y0=iy0,
                x1=ix1,
                y1=iy1,
                zone_x0=z_left,
                zone_x1=z_right,
                band_top=top,
                band_bottom=bottom,
                band_index=band_id,
                column_index=pos,
                column_count=col_count,
            )
        )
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


def _trim_outer_outliers(col: list[_Line], height: float) -> list[_Line]:
    """Drop a 1-2 line narrow margin outlier separated by a gutter from a prose column,
    so ``region.edges`` hugs the column and ``_sidebar`` can inspect the whole strip."""
    gutters = _gutters(col, height)
    if not gutters:
        return col
    parts: list[list[_Line]] = [[] for _ in range(len(gutters) + 1)]
    for line in col:
        idx = sum(1 for _left, right in gutters if line.x0 >= right)
        parts[idx].append(line)
    while len(parts) > 1 and len(parts[0]) < TEXT_LINES and _is_text(
        [l for p in parts[1:] for l in p]
    ):
        parts.pop(0)
    while len(parts) > 1 and len(parts[-1]) < TEXT_LINES and _is_text(
        [l for p in parts[:-1] for l in p]
    ):
        parts.pop()
    return [l for p in parts for l in p]


def _regions(lines: list[_Line], height: float) -> list[_Region]:
    """Where the running text is set in columns, cut short by any line crossing them."""
    regions: list[_Region] = []
    for band in _bands([line for line in lines if line.prose], height):
        columns = _columns(band, height)
        if len(columns) < 2:
            trimmed = _trim_outer_outliers(band, height)
            if not _is_text(trimmed):
                continue
            columns = [trimmed]
        else:
            columns[0] = _trim_outer_outliers(columns[0], height) or columns[0]
            columns[-1] = _trim_outer_outliers(columns[-1], height) or columns[-1]
        edges = [min(line.x0 for line in columns[0])]
        for left, right in zip(columns, columns[1:]):
            edges.append((max(line.x1 for line in left) + min(line.x0 for line in right)) / 2)
        edges.append(max(line.x1 for line in columns[-1]))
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
    # Rejoin adjacent multi-column regions sharing the same gutters when only a
    # slightly overhanging column line (not a full-width cutter) sat between them.
    merged: list[_Region] = []
    for region in sorted(regions, key=lambda r: r.top):
        if (
            merged
            and merged[-1].columns == region.columns >= 2
            and 0.0 <= region.top - merged[-1].bottom <= BAND_BREAK * height
            and all(
                abs(a - b) <= 1.5 * height
                for a, b in zip(merged[-1].edges[1:-1], region.edges[1:-1])
            )
        ):
            prev = merged[-1]
            combined_edges = [
                min(prev.edges[0], region.edges[0]),
                *((a + b) / 2.0 for a, b in zip(prev.edges[1:-1], region.edges[1:-1])),
                max(prev.edges[-1], region.edges[-1]),
            ]
            candidate = _Region(prev.top, region.bottom, combined_edges)
            has_cutter = any(
                prev.bottom <= line.middle <= region.top and candidate.slot(line) is None
                for line in lines
            )
            if not has_cutter:
                merged[-1] = candidate
                continue
        merged.append(region)
    return merged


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
    """Whether most lines fill the width (justified or ragged-right), leaving out
    centred ones: a title over an abstract does not make it any less a paragraph."""
    left = min(line.x0 for line in lines)
    right = max(line.x1 for line in lines)
    span = right - left
    if span <= 0:
        return False
    inset = CENTRED * span
    body = [line for line in lines if line.x0 - left <= inset or right - line.x1 <= inset]
    if len(body) < TEXT_LINES:
        return False
    full = sum(1 for line in body if line.width >= TEXT_FILL * span)
    if full >= TEXT_FULL * len(body):
        return True
    ordered = sorted(body, key=lambda line: line.y0)
    para_starts = set(_starts(ordered))
    indent = max(inset, 0.18 * span)
    wrapped = [
        ordered[i]
        for i in range(len(ordered) - 1)
        if ordered[i + 1] not in para_starts
        and ordered[i + 1].x0 - left <= indent
        and ordered[i].x0 - left <= indent
    ]
    if len(wrapped) >= 2:
        ragged_full = sum(1 for line in wrapped if line.width >= RAGGED_FILL * span)
        if ragged_full >= RAGGED_FULL * len(wrapped):
            return True
    return False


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
