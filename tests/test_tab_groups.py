"""Tab groups, the way Chrome has them.

Opens five documents and groups them through the same menus, chip and drags a reader
would use: a new group from a tab's right-click menu, named and recoloured in the chip's
editor, another tab added to it, the group folded and unfolded by clicking its chip, tabs
dragged into and out of it, the whole group dragged by its chip, the session brought back
in a fresh window with its groups intact, and finally ungrouping and closing a group.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEvent, QEventLoop, QPoint, QPointF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QTabBar  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.groups import GROUP_COLORS  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402

NAMES = ("alpha", "beta", "gamma", "delta", "epsilon")
LEFT = QTabBar.ButtonPosition.LeftSide


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def order(win) -> list[str]:
    return [tab.doc.path.stem for tab in win.tabs.tabs()]


def groups_of(win) -> list:
    return [tab.group.name if tab.group else None for tab in win.tabs.tabs()]


def tab_named(win, name: str):
    return next(tab for tab in win.tabs.tabs() if tab.doc.path.stem == name)


def find_action(menu, text: str):
    """The action called ``text`` in ``menu`` or any of its submenus."""
    for action in menu.actions():
        if action.text() == text:
            return action
        if action.menu() is not None:
            found = find_action(action.menu(), text)
            if found is not None:
                return found
    return None


def menu_action(menu, text: str):
    action = find_action(menu, text)
    assert action is not None, f"no {text!r} in {[a.text() for a in menu.actions()]}"
    return action


def mouse(widget, kind, point: QPoint, buttons) -> None:
    button = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else Qt.MouseButton.LeftButton
    event = QMouseEvent(kind, QPointF(point), QPointF(widget.mapToGlobal(point)), button,
                        buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, event)
    QApplication.processEvents()


def drag(widget, start: QPoint, end: QPoint) -> None:
    """Press, move in steps and release, the way a hand drags."""
    held = Qt.MouseButton.LeftButton
    mouse(widget, QEvent.Type.MouseButtonPress, start, held)
    for step in range(1, 13):
        mouse(widget, QEvent.Type.MouseMove, start + (end - start) * step / 12, held)
    mouse(widget, QEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton)
    spin(400)  # Qt animates a dropped tab into place


def drag_tab(win, name: str, before: str | None) -> None:
    """Drag tab ``name`` until it sits just before ``before`` (or last, for None)."""
    bar = win.tabs.tabBar()
    start = bar.tabRect(win.tabs.indexOf(tab_named(win, name))).center()
    if before is None:
        last = max(i for i in range(bar.count()) if bar.isTabVisible(i))
        end = QPoint(bar.tabRect(last).right() - 4, start.y())
    else:
        target = bar.tabRect(win.tabs.indexOf(tab_named(win, before)))
        moving_right = target.center().x() > start.x()
        end = QPoint(target.left() + (-6 if moving_right else 6), start.y())
    drag(bar, start, end)


def underline(win, name: str) -> str:
    """The colour drawn along the bottom of a tab."""
    bar = win.tabs.tabBar()
    rect = bar.tabRect(win.tabs.indexOf(tab_named(win, name)))
    return bar.grab().toImage().pixelColor(rect.center().x(), rect.bottom() - 1).name()


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-groups-"))
    sample = ROOT / "tests/out/sample.pdf"
    paths = []
    for name in NAMES:
        doc = pymupdf.open(sample)
        doc[0].insert_text((72, 300), f"This document is {name}", fontsize=12)
        doc.save(workdir / f"{name}.pdf")
        doc.close()
        paths.append(workdir / f"{name}.pdf")

    app = QApplication.instance() or QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1300, 820)
    win.show()
    for path in paths:
        assert win.open_path(path)
    spin(500)
    tabs, bar = win.tabs, win.tabs.tabBar()
    assert order(win) == list(NAMES)
    plain = underline(win, "beta")

    # --- 1. a new group from a tab's right-click menu ------------------------
    menu = tabs.tab_menu(tabs.indexOf(tab_named(win, "beta")))
    assert [a.text() for a in menu.actions() if a.text()] == ["Add tab to new group", "Close tab"]
    menu_action(menu, "Add tab to new group").trigger()
    spin(100)
    assert len(tabs.groups) == 1
    group = tabs.groups[0]
    beta = tab_named(win, "beta")
    assert beta.group is group and group.color == "blue", group
    assert bar.tabButton(1, LEFT) is group.chip and group.chip.isVisible()
    # The editor opens straight away, ready for a name, as Chrome's does.
    editor = tabs.editor
    assert editor is not None and editor.isVisible()
    QTest.keyClicks(editor.name_edit, "Reading")
    assert group.name == "Reading" and group.chip.text() == "Reading"
    editor.swatches["green"].click()
    assert group.color == "green"
    QTest.keyClick(editor.name_edit, Qt.Key.Key_Return)
    spin(100)
    assert tabs.editor is None, "Enter puts the editor away"
    assert underline(win, "beta") == GROUP_COLORS["green"], underline(win, "beta")
    assert underline(win, "gamma") == plain, "an ungrouped tab has no line"
    print("new group from the tab menu, named and recoloured in the chip's editor")

    # --- 2. adding a tab from further along moves it into the group ----------
    menu = tabs.tab_menu(tabs.indexOf(tab_named(win, "delta")))
    menu_action(menu, "Reading").trigger()
    spin(100)
    assert order(win) == ["alpha", "beta", "delta", "gamma", "epsilon"], order(win)
    assert groups_of(win) == [None, "Reading", "Reading", None, None], groups_of(win)
    assert underline(win, "delta") == GROUP_COLORS["green"]
    assert bar.tabButton(2, LEFT) is None, "only the first tab of a group carries the chip"
    print("delta joined the group and was moved alongside beta:", order(win))

    # --- 3. clicking the chip folds the group, stepping off it ---------------
    tabs.setCurrentWidget(tab_named(win, "delta"))
    spin(100)
    QTest.mouseClick(group.chip, Qt.MouseButton.LeftButton)
    spin(100)
    assert group.collapsed
    assert win.tab is tab_named(win, "gamma"), "folding moves off to the next tab outside"
    assert bar.isTabVisible(1) and not bar.isTabVisible(2)
    assert tabs.tabText(1) == "", "the folded group shows only its chip"
    assert group.chip.text() == "Reading  2", group.chip.text()
    assert tabs.reachable() == [0, 3, 4]
    win.act_next_tab.trigger()
    win.act_next_tab.trigger()
    assert win.tab is tab_named(win, "alpha"), "Ctrl+Tab skips the folded tabs"
    win._select_tab(2)
    assert win.tab is tab_named(win, "gamma"), "Alt+2 counts only tabs you can see"
    print("clicking the chip folds the group; Ctrl+Tab and Alt+n step over it")

    # Opening a document that is folded away unfolds its group to show it.
    assert win.open_path(paths[3])
    spin(100)
    assert win.tab is tab_named(win, "delta") and not group.collapsed
    assert bar.isTabVisible(2) and tabs.tabText(1) == "beta.pdf"
    QTest.mouseClick(group.chip, Qt.MouseButton.LeftButton)
    QTest.mouseClick(group.chip, Qt.MouseButton.LeftButton)
    spin(100)
    assert not group.collapsed and win.tab is tab_named(win, "gamma")
    print("opening a folded document, or a second click on the chip, unfolds it")

    # --- 4. dragging tabs in and out ----------------------------------------
    drag_tab(win, "epsilon", "delta")
    assert order(win) == ["alpha", "beta", "epsilon", "delta", "gamma"], order(win)
    assert tab_named(win, "epsilon").group is group, "dropped inside the group: joins it"
    drag_tab(win, "beta", None)
    assert order(win) == ["alpha", "epsilon", "delta", "gamma", "beta"], order(win)
    assert tab_named(win, "beta").group is None, "dragged clear of the group: leaves it"
    assert bar.tabButton(1, LEFT) is group.chip, "the chip moved to the new first tab"
    drag_tab(win, "delta", "epsilon")
    assert order(win) == ["alpha", "delta", "epsilon", "gamma", "beta"], order(win)
    assert tab_named(win, "delta").group is group, "reordered within: stays"
    assert bar.tabButton(1, LEFT) is group.chip
    print("dragging tabs: in joins, out leaves, within reorders:", order(win))

    # --- 5. dragging the chip moves the whole group --------------------------
    chip = group.chip
    last = bar.tabRect(tabs.count() - 1)
    drag(chip, QPoint(5, 5), chip.mapFrom(bar, QPoint(last.right() - 2, last.center().y())))
    assert order(win) == ["alpha", "gamma", "beta", "delta", "epsilon"], order(win)
    assert groups_of(win) == [None, None, None, "Reading", "Reading"], groups_of(win)
    assert bar.drop_x is None
    print("the chip dragged the whole group to the end:", order(win))

    # A second group, folded, and an unsaved edit kept apart from it.
    second = tabs.new_group([tab_named(win, "alpha")], name="Later", color="pink")
    tabs.setCurrentWidget(tab_named(win, "gamma"))
    assert tabs.set_collapsed(second, True)
    saved = json.loads(store.get_setting("session_groups"))
    assert [(g["name"], g["color"], g["collapsed"], [Path(p).stem for p in g["paths"]])
            for g in saved] == [("Reading", "green", False, ["delta", "epsilon"]),
                                ("Later", "pink", True, ["alpha"])], saved

    # --- 6. the session brings the groups back --------------------------------
    win.close()
    spin(150)
    second_window = MainWindow(store)
    second_window.resize(1300, 820)
    second_window.show()
    assert second_window.restore_session() == 5
    spin(400)
    win, tabs, bar = second_window, second_window.tabs, second_window.tabs.tabBar()
    assert order(win) == ["alpha", "gamma", "beta", "delta", "epsilon"], order(win)
    assert groups_of(win) == ["Later", None, None, "Reading", "Reading"], groups_of(win)
    reading, later = (next(g for g in tabs.groups if g.name == n) for n in ("Reading", "Later"))
    assert reading.color == "green" and not reading.collapsed
    assert later.color == "pink" and later.collapsed and tabs.tabText(0) == ""
    assert win.tab is tab_named(win, "gamma"), "the tab in front comes back in front"
    print("a fresh window restored both groups, names, colours and the fold")

    # --- 7. ungroup, take one out, close a group ------------------------------
    menu = tabs.tab_menu(tabs.indexOf(tab_named(win, "epsilon")))
    menu_action(menu, "Remove from group").trigger()
    spin(100)
    assert tab_named(win, "epsilon").group is None and tabs.members(reading) == [
        tab_named(win, "delta")]
    editor = tabs.edit_group(later)
    editor.items["Ungroup"].click()
    spin(100)
    assert later not in tabs.groups and tab_named(win, "alpha").group is None
    assert tabs.tabText(0) == "alpha.pdf" and bar.isTabVisible(0), "ungrouping unfolds"
    assert bar.tabButton(0, LEFT) is None

    tabs.add_to_group(tab_named(win, "beta"), reading)
    assert order(win) == ["alpha", "gamma", "delta", "beta", "epsilon"], order(win)
    tab_named(win, "beta").doc.dirty = False
    editor = tabs.edit_group(reading)
    editor.items["Close group"].click()
    spin(200)
    assert order(win) == ["alpha", "gamma", "epsilon"], order(win)
    assert tabs.groups == [] and json.loads(store.get_setting("session_groups")) == []
    print("ungroup, remove from group and close group all did what they say")

    # Closing a group's first tab hands the chip on to the next one.
    last_group = tabs.new_group([tab_named(win, "gamma"), tab_named(win, "epsilon")])
    assert last_group.color == "blue", "colours are handed out afresh"
    assert win.close_tab(tabs.indexOf(tab_named(win, "gamma")))
    spin(100)
    assert bar.tabButton(1, LEFT) is last_group.chip and last_group.chip.isVisible()
    assert win.close_tab(tabs.indexOf(tab_named(win, "epsilon")))
    spin(100)
    assert tabs.groups == [], "a group goes away with its last tab"
    assert underline(win, "alpha") not in GROUP_COLORS.values(), "and so does its line"

    win.close()
    store.close()
    shutil.rmtree(workdir, ignore_errors=True)
    print("TAB GROUPS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
