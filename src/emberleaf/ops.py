"""Whole-document operations: pages, merging, splitting, stamping, security, export.

Everything here works on a plain :class:`pymupdf.Document` and knows nothing about Qt,
so the same code serves the window (through :class:`~emberleaf.document.PdfDocument`,
which adds locking and undo), the ``emberleaf`` command line and the tests.

Page numbers are 0-based throughout; only :func:`parse_ranges` speaks the 1-based
language people type ("1-3, 7, 10-").
"""

from __future__ import annotations

import datetime as _dt
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

try:
    import pymupdf
except ImportError:  # pragma: no cover - older PyMuPDF
    import fitz as pymupdf

log = logging.getLogger(__name__)

#: File types the merge and insert commands take as pictures, one page each.
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp", ".pnm", ".jxr"}

#: Named page sizes, in points, portrait.
PAGE_SIZES: dict[str, tuple[float, float]] = {
    "A4": (595.0, 842.0),
    "A5": (420.0, 595.0),
    "A3": (842.0, 1191.0),
    "Letter": (612.0, 792.0),
    "Legal": (612.0, 1008.0),
}

#: Where a line of stamped text (a page number, a header) can sit on the page.
POSITIONS = (
    "top-left",
    "top-center",
    "top-right",
    "bottom-left",
    "bottom-center",
    "bottom-right",
)

#: Permission names as the user sees them, mapped to MuPDF's bits.
PERMISSIONS: dict[str, int] = {
    "print": pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_PRINT_HQ,
    "modify": pymupdf.PDF_PERM_MODIFY,
    "copy": pymupdf.PDF_PERM_COPY | pymupdf.PDF_PERM_ACCESSIBILITY,
    "annotate": pymupdf.PDF_PERM_ANNOTATE,
    "forms": pymupdf.PDF_PERM_FORM,
    "assemble": pymupdf.PDF_PERM_ASSEMBLE,
}

#: Metadata keys an editor offers, in the order it offers them.
METADATA_KEYS = ("title", "author", "subject", "keywords", "creator", "producer")


class OpsError(ValueError):
    """An operation was asked for something it cannot do; the message says what."""


# -- page ranges --------------------------------------------------------------

_RANGE = re.compile(r"^\s*(\d*)\s*-\s*(\d*)\s*$")


def parse_ranges(spec: str, page_count: int) -> list[int]:
    """Turn ``"1-3, 5, 8-"`` into 0-based page numbers, in the order written.

    Understands single pages, closed and open ranges (``"-4"``, ``"10-"``), reversed
    ranges (``"5-3"`` is 5, 4, 3), ``"last"`` (also ``"z"``), ``"all"``, ``"odd"`` and
    ``"even"``. Duplicates are kept, so ``"1,1"`` duplicates a page when used to build
    a new document. Raises :class:`OpsError` on anything out of range or unreadable.
    """
    if page_count <= 0:
        raise OpsError("The document has no pages.")
    text = (spec or "").strip().lower()
    if not text or text == "all":
        return list(range(page_count))
    pages: list[int] = []
    for part in text.split(","):
        part = part.strip().replace("last", str(page_count)).replace("z", str(page_count))
        if not part:
            continue
        if part == "odd":
            pages.extend(range(0, page_count, 2))
            continue
        if part == "even":
            pages.extend(range(1, page_count, 2))
            continue
        match = _RANGE.match(part)
        if match:
            first = int(match.group(1)) if match.group(1) else 1
            last = int(match.group(2)) if match.group(2) else page_count
        elif part.isdigit():
            first = last = int(part)
        else:
            raise OpsError(f"Cannot read the page range {part!r}.")
        for number in (first, last):
            if not 1 <= number <= page_count:
                raise OpsError(f"Page {number} is outside 1-{page_count}.")
        step = 1 if last >= first else -1
        pages.extend(range(first - 1, last - 1 + step, step))
    if not pages:
        raise OpsError("No pages were given.")
    return pages


def format_ranges(pages: Iterable[int]) -> str:
    """The shortest 1-based range string for a set of 0-based pages: ``"1-3, 7"``."""
    ordered = sorted(set(pages))
    if not ordered:
        return ""
    parts: list[str] = []
    start = previous = ordered[0]
    for page in ordered[1:] + [None]:
        if page is not None and page == previous + 1:
            previous = page
            continue
        parts.append(f"{start + 1}" if start == previous else f"{start + 1}-{previous + 1}")
        if page is not None:
            start = previous = page
    return ", ".join(parts)


