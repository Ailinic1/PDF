"""PDF model layer: a thin, thread-safe wrapper around PyMuPDF."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import tempfile
import threading
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

try:  # PyMuPDF >= 1.24 prefers the `pymupdf` name; `fitz` is the legacy alias.
    import pymupdf
except ImportError:  # pragma: no cover - older PyMuPDF
    import fitz as pymupdf

from . import ops, sysfonts
from .xfa import DataPath, XfaDocument, detect_xfa_packets, is_dynamic_xfa_pdf
from .config import file_hash
from .reading import ColumnBox, Reading, read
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
#: PDF annotation flag bit 3: include the annotation when printing.
PRINT_FLAG = 1 << 2
#: PDF annotation flag bit 6: do not render on screen.
NO_VIEW_FLAG = 1 << 5

#: Prefix of the resource names Emberleaf gives fonts it embeds to rewrite text
#: with. The rest of the name is a digest of the font program, so one page can carry
#: several - a paragraph with a bold phrase needs two - and the same font embedded
#: again by a later edit is found under the name it already has.
EMBED_ALIAS = "EmberleafEdit"

#: Words closer than this (in points) to the drag point are treated as "hit".
_SNAP_SLOP = 36.0
#: Vertical reach above or below a multi-column band where clicks and drags still
#: associate with that band's columns (when no full-width text intervenes).
_COLUMN_VERTICAL_SLOP = 42.0
#: A text line whose direction leans further than this (the sine of its angle) from
#: the horizontal runs sideways.
_LEVEL = 0.1


#: PDF annotation subtypes Emberleaf handles as text-markup annotations.
MARKUP_KINDS = ("Highlight", "StrikeOut", "Underline", "Squiggly")

#: Interactive PDF AcroForm widget kinds Emberleaf supports in Select mode.
FORM_FIELD_KINDS = ("text", "checkbox", "radio", "combobox", "listbox")

#: PyMuPDF widget field_type constants mapped to canonical Emberleaf form kinds.
_FORM_WIDGET_TYPES = {
    pymupdf.PDF_WIDGET_TYPE_TEXT: "text",
    pymupdf.PDF_WIDGET_TYPE_CHECKBOX: "checkbox",
    pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON: "radio",
    pymupdf.PDF_WIDGET_TYPE_COMBOBOX: "combobox",
    pymupdf.PDF_WIDGET_TYPE_LISTBOX: "listbox",
}

#: Allowed URI schemes for external PDF hyperlinks opened via the desktop handler.
ALLOWED_LINK_SCHEMES = ("http", "https", "mailto", "ftp")


@dataclass(frozen=True)
class FormField:
    """An interactive PDF AcroForm widget on a page, in rotated display space."""

    xref: int
    pno: int
    kind: str  # "text", "checkbox", "radio", "combobox", "listbox"
    name: str
    rect: "pymupdf.Rect"
    value: str
    label: str = ""
    on_state: str = ""
    choices: tuple[tuple[str, str], ...] = ()
    flags: int = 0
    fontsize: float = 0.0
    fontname: str = "helv"
    color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    fill_color: tuple[float, float, float] | None = None
    maxlen: int = 0
    rb_parent: int | None = None
    read_only: bool = False
    multiline: bool = False
    password: bool = False
    editable: bool = False
    no_toggle_off: bool = False

    @property
    def is_checked(self) -> bool:
        """Whether a checkbox or radio button is currently selected."""
        if self.kind not in ("checkbox", "radio"):
            return False
        return bool(self.value) and self.value != "Off"

    @property
    def checked(self) -> bool:
        return self.is_checked

    @property
    def readonly(self) -> bool:
        return self.read_only

    @property
    def display_value(self) -> str:
        """Human-readable label for choice fields, falling back to the raw value."""
        if self.choices:
            for export, display in self.choices:
                if self.value == export:
                    return display
        return self.value

    @property
    def tooltip_text(self) -> str:
        """Short label shown on hover for this interactive form field."""
        return self.label or self.name


@dataclass(frozen=True)
class PdfLink:
    """A clickable hyperlink annotation on a PDF page, in rotated display space."""

    pno: int
    rect: "pymupdf.Rect"
    kind: str  # "internal" or "external"
    target_page: int | None = None
    target_y: float | None = None
    uri: str | None = None

    @property
    def preview_text(self) -> str:
        """Human-readable link target preview shown on hover."""
        if self.kind == "internal" and self.target_page is not None:
            return f"Go to page {self.target_page + 1}"
        if self.kind == "external" and self.uri:
            return self.uri
        return ""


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
    rotation: int = 0

    @property
    def font_label(self) -> str:
        return FONT_LABELS.get(self.fontname, "Helvetica")


@dataclass(frozen=True)
class MarkupAnnot:
    """A text-markup annotation (Highlight, StrikeOut, Underline or Squiggly)."""

    xref: int
    pno: int
    kind: str
    rect: "pymupdf.Rect"
    rects: tuple["pymupdf.Rect", ...]
    color: tuple[float, float, float]
    content: str = ""


@dataclass(frozen=True)
class RedactAnnot:
    """A pending PDF Redact annotation in display space."""

    xref: int
    pno: int
    rect: "pymupdf.Rect"
    fill_color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    overlay_text: str = ""
    content: str = ""

    @property
    def color(self) -> tuple[float, float, float]:
        """Alias for ``fill_color`` so generic annotation code can inspect colour."""
        return self.fill_color


@dataclass(frozen=True)
class LineSpan:
    """One highlightable run of text, already merged to a single line rectangle."""

    rect: "pymupdf.Rect"
    text: str


#: Annotation types that are only drawn, never picked: links, the pop-up windows of
#: notes, and form fields (which have their own tool).
_UNPICKABLE = {"Link", "Popup", "Widget"}

#: Annotation types whose rectangle is all there is to them, so moving or resizing
#: one is a matter of setting a new rectangle.
MOVABLE_KINDS = {"Square", "Circle", "Stamp", "Text", "FreeText"}

#: Names of the standard rubber stamps, in the order MuPDF numbers them.
STAMPS = (
    "Approved",
    "As Is",
    "Confidential",
    "Departmental",
    "Experimental",
    "Expired",
    "Final",
    "For Comment",
    "For Public Release",
    "Not Approved",
    "Not For Public Release",
    "Sold",
    "Top Secret",
    "Draft",
)


@dataclass(frozen=True)
class AnnotInfo:
    """Any annotation on a page, as the select tool and the comments list see it."""

    xref: int
    pno: int
    kind: str
    rect: "pymupdf.Rect"
    color: tuple[float, float, float] | None
    content: str
    author: str
    opacity: float = 1.0
    #: For lines, freehand ink and polygons: the strokes, so a click has to land
    #: on the drawing itself rather than anywhere in its bounding box.
    strokes: tuple[tuple[tuple[float, float], ...], ...] = ()

    @property
    def movable(self) -> bool:
        return self.kind in MOVABLE_KINDS


#: Form-field kinds, by MuPDF's widget type number.
FIELD_KINDS = {
    pymupdf.PDF_WIDGET_TYPE_BUTTON: "button",
    pymupdf.PDF_WIDGET_TYPE_CHECKBOX: "checkbox",
    pymupdf.PDF_WIDGET_TYPE_COMBOBOX: "combobox",
    pymupdf.PDF_WIDGET_TYPE_LISTBOX: "listbox",
    pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON: "radio",
    pymupdf.PDF_WIDGET_TYPE_SIGNATURE: "signature",
    pymupdf.PDF_WIDGET_TYPE_TEXT: "text",
}


def _clear_field_value(doc, widget) -> None:
    """Empty a text or choice field's value, on the field that holds it (a widget's parent
    when the widget itself carries no name)."""
    xref = widget.xref
    for _depth in range(8):
        if doc.xref_get_key(xref, "T")[0] != "null":
            break
        kind, parent = doc.xref_get_key(xref, "Parent")
        if kind != "xref":
            break
        xref = int(parent.split()[0])
    doc.xref_set_key(xref, "V", "()")


@dataclass(frozen=True)
class DocumentMetadata:
    """Editable PDF document metadata fields."""

    title: str = ""
    author: str = ""
    subject: str = ""
    keywords: str = ""


class _MetadataProxy(dict):
    """Dict-like metadata view that is also callable to return :class:`DocumentMetadata`."""

    def __init__(self, raw: dict[str, str], structured: DocumentMetadata):
        super().__init__(raw)
        self._structured = structured

    def __call__(self) -> DocumentMetadata:
        return self._structured

    def __getattr__(self, name: str):
        return getattr(self._structured, name)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, DocumentMetadata):
            return self._structured == other
        return super().__eq__(other)


@dataclass(frozen=True)
class DocumentProperties:
    """Technical file details and editable metadata for an open PDF."""

    filename: str
    path: Path | None
    page_count: int
    page_size_label: str
    pdf_version: str
    file_size: int | None
    file_size_label: str
    metadata: DocumentMetadata


#: Keys PyMuPDF's ``Document.set_metadata`` accepts for the PDF Info dictionary.
_WRITABLE_METADATA_KEYS = (
    "title",
    "author",
    "subject",
    "keywords",
    "creator",
    "producer",
    "creationDate",
    "modDate",
    "trapped",
)

#: Standard paper sizes in points ``(short_side, long_side, name)``.
_STANDARD_PAPER_SIZES: tuple[tuple[float, float, str], ...] = (
    (612.0, 792.0, "Letter"),
    (612.0, 1008.0, "Legal"),
    (792.0, 1224.0, "Tabloid"),
    (595.0, 842.0, "A4"),
    (420.0, 595.0, "A5"),
    (842.0, 1191.0, "A3"),
    (499.0, 709.0, "B5"),
)


def format_file_size(size_bytes: int | None) -> str:
    """Format a byte count as a readable size string."""
    if size_bytes is None:
        return "Not saved"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB ({size_bytes:,} bytes)"
    if size_bytes < 1024**3:
        return f"{size_bytes / (1024 * 1024):.2f} MB ({size_bytes:,} bytes)"
    return f"{size_bytes / (1024**3):.2f} GB ({size_bytes:,} bytes)"


def _match_paper_name(width: float, height: float) -> str:
    """Return a standard paper name if ``(width, height)`` in points matches one."""
    short_side, long_side = sorted((width, height))
    for std_short, std_long, name in _STANDARD_PAPER_SIZES:
        if abs(short_side - std_short) <= 2.5 and abs(long_side - std_long) <= 2.5:
            return name
    return ""


def format_page_size(sizes: Sequence[tuple[float, float]]) -> str:
    """Format page dimensions in inches and millimetres, naming standard paper sizes."""
    if not sizes:
        return "—"
    width, height = sizes[0]
    w_in, h_in = width / 72.0, height / 72.0
    w_mm, h_mm = width * 25.4 / 72.0, height * 25.4 / 72.0
    paper = _match_paper_name(width, height)
    detail = f"{w_mm:.0f} × {h_mm:.0f} mm, {paper}" if paper else f"{w_mm:.0f} × {h_mm:.0f} mm"
    label = f"{w_in:.2f} × {h_in:.2f} in ({detail})"
    if any(abs(pw - width) > 1.0 or abs(ph - height) > 1.0 for pw, ph in sizes[1:]):
        label += " (varies)"
    return label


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


class PasswordRequired(PdfError):
    """The PDF is encrypted and the password given (if any) does not open it."""


class PdfPasswordRequired(PasswordRequired):
    """Raised when a PDF needs a password or the supplied password was rejected."""

    def __init__(self, message: str = "This PDF is password protected.", *, wrong_password: bool = False) -> None:
        super().__init__(message)
        self.wrong_password = wrong_password


class PdfDocument:
    """Owns a :class:`pymupdf.Document` and serialises every access to it.

    PyMuPDF documents are not thread-safe, and Emberleaf renders pages on a worker
    thread while the GUI thread edits annotations, so every entry point here takes
    :attr:`lock`. Callers that need a page object directly must hold the lock too.
    """

    def __init__(self, path: str | Path | None = None, password: str | None = None) -> None:
        self.lock = threading.RLock()
        self.path: Path | None = Path(path).resolve() if path else None
        self._password: str | None = None
        self._password_protected = False
        self._readings: dict[int, Reading] = {}
        self._display_columns: dict[int, list[ColumnBox]] = {}
        self._text_annots: dict[int, list[TextAnnot]] = {}
        self._annots: dict[int, list[AnnotInfo]] = {}
        self._fields: dict[int, list[FormField]] = {}
        self._markup_annots: dict[int, list[MarkupAnnot]] = {}
        self._redact_annots: dict[int, list[RedactAnnot]] = {}
        self._links: dict[int, list[PdfLink]] = {}
        self._form_fields: dict[int, list[FormField]] = {}
        self._blocks: dict[int, list[TextBlock]] = {}
        self._xfa_doc: XfaDocument | None = None
        self._xfa_loaded = False
        #: Per-page search text, owned by :mod:`emberleaf.search`.
        self.search_cache: dict[int, object] = {}
        #: Whether an edit has embedded a whole font program, which is worth cutting
        #: down to the glyphs used before the file is written.
        self.embedded_fonts = False
        #: Whether structural page edits require a full rewrite with garbage collection.
        self._needs_full_rewrite = False
        #: Whether permanent redactions were applied and must be garbage-collected on disk.
        self._must_purge_redactions = False
        self.dirty = False
        #: The password the file was unlocked with, needed again whenever the
        #: document is re-read from memory (see :meth:`restore`).
        self.password = password or ""
        #: Set once the document has been rebuilt from a snapshot: MuPDF can no longer
        #: append to the original file, so the next save is a full rewrite.
        self.from_memory = False
        try:
            if self.path is None:
                self.doc = pymupdf.open()
            else:
                self.doc = pymupdf.open(str(self.path))
        except Exception as exc:  # pymupdf raises a variety of types
            raise PdfError(str(exc)) from exc
        if self.doc.needs_pass:
            if password is None:
                self.doc.close()
                raise PdfPasswordRequired(
                    "This PDF is password protected.", wrong_password=False
                )
            if not self.doc.authenticate(password):
                self.doc.close()
                raise PdfPasswordRequired("Incorrect password.", wrong_password=True)
            self._password = password
            self.password = password
            self._password_protected = True
        self.content_hash = file_hash(self.path) if self.path else ""

    # -- basics -------------------------------------------------------------

    @property
    def is_password_protected(self) -> bool:
        return self._password_protected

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

    def set_metadata(
        self,
        *,
        title: str | None = None,
        author: str | None = None,
        subject: str | None = None,
        keywords: str | None = None,
    ) -> bool:
        """Update editable PDF metadata fields and mark the document dirty if changed.

        Preserves non-edited metadata keys (creator, producer, timestamps, etc.).
        Returns ``True`` when at least one field changed.
        """
        with self.lock:
            raw = dict(self.doc.metadata or {})
            current = DocumentMetadata(
                title=str(raw.get("title") or ""),
                author=str(raw.get("author") or ""),
                subject=str(raw.get("subject") or ""),
                keywords=str(raw.get("keywords") or ""),
            )
            updated = DocumentMetadata(
                title=current.title if title is None else str(title),
                author=current.author if author is None else str(author),
                subject=current.subject if subject is None else str(subject),
                keywords=current.keywords if keywords is None else str(keywords),
            )
            if updated == current:
                return False
            payload = {
                key: str(raw.get(key) or "")
                for key in _WRITABLE_METADATA_KEYS
                if raw.get(key) is not None
            }
            payload["title"] = updated.title
            payload["author"] = updated.author
            payload["subject"] = updated.subject
            payload["keywords"] = updated.keywords
            self.doc.set_metadata(payload)
            self.dirty = True
            return True

    def properties(self) -> DocumentProperties:
        """Collect read-only technical details and editable metadata for display."""
        with self.lock:
            raw = self.doc.metadata or {}
            sizes = [(p.rect.width, p.rect.height) for p in self.doc]
            page_count = len(sizes)
            pdf_version = str(raw.get("format") or "").strip() or "Unknown"
            meta = DocumentMetadata(
                title=str(raw.get("title") or ""),
                author=str(raw.get("author") or ""),
                subject=str(raw.get("subject") or ""),
                keywords=str(raw.get("keywords") or ""),
            )
        file_size: int | None = None
        if self.path is not None:
            try:
                file_size = self.path.stat().st_size
            except OSError:
                file_size = None
        return DocumentProperties(
            filename=self.display_name,
            path=self.path,
            page_count=page_count,
            page_size_label=format_page_size(sizes),
            pdf_version=pdf_version,
            file_size=file_size,
            file_size_label=format_file_size(file_size),
            metadata=meta,
        )

    def page_rotation(self, pno: int) -> int:
        """Clockwise rotation of ``pno`` in degrees (0, 90, 180 or 270)."""
        with self.lock:
            return int(self.doc[pno].rotation) % 360

    def set_page_rotation(self, pno: int, angle: int) -> int:
        """Set the clockwise rotation of ``pno`` to a multiple of 90 degrees."""
        normalised = int(angle) % 360
        if normalised not in (0, 90, 180, 270):
            raise ValueError(f"Page rotation must be a multiple of 90, got {angle}")
        with self.lock:
            page = self.doc[pno]
            if int(page.rotation) % 360 != normalised:
                page.set_rotation(normalised)
                self._links.clear()
                self._touch(pno)
            return int(page.rotation) % 360

    def rotate_page(self, pno: int, delta: int) -> int:
        """Rotate ``pno`` by ``delta`` degrees clockwise (negative = counterclockwise)."""
        with self.lock:
            current = int(self.doc[pno].rotation) % 360
            return self.set_page_rotation(pno, (current + delta) % 360)

    def to_display_rect(self, pno: int, rect: "pymupdf.Rect") -> "pymupdf.Rect":
        """Convert an unrotated page-space rectangle into rotated display space."""
        with self.lock:
            page = self.doc[pno]
            if int(page.rotation) % 360 == 0:
                return pymupdf.Rect(rect)
            return pymupdf.Rect(rect) * page.rotation_matrix

    def to_page_rect(self, pno: int, rect: "pymupdf.Rect") -> "pymupdf.Rect":
        """Convert a rotated display-space rectangle into unrotated page space."""
        with self.lock:
            page = self.doc[pno]
            if int(page.rotation) % 360 == 0:
                return pymupdf.Rect(rect)
            return pymupdf.Rect(rect) * page.derotation_matrix

    def to_display_point(self, pno: int, point: "pymupdf.Point") -> "pymupdf.Point":
        """Convert an unrotated page-space point into rotated display space."""
        with self.lock:
            page = self.doc[pno]
            if int(page.rotation) % 360 == 0:
                return pymupdf.Point(point)
            return pymupdf.Point(point) * page.rotation_matrix

    def to_page_point(self, pno: int, point: "pymupdf.Point") -> "pymupdf.Point":
        """Convert a rotated display-space point into unrotated page space."""
        with self.lock:
            page = self.doc[pno]
            if int(page.rotation) % 360 == 0:
                return pymupdf.Point(point)
            return pymupdf.Point(point) * page.derotation_matrix

    def page_geometry(self) -> list[tuple[float, float, tuple[float, ...]]]:
        """For every page: its unrotated width and height, and its rotation matrix."""
        with self.lock:
            found = []
            for page in self.doc:
                unrotated = (page.rect * page.derotation_matrix).normalize()
                m = page.rotation_matrix
                found.append((unrotated.width, unrotated.height, (m.a, m.b, m.c, m.d, m.e, m.f)))
            return found

    def rotation(self, pno: int) -> int:
        with self.lock:
            return self.doc[pno].rotation

    def render(self, pno: int, zoom: float) -> tuple[bytes, int, int, int]:
        """Rasterise a page, returning ``(samples, width, height, stride)`` RGB888."""
        matrix = pymupdf.Matrix(zoom, zoom)
        with self.lock:
            pix = self.doc[pno].get_pixmap(matrix=matrix, alpha=False, annots=True)
        return pix.samples, pix.width, pix.height, pix.stride

    def render_thumbnail(self, pno: int, longest: int) -> tuple[bytes, int, int, int]:
        """A small picture of a page as it is seen (turned), ``longest`` pixels on its long side."""
        with self.lock:
            page = self.doc[pno]
            rect = page.rect
            scale = longest / max(rect.width, rect.height, 1.0)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False, annots=True)
        return pix.samples, pix.width, pix.height, pix.stride

    def render_for_print(
        self, pno: int, zoom: float, annots: bool = True, gray: bool = False
    ) -> tuple[bytes, int, int, int, bool]:
        """Rasterise a page for printing: ``(samples, width, height, stride, gray)``.

        ``annots=False`` leaves annotations out; ``gray`` renders one 8-bit channel.
        """
        matrix = pymupdf.Matrix(zoom, zoom)
        colorspace = pymupdf.csGRAY if gray else pymupdf.csRGB
        with self.lock:
            pix = self.doc[pno].get_pixmap(
                matrix=matrix, colorspace=colorspace, alpha=False, annots=annots
            )
        return pix.samples, pix.width, pix.height, pix.stride, gray

    @property
    def closed(self) -> bool:
        with self.lock:
            return self.doc.is_closed

    def close(self) -> None:
        with self.lock:
            self._password = None
            try:
                self.doc.close()
            except Exception:  # pragma: no cover - already closed
                pass

    # -- text geometry ------------------------------------------------------

    def words(self, pno: int) -> list[tuple]:
        """Cached ``get_text("words")`` output in reading order for one page.

        Coordinates are returned in rotated display space (matching ``page_rect``).
        The order goes down one column before starting the next (see
        :mod:`emberleaf.reading`), so a drag inside one column stays in it.
        """
        raw = self.reading(pno).words
        with self.lock:
            page = self.doc[pno]
            if int(page.rotation) % 360 == 0:
                return raw
            matrix = page.rotation_matrix
        rotated: list[tuple] = []
        for x0, y0, x1, y1, *rest in raw:
            rect = pymupdf.Rect(x0, y0, x1, y1) * matrix
            rotated.append((rect.x0, rect.y0, rect.x1, rect.y1, *rest))
        return rotated

    def reading(self, pno: int) -> Reading:
        """A page's words in reading order and the boxes of its columns, cached."""
        cached = self._readings.get(pno)
        if cached is None:
            with self.lock:
                page = self.doc[pno]
                page_rot = int(page.rotation) % 360
                rm = page.rotation_matrix
                dm = page.derotation_matrix
                textpage = page.get_textpage(flags=pymupdf.TEXTFLAGS_WORDS)
                found = page.get_text("words", textpage=textpage)
                layout = page.get_text("dict", textpage=textpage)

            if page_rot != 0 and found:
                unrot_horiz = 0
                disp_horiz = 0
                disp_sideways: set[tuple[int, int]] = set()
                for block in layout["blocks"]:
                    b_no = block.get("number", -1)
                    for index, line in enumerate(block.get("lines", ())):
                        dx, dy = line["dir"]
                        if dx > 0.9 and abs(dy) <= _LEVEL:
                            unrot_horiz += 1
                        ddx = dx * rm.a + dy * rm.c
                        ddy = dx * rm.b + dy * rm.d
                        if ddx > 0.9 and abs(ddy) <= _LEVEL:
                            disp_horiz += 1
                        if abs(ddy) > _LEVEL:
                            disp_sideways.add((b_no, index))
                if disp_horiz > unrot_horiz:
                    disp_words = []
                    for x0, y0, x1, y1, *rest in found:
                        r = (pymupdf.Rect(x0, y0, x1, y1) * rm).normalize()
                        disp_words.append((r.x0, r.y0, r.x1, r.y1, *rest))
                    disp_reading = read(disp_words, disp_sideways)
                    self._display_columns[pno] = list(disp_reading.column_boxes)
                    unrot_words = []
                    for x0, y0, x1, y1, *rest in disp_reading.words:
                        r = (pymupdf.Rect(x0, y0, x1, y1) * dm).normalize()
                        unrot_words.append((r.x0, r.y0, r.x1, r.y1, *rest))
                    unrot_cols = []
                    for cx0, cy0, cx1, cy1 in disp_reading.columns:
                        r = (pymupdf.Rect(cx0, cy0, cx1, cy1) * dm).normalize()
                        unrot_cols.append((r.x0, r.y0, r.x1, r.y1))
                    unrot_boxes = _transform_column_boxes(disp_reading.column_boxes, dm)
                    cached = Reading(
                        unrot_words,
                        unrot_cols,
                        disp_reading.upright,
                        tuple(unrot_boxes),
                    )
                    self._readings[pno] = cached
                    return cached

            sideways = {
                (block["number"], index)
                for block in layout["blocks"]
                for index, line in enumerate(block.get("lines", ()))
                if abs(line["dir"][1]) > _LEVEL
            }
            cached = read(found, sideways)
            self._readings[pno] = cached
        return cached

    def columns(self, pno: int) -> list[ColumnBox]:
        """Detected horizontal text columns on ``pno`` in rotated display space."""
        cached = self._display_columns.get(pno)
        if cached is not None:
            return list(cached)
        reading = self.reading(pno)
        cached = self._display_columns.get(pno)
        if cached is not None:
            return list(cached)
        with self.lock:
            page = self.doc[pno]
            page_rot = int(page.rotation) % 360
            rm = page.rotation_matrix
        if page_rot == 0:
            boxes = list(reading.column_boxes)
        elif page_rot == 180:
            boxes = _transform_column_boxes(reading.column_boxes, rm)
        else:
            # At 90/270 degrees, unrotated horizontal lines run vertically on screen,
            # so they do not form horizontal display-space columns for typing.
            boxes = []
        self._display_columns[pno] = boxes
        return list(boxes)

    def _matched_multi_column_band(
        self, pno: int, py: float
    ) -> list[ColumnBox] | None:
        """Return the multi-column band on ``pno`` governing display y-coordinate ``py``."""
        cols = self.columns(pno)
        if not any(c.column_count >= 2 for c in cols):
            return None
        by_band: dict[int, list[ColumnBox]] = {}
        for col in cols:
            by_band.setdefault(col.band_index, []).append(col)
        bands: list[tuple[float, float, list[ColumnBox]]] = []
        for members in by_band.values():
            members.sort(key=lambda c: c.column_index)
            bands.append((members[0].band_top, members[0].band_bottom, members))
        bands.sort(key=lambda item: item[0])

        direct = [item for item in bands if item[0] <= py <= item[1]]
        if direct:
            chosen = min(direct, key=lambda item: item[1] - item[0])[2]
            return chosen if chosen[0].column_count >= 2 else None

        best: tuple[float, float, list[ColumnBox]] | None = None
        best_gap = _COLUMN_VERTICAL_SLOP
        for item in bands:
            gap = min(abs(py - item[0]), abs(py - item[1]))
            if gap <= best_gap:
                best = item
                best_gap = gap
        if best is None or best[2][0].column_count < 2:
            return None

        band_top, band_bottom, band_cols = best
        upright_count = self.reading(pno).upright
        disp_words = self.words(pno)[:upright_count]
        for _x0, wy0, _x1, wy1, *_rest in disp_words:
            ymid = (wy0 + wy1) / 2.0
            if py < band_top and (py - 8.0 <= ymid < band_top - 1.0):
                return None
            if py > band_bottom and (band_bottom + 1.0 < ymid <= py + 8.0):
                return None
        return band_cols

    def column_at(self, pno: int, point: "pymupdf.Point") -> ColumnBox | None:
        """Return the multi-column :class:`ColumnBox` at display-space ``point``, or ``None``."""
        band_cols = self._matched_multi_column_band(pno, float(point.y))
        if not band_cols:
            return None
        px = float(point.x)
        if px < band_cols[0].x0 - 18.0 or px > band_cols[-1].x1 + 18.0:
            return None
        return min(
            band_cols,
            key=lambda c: max(c.zone_x0 - px, 0.0, px - c.zone_x1),
        )

    def column_wrap_bounds(
        self, pno: int, point: "pymupdf.Point", min_width: float = 36.0
    ) -> tuple[float, float] | None:
        """Horizontal ``(left, right)`` display-space bounds to wrap an annotation at ``point``.

        Returns ``None`` on single-column pages or in full-width single-column sections
        (such as a paper's title, abstract, or full-width figure caption), allowing the
        annotation to use the full page width. Inside a multi-column section, returns
        the appropriate column's horizontal limits so the annotation wraps strictly
        within that column without bleeding across the gutter.
        """
        band_cols = self._matched_multi_column_band(pno, float(point.y))
        if not band_cols:
            return None
        page_box = self.page_rect(pno)
        px = float(point.x)
        need = max(float(min_width), 36.0)
        margin_need = max(need, 48.0)

        first_col = band_cols[0]
        last_col = band_cols[-1]
        if px < first_col.x0:
            margin_right = first_col.x0 - 4.0
            if (
                first_col.x0 - px >= 18.0
                and margin_right - max(float(page_box.x0), px) >= margin_need
            ):
                return (float(page_box.x0), margin_right)
            right_bound = _column_wrap_right(band_cols, 0)
            return (max(float(page_box.x0), min(px, first_col.x0)), right_bound)

        if px > last_col.x1:
            margin_left = last_col.x1 + 4.0
            if (
                px - last_col.x1 >= 18.0
                and float(page_box.x1) - max(px, margin_left) >= margin_need
            ):
                return (margin_left, float(page_box.x1))
            return (
                last_col.x0,
                min(float(page_box.x1), max(last_col.x1, px)),
            )

        idx = min(
            range(len(band_cols)),
            key=lambda i: max(
                band_cols[i].zone_x0 - px, 0.0, px - band_cols[i].zone_x1
            ),
        )
        col = band_cols[idx]
        return (col.x0, _column_wrap_right(band_cols, idx))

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
        result look like a real marker pen: the gaps between words get covered too,
        while never merging across a multi-column gutter.
        """
        disp_words = self.words(pno)
        if not disp_words:
            return []
        cuts = _band_gutter_cuts(self.columns(pno))
        spans: list[LineSpan] = []
        prev_word: tuple | None = None
        for entry in disp_words:
            x0, y0, x1, y1, word, *_rest = entry
            rect = pymupdf.Rect(x0, y0, x1, y1)
            if prev_word is None or not _same_visual_line(prev_word, entry, cuts):
                spans.append(LineSpan(rect, word))
            else:
                previous = spans[-1]
                spans[-1] = LineSpan(previous.rect | rect, f"{previous.text} {word}")
            prev_word = entry
        return spans

    def has_text_near(self, pno: int, point: "pymupdf.Point") -> bool:
        """Whether ``point`` (in display space) snaps to a word on ``pno``."""
        reading = self.reading(pno)
        if not reading.words:
            return False
        u_point = self.to_page_point(pno, point)
        return (
            _nearest_word(
                reading.words,
                u_point,
                reading.columns,
                reading.upright,
                reading.column_boxes,
            )
            is not None
        )

    def has_text_at(self, pno: int, point: "pymupdf.Point", pad: float = 6.0) -> bool:
        """Whether ``point`` (in display space) lies on or closely adjacent to a word."""
        reading = self.reading(pno)
        if not reading.words:
            return False
        u_point = self.to_page_point(pno, point)
        px, py = float(u_point.x), float(u_point.y)
        for x0, y0, x1, y1, *_rest in reading.words:
            if (x0 - pad) <= px <= (x1 + pad) and (y0 - pad) <= py <= (y1 + pad):
                return True
        return False

    def snap_selection_with_text(
        self, pno: int, start: "pymupdf.Point", end: "pymupdf.Point"
    ) -> tuple[list["pymupdf.Rect"], str]:
        """Text-selection rectangles and reading-order text between two display-space points.

        Uses the same layout-aware word snapping as :meth:`snap_selection`, joining
        words on the same line with spaces and separate lines with newlines.
        """
        reading = self.reading(pno)
        words = reading.words
        if not words:
            return [], ""
        u_start = self.to_page_point(pno, start)
        u_end = self.to_page_point(pno, end)
        first = _nearest_word(
            words, u_start, reading.columns, reading.upright, reading.column_boxes
        )
        if first is None:
            return [], ""
        last = _nearest_word(
            words,
            u_end,
            reading.columns,
            reading.upright,
            reading.column_boxes,
            allow_column_overshoot=True,
        )
        if last is None:
            return [], ""
        low, high = sorted((first, last))
        return self._words_to_display_selection(pno, words[low : high + 1], reading)

    def snap_selection(
        self, pno: int, start: "pymupdf.Point", end: "pymupdf.Point"
    ) -> list["pymupdf.Rect"]:
        """Text-selection rectangles between two points, snapped to real text.

        ``start`` and ``end`` are in display space, and the returned rectangles are in
        display space too. Finds the word nearest each endpoint, takes every word in
        between in reading order, then merges them per line within their column.
        Returns ``[]`` when the page has no text near the drag (scanned pages);
        callers fall back to a plain rectangle.
        """
        return self.snap_selection_with_text(pno, start, end)[0]

    def _words_to_display_selection(
        self,
        pno: int,
        selected: Sequence[tuple],
        reading: Reading | None = None,
    ) -> tuple[list["pymupdf.Rect"], str]:
        """Convert reading-order word tuples into display-space line rects and text."""
        if not selected:
            return [], ""
        if reading is None:
            reading = self.reading(pno)
        cuts = _band_gutter_cuts(reading.column_boxes)
        rects: list["pymupdf.Rect"] = []
        lines: list[list[str]] = []
        prev_word: tuple | None = None
        for entry in selected:
            x0, y0, x1, y1, word, *_rest = entry
            rect = pymupdf.Rect(x0, y0, x1, y1)
            if prev_word is None or not _same_visual_line(prev_word, entry, cuts):
                rects.append(rect)
                lines.append([word])
            else:
                rects[-1] = rects[-1] | rect
                lines[-1].append(word)
            prev_word = entry
        text = "\n".join(" ".join(line_words) for line_words in lines)
        with self.lock:
            page = self.doc[pno]
            if int(page.rotation) % 360 == 0:
                return rects, text
            matrix = page.rotation_matrix
        return [rect * matrix for rect in rects], text

    def word_selection_at(
        self, pno: int, point: "pymupdf.Point"
    ) -> tuple[list["pymupdf.Rect"], str]:
        """Select the single word at ``point`` (display space), column-aware."""
        reading = self.reading(pno)
        words = reading.words
        if not words:
            return [], ""
        u_point = self.to_page_point(pno, point)
        index = _nearest_word(
            words, u_point, reading.columns, reading.upright, reading.column_boxes
        )
        if index is None:
            return [], ""
        return self._words_to_display_selection(pno, [words[index]], reading)

    def line_selection_at(
        self, pno: int, point: "pymupdf.Point"
    ) -> tuple[list["pymupdf.Rect"], str]:
        """Select the full reading-order line containing ``point`` (never crossing columns)."""
        reading = self.reading(pno)
        words = reading.words
        if not words:
            return [], ""
        u_point = self.to_page_point(pno, point)
        index = _nearest_word(
            words, u_point, reading.columns, reading.upright, reading.column_boxes
        )
        if index is None:
            return [], ""
        cuts = _band_gutter_cuts(reading.column_boxes)
        start_idx = index
        while start_idx > 0 and _same_visual_line(
            words[start_idx - 1], words[start_idx], cuts
        ):
            start_idx -= 1
        end_idx = index
        while end_idx + 1 < len(words) and _same_visual_line(
            words[end_idx], words[end_idx + 1], cuts
        ):
            end_idx += 1
        return self._words_to_display_selection(
            pno, words[start_idx : end_idx + 1], reading
        )

    def all_page_text_selection(self, pno: int) -> tuple[list["pymupdf.Rect"], str]:
        """Select every word on ``pno`` in multi-column reading order."""
        reading = self.reading(pno)
        if not reading.words:
            return [], ""
        return self._words_to_display_selection(pno, reading.words)

    def text_in_rects(self, pno: int, rects: Sequence["pymupdf.Rect"]) -> str:
        """Reading-order page text covered by display-space ``rects``."""
        if not rects:
            return ""
        words = self.words(pno)
        if not words:
            return ""
        picked: list[str] = []
        for x0, y0, x1, y1, word, *_rest in words:
            wrect = pymupdf.Rect(x0, y0, x1, y1)
            warea = wrect.get_area()
            if warea <= 0:
                continue
            center = pymupdf.Point((x0 + x1) / 2.0, (y0 + y1) / 2.0)
            for box in rects:
                if box.contains(center):
                    picked.append(word)
                    break
                overlap = wrect & box
                if not overlap.is_empty and overlap.get_area() >= 0.4 * warea:
                    picked.append(word)
                    break
        return " ".join(picked)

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
        rotate: int | None = None,
    ) -> int:
        """Insert a real FreeText annotation (``rect`` in display space) and return its xref."""
        with self.lock:
            page = self.doc[pno]
            page_rot = int(page.rotation) % 360
            annot_rot = page_rot if rotate is None else int(rotate) % 360
            page_rect = (
                pymupdf.Rect(rect) * page.derotation_matrix
                if page_rot
                else pymupdf.Rect(rect)
            )
            annot = page.add_freetext_annot(
                page_rect,
                text,
                fontsize=fontsize,
                fontname=fontname,
                text_color=color,
                fill_color=fill,
                border_width=0,
                rotate=annot_rot,
            )
            annot.set_info(title="Emberleaf")
            annot.update(rotate=annot_rot)
            self._touch(pno)
            return annot.xref

    def _markup_quads(
        self, page, rects: Sequence["pymupdf.Rect"]
    ) -> list["pymupdf.Quad"]:
        """Convert display-space rectangles into normalised unrotated quads. Lock held."""
        page_rot = int(page.rotation) % 360
        dm = page.derotation_matrix
        quads: list[pymupdf.Quad] = []
        for raw in rects:
            box = pymupdf.Rect(raw).normalize()
            if box.is_empty or box.width <= 0 or box.height <= 0:
                continue
            page_box = (box * dm).normalize() if page_rot else box
            if page_box.is_empty:
                continue
            quads.append(page_box.quad)
        if not quads:
            raise PdfError("No valid rectangles for markup annotation.")
        return quads

    def _finalise_markup(
        self, pno: int, annot, color: tuple[float, float, float], kind_label: str
    ) -> int:
        """Apply colour, visibility flags and appearance stream to a new markup. Lock held."""
        if annot is None:
            raise PdfError(f"Could not create {kind_label} annotation.")
        annot.set_colors(stroke=color)
        annot.set_info(title="Emberleaf")
        flags = (annot.flags | PRINT_FLAG) & ~(HIDDEN_FLAG | NO_VIEW_FLAG)
        annot.set_flags(flags)
        annot.update()
        self._touch(pno)
        return annot.xref

    def add_highlight(
        self,
        pno: int,
        rects: list["pymupdf.Rect"],
        color: tuple[float, float, float],
    ) -> int:
        """Insert a real Highlight annotation covering ``rects`` (display space); return its xref."""
        with self.lock:
            page = self.doc[pno]
            quads = self._markup_quads(page, rects)
            annot = page.add_highlight_annot(quads=quads)
            return self._finalise_markup(pno, annot, color, "highlight")

    def add_strikethrough(
        self,
        pno: int,
        rects: list["pymupdf.Rect"],
        color: tuple[float, float, float],
    ) -> int:
        """Insert a real StrikeOut annotation covering ``rects`` (display space); return its xref."""
        with self.lock:
            page = self.doc[pno]
            quads = self._markup_quads(page, rects)
            annot = page.add_strikeout_annot(quads=quads)
            return self._finalise_markup(pno, annot, color, "strikethrough")

    def add_strikeout(
        self,
        pno: int,
        rects: list["pymupdf.Rect"],
        color: tuple[float, float, float],
    ) -> int:
        return self.add_strikethrough(pno, rects, color)

    def add_underline(
        self,
        pno: int,
        rects: list["pymupdf.Rect"],
        color: tuple[float, float, float],
    ) -> int:
        """Insert a real Underline annotation covering ``rects`` (display space); return its xref."""
        with self.lock:
            page = self.doc[pno]
            quads = self._markup_quads(page, rects)
            annot = page.add_underline_annot(quads=quads)
            return self._finalise_markup(pno, annot, color, "underline")

    def add_squiggly(
        self,
        pno: int,
        rects: list["pymupdf.Rect"],
        color: tuple[float, float, float],
    ) -> int:
        """Insert a real Squiggly annotation covering ``rects`` (display space); return its xref."""
        with self.lock:
            page = self.doc[pno]
            quads = self._markup_quads(page, rects)
            annot = page.add_squiggly_annot(quads=quads)
            return self._finalise_markup(pno, annot, color, "squiggly")

    def add_redaction(
        self,
        pno: int,
        rect: "pymupdf.Rect",
        fill_color: tuple[float, float, float] = (0.0, 0.0, 0.0),
        overlay_text: str = "",
    ) -> int:
        """Insert a pending PDF Redact annotation covering ``rect`` (display space)."""
        with self.lock:
            page = self.doc[pno]
            page_rot = int(page.rotation) % 360
            page_rect = (
                pymupdf.Rect(rect) * page.derotation_matrix
                if page_rot
                else pymupdf.Rect(rect)
            )
            annot = page.add_redact_annot(
                page_rect,
                text=overlay_text or None,
                fill=fill_color,
                cross_out=True,
            )
            annot.set_info(title="Emberleaf")
            annot.update()
            self._touch(pno)
            return annot.xref

    def update_redaction(
        self,
        pno: int,
        xref: int,
        *,
        rect: "pymupdf.Rect | None" = None,
        fill_color: tuple[float, float, float] | None = None,
        overlay_text: str | None = None,
    ) -> bool:
        """Update geometry or fill colour of a pending Redact annotation."""
        with self.lock:
            page = self.doc[pno]
            page_rot = int(page.rotation) % 360
            for annot in page.annots():
                if annot.xref != xref or annot.type[1] != "Redact":
                    continue
                if rect is not None:
                    page_rect = (
                        pymupdf.Rect(rect) * page.derotation_matrix
                        if page_rot
                        else pymupdf.Rect(rect)
                    )
                    annot.set_rect(page_rect)
                if fill_color is not None:
                    annot.set_colors(fill=fill_color)
                if overlay_text is not None:
                    if overlay_text:
                        self.doc.xref_set_key(
                            annot.xref,
                            "OverlayText",
                            pymupdf.get_pdf_str(overlay_text),
                        )
                    else:
                        self.doc.xref_set_key(annot.xref, "OverlayText", "null")
                annot.update()
                self._touch(pno)
                return True
        return False

    def redact_annots(self, pno: int) -> list[RedactAnnot]:
        """Every pending Redact annotation on ``pno``, newest last. Cached per page."""
        cached = self._redact_annots.get(pno)
        if cached is not None:
            return cached
        found: list[RedactAnnot] = []
        with self.lock:
            if not (0 <= pno < self.doc.page_count):
                return []
            page = self.doc[pno]
            page_rot = int(page.rotation) % 360
            rm = page.rotation_matrix
            for annot in page.annots():
                if annot.type[1] != "Redact":
                    continue
                rect = pymupdf.Rect(annot.rect) * rm if page_rot else pymupdf.Rect(annot.rect)
                overlay_entry = self.doc.xref_get_key(annot.xref, "OverlayText")
                overlay_text = (
                    overlay_entry[1]
                    if overlay_entry and overlay_entry[0] == "string"
                    else ""
                )
                found.append(
                    RedactAnnot(
                        xref=annot.xref,
                        pno=pno,
                        rect=rect,
                        fill_color=_fill_rgb(annot.colors),
                        overlay_text=overlay_text,
                        content=annot.info.get("content", ""),
                    )
                )
        self._redact_annots[pno] = found
        return found

    def redact_annot_at(self, pno: int, point: "pymupdf.Point") -> RedactAnnot | None:
        """Topmost pending Redact annotation containing ``point``; later marks win."""
        for annot in reversed(self.redact_annots(pno)):
            if _rect_hits(annot.rect, point):
                return annot
        return None

    def find_redact_annot(self, pno: int, xref: int) -> RedactAnnot | None:
        return next((a for a in self.redact_annots(pno) if a.xref == xref), None)

    def pending_redaction_count(self, pno: int | None = None) -> int:
        """Count pending Redact annotations on ``pno`` or across the whole document."""
        if self.closed:
            return 0
        if pno is not None:
            return len(self.redact_annots(pno))
        return sum(len(self.redact_annots(index)) for index in range(self.page_count))

    def pages_with_redactions(self) -> list[int]:
        """Sorted list of 0-based page numbers that have pending Redact annotations."""
        if self.closed:
            return []
        return [index for index in range(self.page_count) if self.redact_annots(index)]

    def apply_redactions(self, pages: Sequence[int] | None = None) -> tuple[int, list[int]]:
        """Permanently apply pending Redact annotations, stripping underlying content.

        Strips underlying text, overlapping image pixels, covered vector graphics,
        links, and annotations inside each redaction area. Forces a full PDF rewrite
        with garbage collection on save so removed content cannot be recovered from
        previous incremental revisions.

        Returns ``(applied_count, affected_pages)``.
        """
        applied_total = 0
        affected_pages: list[int] = []
        with self.lock:
            targets = (
                list(range(self.doc.page_count))
                if pages is None
                else sorted({int(p) for p in pages if 0 <= int(p) < self.doc.page_count})
            )
            for pno in targets:
                page = self.doc[pno]
                pending = sum(1 for annot in page.annots() if annot.type[1] == "Redact")
                if pending == 0:
                    continue
                page.apply_redactions(
                    images=pymupdf.PDF_REDACT_IMAGE_PIXELS,
                    graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                    text=pymupdf.PDF_REDACT_TEXT_REMOVE,
                )
                applied_total += pending
                affected_pages.append(pno)
                self._touch(pno)
            if applied_total > 0:
                self._needs_full_rewrite = True
                self._must_purge_redactions = True
        return applied_total, affected_pages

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
            page_rot = int(page.rotation) % 360
            rm = page.rotation_matrix
            for annot in page.annots():
                if annot.type[1] != "FreeText":
                    continue
                da = self.doc.xref_get_key(annot.xref, "DA")
                fontname, fontsize, color = parse_da(da[1] if da and da[0] == "string" else "")
                rect = pymupdf.Rect(annot.rect) * rm if page_rot else pymupdf.Rect(annot.rect)
                annot_rot = annot.rotation if annot.rotation in (0, 90, 180, 270) else 0
                found.append(
                    TextAnnot(
                        xref=annot.xref,
                        pno=pno,
                        rect=rect,
                        text=annot.info.get("content", ""),
                        fontsize=fontsize,
                        fontname=fontname,
                        color=color,
                        rotation=annot_rot,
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

    def markup_annots(self, pno: int) -> list[MarkupAnnot]:
        """Every Highlight and StrikeOut annotation on a page, newest last. Cached per page."""
        cached = self._markup_annots.get(pno)
        if cached is not None:
            return cached
        found: list[MarkupAnnot] = []
        with self.lock:
            page = self.doc[pno]  # keep the page alive: annots are bound to it
            page_rot = int(page.rotation) % 360
            rm = page.rotation_matrix
            for annot in page.annots():
                kind = annot.type[1]
                if kind not in MARKUP_KINDS:
                    continue
                rect = pymupdf.Rect(annot.rect) * rm if page_rot else pymupdf.Rect(annot.rect)
                raw_rects = _markup_rects(annot)
                rects = tuple(r * rm for r in raw_rects) if page_rot else raw_rects
                found.append(
                    MarkupAnnot(
                        xref=annot.xref,
                        pno=pno,
                        kind=kind,
                        rect=rect,
                        rects=rects,
                        color=_stroke_rgb(annot.colors, kind),
                        content=annot.info.get("content", ""),
                    )
                )
        self._markup_annots[pno] = found
        return found

    def markup_annot_at(self, pno: int, point: "pymupdf.Point") -> MarkupAnnot | None:
        """Topmost Highlight or StrikeOut containing ``point``; later annotations win."""
        for annot in reversed(self.markup_annots(pno)):
            if any(_rect_hits(rect, point) for rect in annot.rects):
                return annot
        return None

    def find_markup_annot(self, pno: int, xref: int) -> MarkupAnnot | None:
        return next((a for a in self.markup_annots(pno) if a.xref == xref), None)

    def links(self, pno: int) -> list[PdfLink]:
        """Every navigable link annotation on a page, in display space. Cached per page."""
        cached = self._links.get(pno)
        if cached is not None:
            return cached
        found: list[PdfLink] = []
        with self.lock:
            page_count = self.doc.page_count
            if not (0 <= pno < page_count):
                return []
            page = self.doc[pno]
            try:
                raw_links = page.get_links()
            except Exception as exc:  # pragma: no cover - malformed link dicts
                log.debug("could not read links on page %s: %s", pno, exc)
                raw_links = []
            for raw in raw_links:
                raw_rect = raw.get("from")
                if raw_rect is None:
                    continue
                rect = pymupdf.Rect(raw_rect)
                if rect.is_empty:
                    continue
                kind = raw.get("kind")
                if kind == pymupdf.LINK_GOTO:
                    target = raw.get("page")
                    if not isinstance(target, int) or not (0 <= target < page_count):
                        continue
                    target_y = _resolve_target_y(self.doc, target, raw.get("to"))
                    found.append(
                        PdfLink(
                            pno=pno,
                            rect=rect,
                            kind="internal",
                            target_page=target,
                            target_y=target_y,
                        )
                    )
                elif kind == pymupdf.LINK_NAMED:
                    name = str(raw.get("nameddest") or raw.get("name") or "").strip()
                    target, target_y = _resolve_named_link(self.doc, pno, page_count, name)
                    if target is not None:
                        found.append(
                            PdfLink(
                                pno=pno,
                                rect=rect,
                                kind="internal",
                                target_page=target,
                                target_y=target_y,
                            )
                        )
                elif kind == pymupdf.LINK_URI:
                    uri = _normalise_link_uri(str(raw.get("uri") or ""))
                    if uri:
                        found.append(
                            PdfLink(
                                pno=pno,
                                rect=rect,
                                kind="external",
                                uri=uri,
                            )
                        )
        self._links[pno] = found
        return found

    def link_at(self, pno: int, point: "pymupdf.Point") -> PdfLink | None:
        """Topmost navigable PDF hyperlink containing ``point`` (display space)."""
        for link in reversed(self.links(pno)):
            if link.rect.contains(point):
                return link
        return None

    # -- interactive form fields --------------------------------------------

    def form_fields(self, pno: int) -> list[FormField]:
        """Every visible interactive AcroForm widget on ``pno``, in display space."""
        cached = self._form_fields.get(pno)
        if cached is not None:
            return cached
        found: list[FormField] = []
        with self.lock:
            page_count = self.doc.page_count
            if not (0 <= pno < page_count):
                return []
            page = self.doc[pno]  # keep the page alive: widgets are bound to it
            page_rot = int(page.rotation) % 360
            rm = page.rotation_matrix
            try:
                raw_widgets = list(page.widgets() or ())
            except Exception as exc:  # pragma: no cover - malformed AcroForm
                log.debug("could not read form widgets on page %s: %s", pno, exc)
                raw_widgets = []
            for widget in raw_widgets:
                kind = _FORM_WIDGET_TYPES.get(widget.field_type)
                if kind is None:
                    continue
                if widget.field_display in (1, 3):
                    continue
                raw_rect = pymupdf.Rect(widget.rect)
                if raw_rect.is_empty:
                    continue
                rect = raw_rect * rm if page_rot else raw_rect
                flags = int(widget.field_flags or 0)
                on_state = _widget_on_state(widget) if kind in ("checkbox", "radio") else ""
                raw_val = widget.field_value
                if kind in ("checkbox", "radio"):
                    if raw_val in (None, False, "", "Off"):
                        value = "Off"
                    elif raw_val is True:
                        value = on_state
                    else:
                        value = str(raw_val)
                elif kind == "text":
                    value = (
                        ""
                        if raw_val is None
                        else str(raw_val).replace("\r\n", "\n").replace("\r", "\n")
                    )
                else:
                    if isinstance(raw_val, list):
                        value = str(raw_val[0]) if raw_val else ""
                    else:
                        value = "" if raw_val is None else str(raw_val)
                choices = (
                    _widget_choices(widget.choice_values)
                    if kind in ("combobox", "listbox")
                    else ()
                )
                color = _widget_rgb(widget.text_color, default=(0.0, 0.0, 0.0)) or (
                    0.0,
                    0.0,
                    0.0,
                )
                fill_color = _widget_rgb(widget.fill_color, default=None)
                rb_parent = int(widget.rb_parent) if widget.rb_parent else None
                found.append(
                    FormField(
                        xref=int(widget.xref),
                        pno=pno,
                        kind=kind,
                        name=str(widget.field_name or ""),
                        rect=rect,
                        value=value,
                        label=str(widget.field_label or "").strip(),
                        on_state=on_state,
                        choices=choices,
                        flags=flags,
                        fontsize=float(widget.text_fontsize or 0.0),
                        fontname=_widget_fontname(widget.text_font),
                        color=color,
                        fill_color=fill_color,
                        maxlen=max(int(widget.text_maxlen or 0), 0),
                        rb_parent=rb_parent,
                        read_only=bool(flags & pymupdf.PDF_FIELD_IS_READ_ONLY),
                        multiline=kind == "text" and bool(flags & pymupdf.PDF_TX_FIELD_IS_MULTILINE),
                        password=kind == "text" and bool(flags & pymupdf.PDF_TX_FIELD_IS_PASSWORD),
                        editable=kind == "combobox" and bool(flags & pymupdf.PDF_CH_FIELD_IS_EDIT),
                        no_toggle_off=kind == "radio"
                        and bool(flags & pymupdf.PDF_BTN_FIELD_IS_NO_TOGGLE_TO_OFF),
                    )
                )
        self._form_fields[pno] = found
        return found

    def form_field_at(self, pno: int, point: "pymupdf.Point") -> FormField | None:
        """Topmost interactive form field containing ``point`` (display space)."""
        for field in reversed(self.form_fields(pno)):
            if field.rect.contains(point):
                return field
        return None

    def find_form_field(self, pno: int, xref: int) -> FormField | None:
        """Look up one form field by page index and widget xref."""
        return next((f for f in self.form_fields(pno) if f.xref == xref), None)

    def _same_radio_group(self, a: FormField, b: FormField) -> bool:
        if a.kind != "radio" or b.kind != "radio":
            return False
        if a.rb_parent is not None and b.rb_parent is not None:
            return a.rb_parent == b.rb_parent
        return bool(a.name) and a.name == b.name

    def radio_group_active(self, pno: int, xref: int) -> FormField | None:
        """Return the currently selected radio button in ``(pno, xref)``'s group, if any."""
        target = self.find_form_field(pno, xref)
        if target is None or target.kind != "radio":
            return None
        for candidate in self.form_fields(pno):
            if self._same_radio_group(target, candidate) and candidate.is_checked:
                return candidate
        page_count = self.page_count
        for other_pno in range(page_count):
            if other_pno == pno:
                continue
            for candidate in self.form_fields(other_pno):
                if self._same_radio_group(target, candidate) and candidate.is_checked:
                    return candidate
        return None

    def set_form_field_value(self, pno: int, xref: int, value: str | bool) -> list[int]:
        """Update an interactive form widget's value and rebuild its appearance.

        Returns the sorted list of page numbers affected (more than ``[pno]`` when a
        radio group or shared field spans pages), or ``[]`` if the widget was not found
        or is read-only.
        """
        with self.lock:
            page_count = self.doc.page_count
            if not (0 <= pno < page_count):
                return []
            page = self.doc[pno]  # keep the page alive while updating its widget
            target = next((w for w in (page.widgets() or ()) if w.xref == xref), None)
            if target is None:
                return []
            kind = _FORM_WIDGET_TYPES.get(target.field_type)
            if kind is None:
                return []
            flags = int(target.field_flags or 0)
            if flags & pymupdf.PDF_FIELD_IS_READ_ONLY:
                return []

            owner = _field_owner_xref(self.doc, xref)
            rb_parent = int(target.rb_parent) if target.rb_parent else None
            field_name = str(target.field_name or "")
            affected: set[int] = {pno}

            # Identify sibling pages sharing the same radio group or terminal field.
            sibling_widgets: list[tuple[int, int]] = []
            if kind == "radio" or owner != xref:
                for other_pno in range(page_count):
                    other_page = self.doc[other_pno]
                    for other in other_page.widgets() or ():
                        if other_pno == pno and other.xref == xref:
                            continue
                        same_group = False
                        if kind == "radio" and other.field_type == pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON:
                            other_parent = int(other.rb_parent) if other.rb_parent else None
                            if rb_parent is not None and other_parent is not None:
                                same_group = other_parent == rb_parent
                            elif field_name and str(other.field_name or "") == field_name:
                                same_group = True
                        elif owner != xref and _field_owner_xref(self.doc, other.xref) == owner:
                            same_group = True
                        if same_group:
                            affected.add(other_pno)
                            sibling_widgets.append((other_pno, int(other.xref)))

            if kind == "checkbox":
                if value in (False, None, "", "Off"):
                    target.field_value = False
                else:
                    on_state = _widget_on_state(target)
                    target.field_value = on_state if value is True else str(value)
                target.update()
            elif kind == "radio":
                if value in (False, None, "", "Off"):
                    # PyMuPDF only clears the radio group when setting False on the
                    # currently active button; clear any active sibling as well.
                    if target.field_value not in (None, False, "", "Off"):
                        target.field_value = False
                        target.update()
                    for sib_pno, sib_xref in sibling_widgets:
                        sib_page = self.doc[sib_pno]
                        sib = next(
                            (w for w in (sib_page.widgets() or ()) if w.xref == sib_xref), None
                        )
                        if sib is not None and sib.field_value not in (None, False, "", "Off"):
                            sib.field_value = False
                            sib.update()
                    if rb_parent is not None:
                        self.doc.xref_set_key(rb_parent, "V", "/Off")
                else:
                    on_state = _widget_on_state(target)
                    desired = on_state if value is True else str(value)
                    target.field_value = desired
                    target.update()
                    # For non-parented radio groups sharing a field name, clear siblings.
                    if rb_parent is None:
                        for sib_pno, sib_xref in sibling_widgets:
                            sib_page = self.doc[sib_pno]
                            sib = next(
                                (w for w in (sib_page.widgets() or ()) if w.xref == sib_xref), None
                            )
                            if sib is not None and sib.field_value not in (None, False, "", "Off"):
                                sib.field_value = False
                                sib.update()
            else:
                text_val = "" if value is None else str(value)
                if kind == "text":
                    text_val = text_val.replace("\r\n", "\n").replace("\r", "\n")
                    maxlen = int(target.text_maxlen or 0)
                    if maxlen > 0:
                        text_val = text_val[:maxlen]
                if text_val == "":
                    # PyMuPDF skips writing /V when field_value is empty; clear /V (and
                    # /I for choice fields) on the terminal field before regenerating /AP.
                    target.field_value = ""
                    self.doc.xref_set_key(owner, "V", "()")
                    if owner != xref and self.doc.xref_get_key(xref, "V")[0] != "null":
                        self.doc.xref_set_key(xref, "V", "()")
                    if kind in ("combobox", "listbox"):
                        self.doc.xref_set_key(owner, "I", "null")
                    target.update()
                else:
                    target.field_value = text_val
                    target.update()
                # Refresh mirrored widgets that share the same terminal field.
                for sib_pno, sib_xref in sibling_widgets:
                    sib_page = self.doc[sib_pno]
                    sib = next(
                        (w for w in (sib_page.widgets() or ()) if w.xref == sib_xref), None
                    )
                    if sib is not None:
                        sib.field_value = text_val
                        sib.update()

            ordered = sorted(affected)
            for affected_pno in ordered:
                self._touch(affected_pno)
            return ordered

    def update_markup(
        self,
        pno: int,
        xref: int,
        color: tuple[float, float, float] | None = None,
    ) -> bool:
        """Change a Highlight or StrikeOut's colour in place and rebuild its appearance."""
        if color is None:
            return False
        with self.lock:
            page = self.doc[pno]
            target = next((a for a in page.annots() if a.xref == xref), None)
            if target is None or target.type[1] not in MARKUP_KINDS:
                return False
            target.set_colors(stroke=color)
            target.update()
            self._touch(pno)
        return True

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
            page_rot = int(page.rotation) % 360
            page_rect = new_rect * page.derotation_matrix if page_rot else new_rect
            target.set_rect(page_rect)
            if text is not None:
                target.set_info(content=new_text)
            annot_rot = target.rotation if target.rotation in (0, 90, 180, 270) else 0
            target.update(
                fontsize=new_size,
                fontname=new_font,
                text_color=new_color,
                rotate=annot_rot,
            )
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

    # -- every other kind of annotation ---------------------------------------

    def annotations(self, pno: int) -> list[AnnotInfo]:
        """Every pickable annotation on a page, bottom first. Cached per page."""
        cached = self._annots.get(pno)
        if cached is not None:
            return cached
        found: list[AnnotInfo] = []
        with self.lock:
            page = self.doc[pno]
            for annot in page.annots():
                kind = annot.type[1]
                if kind in _UNPICKABLE:
                    continue
                colors = annot.colors or {}
                stroke = colors.get("stroke") or colors.get("fill")
                info = annot.info or {}
                found.append(
                    AnnotInfo(
                        xref=annot.xref,
                        pno=pno,
                        kind=kind,
                        rect=pymupdf.Rect(annot.rect),
                        color=tuple(stroke[:3]) if stroke and len(stroke) >= 3 else None,
                        content=info.get("content", "") or "",
                        author=info.get("title", "") or "",
                        opacity=annot.opacity if annot.opacity >= 0 else 1.0,
                        strokes=_strokes(annot) if kind in _STROKED else (),
                    )
                )
        self._annots[pno] = found
        return found

    def annot_at(self, pno: int, point: "pymupdf.Point", slop: float = 3.0) -> AnnotInfo | None:
        """The topmost annotation under ``point`` (within ``slop`` points of it)."""
        for annot in reversed(self.annotations(pno)):
            if annot.strokes:
                reach = max(slop, 4.0)
                if any(
                    _segment_distance(point, a, b) <= reach
                    for stroke in annot.strokes
                    for a, b in zip(stroke, stroke[1:])
                ):
                    return annot
                continue
            near = pymupdf.Rect(annot.rect)
            near.x0 -= slop
            near.y0 -= slop
            near.x1 += slop
            near.y1 += slop
            if near.contains(point):
                return annot
        return None

    def find_annot(self, pno: int, xref: int) -> AnnotInfo | None:
        return next((a for a in self.annotations(pno) if a.xref == xref), None)

    def all_annotations(self) -> list[AnnotInfo]:
        """Every pickable annotation in the document, page by page."""
        found: list[AnnotInfo] = []
        for pno in range(self.page_count):
            found.extend(self.annotations(pno))
        return found

    def _finish(self, pno: int, annot, opacity: float | None = None) -> int:
        """Common tail of every ``add_*``: author, opacity, appearance. Lock held."""
        annot.set_info(title="Emberleaf")
        if opacity is not None and opacity < 1.0:
            annot.set_opacity(max(0.05, float(opacity)))
        annot.update()
        self._touch(pno)
        return annot.xref

    def add_text_markup(
        self,
        pno: int,
        kind: str,
        rects: list["pymupdf.Rect"],
        color: tuple[float, float, float],
    ) -> int:
        """Underline or squiggly-underline text: ``kind`` is ``underline`` or ``squiggly``."""
        with self.lock:
            page = self.doc[pno]
            quads = self._markup_quads(page, rects)
            if kind == "squiggly":
                annot = page.add_squiggly_annot(quads=quads)
            elif kind == "underline":
                annot = page.add_underline_annot(quads=quads)
            else:
                raise ValueError(f"unknown text markup {kind!r}")
            return self._finalise_markup(pno, annot, color, kind)

    def add_shape(
        self,
        pno: int,
        kind: str,
        rect: "pymupdf.Rect",
        color: tuple[float, float, float],
        width: float = 1.5,
        fill: tuple[float, float, float] | None = None,
        opacity: float = 1.0,
    ) -> int:
        """A rectangle (``kind="rect"``) or ellipse (``"ellipse"``) annotation.

        ``rect`` is the outside of the stroke, as dragged out; MuPDF adds half the
        border width around the rectangle it is given, so that is taken off first.
        """
        half = max(0.25, float(width)) / 2.0
        inner = pymupdf.Rect(rect)
        if inner.width > 2 * half and inner.height > 2 * half:
            inner = pymupdf.Rect(inner.x0 + half, inner.y0 + half, inner.x1 - half, inner.y1 - half)
        with self.lock:
            page = self.doc[pno]
            if int(page.rotation) % 360:
                inner = inner * page.derotation_matrix
            if kind == "ellipse":
                annot = page.add_circle_annot(inner)
            elif kind == "rect":
                annot = page.add_rect_annot(inner)
            else:
                raise ValueError(f"unknown shape {kind!r}")
            annot.set_colors(stroke=color, fill=fill)
            annot.set_border(width=max(0.25, float(width)))
            return self._finish(pno, annot, opacity)

    def add_line(
        self,
        pno: int,
        start: "pymupdf.Point",
        end: "pymupdf.Point",
        color: tuple[float, float, float],
        width: float = 1.5,
        arrow: bool = False,
        opacity: float = 1.0,
    ) -> int:
        """A straight line, with an open arrowhead at ``end`` when ``arrow`` is set."""
        with self.lock:
            page = self.doc[pno]
            p1, p2 = pymupdf.Point(start), pymupdf.Point(end)
            if int(page.rotation) % 360:
                dm = page.derotation_matrix
                p1, p2 = p1 * dm, p2 * dm
            annot = page.add_line_annot(p1, p2)
            annot.set_colors(stroke=color, fill=color if arrow else None)
            annot.set_border(width=max(0.25, float(width)))
            if arrow:
                annot.set_line_ends(pymupdf.PDF_ANNOT_LE_NONE, pymupdf.PDF_ANNOT_LE_CLOSED_ARROW)
            return self._finish(pno, annot, opacity)

    def add_ink(
        self,
        pno: int,
        strokes: list[list[tuple[float, float]]],
        color: tuple[float, float, float],
        width: float = 2.0,
        opacity: float = 1.0,
    ) -> int:
        """Freehand drawing: one or more strokes, each a list of points."""
        usable = [[(float(x), float(y)) for x, y in stroke] for stroke in strokes if len(stroke) >= 2]
        if not usable:
            raise ValueError("an ink annotation needs a stroke of at least two points")
        with self.lock:
            page = self.doc[pno]
            if int(page.rotation) % 360:
                dm = page.derotation_matrix
                usable = [
                    [((p := pymupdf.Point(x, y) * dm).x, p.y) for x, y in stroke]
                    for stroke in usable
                ]
            annot = page.add_ink_annot(usable)
            annot.set_colors(stroke=color)
            annot.set_border(width=max(0.25, float(width)))
            return self._finish(pno, annot, opacity)

    def add_note(
        self,
        pno: int,
        point: "pymupdf.Point",
        text: str,
        color: tuple[float, float, float] = (1.0, 0.82, 0.25),
    ) -> int:
        """A sticky note: an icon on the page whose text opens in a pop-up."""
        with self.lock:
            page = self.doc[pno]
            pt = pymupdf.Point(point)
            if int(page.rotation) % 360:
                pt = pt * page.derotation_matrix
            annot = page.add_text_annot(pt, text, icon="Note")
            annot.set_colors(stroke=color)
            return self._finish(pno, annot)

    def add_stamp(self, pno: int, rect: "pymupdf.Rect", stamp: int | bytes) -> int:
        """A rubber stamp: one of :data:`STAMPS` by number, or a picture's bytes.

        A picture stamp (a signature, a logo) is fitted inside ``rect`` keeping its
        proportions, and stays an annotation, so it can be moved, resized or deleted.
        """
        with self.lock:
            page = self.doc[pno]
            target = pymupdf.Rect(rect)
            if int(page.rotation) % 360:
                target = target * page.derotation_matrix
            annot = page.add_stamp_annot(target, stamp=stamp)
            annot.set_info(title="Emberleaf")
            self._touch(pno)
            return annot.xref

    def set_annot_rect(self, pno: int, xref: int, rect: "pymupdf.Rect") -> bool:
        """Move or resize an annotation whose rectangle is all there is to it."""
        with self.lock:
            page = self.doc[pno]
            annot = page.load_annot(xref)
            if annot is None:
                return False
            target = pymupdf.Rect(rect)
            if int(page.rotation) % 360:
                target = target * page.derotation_matrix
            if annot.type[1] in ("Square", "Circle"):
                # Their rectangle includes half the border, which regenerating the
                # appearance adds back on: take it off first, or every move would
                # grow the shape by a border's width.
                delta = annot.rect_delta or (0, 0, 0, 0)
                target = pymupdf.Rect(
                    target.x0 + delta[0],
                    target.y0 + delta[1],
                    target.x1 + delta[2],
                    target.y1 + delta[3],
                )
            annot.set_rect(target)
            if annot.type[1] != "Stamp":
                # A stamp keeps the picture or lettering it was made with; regenerating
                # its appearance would replace a picture with MuPDF's default.
                annot.update()
            self._touch(pno)
            return True

    def set_annot_style(
        self,
        pno: int,
        xref: int,
        color: tuple[float, float, float] | None = None,
        opacity: float | None = None,
        content: str | None = None,
    ) -> bool:
        """Recolour an annotation, change its opacity, or its note text."""
        with self.lock:
            page = self.doc[pno]
            annot = page.load_annot(xref)
            if annot is None:
                return False
            kind = annot.type[1]
            if color is not None and kind not in ("Stamp", "FreeText"):
                fill = (annot.colors or {}).get("fill")
                annot.set_colors(stroke=color, fill=color if fill else None)
            if opacity is not None:
                annot.set_opacity(max(0.05, min(1.0, float(opacity))))
            if content is not None:
                annot.set_info(content=content)
            if kind != "Stamp":
                annot.update()
            self._touch(pno)
            return True

    # -- form fields ------------------------------------------------------------

    @property
    def has_forms(self) -> bool:
        with self.lock:
            return bool(self.doc.is_form_pdf)

    def all_form_fields(self) -> list[FormField]:
        found: list[FormField] = []
        for pno in range(self.page_count):
            found.extend(self.form_fields(pno))
        return found

    def field_at(self, pno: int, point: "pymupdf.Point") -> FormField | None:
        for field in reversed(self.form_fields(pno)):
            if field.rect.contains(point):
                return field
        return None

    def set_field_value(self, pno: int, xref: int, value: str | bool) -> bool:
        """Fill one field. Check boxes and radio buttons take ``True``/``False``."""
        with self.lock:
            page = self.doc[pno]
            widget = next((w for w in page.widgets() if w.xref == xref), None)
            if widget is None:
                return False
            if widget.field_flags & 1:
                raise PdfError(f"The field {widget.field_name!r} is read-only.")
            kind = FIELD_KINDS.get(widget.field_type)
            if kind in ("checkbox", "radio"):
                on = value if isinstance(value, bool) else str(value) not in ("", "Off", "False", "0")
                widget.field_value = (widget.on_state() or True) if on else "Off"
            else:
                if str(value) == "":
                    # PyMuPDF skips an empty value, so clear it in the field itself.
                    _clear_field_value(self.doc, widget)
                widget.field_value = str(value)
            widget.update()
            self._touch(pno)
            # Radio buttons switch their siblings off, which can live on other pages.
            if kind == "radio":
                self._fields.clear()
            return True

    def reset_form(self) -> None:
        with self.lock:
            for page in self.doc:
                for widget in list(page.widgets()):
                    if widget.field_flags & 1:  # read-only fields keep their value
                        continue
                    kind = widget.field_type
                    if kind in (pymupdf.PDF_WIDGET_TYPE_CHECKBOX, pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON):
                        widget.field_value = False
                    elif kind in (pymupdf.PDF_WIDGET_TYPE_TEXT, pymupdf.PDF_WIDGET_TYPE_COMBOBOX):
                        _clear_field_value(self.doc, widget)
                        widget.field_value = ""
                    elif kind == pymupdf.PDF_WIDGET_TYPE_LISTBOX:
                        widget.field_value = []
                    else:
                        continue
                    try:
                        widget.update()
                    except Exception:  # pragma: no cover - odd widgets are skipped
                        pass
            self._fields.clear()
            self._touch_all()

    # -- whole-document edits -----------------------------------------------------

    def snapshot(self) -> bytes:
        """The whole document as bytes, object numbers kept, for undo."""
        with self.lock:
            return self.doc.tobytes(garbage=0, encryption=pymupdf.PDF_ENCRYPT_KEEP)

    def restore(self, data: bytes) -> None:
        """Replace the document with a :meth:`snapshot`, as undo and redo do."""
        with self.lock:
            fresh = pymupdf.open("pdf", data)
            if fresh.needs_pass and not fresh.authenticate(self.password):
                fresh.close()
                raise PdfError("Could not reopen the document's snapshot.")
            old = self.doc
            self.doc = fresh
            self.from_memory = True
            try:
                old.close()
            except Exception:  # pragma: no cover - already closed
                pass
            self._touch_all()

    def apply(self, operation):
        """Run ``operation(document)`` under the lock, then forget every cached page.

        Used for edits that change the page list or touch many pages at once. Returns
        whatever ``operation`` returns; an :class:`~emberleaf.ops.OpsError` becomes a
        :class:`PdfError` with the same message.
        """
        with self.lock:
            try:
                result = operation(self.doc)
            except ops.OpsError as exc:
                raise PdfError(str(exc)) from exc
            finally:
                self._touch_all()
        return result

    @property
    def metadata(self) -> _MetadataProxy:
        with self.lock:
            raw = self.doc.metadata or {}
            structured = DocumentMetadata(
                title=str(raw.get("title") or ""),
                author=str(raw.get("author") or ""),
                subject=str(raw.get("subject") or ""),
                keywords=str(raw.get("keywords") or ""),
            )
            return _MetadataProxy(ops.get_metadata(self.doc), structured)

    @property
    def is_encrypted(self) -> bool:
        with self.lock:
            return bool(self.doc.is_encrypted) or bool(self.password)

    def _touch(self, pno: int) -> None:
        self.dirty = True
        self._readings.pop(pno, None)
        self._display_columns.pop(pno, None)
        self._text_annots.pop(pno, None)
        self._annots.pop(pno, None)
        self._fields.pop(pno, None)
        self._markup_annots.pop(pno, None)
        self._redact_annots.pop(pno, None)
        self._links.pop(pno, None)
        self._form_fields.pop(pno, None)
        self._blocks.pop(pno, None)
        self.search_cache.pop(pno, None)

    def _clear_caches(self) -> None:
        self._readings.clear()
        self._display_columns.clear()
        self._text_annots.clear()
        self._annots.clear()
        self._fields.clear()
        self._markup_annots.clear()
        self._redact_annots.clear()
        self._links.clear()
        self._form_fields.clear()
        self._blocks.clear()
        self.search_cache.clear()

    def _touch_all(self) -> None:
        """Invalidate every per-page cache after a structural page edit."""
        self.dirty = True
        self._needs_full_rewrite = True
        self._clear_caches()

    # -- page organisation (reorder, insert, delete, extract) ---------------

    def reorder_pages(self, new_order: Sequence[int]) -> bool:
        """Reorder all pages according to ``new_order`` (a permutation of ``0..N-1``).

        Returns ``True`` when the page order actually changed.
        """
        with self.lock:
            count = self.doc.page_count
            order = [int(index) for index in new_order]
            if len(order) != count or sorted(order) != list(range(count)):
                raise ValueError(
                    f"new_order must be a permutation of 0..{count - 1}, got {order}"
                )
            if order == list(range(count)):
                return False
            self.doc.select(order)
            self._touch_all()
            return True

    def move_pages(self, pages: Sequence[int], target_index: int) -> tuple[bool, list[int]]:
        """Move ``pages`` (0-based indices) to insertion gap ``target_index`` (``0..N``).

        Returns ``(changed, new_indices)`` where ``new_indices`` are the moved pages'
        resulting 0-based positions.
        """
        with self.lock:
            count = self.doc.page_count
            moving = sorted({int(p) for p in pages})
            if not moving:
                return False, []
            if any(p < 0 or p >= count for p in moving):
                raise ValueError(f"Page index out of range 0..{count - 1}: {moving}")
            gap = max(0, min(int(target_index), count))
            moving_set = set(moving)
            remaining = [i for i in range(count) if i not in moving_set]
            before_count = sum(1 for p in moving if p < gap)
            insert_at = gap - before_count
            new_order = remaining[:insert_at] + moving + remaining[insert_at:]
            new_indices = list(range(insert_at, insert_at + len(moving)))
            if new_order == list(range(count)):
                return False, new_indices
            self.doc.select(new_order)
            self._touch_all()
            return True, new_indices

    def insert_blank_page(
        self,
        index: int | None = None,
        width: float | None = None,
        height: float | None = None,
    ) -> int:
        """Insert a blank page at ``index`` (or append when ``None``).

        When ``width`` or ``height`` is omitted, the dimensions match an adjacent
        page in the document (or Letter size if the document is empty).
        Returns the 0-based index of the inserted page.
        """
        with self.lock:
            count = self.doc.page_count
            pos = count if index is None else max(0, min(int(index), count))
            if width is None or height is None:
                if count > 0:
                    ref_index = min(pos, count - 1) if pos < count else count - 1
                    ref_rect = self.doc[ref_index].rect
                    default_w, default_h = float(ref_rect.width), float(ref_rect.height)
                else:
                    default_w, default_h = 612.0, 792.0
                w = default_w if width is None else float(width)
                h = default_h if height is None else float(height)
            else:
                w, h = float(width), float(height)
            if w <= 0 or h <= 0:
                raise ValueError(f"Blank page dimensions must be positive, got ({w}, {h})")
            self.doc.new_page(pno=pos, width=w, height=h)
            self._touch_all()
            return pos

    def insert_pdf_pages(
        self,
        source: "PdfDocument | str | Path",
        *,
        start_at: int | None = None,
        from_page: int = 0,
        to_page: int = -1,
        pages: Sequence[int] | None = None,
        password: str | None = None,
    ) -> tuple[int, int]:
        """Insert pages from another PDF into this document at ``start_at``.

        Either ``pages`` (an explicit sequence of 0-based page numbers in ``source``)
        or ``from_page``/``to_page`` (inclusive bounds; ``-1`` = last page) selects
        which pages to import. Returns ``(insert_pos, inserted_count)``.
        """
        opened_locally: pymupdf.Document | None = None
        if isinstance(source, PdfDocument):
            if source is self:
                # PyMuPDF forbids inserting a document directly into itself; copy
                # through an in-memory buffer so self-import still works cleanly.
                with self.lock:
                    raw = self.doc.tobytes()
                opened_locally = pymupdf.open(stream=raw, filetype="pdf")
                src_doc = opened_locally
            else:
                src_doc = source.doc
        else:
            src_path = Path(source).expanduser().resolve()
            if not src_path.is_file():
                raise PdfError(f"No such file: {src_path}")
            try:
                opened_locally = pymupdf.open(str(src_path))
            except Exception as exc:
                raise PdfError(str(exc)) from exc
            if opened_locally.needs_pass:
                if password is None:
                    opened_locally.close()
                    raise PdfPasswordRequired(
                        "This PDF is password protected.", wrong_password=False
                    )
                if not opened_locally.authenticate(password):
                    opened_locally.close()
                    raise PdfPasswordRequired("Incorrect password.", wrong_password=True)
            src_doc = opened_locally

        try:
            src_lock = source.lock if isinstance(source, PdfDocument) and source is not self else None
            if src_lock is not None:
                src_lock.acquire()
            try:
                with self.lock:
                    src_count = src_doc.page_count
                    if src_count <= 0:
                        raise PdfError("Source PDF has no pages.")
                    if pages is not None:
                        selected = [int(p) for p in pages]
                        if not selected:
                            raise ValueError("No pages selected to insert.")
                        if any(p < 0 or p >= src_count for p in selected):
                            raise ValueError(
                                f"Source page index out of range 0..{src_count - 1}: {selected}"
                            )
                        runs = _contiguous_runs(selected)
                    else:
                        first = int(from_page)
                        last = src_count - 1 if int(to_page) < 0 else int(to_page)
                        if first < 0 or last >= src_count or first > last:
                            raise ValueError(
                                f"Invalid page range {first}..{last} for {src_count}-page PDF."
                            )
                        runs = [(first, last)]

                    count = self.doc.page_count
                    pos = count if start_at is None else max(0, min(int(start_at), count))
                    cursor = pos
                    total_inserted = 0
                    for run_start, run_end in runs:
                        self.doc.insert_pdf(
                            src_doc,
                            from_page=run_start,
                            to_page=run_end,
                            start_at=cursor,
                        )
                        added = run_end - run_start + 1
                        cursor += added
                        total_inserted += added
                    self._touch_all()
                    return pos, total_inserted
            finally:
                if src_lock is not None:
                    src_lock.release()
        except PdfError:
            raise
        except ValueError:
            raise
        except Exception as exc:
            raise PdfError(str(exc)) from exc
        finally:
            if opened_locally is not None:
                try:
                    opened_locally.close()
                except Exception:  # pragma: no cover - defensive
                    pass

    def delete_pages(self, pages: Sequence[int]) -> list[int]:
        """Delete the specified 0-based ``pages``, keeping at least one page.

        Returns the sorted list of deleted 0-based indices.
        """
        with self.lock:
            count = self.doc.page_count
            targets = sorted({int(p) for p in pages})
            if not targets:
                return []
            if any(p < 0 or p >= count for p in targets):
                raise ValueError(f"Page index out of range 0..{count - 1}: {targets}")
            if len(targets) >= count:
                raise PdfError("Cannot delete all pages from a document.")
            self.doc.delete_pages(targets)
            self._touch_all()
            return targets

    def extract_pages(self, pages: Sequence[int], destination: str | Path) -> int:
        """Write the specified 0-based ``pages`` into a new PDF at ``destination``.

        Does not modify this document or mark it dirty. Refuses to overwrite the
        currently open file. Returns the number of pages written.
        """
        target = Path(destination).expanduser().resolve()
        if self.path is not None and target == self.path:
            raise PdfError("Cannot overwrite the currently open PDF when extracting pages.")
        selected = [int(p) for p in pages]
        if not selected:
            raise ValueError("Select at least one page to extract.")
        with self.lock:
            count = self.doc.page_count
            if any(p < 0 or p >= count for p in selected):
                raise ValueError(f"Page index out of range 0..{count - 1}: {selected}")
            runs = _contiguous_runs(selected)
            out = pymupdf.open()
            try:
                for run_start, run_end in runs:
                    out.insert_pdf(self.doc, from_page=run_start, to_page=run_end)
                out.save(str(target), garbage=3, deflate=True)
            except Exception as exc:
                raise PdfError(str(exc)) from exc
            finally:
                out.close()
        return len(selected)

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

    # -- XFA forms & embedded attachments -----------------------------------

    @property
    def has_xfa(self) -> bool:
        """Return ``True`` if this PDF contains an ``/AcroForm /XFA`` form."""
        with self.lock:
            if self.doc.is_closed:
                return False
            return bool(detect_xfa_packets(self.doc))

    @property
    def is_dynamic_xfa(self) -> bool:
        """Return ``True`` if this PDF is a Dynamic XFA form (e.g. FDA eSTAR)."""
        with self.lock:
            if self.doc.is_closed:
                return False
            return is_dynamic_xfa_pdf(self.doc)

    def xfa(self) -> XfaDocument | None:
        """Parse and cache the document's XFA template and datasets."""
        with self.lock:
            if self.doc.is_closed:
                return None
            if not self._xfa_loaded:
                self._xfa_doc = XfaDocument.from_pdf(self.doc)
                self._xfa_loaded = True
            return self._xfa_doc

    def set_xfa_field_value(self, data_path: DataPath, value: str) -> bool:
        """Update one XFA field value and write the datasets XML into memory."""
        with self.lock:
            xfa_doc = self.xfa()
            if xfa_doc is None:
                return False
            if not xfa_doc.set_value(data_path, value):
                return False
            xfa_doc.apply_to_pdf(self.doc)
            self.dirty = True
            return True

    def add_xfa_instance(self, group_data_path: DataPath) -> int:
        """Append a repeating XFA subform instance and update the PDF stream."""
        with self.lock:
            xfa_doc = self.xfa()
            if xfa_doc is None:
                return -1
            idx = xfa_doc.add_instance(group_data_path)
            if idx >= 0:
                xfa_doc.apply_to_pdf(self.doc)
                self.dirty = True
            return idx

    def remove_xfa_instance(self, group_data_path: DataPath) -> bool:
        """Remove a repeating XFA subform instance and update the PDF stream."""
        with self.lock:
            xfa_doc = self.xfa()
            if xfa_doc is None:
                return False
            if not xfa_doc.remove_instance(group_data_path):
                return False
            xfa_doc.apply_to_pdf(self.doc)
            self.dirty = True
            return True

    def export_xfa_data(self) -> bytes:
        """Export the current XFA ``datasets`` XML as UTF-8 bytes."""
        with self.lock:
            xfa_doc = self.xfa()
            if xfa_doc is None:
                raise PdfError("Document does not contain an XFA form.")
            return xfa_doc.export_data_xml()

    def import_xfa_data(self, xml_bytes: bytes) -> int:
        """Import XFA ``datasets`` XML into the form and mark the PDF dirty."""
        with self.lock:
            xfa_doc = self.xfa()
            if xfa_doc is None:
                raise PdfError("Document does not contain an XFA form.")
            count = xfa_doc.import_data_xml(xml_bytes)
            xfa_doc.apply_to_pdf(self.doc)
            self.dirty = True
            return count

    def embedded_files(self) -> list[dict[str, object]]:
        """List files embedded inside the PDF (e.g. eSTAR attachments)."""
        with self.lock:
            if self.doc.is_closed:
                return []
            out: list[dict[str, object]] = []
            for name in self.doc.embfile_names():
                info = self.doc.embfile_info(name) or {}
                out.append(
                    {
                        "name": name,
                        "filename": info.get("filename", name),
                        "size": info.get("size", 0),
                        "desc": info.get("desc", ""),
                    }
                )
            return out

    def add_embedded_file(
        self, name: str, data: bytes, description: str = ""
    ) -> str:
        """Embed a file inside the PDF and mark the document dirty."""
        with self.lock:
            if self.doc.is_closed:
                raise PdfError("Document is closed.")
            clean_name = name.strip() or "attachment"
            existing = set(self.doc.embfile_names())
            if clean_name in existing:
                self.doc.embfile_upd(clean_name, buffer_=data, desc=description)
            else:
                self.doc.embfile_add(
                    clean_name, data, filename=clean_name, desc=description
                )
            self.dirty = True
            return clean_name

    def get_embedded_file(self, name: str) -> bytes:
        """Return the raw bytes of an embedded file by name."""
        with self.lock:
            if self.doc.is_closed:
                raise PdfError("Document is closed.")
            return bytes(self.doc.embfile_get(name))

    def remove_embedded_file(self, name: str) -> bool:
        """Delete an embedded file by name and mark the document dirty."""
        with self.lock:
            if self.doc.is_closed:
                return False
            if name not in self.doc.embfile_names():
                return False
            self.doc.embfile_del(name)
            self.dirty = True
            return True

    def save(self, path: str | Path | None = None, *, compact: bool = True) -> bool:
        """Atomically save the document and verify every annotation survived on disk.

        Returns ``True`` if object numbers (xrefs) survived verbatim, so xref-keyed
        undo history and canvas selection remain valid. A ``False`` return means
        objects were compacted/renumbered (e.g. Save As, font subsetting, structural
        page edits, or redaction purging), so callers should discard xref-keyed undo
        history.

        Never uses un-reopened MuPDF incremental appends: in MuPDF 1.28+, calling
        ``save(incremental=True)`` more than once on the same open ``Document``
        overwrites earlier incremental saves from the original file offset and
        silently drops earlier highlights and strikethroughs. Instead, every save
        writes a clean, single-revision PDF to a temporary sibling file, fsyncs and
        reopens it to verify page count and annotations, atomically swaps it into
        place with ``os.replace``, and reopens the live document from the saved file.

        When ``compact`` is ``False`` (used by autosave), ``garbage=0`` is preferred
        unless permanent redactions must be purged, keeping xrefs and undo history
        intact across autosaves.
        """
        target = Path(path).resolve() if path else self.path
        if target is None:
            raise PdfError("No destination given for save.")

        in_place = self.path is not None and target == self.path
        try:
            with self.lock:
                if self.doc.is_closed:
                    raise PdfError("Document is closed.")

                pw = self._password if self._password is not None else self.password
                if self._xfa_doc is not None and self._xfa_doc.dirty:
                    self._xfa_doc.apply_to_pdf(self.doc)
                expected_pages, expected_counts, expected_xrefs = _annotation_inventory(
                    self.doc
                )
                orig_mode: int | None = None
                if target.exists():
                    try:
                        orig_mode = target.stat().st_mode & 0o7777
                    except OSError:
                        orig_mode = None

                preserve_xrefs = (
                    in_place
                    and not self._must_purge_redactions
                    and (
                        not compact
                        or (
                            not self.embedded_fonts
                            and not self.from_memory
                            and not self._needs_full_rewrite
                        )
                    )
                )

                scratch = _make_scratch_path(target)
                xrefs_kept = False
                full_rewrite = not preserve_xrefs
                try:
                    if preserve_xrefs:
                        verified = False
                        xrefs_ok = False
                        try:
                            verified, xrefs_ok = self._write_and_verify(
                                scratch,
                                garbage=0,
                                expected_pages=expected_pages,
                                expected_counts=expected_counts,
                                expected_xrefs=expected_xrefs,
                                password=pw,
                            )
                        except Exception as exc:
                            log.warning(
                                "xref-preserving save failed for %s (%s); falling back to full rewrite",
                                target,
                                exc,
                            )
                            verified = False
                        if verified:
                            xrefs_kept = xrefs_ok
                        else:
                            scratch.unlink(missing_ok=True)
                            scratch = _make_scratch_path(target)
                            full_rewrite = True
                            if self.embedded_fonts:
                                self._subset_fonts()
                            verified_full, _ = self._write_and_verify(
                                scratch,
                                garbage=3,
                                expected_pages=expected_pages,
                                expected_counts=expected_counts,
                                expected_xrefs=expected_xrefs,
                                password=pw,
                            )
                            if not verified_full:
                                raise PdfError(
                                    "Saved PDF failed annotation integrity verification; "
                                    "original file was not modified."
                                )
                            xrefs_kept = False
                    else:
                        if self.embedded_fonts:
                            self._subset_fonts()
                        verified_full, _ = self._write_and_verify(
                            scratch,
                            garbage=3,
                            expected_pages=expected_pages,
                            expected_counts=expected_counts,
                            expected_xrefs=expected_xrefs,
                            password=pw,
                        )
                        if not verified_full:
                            raise PdfError(
                                "Saved PDF failed annotation integrity verification; "
                                "original file was not modified."
                            )
                        xrefs_kept = False

                    if orig_mode is not None:
                        try:
                            os.chmod(scratch, orig_mode)
                        except OSError:
                            pass

                    os.replace(scratch, target)
                except Exception:
                    scratch.unlink(missing_ok=True)
                    raise

                # Reopen from the newly replaced file so MuPDF's internal file view
                # matches disk exactly, then close the superseded handle.
                fresh = pymupdf.open(str(target))
                if fresh.needs_pass:
                    if not pw or not fresh.authenticate(pw):
                        fresh.close()
                        raise PdfError("Could not re-authenticate saved PDF.")
                old = self.doc
                self.doc = fresh
                try:
                    old.close()
                except Exception:  # pragma: no cover - already closed
                    pass

                self.path = target
                self.dirty = False
                if full_rewrite:
                    self.embedded_fonts = False
                    self.from_memory = False
                    self._needs_full_rewrite = False
                    self._must_purge_redactions = False
                if self._xfa_doc is not None:
                    self._xfa_doc.refresh_packet_xrefs(self.doc)
                    self._xfa_doc.dirty = False
                self._clear_caches()
                self.content_hash = file_hash(target)
                return xrefs_kept
        except PdfError:
            raise
        except Exception as exc:
            raise PdfError(str(exc)) from exc

    def _write_and_verify(
        self,
        scratch: Path,
        *,
        garbage: int,
        expected_pages: int,
        expected_counts: dict[int, dict[str, int]],
        expected_xrefs: dict[int, set[tuple[int, str]]],
        password: str | None,
    ) -> tuple[bool, bool]:
        """Write ``self.doc`` to ``scratch``, fsync it, and verify annotations. Lock held."""
        self.doc.save(
            str(scratch),
            garbage=garbage,
            deflate=True,
            encryption=pymupdf.PDF_ENCRYPT_KEEP,
        )
        _fsync_file(scratch)

        verify = pymupdf.open(str(scratch))
        try:
            if verify.needs_pass:
                if not password or not verify.authenticate(password):
                    raise PdfError("Could not re-authenticate saved PDF.")
            if verify.page_count != expected_pages:
                log.warning(
                    "saved PDF page count mismatch: expected %d, got %d",
                    expected_pages,
                    verify.page_count,
                )
                return False, False
            _, actual_counts, actual_xrefs = _annotation_inventory(verify)
            for pno, subtype_counts in expected_counts.items():
                saved_page = actual_counts.get(pno, {})
                for subtype, count in subtype_counts.items():
                    if saved_page.get(subtype, 0) < count:
                        log.warning(
                            "saved PDF lost %s annotation(s) on page %d: expected %d, got %d",
                            subtype,
                            pno,
                            count,
                            saved_page.get(subtype, 0),
                        )
                        return False, False
            xrefs_ok = actual_xrefs == expected_xrefs
            return True, xrefs_ok
        finally:
            verify.close()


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


