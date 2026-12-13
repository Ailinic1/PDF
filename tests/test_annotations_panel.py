"""The annotations inspector dock: grouping, filtering, navigation, and live sync."""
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
from PySide6.QtCore import QEventLoop, QRectF, Qt, QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.annotations import PAGE_ROLE, XREF_ROLE  # noqa: E402
from emberleaf.commands import (  # noqa: E402
    AddHighlight,
    AddSquiggly,
    AddStrikethrough,
    AddUnderline,
    AnnotRef,
)
from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import MarkupAnnot, TextAnnot  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.theme import build_qss  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def make_test_pdf(path: Path) -> None:
    """Create a 4-page PDF with distinct searchable sentences on each page."""
    doc = pymupdf.open()
    texts = [
        "Page one discusses architecture overview and alpha highlight target.",
        "Page two covers obsolete strikeout phrase and underlined theorem statement.",
        "Page three mentions squiggly grammar warning and concluding remarks.",
        "Page four stays completely clean with zero initial markups.",
    ]
    for index, body in enumerate(texts):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), f"Section {index + 1}", fontsize=16)
        page.insert_text((72, 160), body, fontsize=12)
    doc.save(str(path))
    doc.close()


def phrase_rects(doc, pno: int, words_wanted: list[str]) -> list[pymupdf.Rect]:
    """Return display-space word rects for a consecutive sequence of words on ``pno``."""
    found = []
    wanted = {w.lower().strip(".,") for w in words_wanted}
    for x0, y0, x1, y1, word, *_rest in doc.words(pno):
        if word.lower().strip(".,") in wanted:
            found.append(pymupdf.Rect(x0, y0, x1, y1))
    assert found, f"words {words_wanted} not found on page {pno}"
    merged = found[0]
    for r in found[1:]:
        merged = merged | r
    return [merged]


def visible_children(panel) -> list[str]:
    rows: list[str] = []
    for i in range(panel.tree.topLevelItemCount()):
        page_item = panel.tree.topLevelItem(i)
        if page_item.isHidden():
            continue
        for j in range(page_item.childCount()):
            child = page_item.child(j)
            if not child.isHidden():
                rows.append(child.text(0))
    return rows


