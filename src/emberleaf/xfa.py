"""XFA (XML Forms Architecture) parser, data binder, and PDF writer.

Supports both Dynamic XFA forms (such as the FDA eSTAR templates, where the PDF
carries a single "Please wait..." fallback page and ``/NeedsRendering true``)
and static/hybrid XFA forms. Uses only Python's standard library XML parser and
PyMuPDF, with zero additional third-party dependencies.

Design summary
--------------
- **Detection**: inspects ``/AcroForm /XFA`` in the PDF catalog. Handles both
  the standard XFA packet array ``[(name) N 0 R ...]`` and single-stream XDP
  packets ``N 0 R``.
- **Template parsing**: walks the ``template`` XML packet to build top-level
  :class:`XfaSection` objects containing :class:`XfaGroup`, :class:`XfaField`,
  :class:`XfaTextBlock`, and :class:`XfaImageBlock` nodes. Preserves visual
  metadata (XFA colors, fonts, alignment, rich HTML ``exData``, embedded images,
  ``layout`` hints, and ``presence``) alongside human-readable captions,
  tooltips, dropdown display/save option pairs, checkbox on/off values, radio
  groups (``exclGroup``), and repeating subform cardinality (``occur``).
- **Datasets binding**: reads and mutates the ``datasets`` XML packet
  (``<xfa:datasets><xfa:data>...</xfa:data></xfa:datasets>``) using exact
  occurrence-indexed paths so edits round-trip cleanly into both Emberleaf and
  Adobe Acrobat Reader.
- **PDF persistence**: writes updated ``datasets`` XML back into the PDF stream
  via ``pymupdf.Document.update_stream`` and re-resolves packet xrefs after
  full-rewrite saves (e.g., Save As with ``garbage=3``).
"""

from __future__ import annotations

import copy
import html
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    import pymupdf

log = logging.getLogger(__name__)

XFA_DATA_NS = "http://www.xfa.org/schema/xfa-data/1.0/"
ET.register_namespace("xfa", XFA_DATA_NS)

#: A data path is a tuple of ``(element_name, 0_based_occurrence_index)`` steps
#: rooted at the form's top-level data node (for example ``(("root", 0),
#: ("AdministrativeInformation", 0), ("ApplicantInformation", 0),
#: ("ADTextField140", 0))``).
DataPath = tuple[tuple[str, int], ...]

#: Regex for parsing ``/XFA [ (name) xref 0 R ... ]`` array strings from MuPDF.
_XFA_ARRAY_PAIR_RE = re.compile(r"\(([^)]+)\)\s*(\d+)\s+\d+\s+R")
_XREF_RE = re.compile(r"(\d+)\s+\d+\s+R")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WS_RE = re.compile(r"\s+")
_MEASURE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(mm|cm|in|pt|px)?\s*$", re.I)
_RGB_RE = re.compile(r"^\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*$")
_NS_PREFIX_TAG_RE = re.compile(r"<(/?)(?:[a-zA-Z0-9_-]+:)")
_XMLNS_ATTR_RE = re.compile(r'\s+xmlns(?::[a-zA-Z0-9_-]+)?="[^"]*"')

#: Known Adobe LiveCycle placeholder phrases shown when a PDF viewer lacks XFA.
_PLACEHOLDER_MARKERS = (
    "please wait...",
    "if this message is not eventually replaced by the proper contents of the document",
    "adobe.com/go/reader_download",
)

#: Clean display titles for common camelCase/acronym section names.
_TITLE_OVERRIDES = {
    "PredicatesSE": "Predicates & Substantial Equivalence",
    "ReprocSter": "Reprocessing & Sterilization",
    "SoftwareCyber": "Software & Cybersecurity",
    "EMCWireless": "EMC & Wireless",
    "PAS": "Post-Approval Studies (PAS)",
    "IMDRF": "IMDRF",
    "USA": "US FDA",
    "CDN": "Health Canada",
    "NSE510k": "NSE 510(k)",
}


def _short_tag(tag: str) -> str:
    """Return the local XML tag name without ``{namespace}``."""
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _clean_text(raw: str) -> str:
    """Collapse internal whitespace and decode HTML entities."""
    if not raw:
        return ""
    text = html.unescape(raw).replace("\xa0", " ")
    return _WS_RE.sub(" ", text).strip()


def _humanize_name(name: str) -> str:
    """Turn an XFA identifier like ``DeviceDescription`` into ``Device Description``."""
    if not name:
        return "Section"
    if name in _TITLE_OVERRIDES:
        return _TITLE_OVERRIDES[name]
    cleaned = name.replace("_", " ").strip()
    cleaned = _CAMEL_SPLIT_RE.sub(" ", cleaned)
    return _WS_RE.sub(" ", cleaned).strip() or name


def _parse_measure_pt(raw: str | None) -> float:
    """Convert an XFA length (``mm``, ``in``, ``pt``, ``cm``, ``px``) to points (1/72 in)."""
    if not raw:
        return 0.0
    m = _MEASURE_RE.match(raw)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = (m.group(2) or "pt").lower()
    if unit == "mm":
        return val * 72.0 / 25.4
    if unit == "cm":
        return val * 72.0 / 2.54
    if unit == "in":
        return val * 72.0
    if unit == "px":
        return val * 72.0 / 96.0
    return val


def _parse_measure_px(raw: str | None) -> int:
    """Convert an XFA length (``mm``, ``in``, ``pt``, ``cm``) to 96-DPI pixels."""
    pt = _parse_measure_pt(raw)
    if pt <= 0.0:
        return 0
    return max(1, round(pt * 96.0 / 72.0))


_JS_STR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_JS_HELP_IGNORE = {
    "dialog", "view", "cluster", "ok", "cancel", "static_text", "edit_text",
    "align_left", "align_center", "align_right", "align_fill", "align_top",
    "align_row", "align_children", "button", "link_text", "bold", "italic",
    "application/x-javascript", "visible", "hidden", "",
}


