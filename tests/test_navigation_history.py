"""End-to-end tests for per-tab Back and Forward navigation history."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.navhistory import NavLocation, NavigationHistory  # noqa: E402
from test_highlight_tool import spin  # noqa: E402
from test_text_selection import click, page_to_view  # noqa: E402


def make_nav_pdf(path: Path) -> dict[str, object]:
    """Build a 6-page PDF with an internal link, TOC, annotation, and unique search text."""
    doc = pymupdf.open()
    for index in range(6):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 72), f"Page {index + 1} Title", fontsize=18)
        for line in range(1, 16):
            page.insert_text(
                (72, 110 + line * 36),
                f"Page {index + 1} line {line}: reference body prose for scroll testing.",
                fontsize=11,
            )

    # Internal link on page 1 (index 0) near y=220 jumping to page 4 (index 3) y=360.
    link_rect = pymupdf.Rect(70, 210, 280, 232)
    doc[0].insert_text((72, 226), "See Section 4.3 (page 4)", fontsize=12)
    doc[0].insert_link(
        {
            "kind": pymupdf.LINK_GOTO,
            "from": link_rect,
            "page": 3,
            "to": pymupdf.Point(72, 360),
        }
    )

    # Highlight annotation on page 5 (index 4).
    page4 = doc[4]
    annot_rect = pymupdf.Rect(72, 400, 260, 420)
    annot = page4.add_highlight_annot(annot_rect)
    annot.set_info(content="Important note on page 5")
    annot.update()
    annot_xref = int(annot.xref)

    # Unique search needle on page 6 (index 5).
    doc[5].insert_text((72, 520), "RARE_NEEDLE_PAGE_6", fontsize=13)

    # Table of contents for Chapters panel.
    doc.set_toc(
        [
            [1, "Chapter 1: Intro", 1],
            [1, "Chapter 2: Background", 2],
            [1, "Chapter 3: Method", 3],
            [1, "Chapter 5: Results", 5],
            [1, "Chapter 6: Appendix", 6],
        ]
    )

    doc.save(path)
    doc.close()
    return {"link_rect": link_rect, "annot_xref": annot_xref}


def make_second_pdf(path: Path) -> None:
    doc = pymupdf.open()
    for index in range(4):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 72), f"Second Doc Page {index + 1}", fontsize=18)
    doc.save(path)
    doc.close()


def check_unit_history() -> None:
    hist = NavigationHistory(max_entries=3)
    signals: list[bool] = []
    hist.changed.connect(lambda: signals.append(True))

    assert not hist.can_go_back
    assert not hist.can_go_forward
    assert hist.go_back(NavLocation(0, 0.0, 0.0)) is None
    assert hist.go_forward(NavLocation(0, 0.0, 0.0)) is None

    a = NavLocation(0, 0.0, 100.0)
    b = NavLocation(2, 10.0, 220.0)
    c = NavLocation(4, 0.0, 50.0)
    d = NavLocation(5, 0.0, 10.0)

    hist.record(a)
    # Consecutive duplicate within tolerance is ignored.
    hist.record(NavLocation(0, 0.5, 100.5))
    assert hist.back_count == 1

    hist.record(b)
    hist.record(c)
    hist.record(d)
    # Bounded to max_entries=3 (drops oldest `a`).
    assert hist.back_count == 3
    assert hist.back_target == d

    cur = NavLocation(5, 0.0, 400.0)
    assert hist.go_back(cur) == d
    assert hist.can_go_forward
    assert hist.forward_target == cur
    assert hist.go_back(d) == c
    assert hist.go_forward(c) == d

    # New jump clears forward stack.
    hist.record(NavLocation(1, 0.0, 15.0))
    assert not hist.can_go_forward
    assert hist.forward_count == 0

    hist.clear()
    assert not hist.can_go_back and not hist.can_go_forward
    assert len(signals) >= 6
    print("NavigationHistory unit tests OK")


def check_ui_and_jumps(workdir: Path) -> None:
    pdf1 = workdir / "nav_main.pdf"
    pdf2 = workdir / "nav_second.pdf"
    info = make_nav_pdf(pdf1)
    make_second_pdf(pdf2)

    store = StateStore(workdir / "nav.db")
    win = MainWindow(store)
    win.resize(1180, 820)
    win.show()
    spin(150)

    # 1. Empty state & ribbon / View menu presence + hover readout
    assert not win.act_nav_back.isEnabled()
    assert not win.act_nav_forward.isEnabled()
    view_actions = win.view_menu.actions()
    assert any(a is win.act_nav_back for a in view_actions)
    assert any(a is win.act_nav_forward for a in view_actions)
    assert win.act_nav_back in win.toolbar.actions()
    assert win.act_nav_forward in win.toolbar.actions()

    for tab_name in ("HOME", "VIEW"):
        win.ribbon.set_active_tab(tab_name)
        spin(30)
        btn_back = win.ribbon.button_for_action(win.act_nav_back)
        btn_fwd = win.ribbon.button_for_action(win.act_nav_forward)
        assert btn_back is not None and btn_back.isVisible()
        assert btn_fwd is not None and btn_fwd.isVisible()

    win.ribbon.set_active_tab("HOME")
    spin(30)
    readout = win.ribbon.hover_readout
    for action, want_name, want_key in (
        (win.act_nav_back, "Back", "Alt+Left"),
        (win.act_nav_forward, "Forward", "Alt+Right"),
    ):
        btn = win.ribbon.button_for_action(action)
        assert btn is not None
        QApplication.sendEvent(btn, QEvent(QEvent.Type.Enter))
        assert readout.hovered_name == want_name
        assert readout.shortcut_label.text() == want_key
        QApplication.sendEvent(btn, QEvent(QEvent.Type.Leave))

    # 2. Open first document
    assert win.open_path(pdf1)
    spin(250)
    tab1 = win.tab
    assert tab1 is not None
    view1 = tab1.view
    view1.set_zoom(1.0)
    spin(50)
    assert not win.act_nav_back.isEnabled()
    assert not win.act_nav_forward.isEnabled()

    # 3. Internal link jump: exact page + scroll spot restoration & Alt+Left / Alt+Right
    vbar = view1.verticalScrollBar()
    vbar.setValue(140)
    spin(60)
    start_y = vbar.value()
    assert start_y == 140
    assert view1.current_page == 0

    link_rect: pymupdf.Rect = info["link_rect"]  # type: ignore[assignment]
    pt = page_to_view(win, 0, (link_rect.x0 + link_rect.x1) / 2, (link_rect.y0 + link_rect.y1) / 2)
    click(view1, pt)
    spin(350)
    assert view1.current_page == 3, f"expected page 3 after internal link, got {view1.current_page}"
    link_dest_y = vbar.value()
    assert win.act_nav_back.isEnabled()
    assert not win.act_nav_forward.isEnabled()

    # Keyboard shortcut Alt+Left goes back to exact scroll spot on page 1.
    view1.setFocus()
    QTest.keyClick(view1, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    spin(80)
    assert view1.current_page == 0
    assert abs(vbar.value() - start_y) <= 1, (vbar.value(), start_y)
    assert not win.act_nav_back.isEnabled()
    assert win.act_nav_forward.isEnabled()

    # Keyboard shortcut Alt+Right goes forward to exact link destination on page 4.
    QTest.keyClick(view1, Qt.Key.Key_Right, Qt.KeyboardModifier.AltModifier)
    spin(80)
    assert view1.current_page == 3
    assert abs(vbar.value() - link_dest_y) <= 1, (vbar.value(), link_dest_y)
    assert win.act_nav_back.isEnabled()
    assert not win.act_nav_forward.isEnabled()

    # 4. Chapters panel jump
    vbar.setValue(link_dest_y + 75)
    spin(60)
    before_chapter_y = vbar.value()
    win.chapters.navigate.emit(4, 120.0)
    spin(80)
    assert view1.current_page == 4
    chapter_y = vbar.value()
    win.act_nav_back.trigger()
    spin(60)
    assert view1.current_page == 3
    assert abs(vbar.value() - before_chapter_y) <= 1
    win.act_nav_forward.trigger()
    spin(60)
    assert view1.current_page == 4
    assert abs(vbar.value() - chapter_y) <= 1

    # 5. Annotations inspector jump (item and page header)
    win.page_spin.setValue(1)
    spin(60)
    vbar.setValue(95)
    spin(60)
    before_annot_y = vbar.value()
    annot_xref: int = info["annot_xref"]  # type: ignore[assignment]
    win.annotations.annotationActivated.emit(4, annot_xref)
    spin(80)
    assert view1.current_page == 4
    win.act_nav_back.trigger()
    spin(60)
    assert view1.current_page == 0
    assert abs(vbar.value() - before_annot_y) <= 1

    # Annotations page header jump
    win.annotations.pageActivated.emit(2)
    spin(60)
    assert view1.current_page == 2
    win.act_nav_back.trigger()
    spin(60)
    assert view1.current_page == 0
    assert abs(vbar.value() - before_annot_y) <= 1

    # 6. Search hits jump
    vbar.setValue(185)
    spin(60)
    before_search_y = vbar.value()
    win.open_find()
    win.find_bar.field.setText("RARE_NEEDLE_PAGE_6")
    for _ in range(30):
        spin(40)
        if view1.current_page == 5:
            break
    assert view1.current_page == 5, f"expected search hit on page 5, got {view1.current_page}"
    win.find_bar.close_bar()
    spin(40)
    search_y = vbar.value()
    win.act_nav_back.trigger()
    spin(60)
    assert view1.current_page == 0
    assert abs(vbar.value() - before_search_y) <= 1
    win.act_nav_forward.trigger()
    spin(60)
    assert view1.current_page == 5
    assert abs(vbar.value() - search_y) <= 1

    # 7. Page box jump + Forward stack cleared on new jump
    vbar.setValue(search_y - 60)
    spin(60)
    before_spin_y = vbar.value()
    win.page_spin.setValue(2)
    spin(60)
    assert view1.current_page == 1
    win.act_nav_back.trigger()
    spin(60)
    assert view1.current_page == 5
    assert abs(vbar.value() - before_spin_y) <= 1
    assert win.act_nav_forward.isEnabled()

    # New jump clears forward stack.
    win.page_spin.setValue(3)
    spin(60)
    assert view1.current_page == 2
    assert not win.act_nav_forward.isEnabled()
    assert win.act_nav_back.isEnabled()

    # No-op jump does not add duplicate history entry.
    count_before_noop = tab1.nav_history.back_count
    win.annotations.pageActivated.emit(2)
    spin(40)
    assert tab1.nav_history.back_count == count_before_noop

    # 8. Per-tab isolation
    tab1_back = tab1.nav_history.back_count
    assert tab1_back > 0
    assert win.open_path(pdf2)
    spin(200)
    tab2 = win.tab
    assert tab2 is not None and tab2 is not tab1
    assert not win.act_nav_back.isEnabled()
    assert not win.act_nav_forward.isEnabled()

    # Jump in tab 2 via page box
    win.page_spin.setValue(4)
    spin(60)
    assert tab2.view.current_page == 3
    assert tab2.nav_history.back_count == 1
    assert win.act_nav_back.isEnabled()

    # Switch back to tab 1: tab 1's history is intact and active.
    win.tabs.setCurrentWidget(tab1)
    spin(80)
    assert tab1.nav_history.back_count == tab1_back
    assert win.act_nav_back.isEnabled()
    assert not win.act_nav_forward.isEnabled()

    # Switch back to tab 2 and verify Back works independently.
    win.tabs.setCurrentWidget(tab2)
    spin(80)
    win.act_nav_back.trigger()
    spin(60)
    assert tab2.view.current_page == 0
    assert not win.act_nav_back.isEnabled()
    assert win.act_nav_forward.isEnabled()

    # 9. Structure change clears navigation history safely.
    win.insert_blank_page(index=1, tab=tab2)
    spin(100)
    assert not tab2.nav_history.can_go_back
    assert not tab2.nav_history.can_go_forward
    assert not win.act_nav_back.isEnabled()
    assert not win.act_nav_forward.isEnabled()

    assert win.save_tab(tab2)
    win.close()
    store.close()
    print("Navigation history UI and jump tests OK")


def main() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    _ = app
    check_unit_history()
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-navhistory-"))
    check_ui_and_jumps(workdir)
    print("NAVIGATION HISTORY OK")


if __name__ == "__main__":
    main()
