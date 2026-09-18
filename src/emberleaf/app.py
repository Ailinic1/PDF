"""Application entry point."""

from __future__ import annotations

import argparse
import logging
import os
import sys

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from . import APP_ID, APP_NAME, APP_VERSION, ORG_DOMAIN
from .config import icon_path
from .db import StateStore
from .mainwindow import MainWindow
from .pdffont import register_base14

log = logging.getLogger(__name__)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=APP_ID, description=f"{APP_NAME} - PDF editor")
    parser.add_argument("file", nargs="?", help="PDF file to open")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    parser.add_argument("--verbose", action="store_true", help="log debug information")
    parser.add_argument(
        "--no-restore",
        action="store_true",
        help="start with no tabs instead of reopening the last session",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(list(sys.argv[1:] if argv is None else argv))
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    QApplication.setApplicationName(APP_NAME)
    QApplication.setApplicationDisplayName(APP_NAME)
    QApplication.setApplicationVersion(APP_VERSION)
    QApplication.setOrganizationDomain(ORG_DOMAIN)
    # Makes Cinnamon/Wayland match the window to our .desktop entry for the taskbar icon.
    QApplication.setDesktopFileName(APP_ID)

    app = QApplication(sys.argv[:1])
    register_base14()
    path = icon_path()
    if path is not None:
        app.setWindowIcon(QIcon(str(path)))

    store = StateStore()
    window = MainWindow(store)
    window.show()

    if not args.no_restore:
        window.restore_session()
    target = args.file or os.environ.get("EMBERLEAF_OPEN")
    if target:
        window.open_path(target)

    try:
        return app.exec()
    finally:
        store.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