def _extract_button_help_text(el: ET.Element, ns_prefix: str) -> str:
    """Extract human-readable help text from a button's XFA click script or tooltip."""
    script_text = ""
    for ev in el.findall(f"{ns_prefix}event"):
        if ev.attrib.get("activity", "") in ("click", ""):
            sc = ev.find(f"{ns_prefix}script")
            if sc is not None and sc.text:
                script_text = sc.text
                break
    if script_text:
        joined = re.sub(r"\\\r?\n\s*", " ", script_text)
        parts: list[str] = []
        seen: set[str] = set()
        for raw_lit in _JS_STR_RE.findall(joined):
            decoded = (
                raw_lit.replace("\\n", "\n")
                .replace("\\r", "")
                .replace("\\t", " ")
                .replace('\\"', '"')
                .replace("\\\\", "\\")
            )
            cleaned = decoded.strip()
            low = cleaned.lower()
            if (
                len(cleaned) < 4
                or low in _JS_HELP_IGNORE
                or (low.startswith("http") and " " not in cleaned and len(parts) == 0)
                or re.fullmatch(r"[a-zA-Z0-9_.-]+", cleaned)
            ):
                continue
            if cleaned not in seen:
                seen.add(cleaned)
                parts.append(cleaned)
        if parts:
            return "\n\n".join(parts)
    return _extract_tooltip(el, ns_prefix)


def _extract_caption_layout(el: ET.Element, ns_prefix: str) -> tuple[str, float]:
    """Return ``(placement, reserve_pt)`` from an element's ``<caption>``."""
    cap = el.find(f"{ns_prefix}caption")
    if cap is None:
        return "left", 0.0
    placement = cap.attrib.get("placement", "left")
    reserve_pt = _parse_measure_pt(cap.attrib.get("reserve"))
    return placement, reserve_pt


def _extract_border_visible(el: ET.Element, ns_prefix: str) -> bool:
    border = el.find(f"{ns_prefix}border")
    if border is None:
        return False
    edges = border.findall(f"{ns_prefix}edge")
    if not edges:
        return False
    return any(e.attrib.get("presence", "visible") == "visible" for e in edges)


def _parse_rgb_hex(raw: str | None) -> str:
    """Convert an XFA ``"R,G,B"`` color string to ``"#rrggbb"`` (or ``""``)."""
    if not raw:
        return ""
    m = _RGB_RE.match(raw)
    if not m:
        return ""
    r, g, b = (min(255, max(0, int(x))) for x in m.groups())
    return f"#{r:02x}{g:02x}{b:02x}"


def _extract_bg_color(el: ET.Element, ns_prefix: str) -> str:
    """Return ``#rrggbb`` from ``<border><fill><color>`` or ``<fill><color>``."""
    for path in (
        f"{ns_prefix}border/{ns_prefix}fill/{ns_prefix}color",
        f"{ns_prefix}fill/{ns_prefix}color",
    ):
        col = el.find(path)
        if col is not None:
            hx = _parse_rgb_hex(col.attrib.get("value"))
            if hx:
                return hx
    return ""


def _extract_font_style(el: ET.Element, ns_prefix: str) -> tuple[float, str, str]:
    """Return ``(size_pt, weight, color_hex)`` from an element's ``<font>`` child."""
    font = el.find(f"{ns_prefix}font")
    if font is None:
        return 0.0, "", ""
    size_pt = 0.0
    raw_size = font.attrib.get("size", "")
    m = _MEASURE_RE.match(raw_size)
    if m:
        size_pt = float(m.group(1))
    weight = font.attrib.get("weight", "")
    color_hex = ""
    col = font.find(f"{ns_prefix}fill/{ns_prefix}color")
    if col is not None:
        color_hex = _parse_rgb_hex(col.attrib.get("value"))
    return size_pt, weight, color_hex


def _extract_halign(el: ET.Element, ns_prefix: str) -> str:
    para = el.find(f"{ns_prefix}para")
    if para is not None:
        return para.attrib.get("hAlign", "")
    return ""


def _extract_exdata_html(ex_data: ET.Element) -> str:
    """Convert an XFA XHTML ``<exData contentType="text/html">`` to clean Qt HTML."""
    body = None
    for child in ex_data:
        if _short_tag(child.tag) == "body":
            body = child
            break
    if body is None:
        return ""
    raw = ET.tostring(body, encoding="unicode")
    # Strip namespace prefixes (e.g. html:p -> p, ns1:span -> span) and xmlns attrs
    cleaned = _NS_PREFIX_TAG_RE.sub(r"<\1", raw)
    cleaned = _XMLNS_ATTR_RE.sub("", cleaned)
    # Remove outer <body>...</body> wrapper so QLabel wraps it in our styled container
    cleaned = re.sub(r"^<body[^>]*>", "", cleaned, flags=re.I)
    cleaned = re.sub(r"</body>\s*$", "", cleaned, flags=re.I)
    # Strip XFA-specific CSS rules that Qt ignores or mis-renders
    cleaned = cleaned.replace("letter-spacing:0in", "")
    cleaned = cleaned.replace("xfa-spacerun:yes", "")
    return cleaned.strip()


def _extract_caption(el: ET.Element, ns_prefix: str) -> str:
    """Extract clean plain text from an element's ``<caption>`` child."""
    cap = el.find(f"{ns_prefix}caption")
    if cap is None:
        return ""
    val = cap.find(f"{ns_prefix}value")
    if val is None:
        return ""
    if val.find(f"{ns_prefix}image") is not None:
        return ""
    return _clean_text("".join(val.itertext()))


def _extract_tooltip(el: ET.Element, ns_prefix: str) -> str:
    """Extract tooltip or accessibility speak text from ``<assist>``."""
    assist = el.find(f"{ns_prefix}assist")
    if assist is None:
        return ""
    tt = assist.find(f"{ns_prefix}toolTip")
    if tt is not None and tt.text:
        text = _clean_text(tt.text)
        if text:
            return text
    speak = assist.find(f"{ns_prefix}speak")
    if speak is not None and speak.text:
        return _clean_text(speak.text)
    return ""


def _extract_draw_content(
    el: ET.Element, ns_prefix: str
) -> tuple[str, str]:
    """Return ``(plain_text, html_content)`` from a ``<draw>`` or static ``<field>``."""
    val = el.find(f"{ns_prefix}value")
    if val is None:
        return "", ""
    if val.find(f"{ns_prefix}image") is not None:
        return "", ""
    if val.find(f"{ns_prefix}line") is not None or val.find(f"{ns_prefix}rectangle") is not None:
        return "", ""
    ex_data = val.find(f"{ns_prefix}exData")
    if ex_data is not None:
        plain = _clean_text("".join(ex_data.itertext()))
        html_str = (
            _extract_exdata_html(ex_data)
            if ex_data.attrib.get("contentType", "").lower() == "text/html"
            else ""
        )
        return plain, html_str
    text_el = val.find(f"{ns_prefix}text")
    if text_el is not None:
        return _clean_text("".join(text_el.itertext())), ""
    return "", ""