#: Annotation kinds drawn as strokes rather than filling their rectangle.
_STROKED = {"Line", "Ink", "PolyLine", "Polygon"}


def _strokes(annot) -> tuple[tuple[tuple[float, float], ...], ...]:
    """An annotation's vertices as strokes of points; MuPDF nests ink one level deeper."""
    raw = annot.vertices or []
    if raw and isinstance(raw[0], (list, tuple)) and raw[0] and isinstance(raw[0][0], (list, tuple)):
        groups = raw
    else:
        groups = [raw]
    strokes = []
    for group in groups:
        points = tuple((float(p[0]), float(p[1])) for p in group)
        if annot.type[1] == "Polygon" and points:
            points = points + (points[0],)
        if len(points) >= 2:
            strokes.append(points)
    return tuple(strokes)


def _segment_distance(point, a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distance from ``point`` to the segment ``a``-``b``, in points."""
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else max(0.0, min(1.0, ((point.x - ax) * dx + (point.y - ay) * dy) / length))
    cx, cy = ax + t * dx, ay + t * dy
    return ((point.x - cx) ** 2 + (point.y - cy) ** 2) ** 0.5


def _choice_label(choice) -> str:
    """A list box's option, which MuPDF gives as a string or an (export, label) pair."""
    if isinstance(choice, (list, tuple)):
        return str(choice[-1]) if choice else ""
    return str(choice)


def _markup_rects(annot) -> tuple["pymupdf.Rect", ...]:
    """Per-line rectangles of a Highlight or StrikeOut annotation."""
    vertices = annot.vertices or []
    rects: list[pymupdf.Rect] = []
    for index in range(0, len(vertices) - 3, 4):
        quad = pymupdf.Quad(vertices[index : index + 4])
        rect = pymupdf.Rect(quad.rect)
        if not rect.is_empty:
            rects.append(rect)
    if not rects:
        rect = pymupdf.Rect(annot.rect)
        if not rect.is_empty:
            rects.append(rect)
    return tuple(rects)


def _stroke_rgb(colors: dict | None, kind: str) -> tuple[float, float, float]:
    """Extract an RGB 0..1 triple from PyMuPDF's annotation ``colors`` dict."""
    stroke = (colors or {}).get("stroke") or ()
    if len(stroke) == 3:
        return (float(stroke[0]), float(stroke[1]), float(stroke[2]))
    if len(stroke) == 1:
        grey = float(stroke[0])
        return (grey, grey, grey)
    if len(stroke) == 4:
        c, m, y, k = (float(v) for v in stroke)
        return ((1.0 - c) * (1.0 - k), (1.0 - m) * (1.0 - k), (1.0 - y) * (1.0 - k))
    if kind == "StrikeOut":
        return (0.827, 0.184, 0.184)
    if kind == "Underline":
        return (0.18, 0.49, 0.196)
    if kind == "Squiggly":
        return (0.937, 0.424, 0.0)
    return (1.0, 0.835, 0.31)


def _fill_rgb(colors: dict | None) -> tuple[float, float, float]:
    """Extract an RGB 0..1 fill colour from PyMuPDF's annotation ``colors`` dict."""
    fill = (colors or {}).get("fill") or ()
    if len(fill) == 3:
        return (float(fill[0]), float(fill[1]), float(fill[2]))
    if len(fill) == 1:
        grey = float(fill[0])
        return (grey, grey, grey)
    if len(fill) == 4:
        c, m, y, k = (float(v) for v in fill)
        return ((1.0 - c) * (1.0 - k), (1.0 - m) * (1.0 - k), (1.0 - y) * (1.0 - k))
    return (0.0, 0.0, 0.0)


def _rect_hits(rect: "pymupdf.Rect", point: "pymupdf.Point") -> bool:
    """Whether ``point`` hits a markup rectangle, padding very thin strips vertically."""
    if rect.contains(point):
        return True
    if rect.height < 6.0:
        pad = (6.0 - rect.height) / 2.0
        return pymupdf.Rect(rect.x0, rect.y0 - pad, rect.x1, rect.y1 + pad).contains(point)
    return False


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


def _transform_column_boxes(
    boxes: Sequence[ColumnBox], matrix: "pymupdf.Matrix"
) -> list[ColumnBox]:
    """Transform :class:`ColumnBox` entries by ``matrix`` and re-order bands and columns."""
    if not boxes:
        return []
    by_band: dict[int, list[tuple[pymupdf.Rect, pymupdf.Rect, pymupdf.Rect]]] = {}
    for b in boxes:
        ink = (pymupdf.Rect(b.x0, b.y0, b.x1, b.y1) * matrix).normalize()
        zone = (pymupdf.Rect(b.zone_x0, b.band_top, b.zone_x1, b.band_bottom) * matrix).normalize()
        band_r = (pymupdf.Rect(b.x0, b.band_top, b.x1, b.band_bottom) * matrix).normalize()
        by_band.setdefault(b.band_index, []).append((ink, zone, band_r))

    ordered_bands = sorted(
        by_band.values(),
        key=lambda items: min(band_r.y0 for _ink, _zone, band_r in items),
    )
    out: list[ColumnBox] = []
    for new_band_idx, items in enumerate(ordered_bands):
        items.sort(key=lambda entry: (entry[1].x0 + entry[1].x1) / 2.0)
        b_top = min(band_r.y0 for _ink, _zone, band_r in items)
        b_bot = max(band_r.y1 for _ink, _zone, band_r in items)
        count = len(items)
        for col_idx, (ink, zone, _band_r) in enumerate(items):
            out.append(
                ColumnBox(
                    x0=ink.x0,
                    y0=ink.y0,
                    x1=ink.x1,
                    y1=ink.y1,
                    zone_x0=zone.x0,
                    zone_x1=zone.x1,
                    band_top=b_top,
                    band_bottom=b_bot,
                    band_index=new_band_idx,
                    column_index=col_idx,
                    column_count=count,
                )
            )
    return out


def _column_wrap_right(band_cols: Sequence[ColumnBox], idx: int) -> float:
    """Right horizontal wrap limit for column ``idx`` in ``band_cols``."""
    col = band_cols[idx]
    if idx + 1 < len(band_cols):
        next_col = band_cols[idx + 1]
        return max(col.x1, min(col.zone_x1 - 4.0, next_col.x0 - 12.0))
    return col.x1


def _band_gutter_cuts(
    column_boxes: Sequence[ColumnBox],
) -> list[tuple[float, float, float]]:
    """Return ``(band_top, band_bottom, cut_x)`` for every multi-column gutter."""
    cuts: list[tuple[float, float, float]] = []
    by_band: dict[int, list[ColumnBox]] = {}
    for box in column_boxes:
        if box.column_count >= 2:
            by_band.setdefault(box.band_index, []).append(box)
    for members in by_band.values():
        members.sort(key=lambda b: b.column_index)
        for left_col in members[:-1]:
            cuts.append((left_col.band_top, left_col.band_bottom, left_col.zone_x1))
    return cuts


def _same_visual_line(
    prev_word: tuple,
    curr_word: tuple,
    gutter_cuts: Sequence[tuple[float, float, float]],
) -> bool:
    """Whether two words belong to the same single-column visual line."""
    if (prev_word[5], prev_word[6]) != (curr_word[5], curr_word[6]):
        return False
    if curr_word[0] < prev_word[0] - 2.0:
        return False
    if gutter_cuts:
        ymid = ((prev_word[1] + prev_word[3]) + (curr_word[1] + curr_word[3])) / 4.0
        left_end = prev_word[2]
        right_start = curr_word[0]
        for b_top, b_bot, cut_x in gutter_cuts:
            if (b_top - 2.0) <= ymid <= (b_bot + 2.0) and left_end <= cut_x <= right_start:
                return False
    return True


def _extended_column_box(
    words: list[tuple],
    upright: int,
    point: "pymupdf.Point",
    column_boxes: Sequence[ColumnBox],
    *,
    max_vertical_gap: float = _SNAP_SLOP,
) -> tuple[float, float, float, float] | None:
    """Find the column zone owning ``point`` when ``point`` overshoots margins or band ends."""
    multi = [b for b in column_boxes if b.column_count >= 2]
    if not multi:
        return None
    by_band: dict[int, list[ColumnBox]] = {}
    for b in column_boxes:
        by_band.setdefault(b.band_index, []).append(b)
    bands: list[tuple[float, float, list[ColumnBox]]] = []
    for members in by_band.values():
        members.sort(key=lambda b: b.column_index)
        bands.append((members[0].band_top, members[0].band_bottom, members))
    bands.sort(key=lambda item: item[0])

    px, py = float(point.x), float(point.y)
    # 1. Horizontally in outer margin beside a multi-column band at the same y.
    for b_top, b_bot, members in bands:
        if b_top <= py <= b_bot:
            if members[0].column_count < 2:
                return None
            col = min(members, key=lambda c: max(c.zone_x0 - px, 0.0, px - c.zone_x1))
            return (col.zone_x0, b_top, col.zone_x1, b_bot)

    # 2. Above or below a multi-column band with no intervening upright words.
    best: tuple[float, float, list[ColumnBox]] | None = None
    best_gap = max_vertical_gap
    for item in bands:
        gap = min(abs(py - item[0]), abs(py - item[1]))
        if gap <= best_gap:
            best = item
            best_gap = gap
    if best is None or best[2][0].column_count < 2:
        return None
    b_top, b_bot, members = best
    for index in range(upright):
        _wx0, wy0, _wx1, wy1, *_rest = words[index]
        ymid = (wy0 + wy1) / 2.0
        if py < b_top and (py - 8.0 <= ymid < b_top - 1.0):
            return None
        if py > b_bot and (b_bot + 1.0 < ymid <= py + 8.0):
            return None
    col = min(members, key=lambda c: max(c.zone_x0 - px, 0.0, px - c.zone_x1))
    return (col.zone_x0, b_top, col.zone_x1, b_bot)


def _nearest_word(
    words: list[tuple],
    point: "pymupdf.Point",
    columns: Sequence[tuple[float, float, float, float]] = (),
    upright: int | None = None,
    column_boxes: Sequence[ColumnBox] = (),
    *,
    allow_column_overshoot: bool = False,
) -> int | None:
    """Index of the word whose rectangle is closest to ``point``, or ``None``.

    A point inside a word wins outright; otherwise the closest word within
    :data:`_SNAP_SLOP` points is used, preferring words on the same text line. A
    point inside (or overshooting directly above/below/beside) one of ``columns``
    only snaps to that column's words: dragging past the short last line or bottom of
    a column must not land in the column beside it. Words from ``upright`` on run
    sideways and are only taken when the point is on one - a drag starting in the
    margin is not after arXiv's stamp.
    """
    upright = len(words) if upright is None else upright
    for index in range(upright, len(words)):
        x0, y0, x1, y1, *_rest = words[index]
        if x0 <= point.x <= x1 and y0 <= point.y <= y1:
            return index
    candidates: Sequence[int] = range(upright)
    inside = [box for box in columns if box[0] <= point.x <= box[2] and box[1] <= point.y <= box[3]]
    locked_to_column = False
    target_box: tuple[float, float, float, float] | None = None
    if inside:
        target_box = min(inside, key=lambda box: (box[2] - box[0]) * (box[3] - box[1]))
    elif column_boxes:
        target_box = _extended_column_box(
            words,
            upright,
            point,
            column_boxes,
            max_vertical_gap=float("inf") if allow_column_overshoot else _SNAP_SLOP,
        )
    if target_box is not None:
        x0, y0, x1, y1 = target_box
        own = [
            index
            for index, word in enumerate(words[:upright])
            if x0 <= (word[0] + word[2]) / 2 <= x1 and y0 <= (word[1] + word[3]) / 2 <= y1
        ]
        if own:
            candidates = own
            locked_to_column = True

    def pick(relax_dy: bool) -> int | None:
        best_idx: int | None = None
        best_sc = (True, float("inf"))
        for index in candidates:
            wx0, wy0, wx1, wy1, *_rest = words[index]
            dx = max(wx0 - point.x, 0.0, point.x - wx1)
            dy = max(wy0 - point.y, 0.0, point.y - wy1)
            if dx == 0.0 and dy == 0.0:
                return index
            if not relax_dy and (
                dy > _SNAP_SLOP or (dx > _SNAP_SLOP * 4 and dy > 0.0 and not locked_to_column)
            ):
                continue
            # The pointed-at line wins outright: past the end of a short line means that
            # line, however far short of the column's edge it stops, not the one below
            # that happens to reach further. Between lines, vertical distance dominates.
            score = (dy > 0.0, dx if dy == 0.0 else (dy * 4.0) ** 2 + dx**2)
            if score < best_sc:
                best_sc = score
                best_idx = index
        return best_idx

    chosen = pick(relax_dy=False)
    if chosen is None and allow_column_overshoot:
        chosen = pick(relax_dy=True)
    return chosen


def _resolve_target_y(doc: "pymupdf.Document", target_pno: int, to_point) -> float | None:
    """Resolve an internal link's destination point into a display-space vertical offset."""
    if to_point is None:
        return None
    try:
        y = float(getattr(to_point, "y", float("nan")))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(y):
        return None
    height = float(doc[target_pno].rect.height)
    return max(0.0, min(y, height))


def _resolve_named_link(
    doc: "pymupdf.Document", current_pno: int, page_count: int, name: str
) -> tuple[int | None, float | None]:
    """Resolve standard PDF named actions or named destinations."""
    if not name or page_count <= 0:
        return None, None
    if name == "NextPage":
        return min(current_pno + 1, page_count - 1), None
    if name == "PrevPage":
        return max(current_pno - 1, 0), None
    if name == "FirstPage":
        return 0, None
    if name == "LastPage":
        return page_count - 1, None
    try:
        resolved = doc.resolve_link(name)
    except Exception:
        return None, None
    if isinstance(resolved, tuple) and len(resolved) >= 3:
        target, x, y = resolved[0], resolved[1], resolved[2]
        if isinstance(target, int) and 0 <= target < page_count:
            to_pt = pymupdf.Point(x, y) if math.isfinite(float(y)) else None
            return target, _resolve_target_y(doc, target, to_pt)
    return None, None


def _normalise_link_uri(raw: str) -> str | None:
    """Validate and normalise an external PDF link URI."""
    text = raw.strip()
    if not text:
        return None
    lower = text.lower()
    if "://" not in text and not lower.startswith("mailto:"):
        if lower.startswith("www."):
            text = f"https://{text}"
        else:
            return None
    scheme = urllib.parse.urlsplit(text).scheme.lower()
    if scheme not in ALLOWED_LINK_SCHEMES:
        return None
    return text


def _contiguous_runs(pages: Sequence[int]) -> list[tuple[int, int]]:
    """Group consecutive ascending page indices into inclusive ``(start, end)`` runs."""
    if not pages:
        return []
    runs: list[tuple[int, int]] = []
    start = end = int(pages[0])
    for raw in pages[1:]:
        pno = int(raw)
        if pno == end + 1:
            end = pno
        else:
            runs.append((start, end))
            start = end = pno
    runs.append((start, end))
    return runs


def _widget_on_state(widget) -> str:
    """Safely return the 'On' appearance state name for a checkbox or radio widget."""
    try:
        states = widget.button_states() or {}
    except Exception:
        states = {}
    for key in ("normal", "down"):
        entries = states.get(key) or ()
        for name in entries:
            if name and str(name) != "Off":
                return str(name)
    try:
        raw = widget.on_state()
        if isinstance(raw, str) and raw and raw != "Off":
            return raw
    except Exception:
        pass
    return "Yes"


def _widget_fontname(raw: str | None) -> str:
    """Map a PDF widget font resource name to Emberleaf's Base-14 short names."""
    name = (raw or "").lstrip("/").lower()
    if name.startswith(("tiro", "times")):
        return "tiro"
    if name.startswith(("cour", "courier")):
        return "cour"
    return "helv"


def _widget_rgb(
    raw, default: tuple[float, float, float] | None = (0.0, 0.0, 0.0)
) -> tuple[float, float, float] | None:
    """Normalise a PyMuPDF widget colour (grey, RGB, CMYK, or None) to RGB 0..1."""
    if not raw:
        return default
    try:
        values = [float(v) for v in raw]
    except (TypeError, ValueError):
        return default
    if len(values) == 3:
        return (
            max(0.0, min(1.0, values[0])),
            max(0.0, min(1.0, values[1])),
            max(0.0, min(1.0, values[2])),
        )
    if len(values) == 1:
        grey = max(0.0, min(1.0, values[0]))
        return (grey, grey, grey)
    if len(values) == 4:
        c, m, y, k = values
        return (
            max(0.0, min(1.0, (1.0 - c) * (1.0 - k))),
            max(0.0, min(1.0, (1.0 - m) * (1.0 - k))),
            max(0.0, min(1.0, (1.0 - y) * (1.0 - k))),
        )
    return default


def _widget_choices(raw) -> tuple[tuple[str, str], ...]:
    """Normalise PyMuPDF ``choice_values`` into ``(export, display)`` string pairs."""
    out: list[tuple[str, str]] = []
    for entry in raw or ():
        if isinstance(entry, (tuple, list)):
            if len(entry) >= 2:
                out.append((str(entry[0]), str(entry[1])))
            elif len(entry) == 1:
                text = str(entry[0])
                out.append((text, text))
        else:
            text = str(entry)
            out.append((text, text))
    return tuple(out)


def _field_owner_xref(doc: "pymupdf.Document", xref: int) -> int:
    """Return the xref of the terminal AcroForm field dictionary owning ``/V``."""
    seen: set[int] = set()
    current = int(xref)
    while current not in seen:
        seen.add(current)
        if doc.xref_get_key(current, "T")[0] != "null":
            return current
        parent_kind, parent_val = doc.xref_get_key(current, "Parent")
        if parent_kind != "xref":
            return current
        try:
            current = int(parent_val.split()[0])
        except (ValueError, IndexError):
            return int(xref)
    return int(xref)


def _make_scratch_path(target: Path) -> Path:
    """Create a unique temporary sibling path in ``target.parent`` for atomic saves."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".emberleaf-save",
        dir=str(target.parent),
    )
    os.close(fd)
    return Path(raw)


def _fsync_file(path: Path) -> None:
    """Flush a saved file's bytes to stable storage before atomic replace."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:  # pragma: no cover - exotic filesystems
        log.debug("could not fsync %s: %s", path, exc)


def _annotation_inventory(
    doc: "pymupdf.Document",
) -> tuple[int, dict[int, dict[str, int]], dict[int, set[tuple[int, str]]]]:
    """Collect per-page annotation subtype counts and live xrefs for save verification."""
    page_count = doc.page_count
    counts: dict[int, dict[str, int]] = {}
    xrefs: dict[int, set[tuple[int, str]]] = {}
    for pno in range(page_count):
        page = doc[pno]
        page_counts: dict[str, int] = {}
        page_xrefs: set[tuple[int, str]] = set()
        for annot in page.annots() or ():
            subtype = str(annot.type[1])
            if subtype in MARKUP_KINDS:
                rect = pymupdf.Rect(annot.rect)
                if rect.is_empty:
                    continue
            page_counts[subtype] = page_counts.get(subtype, 0) + 1
            if subtype != "Popup":
                page_xrefs.add((int(annot.xref), subtype))
        if page_counts:
            counts[pno] = page_counts
        if page_xrefs:
            xrefs[pno] = page_xrefs
    return page_count, counts, xrefs
