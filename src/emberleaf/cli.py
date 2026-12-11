"""``emberleaf <command>``: the document tools without the window, for scripts and batches.

    emberleaf merge a.pdf b.pdf scan.jpg -o combined.pdf
    emberleaf split report.pdf --every 10 -d parts/
    emberleaf rotate in.pdf --pages 2-4 --angle 90 -o out.pdf
    emberleaf compress big.pdf -o small.pdf --dpi 120
    emberleaf encrypt in.pdf -o locked.pdf --password secret
    emberleaf number in.pdf -o numbered.pdf --text "Page {n} of {total}"

Pages are numbered from 1 and take ranges like ``1-3,7,10-`` (also ``odd``, ``even``,
``last``). Nothing is ever written over the input unless ``-o`` names it.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

from . import APP_ID, APP_NAME, APP_VERSION, ops

COMMANDS = (
    "merge",
    "split",
    "extract",
    "rotate",
    "delete",
    "reorder",
    "compress",
    "encrypt",
    "decrypt",
    "watermark",
    "number",
    "images-to-pdf",
    "export-images",
    "export-text",
    "redact",
    "flatten",
    "info",
)


def is_command(argv: list[str]) -> bool:
    """Whether the command line asks for a tool rather than files to open."""
    return bool(argv) and argv[0] in COMMANDS and not Path(argv[0]).exists()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=APP_ID,
        description=f"{APP_NAME} {APP_VERSION} document tools. Run '{APP_ID} FILE.pdf' to open the editor.",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    def command(name: str, help_text: str, needs_input: bool = True, output: bool = True):
        p = sub.add_parser(name, help=help_text, description=help_text)
        if needs_input:
            p.add_argument("input", help="the PDF to read")
            p.add_argument("--password", help="password of the input PDF (asked for if needed)")
        if output:
            p.add_argument("-o", "--output", required=True, help="the file to write")
        return p

    p = sub.add_parser("merge", help="join PDFs and pictures into one PDF")
    p.add_argument("inputs", nargs="+", help="files to join, in order")
    p.add_argument("-o", "--output", required=True)
    p.add_argument("--no-bookmarks", action="store_true", help="do not add a bookmark per file")

    p = command("split", "cut a PDF into several files", output=False)
    p.add_argument("-d", "--dir", default=".", help="folder for the pieces")
    p.add_argument("--every", type=int, default=0, help="pages per piece")
    p.add_argument("--ranges", help="pieces as ranges separated by semicolons: '1-3;4-9;10-'")
    p.add_argument("--bookmarks", action="store_true", help="one piece per top-level bookmark")
    p.add_argument("--name", help="file name stem for the pieces")

    p = command("extract", "copy some pages into a new PDF")
    p.add_argument("--pages", required=True)

    p = command("rotate", "turn pages")
    p.add_argument("--pages", default="all")
    p.add_argument("--angle", type=int, default=90, help="90, 180, 270 or -90")

    p = command("delete", "remove pages")
    p.add_argument("--pages", required=True)

    p = command("reorder", "put pages in a new order")
    p.add_argument("--order", required=True, help="the new order, e.g. '3,1,2,4-' or 'reverse'")

    p = command("compress", "write a smaller copy")
    p.add_argument("--dpi", type=int, default=150, help="shrink pictures above this resolution (0: leave them)")
    p.add_argument("--quality", type=int, default=75, help="JPEG quality for shrunk pictures")
    p.add_argument("--scrub", action="store_true", help="also strip metadata, scripts and attachments")

    p = command("encrypt", "protect with a password (AES-256)")
    p.add_argument("--user-password", "--new-password", dest="user_password", help="password to open (asked for if missing)")
    p.add_argument("--owner-password", default="", help="password to change permissions")
    p.add_argument(
        "--allow",
        default=",".join(ops.PERMISSIONS),
        help=f"comma-separated permissions to keep: {', '.join(ops.PERMISSIONS)}, or 'none'",
    )

    command("decrypt", "write a copy without the password")

    p = command("watermark", "write text across pages")
    p.add_argument("--text", required=True)
    p.add_argument("--pages", default="all")
    p.add_argument("--size", type=float, default=64.0)
    p.add_argument("--angle", type=float, default=45.0)
    p.add_argument("--opacity", type=float, default=0.3)
    p.add_argument("--color", default="#999999")
    p.add_argument("--behind", action="store_true")

    p = command("number", "add page numbers, a header or a footer")
    p.add_argument("--text", default="{n}", help="template: {n}, {n:06}, {total}, {filename}, {date}")
    p.add_argument("--pages", default="all")
    p.add_argument("--position", default="bottom-center", choices=ops.POSITIONS)
    p.add_argument("--start", type=int, default=1)
    p.add_argument("--size", type=float, default=10.0)
    p.add_argument("--color", default="#000000")

    p = sub.add_parser("images-to-pdf", help="one page per picture")
    p.add_argument("inputs", nargs="+")
    p.add_argument("-o", "--output", required=True)
    p.add_argument("--page-size", choices=list(ops.PAGE_SIZES), help="fit each picture on this paper")

    p = command("export-images", "render pages to PNG or JPEG files", output=False)
    p.add_argument("-d", "--dir", default=".")
    p.add_argument("--pages", default="all")
    p.add_argument("--dpi", type=int, default=150)
    p.add_argument("--format", default="png", choices=("png", "jpg"))
    p.add_argument("--name", default="page")

    p = command("export-text", "save the text", output=False)
    p.add_argument("-o", "--output", help="text file to write (default: print it)")

    p = command("redact", "black out every occurrence of some text, for good")
    p.add_argument("--text", required=True, action="append", help="text to remove (repeatable)")

    command("flatten", "make annotations and form fields part of the page")

    command("info", "show page count, size, metadata and security", output=False)
    return parser


def _pages(spec: str, doc) -> list[int]:
    return ops.parse_ranges(spec, doc.page_count)


def _open(path: str, password: str | None):
    try:
        doc = ops.open_any(path, password)
    except ops.OpsError as exc:
        if "password" in str(exc).lower() and password is None and sys.stdin.isatty():
            return ops.open_any(path, getpass.getpass(f"Password for {Path(path).name}: "))
        raise
    return doc


def _rgb(text: str) -> tuple[float, float, float]:
    text = text.lstrip("#")
    if len(text) != 6:
        raise ops.OpsError(f"Colours are written like #336699, not {text!r}.")
    return tuple(int(text[i : i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]


def _same_file(a: str, b: str) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False


def _write(doc, output: str, options: ops.SaveOptions | None = None) -> None:
    ops.save_document(doc, output, options or ops.SaveOptions(subset_fonts=False))
    print(f"wrote {output}")


def run(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    try:
        return _dispatch(args)
    except ops.OpsError as exc:
        print(f"{APP_ID} {args.command}: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"{APP_ID} {args.command}: {exc}", file=sys.stderr)
        return 2


def _dispatch(args) -> int:
    name = args.command
    if name == "merge":
        doc = ops.merge_files(args.inputs, bookmarks=not args.no_bookmarks)
        _write(doc, args.output)
        return 0
    if name == "images-to-pdf":
        doc = ops.images_to_pdf(args.inputs, args.page_size)
        _write(doc, args.output)
        return 0

    output = getattr(args, "output", None)
    if output and _same_file(output, args.input):
        # MuPDF keeps the input open while writing; going through a copy is safer
        # than refusing.
        import pymupdf

        doc = pymupdf.open("pdf", Path(args.input).read_bytes())
        if doc.needs_pass and not doc.authenticate(args.password or ""):
            raise ops.OpsError("This PDF is password protected; give --password.")
    else:
        doc = _open(args.input, args.password)

    if name == "split":
        plan = ops.SplitPlan(
            ranges=[r for r in (args.ranges or "").split(";") if r.strip()],
            every=args.every,
            by_bookmarks=args.bookmarks,
        )
        written = ops.split_to_files(doc, args.dir, plan, args.name or Path(args.input).stem)
        for path in written:
            print(f"wrote {path}")
        return 0
    if name == "extract":
        _write(ops.extract_pages(doc, _pages(args.pages, doc)), args.output)
        return 0
    if name == "rotate":
        ops.rotate_pages(doc, _pages(args.pages, doc), args.angle)
        _write(doc, args.output)
        return 0
    if name == "delete":
        ops.delete_pages(doc, _pages(args.pages, doc))
        _write(doc, args.output)
        return 0
    if name == "reorder":
        if args.order.strip().lower() == "reverse":
            ops.reverse_pages(doc)
        else:
            ops.reorder_pages(doc, _pages(args.order, doc))
        _write(doc, args.output)
        return 0
    if name == "compress":
        before = Path(args.input).stat().st_size
        _write(
            doc,
            args.output,
            ops.SaveOptions(image_dpi=args.dpi, image_quality=args.quality, scrub=args.scrub),
        )
        after = Path(args.output).stat().st_size
        print(f"{before:,} bytes -> {after:,} bytes ({100.0 * after / max(before, 1):.0f}%)")
        return 0
    if name == "encrypt":
        password = args.user_password
        if password is None:
            if not sys.stdin.isatty():
                raise ops.OpsError("Give the new password with --user-password.")
            password = getpass.getpass("New password: ")
            if getpass.getpass("Again: ") != password:
                raise ops.OpsError("The two passwords are different.")
        allowed = () if args.allow.strip().lower() == "none" else tuple(
            a.strip() for a in args.allow.split(",") if a.strip()
        )
        _write(
            doc,
            args.output,
            ops.SaveOptions(
                subset_fonts=False,
                user_password=password,
                owner_password=args.owner_password,
                permissions=allowed,
            ),
        )
        return 0
    if name == "decrypt":
        _write(doc, args.output, ops.SaveOptions(subset_fonts=False, decrypt=True))
        return 0
    if name == "watermark":
        ops.add_watermark(
            doc,
            _pages(args.pages, doc),
            args.text,
            fontsize=args.size,
            color=_rgb(args.color),
            opacity=args.opacity,
            angle=args.angle,
            behind=args.behind,
        )
        _write(doc, args.output)
        return 0
    if name == "number":
        ops.stamp_text(
            doc,
            _pages(args.pages, doc),
            template=args.text,
            position=args.position,
            fontsize=args.size,
            color=_rgb(args.color),
            start=args.start,
            filename=Path(args.input).name,
        )
        _write(doc, args.output)
        return 0
    if name == "export-images":
        written = ops.export_images(doc, args.dir, _pages(args.pages, doc), args.dpi, args.format, args.name)
        for path in written:
            print(f"wrote {path}")
        return 0
    if name == "export-text":
        text = ops.export_text(doc)
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
            print(f"wrote {args.output}")
        else:
            sys.stdout.write(text)
        return 0
    if name == "redact":
        found = sum(ops.mark_text_for_redaction(doc, needle) for needle in args.text)
        ops.apply_redactions(doc)
        _write(doc, args.output, ops.SaveOptions(subset_fonts=False, scrub=True))
        print(f"removed {found} match{'es' if found != 1 else ''}")
        return 0
    if name == "flatten":
        ops.flatten(doc)
        _write(doc, args.output)
        return 0
    if name == "info":
        info = {
            "file": str(Path(args.input).resolve()),
            "pages": doc.page_count,
            "page_size_pt": [round(v, 1) for v in (doc[0].rect.width, doc[0].rect.height)] if doc.page_count else None,
            "encrypted": bool(doc.is_encrypted) or bool(doc.needs_pass),
            "form": bool(doc.is_form_pdf),
            "bookmarks": len(doc.get_toc()),
            "metadata": {k: v for k, v in ops.get_metadata(doc).items() if v},
        }
        print(json.dumps(info, indent=2))
        return 0
    raise ops.OpsError(f"unknown command {name!r}")  # pragma: no cover - argparse guards