def _check_pages(doc: "pymupdf.Document", pages: Iterable[int]) -> list[int]:
    found = sorted(set(int(p) for p in pages))
    if not found:
        raise OpsError("No pages were chosen.")
    for page in found:
        if not 0 <= page < doc.page_count:
            raise OpsError(f"Page {page + 1} is outside 1-{doc.page_count}.")
    return found


# -- opening ------------------------------------------------------------------


def open_any(path: str | Path, password: str | None = None) -> "pymupdf.Document":
    """Open a PDF, or a picture as a one-page PDF, unlocking it with ``password``."""
    path = Path(path)
    if not path.is_file():
        raise OpsError(f"No such file: {path}")
    if path.suffix.lower() in IMAGE_SUFFIXES:
        return image_document(path)
    try:
        doc = pymupdf.open(str(path))
    except Exception as exc:  # pymupdf raises several types
        raise OpsError(f"Cannot open {path.name}: {exc}") from exc
    if doc.needs_pass:
        if not password or not doc.authenticate(password):
            doc.close()
            raise OpsError(f"{path.name} is password protected; the password is needed.")
    if not doc.is_pdf:
        converted = pymupdf.open("pdf", doc.convert_to_pdf())
        doc.close()
        return converted
    return doc


def image_document(path: str | Path, page_size: str | None = None, margin: float = 0.0):
    """A one-page PDF holding a picture.

    With no ``page_size`` the page is the picture's own size (at its stated resolution,
    or 96 dpi when it states none); otherwise the picture is fitted, upright and centred,
    on a page of that size, turned to landscape when the picture is wider than tall.
    """
    path = Path(path)
    try:
        picture = pymupdf.open(str(path))
        rect = picture[0].rect
    except Exception as exc:
        raise OpsError(f"Cannot read the picture {path.name}: {exc}") from exc
    out = pymupdf.open()
    if page_size:
        width, height = _named_size(page_size)
        if rect.width > rect.height:
            width, height = height, width
        page = out.new_page(width=width, height=height)
        box = pymupdf.Rect(margin, margin, width - margin, height - margin)
    else:
        page = out.new_page(width=rect.width, height=rect.height)
        box = page.rect
    page.insert_image(box, filename=str(path), keep_proportion=True)
    picture.close()
    return out


def _named_size(name: str) -> tuple[float, float]:
    for key, size in PAGE_SIZES.items():
        if key.lower() == name.lower():
            return size
    raise OpsError(f"Unknown page size {name!r}; use one of {', '.join(PAGE_SIZES)}.")


# -- pages --------------------------------------------------------------------


def rotate_pages(doc: "pymupdf.Document", pages: Iterable[int], degrees: int) -> None:
    """Turn pages by ``degrees`` (a multiple of 90; positive is clockwise)."""
    if degrees % 90:
        raise OpsError("Pages can only be turned in quarter turns.")
    for pno in _check_pages(doc, pages):
        page = doc[pno]
        page.set_rotation((page.rotation + degrees) % 360)


def delete_pages(doc: "pymupdf.Document", pages: Iterable[int]) -> None:
    """Remove pages. A document must keep at least one."""
    doomed = _check_pages(doc, pages)
    if len(doomed) >= doc.page_count:
        raise OpsError("A PDF needs at least one page; not every page can be deleted.")
    doc.delete_pages(doomed)


def reorder_pages(doc: "pymupdf.Document", order: Sequence[int]) -> None:
    """Rebuild the page list from ``order`` (which may repeat or leave out pages)."""
    order = [int(p) for p in order]
    if not order:
        raise OpsError("The new page order is empty.")
    for pno in order:
        if not 0 <= pno < doc.page_count:
            raise OpsError(f"Page {pno + 1} is outside 1-{doc.page_count}.")
    if order == list(range(doc.page_count)):
        return
    doc.select(order)


