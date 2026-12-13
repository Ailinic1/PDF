"""End-to-end tests for the permanent redaction tool."""
from __future__ import annotations

import io
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pymupdf  # noqa: E402
from PIL import Image  # noqa: E402
from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.document import RedactAnnot  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.viewer import Tool  # noqa: E402
from test_highlight_tool import drag, spin  # noqa: E402


def send_mod(view, kind, point: QPoint, buttons, modifiers) -> None:
    event = QMouseEvent(
        kind,
        QPointF(point),
        view.viewport().mapToGlobal(QPointF(point)),
        Qt.MouseButton.LeftButton,
        buttons,
        modifiers,
    )
    QApplication.sendEvent(view.viewport(), event)


def drag_with_mod(view, start: QPoint, end: QPoint, modifiers) -> None:
    send_mod(view, QMouseEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, modifiers)
    steps = 5
    for step in range(1, steps + 1):
        mid = QPoint(
            start.x() + (end.x() - start.x()) * step // steps,
            start.y() + (end.y() - start.y()) * step // steps,
        )
        send_mod(view, QMouseEvent.Type.MouseMove, mid, Qt.MouseButton.LeftButton, modifiers)
    send_mod(view, QMouseEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton, modifiers)


def make_confidential_pdf(path: Path) -> None:
    """Create a 2-page PDF with text, vector graphics, an image, a link, and a rotated page."""
    doc = pymupdf.open()

    # Page 0: normal orientation
    p0 = doc.new_page(width=612, height=792)
    p0.insert_text((72, 90), "PUBLIC-HEADER-OK", fontsize=12)
    p0.insert_text((72, 130), "TOP-SECRET-SSN-999-00-1234", fontsize=12)
    p0.insert_text((72, 152), "SECOND-LINE-CONFIDENTIAL-KEY", fontsize=12)
    p0.insert_text((72, 190), "PUBLIC-FOOTER-STAYS", fontsize=12)

    # Link over sensitive URL area
    p0.insert_text((72, 230), "SECRET-LINK-TARGET", fontsize=12)
    p0.insert_link(
        {
            "kind": pymupdf.LINK_URI,
            "from": pymupdf.Rect(70, 216, 240, 236),
            "uri": "https://secret.internal.example/token",
        }
    )

    # Vector graphic box
    p0.draw_rect(pymupdf.Rect(72, 270, 172, 330), color=(0, 0, 1), fill=(0, 0, 1))

    # Bright green embedded image (100x100)
    img = Image.new("RGB", (100, 100), (0, 255, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    p0.insert_image(pymupdf.Rect(72, 360, 172, 460), stream=buf.getvalue())

    # Page 1: rotated 90 degrees
    p1 = doc.new_page(width=612, height=792)
    p1.insert_text((72, 100), "ROTATED-SECRET-TOKEN", fontsize=12)
    p1.insert_text((72, 200), "ROTATED-PUBLIC-OK", fontsize=12)
    p1.set_rotation(90)

    doc.save(path)
    doc.close()


def to_viewport(win: MainWindow, pno: int, x: float, y: float) -> QPoint:
    item = win.view._items[pno]
    return win.view.mapFromScene(item.mapToScene(QPointF(x, y)))


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-redact-"))
    doc_path = workdir / "confidential.pdf"
    make_confidential_pdf(doc_path)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1180, 820)
    win.show()
    assert win.open_path(doc_path)
    spin(300)

    # Initially no pending redactions; Apply Redactions is disabled.
    assert win.doc.pending_redaction_count() == 0
    assert not win.act_apply_redactions.isEnabled()

    # Arm redaction tool.
    win.act_redact.setChecked(True)
    spin(50)
    assert win.view.tool is Tool.REDACT

    # 1. Mark a multi-line text range (lines containing TOP-SECRET-SSN and SECOND-LINE-CONFIDENTIAL).
    words0 = win.doc.words(0)
    w_secret1 = next(w for w in words0 if "TOP-SECRET" in w[4])
    w_secret2 = next(w for w in words0 if "SECOND-LINE" in w[4])
    drag(
        win.view,
        to_viewport(win, 0, w_secret1[0] + 5, (w_secret1[1] + w_secret1[3]) / 2),
        to_viewport(win, 0, w_secret2[2] - 5, (w_secret2[1] + w_secret2[3]) / 2),
    )
    spin(80)
    assert win.doc.pending_redaction_count(0) == 2, (
        f"expected 2 line redaction marks, got {win.doc.pending_redaction_count(0)}"
    )
    assert win.act_apply_redactions.isEnabled()

    # Undo removes both lines in one step; redo puts them back.
    win.undo()
    spin(50)
    assert win.doc.pending_redaction_count(0) == 0
    assert not win.act_apply_redactions.isEnabled()
    win.redo()
    spin(50)
    assert win.doc.pending_redaction_count(0) == 2
    print("text-range redaction mark + undo/redo OK")

    # 2. Mark rectangular areas over the vector box and the left half of the green image.
    drag(
        win.view,
        to_viewport(win, 0, 68, 266),
        to_viewport(win, 0, 176, 334),
    )
    spin(50)
    drag(
        win.view,
        to_viewport(win, 0, 72, 360),
        to_viewport(win, 0, 122, 460),
    )
    spin(50)
    assert win.doc.pending_redaction_count(0) == 4

    # 3. Shift-drag forces a rectangular region even when starting on text (the link line).
    drag_with_mod(
        win.view,
        to_viewport(win, 0, 68, 214),
        to_viewport(win, 0, 245, 238),
        Qt.KeyboardModifier.ShiftModifier,
    )
    spin(50)
    assert win.doc.pending_redaction_count(0) == 5
    print("rectangular area redaction marks (non-text + Shift-drag) OK")

    # 4. Annotations panel lists pending redactions and filters to Redactions.
    redact_idx = win.annotations.kind_filter.findData("Redact")
    assert redact_idx >= 0
    win.annotations.kind_filter.setCurrentIndex(redact_idx)
    spin(30)
    assert win.annotations.visible_entry_count() == 5

    # Select, recolor, move, delete, and undo a pending redaction mark.
    win.act_select.setChecked(True)
    spin(30)
    mark = win.doc.redact_annots(0)[-1]
    win.view.select_annot(mark)
    spin(30)
    assert isinstance(win.view.selected_annot, RedactAnnot)

    # Context menu for pending redaction offers Apply, Fill colour, and Delete.
    mid_pt = to_viewport(
        win, 0, (mark.rect.x0 + mark.rect.x1) / 2, (mark.rect.y0 + mark.rect.y1) / 2
    )
    ctx_menu = win.canvas_context_menu(mid_pt)
    assert ctx_menu is not None
    ctx_labels = [a.text() for a in ctx_menu.actions() if not a.isSeparator()]
    assert "Apply all redactions..." in ctx_labels
    assert "Fill colour" in ctx_labels
    assert "Delete redaction" in ctx_labels

    # Recolor fill colour with undo/redo.
    assert win.recolor_annotation(mark.pno, mark.xref, "#1f2937")
    spin(30)
    updated = win.doc.find_redact_annot(mark.pno, mark.xref)
    assert updated is not None and updated.fill_color[0] > 0.05
    win.undo()
    spin(30)
    restored = win.doc.find_redact_annot(mark.pno, mark.xref)
    assert restored is not None and restored.fill_color == (0.0, 0.0, 0.0)

    # Delete pending mark with undo/redo.
    win.view.delete_selected()
    spin(30)
    assert win.doc.pending_redaction_count(0) == 4
    win.undo()
    spin(30)
    assert win.doc.pending_redaction_count(0) == 5
    print("pending redaction review, inspector, recolor, and delete/undo OK")

    # 5. Mark sensitive text on rotated page 1 (90 degrees).
    win.view.goto_page(1)
    spin(150)
    words1 = win.doc.words(1)
    w_rot_secret = next(w for w in words1 if "ROTATED-SECRET" in w[4])
    win.act_redact.setChecked(True)
    spin(30)
    drag(
        win.view,
        to_viewport(win, 1, w_rot_secret[0] + 2, w_rot_secret[1] + 2),
        to_viewport(win, 1, w_rot_secret[2] - 2, w_rot_secret[3] - 2),
    )
    spin(60)
    assert win.doc.pending_redaction_count(1) == 1
    assert win.doc.pending_redaction_count() == 6
    print("rotated page redaction mark OK")

    # 6. Cancelling confirmation leaves all pending marks and text untouched.
    orig_confirm = win._confirm_apply_redactions
    confirm_calls = []

    def fake_cancel(count: int, pages: list[int]) -> bool:
        confirm_calls.append((count, list(pages)))
        return False

    win._confirm_apply_redactions = fake_cancel
    assert not win.apply_redactions(confirm=True)
    assert confirm_calls == [(6, [0, 1])]
    assert win.doc.pending_redaction_count() == 6
    assert "TOP-SECRET-SSN-999-00-1234" in win.doc.doc[0].get_text()
    print("confirmation cancel preserves pending marks and content OK")

    # 7. Confirming applies redactions permanently and clears undo history.
    def fake_accept(count: int, pages: list[int]) -> bool:
        confirm_calls.append((count, list(pages)))
        return True

    win._confirm_apply_redactions = fake_accept
    assert win.apply_redactions(confirm=True)
    win._confirm_apply_redactions = orig_confirm
    spin(100)

    assert win.doc.pending_redaction_count() == 0
    assert not win.act_apply_redactions.isEnabled()
    assert not win.undo_stack.can_undo, "undo stack must be cleared after permanent redaction"
    assert win.doc._needs_full_rewrite, "saving after redaction must force a full rewrite"

    # Save document and verify with an independent reader and raw byte inspection.
    assert win.save()
    spin(100)

    raw_bytes = doc_path.read_bytes()
    assert b"TOP-SECRET-SSN-999-00-1234" not in raw_bytes, "redacted text leaked in raw PDF bytes"
    assert b"SECOND-LINE-CONFIDENTIAL-KEY" not in raw_bytes
    assert b"ROTATED-SECRET-TOKEN" not in raw_bytes
    assert b"secret.internal.example" not in raw_bytes

    fresh = pymupdf.open(str(doc_path))
    try:
        t0 = fresh[0].get_text()
        assert "TOP-SECRET-SSN-999-00-1234" not in t0
        assert "SECOND-LINE-CONFIDENTIAL-KEY" not in t0
        assert "SECRET-LINK-TARGET" not in t0
        assert "PUBLIC-HEADER-OK" in t0
        assert "PUBLIC-FOOTER-STAYS" in t0
        assert fresh[0].get_links() == [], "link inside redacted region must be stripped"
        assert list(fresh[0].annots()) == [], "no pending Redact annotations should remain"

        # Check embedded image: left half redacted, right half preserved.
        imgs = fresh[0].get_images()
        assert len(imgs) == 1
        extracted = fresh.extract_image(imgs[0][0])
        im = Image.open(io.BytesIO(extracted["image"]))
        left_px = im.getpixel((20, 50))[:3]
        right_px = im.getpixel((75, 50))[:3]
        assert left_px != (0, 255, 0), f"redacted image pixels were not stripped: {left_px}"
        assert right_px == (0, 255, 0), f"unredacted image pixels were damaged: {right_px}"

        # Check rendered output has black fill over redacted text region.
        pix0 = fresh[0].get_pixmap()
        assert pix0.pixel(100, 126) == (0, 0, 0), f"expected black redaction fill, got {pix0.pixel(100, 126)}"

        # Check rotated page 1: secret stripped, public preserved.
        t1 = fresh[1].get_text()
        assert "ROTATED-SECRET-TOKEN" not in t1
        assert "ROTATED-PUBLIC-OK" in t1
        assert list(fresh[1].annots()) == []
    finally:
        fresh.close()

    print("permanent content stripping (text, image pixels, links, rotated page, raw bytes) OK")
    win.close()
    print("REDACTION TOOL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
