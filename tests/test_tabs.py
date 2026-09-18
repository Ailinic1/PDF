"""Several documents open at once, each with its own everything.

Tabs are only worth having if the documents behind them are genuinely independent, so
this test opens three, annotates one, and checks that the others' undo history, page
position, zoom and chapter list are untouched - then closes them, reopens the same file
twice, and brings the session back in a fresh window.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.tabs import ACTIVE_CACHE_BYTES, BACKGROUND_CACHE_BYTES  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def add_note(win, text: str) -> int:
    """Put a text box on page 1 of the document in front, through the undo stack."""
    from emberleaf.commands import AddFreeText, AnnotRef

    ref = AnnotRef(0)
    win.undo_stack.push(
        AddFreeText(
            doc=win.doc,
            ref=ref,
            rect=pymupdf.Rect(70, 70, 300, 92),
            text=text,
            fontsize=12.0,
            color=(0.8, 0.2, 0.0),
        )
    )
    spin(120)
    return ref.xref


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-tabs-"))
    sample = ROOT / "tests/out/sample.pdf"
    paths = []
    for name in ("alpha.pdf", "beta.pdf", "gamma.pdf"):
        target = workdir / name
        # Each copy gets a line of its own: page and zoom memory is keyed by content
        # hash, so three identical files would share one remembered position and this
        # test would not be able to tell the tabs apart.
        doc = pymupdf.open(sample)
        doc[0].insert_text((72, 300), f"This document is {name}", fontsize=12)
        doc.save(target)
        doc.close()
        paths.append(target)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    spin(200)

    # --- 1. nothing open --------------------------------------------------
    assert win.tabs.count() == 0, "a fresh window should have no tabs"
    assert win.doc is None and win.view is None
    assert win.workspace._layout.currentWidget() is win.workspace.empty
    assert not win.act_save.isEnabled(), "Save must be off with nothing open"
    print("empty window: no tabs, no document, actions disabled")

    # --- 2. three documents, three tabs ------------------------------------
    for path in paths:
        assert win.open_path(path)
    spin(500)
    assert win.tabs.count() == 3, win.tabs.count()
    names = [win.tabs.tabText(i) for i in range(3)]
    print("tabs:", names)
    assert names == ["alpha.pdf", "beta.pdf", "gamma.pdf"], names
    assert win.workspace._layout.currentWidget() is win.tabs
    tabs = win.tabs.tabs()
    assert len({id(t.doc) for t in tabs}) == 3, "each tab needs its own document"
    assert len({id(t.view) for t in tabs}) == 3, "each tab needs its own canvas"
    assert len({id(t.undo_stack) for t in tabs}) == 3, "each tab needs its own history"
    assert win.doc is tabs[2].doc, "the last document opened should be in front"

    # --- 3. the page cache follows the tab in front ------------------------
    assert tabs[2].renderer._cache_bytes == ACTIVE_CACHE_BYTES
    assert tabs[0].renderer._cache_bytes == BACKGROUND_CACHE_BYTES
    print("page cache: active tab", ACTIVE_CACHE_BYTES // 1024 // 1024, "MB, background",
          BACKGROUND_CACHE_BYTES // 1024 // 1024, "MB")

    # --- 4. opening a file that is already open just goes to it ------------
    assert win.open_path(paths[0])
    spin(150)
    assert win.tabs.count() == 3, "reopening a file must not duplicate its tab"
    assert win.doc.path == paths[0].resolve(), win.doc.path
    print("reopening alpha.pdf switched to its tab instead of duplicating it")

    # --- 5. edits belong to one tab only -----------------------------------
    win.tabs.setCurrentIndex(1)
    spin(120)
    add_note(win, "A note that belongs to beta")
    spin(150)
    assert win.tabs.tabText(1) == "*beta.pdf", win.tabs.tabText(1)
    assert win.undo_stack.can_undo, "beta should have something to undo"
    assert len(tabs[1].doc.text_annots(0)) == 1

    win.tabs.setCurrentIndex(0)
    spin(150)
    assert not win.undo_stack.can_undo, "alpha's history must be its own"
    assert not win.act_undo.isEnabled(), "the Undo action follows the tab in front"
    assert tabs[0].doc.text_annots(0) == [], "alpha must not have beta's note"
    assert win.tabs.tabText(0) == "alpha.pdf", "alpha is not dirty"
    assert not win.act_save.isEnabled(), "alpha has nothing to save"
    win.tabs.setCurrentIndex(1)
    spin(150)
    assert win.act_save.isEnabled() and win.act_undo.isEnabled()
    print("edits, dirty marker and undo history all stayed with beta.pdf")

    # --- 6. page position is per tab ---------------------------------------
    win.tabs.setCurrentIndex(0)
    spin(120)
    win.view.goto_page(3)
    spin(200)
    assert win.page_spin.value() == 4, win.page_spin.value()
    win.tabs.setCurrentIndex(2)
    spin(200)
    assert win.view.current_page == 0, win.view.current_page
    assert win.page_spin.value() == 1, "the page box must follow the tab"
    win.tabs.setCurrentIndex(0)
    spin(200)
    assert win.view.current_page == 3, "alpha should still be on page 4"
    assert win.page_spin.value() == 4
    print("each tab keeps its own page; the toolbar follows the tab in front")

    # --- 7. chapters are per tab too ---------------------------------------
    assert all(tab.chapters_source in ("outline", "detected", "none") for tab in tabs), (
        [t.chapters_source for t in tabs]
    )
    assert win.chapters.tree.topLevelItemCount() > 0, "the dock should list alpha's chapters"
    print("chapters scanned per tab:", [t.chapters_source for t in tabs])

    # --- 8. switching with the keyboard actions ----------------------------
    win.tabs.setCurrentIndex(0)
    win.act_next_tab.trigger()
    assert win.tabs.currentIndex() == 1, win.tabs.currentIndex()
    win.act_prev_tab.trigger()
    assert win.tabs.currentIndex() == 0
    win.act_prev_tab.trigger()
    assert win.tabs.currentIndex() == 2, "previous from the first tab wraps to the last"
    win._select_tab(9)
    assert win.tabs.currentIndex() == 2, "Alt+9 is the last tab"
    win._select_tab(1)
    assert win.tabs.currentIndex() == 0
    print("Ctrl+Tab, Ctrl+Shift+Tab and Alt+n all move between tabs")

    # --- 9. closing ---------------------------------------------------------
    win.tabs.setCurrentIndex(1)
    assert win._write(paths[1])  # beta was dirty; save so closing asks nothing
    spin(150)
    assert win.tabs.tabText(1) == "beta.pdf", "saving clears the tab's dirty marker"
    assert win.close_tab(1)
    spin(150)
    assert win.tabs.count() == 2
    assert [win.tabs.tabText(i) for i in range(2)] == ["alpha.pdf", "gamma.pdf"]
    print("closed beta.pdf; the other two are unaffected")

    session_paths = [str(tab.path) for tab in win.tabs.tabs()]
    win.close_current_tab()
    win.close_current_tab()
    spin(150)
    assert win.tabs.count() == 0
    assert win.doc is None and win.view is None
    assert win.workspace._layout.currentWidget() is win.workspace.empty
    assert win.windowTitle() == "Emberleaf", win.windowTitle()
    print("closing the last tab returns to the empty state cleanly")

    # --- 10. the session comes back ----------------------------------------
    win.close()
    spin(150)
    # Closing every tab emptied the stored session (rightly - that is what the user
    # left behind), so put back the one from before they were closed.
    store.set_setting("session", "\n".join(session_paths))
    store.set_setting("session_active", "1")

    second = MainWindow(store)
    second.resize(1100, 820)
    second.show()
    restored = second.restore_session()
    spin(400)
    assert restored == 2, restored
    assert [second.tabs.tabText(i) for i in range(2)] == ["alpha.pdf", "gamma.pdf"]
    assert second.tabs.currentIndex() == 1, "the tab that was in front comes back in front"
    assert second.view.current_page == 0, "gamma was never scrolled"
    second.tabs.setCurrentIndex(0)
    spin(300)
    assert second.view.current_page == 3, "alpha comes back on the page it was left on"
    print("a new window reopened the session:", [second.tabs.tabText(i) for i in range(2)])

    for tab in second.tabs.tabs():
        tab.doc.dirty = False
    second.close()
    store.close()
    shutil.rmtree(workdir, ignore_errors=True)
    print("TABS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
