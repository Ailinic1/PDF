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


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "tests/out/sample.pdf")
    target.parent.mkdir(parents=True, exist_ok=True)
    print(build(target))
