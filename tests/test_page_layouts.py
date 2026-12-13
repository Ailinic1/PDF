"""End-to-end tests for continuous, single-page, and two-page facing layout modes."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import (  # noqa: E402
    MARGIN,
    SPREAD_GAP,
    PageLayout,
    Tool,
    compute_spread_rows,
)
from test_highlight_tool import spin  # noqa: E402


def make_book_pdf(path: Path, pages: int = 5, *, mixed_size: bool = False) -> None:
    """Create a multi-page PDF with distinct searchable text on every page."""
    doc = pymupdf.open()
    for i in range(pages):
        width, height = (792, 612) if (mixed_size and i == 2) else (612, 792)
        page = doc.new_page(width=width, height=height)
        page.insert_text((72, 100), f"Chapter {i + 1} UniqueToken{i + 1}", fontsize=18)
        page.insert_text((72, 140), f"Body text on page {i + 1} for selection.", fontsize=12)
    doc.save(path)
    doc.close()


def check_spread_row_helper() -> None:
    assert compute_spread_rows(0, False) == []
    assert compute_spread_rows(1, False) == [(0,)]
    assert compute_spread_rows(1, True) == [(0,)]
    assert compute_spread_rows(2, False) == [(0, 1)]
    assert compute_spread_rows(2, True) == [(0,), (1,)]
    assert compute_spread_rows(4, False) == [(0, 1), (2, 3)]
    assert compute_spread_rows(4, True) == [(0,), (1, 2), (3,)]
    assert compute_spread_rows(5, False) == [(0, 1), (2, 3), (4,)]
    assert compute_spread_rows(5, True) == [(0,), (1, 2), (3, 4)]
    print("compute_spread_rows OK")


def check_facing_and_cover_layout(workdir: Path) -> None:
    book = workdir / "book.pdf"
    make_book_pdf(book, pages=5)

    store = StateStore(workdir / "facing.db")
    win = MainWindow(store)
    win.resize(1200, 820)
    win.show()
    assert win.open_path(book)
    spin(200)

    view = win.view
    assert view is not None
    assert view.page_layout is PageLayout.CONTINUOUS
    assert not view.cover_page
    assert not win.act_cover_page.isEnabled()

    # Continuous scene width fits one page + 2 * MARGIN.
    cont_scene_w = view.sceneRect().width()
    assert abs(cont_scene_w - (612.0 + 2 * MARGIN)) < 0.5, cont_scene_w
    view.fit_width()
    spin(60)
    cont_fit_w_zoom = view.zoom

    # Switch to two-page facing via action (cover_page=False).
    win.act_layout_facing.trigger()
    spin(100)
    assert view.page_layout is PageLayout.FACING
    assert win.act_layout_facing.isChecked()
    assert win.act_cover_page.isEnabled()
    assert not win.act_cover_page.isChecked()
    assert view.spread_rows == [(0, 1), (2, 3), (4,)]

    # Geometry check: (0, 1) side by side, (2, 3) below, (4,) aligned with left column.
    p0, p1, p2, p3, p4 = [view._items[i].pos() for i in range(5)]
    assert abs(p0.y() - p1.y()) < 0.1
    assert abs((p1.x() - p0.x()) - (612.0 + SPREAD_GAP)) < 0.5
    assert p2.y() > p0.y() + 792.0
    assert abs(p2.y() - p3.y()) < 0.1
    assert abs(p4.x() - p0.x()) < 0.5
    assert abs(view.sceneRect().width() - (2 * 612.0 + SPREAD_GAP + 2 * MARGIN)) < 0.5

    # Fit width in facing mode zooms out to roughly half of continuous fit-width.
    view.fit_width()
    spin(60)
    assert view.zoom < cont_fit_w_zoom * 0.6, (view.zoom, cont_fit_w_zoom)

    # Fit page in facing mode fits the two-page spread width.
    view.fit_page()
    spin(60)
    spread_w = 2 * 612.0 + SPREAD_GAP
    expected_scale = min(
        (view.viewport().width() - 2 * MARGIN) / spread_w,
        (view.viewport().height() - 2 * MARGIN) / 792.0,
    )
    assert abs(view.zoom - expected_scale) < 0.02, (view.zoom, expected_scale)

    # Spread stepping: next_page from 0 jumps to spread row 1 (page 2), then row 2 (page 4).
    view.goto_page(0)
    spin(40)
    view.next_page()
    spin(40)
    assert view.current_page == 2, view.current_page
    view.next_page()
    spin(40)
    assert view.current_page == 4, view.current_page
    view.prev_page()
    spin(40)
    assert view.current_page == 2, view.current_page

    # Enable Show Cover Page: page 0 centered alone, (1, 2) paired, (3, 4) paired.
    win.act_cover_page.setChecked(True)
    spin(100)
    assert view.cover_page is True
    assert view.spread_rows == [(0,), (1, 2), (3, 4)]
    c0, c1, c2, c3, c4 = [view._items[i].pos() for i in range(5)]
    expected_cover_x = MARGIN + (2 * 612.0 + SPREAD_GAP - 612.0) / 2.0
    assert abs(c0.x() - expected_cover_x) < 0.5, (c0.x(), expected_cover_x)
    assert c1.y() > c0.y() + 792.0
    assert abs(c1.y() - c2.y()) < 0.1
    assert abs((c2.x() - c1.x()) - (612.0 + SPREAD_GAP)) < 0.5
    assert abs(c3.y() - c4.y()) < 0.1

    # Cover spread stepping: 0 -> 1 -> 3 -> 1 -> 0.
    view.goto_page(0)
    spin(40)
    view.next_page()
    spin(40)
    assert view.current_page == 1, view.current_page
    view.next_page()
    spin(40)
    assert view.current_page == 3, view.current_page
    view.prev_page()
    spin(40)
    assert view.current_page == 1, view.current_page
    view.prev_page()
    spin(40)
    assert view.current_page == 0, view.current_page

    # Verify annotation editing works on the right-hand page (page 2) of spread (1, 2).
    view.goto_page(1)
    spin(40)
    right_item = view._items[2]
    assert right_item.isVisible()
    right_center = view.mapFromScene(right_item.mapToScene(QPointF(150.0, 200.0)))
    assert view.page_item_at(right_center) is right_item
    win.act_text.setChecked(True)
    view.begin_text(right_item, right_center)
    assert view.text_editor_active
    view.editor.setPlainText("Facing right note")
    view.commit_text()
    spin(60)
    assert any(a.pno == 2 and "Facing right note" in a.text for a in win.doc.text_annots(2))
    # Save so close does not prompt for unsaved changes.
    assert win.save()
    spin(40)

    win.close()
    store.close()
    print("two-page facing & cover page layout OK")


def check_single_page_layout(workdir: Path) -> None:
    book = workdir / "single.pdf"
    make_book_pdf(book, pages=4, mixed_size=True)

    store = StateStore(workdir / "single.db")
    win = MainWindow(store)
    win.resize(1100, 800)
    win.show()
    assert win.open_path(book)
    spin(150)

    view = win.view
    assert view is not None
    win.act_layout_single.trigger()
    spin(100)
    assert view.page_layout is PageLayout.SINGLE
    assert win.act_layout_single.isChecked()
    assert not win.act_cover_page.isEnabled()

    # Only page 0 is visible; sceneRect matches page 0.
    assert [i for i, it in enumerate(view._items) if it.isVisible()] == [0]
    assert view.visible_pages() == [0]
    assert abs(view.sceneRect().width() - (612.0 + 2 * MARGIN)) < 0.5

    # Navigate to landscape page 2 (index 2): sceneRect resizes to 792x612 + margins.
    view.goto_page(2)
    spin(80)
    assert view.current_page == 2
    assert [i for i, it in enumerate(view._items) if it.isVisible()] == [2]
    assert abs(view.sceneRect().width() - (792.0 + 2 * MARGIN)) < 0.5
    assert abs(view.sceneRect().height() - (612.0 + 2 * MARGIN)) < 0.5

    # Wheel flips pages when fitted to page.
    view.fit_page()
    spin(60)
    center = QPointF(view.viewport().rect().center())
    wheel_down = QWheelEvent(
        center,
        center,
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    view.wheelEvent(wheel_down)
    spin(40)
    assert view.current_page == 3, view.current_page
    assert [i for i, it in enumerate(view._items) if it.isVisible()] == [3]

    wheel_up = QWheelEvent(
        center,
        center,
        QPoint(0, 0),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    view.wheelEvent(wheel_up)
    spin(40)
    assert view.current_page == 2, view.current_page

    # Find jumps to a match on another page (page 0) in single-page mode.
    win.open_find()
    win.find_bar.field.setText("UniqueToken1")
    spin(300)
    assert view.current_page == 0, view.current_page
    assert [i for i, it in enumerate(view._items) if it.isVisible()] == [0]

    win.close()
    store.close()
    print("single-page layout OK")


def check_ui_and_persistence(workdir: Path) -> None:
    book1 = workdir / "persist1.pdf"
    book2 = workdir / "persist2.pdf"
    make_book_pdf(book1, pages=4)
    make_book_pdf(book2, pages=4)
    db = workdir / "persist.db"

    # Session 1: verify View menu, Ribbon VIEW tab buttons, hover readout, and set Facing + Cover.
    store = StateStore(db)
    win = MainWindow(store)
    win.resize(1180, 820)
    win.show()
    assert win.open_path(book1)
    spin(150)

    view_labels = [a.text() for a in win.view_menu.actions() if a.text()]
    for label in ("Continuous", "Single page", "Two-page facing", "Show cover page"):
        assert label in view_labels, f"{label!r} missing from View menu: {view_labels}"

    win.ribbon.set_active_tab("VIEW")
    spin(40)
    readout = win.ribbon.hover_readout
    for action, expected_name in (
        (win.act_layout_continuous, "Continuous"),
        (win.act_layout_single, "Single Page"),
        (win.act_layout_facing, "Two-Page Facing"),
        (win.act_cover_page, "Show Cover Page"),
    ):
        btn = win.ribbon.button_for_action(action)
        assert btn is not None, f"missing ribbon button for {expected_name}"
        QApplication.sendEvent(btn, QEvent(QEvent.Type.Enter))
        assert readout.hovered_name == expected_name, (readout.hovered_name, expected_name)
        QApplication.sendEvent(btn, QEvent(QEvent.Type.Leave))

    win.act_layout_facing.trigger()
    win.act_cover_page.setChecked(True)
    spin(80)
    win.close()
    store.close()

    # Session 2: persisted Facing + Cover restored automatically.
    store = StateStore(db)
    win = MainWindow(store)
    win.resize(1180, 820)
    win.show()
    assert win.act_layout_facing.isChecked()
    assert win.act_cover_page.isChecked()
    assert win.open_path(book1)
    spin(150)
    assert win.view.page_layout is PageLayout.FACING
    assert win.view.cover_page is True
    assert win.view.spread_rows == [(0,), (1, 2), (3,)]

    # Open second tab, switch it to Single, then switch back to tab 1 and verify action sync.
    assert win.open_path(book2)
    spin(120)
    assert win.view.page_layout is PageLayout.FACING
    win.act_layout_single.trigger()
    spin(80)
    assert win.view.page_layout is PageLayout.SINGLE
    assert win.act_layout_single.isChecked()

    win.tabs.setCurrentIndex(0)
    spin(60)
    assert win.view.page_layout is PageLayout.FACING
    assert win.act_layout_facing.isChecked()
    assert win.act_cover_page.isChecked()
    assert win.act_cover_page.isEnabled()

    win.tabs.setCurrentIndex(1)
    spin(60)
    assert win.view.page_layout is PageLayout.SINGLE
    assert win.act_layout_single.isChecked()
    assert not win.act_cover_page.isEnabled()

    win.close()
    store.close()

    # Session 3: last chosen preference (Single) persisted.
    store = StateStore(db)
    win = MainWindow(store)
    win.resize(1180, 820)
    win.show()
    assert win.act_layout_single.isChecked()
    assert win.open_path(book2)
    spin(120)
    assert win.view.page_layout is PageLayout.SINGLE
    win.close()
    store.close()
    print("View menu, ribbon, tab sync, and persistence OK")


def main() -> int:
    app = QApplication(sys.argv[:1])
    _ = app
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-layouts-"))
    try:
        check_spread_row_helper()
        check_facing_and_cover_layout(workdir)
        check_single_page_layout(workdir)
        check_ui_and_persistence(workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print("PAGE LAYOUTS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
