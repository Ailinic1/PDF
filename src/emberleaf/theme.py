"""Emberleaf's neutral gray palettes."""

from __future__ import annotations

import logging
import re

from PySide6.QtGui import QColor, QPalette

from .config import resource_dir

log = logging.getLogger(__name__)

#: Palette keys shared by both themes so widgets can be styled uniformly.
DARK = {
    "window": "#202020",
    "base": "#292929",
    "surface": "#303030",
    "surface_alt": "#3a3a3a",
    "border": "#4b4b4b",
    "text": "#f2f2f2",
    "text_dim": "#b0b0b0",
    "accent": "#858585",
    "accent_hi": "#a0a0a0",
    "accent2": "#c5c5c5",
    "accent2_hi": "#dedede",
    "canvas": "#171717",
    "page": "#fdfdfd",
    "page_edge": "#666666",
}

LIGHT = {
    "window": "#f1f1f1",
    "base": "#fafafa",
    "surface": "#ededed",
    "surface_alt": "#dedede",
    "border": "#c5c5c5",
    "text": "#242424",
    "text_dim": "#666666",
    "accent": "#a9a9a9",
    "accent_hi": "#969696",
    "accent2": "#707070",
    "accent2_hi": "#555555",
    "canvas": "#dedede",
    "page": "#ffffff",
    "page_edge": "#888888",
}

PALETTES = {"dark": DARK, "light": LIGHT}

#: Default ink colours offered by the annotation tools, matching the icon.
TEXT_COLORS = ["#fff3d6", "#ff6f00", "#ffd54f", "#2b1a10", "#d32f2f", "#1565c0"]
HIGHLIGHT_COLORS = ["#ffd54f", "#ff8f00", "#aed581", "#4fc3f7", "#f48fb1", "#ffffff"]
STRIKETHROUGH_COLORS = ["#d32f2f", "#ff6f00", "#ffd54f", "#2b1a10", "#1565c0", "#388e3c"]

DEFAULT_TEXT_COLOR = "#ff6f00"
DEFAULT_HIGHLIGHT_COLOR = "#ffd54f"
DEFAULT_STRIKETHROUGH_COLOR = "#d32f2f"


def palette(name: str) -> dict[str, str]:
    return PALETTES.get(name, DARK)


def qcolor(value: str) -> QColor:
    return QColor(value)


def to_pdf_rgb(value: str) -> tuple[float, float, float]:
    """Hex colour -> the 0..1 RGB triple PyMuPDF wants."""
    color = QColor(value)
    return (color.redF(), color.greenF(), color.blueF())


#: Filename of the token-based stylesheet shared by both themes.
QSS_FILE = "emberleaf.qss"

_FALLBACK_QSS = """
QWidget { background: @window; color: @text; }
QToolButton:checked { background: @accent; color: #202020; }
QGraphicsView { background: @canvas; border: none; }
"""


def load_qss_template() -> str:
    """Read the QSS template, falling back to a minimal inline sheet."""
    path = resource_dir() / "theme" / QSS_FILE
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("could not read %s (%s); using the built-in fallback theme", path, exc)
        return _FALLBACK_QSS


def build_qss(name: str, template: str | None = None) -> str:
    """Substitute a palette into the QSS template.

    Tokens are replaced longest-name-first so ``@accent2_hi`` is not eaten by
    ``@accent2`` or ``@accent``.
    """
    colors = palette(name)
    text = load_qss_template() if template is None else template
    for key in sorted(colors, key=len, reverse=True):
        text = text.replace(f"@{key}", colors[key])
    leftover = set(re.findall(r"@[a-z0-9_]+", text))
    if leftover:
        log.warning("unresolved theme tokens: %s", ", ".join(sorted(leftover)))
    return text


def apply_theme(app, name: str) -> dict[str, str]:
    """Apply a theme to the whole application; returns the palette used.

    A ``QPalette`` is set alongside the stylesheet so widgets Qt draws natively (file
    dialogs, colour dialogs) follow the gray palette too instead of falling back to a
    cold Fusion grey.
    """
    colors = palette(name)
    app.setStyleSheet(build_qss(name))
    app.setPalette(_qpalette(colors))
    return colors


def _qpalette(colors: dict[str, str]) -> QPalette:
    role = QPalette.ColorRole
    result = QPalette()
    result.setColor(role.Window, QColor(colors["window"]))
    result.setColor(role.WindowText, QColor(colors["text"]))
    result.setColor(role.Base, QColor(colors["base"]))
    result.setColor(role.AlternateBase, QColor(colors["surface"]))
    result.setColor(role.Text, QColor(colors["text"]))
    result.setColor(role.PlaceholderText, QColor(colors["text_dim"]))
    result.setColor(role.Button, QColor(colors["surface_alt"]))
    result.setColor(role.ButtonText, QColor(colors["text"]))
    result.setColor(role.Highlight, QColor(colors["accent"]))
    result.setColor(role.HighlightedText, QColor("#202020"))
    result.setColor(role.Link, QColor(colors["accent2"]))
    result.setColor(role.ToolTipBase, QColor(colors["surface_alt"]))
    result.setColor(role.ToolTipText, QColor(colors["text"]))
    result.setColor(
        QPalette.ColorGroup.Disabled, role.Text, QColor(colors["text_dim"])
    )
    result.setColor(
        QPalette.ColorGroup.Disabled, role.ButtonText, QColor(colors["text_dim"])
    )
    return result
