"""Verify Emberleaf restores the last-viewed page and zoom, including after a rename."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def main() -> int:
    sample = ROOT / "tests/out/sample.pdf"
    assert sample.is_file(), "run scripts/make_sample_pdf.py first"

    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-state-"))
    doc_path = workdir / "memo.pdf"
    shutil.copy(sample, doc_path)
    db = workdir / "state.db"

    app = QApplication(sys.argv[:1])

    # --- first session: read to page 4 at 150% -----------------------------
    store = StateStore(db)
    win = MainWindow(store)
    win.resize(1000, 760)
    win.show()
    assert win.open_path(doc_path)
    spin(400)
    win.view.set_zoom(1.5)
    win.view.goto_page(3)
    spin(300)
    win.close()
    store.close()
    print("session 1 left at page", 4, "zoom 150%")

    # --- second session: same path, state restored -------------------------
    store = StateStore(db)
    win = MainWindow(store)
    win.resize(1000, 760)
    win.show()
    assert win.open_path(doc_path)
    spin(400)
    print("session 2 restored page", win.view.current_page + 1,
          "zoom", f"{round(win.view.zoom * 100)}%")
    assert win.view.current_page == 3, win.view.current_page
    assert abs(win.view.zoom - 1.5) < 0.01, win.view.zoom
    win.close()
    store.close()

    # --- third session: file renamed, matched by content hash --------------
    renamed = workdir / "renamed-memo.pdf"
    doc_path.rename(renamed)
    store = StateStore(db)
    win = MainWindow(store)
    win.resize(1000, 760)
    win.show()
    assert win.open_path(renamed)
    spin(400)
    print("session 3 (renamed) restored page", win.view.current_page + 1)
    assert win.view.current_page == 3, win.view.current_page
    win.close()
    store.close()

    shutil.rmtree(workdir, ignore_errors=True)
    print("STATE MEMORY OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
