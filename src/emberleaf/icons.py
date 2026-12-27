"""Color-coded 24x24 vector icon set, styled after IndependentCAD's Icon.tsx.

Each glyph is a list of SVG path strings (or ``(path, True)`` for translucent
solid fills) rendered via ``QSvgRenderer`` at 2x HiDPI into a ``QIcon`` with
both normal and disabled pixmaps. Icons are color-coded by functional tool
category so tools can be told apart at a glance without verbose button labels.
"""

from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

GlyphPart = str | tuple[str, bool]

#: Category -> (dark theme hex, light theme hex).
CATEGORY_COLORS: dict[str, tuple[str, str]] = {
    "file": ("#60a5fa", "#1d4ed8"),
    "history": ("#a78bfa", "#6d28d9"),
    "danger": ("#f87171", "#dc2626"),
    "select": ("#38bdf8", "#0369a1"),
    "highlight": ("#fbbf24", "#b45309"),
    "strikethrough": ("#fb7185", "#be123c"),
    "underline": ("#4ade80", "#15803d"),
    "squiggly": ("#fb923c", "#c2410c"),
    "text_box": ("#f59e0b", "#b45309"),
    "edit_text": ("#e879f9", "#a21caf"),
    "view": ("#2dd4bf", "#0f766e"),
    "page": ("#818cf8", "#4338ca"),
    "chrome": ("#9a9a9a", "#525252"),
}

_DISABLED_COLOR: dict[str, str] = {
    "dark": "#565656",
    "light": "#a3a3a3",
}

#: Icon name -> category key in ``CATEGORY_COLORS``.
ICON_CATEGORY: dict[str, str] = {
    # File / Document
    "open": "file",
    "recent": "file",
    "save": "file",
    "save_as": "file",
    "print": "file",
    "properties": "file",
    "file": "file",
    "update": "view",
    # History / Clipboard / Box actions
    "undo": "history",
    "redo": "history",
    "copy": "history",
    "edit_box": "history",
    "delete": "danger",
    # Selection & Navigation tools
    "select": "select",
    "text_select": "select",
    "hand": "select",
    # Markup tools
    "highlight": "highlight",
    "strikethrough": "strikethrough",
    "underline": "underline",
    "squiggly": "squiggly",
    # Redaction tools
    "redact": "danger",
    "apply_redactions": "danger",
    # Text authoring / editing tools
    "text_box": "text_box",
    "edit_text": "edit_text",
    # Page & Rotation
    "nav_back": "page",
    "nav_forward": "page",
    "prev_page": "page",
    "next_page": "page",
    "rotate_left": "page",
    "rotate_right": "page",
    "page_add": "page",
    "page_import": "page",
    "page_extract": "file",
    # View & Panels
    "zoom_in": "view",
    "zoom_out": "view",
    "fit_width": "view",
    "fit_page": "view",
    "actual_size": "view",
    "layout_continuous": "view",
    "layout_single": "view",
    "layout_facing": "view",
    "layout_cover": "view",
    "chapters": "view",
    "annotations": "view",
    "thumbnails": "view",
    "find": "view",
    "theme_dark": "view",
    "theme_light": "view",
    # Chrome
    "more": "chrome",
    "chevron_down": "chrome",
}

