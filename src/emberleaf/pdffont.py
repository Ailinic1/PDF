"""Qt fonts backed by the very font programs MuPDF puts into the PDF.

Emberleaf's in-place editors draw text on top of a page that MuPDF rasterised. If Qt
drew that text with a look-alike system font, the glyphs would jump the moment you
started typing. Handing Qt MuPDF's own Base-14 font programs means the editor and the
saved page share one set of outlines, so nothing moves.
"""

from __future__ import annotations

import logging

from PySide6.QtGui import QFont, QFontDatabase

from .document import FREETEXT_FONTS, pymupdf

log = logging.getLogger(__name__)

#: Font size, in pixels, that the inline editors lay their text out at. The item is
#: then scaled down to PDF points, which keeps metrics precise: Qt quantises font
#: sizes to whole pixels, so laying out at 12 px and scaling would round every advance
#: to within 4% of the truth, while 256 px rounds to within 0.2%.
LAYOUT_PX = 256.0

#: Last-resort families, used only if MuPDF's font data cannot be registered with Qt.
_FALLBACK_FAMILIES = {"helv": "Helvetica", "tiro": "Times", "cour": "Courier"}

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
    for short in _FALLBACK_FAMILIES:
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