def _extract_draw_image(el: ET.Element, ns_prefix: str) -> "XfaImageBlock | None":
    """Extract an embedded base64 ``<value><image>`` from a ``<draw>`` element."""
    val = el.find(f"{ns_prefix}value")
    if val is None:
        return None
    img = val.find(f"{ns_prefix}image")
    if img is None or not (img.text and img.text.strip()):
        return None
    return XfaImageBlock(
        name=el.attrib.get("name", ""),
        data_b64="".join(img.text.split()),
        content_type=img.attrib.get("contentType", "image/png"),
        width_px=_parse_measure_px(el.attrib.get("w")),
        height_px=_parse_measure_px(el.attrib.get("h")),
        presence=el.attrib.get("presence", "visible"),
        x_pt=_parse_measure_pt(el.attrib.get("x")),
        y_pt=_parse_measure_pt(el.attrib.get("y")),
        w_pt=_parse_measure_pt(el.attrib.get("w")),
        h_pt=_parse_measure_pt(el.attrib.get("h")),
    )


def _extract_default_value(el: ET.Element, ns_prefix: str) -> str:
    """Extract default text/numeric/date value from a field's ``<value>`` child."""
    val = el.find(f"{ns_prefix}value")
    if val is None:
        return ""
    for child in val:
        tag = _short_tag(child.tag)
        if tag in ("text", "integer", "float", "decimal", "date", "time", "dateTime", "boolean"):
            if child.text:
                return child.text
        elif tag == "exData":
            return _clean_text("".join(child.itertext()))
    return ""


def _parse_occur(el: ET.Element, ns_prefix: str) -> tuple[bool, int, int]:
    """Return ``(repeatable, min_occur, max_occur)`` for a subform."""
    occ = el.find(f"{ns_prefix}occur")
    if occ is None:
        return False, 1, 1
    try:
        min_v = int(occ.attrib.get("min", "1"))
    except ValueError:
        min_v = 1
    raw_max = occ.attrib.get("max")
    if raw_max is None:
        max_v = 1
    else:
        try:
            max_v = int(raw_max)
        except ValueError:
            max_v = 1
    repeatable = max_v == -1 or max_v > 1
    return repeatable, max(0, min_v), max_v


def _parse_bind(el: ET.Element, ns_prefix: str) -> tuple[str, str]:
    """Return ``(match, ref)`` from an element's ``<bind>`` child."""
    bind = el.find(f"{ns_prefix}bind")
    if bind is None:
        return "once", ""
    return bind.attrib.get("match", "once"), bind.attrib.get("ref", "")


def _is_decorative_draw(name: str, text: str) -> bool:
    """Filter out tiny spacers and decorative indicator glyphs."""
    if not text:
        return True
    low = text.lower()
    if low in ("top border", "bottom border", "left border", "right border", "-", "_", "|", "*"):
        return True
    if name.lower().endswith("border") and len(text) < 20:
        return True
    return False


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class XfaOption:
    """One selectable choice in a dropdown (``choiceList``) or radio group."""

    label: str
    value: str


@dataclass
class XfaImageBlock:
    """Embedded image (such as a header monogram/logo) from an XFA ``<draw>``."""

    name: str
    data_b64: str
    content_type: str = "image/png"
    width_px: int = 0
    height_px: int = 0
    presence: str = "visible"
    x_pt: float = 0.0
    y_pt: float = 0.0
    w_pt: float = 0.0
    h_pt: float = 0.0


@dataclass
class XfaTextBlock:
    """Static heading, banner, divider, indicator bar, or rich-text block from ``<draw>``."""

    text: str
    is_heading: bool = False
    presence: str = "visible"
    html_content: str = ""
    font_size_pt: float = 0.0
    font_weight: str = ""
    font_color: str = ""
    bg_color: str = ""
    h_align: str = ""
    is_divider: bool = False
    is_indicator: bool = False
    name: str = ""
    x_pt: float = 0.0
    y_pt: float = 0.0
    w_pt: float = 0.0
    h_pt: float = 0.0
    border_visible: bool = False


@dataclass
class XfaButton:
    """Interactive XFA button (Help ``?``, ``Add Attachment``, repeating row add/delete)."""

    name: str
    caption: str
    action_kind: str = "generic"
    help_text: str = ""
    bg_color: str = ""
    border_visible: bool = False
    presence: str = "visible"
    x_pt: float = 0.0
    y_pt: float = 0.0
    w_pt: float = 0.0
    h_pt: float = 0.0
    target_path: DataPath = ()


@dataclass
class XfaField:
    """One interactive form control in an XFA document."""

    field_id: str
    name: str
    data_path: DataPath
    kind: str  # text, multiline, combobox, checkbox, radio, numeric, date, signature, readonly
    label: str
    tooltip: str = ""
    value: str = ""
    options: list[XfaOption] = field(default_factory=list)
    on_value: str = "1"
    off_value: str = "0"
    multiline: bool = False
    maxlen: int = 0
    read_only: bool = False
    required: bool = False
    bind_match: str = "once"
    presence: str = "visible"
    x_pt: float = 0.0
    y_pt: float = 0.0
    w_pt: float = 0.0
    h_pt: float = 0.0
    caption_placement: str = "left"
    caption_reserve_pt: float = 0.0
    font_size_pt: float = 0.0

    @property
    def display_label(self) -> str:
        return self.label or _humanize_name(self.name)

    @property
    def is_filled(self) -> bool:
        if self.kind == "checkbox":
            return self.value == self.on_value
        return bool(self.value and self.value.strip())


XfaItem = "XfaField | XfaTextBlock | XfaImageBlock | XfaButton | XfaGroup"


@dataclass
class XfaGroup:
    """A nested subsection or repeating subform instance inside an XFA section."""

    name: str
    title: str
    data_path: DataPath
    repeatable: bool = False
    min_occur: int = 1
    max_occur: int = 1
    instance_index: int = 0
    instance_count: int = 1
    presence: str = "visible"
    layout: str = "position"
    bg_color: str = ""
    x_pt: float = 0.0
    y_pt: float = 0.0
    w_pt: float = 0.0
    h_pt: float = 0.0
    items: list[XfaField | XfaTextBlock | XfaImageBlock | XfaButton | XfaGroup] = field(
        default_factory=list
    )
    #: Template XML element kept privately so new repeating instances can be materialized.
    _template_el: ET.Element | None = field(default=None, repr=False, compare=False)

    def all_fields(self) -> list[XfaField]:
        out: list[XfaField] = []
        for item in self.items:
            if isinstance(item, XfaField):
                out.append(item)
            elif isinstance(item, XfaGroup):
                out.extend(item.all_fields())
        return out


