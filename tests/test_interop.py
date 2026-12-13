"""Confirm Emberleaf's annotations survive in *other* PDF viewers.

Xreader (Linux Mint's default) and evince both render with poppler, which is a
completely separate implementation from the PyMuPDF used to write the file. This test
renders the saved document with poppler's own `pdftoppm` and checks the annotation ink
actually appears, which is the real question: "does it look right in Xreader?"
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

from emberleaf.document import PdfDocument  # noqa: E402
from emberleaf.theme import to_pdf_rgb  # noqa: E402

TEXT_INK = "#ff6f00"
HIGHLIGHT_INK = "#ffd54f"
STRIKEOUT_INK = "#d32f2f"
RECOLORED_STRIKEOUT_INK = "#1565c0"


def count_near(path: Path, target: str, tolerance: int = 45) -> int:
    from PIL import Image

    want = tuple(int(target[i : i + 2], 16) for i in (1, 3, 5))
    pixels = Image.open(path).convert("RGB").tobytes()
    hits = 0
    for i in range(0, len(pixels), 3):
        if (
            abs(pixels[i] - want[0]) <= tolerance
            and abs(pixels[i + 1] - want[1]) <= tolerance
            and abs(pixels[i + 2] - want[2]) <= tolerance
        ):
            hits += 1
    return hits


def main() -> int:
    if shutil.which("pdftoppm") is None:
        print("SKIP: poppler's pdftoppm is not installed")
        return 0

    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-interop-"))
    target = workdir / "interop.pdf"
    shutil.copy(ROOT / "tests/out/sample.pdf", target)

    # --- annotate pages 1 and 3, then save incrementally --------------------
    doc = PdfDocument(target)
    doc.add_freetext(
        0,
        pymupdf.Rect(70, 690, 430, 760),
        "Emberleaf wrote this FreeText annotation.",
        16,
        to_pdf_rgb(TEXT_INK),
    )
    rects = doc.snap_selection(0, pymupdf.Point(80, 130), pymupdf.Point(460, 200))
    assert rects, "expected snapped text rectangles"
    doc.add_highlight(0, rects, to_pdf_rgb(HIGHLIGHT_INK))
    strike_rects = doc.snap_selection(0, pymupdf.Point(80, 255), pymupdf.Point(460, 290))
    assert strike_rects, "expected snapped strikethrough rectangles"
    strike_xref = doc.add_strikethrough(0, strike_rects, to_pdf_rgb(STRIKEOUT_INK))
    doc.add_highlight(
        2,
        doc.snap_selection(2, pymupdf.Point(80, 130), pymupdf.Point(300, 145)),
        to_pdf_rgb(HIGHLIGHT_INK),
    )
    doc.add_strikethrough(
        2,
        doc.snap_selection(2, pymupdf.Point(80, 255), pymupdf.Point(300, 270)),
        to_pdf_rgb(STRIKEOUT_INK),
    )
    incremental = doc.save()
    doc.close()
    print("saved incrementally:", incremental)

    # --- what poppler sees --------------------------------------------------
    info = subprocess.run(
        ["pdfinfo", str(target)], capture_output=True, text=True, check=True
    ).stdout
    pages = next(line for line in info.splitlines() if line.startswith("Pages:"))
    print("poppler reads the file:", pages.strip())

    subprocess.run(
        ["pdftoppm", "-png", "-r", "100", "-f", "1", "-l", "1", str(target), str(workdir / "p")],
        check=True,
        capture_output=True,
    )
    rendered = next(workdir.glob("p-*.png"))
    text_pixels = count_near(rendered, TEXT_INK)
    highlight_pixels = count_near(rendered, HIGHLIGHT_INK)
    strikeout_pixels = count_near(rendered, STRIKEOUT_INK)
    print(
        f"poppler render: {text_pixels} text-ink px, {highlight_pixels} highlight px, "
        f"{strikeout_pixels} strikeout px"
    )
    assert text_pixels > 100, f"FreeText did not render in poppler ({text_pixels} px)"
    assert highlight_pixels > 2000, f"Highlight did not render in poppler ({highlight_pixels} px)"
    assert strikeout_pixels > 150, f"StrikeOut did not render in poppler ({strikeout_pixels} px)"

    # --- and the annotation objects themselves are intact -------------------
    reopened = pymupdf.open(target)
    kinds = {
        page.number: sorted(a.type[1] for a in page.annots()) for page in reopened
    }
    kinds = {k: v for k, v in kinds.items() if v}
    print("annotation objects after round-trip:", kinds)
    assert kinds == {
        0: ["FreeText", "Highlight", "StrikeOut"],
        2: ["Highlight", "StrikeOut"],
    }, kinds
    reopened.close()

    # --- recoloring an existing strikethrough also survives in poppler ------
    recolor_doc = PdfDocument(target)
    assert recolor_doc.update_markup(0, strike_xref, color=to_pdf_rgb(RECOLORED_STRIKEOUT_INK))
    recolor_inc = recolor_doc.save()
    recolor_doc.close()
    print("recolored strikethrough saved incrementally:", recolor_inc)

    subprocess.run(
        [
            "pdftoppm",
            "-png",
            "-r",
            "100",
            "-f",
            "1",
            "-l",
            "1",
            str(target),
            str(workdir / "recolored"),
        ],
        check=True,
        capture_output=True,
    )
    recolored_png = next(workdir.glob("recolored-*.png"))
    old_strike_px = count_near(recolored_png, STRIKEOUT_INK)
    new_strike_px = count_near(recolored_png, RECOLORED_STRIKEOUT_INK)
    print(f"poppler recolored strikeout: {old_strike_px} old red px, {new_strike_px} new blue px")
    assert old_strike_px == 0, f"old StrikeOut colour still rendered ({old_strike_px} px)"
    assert new_strike_px > 150, f"recolored StrikeOut did not render ({new_strike_px} px)"

    shutil.copy(target, ROOT / "tests/out/annotated-interop.pdf")
    shutil.rmtree(workdir, ignore_errors=True)
    print("INTEROP OK - annotations render in poppler (Xreader / evince)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