#: 24x24 stroke/fill SVG paths, matching IndependentCAD's crisp 1.6px stroke style.
GLYPHS: dict[str, list[GlyphPart]] = {
    # ---- File --------------------------------------------------------------
    "open": [
        "M3 8a1 1 0 0 1 1-1h4.6l1.8 2H19a1 1 0 0 1 1 1v1",
        ("M2.6 11.5h18.8l-2 7.5a1 1 0 0 1-1 .8H5.6a1 1 0 0 1-1-.8z", True),
        "M2.6 11.5h18.8l-2 7.5a1 1 0 0 1-1 .8H5.6a1 1 0 0 1-1-.8z",
    ],
    "recent": [
        "M12 4.5a7.5 7.5 0 1 0 7.5 7.5",
        "M12 4.5V2.5M12 8v4l3 2",
        "M19.5 4.5v4h-4",
    ],
    "save": [
        ("M4 4.5h11.5L20 9v10.5H4z", True),
        "M4 4.5h11.5L20 9v10.5H4z",
        "M8 4.5v5h7",
        "M8 19.5v-6h8v6",
    ],
    "save_as": [
        "M4 4.5h10.5L18.5 8.5v4",
        "M4 4.5v15h7",
        "M7.5 4.5v4.5h6",
        "M13 18.5l5.5-5.5 2 2-5.5 5.5H13z",
    ],
    "print": [
        "M7 9V3.5h10V9",
        ("M7 17H4.5V9h15v8H17", True),
        "M7 17H4.5V9h15v8H17",
        "M7 13.5h10v7H7z",
        "M16.5 11.5h.01",
    ],
    "properties": [
        ("M5.5 3.5h8L18.5 8v12.5h-13z", True),
        "M5.5 3.5h8L18.5 8v12.5h-13z",
        "M13.5 3.5V8h5",
        "M12 11.5h.01",
        "M12 14.5v3.5",
    ],
    "file": [
        ("M5.5 3.5h8L18.5 8v12.5h-13z", True),
        "M5.5 3.5h8L18.5 8v12.5h-13z",
        "M13.5 3.5V8h5",
    ],
    # ---- History / Clipboard / Box actions ---------------------------------
    "undo": [
        "M8.5 6.5 4 11l4.5 4.5",
        "M4 11h9.5a5 5 0 0 1 0 10H9",
    ],
    "redo": [
        "M15.5 6.5 20 11l-4.5 4.5",
        "M20 11h-9.5a5 5 0 0 0 0 10H15",
    ],
    "copy": [
        ("M9 8.5h10.5v11H9z", True),
        "M9 8.5h10.5v11H9z",
        "M15 8.5V4.5H4.5v11H9",
    ],
    "edit_box": [
        "M4 5h16v14H4z",
        "M7.5 14.5l6.5-6.5 2 2-6.5 6.5H7.5z",
    ],
    "delete": [
        "M4.5 6.5h15",
        "M9.5 6.5V4.5h5v2",
        ("M6.5 6.5l1 13h9l1-13", True),
        "M6.5 6.5l1 13h9l1-13",
        "M10 10.5v5.5M14 10.5v5.5",
    ],
    # ---- Selection & Navigation tools --------------------------------------
    "select": [
        ("M6 4l12 8.5-5.5 1.2-2.8 5.3z", True),
        "M6 4l12 8.5-5.5 1.2-2.8 5.3z",
    ],
    # I-beam cursor beside highlighted multi-line text bars (read-only select)
    "text_select": [
        ("M4 6h8.5v3.2H4z", True),
        ("M4 11.4h8.5v3.2H4z", True),
        "M4 7.5h8M4 13h8M4 18h6",
        "M16.5 5h4M16.5 19h4M18.5 5v14",
    ],
    # Open hand for pure panning
    "hand": [
        ("M9 11V5.5a1 1 0 0 1 2 0V11M11 10.5V4.5a1 1 0 0 1 2 0v6M13 10.5V5.5a1 1 0 0 1 2 0v5.5M15 11V7.5a1 1 0 0 1 2 0v7a5.5 5.5 0 0 1-5.5 5.5H10a4.5 4.5 0 0 1-3.8-2.1L4.5 14a1.2 1.2 0 0 1 2-1.3L9 14.5", True),
        "M9 11V5.5a1 1 0 0 1 2 0V11",
        "M11 10.5V4.5a1 1 0 0 1 2 0v6",
        "M13 10.5V5.5a1 1 0 0 1 2 0v5.5",
        "M15 11V7.5a1 1 0 0 1 2 0v7a5.5 5.5 0 0 1-5.5 5.5H10a4.5 4.5 0 0 1-3.8-2.1L4.5 14a1.2 1.2 0 0 1 2-1.3L9 14.5",
    ],
    # ---- Markup tools ------------------------------------------------------
    "highlight": [
        ("M4 17.5h16v3H4z", True),
        "M4 19h16",
        ("M14.5 4.5l5 5-8 8-5-5z", True),
        "M14.5 4.5l5 5-8 8-5-5z",
        "M6.5 12.5l-1.5 4.5 4.5-1.5",
    ],
    "strikethrough": [
        "M4 12h16",
        "M8.5 8.5c0-2 1.5-3.2 3.7-3.2 2 0 3.3.9 3.6 2.5",
        "M15.8 15.2c0 2.1-1.6 3.5-4 3.5-2.1 0-3.6-1-3.9-2.7",
    ],
    "underline": [
        "M7 4.5v7.5a5 5 0 0 0 10 0V4.5",
        "M5 19.5h14",
    ],
    "squiggly": [
        "M7 4.5v6.5a5 5 0 0 0 10 0V4.5",
        "M4 19l2-1.8 2 1.8 2-1.8 2 1.8 2-1.8 2 1.8 2-1.8 2 1.8",
    ],
    # ---- Redaction ---------------------------------------------------------
    "redact": [
        ("M4 6.5h16v11H4z", True),
        "M4 6.5h16v11H4z",
        "M4 6.5l16 11M20 6.5l-16 11",
    ],
    "apply_redactions": [
        ("M4 5.5h16v6.5H4z", True),
        "M4 5.5h16v6.5H4z",
        "M6 16.5l3.5 3.5L18 11.5",
    ],
    # ---- Text authoring / editing ------------------------------------------
    "text_box": [
        ("M4 4.5h16v15H4z", True),
        "M4 4.5h16v15H4z",
        "M8 9h8M12 9v7",
    ],
    "edit_text": [
        "M4 6.5h9M4 11h7M4 15.5h5",
        ("M12.5 16.5l6.2-6.2 2.3 2.3-6.2 6.2-3 .7z", True),
        "M12.5 16.5l6.2-6.2 2.3 2.3-6.2 6.2-3 .7z",
    ],
    # ---- Page & Rotation ---------------------------------------------------
    "nav_back": [
        "M19 12H5",
        "M11 6 5 12l6 6",
    ],
    "nav_forward": [
        "M5 12h14",
        "M13 6l6 6-6 6",
    ],
    "prev_page": [
        "M14.5 6 8.5 12l6 6",
    ],
    "next_page": [
        "M9.5 6 15.5 12l-6 6",
    ],
    "rotate_left": [
        "M7.5 8A7 7 0 1 1 6 15",
        "M7.5 4.5V8H11",
    ],
    "rotate_right": [
        "M16.5 8A7 7 0 1 0 18 15",
        "M16.5 4.5V8H13",
    ],
    "page_add": [
        ("M5.5 3.5h8L18.5 8v12.5h-13z", True),
        "M5.5 3.5h8L18.5 8v12.5h-13z",
        "M13.5 3.5V8h5",
        "M12 11v6M9 14h6",
    ],
    "page_import": [
        ("M9.5 6.5h9v14h-9z", True),
        "M9.5 6.5h9v14h-9z",
        "M14.5 6.5V3.5h-9v14h4",
        "M5 11.5h7M9.5 9l2.5 2.5-2.5 2.5",
    ],
    "page_extract": [
        ("M4.5 4h10v16h-10z", True),
        "M4.5 4h10v16h-10z",
        "M11.5 12h8.5M17 9l3 3-3 3",
    ],
    # ---- View & Panels -----------------------------------------------------
    "zoom_in": [
        ("M10.5 4.5a6 6 0 1 0 0 12 6 6 0 1 0 0-12", True),
        "M10.5 4.5a6 6 0 1 0 0 12 6 6 0 1 0 0-12",
        "M15 15l5 5",
        "M10.5 7.8v5.4M7.8 10.5h5.4",
    ],
    "zoom_out": [
        ("M10.5 4.5a6 6 0 1 0 0 12 6 6 0 1 0 0-12", True),
        "M10.5 4.5a6 6 0 1 0 0 12 6 6 0 1 0 0-12",
        "M15 15l5 5",
        "M7.8 10.5h5.4",
    ],
    "fit_width": [
        "M4 4.5v15M20 4.5v15",
        "M7.5 12h9",
        "M10 9.5 7.5 12l2.5 2.5M14 9.5 16.5 12 14 14.5",
    ],
    "fit_page": [
        "M4 8.5V4h4.5M20 8.5V4h-4.5M4 15.5V20h4.5M20 15.5V20h-4.5",
        ("M8.5 7.5h7v9h-7z", True),
        "M8.5 7.5h7v9h-7z",
    ],
    "actual_size": [
        "M3.5 5.5h17v13h-17z",
        "M7.5 9v6M12 10.5h.01M12 13.5h.01M16.5 9v6",
    ],
    "layout_continuous": [
        ("M6.5 3h11v7.5h-11z", True),
        "M6.5 3h11v7.5h-11z",
        ("M6.5 13.5h11V21h-11z", True),
        "M6.5 13.5h11V21h-11z",
    ],
    "layout_single": [
        ("M6 3.5h12v17H6z", True),
        "M6 3.5h12v17H6z",
        "M9 8h6M9 12h6M9 16h4",
    ],
    "layout_facing": [
        ("M3 4.5h8v15H3z", True),
        "M3 4.5h8v15H3z",
        ("M13 4.5h8v15h-8z", True),
        "M13 4.5h8v15h-8z",
    ],
    "layout_cover": [
        ("M8.5 3h7v6.5h-7z", True),
        "M8.5 3h7v6.5h-7z",
        ("M3.5 12.5h7.5V21H3.5z", True),
        "M3.5 12.5h7.5V21H3.5z",
        ("M13 12.5h7.5V21H13z", True),
        "M13 12.5h7.5V21H13z",
    ],
    "chapters": [
        "M4 5.5h16v13H4z",
        ("M4 5.5h5.5v13H4z", True),
        "M9.5 5.5v13",
        "M12.5 9h5M12.5 12h5M12.5 15h3.5",
    ],
    "annotations": [
        ("M4 5.5h16v11H11l-3.5 3v-3H4z", True),
        "M4 5.5h16v11H11l-3.5 3v-3H4z",
        "M7.5 9.5h9M7.5 12.8h6",
    ],
    "thumbnails": [
        ("M4 4.5h6.5v6.5H4z", True),
        "M4 4.5h6.5v6.5H4z",
        ("M13.5 4.5H20v6.5h-6.5z", True),
        "M13.5 4.5H20v6.5h-6.5z",
        ("M4 13h6.5v6.5H4z", True),
        "M4 13h6.5v6.5H4z",
        ("M13.5 13H20v6.5h-6.5z", True),
        "M13.5 13H20v6.5h-6.5z",
    ],
    "find": [
        ("M10.5 4.5a6 6 0 1 0 0 12 6 6 0 1 0 0-12", True),
        "M10.5 4.5a6 6 0 1 0 0 12 6 6 0 1 0 0-12",
        "M15 15l5 5",
    ],
    "theme_light": [
        ("M12 8a4 4 0 1 0 0 8 4 4 0 1 0 0-8", True),
        "M12 8a4 4 0 1 0 0 8 4 4 0 1 0 0-8",
        "M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6l1.4 1.4M17 17l1.4 1.4M18.4 5.6 17 7M7 17l-1.4 1.4",
    ],
    "theme_dark": [
        ("M19 14.5A7 7 0 1 1 9.5 5a5.5 5.5 0 0 0 9.5 9.5z", True),
        "M19 14.5A7 7 0 1 1 9.5 5a5.5 5.5 0 0 0 9.5 9.5z",
    ],
    "update": [
        "M20 11a8 8 0 0 0-14.5-4.5L4 8",
        "M4 4v4h4",
        "M4 13a8 8 0 0 0 14.5 4.5L20 16",
        "M20 20v-4h-4",
    ],
    # ---- Chrome ------------------------------------------------------------
    "more": [
        "M6 12h.01M12 12h.01M18 12h.01",
    ],
    "chevron_down": [
        "M6 9.5 12 15.5l6-6",
    ],
}


