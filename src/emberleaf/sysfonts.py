"""Finding the installed copy of a font a PDF only carries a subset of.

PDF writers embed just the glyphs a document uses, and LibreOffice and Word go further
and strip the Unicode table out of what they embed, so the page's own font program is
rarely any use for writing *new* words. The same face is often installed on the
machine, though - the document was usually made on one like it - and the installed copy
has every glyph. Asking fontconfig for it keeps an edited word in the face its
neighbours are set in, where the Base-14 stand-ins would only be close.

Only the face itself, or one built to the same metrics (Liberation Serif for Times New
Roman, Carlito for Calibri, ...), is accepted: fontconfig will always suggest
*something*, and a lookalike with different widths would re-wrap the paragraph.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

#: fontconfig weights at or above this are bold (regular is 80, semibold 180, bold 200).
FC_BOLD = 180
#: Single-face formats MuPDF can embed and Qt can lay out alike (a .ttc would need
#: the right face picked out of it).
_FORMATS = (".ttf", ".otf")
_TIMEOUT_S = 5.0

#: Faces a document names but a Linux box rarely has, and the installed faces drawn to
#: the same widths. Keys and values are normalised family names.
METRIC_TWINS = {
    "arial": ("liberationsans", "arimo"),
    "helvetica": ("liberationsans", "arimo", "nimbussans"),
    "timesnewroman": ("liberationserif", "tinos"),
    "times": ("liberationserif", "tinos", "nimbusroman"),
    "couriernew": ("liberationmono", "cousine"),
    "courier": ("liberationmono", "cousine", "nimbusmonops"),
    "calibri": ("carlito",),
    "cambria": ("caladea",),
}

#: Suffixes PDF producers put on PostScript names that name no family.
_NOISE = re.compile(r"(psmt|mt|ps)$")
_STYLE_WORDS = re.compile(
    r"(bolditalic|boldoblique|bold|italic|oblique|regular|roman|book|medium|semibold)$"
)


def normalise(name: str) -> str:
    """A font name with its subset prefix, spaces and punctuation taken out."""
    name = name.split("+")[-1]
    return re.sub(r"[\s\-_,]", "", name).lower()


def _family_of(fontname: str) -> str:
    """The family part of a PostScript name: ``TimesNewRomanPS-BoldMT`` -> ``timesnewroman``."""
    base = fontname.split("+")[-1]
    base = re.split(r"[-,]", base, maxsplit=1)[0]
    base = normalise(base)
    base = _STYLE_WORDS.sub("", base)
    return _NOISE.sub("", base) or base


@lru_cache(maxsize=1)
def _index() -> tuple[dict[str, str], dict[tuple[str, bool, bool], str]]:
    """Installed scalable fonts, by PostScript name and by (family, bold, italic)."""
    by_name: dict[str, str] = {}
    by_family: dict[tuple[str, bool, bool], str] = {}
    tool = shutil.which("fc-list")
    if tool is None:
        return by_name, by_family
    try:
        listing = subprocess.run(
            [tool, "--format", "%{postscriptname}\t%{family[0]}\t%{weight}\t%{slant}\t%{file}\n"],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - broken fontconfig
        log.debug("fc-list failed: %s", exc)
        return by_name, by_family
    for row in listing.splitlines():
        parts = row.split("\t")
        if len(parts) != 5 or not parts[4].lower().endswith(_FORMATS):
            continue
        psname, family, weight, slant, path = parts
        by_name.setdefault(normalise(psname), path)
        try:
            bold = float(weight) >= FC_BOLD
            italic = float(slant) > 0
        except ValueError:
            continue
        by_family.setdefault((normalise(family), bold, italic), path)
    return by_name, by_family


def find(fontname: str, bold: bool, italic: bool) -> str | None:
    """Path of the installed face matching a span's font, or ``None``."""
    by_name, by_family = _index()
    exact = by_name.get(normalise(fontname))
    if exact:
        return exact
    family = _family_of(fontname)
    for candidate in (family, *METRIC_TWINS.get(family, ())):
        path = by_family.get((candidate, bold, italic))
        if path:
            return path
    return None


@lru_cache(maxsize=32)
def load(path: str) -> bytes | None:
    """The font file's bytes, read once."""
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        log.debug("could not read %s: %s", path, exc)
        return None
