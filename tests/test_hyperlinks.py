"""End-to-end check of clickable internal and external PDF hyperlink navigation."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QPoint, QPointF, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QDesktopServices, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import MARGIN, Tool  # noqa: E402
from test_highlight_tool import drag, send, spin  # noqa: E402
from test_text_selection import click, page_to_view  # noqa: E402


def make_linked_pdf(path: Path) -> dict[str, pymupdf.Rect]:
    """Create a 4-page PDF with internal, named, and external links."""
    doc = pymupdf.open()
    for index in range(4):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 72), f"Page {index + 1} Header", fontsize=18)
        page.insert_text((72, 320), f"Section {index + 1}.2 Target Anchor", fontsize=14)

    p0 = doc[0]
    toc_rect = pymupdf.Rect(70, 120, 290, 142)
    p0.insert_text((72, 136), "Jump to Section 3.2 (page 3)", fontsize=12)
    p0.insert_link(
        {
            "kind": pymupdf.LINK_GOTO,
            "from": toc_rect,
            "page": 2,
            "to": pymupdf.Point(72, 320),
        }
    )

    ext_rect = pymupdf.Rect(70, 165, 310, 187)
    p0.insert_text((72, 181), "Visit Reference Manual Online", fontsize=12)
    p0.insert_link(
        {
            "kind": pymupdf.LINK_URI,
            "from": ext_rect,
            "uri": "https://example.com/manual",
        }
    )

    mailto_rect = pymupdf.Rect(70, 205, 290, 227)
    p0.insert_text((72, 221), "Email Support", fontsize=12)
    p0.insert_link(
        {
            "kind": pymupdf.LINK_URI,
            "from": mailto_rect,
            "uri": "mailto:support@example.org",
        }
    )

    js_rect = pymupdf.Rect(70, 245, 250, 267)
    p0.insert_text((72, 261), "Unsafe script link", fontsize=12)
    p0.insert_link(
        {
            "kind": pymupdf.LINK_URI,
            "from": js_rect,
            "uri": "javascript:alert(1)",
        }
    )

    named_rect = pymupdf.Rect(70, 285, 250, 307)
    p0.insert_text((72, 301), "Jump to Last Page", fontsize=12)
    p0.insert_link(
        {
            "kind": pymupdf.LINK_NAMED,
            "from": named_rect,
            "name": "LastPage",
        }
    )

    # Link on page 3 (index 2) back to top of page 1 (index 0)
    back_rect = pymupdf.Rect(70, 350, 250, 372)
    doc[2].insert_text((72, 366), "Back to Table of Contents", fontsize=12)
    doc[2].insert_link(
        {
            "kind": pymupdf.LINK_GOTO,
            "from": back_rect,
            "page": 0,
            "to": pymupdf.Point(0, 0),
        }
    )

    doc.save(path)
    doc.close()
    return {
        "toc": toc_rect,
        "ext": ext_rect,
        "mailto": mailto_rect,
        "js": js_rect,
        "named": named_rect,
        "back": back_rect,
    }


def hover(view, point: QPoint) -> None:
    send(view, QMouseEvent.Type.MouseMove, point, Qt.MouseButton.NoButton)


def rect_center_view(win: MainWindow, pno: int, rect: pymupdf.Rect) -> QPoint:
    return page_to_view(win, pno, (rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)


def check_links(workdir: Path) -> None:
    pdf_path = workdir / "linked.pdf"
    rects = make_linked_pdf(pdf_path)

    store = StateStore(workdir / "links.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(pdf_path)
    win.view.set_zoom(1.0)
    spin(300)

    # 1. Link extraction & safety filtering
    p0_links = win.doc.links(0)
    assert len(p0_links) == 4, f"expected 4 safe links on page 0 (unsafe js excluded), got {p0_links}"
    uris = [lk.uri for lk in p0_links if lk.kind == "external"]
    assert "https://example.com/manual" in uris
    assert "mailto:support@example.org" in uris
    assert all(not (u or "").startswith("javascript:") for u in uris)

    # 2. Hover cursor & target preview in SELECT mode
    assert win.view.tool is Tool.SELECT
    toc_pt = rect_center_view(win, 0, rects["toc"])
    ext_pt = rect_center_view(win, 0, rects["ext"])
    blank_pt = page_to_view(win, 0, 500, 500)

    hover(win.view, toc_pt)
    spin(40)
    assert win.view.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor
    assert win.view.hovered_link is not None
    assert win.view.hovered_link.target_page == 2
    assert win.view.viewport().toolTip() == "Go to page 3"
    assert win.status_right.text() == "Go to page 3"

    hover(win.view, ext_pt)
    spin(40)
    assert win.view.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor
    assert win.view.viewport().toolTip() == "https://example.com/manual"
    assert win.status_right.text() == "https://example.com/manual"

    hover(win.view, blank_pt)
    spin(40)
    assert win.view.hovered_link is None
    assert win.view.viewport().cursor().shape() == Qt.CursorShape.OpenHandCursor
    assert win.view.viewport().toolTip() == ""
    assert win.status_right.text() == ""

    # 3. Dragging across link text in SELECT mode selects text without following the link
    drag_start = page_to_view(win, 0, rects["toc"].x0 + 4, (rects["toc"].y0 + rects["toc"].y1) / 2)
    drag_end = page_to_view(win, 0, rects["toc"].x1 - 20, (rects["toc"].y0 + rects["toc"].y1) / 2)
    drag(win.view, drag_start, drag_end)
    spin(100)
    assert win.view.current_page == 0, "dragging over link text should not jump"
    assert win.view.has_text_selection, "dragging over link text should select text"
    win.view.clear_text_selection()

    # 4. Clicking internal link in SELECT mode smoothly scrolls to page 3 + vertical offset
    bar = win.view.verticalScrollBar()
    scroll_trace: list[int] = []
    bar.valueChanged.connect(scroll_trace.append)
    click(win.view, toc_pt)
    spin(320)
    bar.valueChanged.disconnect(scroll_trace.append)

    expected_top = int(round((win.view._offsets[2] + (320.0 - 8.0) - MARGIN / 2) * win.view.zoom))
    assert win.view.current_page == 2, f"expected page 2, got {win.view.current_page}"
    assert win.page_spin.value() == 3
    assert abs(bar.value() - expected_top) <= 2, f"expected scroll ~{expected_top}, got {bar.value()}"
    assert len(scroll_trace) >= 3, f"expected smooth animated scroll steps, got {scroll_trace}"
    print(f"internal link smooth jump verified ({len(scroll_trace)} steps -> y={bar.value()})")

    # 5. External link click in SELECT mode opens via QDesktopServices.openUrl
    win.view.goto_page(0)
    spin(100)
    opened: list[QUrl] = []
    with patch.object(QDesktopServices, "openUrl", side_effect=lambda url: (opened.append(url), True)[1]):
        click(win.view, rect_center_view(win, 0, rects["ext"]))
        spin(60)
    assert len(opened) == 1 and opened[0].toString() == "https://example.com/manual", opened
    assert "https://example.com/manual" in win.status_right.text()
    print("external link desktop handler verified in SELECT mode")

    # 6. HAND (navigation) mode: hover preview, click internal & external, drag pans without click
    win.act_hand.trigger()
    spin(60)
    assert win.view.tool is Tool.HAND

    named_pt = rect_center_view(win, 0, rects["named"])
    hover(win.view, named_pt)
    spin(40)
    assert win.view.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor
    assert win.view.viewport().toolTip() == "Go to page 4"
    assert win.status_right.text() == "Go to page 4"

    # Dragging in HAND mode from a link pans instead of activating the link
    drag(win.view, named_pt, QPoint(named_pt.x(), named_pt.y() - 40))
    spin(100)
    assert win.view.current_page == 0, "dragging on a link in HAND mode must pan, not follow link"

    win.view.goto_page(0)
    spin(60)
    # Plain click in HAND mode follows the named link to page 4
    click(win.view, rect_center_view(win, 0, rects["named"]))
    spin(320)
    assert win.view.current_page == 3, f"expected LastPage (3), got {win.view.current_page}"
    assert win.page_spin.value() == 4

    # External link in HAND mode
    win.view.goto_page(0)
    spin(60)
    opened.clear()
    with patch.object(QDesktopServices, "openUrl", side_effect=lambda url: (opened.append(url), True)[1]):
        click(win.view, rect_center_view(win, 0, rects["mailto"]))
        spin(60)
    assert len(opened) == 1 and opened[0].toString() == "mailto:support@example.org", opened
    print("HAND mode hover, drag-vs-click, named internal, and external links verified")

    # 7. Links are not followed in annotation / text-select modes
    win.act_text_select.trigger()
    spin(40)
    assert win.view.hovered_link is None
    click(win.view, rect_center_view(win, 0, rects["toc"]))
    spin(100)
    assert win.view.current_page == 0, "TEXT_SELECT mode should not follow links"

    # 8. Rotated page link hit-testing
    win.act_select.trigger()
    spin(40)
    win.rotate_current_page(90)
    spin(200)
    rotated_links = win.doc.links(0)
    rotated_toc = next(lk for lk in rotated_links if lk.target_page == 2)
    rot_pt = rect_center_view(win, 0, rotated_toc.rect)
    hover(win.view, rot_pt)
    spin(40)
    assert win.view.hovered_link == rotated_toc
    assert win.view.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor
    click(win.view, rot_pt)
    spin(320)
    assert win.view.current_page == 2, f"rotated page link failed: page={win.view.current_page}"
    print("rotated page link hover and navigation verified")

    win.doc.dirty = False
    win.close()


def main() -> int:
    _app = QApplication(sys.argv)
    with tempfile.TemporaryDirectory() as tmp:
        check_links(Path(tmp))
    print("HYPERLINKS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