def move_pages(doc: "pymupdf.Document", pages: Iterable[int], before: int) -> list[int]:
    """Move ``pages`` (kept in their order) so they sit before page ``before``.

    ``before`` counts in the current numbering, and ``page_count`` means "to the end".
    Returns where the moved pages ended up, for the caller to select them again.
    """
    moving = _check_pages(doc, pages)
    if not 0 <= before <= doc.page_count:
        raise OpsError(f"Cannot move pages to position {before + 1}.")
    rest = [p for p in range(doc.page_count) if p not in moving]
    slot = sum(1 for p in rest if p < before)
    order = rest[:slot] + moving + rest[slot:]
    reorder_pages(doc, order)
    return list(range(slot, slot + len(moving)))


def duplicate_pages(doc: "pymupdf.Document", pages: Iterable[int]) -> list[int]:
    """Put a copy of each page straight after it. Returns the copies' numbers."""
    chosen = set(_check_pages(doc, pages))
    order: list[int] = []
    copies: list[int] = []
    for pno in range(doc.page_count):
        order.append(pno)
        if pno in chosen:
            copies.append(len(order))
            order.append(pno)
    doc.select(order)
    return copies


def reverse_pages(doc: "pymupdf.Document", pages: Iterable[int] | None = None) -> None:
    """Reverse the order of ``pages`` (all of them by default) where they stand."""
    chosen = _check_pages(doc, pages if pages is not None else range(doc.page_count))
    order = list(range(doc.page_count))
    for slot, pno in zip(chosen, reversed(chosen)):
        order[slot] = pno
    reorder_pages(doc, order)


def insert_blank_pages(
    doc: "pymupdf.Document",
    at: int,
    count: int = 1,
    size: tuple[float, float] | str | None = None,
) -> list[int]:
    """Insert ``count`` empty pages before page ``at`` (``page_count`` appends).

    Without a size the new pages match the page they follow (or precede, at the start),
    so a blank page in an A4 document is A4. Returns the new pages' numbers.
    """
    if count < 1:
        raise OpsError("Insert at least one page.")
    at = max(0, min(int(at), doc.page_count))
    if isinstance(size, str):
        width, height = _named_size(size)
    elif size is not None:
        width, height = size
    elif doc.page_count:
        neighbour = doc[max(at - 1, 0)].rect
        width, height = neighbour.width, neighbour.height
    else:
        width, height = PAGE_SIZES["A4"]
    for offset in range(count):
        doc.new_page(pno=at + offset, width=width, height=height)
    return list(range(at, at + count))


def insert_file(
    doc: "pymupdf.Document",
    path: str | Path,
    at: int,
    pages: str | None = None,
    password: str | None = None,
) -> list[int]:
    """Insert pages from another PDF (or a picture) before page ``at``.

    ``pages`` is a range string in the other file's numbering. Returns the inserted
    pages' numbers in this document.
    """
    source = open_any(path, password)
    try:
        chosen = parse_ranges(pages or "all", source.page_count)
        at = max(0, min(int(at), doc.page_count))
        picked = _pick(source, chosen)
        try:
            doc.insert_pdf(picked, start_at=at, annots=True, links=True)
        finally:
            if picked is not source:
                picked.close()
        return list(range(at, at + len(chosen)))
    finally:
        source.close()


def _pick(source: "pymupdf.Document", pages: Sequence[int]) -> "pymupdf.Document":
    """``source`` itself when every page is wanted in order, else a copy of just those."""
    if list(pages) == list(range(source.page_count)):
        return source
    copy = pymupdf.open()
    for pno in pages:
        copy.insert_pdf(source, from_page=pno, to_page=pno, annots=True, links=True)
    return copy


def crop_pages(
    doc: "pymupdf.Document",
    pages: Iterable[int],
    left: float = 0.0,
    top: float = 0.0,
    right: float = 0.0,
    bottom: float = 0.0,
) -> None:
    """Trim margins (in points, as the page is seen) off each page's visible area."""
    for pno in _check_pages(doc, pages):
        page = doc[pno]
        # Margins are given the way the page is seen; the crop box lives in the
        # unrotated page, so turn the trimmed rectangle back first.
        seen = page.rect
        trimmed = pymupdf.Rect(seen.x0 + left, seen.y0 + top, seen.x1 - right, seen.y1 - bottom)
        if trimmed.is_empty or trimmed.width < 18 or trimmed.height < 18:
            raise OpsError(f"Those margins would leave nothing of page {pno + 1}.")
        unrotated = (trimmed * page.derotation_matrix).normalize()
        # set_cropbox wants coordinates measured from the media box's own corner.
        media = page.mediabox
        page.set_cropbox(
            pymupdf.Rect(
                unrotated.x0 + page.cropbox.x0 - media.x0,
                unrotated.y0 + page.cropbox.y0 - media.y0,
                unrotated.x1 + page.cropbox.x0 - media.x0,
                unrotated.y1 + page.cropbox.y0 - media.y0,
            )
        )


