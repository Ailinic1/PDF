"""Application entry point."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import APP_ID, APP_NAME, APP_VERSION, ORG_DOMAIN
from .instance import InstanceLock, claim_or_forward

log = logging.getLogger(__name__)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=APP_ID, description=f"{APP_NAME} - PDF editor")
    parser.add_argument("files", nargs="*", metavar="file", help="PDF files to open")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    parser.add_argument("--verbose", action="store_true", help="log debug information")
    parser.add_argument(
        "--no-restore",
        action="store_true",
        help="start with no tabs instead of reopening the last session",
    )
    parser.add_argument(
        "--no-update-check",
        action="store_true",
        help="skip scanning the repository for updates on startup",
    )
    return parser.parse_args(argv)


def _absolute(target: str) -> str:
    """An argument as an absolute path, so it still means the same in another process."""
    if target.startswith("file://"):
        target = unquote(urlparse(target).path)
    return str(Path(target).expanduser().absolute())


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    from .cli import is_command

    if is_command(argv):
        # "emberleaf merge ...": the document tools, with no window.
        from .cli import run

        return run(argv)
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    targets = list(args.files)
    if not targets and os.environ.get("EMBERLEAF_OPEN"):
        targets.append(os.environ["EMBERLEAF_OPEN"])
    files = [_absolute(target) for target in targets]

    # Before Qt is loaded: if Emberleaf is already running, this launch only has to
    # pass its files along, and should not pay for starting a GUI it will not show.
    lock = claim_or_forward(files, os.environ.get("DESKTOP_STARTUP_ID", ""))
    if lock is None:
        log.debug("handed %d file(s) to the running %s", len(files), APP_NAME)
        return 0
    restart_request = None
    try:
        exit_code, restart_request = _run(args, files, lock)
    finally:
        lock.release()
    if restart_request is not None:
        from .updater import spawn_restart

        spawn_restart(restart_request)
    return exit_code


def _run(args: argparse.Namespace, files: list[str], lock: InstanceLock) -> tuple[int, object]:
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from .config import icon_path
    from .db import StateStore
    from .listener import InstanceListener
    from .mainwindow import MainWindow
    from .pdffont import register_base14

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
    window = MainWindow(store, verbose=args.verbose)
    window.show()

    if not args.no_restore:
        window.restore_session()
    window.open_files(files)
    window.show_post_update_notice()
    if not args.no_update_check and os.environ.get("EMBERLEAF_NO_UPDATE_CHECK") != "1":
        window.schedule_startup_update_check()

    listener = None
    if lock.server is not None:
        listener = InstanceListener(lock.take_socket(), app)
        listener.filesReceived.connect(window.receive_launch)

    try:
        return app.exec(), window.restart_request
    finally:
        if listener is not None:
            listener.close()
        store.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
