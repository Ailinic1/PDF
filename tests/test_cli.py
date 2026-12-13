"""``emberleaf <command>``: the document tools from a terminal, run as a user would."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402

FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    print(f"  [{'ok  ' if condition else 'FAIL'}] {message}")
    if not condition:
        FAILURES.append(message)


def emberleaf(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    # No display, and no GUI should ever be started by a tool command.
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    kwargs = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(
        [sys.executable, "-m", "emberleaf", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        **kwargs,
    )


def make(path: Path, pages: int, label: str = "Page") -> Path:
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page()
        page.insert_text((72, 100), f"{label} {index + 1} marker", fontsize=18)
    doc.save(path)
    return path


def first_words(path: Path) -> list[str]:
    doc = pymupdf.open(path)
    return [" ".join(w[4] for w in page.get_text("words")[:2]) for page in doc]


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="emberleaf-cli-"))
    a = make(work / "a.pdf", 4)
    b = make(work / "b.pdf", 2, "Other")

    print("help")
    result = emberleaf("merge", "--help")
    check(result.returncode == 0 and "--output" in result.stdout, "emberleaf merge --help")

    print("merge, extract, delete, reorder, rotate")
    out = work / "merged.pdf"
    result = emberleaf("merge", str(a), str(b), "-o", str(out))
    check(result.returncode == 0 and pymupdf.open(out).page_count == 6, f"merge -> 6 pages ({result.stderr.strip()})")
    result = emberleaf("extract", str(out), "--pages", "5,1", "-o", str(work / "x.pdf"))
    check(first_words(work / "x.pdf") == ["Other 1", "Page 1"], f"extract 5,1 -> {first_words(work / 'x.pdf')}")
    result = emberleaf("delete", str(a), "--pages", "2-3", "-o", str(work / "d.pdf"))
    check(first_words(work / "d.pdf") == ["Page 1", "Page 4"], "delete 2-3")
    result = emberleaf("reorder", str(a), "--order", "reverse", "-o", str(work / "r.pdf"))
    check(first_words(work / "r.pdf")[0] == "Page 4", "reorder reverse")
    result = emberleaf("rotate", str(a), "--pages", "even", "--angle", "90", "-o", str(work / "t.pdf"))
    check([p.rotation for p in pymupdf.open(work / "t.pdf")] == [0, 90, 0, 90], "rotate even pages")

    print("split")
    result = emberleaf("split", str(out), "--every", "4", "-d", str(work / "parts"))
    names = sorted(p.name for p in (work / "parts").glob("*.pdf"))
    check(names == ["merged-01.pdf", "merged-02.pdf"], f"split every 4 -> {names}")

    print("stamping")
    result = emberleaf("number", str(a), "--text", "{n} / {total}", "-o", str(work / "n.pdf"))
    check(bool(pymupdf.open(work / "n.pdf")[2].search_for("3 / 4")), "page numbers")
    result = emberleaf("watermark", str(a), "--text", "DRAFT", "-o", str(work / "w.pdf"))
    check(bool(pymupdf.open(work / "w.pdf")[0].search_for("DRAFT")), "watermark")

    print("security")
    locked = work / "locked.pdf"
    result = emberleaf("encrypt", str(a), "--user-password", "pw", "--allow", "print", "-o", str(locked))
    check(result.returncode == 0 and pymupdf.open(locked).needs_pass, "encrypt")
    result = emberleaf("info", str(locked))
    check(result.returncode == 2 and "password" in result.stderr, "a locked file without its password is refused, not crashed on")
    result = emberleaf("decrypt", str(locked), "--password", "pw", "-o", str(work / "open.pdf"))
    check(result.returncode == 0 and not pymupdf.open(work / "open.pdf").needs_pass, "decrypt with the password")

    print("redact, compress, export, info")
    secret = work / "secret.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "Patient Jane Roe, file 991", fontsize=12)
    doc.save(secret)
    result = emberleaf("redact", str(secret), "--text", "Jane Roe", "-o", str(work / "clean.pdf"))
    clean = pymupdf.open(work / "clean.pdf")
    check("Jane" not in clean[0].get_text() and "991" in clean[0].get_text(), "redact removes only the name")
    result = emberleaf("compress", str(out), "-o", str(work / "small.pdf"))
    check(result.returncode == 0 and "bytes" in result.stdout, "compress reports the sizes")
    result = emberleaf("export-images", str(a), "--pages", "1", "--dpi", "50", "-d", str(work / "img"))
    check((work / "img" / "page-1.png").exists(), "export-images")
    result = emberleaf("export-text", str(a))
    check("Page 3 marker" in result.stdout, "export-text to the terminal")
    result = emberleaf("info", str(out))
    info = json.loads(result.stdout)
    check(info["pages"] == 6 and info["bookmarks"] == 2, f"info -> {info['pages']} pages, {info['bookmarks']} bookmarks")

    print("mistakes")
    result = emberleaf("extract", str(a), "--pages", "9", "-o", str(work / "bad.pdf"))
    check(result.returncode == 2 and "4" in result.stderr, f"a page past the end: {result.stderr.strip()}")
    result = emberleaf("rotate", str(work / "nope.pdf"), "-o", str(work / "bad.pdf"))
    check(result.returncode == 2 and "No such file" in result.stderr, "a missing file is reported")
    result = emberleaf("rotate", str(a), "--angle", "90", "-o", str(a))
    check(result.returncode == 0 and pymupdf.open(a)[0].rotation == 90, "writing over the input works")

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("command line passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