# -- new documents from old ---------------------------------------------------


def extract_pages(doc: "pymupdf.Document", pages: Sequence[int]) -> "pymupdf.Document":
    """A new document holding copies of ``pages`` in the order given."""
    out = pymupdf.open()
    for pno in pages:
        if not 0 <= pno < doc.page_count:
            raise OpsError(f"Page {pno + 1} is outside 1-{doc.page_count}.")
        out.insert_pdf(doc, from_page=pno, to_page=pno, annots=True, links=True)
    _copy_metadata(doc, out)
    return out


def merge_files(
    paths: Sequence[str | Path],
    passwords: dict[str, str] | None = None,
    bookmarks: bool = True,
) -> "pymupdf.Document":
    """Join PDFs and pictures, in order, into one new document.

    With ``bookmarks`` each file gets a top-level bookmark named after it, holding the
    file's own outline underneath, so the merged document can still be navigated.
    """
    if not paths:
        raise OpsError("Choose at least one file to merge.")
    passwords = passwords or {}
    out = pymupdf.open()
    toc: list[list] = []
    for path in paths:
        path = Path(path)
        source = open_any(path, passwords.get(str(path)))
        try:
            start = out.page_count
            out.insert_pdf(source, annots=True, links=True)
            if bookmarks:
                toc.append([1, path.stem, start + 1])
                for level, title, page, *_rest in source.get_toc(simple=True):
                    if page >= 1:
                        toc.append([level + 1, title, start + page])
        finally:
            source.close()
    if bookmarks and toc:
        try:
            out.set_toc(toc)
        except Exception as exc:  # pragma: no cover - a malformed outline in a source
            log.warning("could not write the merged outline: %s", exc)
    return out


def images_to_pdf(
    paths: Sequence[str | Path], page_size: str | None = None, margin: float = 0.0
) -> "pymupdf.Document":
    """One page per picture, in order. See :func:`image_document` for sizing."""
    if not paths:
        raise OpsError("Choose at least one picture.")
    out = pymupdf.open()
    for path in paths:
        single = image_document(path, page_size, margin)
        out.insert_pdf(single)
        single.close()
    return out


@dataclass
class SplitPlan:
    """How to cut a document up. Exactly one way is used, checked in this order."""

    #: Explicit groups, each a range string: ``["1-3", "4-10", "11-"]``.
    ranges: list[str] = field(default_factory=list)
    #: Fixed-size chunks of this many pages.
    every: int = 0
    #: One file per top-level bookmark.
    by_bookmarks: bool = False


def split_groups(doc: "pymupdf.Document", plan: SplitPlan) -> list[list[int]]:
    """The page groups ``plan`` cuts ``doc`` into (0-based)."""
    count = doc.page_count
    if plan.ranges:
        return [parse_ranges(spec, count) for spec in plan.ranges]
    if plan.every > 0:
        return [list(range(start, min(start + plan.every, count))) for start in range(0, count, plan.every)]
    if plan.by_bookmarks:
        starts = sorted({page - 1 for level, _t, page, *_ in doc.get_toc(simple=True) if level == 1 and page >= 1})
        if not starts:
            raise OpsError("The document has no bookmarks to split by.")
        if starts[0] != 0:
            starts.insert(0, 0)
        ends = starts[1:] + [count]
        return [list(range(a, b)) for a, b in zip(starts, ends) if b > a]
    return [[pno] for pno in range(count)]