def icon_color(name: str, theme: str = "dark") -> str:
    """Return the category hex colour for ``name`` in ``theme``."""
    category = ICON_CATEGORY.get(name, "chrome")
    dark_hex, light_hex = CATEGORY_COLORS.get(category, CATEGORY_COLORS["chrome"])
    return light_hex if theme == "light" else dark_hex


def _svg_bytes(name: str, color: str) -> bytes:
    parts = GLYPHS.get(name, GLYPHS["file"])
    elements: list[str] = []
    for part in parts:
        if isinstance(part, tuple):
            d, _filled = part
            elements.append(
                f'<path d="{d}" fill="{color}" fill-opacity="0.22" stroke="none"/>'
            )
        else:
            elements.append(f'<path d="{part}"/>')
    body = "".join(elements)
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'fill="none" stroke="{color}" stroke-width="1.75" '
        'stroke-linecap="round" stroke-linejoin="round">'
        f"{body}</svg>"
    )
    return svg.encode("utf-8")


@lru_cache(maxsize=512)
def _render_pixmap(name: str, color: str, size: int) -> QPixmap:
    scale = 2
    px = QPixmap(size * scale, size * scale)
    px.fill(Qt.GlobalColor.transparent)
    px.setDevicePixelRatio(scale)
    renderer = QSvgRenderer(QByteArray(_svg_bytes(name, color)))
    painter = QPainter(px)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    return px


def tool_icon(name: str, theme: str = "dark", size: int = 20, color: str | None = None) -> QIcon:
    """Build a crisp color-coded ``QIcon`` with normal and disabled pixmaps."""
    active_hex = color or icon_color(name, theme)
    disabled_hex = _DISABLED_COLOR["light" if theme == "light" else "dark"]
    icon = QIcon()
    icon.addPixmap(_render_pixmap(name, active_hex, size), QIcon.Mode.Normal, QIcon.State.Off)
    icon.addPixmap(_render_pixmap(name, active_hex, size), QIcon.Mode.Active, QIcon.State.Off)
    icon.addPixmap(_render_pixmap(name, active_hex, size), QIcon.Mode.Selected, QIcon.State.Off)
    icon.addPixmap(_render_pixmap(name, disabled_hex, size), QIcon.Mode.Disabled, QIcon.State.Off)
    return icon