@dataclass
class XfaSection:
    """One top-level section of an XFA form (e.g., ``Administrative Information``)."""

    name: str
    title: str
    presence: str = "visible"
    layout: str = "lr-tb"
    w_pt: float = 576.0
    items: list[XfaField | XfaTextBlock | XfaImageBlock | XfaButton | XfaGroup] = field(
        default_factory=list
    )

    def all_fields(self) -> list[XfaField]:
        out: list[XfaField] = []
        for item in self.items:
            if isinstance(item, XfaField):
                out.append(item)
            elif isinstance(item, XfaGroup):
                out.extend(item.all_fields())
        return out

    def filled_count(self) -> int:
        return sum(1 for f in self.all_fields() if f.is_filled and not f.read_only)

    def total_count(self) -> int:
        return sum(1 for f in self.all_fields() if not f.read_only)


# ---------------------------------------------------------------------------
# PDF packet inspection helpers
# ---------------------------------------------------------------------------


def detect_xfa_packets(pdf_doc: "pymupdf.Document") -> dict[str, int]:
    """Return ``{packet_name: stream_xref}`` if ``pdf_doc`` contains an XFA form.

    Returns an empty dict for non-XFA PDFs. For single-stream XDP forms, returns
    ``{"xdp": xref}``.
    """
    try:
        cat = pdf_doc.pdf_catalog()
        if not cat:
            return {}
        acro_type, acro_val = pdf_doc.xref_get_key(cat, "AcroForm")
        if acro_type == "xref":
            m = _XREF_RE.search(acro_val)
            if not m:
                return {}
            acro_xref = int(m.group(1))
            xfa_type, xfa_val = pdf_doc.xref_get_key(acro_xref, "XFA")
        elif acro_type == "dict":
            xfa_type, xfa_val = pdf_doc.xref_get_key(cat, "AcroForm/XFA")
        else:
            return {}

        if xfa_type == "array":
            packets: dict[str, int] = {}
            for name, xref_s in _XFA_ARRAY_PAIR_RE.findall(xfa_val):
                packets[name] = int(xref_s)
            return packets
        if xfa_type == "xref":
            m = _XREF_RE.search(xfa_val)
            if m:
                return {"xdp": int(m.group(1))}
    except Exception:
        log.debug("XFA detection failed", exc_info=True)
    return {}


def is_dynamic_xfa_pdf(pdf_doc: "pymupdf.Document") -> bool:
    """Return ``True`` when ``pdf_doc`` is a Dynamic XFA form needing an XFA UI."""
    packets = detect_xfa_packets(pdf_doc)
    if not packets:
        return False
    try:
        cat = pdf_doc.pdf_catalog()
        nr_type, nr_val = pdf_doc.xref_get_key(cat, "NeedsRendering")
        if nr_type == "bool" and nr_val.strip().lower() == "true":
            return True
    except Exception:
        pass
    try:
        if len(pdf_doc) == 1:
            text = pdf_doc[0].get_text("text").lower()
            if any(marker in text for marker in _PLACEHOLDER_MARKERS):
                return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Datasets XML helpers
# ---------------------------------------------------------------------------


def _find_or_create_data_root(datasets_root: ET.Element, root_name: str) -> ET.Element:
    """Return the ``<root>`` data element inside ``<xfa:datasets><xfa:data>``."""
    data_el: ET.Element | None = None
    for child in datasets_root:
        if _short_tag(child.tag) == "data":
            data_el = child
            break
    if data_el is None:
        data_el = ET.SubElement(datasets_root, f"{{{XFA_DATA_NS}}}data")

    for child in data_el:
        if _short_tag(child.tag) == root_name:
            return child
    return ET.SubElement(data_el, root_name)


def _children_named(parent: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in parent if _short_tag(c.tag) == name]


def _get_dataset_element(
    data_root: ET.Element, data_path: DataPath, *, create: bool = False
) -> ET.Element | None:
    """Locate (or create) the XML element at ``data_path`` inside ``data_root``."""
    if not data_path:
        return None
    start_idx = 0
    if _short_tag(data_root.tag) == data_path[0][0]:
        start_idx = 1

    curr = data_root
    for seg_name, occ_idx in data_path[start_idx:]:
        matches = _children_named(curr, seg_name)
        if occ_idx < len(matches):
            curr = matches[occ_idx]
        elif create:
            while len(matches) <= occ_idx:
                new_el = ET.SubElement(curr, seg_name)
                matches.append(new_el)
            curr = matches[occ_idx]
        else:
            return None
    return curr


# ---------------------------------------------------------------------------
# XfaDocument
# ---------------------------------------------------------------------------