def split_to_files(
    doc: "pymupdf.Document",
    out_dir: str | Path,
    plan: SplitPlan | None = None,
    stem: str = "document",
) -> list[Path]:
    """Write each group of ``plan`` (one page per file by default) into ``out_dir``."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    groups = split_groups(doc, plan or SplitPlan())
    width = max(2, len(str(len(groups))))
    written: list[Path] = []
    for index, group in enumerate(groups, start=1):
        part = extract_pages(doc, group)
        target = out_dir / f"{stem}-{index:0{width}d}.pdf"
        part.save(str(target), garbage=3, deflate=True)
        part.close()
        written.append(target)
    return written


def _copy_metadata(source: "pymupdf.Document", target: "pymupdf.Document") -> None:
    try:
        meta = {k: v for k, v in (source.metadata or {}).items() if k in METADATA_KEYS and v}
        if meta:
            target.set_metadata(meta)
    except Exception:  # pragma: no cover - defensive
        pass


# -- stamping text onto pages ---------------------------------------------------


def _fill_template(template: str, number: int, total: int, filename: str) -> str:
    today = _dt.date.today().isoformat()
    return (
        template.replace("{n}", str(number))
        .replace("{page}", str(number))
        .replace("{total}", str(total))
        .replace("{filename}", filename)
        .replace("{date}", today)
    )


def stamp_text(
    doc: "pymupdf.Document",
    pages: Iterable[int],
    template: str = "{n}",
    position: str = "bottom-center",
    fontsize: float = 10.0,
    color: tuple[float, float, float] = (0.0, 0.0, 0.0),
    margin: float = 28.0,
    start: int = 1,
    fontname: str = "helv",
    filename: str = "",
) -> int:
    """Write a line of text on each page: page numbers, a header, a footer, Bates numbers.

    ``template`` may use ``{n}`` (the running number, starting at ``start``), ``{total}``,
    ``{filename}`` and ``{date}``; ``{n:06}``-style padding is honoured too, for Bates
    numbering. The text is set upright as the page is *seen*, so it lands in the right
    corner of a rotated page. Returns how many pages were stamped.
    """
    if position not in POSITIONS:
        raise OpsError(f"Position must be one of {', '.join(POSITIONS)}.")
    chosen = _check_pages(doc, pages)
    total = len(chosen) + start - 1
    for offset, pno in enumerate(chosen):
        number = start + offset
        text = _pad_numbers(template, number)
        text = _fill_template(text, number, total, filename)
        page = doc[pno]
        seen = page.rect
        width = pymupdf.get_text_length(text, fontname=fontname, fontsize=fontsize)
        vertical, horizontal = position.split("-")
        if horizontal == "left":
            x = seen.x0 + margin
        elif horizontal == "right":
            x = seen.x1 - margin - width
        else:
            x = (seen.x0 + seen.x1 - width) / 2.0
        y = seen.y0 + margin + fontsize * 0.8 if vertical == "top" else seen.y1 - margin
        # The recipe for upright text on a turned page: place it in unrotated space and
        # turn the glyphs with the page.
        page.insert_text(
            pymupdf.Point(x, y) * page.derotation_matrix,
            text,
            fontsize=fontsize,
            fontname=fontname,
            color=color,
            rotate=page.rotation,
        )
    return len(chosen)


_PADDED = re.compile(r"\{n:0(\d+)\}")


def _pad_numbers(template: str, number: int) -> str:
    return _PADDED.sub(lambda m: f"{number:0{int(m.group(1))}d}", template)


def add_watermark(
    doc: "pymupdf.Document",
    pages: Iterable[int],
    text: str,
    fontsize: float = 64.0,
    color: tuple[float, float, float] = (0.6, 0.6, 0.6),
    opacity: float = 0.3,
    angle: float = 45.0,
    behind: bool = False,
) -> int:
    """Write ``text`` across the middle of each page, turned by ``angle`` degrees.

    The watermark is part of the page content (not an annotation), so it prints and
    cannot be clicked away. ``behind`` puts it under the page's own content.
    """
    if not text.strip():
        raise OpsError("The watermark needs some text.")
    font = pymupdf.Font("helv")
    count = 0
    for pno in _check_pages(doc, pages):
        page = doc[pno]
        seen = page.rect
        size = fontsize
        width = font.text_length(text, fontsize=size)
        # Never wider than the page's diagonal allows.
        limit = 0.9 * (seen.width**2 + seen.height**2) ** 0.5
        if width > limit:
            size *= limit / width
            width = font.text_length(text, fontsize=size)
        centre = pymupdf.Point((seen.x0 + seen.x1) / 2, (seen.y0 + seen.y1) / 2)
        # The content stream is written in the unrotated page, so the text is laid
        # out there, centred on the page's middle, and then turned by the watermark's
        # angle plus the page's own rotation: upright-plus-angle as the page is seen.
        pivot = centre * page.derotation_matrix
        writer = pymupdf.TextWriter(page.rect, opacity=max(0.0, min(1.0, opacity)), color=color)
        writer.append(
            pymupdf.Point(pivot.x - width / 2, pivot.y + size * 0.35), text, font=font, fontsize=size
        )
        writer.write_text(
            page, morph=(pivot, pymupdf.Matrix(angle + page.rotation)), overlay=not behind
        )
        count += 1
    return count


# -- annotations, forms and redaction -----------------------------------------


def flatten(doc: "pymupdf.Document", annots: bool = True, widgets: bool = True) -> None:
    """Burn annotations and/or form fields into the page content, for good."""
    doc.bake(annots=annots, widgets=widgets)


def mark_text_for_redaction(
    doc: "pymupdf.Document", needle: str, pages: Iterable[int] | None = None
) -> int:
    """Put a redaction mark over every occurrence of ``needle``. Returns the count.

    Nothing is removed until :func:`apply_redactions`; until then the marks can be
    reviewed, and removed like any other annotation.
    """
    if not needle.strip():
        raise OpsError("Give the text to redact.")
    chosen = _check_pages(doc, pages if pages is not None else range(doc.page_count))
    found = 0
    for pno in chosen:
        page = doc[pno]
        for quad in page.search_for(needle, quads=True):
            annot = page.add_redact_annot(quad, fill=(0, 0, 0))
            annot.set_info(title="Emberleaf")
            found += 1
    return found


def redaction_count(doc: "pymupdf.Document") -> int:
    return sum(
        1 for page in doc for annot in page.annots() if annot.type[0] == pymupdf.PDF_ANNOT_REDACT
    )


def apply_redactions(doc: "pymupdf.Document") -> int:
    """Remove everything under every redaction mark, text and pictures alike.

    Returns how many pages had marks. This cannot be undone once the file is saved:
    the words are gone from the file, not just covered.
    """
    touched = 0
    for page in doc:
        if any(annot.type[0] == pymupdf.PDF_ANNOT_REDACT for annot in page.annots()):
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_PIXELS)
            touched += 1
    return touched


def scrub(doc: "pymupdf.Document") -> None:
    """Take out hidden information: metadata, attached files, JavaScript, thumbnails."""
    doc.scrub(
        attached_files=True,
        clean_pages=True,
        embedded_files=True,
        hidden_text=False,
        javascript=True,
        metadata=True,
        redactions=False,
        remove_links=False,
        reset_fields=False,
        reset_responses=True,
        thumbnails=True,
        xml_metadata=True,
    )


# -- metadata -----------------------------------------------------------------


def get_metadata(doc: "pymupdf.Document") -> dict[str, str]:
    meta = doc.metadata or {}
    return {key: meta.get(key, "") or "" for key in METADATA_KEYS}


def set_metadata(doc: "pymupdf.Document", values: dict[str, str]) -> None:
    merged = dict(doc.metadata or {})
    for key, value in values.items():
        if key not in METADATA_KEYS:
            raise OpsError(f"Unknown metadata field {key!r}.")
        merged[key] = value
    doc.set_metadata({k: v for k, v in merged.items() if v is not None})


# -- saving: compression and security -----------------------------------------


@dataclass
class SaveOptions:
    """How :func:`save_document` writes a file."""

    #: Recompress pictures above this resolution down to ``image_dpi``; 0 leaves them.
    image_dpi: int = 0
    #: JPEG quality for recompressed pictures.
    image_quality: int = 75
    #: Cut embedded fonts down to the glyphs used.
    subset_fonts: bool = True
    #: Strip metadata, JavaScript, attachments and thumbnails.
    scrub: bool = False
    #: Passwords: ``user`` is needed to open, ``owner`` to change permissions.
    user_password: str = ""
    owner_password: str = ""
    #: Which of :data:`PERMISSIONS` a reader without the owner password keeps.
    permissions: tuple[str, ...] = tuple(PERMISSIONS)
    #: Write without any encryption (removes an existing password).
    decrypt: bool = False
    #: Linearise for fast display on the web.
    linear: bool = False


def save_document(doc: "pymupdf.Document", path: str | Path, options: SaveOptions | None = None) -> Path:
    """Write ``doc`` to ``path`` as a fully rewritten, compressed file.

    Shared by *Save optimised copy*, *Protect with password* and the CLI. ``doc`` is
    changed (pictures recompressed, fonts subset, information scrubbed), so callers that
    keep working with it should pass a copy.
    """
    options = options or SaveOptions()
    path = Path(path)
    if options.image_dpi:
        dpi = max(36, int(options.image_dpi))
        try:
            doc.rewrite_images(
                dpi_threshold=dpi + 1,
                dpi_target=dpi,
                quality=max(10, min(100, int(options.image_quality))),
                lossy=True,
                lossless=True,
                bitonal=False,
                color=True,
                gray=True,
            )
        except Exception as exc:
            raise OpsError(f"Could not recompress the pictures: {exc}") from exc
    if options.subset_fonts:
        try:
            doc.subset_fonts()
        except Exception as exc:  # pragma: no cover - MuPDF's subsetter can refuse
            log.warning("could not subset fonts: %s", exc)
    if options.scrub:
        scrub(doc)

    encryption = pymupdf.PDF_ENCRYPT_KEEP
    extra: dict = {}
    if options.user_password or options.owner_password:
        encryption = pymupdf.PDF_ENCRYPT_AES_256
        permissions = 0
        for name in options.permissions:
            if name not in PERMISSIONS:
                raise OpsError(f"Unknown permission {name!r}.")
            permissions |= PERMISSIONS[name]
        extra = {
            "user_pw": options.user_password,
            # A file with no owner password could be unlocked by anyone with the user
            # one; reuse it so the permissions mean something.
            "owner_pw": options.owner_password or options.user_password,
            "permissions": permissions,
        }
    elif options.decrypt:
        encryption = pymupdf.PDF_ENCRYPT_NONE

    try:
        doc.save(
            str(path),
            garbage=4,
            deflate=True,
            deflate_images=True,
            deflate_fonts=True,
            clean=True,
            use_objstms=1,
            linear=options.linear,
            encryption=encryption,
            **extra,
        )
    except Exception as exc:
        raise OpsError(f"Could not write {path.name}: {exc}") from exc
    return path


# -- export -------------------------------------------------------------------


def export_images(
    doc: "pymupdf.Document",
    out_dir: str | Path,
    pages: Iterable[int] | None = None,
    dpi: int = 150,
    fmt: str = "png",
    stem: str = "page",
) -> list[Path]:
    """Render pages to picture files (``png`` or ``jpg``), one per page."""
    fmt = fmt.lower().lstrip(".")
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in ("png", "jpg"):
        raise OpsError("Pictures can be exported as png or jpg.")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    chosen = _check_pages(doc, pages if pages is not None else range(doc.page_count))
    width = len(str(doc.page_count))
    written: list[Path] = []
    for pno in chosen:
        pix = doc[pno].get_pixmap(dpi=max(18, int(dpi)), alpha=False, annots=True)
        target = out_dir / f"{stem}-{pno + 1:0{width}d}.{fmt}"
        if fmt == "jpg":
            pix.save(str(target), jpg_quality=90)
        else:
            pix.save(str(target))
        written.append(target)
    return written


def export_text(doc: "pymupdf.Document", pages: Iterable[int] | None = None) -> str:
    """The document's text, page by page, separated by form feeds."""
    chosen = _check_pages(doc, pages if pages is not None else range(doc.page_count))
    return "\f".join(doc[pno].get_text("text", sort=True) for pno in chosen)


def extract_images(doc: "pymupdf.Document", out_dir: str | Path, pages: Iterable[int] | None = None) -> list[Path]:
    """Save every picture embedded in the chosen pages, in its own format."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    chosen = _check_pages(doc, pages if pages is not None else range(doc.page_count))
    seen: set[int] = set()
    written: list[Path] = []
    for pno in chosen:
        for info in doc[pno].get_images(full=True):
            xref = info[0]
            if xref in seen:
                continue
            seen.add(xref)
            try:
                data = doc.extract_image(xref)
            except Exception:  # pragma: no cover - damaged image
                continue
            if not data or not data.get("image"):
                continue
            target = out_dir / f"page{pno + 1}-image{xref}.{data.get('ext', 'png')}"
            target.write_bytes(data["image"])
            written.append(target)
    return written
