"""Emberleaf's warm palette, derived from the ember-shard application icon."""

from __future__ import annotations

from PySide6.QtGui import QColor

#: Palette keys shared by both themes so widgets can be styled uniformly.
DARK = {
    "window": "#1d120a",
    "base": "#2b1a10",
    "surface": "#33200f",
    "surface_alt": "#4a2c17",
    "border": "#5d3a1e",
    "text": "#fff3d6",
    "text_dim": "#c9a980",
    "accent": "#ff6f00",
    "accent_hi": "#ff8f00",
    "accent2": "#ffd54f",
    "accent2_hi": "#ffca28",
    "canvas": "#150c06",
    "page": "#fffdf7",
    "page_edge": "#6b421f",
}

LIGHT = {
    "window": "#fdf6e8",
    "base": "#fffdf7",
    "surface": "#f7ead2",
    "surface_alt": "#efdcbc",
    "border": "#d9bf96",
    "text": "#3a2412",
    "text_dim": "#7d5c3a",
    "accent": "#ff6f00",
    "accent_hi": "#ff8f00",
    "accent2": "#ffca28",
    "accent2_hi": "#ffb300",
    "canvas": "#e8d7ba",
    "page": "#ffffff",
    "page_edge": "#b9976c",
}

PALETTES = {"dark": DARK, "light": LIGHT}

#: Default ink colours offered by the annotation tools, matching the icon.
TEXT_COLORS = ["#fff3d6", "#ff6f00", "#ffd54f", "#2b1a10", "#d32f2f", "#1565c0"]
HIGHLIGHT_COLORS = ["#ffd54f", "#ff8f00", "#aed581", "#4fc3f7", "#f48fb1", "#ffffff"]

DEFAULT_TEXT_COLOR = "#ff6f00"
DEFAULT_HIGHLIGHT_COLOR = "#ffd54f"


def palette(name: str) -> dict[str, str]:
    return PALETTES.get(name, DARK)


def qcolor(value: str) -> QColor:
    return QColor(value)


def to_pdf_rgb(value: str) -> tuple[float, float, float]:
    """Hex colour -> the 0..1 RGB triple PyMuPDF wants."""
    color = QColor(value)
    return (color.redF(), color.greenF(), color.blueF())
