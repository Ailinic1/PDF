"""Grab offscreen screenshots of both themes (also a quick theming smoke test)."""
from __future__ import annotations

import os
import sys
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
    out = ROOT / "tests/out"
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv[:1])
    store = StateStore(out / "shots.db")
    win = MainWindow(store)
    win.resize(1180, 860)
    win.show()
    win.open_path(ROOT / "tests/out/sample.pdf")
    spin(900)
    for theme in ("dark", "light"):
        win.apply_theme(theme)
        spin(700)
        target = out / f"theme-{theme}.png"
        win.grab().save(str(target))
        print("wrote", target)
    win.close()
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