class XfaDocument:
    """Parsed, editable representation of a PDF's XFA template and datasets."""

    def __init__(
        self,
        *,
        packets: dict[str, int],
        template_root: ET.Element,
        datasets_root: ET.Element,
        is_dynamic: bool,
        single_xdp_root: ET.Element | None = None,
    ):
        self.packets: dict[str, int] = dict(packets)
        self._template_root = template_root
        self._datasets_root = datasets_root
        self._single_xdp_root = single_xdp_root
        self.is_dynamic = is_dynamic
        self.dirty = False

        if "}" in template_root.tag:
            self._ns_prefix = template_root.tag.split("}", 1)[0] + "}"
        else:
            self._ns_prefix = ""

        top_subform = template_root.find(f"{self._ns_prefix}subform")
        self.root_name = (
            top_subform.attrib.get("name", "form1")
            if top_subform is not None
            else "form1"
        )
        self._top_subform = top_subform
        self._data_root = _find_or_create_data_root(self._datasets_root, self.root_name)

        self.page_w_pt: float = 612.0
        self.page_h_pt: float = 792.0
        self.content_w_pt: float = 576.0
        self.content_h_pt: float = 756.0
        self.margin_x_pt: float = 18.0
        self.margin_y_pt: float = 18.0
        self._parse_page_geometry()

        self.sections: list[XfaSection] = []
        self._fields_by_path: dict[DataPath, list[XfaField]] = {}
        self._global_fields_by_name: dict[str, list[XfaField]] = {}
        self._id_counter = 0

        self._rebuild_sections()

    def _parse_page_geometry(self) -> None:
        if self._top_subform is None:
            return
        pa = self._top_subform.find(
            f"{self._ns_prefix}pageSet/{self._ns_prefix}pageArea"
        )
        if pa is None:
            return
        med = pa.find(f"{self._ns_prefix}medium")
        if med is not None:
            sw = _parse_measure_pt(med.attrib.get("short"))
            lh = _parse_measure_pt(med.attrib.get("long"))
            if sw > 100 and lh > 100:
                if med.attrib.get("orientation") == "landscape":
                    self.page_w_pt, self.page_h_pt = lh, sw
                else:
                    self.page_w_pt, self.page_h_pt = sw, lh
        ca = pa.find(f"{self._ns_prefix}contentArea")
        if ca is not None:
            cw = _parse_measure_pt(ca.attrib.get("w"))
            ch = _parse_measure_pt(ca.attrib.get("h"))
            cx = _parse_measure_pt(ca.attrib.get("x"))
            cy = _parse_measure_pt(ca.attrib.get("y"))
            if cw > 100:
                self.content_w_pt = cw
            if ch > 100:
                self.content_h_pt = ch
            if cx > 0:
                self.margin_x_pt = cx
            if cy > 0:
                self.margin_y_pt = cy

    # -- construction from PyMuPDF ------------------------------------------

    @classmethod
    def from_pdf(cls, pdf_doc: "pymupdf.Document") -> "XfaDocument | None":
        """Parse the XFA packets of ``pdf_doc``, or return ``None`` if not XFA."""
        packets = detect_xfa_packets(pdf_doc)
        if not packets:
            return None
        dynamic = is_dynamic_xfa_pdf(pdf_doc)

        if "xdp" in packets and "template" not in packets:
            raw = pdf_doc.xref_stream(packets["xdp"])
            xdp_root = ET.fromstring(raw)
            template_root = None
            datasets_root = None
            for child in xdp_root:
                tag = _short_tag(child.tag)
                if tag == "template":
                    template_root = child
                elif tag == "datasets":
                    datasets_root = child
            if template_root is None:
                return None
            if datasets_root is None:
                datasets_root = ET.SubElement(xdp_root, f"{{{XFA_DATA_NS}}}datasets")
            return cls(
                packets=packets,
                template_root=template_root,
                datasets_root=datasets_root,
                is_dynamic=dynamic,
                single_xdp_root=xdp_root,
            )

        tmpl_xref = packets.get("template")
        if tmpl_xref is None:
            return None
        tmpl_bytes = pdf_doc.xref_stream(tmpl_xref)
        template_root = ET.fromstring(tmpl_bytes)

        ds_xref = packets.get("datasets")
        if ds_xref is not None:
            ds_bytes = pdf_doc.xref_stream(ds_xref)
            datasets_root = ET.fromstring(ds_bytes)
        else:
            datasets_root = ET.Element(f"{{{XFA_DATA_NS}}}datasets")

        return cls(
            packets=packets,
            template_root=template_root,
            datasets_root=datasets_root,
            is_dynamic=dynamic,
        )

    # -- template walking & binding -----------------------------------------

    def _next_id(self, name: str) -> str:
        self._id_counter += 1
        return f"xfa_{self._id_counter}_{name or 'field'}"

    def _rebuild_sections(self) -> None:
        self.sections = []
        self._fields_by_path = {}
        self._global_fields_by_name = {}
        self._id_counter = 0

        if self._top_subform is None:
            return

        root_path: DataPath = ((self.root_name, 0),)
        direct_subforms = [
            c for c in self._top_subform if _short_tag(c.tag) == "subform"
        ]

        if not direct_subforms:
            items = self._build_children(self._top_subform, root_path)
            if items:
                self.sections.append(
                    XfaSection(
                        name=self.root_name,
                        title=_humanize_name(self.root_name),
                        presence=self._top_subform.attrib.get("presence", "visible"),
                        items=items,
                    )
                )
            return

        for sf in direct_subforms:
            sf_name = sf.attrib.get("name", "")
            sf_pres = sf.attrib.get("presence", "visible")
            sf_path = root_path + ((sf_name, 0),) if sf_name else root_path
            items = self._build_children(sf, sf_path)
            if not items:
                continue
            title = _humanize_name(sf_name) if sf_name else "General"
            self.sections.append(
                XfaSection(
                    name=sf_name or "Section",
                    title=title,
                    presence=sf_pres,
                    layout=sf.attrib.get("layout", "position"),
                    w_pt=_parse_measure_pt(sf.attrib.get("w")) or self.content_w_pt,
                    items=items,
                )
            )

    def _build_children(
        self, parent_el: ET.Element, parent_path: DataPath
    ) -> list[XfaField | XfaTextBlock | XfaImageBlock | XfaGroup]:
        items: list[XfaField | XfaTextBlock | XfaImageBlock | XfaGroup] = []
        child_name_counts: dict[str, int] = {}

        for child in parent_el:
            tag = _short_tag(child.tag)
            if tag == "draw":
                block = self._build_draw(child)
                if block is not None:
                    items.append(block)
            elif tag == "field":
                f = self._build_field(child, parent_path, child_name_counts)
                if f is not None:
                    items.append(f)
            elif tag == "exclGroup":
                eg = self._build_excl_group(child, parent_path, child_name_counts)
                if eg is not None:
                    items.append(eg)
            elif tag == "subform":
                groups = self._build_subform(child, parent_path)
                items.extend(groups)
        return items

    def _build_draw(self, child: ET.Element) -> XfaTextBlock | XfaImageBlock | None:
        name = child.attrib.get("name", "")
        presence = child.attrib.get("presence", "visible")
        x_pt = _parse_measure_pt(child.attrib.get("x"))
        y_pt = _parse_measure_pt(child.attrib.get("y"))
        w_pt = _parse_measure_pt(child.attrib.get("w"))
        h_pt = _parse_measure_pt(child.attrib.get("h"))

        # 1. Embedded image (e.g. FDA monogram)
        img = _extract_draw_image(child, self._ns_prefix)
        if img is not None:
            return img

        bg_color = _extract_bg_color(child, self._ns_prefix)
        border_visible = _extract_border_visible(child, self._ns_prefix)
        low_name = name.lower()

        # 2. Horizontal divider bar (e.g. TopBorder, BottomBorder)
        if low_name in ("topborder", "bottomborder") and bg_color:
            return XfaTextBlock(
                text="",
                presence=presence,
                bg_color=bg_color,
                is_divider=True,
                name=name,
                x_pt=x_pt,
                y_pt=y_pt,
                w_pt=w_pt,
                h_pt=h_pt,
            )

        # 3. Indicator bars & layout spacers (YesIndicator, NoIndicator, OptionalIndicator, Fill)
        if "indicator" in low_name or low_name == "fill":
            if w_pt > 0 or h_pt > 0:
                return XfaTextBlock(
                    text="",
                    presence=presence,
                    bg_color=bg_color,
                    is_indicator=True,
                    name=name,
                    x_pt=x_pt,
                    y_pt=y_pt,
                    w_pt=w_pt,
                    h_pt=h_pt,
                )
            return None

        # 4. Text or rich HTML draw
        plain, html_str = _extract_draw_content(child, self._ns_prefix)
        if _is_decorative_draw(name, plain):
            return None

        size_pt, weight, font_color = _extract_font_style(child, self._ns_prefix)
        h_align = _extract_halign(child, self._ns_prefix)
        is_heading = (
            len(plain) <= 120
            and (
                "title" in low_name
                or "header" in low_name
                or "heading" in low_name
                or weight == "bold"
                or size_pt >= 13.0
                or bool(bg_color)
            )
        )
        return XfaTextBlock(
            text=plain,
            is_heading=is_heading,
            presence=presence,
            html_content=html_str,
            font_size_pt=size_pt,
            font_weight=weight,
            font_color=font_color,
            bg_color=bg_color,
            h_align=h_align,
            name=name,
            x_pt=x_pt,
            y_pt=y_pt,
            w_pt=w_pt,
            h_pt=h_pt,
            border_visible=border_visible,
        )

    def _build_subform(
        self, sf: ET.Element, parent_path: DataPath
    ) -> list[XfaField | XfaTextBlock | XfaImageBlock | XfaGroup]:
        sf_name = sf.attrib.get("name", "")
        sf_pres = sf.attrib.get("presence", "visible")
        sf_layout = sf.attrib.get("layout", "position")
        sf_bg = _extract_bg_color(sf, self._ns_prefix)
        sf_x = _parse_measure_pt(sf.attrib.get("x"))
        sf_y = _parse_measure_pt(sf.attrib.get("y"))
        sf_w = _parse_measure_pt(sf.attrib.get("w"))
        sf_h = _parse_measure_pt(sf.attrib.get("h"))
        repeatable, min_occur, max_occur = _parse_occur(sf, self._ns_prefix)

        if not sf_name:
            return self._build_children(sf, parent_path)

        parent_data_el = _get_dataset_element(self._data_root, parent_path, create=False)
        existing_count = (
            len(_children_named(parent_data_el, sf_name))
            if parent_data_el is not None
            else 0
        )

        if repeatable:
            instance_count = max(existing_count, max(1, min_occur))
            groups: list[XfaField | XfaTextBlock | XfaImageBlock | XfaGroup] = []
            for idx in range(instance_count):
                inst_path = parent_path + ((sf_name, idx),)
                children = self._build_children(sf, inst_path)
                if not children and existing_count == 0:
                    continue
                groups.append(
                    XfaGroup(
                        name=sf_name,
                        title=_humanize_name(sf_name),
                        data_path=inst_path,
                        repeatable=True,
                        min_occur=min_occur,
                        max_occur=max_occur,
                        instance_index=idx,
                        instance_count=instance_count,
                        presence=sf_pres,
                        layout=sf_layout,
                        bg_color=sf_bg,
                        x_pt=sf_x,
                        y_pt=sf_y,
                        w_pt=sf_w,
                        h_pt=sf_h,
                        items=children,
                        _template_el=sf,
                    )
                )
            return groups

        sf_path = parent_path + ((sf_name, 0),)
        children = self._build_children(sf, sf_path)
        if not children:
            return []
        return [
            XfaGroup(
                name=sf_name,
                title=_humanize_name(sf_name),
                data_path=sf_path,
                repeatable=False,
                min_occur=min_occur,
                max_occur=max_occur,
                instance_index=0,
                instance_count=1,
                presence=sf_pres,
                layout=sf_layout,
                bg_color=sf_bg,
                x_pt=sf_x,
                y_pt=sf_y,
                w_pt=sf_w,
                h_pt=sf_h,
                items=children,
                _template_el=sf,
            )
        ]

    def _build_field(
        self,
        el: ET.Element,
        parent_path: DataPath,
        sibling_counts: dict[str, int],
    ) -> XfaField | XfaTextBlock | None:
        ui = el.find(f"{self._ns_prefix}ui")
        if ui is None or len(ui) == 0:
            return None
        ui_child = ui[0]
        ui_tag = _short_tag(ui_child.tag)

        x_pt = _parse_measure_pt(el.attrib.get("x"))
        y_pt = _parse_measure_pt(el.attrib.get("y"))
        w_pt = _parse_measure_pt(el.attrib.get("w"))
        h_pt = _parse_measure_pt(el.attrib.get("h"))

        if ui_tag == "button":
            btn_name = el.attrib.get("name", "")
            btn_pres = el.attrib.get("presence", "visible")
            raw_cap = _extract_caption(el, self._ns_prefix)
            low_name = btn_name.lower()
            low_cap = raw_cap.lower()
            bg_col = _extract_bg_color(el, self._ns_prefix)
            b_vis = _extract_border_visible(el, self._ns_prefix)

            if raw_cap.startswith("?") or "tips" in low_name or "helptext" in low_name:
                action_kind = "help"
                cap_disp = "?"
                help_txt = _extract_button_help_text(el, self._ns_prefix)
            elif "addattachment" in low_name or "add attachment" in low_cap:
                action_kind = "add_attachment"
                cap_disp = raw_cap or "Add Attachment"
                help_txt = ""
            elif "openattachment" in low_name or "open attachment" in low_cap:
                action_kind = "open_attachment"
                cap_disp = raw_cap or "Open Attachment"
                help_txt = ""
            elif "deleteattachment" in low_name or "delete attachment" in low_cap:
                action_kind = "delete_attachment"
                cap_disp = raw_cap or "Delete Attachment"
                help_txt = ""
            elif low_name.startswith("add") or low_cap.startswith("add "):
                action_kind = "add_instance"
                cap_disp = raw_cap or _humanize_name(btn_name)
                help_txt = ""
            elif low_name.startswith("delete") or low_name.startswith("remove") or low_cap.startswith("delete "):
                action_kind = "remove_instance"
                cap_disp = raw_cap or _humanize_name(btn_name)
                help_txt = ""
            else:
                action_kind = "generic"
                cap_disp = raw_cap or _humanize_name(btn_name)
                help_txt = _extract_button_help_text(el, self._ns_prefix)

            return XfaButton(
                name=btn_name,
                caption=cap_disp,
                action_kind=action_kind,
                help_text=help_txt,
                bg_color=bg_col,
                border_visible=b_vis,
                presence=btn_pres,
                x_pt=x_pt,
                y_pt=y_pt,
                w_pt=w_pt,
                h_pt=h_pt,
                target_path=parent_path,
            )

        bind_match, _bind_ref = _parse_bind(el, self._ns_prefix)
        name = el.attrib.get("name", "")
        presence = el.attrib.get("presence", "visible")

        # Unbound rich-text/static display fields (e.g. eSTAR FAQ & Version History)
        if bind_match == "none" or not name:
            plain, html_str = _extract_draw_content(el, self._ns_prefix)
            if plain:
                size_pt, weight, font_color = _extract_font_style(el, self._ns_prefix)
                return XfaTextBlock(
                    text=plain,
                    is_heading=False,
                    presence=presence,
                    html_content=html_str,
                    font_size_pt=size_pt,
                    font_weight=weight,
                    font_color=font_color,
                    bg_color=_extract_bg_color(el, self._ns_prefix),
                    h_align=_extract_halign(el, self._ns_prefix),
                    name=name,
                    x_pt=x_pt,
                    y_pt=y_pt,
                    w_pt=w_pt,
                    h_pt=h_pt,
                )
            return None

        occ = sibling_counts.get(name, 0)
        sibling_counts[name] = occ + 1
        data_path = parent_path + ((name, occ),)

        access = el.attrib.get("access", "open")
        read_only = access in ("readOnly", "protected", "nonInteractive")
        label = _extract_caption(el, self._ns_prefix)
        tooltip = _extract_tooltip(el, self._ns_prefix)

        validate = el.find(f"{self._ns_prefix}validate")
        required = (
            validate is not None and validate.attrib.get("nullTest") == "error"
        )

        kind = "text"
        multiline = False
        maxlen = 0
        options: list[XfaOption] = []
        on_value = "1"
        off_value = "0"

        if ui_tag == "textEdit":
            multiline = ui_child.attrib.get("multiLine") == "1"
            kind = "multiline" if multiline else "text"
            val_el = el.find(f"{self._ns_prefix}value")
            if val_el is not None:
                t_el = val_el.find(f"{self._ns_prefix}text")
                if t_el is not None and t_el.attrib.get("maxChars"):
                    try:
                        maxlen = int(t_el.attrib["maxChars"])
                    except ValueError:
                        maxlen = 0
        elif ui_tag == "choiceList":
            kind = "combobox"
            options = self._parse_choice_options(el)
        elif ui_tag == "checkButton":
            kind = "checkbox"
            on_value, off_value = self._parse_checkbox_values(el)
        elif ui_tag == "numericEdit":
            kind = "numeric"
        elif ui_tag == "dateTimeEdit":
            kind = "date"
        elif ui_tag == "signature":
            kind = "signature"
            read_only = True
        elif ui_tag == "imageEdit":
            return None
        else:
            kind = "text"

        bound_val = self._read_dataset_value(data_path, bind_match, name)
        if bound_val is None:
            bound_val = _extract_default_value(el, self._ns_prefix)

        cap_placement, cap_reserve_pt = _extract_caption_layout(el, self._ns_prefix)
        f_size_pt, _, _ = _extract_font_style(el, self._ns_prefix)
        xfa_field = XfaField(
            field_id=self._next_id(name),
            name=name,
            data_path=data_path,
            kind=kind,
            label=label,
            tooltip=tooltip,
            value=bound_val,
            options=options,
            on_value=on_value,
            off_value=off_value,
            multiline=multiline,
            maxlen=maxlen,
            read_only=read_only,
            required=required,
            bind_match=bind_match,
            presence=presence,
            x_pt=x_pt,
            y_pt=y_pt,
            w_pt=w_pt,
            h_pt=h_pt,
            caption_placement=cap_placement,
            caption_reserve_pt=cap_reserve_pt,
            font_size_pt=f_size_pt,
        )
        self._register_field(xfa_field)
        return xfa_field

    def _build_excl_group(
        self,
        eg: ET.Element,
        parent_path: DataPath,
        sibling_counts: dict[str, int],
    ) -> XfaField | None:
        name = eg.attrib.get("name", "")
        bind_match, _ = _parse_bind(eg, self._ns_prefix)
        if bind_match == "none" or not name:
            return None

        occ = sibling_counts.get(name, 0)
        sibling_counts[name] = occ + 1
        data_path = parent_path + ((name, occ),)

        options: list[XfaOption] = []
        for child in eg.findall(f"{self._ns_prefix}field"):
            opt_label = _extract_caption(child, self._ns_prefix) or _humanize_name(
                child.attrib.get("name", "")
            )
            opt_val = ""
            items_el = child.find(f"{self._ns_prefix}items")
            if items_el is not None and len(items_el) > 0 and items_el[0].text is not None:
                opt_val = items_el[0].text
            else:
                opt_val = opt_label
            options.append(XfaOption(label=opt_label, value=opt_val))

        if not options:
            return None

        label = _extract_caption(eg, self._ns_prefix)
        tooltip = _extract_tooltip(eg, self._ns_prefix)
        access = eg.attrib.get("access", "open")
        read_only = access in ("readOnly", "protected", "nonInteractive")
        presence = eg.attrib.get("presence", "visible")

        bound_val = self._read_dataset_value(data_path, bind_match, name)
        if bound_val is None:
            bound_val = _extract_default_value(eg, self._ns_prefix)

        xfa_field = XfaField(
            field_id=self._next_id(name),
            name=name,
            data_path=data_path,
            kind="radio",
            label=label,
            tooltip=tooltip,
            value=bound_val,
            options=options,
            read_only=read_only,
            bind_match=bind_match,
            presence=presence,
            x_pt=_parse_measure_pt(eg.attrib.get("x")),
            y_pt=_parse_measure_pt(eg.attrib.get("y")),
            w_pt=_parse_measure_pt(eg.attrib.get("w")),
            h_pt=_parse_measure_pt(eg.attrib.get("h")),
        )
        self._register_field(xfa_field)
        return xfa_field

    def _parse_choice_options(self, el: ET.Element) -> list[XfaOption]:
        items_els = el.findall(f"{self._ns_prefix}items")
        display_list: list[str] = []
        save_list: list[str] = []
        for ie in items_els:
            vals = [c.text if c.text is not None else "" for c in ie]
            if ie.attrib.get("save") == "1":
                save_list = vals
            elif not display_list:
                display_list = vals
        if not display_list and save_list:
            display_list = list(save_list)
        if not save_list:
            save_list = list(display_list)
        options: list[XfaOption] = []
        for idx, disp in enumerate(display_list):
            val = save_list[idx] if idx < len(save_list) else disp
            options.append(XfaOption(label=disp.strip() or "(Blank)", value=val))
        return options

    def _parse_checkbox_values(self, el: ET.Element) -> tuple[str, str]:
        items_el = el.find(f"{self._ns_prefix}items")
        if items_el is None:
            return "1", "0"
        vals = [c.text if c.text is not None else "" for c in items_el]
        on_val = vals[0] if len(vals) >= 1 and vals[0] != "" else "1"
        off_val = vals[1] if len(vals) >= 2 else "0"
        return on_val, off_val

    def _register_field(self, xfa_field: XfaField) -> None:
        self._fields_by_path.setdefault(xfa_field.data_path, []).append(xfa_field)
        if xfa_field.bind_match == "global":
            self._global_fields_by_name.setdefault(xfa_field.name, []).append(xfa_field)

    def _read_dataset_value(
        self, data_path: DataPath, bind_match: str, name: str
    ) -> str | None:
        el = _get_dataset_element(self._data_root, data_path, create=False)
        if el is not None:
            return el.text or ""
        if bind_match == "global":
            for cand in self._data_root.iter():
                if _short_tag(cand.tag) == name and cand.text:
                    return cand.text
        return None

    # -- public read/write API ----------------------------------------------

    def all_fields(self) -> list[XfaField]:
        out: list[XfaField] = []
        for sec in self.sections:
            out.extend(sec.all_fields())
        return out

    def find_field(self, data_path: DataPath) -> XfaField | None:
        matches = self._fields_by_path.get(data_path)
        return matches[0] if matches else None

    def get_value(self, data_path: DataPath) -> str:
        f = self.find_field(data_path)
        if f is not None:
            return f.value
        el = _get_dataset_element(self._data_root, data_path, create=False)
        return (el.text or "") if el is not None else ""

    def set_value(self, data_path: DataPath, value: str) -> bool:
        """Update the field value in both the parsed model and ``datasets`` XML."""
        el = _get_dataset_element(self._data_root, data_path, create=True)
        if el is None:
            return False
        new_text = str(value) if value is not None else ""
        el.text = new_text

        fields = self._fields_by_path.get(data_path, [])
        for f in fields:
            f.value = new_text
            if f.bind_match == "global":
                for gf in self._global_fields_by_name.get(f.name, []):
                    gf.value = new_text
                    gel = _get_dataset_element(self._data_root, gf.data_path, create=True)
                    if gel is not None:
                        gel.text = new_text

        self.dirty = True
        return True

    def add_instance(self, group_data_path: DataPath) -> int:
        """Append a new instance of a repeating subform in ``datasets`` and rebuild."""
        if len(group_data_path) < 2:
            return -1
        parent_path = group_data_path[:-1]
        seg_name = group_data_path[-1][0]
        parent_el = _get_dataset_element(self._data_root, parent_path, create=True)
        if parent_el is None:
            return -1

        existing = _children_named(parent_el, seg_name)
        if existing:
            last_idx = list(parent_el).index(existing[-1])
            new_el = ET.Element(seg_name)
            parent_el.insert(last_idx + 1, new_el)
            new_occ = len(existing)
        else:
            ET.SubElement(parent_el, seg_name)
            ET.SubElement(parent_el, seg_name)
            new_occ = 1

        self.dirty = True
        self._rebuild_sections()
        return new_occ

    def remove_instance(self, group_data_path: DataPath) -> bool:
        """Remove a repeating subform instance from ``datasets`` and rebuild."""
        if len(group_data_path) < 2:
            return False
        parent_path = group_data_path[:-1]
        seg_name, occ_idx = group_data_path[-1]
        parent_el = _get_dataset_element(self._data_root, parent_path, create=False)
        if parent_el is None:
            return False

        existing = _children_named(parent_el, seg_name)
        if occ_idx >= len(existing) or len(existing) <= 1:
            return False

        parent_el.remove(existing[occ_idx])
        self.dirty = True
        self._rebuild_sections()
        return True

    # -- XML import/export & PDF persistence --------------------------------

    def serialize_datasets(self) -> bytes:
        """Serialize the ``datasets`` XML packet as UTF-8 bytes."""
        return ET.tostring(self._datasets_root, encoding="utf-8", xml_declaration=False)

    def export_data_xml(self) -> bytes:
        """Export the full XFA datasets XML with an XML declaration."""
        return ET.tostring(self._datasets_root, encoding="utf-8", xml_declaration=True)

    def import_data_xml(self, xml_bytes: bytes) -> int:
        """Import an XFA ``datasets`` (or bare ``<root>``) XML document.

        Returns the number of non-empty fields populated after import.
        """
        imported = ET.fromstring(xml_bytes)
        tag = _short_tag(imported.tag)
        if tag == "datasets":
            self._datasets_root = imported
            self._data_root = _find_or_create_data_root(
                self._datasets_root, self.root_name
            )
        elif tag == "data":
            self._datasets_root = ET.Element(f"{{{XFA_DATA_NS}}}datasets")
            self._datasets_root.append(imported)
            self._data_root = _find_or_create_data_root(
                self._datasets_root, self.root_name
            )
        else:
            self._datasets_root = ET.Element(f"{{{XFA_DATA_NS}}}datasets")
            data_el = ET.SubElement(self._datasets_root, f"{{{XFA_DATA_NS}}}data")
            data_el.append(copy.deepcopy(imported))
            self._data_root = _find_or_create_data_root(
                self._datasets_root, self.root_name
            )

        if self._single_xdp_root is not None:
            for idx, child in enumerate(list(self._single_xdp_root)):
                if _short_tag(child.tag) == "datasets":
                    self._single_xdp_root.remove(child)
                    self._single_xdp_root.insert(idx, self._datasets_root)
                    break

        self.dirty = True
        self._rebuild_sections()
        return sum(1 for f in self.all_fields() if f.is_filled)

    def apply_to_pdf(self, pdf_doc: "pymupdf.Document") -> None:
        """Write the updated ``datasets`` XML back into ``pdf_doc``."""
        if self._single_xdp_root is not None and "xdp" in self.packets:
            payload = ET.tostring(
                self._single_xdp_root, encoding="utf-8", xml_declaration=True
            )
            pdf_doc.update_stream(self.packets["xdp"], payload)
            return

        ds_xref = self.packets.get("datasets")
        if ds_xref is None:
            self.refresh_packet_xrefs(pdf_doc)
            ds_xref = self.packets.get("datasets")
        if ds_xref is None:
            raise ValueError("PDF does not contain a writable XFA datasets packet.")
        pdf_doc.update_stream(ds_xref, self.serialize_datasets())

    def refresh_packet_xrefs(self, pdf_doc: "pymupdf.Document") -> None:
        """Re-read packet xrefs from ``pdf_doc`` after a full-rewrite save."""
        fresh = detect_xfa_packets(pdf_doc)
        if fresh:
            self.packets = fresh
