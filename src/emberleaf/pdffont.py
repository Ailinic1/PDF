"""Qt fonts backed by the very font programs MuPDF puts into the PDF.

Emberleaf's in-place editors draw text on top of a page that MuPDF rasterised. If Qt
drew that text with a look-alike system font, the glyphs would jump the moment you
started typing. Handing Qt MuPDF's own Base-14 font programs means the editor and the
saved page share one set of outlines, so nothing moves.
"""

from __future__ import annotations

import hashlib
import logging

from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetricsF, QTextCharFormat

from .document import FREETEXT_FONTS, pymupdf
from .textedit import EditFont, TextStyle

log = logging.getLogger(__name__)

#: Font size, in pixels, that the inline editors lay their text out at. The item is
#: then scaled down to PDF points, which keeps metrics precise: Qt quantises font
#: sizes to whole pixels, so laying out at 12 px and scaling would round every advance
#: to within 4% of the truth, while 256 px rounds to within 0.2%.
LAYOUT_PX = 256.0

#: Last-resort families, used only if MuPDF's font data cannot be registered with Qt.
#: Every Base-14 face is here, bold and italic ones included, since page text that
#: cannot keep its own font is set in whichever of them matches its style.
_FALLBACK_FAMILIES = {
    **{short: "Helvetica" for short in ("helv", "hebo", "heit", "hebi")},
    **{short: "Times" for short in ("tiro", "tibo", "tiit", "tibi")},
    **{short: "Courier" for short in ("cour", "cobo", "coit", "cobi")},
}

_families: dict[str, str] = {}


def qt_family(fontname: str) -> str:
    """Qt family name for a PDF base font (``helv``, ``tiro``, ``cour``).

    The font program is pulled out of MuPDF and registered with Qt the first time it
    is asked for; on a typical Linux box the three Base-14 faces arrive as
    Nimbus Sans, Nimbus Roman and Nimbus Mono PS.
    """
    short = fontname if fontname in _FALLBACK_FAMILIES else "helv"
    cached = _families.get(short)
    if cached is not None:
        return cached

    family = _FALLBACK_FAMILIES[short]
    try:
        buffer = bytes(pymupdf.Font(short).buffer)
        font_id = QFontDatabase.addApplicationFontFromData(buffer)
        names = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
        if names:
            family = names[0]
        else:
            log.warning("Qt would not load MuPDF's %s font; falling back to %s", short, family)
    except Exception as exc:  # pragma: no cover - exotic MuPDF builds
        log.warning("could not read MuPDF's %s font (%s); falling back to %s", short, exc, family)

    _families[short] = family
    return family


def register_base14() -> None:
    """Hand Qt all three Base-14 faces, as early in startup as possible.

    Nimbus Sans is usually installed system-wide as well, and the two copies are not
    quite the same: the system one rasterises a little lighter than the one MuPDF draws
    the page with. Whichever Qt resolves first is the one it keeps, so Emberleaf makes
    sure that is MuPDF's, before any text has been laid out.
    """
    for short in ("helv", "tiro", "cour"):
        qt_family(short)


def qt_family_from_buffer(key: str, buffer: bytes, fallback: str = "helv") -> str:
    """Register an arbitrary font program with Qt and return its family name.

    Used when a page's own embedded font is being edited: the caret has to draw with
    the same program the page does, or the text would change shape on being clicked.
    ``key`` is whatever names that program - registering it twice is wasteful, not
    wrong, so the result is cached.
    """
    cached = _families.get(key)
    if cached is not None:
        return cached
    family = qt_family(fallback)
    try:
        font_id = QFontDatabase.addApplicationFontFromData(bytes(buffer))
        names = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
        if names:
            family = names[0]
        else:
            log.debug("Qt would not load the embedded font %s", key)
    except Exception as exc:  # pragma: no cover - damaged font programs
        log.warning("could not hand Qt the embedded font %s: %s", key, exc)
    _families[key] = family
    return family


def layout_font(fontname: str, family: str | None = None) -> QFont:
    """The :data:`LAYOUT_PX`-sized font the inline editors lay text out with."""
    font = QFont(family or qt_family(fontname))
    font.setPixelSize(int(LAYOUT_PX))
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    return font


def label_font(label: str) -> QFont:
    """Same, addressed by the UI's font label (``Helvetica``, ``Times``, ...)."""
    return layout_font(FREETEXT_FONTS.get(label, "helv"))


def edit_font_family(font: EditFont) -> str:
    """Qt family for the face page text is being re-typeset in."""
    if font.buffer:
        key = "program-" + hashlib.sha1(font.buffer).hexdigest()
        return qt_family_from_buffer(key, font.buffer, font.short)
    return qt_family(font.short)


def page_text_format(
    font: EditFont, style: TextStyle, index: int, base_size: float, property_id: int
) -> QTextCharFormat:
    """A character format that draws one style of page text as the page does.

    Sizes are relative to ``base_size``, the size the editor is scaled for, so a
    paragraph's small print and raised marks keep their proportions. Kerning is off
    because MuPDF does not kern what it writes: the editor has to measure the way the
    re-typeset page will.
    """
    pixels = LAYOUT_PX * style.fontsize / max(base_size, 0.5)
    qfont = QFont(edit_font_family(font))
    qfont.setPixelSize(max(int(round(pixels)), 1))
    qfont.setBold(font.bold or (font.source == EditFont.BASE14 and style.bold))
    qfont.setItalic(font.italic or (font.source == EditFont.BASE14 and style.italic))
    qfont.setKerning(False)
    qfont.setHintingPreference(QFont.HintingPreference.PreferNoHinting)

    fmt = QTextCharFormat()
    fmt.setFont(qfont)
    fmt.setForeground(QColor.fromRgbF(*style.color))
    fmt.setProperty(property_id, index)
    if style.rise:
        # Qt raises text by a percentage of the font's height.
        height = QFontMetricsF(qfont).height()
        rise_px = style.rise * LAYOUT_PX / max(base_size, 0.5)
        if height > 0:
            fmt.setBaselineOffset(rise_px / height * 100.0)
    return fmt
