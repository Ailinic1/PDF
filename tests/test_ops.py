"""The whole-document operations behind the Pages and Document menus and the CLI.

No Qt here: every check runs on plain PyMuPDF documents and real files, and where a
second PDF implementation is installed (qpdf, poppler) its opinion is asked too.
"""
from __future__ import annotations


import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402

from emberleaf import ops  # noqa: E402

FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    status = "ok  " if condition else "FAIL"
    print(f"  [{status}] {message}")
    if not condition:
        FAILURES.append(message)


def numbered(pages: int, size=(595, 842), label: str = "Page") -> pymupdf.Document:
    """A document whose pages say which page they are, so order can be read back."""
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page(width=size[0], height=size[1])
        page.insert_text((72, 100), f"{label} {index + 1} marker", fontsize=18)
    return doc


def labels(doc: pymupdf.Document) -> list[str]:
    out = []
    for page in doc:
        words = page.get_text("words")
        # "Page 3 marker" -> "3"
        for i, w in enumerate(words):
            if w[4] in ("Page", "Other", "Scan") and i + 1 < len(words):
                out.append(f"{w[4]}{words[i + 1][4]}")
                break
        else:
            out.append("-")
    return out


def picture(path: Path, size=(400, 300), color=(30, 120, 200)) -> Path:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, *size), False)
    pix.set_rect(pix.irect, color)
    # Some texture, so JPEG recompression has something to do.
    for x in range(0, size[0], 7):
        for y in range(0, size[1], 5):
            pix.set_pixel(x, y, ((x * 3) % 255, (y * 5) % 255, (x + y) % 255))
    pix.save(str(path))
    return path


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="emberleaf-ops-"))
    print(f"workdir {work}")

    print("page ranges")
    check(ops.parse_ranges("1-3, 5, 8-", 10) == [0, 1, 2, 4, 7, 8, 9], "1-3, 5, 8- on 10 pages")
    check(ops.parse_ranges("odd", 5) == [0, 2, 4], "odd")
    check(ops.parse_ranges("even", 5) == [1, 3], "even")
    check(ops.parse_ranges("last", 5) == [4], "last")
    check(ops.parse_ranges("5-3", 6) == [4, 3, 2], "a reversed range runs backwards")
    check(ops.parse_ranges("", 3) == [0, 1, 2], "empty means all")
    try:
        ops.parse_ranges("2-9", 4)
        check(False, "a page past the end is refused")
    except ops.OpsError as exc:
        check("4" in str(exc), f"a page past the end is refused ({exc})")
    check(ops.format_ranges([0, 1, 2, 4, 6, 7]) == "1-3, 5, 7-8", "ranges are written back compactly")

    print("rotate, delete, reorder, move, duplicate, reverse")
    doc = numbered(6)
    ops.rotate_pages(doc, [1, 3], 90)
    ops.rotate_pages(doc, [3], 90)
    check([p.rotation for p in doc] == [0, 90, 0, 180, 0, 0], "rotations add up")
    ops.rotate_pages(doc, [0], -90)
    check(doc[0].rotation == 270, "-90 is 270")
    try:
        ops.rotate_pages(doc, [0], 45)
        check(False, "45 degrees is refused")
    except ops.OpsError:
        check(True, "45 degrees is refused")
    ops.delete_pages(doc, [1, 4])
    check(labels(doc) == ["Page1", "Page3", "Page4", "Page6"], f"delete 2 and 5 -> {labels(doc)}")
    try:
        ops.delete_pages(doc, [0, 1, 2, 3])
        check(False, "deleting every page is refused")
    except ops.OpsError:
        check(doc.page_count == 4, "deleting every page is refused and changes nothing")
    ops.reorder_pages(doc, [3, 0, 1, 2])
    check(labels(doc) == ["Page6", "Page1", "Page3", "Page4"], f"reorder -> {labels(doc)}")
    moved = ops.move_pages(doc, [0], 4)
    check(labels(doc) == ["Page1", "Page3", "Page4", "Page6"] and moved == [3], f"move first to end -> {labels(doc)} {moved}")
    moved = ops.move_pages(doc, [2, 3], 0)
    check(labels(doc) == ["Page4", "Page6", "Page1", "Page3"] and moved == [0, 1], f"move two to the start -> {labels(doc)}")
    copies = ops.duplicate_pages(doc, [1])
    check(labels(doc) == ["Page4", "Page6", "Page6", "Page1", "Page3"] and copies == [2], f"duplicate -> {labels(doc)}")
    ops.reverse_pages(doc)
    check(labels(doc) == ["Page3", "Page1", "Page6", "Page6", "Page4"], f"reverse -> {labels(doc)}")

    print("insert")
    doc = numbered(3)
    added = ops.insert_blank_pages(doc, 1, 2)
    check(doc.page_count == 5 and added == [1, 2], "two blank pages after page 1")
    check(not doc[1].get_text().strip() and doc[1].rect == doc[0].rect, "blank pages match their neighbour's size")
    ops.insert_blank_pages(doc, doc.page_count, 1, "Letter")
    check(tuple(doc[-1].rect)[2:] == (612.0, 792.0), "a Letter page appended")
    other = numbered(4, label="Other")
    other_path = work / "other.pdf"
    other.save(other_path)
    added = ops.insert_file(doc, other_path, 0, "2-3")
    check(labels(doc)[:3] == ["Other2", "Other3", "Page1"] and added == [0, 1], f"pages 2-3 of another file at the start -> {labels(doc)[:3]}")
    scan = picture(work / "scan.png")
    added = ops.insert_file(doc, scan, doc.page_count)
    check(len(added) == 1 and doc[-1].get_images(), "a picture inserted as a page")

    print("crop")
    doc = numbered(2)
    ops.crop_pages(doc, [0], left=36, top=72, right=36, bottom=0)
    check(abs(doc[0].rect.width - 523) < 0.6 and abs(doc[0].rect.height - 770) < 0.6, f"cropped to {doc[0].rect}")
    check(doc[1].rect.width == 595, "the other page is untouched")
    doc[1].set_rotation(90)
    ops.crop_pages(doc, [1], top=100)
    # On a page turned 90 degrees, "top" as seen is the page's left edge.
    check(abs(doc[1].rect.height - 495) < 0.6 or abs(doc[1].rect.width - 742) < 0.6, f"cropping a turned page trims what is seen at the top ({doc[1].rect})")

    print("extract, merge, split")
    doc = numbered(10)
    piece = ops.extract_pages(doc, [8, 2])
    check(labels(piece) == ["Page9", "Page3"], f"extract keeps the order asked for -> {labels(piece)}")
    a = work / "a.pdf"
    b = work / "b.pdf"
    numbered(3).save(a)
    numbered(2, label="Other").save(b)
    merged = ops.merge_files([a, b, scan])
    check(merged.page_count == 6, f"merge: 3 + 2 + a picture = {merged.page_count} pages")
    toc = merged.get_toc()
    check([t[1] for t in toc] == ["a", "b", "scan"] and [t[2] for t in toc] == [1, 4, 6], f"one bookmark per file -> {toc}")
    merged.close()
    plain = ops.merge_files([a, b], bookmarks=False)
    check(not plain.get_toc(), "bookmarks can be left out")

    big = numbered(7)
    big.set_toc([[1, "One", 1], [1, "Two", 3], [2, "Two point one", 4], [1, "Three", 6]])
    groups = ops.split_groups(big, ops.SplitPlan())
    check(groups == [[i] for i in range(7)], "split: one page per file by default")
    groups = ops.split_groups(big, ops.SplitPlan(every=3))
    check(groups == [[0, 1, 2], [3, 4, 5], [6]], f"split every 3 -> {groups}")
    groups = ops.split_groups(big, ops.SplitPlan(ranges=["1-2", "3-", ]))
    check(groups == [[0, 1], [2, 3, 4, 5, 6]], f"split at ranges -> {groups}")
    groups = ops.split_groups(big, ops.SplitPlan(by_bookmarks=True))
    check(groups == [[0, 1], [2, 3, 4], [5, 6]], f"split by top-level bookmark -> {groups}")
    out_dir = work / "split"
    written = ops.split_to_files(big, out_dir, ops.SplitPlan(every=3), "report")
    check([p.name for p in written] == ["report-01.pdf", "report-02.pdf", "report-03.pdf"], f"files {[p.name for p in written]}")
    check(labels(pymupdf.open(written[1])) == ["Page4", "Page5", "Page6"], "the second piece holds pages 4-6")

    print("page numbers, headers, watermark")
    doc = numbered(3)
    doc[1].set_rotation(90)
    stamped = ops.stamp_text(doc, range(3), "Page {n} of {total}", "bottom-center", fontsize=10)
    check(stamped == 3, "numbers on 3 pages")
    for pno in range(3):
        found = doc[pno].search_for(f"Page {pno + 1} of 3")
        check(bool(found), f"page {pno + 1} says 'Page {pno + 1} of 3'")
    # On the turned page the number must read left to right as the page is seen,
    # and sit near the bottom edge as seen.
    line = next(
        l for b in doc[1].get_text("dict")["blocks"] for l in b.get("lines", ())
        if "of 3" in "".join(s["text"] for s in l["spans"])
    )
    seen = pymupdf.Rect(line["bbox"]) * doc[1].rotation_matrix
    check(abs(seen.y1 - doc[1].rect.height) < 45, f"number sits at the bottom of the turned page as seen ({seen})")

    m = doc[1].rotation_matrix
    turned = pymupdf.Point(line["dir"]) * pymupdf.Matrix(m.a, m.b, m.c, m.d, 0, 0)
    check(abs(turned.x - 1) < 0.01 and abs(turned.y) < 0.01, f"and reads left to right as seen (dir {line['dir']})")
    ops.stamp_text(doc, [0], "CASE-{n:06}", "top-right", start=41)
    check(bool(doc[0].search_for("CASE-000041")), "Bates numbering pads the number")
    ops.stamp_text(doc, [2], "{filename} {date}", "top-left", filename="brief.pdf")
    check(bool(doc[2].search_for("brief.pdf")), "the file name goes in a header")
    count = ops.add_watermark(doc, range(3), "DRAFT", fontsize=72, opacity=0.25, angle=45)
    check(count == 3 and all(doc[p].search_for("DRAFT") for p in range(3)), "watermark on every page")
    behind = numbered(1)
    ops.add_watermark(behind, [0], "UNDER", behind=True)
    check(bool(behind[0].search_for("UNDER")), "a watermark can go behind the text")

    print("flatten, redact, scrub, metadata")
    doc = numbered(2)
    doc[0].add_rect_annot((100, 200, 200, 260))
    doc[0].add_text_annot((300, 300), "note")
    widget = pymupdf.Widget()
    widget.field_name = "name"
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.rect = pymupdf.Rect(100, 400, 300, 420)
    widget.field_value = "Ada"
    doc[1].add_widget(widget)
    ops.flatten(doc)
    check(not list(doc[0].annots()) and not list(doc[1].widgets()), "flatten leaves no annotations or fields")
    check(bool(doc[1].search_for("Ada")), "the filled-in value is now page text")

    doc = numbered(3)
    doc[0].insert_text((72, 200), "Account 12345678 belongs to Jane Roe", fontsize=12)
    doc[2].insert_text((72, 200), "Jane Roe signed here", fontsize=12)
    marked = ops.mark_text_for_redaction(doc, "Jane Roe")
    check(marked == 2 and ops.redaction_count(doc) == 2, f"two matches marked ({marked})")
    check(bool(doc[0].search_for("Jane Roe")), "marking alone removes nothing")
    ops.apply_redactions(doc)
    check(not any(doc[p].search_for("Jane Roe") for p in range(3)), "after applying, the name is gone from the text")
    check(bool(doc[0].search_for("12345678")), "and the rest of the line stays")
    check(ops.redaction_count(doc) == 0, "no marks left")
    redacted = work / "redacted.pdf"
    ops.save_document(doc, redacted, ops.SaveOptions(scrub=True))
    raw = redacted.read_bytes()
    check(b"Jane" not in raw, "the saved file holds no trace of the name")

    doc = numbered(1)
    ops.set_metadata(doc, {"title": "Grant report", "author": "Lab", "keywords": "pdf"})
    check(ops.get_metadata(doc)["title"] == "Grant report", "metadata written")
    doc.embfile_add("secret.txt", b"hidden")
    ops.scrub(doc)
    check(not ops.get_metadata(doc)["title"] and doc.embfile_count() == 0, "scrub clears metadata and attachments")

    print("save: compress, encrypt, decrypt")
    heavy = pymupdf.open()
    photo = picture(work / "photo.png", (2400, 1800))
    for _ in range(3):
        page = heavy.new_page()
        page.insert_image(pymupdf.Rect(36, 36, 300, 236), filename=str(photo))
    heavy_path = work / "heavy.pdf"
    heavy.save(heavy_path, deflate=True)
    small = work / "small.pdf"
    ops.save_document(pymupdf.open(heavy_path), small, ops.SaveOptions(image_dpi=96, image_quality=60))
    before, after = heavy_path.stat().st_size, small.stat().st_size
    check(after < before * 0.6, f"compress: {before:,} -> {after:,} bytes")
    check(pymupdf.open(small).page_count == 3, "the smaller copy still has 3 pages")

    locked = work / "locked.pdf"
    ops.save_document(
        numbered(2),
        locked,
        ops.SaveOptions(user_password="open sesame", owner_password="owner", permissions=("print",)),
    )
    reopened = pymupdf.open(locked)
    check(reopened.needs_pass, "the protected copy needs a password")
    check(not reopened.authenticate("wrong"), "a wrong password does not open it")
    check(reopened.authenticate("open sesame") > 0, "the right one does")
    perms = reopened.permissions
    check(bool(perms & pymupdf.PDF_PERM_PRINT) and not perms & pymupdf.PDF_PERM_COPY, "printing kept, copying taken away")
    try:
        ops.open_any(locked)
        check(False, "open_any asks for the password")
    except ops.OpsError as exc:
        check("password" in str(exc), "open_any asks for the password")
    unlocked = work / "unlocked.pdf"
    ops.save_document(ops.open_any(locked, "open sesame"), unlocked, ops.SaveOptions(decrypt=True))
    check(not pymupdf.open(unlocked).needs_pass, "decrypt writes a copy with no password")
    if shutil.which("qpdf"):
        result = subprocess.run(
            ["qpdf", "--show-encryption", "--password=open sesame", str(locked)],
            capture_output=True,
            text=True,
        )
        check("AESv3" in result.stdout or "256" in result.stdout, "qpdf reads it as AES-256")
        result = subprocess.run(["qpdf", "--check", str(small)], capture_output=True, text=True)
        check(result.returncode == 0, "qpdf finds nothing wrong with the compressed file")
    else:
        print("  (qpdf not installed: skipped the second opinion)")

    print("export and pictures")
    doc = numbered(3)
    written = ops.export_images(doc, work / "png", [0, 2], dpi=72, fmt="png", stem="pg")
    check([p.name for p in written] == ["pg-1.png", "pg-3.png"], f"export {[p.name for p in written]}")
    first = pymupdf.Pixmap(str(written[0]))
    check((first.width, first.height) == (595, 842), f"72 dpi of A4 is 595x842 ({first.width}x{first.height})")
    jpgs = ops.export_images(doc, work / "jpg", None, dpi=50, fmt="jpg")
    check(len(jpgs) == 3 and jpgs[0].read_bytes()[:2] == b"\xff\xd8", "JPEG export")
    text = ops.export_text(doc)
    check(text.count("\f") == 2 and "Page 2 marker" in text, "text export, pages split by form feeds")
    images = ops.extract_images(pymupdf.open(heavy_path), work / "embedded")
    check(len(images) >= 1 and images[0].stat().st_size > 1000, f"embedded pictures saved ({len(images)})")
    from_pictures = ops.images_to_pdf([scan, photo], page_size="A4")
    check(
        from_pictures.page_count == 2 and tuple(from_pictures[0].rect)[2:] == (842.0, 595.0),
        "pictures to A4, a wide picture on a landscape page",
    )
    native = ops.images_to_pdf([scan])
    check(abs(native[0].rect.width - 300) < 1, "without a page size the page is the picture's size (400 px at 96 dpi)")

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed:")
        for message in FAILURES:
            print(f"  - {message}")
        return 1
    print("all document operations passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