def top_level_pages(panel) -> list[int]:
    return [
        int(panel.tree.topLevelItem(i).data(0, PAGE_ROLE))
        for i in range(panel.tree.topLevelItemCount())
        if not panel.tree.topLevelItem(i).isHidden()
    ]


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-annotations-"))
    pdf_a = workdir / "doc_a.pdf"
    pdf_b = workdir / "doc_b.pdf"
    make_test_pdf(pdf_a)
    make_test_pdf(pdf_b)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1200, 840)
    win.show()
    spin(100)

    try:
        # --- 1. Empty state, UI wiring, and toggle persistence --------------
        assert win.annotations.tree.topLevelItemCount() == 0
        assert win.annotations.status.text() == "No document"
        assert not win.annotations.isVisible()
        assert not win.act_annotations.isChecked()
        view_labels = [a.text() for a in win.view_menu.actions() if a.text()]
        assert "Annotations" in view_labels
        assert win.ribbon.button_for_action(win.act_annotations) is not None

        win.act_annotations.setChecked(True)
        spin(60)
        assert win.annotations.isVisible()
        assert store.get_setting("annotations_visible") == "1"

        # Check stylesheet validity in both themes
        for theme_name in ("dark", "light"):
            qss = build_qss(theme_name)
            assert "annotationsTree" in qss
            assert "annotationsFilter" in qss
            win.apply_theme(theme_name)
            spin(30)
        win.apply_theme("dark")

        # --- 2. Open PDF with zero annotations ------------------------------
        assert win.open_path(pdf_a)
        spin(200)
        assert win.annotations.entry_count() == 0
        assert "No annotations" in win.annotations.status.text()

        # --- 3. Add all 5 annotation types across pages 0, 1, 2 -------------
        # Page 0: FreeText + Highlight
        win._on_text_committed(
            0, QRectF(72, 220, 220, 30), "Review architecture notes", 12.0, "#ff6f00", "helv"
        )
        hl_ref = AnnotRef(0)
        win.undo_stack.push(
            AddHighlight(
                doc=win.doc,
                ref=hl_ref,
                rects=phrase_rects(win.doc, 0, ["alpha", "highlight", "target"]),
                color=(1.0, 0.835, 0.31),
            )
        )

        # Page 1: StrikeOut + Underline
        st_ref = AnnotRef(1)
        win.undo_stack.push(
            AddStrikethrough(
                doc=win.doc,
                ref=st_ref,
                rects=phrase_rects(win.doc, 1, ["obsolete", "strikeout", "phrase"]),
                color=(0.827, 0.184, 0.184),
            )
        )
        ul_ref = AnnotRef(1)
        win.undo_stack.push(
            AddUnderline(
                doc=win.doc,
                ref=ul_ref,
                rects=phrase_rects(win.doc, 1, ["underlined", "theorem", "statement"]),
                color=(0.18, 0.49, 0.196),
            )
        )

        # Page 2: Squiggly + FreeText
        sq_ref = AnnotRef(2)
        win.undo_stack.push(
            AddSquiggly(
                doc=win.doc,
                ref=sq_ref,
                rects=phrase_rects(win.doc, 2, ["squiggly", "grammar", "warning"]),
                color=(0.937, 0.424, 0.0),
            )
        )
        win._on_text_committed(
            2, QRectF(72, 260, 220, 30), "Final sign-off comment", 12.0, "#1565c0", "helv"
        )
        spin(120)

        assert win.annotations.entry_count() == 6, win.annotations.entry_count()
        assert top_level_pages(win.annotations) == [0, 1, 2]
        assert win.annotations.status.text() == "6 annotations on 3 pages", (
            win.annotations.status.text()
        )
        assert win.annotations.tree.topLevelItem(0).text(0) == "Page 1 (2)"
        assert win.annotations.tree.topLevelItem(1).text(0) == "Page 2 (2)"
        assert win.annotations.tree.topLevelItem(2).text(0) == "Page 3 (2)"

        all_rows = visible_children(win.annotations)
        assert any(r.startswith("Text box:") and "architecture notes" in r for r in all_rows), all_rows
        assert any(r.startswith("Highlight:") and "alpha highlight target" in r for r in all_rows), all_rows
        assert any(r.startswith("Strikethrough:") and "obsolete strikeout" in r for r in all_rows), all_rows
        assert any(r.startswith("Underline:") and "underlined theorem" in r for r in all_rows), all_rows
        assert any(r.startswith("Squiggly:") and "squiggly grammar" in r for r in all_rows), all_rows
        assert any(r.startswith("Text box:") and "Final sign-off" in r for r in all_rows), all_rows
        print("all 5 annotation types grouped by page OK")

        # --- 4. Live search filter and kind filter --------------------------
        win.annotations.filter_box.setText("theorem")
        spin(60)
        assert visible_children(win.annotations) == [
            "Underline: underlined theorem statement."
        ], visible_children(win.annotations)
        assert top_level_pages(win.annotations) == [1]
        assert win.annotations.tree.topLevelItem(1).text(0) == "Page 2 (1 of 2)"
        assert win.annotations.status.text() == "Showing 1 of 6 annotations"

        # Filter by type keyword in search box
        win.annotations.filter_box.setText("strikethrough")
        spin(60)
        assert win.annotations.visible_entry_count() == 1
        assert top_level_pages(win.annotations) == [1]

        # Filter by page label in search box
        win.annotations.filter_box.setText("page 3")
        spin(60)
        assert win.annotations.visible_entry_count() == 2
        assert top_level_pages(win.annotations) == [2]

        # Filter with zero matches
        win.annotations.filter_box.setText("nonexistent-xyz")
        spin(60)
        assert win.annotations.visible_entry_count() == 0
        assert top_level_pages(win.annotations) == []
        assert win.annotations.status.text() == "No matching annotations"

        # Clear text filter and test kind_filter dropdown
        win.annotations.filter_box.clear()
        spin(40)
        assert win.annotations.visible_entry_count() == 6

        text_idx = win.annotations.kind_filter.findData("FreeText")
        assert text_idx >= 0
        win.annotations.kind_filter.setCurrentIndex(text_idx)
        spin(40)
        assert win.annotations.visible_entry_count() == 2
        assert top_level_pages(win.annotations) == [0, 2]

        # Combined kind + live text filter
        win.annotations.filter_box.setText("sign-off")
        spin(40)
        assert win.annotations.visible_entry_count() == 1
        assert top_level_pages(win.annotations) == [2]

        # Reset filters
        win.annotations.kind_filter.setCurrentIndex(0)
        win.annotations.filter_box.clear()
        spin(40)
        assert win.annotations.visible_entry_count() == 6
        print("live search and kind filtering OK")

        # --- 5. Clicking entries jumps to page & selects annotation ---------
        win.view.goto_page(0)
        win.act_hand.trigger()
        spin(60)
        assert win.view.tool is Tool.HAND

        sq_item = win.annotations.item_for(2, sq_ref.xref)
        assert sq_item is not None
        win.annotations._on_item_activated(sq_item, 0)
        spin(120)
        assert win.view.tool is Tool.SELECT, "clicking an entry should arm Select tool"
        assert win.view.current_page == 2, win.view.current_page
        assert win.page_spin.value() == 3, win.page_spin.value()
        assert isinstance(win.view.selected_annot, MarkupAnnot)
        assert win.view.selected_annot.xref == sq_ref.xref
        assert win.act_delete.isEnabled()

        # Click FreeText on page 0 -> jumps back to page 0 and selects TextAnnot
        p0_text = win.doc.text_annots(0)[0]
        p0_item = win.annotations.item_for(0, p0_text.xref)
        assert p0_item is not None
        win.annotations._on_item_activated(p0_item, 0)
        spin(120)
        assert win.view.current_page == 0
        assert win.page_spin.value() == 1
        assert isinstance(win.view.selected_annot, TextAnnot)
        assert win.view.selected_annot.xref == p0_text.xref
        assert win.act_edit_box.isEnabled()

        # Clicking a page group header jumps to that page
        win.annotations._on_item_activated(win.annotations.tree.topLevelItem(1), 0)
        spin(100)
        assert win.view.current_page == 1

        # Canvas selection mirrors back to inspector tree
        win.view.select_xref(1, st_ref.xref)
        spin(60)
        cur = win.annotations.tree.currentItem()
        assert cur is not None and cur.data(0, XREF_ROLE) == st_ref.xref
        win.view.clear_selection()
        spin(40)
        assert win.annotations.tree.currentItem() is None
        print("navigation and bidirectional selection sync OK")

        # --- 6. Sync with edits, deletions, and undo/redo history -----------
        # 6a. Edit text box content while a live filter is active
        win.annotations.filter_box.setText("revised")
        spin(40)
        assert win.annotations.visible_entry_count() == 0

        win._on_annot_text_changed(0, p0_text.xref, "Revised architecture summary")
        spin(80)
        assert win.annotations.visible_entry_count() == 1
        updated_item = win.annotations.item_for(0, p0_text.xref)
        assert updated_item is not None and "Revised architecture summary" in updated_item.text(0)

        # Undo text edit -> disappears from "revised" filter and reverts text
        win.undo()
        spin(80)
        assert win.annotations.visible_entry_count() == 0
        win.annotations.filter_box.clear()
        spin(40)
        reverted_item = win.annotations.item_for(0, p0_text.xref)
        assert reverted_item is not None and "Review architecture notes" in reverted_item.text(0)

        # Redo text edit -> updated text returns
        win.redo()
        spin(80)
        assert "Revised architecture summary" in win.annotations.item_for(0, p0_text.xref).text(0)

        # 6b. Delete an annotation via Delete key in the inspector tree
        win.view.select_xref(2, sq_ref.xref)
        spin(40)
        win.annotations.tree.setFocus()
        QTest.keyClick(win.annotations.tree, Qt.Key.Key_Delete)
        spin(80)
        assert win.annotations.entry_count() == 5
        assert win.annotations.item_for(2, sq_ref.xref) is None

        # Delete the remaining text box on page 2 -> Page 3 group vanishes completely
        p2_text = win.doc.text_annots(2)[0]
        win._on_annot_delete_requested(2, p2_text.xref)
        spin(80)
        assert win.annotations.entry_count() == 4
        assert top_level_pages(win.annotations) == [0, 1]

        # Undo both deletions -> Page 3 group and both entries reappear with new xrefs
        win.undo()
        spin(80)
        assert win.annotations.entry_count() == 5
        assert top_level_pages(win.annotations) == [0, 1, 2]

        win.undo()
        spin(80)
        assert win.annotations.entry_count() == 6
        assert sq_ref.xref is not None
        restored_sq_item = win.annotations.item_for(2, sq_ref.xref)
        assert restored_sq_item is not None, "undone markup should reappear with its new xref"

        # Clicking the restored entry jumps to and selects it
        win.annotations._on_item_activated(restored_sq_item, 0)
        spin(100)
        assert win.view.current_page == 2
        assert win.view.selected_annot is not None
        assert win.view.selected_annot.xref == sq_ref.xref

        # Redo delete -> disappears again
        win.redo()
        spin(80)
        assert win.annotations.entry_count() == 5
        # Undo back so we keep all 6
        win.undo()
        spin(80)
        assert win.annotations.entry_count() == 6

        # 6c. Add an annotation on page 3 (previously empty) and undo/redo it
        win._on_text_committed(
            3, QRectF(72, 220, 200, 30), "Page four note", 12.0, "#2b1a10", "helv"
        )
        spin(80)
        assert top_level_pages(win.annotations) == [0, 1, 2, 3]
        assert win.annotations.entry_count() == 7
        win.undo()
        spin(80)
        assert top_level_pages(win.annotations) == [0, 1, 2]
        assert win.annotations.entry_count() == 6
        # 6d. Recolor a highlight and undo/redo -> icon color stays synced
        win.view.select_xref(0, hl_ref.xref)
        spin(40)
        win.highlight_color_button.set_color("#4fc3f7")
        spin(60)
        after_entry = next(e for e in win.annotations.entries_for_page(0) if e.xref == hl_ref.xref)
        assert after_entry.color[2] > 0.8, after_entry.color
        win.undo()
        spin(60)
        reverted_entry = next(e for e in win.annotations.entries_for_page(0) if e.xref == hl_ref.xref)
        assert reverted_entry.color[0] > 0.8 and reverted_entry.color[2] < 0.5, reverted_entry.color

        # 6e. Rotating a page keeps annotations on that page listed and selectable
        win.view.goto_page(0)
        win.rotate_clockwise()
        spin(80)
        assert win.annotations.item_for(0, hl_ref.xref) is not None
        win.undo()
        spin(80)
        assert win.annotations.item_for(0, hl_ref.xref) is not None
        print("live sync with edits, deletions, recolor, rotation, and undo/redo OK")

        # --- 7. Full rewrite save re-syncs xrefs ----------------------------
        rewritten = workdir / "rewritten.pdf"
        assert win._write(rewritten)
        spin(100)
        assert win.annotations.entry_count() == 6
        # Clicking an entry after full rewrite selects the annotation with fresh xref
        first_child = win.annotations.tree.topLevelItem(0).child(0)
        win.annotations._on_item_activated(first_child, 0)
        spin(80)
        assert win.view.selected_annot is not None
        assert win.view.selected_annot.xref == first_child.data(0, XREF_ROLE)
        print("full rewrite save sync OK")

        # --- 8. Multi-tab switching and closing all tabs --------------------
        assert win.open_path(pdf_b)
        spin(150)
        assert win.annotations.entry_count() == 0
        assert "No annotations" in win.annotations.status.text()

        # Switch back to tab 0 -> all 6 annotations return
        win.tabs.setCurrentIndex(0)
        spin(100)
        assert win.annotations.entry_count() == 6

        # Close all tabs -> clears to No document
        while win.tabs.count() > 0:
            win.tab.doc.dirty = False
            assert win.close_current_tab()
            spin(60)
        assert win.annotations.entry_count() == 0
        assert win.annotations.status.text() == "No document"
        print("tab switching and close sync OK")

        # --- 9. Persisted visibility restores in a new window ---------------
        win.close()
        spin(60)
        win2 = MainWindow(store)
        win2.resize(1200, 840)
        win2.show()
        spin(80)
        assert win2.annotations.isVisible(), "annotations dock visibility should persist"
        assert win2.act_annotations.isChecked()
        # Closing the dock directly via its own close() syncs the action and setting
        win2.annotations.close()
        spin(60)
        assert not win2.annotations.isVisible()
        assert not win2.act_annotations.isChecked()
        assert store.get_setting("annotations_visible") == "0"
        win2.close()
        print("dock visibility persistence OK")

    finally:
        store.close()
        shutil.rmtree(workdir, ignore_errors=True)

    print("ANNOTATIONS PANEL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
