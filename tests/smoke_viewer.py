"""Offscreen smoke test: open the sample PDF, render pages, navigate and zoom."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def main() -> int:
    sample = Path(__file__).resolve().parents[1] / "tests/out/sample.pdf"
    app = QApplication(sys.argv[:1])
    # Fresh database so the run is deterministic and nothing is restored.
    store = StateStore(Path(tempfile.mkdtemp(prefix="emberleaf-smoke-")) / "state.db")
    win = MainWindow(store)
    win.resize(1000, 760)
    win.show()
    spin(200)

    assert win.open_path(sample), "open failed"
    spin(600)
    print("pages:", win.doc.page_count, "zoom:", round(win.view.zoom, 3),
          "fit:", win.view.fit_mode, "visible:", win.view.visible_pages())
    assert win.view.renderer.get(0, win.view.render_zoom()) is not None, "page 0 not rendered"

    win.view.goto_page(3)
    spin(400)
    print("after goto_page(3): current =", win.view.current_page)
    assert win.view.current_page == 3

    win.view.zoom_in(); spin(300)
    print("zoom in ->", round(win.view.zoom, 3))
    win.view.set_zoom(1.0); spin(300)
    win.view.fit_width(); spin(300)
    print("fit width zoom ->", round(win.view.zoom, 3), win.view.fit_mode)

    win.persist_state()
    restored = store.get_state(win.doc.content_hash, win.doc.path)
    print("persisted:", restored)
    assert restored is not None and restored.page == 3

    win.close()
    store.close()
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
