"""Generate a small multi-page sample PDF used for manual and automated testing."""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf

LOREM = (
    "Emberleaf renders this page with PyMuPDF. Highlighting snaps to the words below, "
    "so dragging across a line produces a marker-pen sweep rather than a loose box. "
    "Text annotations are written as real FreeText objects, readable in any viewer."
)


def build(path: Path, pages: int = 5) -> Path:
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page(width=595, height=842)  # A4 in points
        page.insert_text((72, 90), f"Sample document - page {index + 1}", fontsize=20, fontname="helv")
        text_rect = pymupdf.Rect(72, 120, 523, 700)
        body = "\n\n".join(f"{number}. {LOREM}" for number in range(1, 7))
        page.insert_textbox(text_rect, body, fontsize=11, fontname="helv", align=0)
    doc.save(str(path), garbage=3, deflate=True)
    doc.close()
    return path


CHAPTERS = [
    ("Part One: Foundations", 1, [("What a PDF really is", 2), ("Objects and streams", 2)]),
    ("Part Two: Annotations", 1, [("FreeText", 2), ("Highlights and quads", 2)]),
    ("Part Three: Rendering", 1, [("Rasterising a page", 2)]),
]


def build_book(path: Path) -> Path:
    """A document with headings *and* a real outline, for the chapters panel."""
    doc = pymupdf.open()
    toc = []
    for title, level, sections in CHAPTERS:
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 96), title, fontsize=24, fontname="hebo")
        toc.append([level, title, doc.page_count])
        y = 150
        for section, sub_level in sections:
            page.insert_text((72, y), section, fontsize=15, fontname="hebo")
            toc.append([sub_level, section, doc.page_count])
            body = pymupdf.Rect(72, y + 14, 523, y + 220)
            page.insert_textbox(body, LOREM + " " + LOREM, fontsize=10.5, fontname="helv")
            y += 250
    doc.set_toc(toc)
    doc.save(str(path), garbage=3, deflate=True)
    doc.close()
    return path


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "tests/out/sample.pdf")
    target.parent.mkdir(parents=True, exist_ok=True)
    print(build(target))
    print(build_book(target.with_name("book.pdf")))
