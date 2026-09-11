"""The Emberleaf main window: toolbar, page canvas and status bar."""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, Slot
from PySide6.QtGui import QAction, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSpinBox,
    QToolBar,
    QToolButton,
    QWidget,
)

from . import APP_NAME, APP_VERSION
from .config import icon_path
from .db import StateStore, ViewState
from .document import PdfDocument, PdfError
from .render import PageRenderer
from .theme import DARK
from .viewer import MAX_ZOOM, MIN_ZOOM, PdfView

log = logging.getLogger(__name__)

ZOOM_PRESETS = ["Fit width", "Fit page", "50%", "75%", "100%", "125%", "150%", "200%", "400%"]
#: How often the current page/zoom is flushed to SQLite while reading.
STATE_FLUSH_MS = 4000


class MainWindow(QMainWindow):
    def __init__(self, store: StateStore, parent: QWidget | None = None):
        super().__init__(parent)
        self.store = store
        self.doc: PdfDocument | None = None
        self.renderer = PageRenderer(self)
        self.view = PdfView(self)
        self._suppress_sync = False

        self.setWindowTitle(APP_NAME)
        self.setCentralWidget(self.view)
        self.resize(1100, 820)
        self.setAcceptDrops(True)
        path = icon_path()
        if path is not None:
            self.setWindowIcon(QIcon(str(path)))

        self._build_actions()
        self._build_toolbar()
        self._build_statusbar()

        self.view.pageChanged.connect(self._on_page_changed)
        self.view.zoomChanged.connect(self._on_zoom_changed)

        self._flush_timer = QTimer(self)
        self._flush_timer.setInterval(STATE_FLUSH_MS)
        self._flush_timer.timeout.connect(self.persist_state)
        self._flush_timer.start()

        self._update_enabled()

    # -- construction -------------------------------------------------------

    def _build_actions(self) -> None:
        self.act_open = QAction("Open", self)
        self.act_open.setShortcut(QKeySequence.StandardKey.Open)
        self.act_open.setToolTip("Open a PDF (Ctrl+O)")
        self.act_open.triggered.connect(self.open_dialog)

        self.act_zoom_in = QAction("Zoom in", self)
        self.act_zoom_in.setShortcuts([QKeySequence.StandardKey.ZoomIn, QKeySequence("Ctrl+=")])
        self.act_zoom_in.triggered.connect(self.view.zoom_in)

        self.act_zoom_out = QAction("Zoom out", self)
        self.act_zoom_out.setShortcut(QKeySequence.StandardKey.ZoomOut)
        self.act_zoom_out.triggered.connect(self.view.zoom_out)

        self.act_fit_width = QAction("Fit width", self)
        self.act_fit_width.setShortcut(QKeySequence("Ctrl+1"))
        self.act_fit_width.triggered.connect(self.view.fit_width)

        self.act_fit_page = QAction("Fit page", self)
        self.act_fit_page.setShortcut(QKeySequence("Ctrl+2"))
        self.act_fit_page.triggered.connect(self.view.fit_page)

        self.act_prev = QAction("Previous page", self)
        self.act_prev.setShortcut(QKeySequence("Ctrl+Left"))
        self.act_prev.triggered.connect(self.view.prev_page)

        self.act_next = QAction("Next page", self)
        self.act_next.setShortcut(QKeySequence("Ctrl+Right"))
        self.act_next.triggered.connect(self.view.next_page)

        self.act_quit = QAction("Quit", self)
        self.act_quit.setShortcut(QKeySequence.StandardKey.Quit)
        self.act_quit.triggered.connect(self.close)
        self.addAction(self.act_quit)

        self.act_about = QAction("About Emberleaf", self)
        self.act_about.triggered.connect(self._show_about)

    def _build_toolbar(self) -> None:
        bar = QToolBar("Main", self)
        bar.setObjectName("mainToolBar")
        bar.setMovable(False)
        bar.setIconSize(QSize(18, 18))
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(bar)
        self.toolbar = bar

        bar.addAction(self.act_open)

        self.recent_menu = QMenu("Open recent", self)
        self.recent_menu.aboutToShow.connect(self._populate_recent)
        recent_button = QToolButton(self)
        recent_button.setText("Recent")
        recent_button.setToolTip("Reopen a recent document")
        recent_button.setMenu(self.recent_menu)
        recent_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        bar.addWidget(recent_button)

        bar.addSeparator()
        bar.addAction(self.act_zoom_out)

        self.zoom_box = QComboBox(self)
        self.zoom_box.setEditable(True)
        self.zoom_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.zoom_box.addItems(ZOOM_PRESETS)
        self.zoom_box.setFixedWidth(108)
        self.zoom_box.setToolTip("Zoom level")
        self.zoom_box.activated.connect(self._on_zoom_box)
        self.zoom_box.lineEdit().returnPressed.connect(
            lambda: self._on_zoom_text(self.zoom_box.currentText())
        )
        bar.addWidget(self.zoom_box)

        bar.addAction(self.act_zoom_in)
        bar.addAction(self.act_fit_width)
        bar.addAction(self.act_fit_page)
        bar.addSeparator()
        bar.addAction(self.act_prev)

        self.page_spin = QSpinBox(self)
        self.page_spin.setMinimum(1)
        self.page_spin.setMaximum(1)
        self.page_spin.setFixedWidth(64)
        self.page_spin.setToolTip("Go to page")
        self.page_spin.valueChanged.connect(self._on_page_spin)
        bar.addWidget(self.page_spin)

        self.page_total = QLabel(" / 0", self)
        self.page_total.setObjectName("pageTotal")
        bar.addWidget(self.page_total)
        bar.addAction(self.act_next)

    def _build_statusbar(self) -> None:
        self.status_file = QLabel("No document", self)
        self.status_file.setObjectName("statusFile")
        self.statusBar().addWidget(self.status_file, 1)
        self.status_right = QLabel("", self)
        self.status_right.setObjectName("statusRight")
        self.statusBar().addPermanentWidget(self.status_right)

    # -- document lifecycle -------------------------------------------------

    @Slot()
    def open_dialog(self) -> None:
        start = self.store.get_setting("last_dir") or str(Path.home())
        path, _filter = QFileDialog.getOpenFileName(
            self, "Open PDF", start, "PDF documents (*.pdf);;All files (*)"
        )
        if path:
            self.open_path(path)

    def open_path(self, path: str | Path) -> bool:
        path = Path(path).expanduser()
        if not path.is_file():
            QMessageBox.warning(self, APP_NAME, f"No such file:\n{path}")
            return False
        self.persist_state()
        try:
            doc = PdfDocument(path)
        except PdfError as exc:
            QMessageBox.critical(self, APP_NAME, f"Could not open {path.name}:\n{exc}")
            return False

        if self.doc is not None:
            self.doc.close()
        self.doc = doc
        self.renderer.set_document(doc)
        self.view.set_document(doc, self.renderer)

        self.store.set_setting("last_dir", str(path.parent))
        self.store.add_recent(path)

        self._suppress_sync = True
        self.page_spin.setMaximum(max(1, doc.page_count))
        self.page_total.setText(f" / {doc.page_count}")
        self._suppress_sync = False

        self.restore_state()
        self._update_title()
        self._update_enabled()
        self.status_file.setText(str(path))
        return True

    def restore_state(self) -> None:
        """Put the reader back where they left off in this document."""
        if self.doc is None:
            return
        state = self.store.get_state(self.doc.content_hash, self.doc.path)
        if state is None:
            self.view.fit_width()
            self.view.goto_page(0)
            self._sync_page_widgets(0)
            return
        if state.fit_mode == "width":
            self.view.fit_width()
        elif state.fit_mode == "page":
            self.view.fit_page()
        else:
            self.view.set_zoom(state.zoom)
        page = max(0, min(state.page, self.doc.page_count - 1))
        self.view.goto_page(page)
        self._sync_page_widgets(page)
        self.status_right.setText(f"Resumed page {page + 1}")

    def persist_state(self) -> None:
        if self.doc is None or self.doc.path is None:
            return
        state = ViewState(
            page=self.view.current_page, zoom=self.view.zoom, fit_mode=self.view.fit_mode
        )
        try:
            self.store.save_state(self.doc.content_hash, self.doc.path, state)
        except Exception as exc:  # pragma: no cover - db should not break reading
            log.warning("could not persist view state: %s", exc)

    @Slot()
    def _populate_recent(self) -> None:
        self.recent_menu.clear()
        paths = [p for p in self.store.recent_files() if Path(p).is_file()]
        if not paths:
            self.recent_menu.addAction("No recent documents").setEnabled(False)
            return
        for path in paths:
            action = self.recent_menu.addAction(Path(path).name)
            action.setToolTip(path)
            action.triggered.connect(lambda _checked=False, target=path: self.open_path(target))

    # -- ui sync ------------------------------------------------------------

    def _update_title(self) -> None:
        if self.doc is None:
            self.setWindowTitle(APP_NAME)
            return
        self.setWindowTitle(f"{self.doc.display_name} - {APP_NAME}")

    def _update_enabled(self) -> None:
        has_doc = self.doc is not None
        for action in (
            self.act_zoom_in,
            self.act_zoom_out,
            self.act_fit_width,
            self.act_fit_page,
            self.act_prev,
            self.act_next,
        ):
            action.setEnabled(has_doc)
        self.zoom_box.setEnabled(has_doc)
        self.page_spin.setEnabled(has_doc)

    def _sync_page_widgets(self, pno: int) -> None:
        self._suppress_sync = True
        self.page_spin.setValue(pno + 1)
        self._suppress_sync = False

    @Slot(int)
    def _on_page_changed(self, pno: int) -> None:
        self._sync_page_widgets(pno)

    @Slot(float)
    def _on_zoom_changed(self, zoom: float) -> None:
        self._suppress_sync = True
        mode = self.view.fit_mode
        if mode == "width":
            self.zoom_box.setCurrentText("Fit width")
        elif mode == "page":
            self.zoom_box.setCurrentText("Fit page")
        else:
            self.zoom_box.setCurrentText(f"{round(zoom * 100)}%")
        self._suppress_sync = False

    @Slot(int)
    def _on_page_spin(self, value: int) -> None:
        if self._suppress_sync:
            return
        self.view.goto_page(value - 1)

    @Slot(int)
    def _on_zoom_box(self, index: int) -> None:
        self._on_zoom_text(self.zoom_box.itemText(index))

    def _on_zoom_text(self, text: str) -> None:
        if self._suppress_sync or self.doc is None:
            return
        label = text.strip().lower()
        if label.startswith("fit w"):
            self.view.fit_width()
            return
        if label.startswith("fit p"):
            self.view.fit_page()
            return
        try:
            value = float(label.rstrip("%").strip()) / 100.0
        except ValueError:
            self._on_zoom_changed(self.view.zoom)
            return
        self.view.set_zoom(max(MIN_ZOOM, min(MAX_ZOOM, value)))

    def _show_about(self) -> None:
        QMessageBox.about(
            self,
            f"About {APP_NAME}",
            f"<h3>{APP_NAME} {APP_VERSION}</h3>"
            "<p>A fast, lightweight PDF viewer and annotation editor.</p>"
            "<p>Rendering and annotation by PyMuPDF; interface by Qt / PySide6.</p>",
        )

    # -- drag & drop --------------------------------------------------------

    def dragEnterEvent(self, event) -> None:
        urls = event.mimeData().urls() if event.mimeData().hasUrls() else []
        if any(url.toLocalFile().lower().endswith(".pdf") for url in urls):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        for url in event.mimeData().urls():
            local = url.toLocalFile()
            if local.lower().endswith(".pdf"):
                self.open_path(local)
                event.acceptProposedAction()
                return

    # -- shutdown -----------------------------------------------------------

    def closeEvent(self, event) -> None:
        self.persist_state()
        self.renderer.shutdown()
        if self.doc is not None:
            self.doc.close()
        super().closeEvent(event)
