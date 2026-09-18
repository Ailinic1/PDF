"""The Emberleaf main window: toolbar, page canvas and status bar."""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Slot
from PySide6.QtGui import QAction, QActionGroup, QColor, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSizePolicy,
    QSpinBox,
    QToolBar,
    QToolButton,
    QWidget,
)

from . import APP_NAME, APP_VERSION
from .commands import (
    AddFreeText,
    AddHighlight,
    AnnotRef,
    DeleteFreeText,
    UndoStack,
    UpdateFreeText,
)
from .chapters import ChaptersPanel
from .config import icon_path
from .db import StateStore, ViewState
from .document import FREETEXT_FONTS, PdfDocument, PdfError, pymupdf
from .outline import ChapterFinder
from .pdffont import register_base14
from .render import PageRenderer
from .theme import (
    DEFAULT_HIGHLIGHT_COLOR,
    DEFAULT_TEXT_COLOR,
    HIGHLIGHT_COLORS,
    TEXT_COLORS,
    apply_theme,
    to_pdf_rgb,
)
from .viewer import MAX_ZOOM, MIN_ZOOM, PdfView, Tool
from .widgets import ColorSwatchButton

log = logging.getLogger(__name__)

ZOOM_PRESETS = ["Fit width", "Fit page", "50%", "75%", "100%", "125%", "150%", "200%", "400%"]
#: How often the current page/zoom is flushed to SQLite while reading.
STATE_FLUSH_MS = 4000


class MainWindow(QMainWindow):
    def __init__(self, store: StateStore, parent: QWidget | None = None):
        super().__init__(parent)
        # Before any widget has laid text out: see register_base14().
        register_base14()
        self.store = store
        self.doc: PdfDocument | None = None
        self.renderer = PageRenderer(self)
        self.view = PdfView(self)
        self.undo_stack = UndoStack(self)
        self.chapters = ChaptersPanel(self)
        self.chapter_finder = ChapterFinder(self)
        self._suppress_sync = False
        self._theme = "dark"

        self.setWindowTitle(APP_NAME)
        self.setCentralWidget(self.view)
        self.resize(1100, 820)
        self._restore_geometry()
        self.setAcceptDrops(True)
        path = icon_path()
        if path is not None:
            self.setWindowIcon(QIcon(str(path)))

        self._build_actions()
        self._build_toolbar()
        self._build_statusbar()
        self._build_chapters()
        self.apply_theme(self.store.get_setting("theme", "dark") or "dark")

        self.chapters.navigate.connect(self._on_chapter_activated)
        self.chapters.visibilityChanged.connect(self._on_chapters_visibility)
        self.chapter_finder.ready.connect(self._on_chapters_ready)
        self.view.pageChanged.connect(self._on_page_changed)
        self.view.zoomChanged.connect(self._on_zoom_changed)
        self.view.textCommitted.connect(self._on_text_committed)
        self.view.highlightRequested.connect(self._on_highlight_requested)
        self.view.toolCleared.connect(self.clear_tool)
        self.view.selectionChanged.connect(self._on_selection_changed)
        self.view.annotGeometryChanged.connect(self._on_annot_geometry_changed)
        self.view.annotTextChanged.connect(self._on_annot_text_changed)
        self.view.editingChanged.connect(self._on_editing_changed)
        self.view.annotDeleteRequested.connect(self._on_annot_delete_requested)
        self.undo_stack.pageDirty.connect(self._on_page_dirty)
        self.undo_stack.changed.connect(self._update_undo_actions)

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

        self.act_save = QAction("Save", self)
        self.act_save.setShortcut(QKeySequence.StandardKey.Save)
        self.act_save.setToolTip("Save annotations into the PDF (Ctrl+S)")
        self.act_save.triggered.connect(self.save)

        self.act_save_as = QAction("Save as...", self)
        self.act_save_as.setShortcut(QKeySequence.StandardKey.SaveAs)
        self.act_save_as.triggered.connect(self.save_as)

        self.act_undo = QAction("Undo", self)
        self.act_undo.setShortcut(QKeySequence.StandardKey.Undo)
        self.act_undo.triggered.connect(self.undo_stack.undo)

        self.act_redo = QAction("Redo", self)
        self.act_redo.setShortcuts(
            [QKeySequence.StandardKey.Redo, QKeySequence("Ctrl+Shift+Z")]
        )
        self.act_redo.triggered.connect(self.undo_stack.redo)

        self.act_chapters = QAction("Chapters", self)
        self.act_chapters.setCheckable(True)
        self.act_chapters.setShortcut(QKeySequence("F9"))
        self.act_chapters.setToolTip("Show or hide the chapters panel (F9)")
        self.act_chapters.toggled.connect(self._on_chapters_toggled)

        self.act_select = QAction("Select", self)
        self.act_select.setCheckable(True)
        self.act_select.setChecked(True)
        self.act_select.setShortcut(QKeySequence("S"))
        self.act_select.setToolTip(
            "Select tool: click a text box to move, resize or edit it (S)"
        )
        self.act_select.toggled.connect(self._on_tool_toggled)

        self.act_delete = QAction("Delete box", self)
        self.act_delete.setToolTip("Delete the selected text box (Del)")
        self.act_delete.triggered.connect(self.view.delete_selected)
        self.act_delete.setEnabled(False)

        self.act_edit_box = QAction("Edit box", self)
        self.act_edit_box.setToolTip("Edit the selected text box (Enter or double-click)")
        self.act_edit_box.triggered.connect(self.view.edit_selected)
        self.act_edit_box.setEnabled(False)

        self.act_text = QAction("Text", self)
        self.act_text.setCheckable(True)
        self.act_text.setShortcut(QKeySequence("T"))
        self.act_text.setToolTip("Text tool: click a page to place a text box (T)")
        self.act_text.toggled.connect(self._on_tool_toggled)

        self.act_highlight = QAction("Highlight", self)
        self.act_highlight.setCheckable(True)
        self.act_highlight.setShortcut(QKeySequence("H"))
        self.act_highlight.setToolTip("Highlight tool: drag across text to highlight it (H)")
        self.act_highlight.toggled.connect(self._on_tool_toggled)

        self.tool_group = QActionGroup(self)
        self.tool_group.setExclusionPolicy(
            QActionGroup.ExclusionPolicy.ExclusiveOptional
        )
        self.tool_group.addAction(self.act_select)
        self.tool_group.addAction(self.act_text)
        self.tool_group.addAction(self.act_highlight)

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
        self.addAction(self.act_fit_page)

        self.act_prev = QAction("Prev", self)
        self.act_prev.setToolTip("Previous page (Ctrl+Left)")
        self.act_prev.setShortcut(QKeySequence("Ctrl+Left"))
        self.act_prev.triggered.connect(self.view.prev_page)

        self.act_next = QAction("Next", self)
        self.act_next.setToolTip("Next page (Ctrl+Right)")
        self.act_next.setShortcut(QKeySequence("Ctrl+Right"))
        self.act_next.triggered.connect(self.view.next_page)

        self.act_quit = QAction("Quit", self)
        self.act_quit.setShortcut(QKeySequence.StandardKey.Quit)
        self.act_quit.triggered.connect(self.close)
        self.addAction(self.act_quit)

        self.act_theme = QAction("Light theme", self)
        self.act_theme.setCheckable(True)
        self.act_theme.setShortcut(QKeySequence("Ctrl+Shift+L"))
        self.act_theme.setToolTip("Switch between the warm dark and light themes")
        self.act_theme.toggled.connect(self._on_theme_toggled)

        self.act_about = QAction("About Emberleaf", self)
        self.act_about.triggered.connect(self._show_about)
        for action in (self.act_save_as, self.act_about):
            self.addAction(action)

    def _build_toolbar(self) -> None:
        bar = QToolBar("Main", self)
        bar.setObjectName("mainToolBar")
        bar.setMovable(False)
        bar.setIconSize(QSize(18, 18))
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(bar)
        self.toolbar = bar

        bar.addAction(self.act_chapters)
        bar.addSeparator()
        bar.addAction(self.act_open)

        self.recent_menu = QMenu("Open recent", self)
        self.recent_menu.aboutToShow.connect(self._populate_recent)
        recent_button = QToolButton(self)
        recent_button.setText("Recent")
        recent_button.setToolTip("Reopen a recent document")
        recent_button.setMenu(self.recent_menu)
        recent_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        bar.addWidget(recent_button)

        bar.addAction(self.act_save)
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
        bar.addSeparator()
        bar.addAction(self.act_undo)
        bar.addAction(self.act_redo)

        self._build_annotate_toolbar()

    def _build_annotate_toolbar(self) -> None:
        bar = QToolBar("Annotate", self)
        bar.setObjectName("annotateToolBar")
        bar.setMovable(False)
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBarBreak()
        self.addToolBar(bar)
        self.annotate_toolbar = bar

        bar.addAction(self.act_select)
        bar.addSeparator()
        bar.addAction(self.act_text)

        self.font_box = QComboBox(self)
        self.font_box.addItems(list(FREETEXT_FONTS))
        self.font_box.setToolTip("Text font")
        self.font_box.currentTextChanged.connect(self._push_text_style)
        bar.addWidget(self.font_box)

        self.size_spin = QDoubleSpinBox(self)
        self.size_spin.setRange(6.0, 96.0)
        self.size_spin.setDecimals(0)
        self.size_spin.setSingleStep(1.0)
        self.size_spin.setSuffix(" pt")
        self.size_spin.setFixedWidth(76)
        self.size_spin.setToolTip("Text size")
        self.size_spin.valueChanged.connect(self._push_text_style)
        bar.addWidget(self.size_spin)

        self.text_color_button = ColorSwatchButton(
            self.store.get_setting("text_color", DEFAULT_TEXT_COLOR) or DEFAULT_TEXT_COLOR,
            TEXT_COLORS,
            "Text colour",
            self,
        )
        self.text_color_button.colorChanged.connect(self._push_text_style)
        bar.addWidget(self.text_color_button)

        bar.addSeparator()
        bar.addAction(self.act_highlight)

        self.highlight_color_button = ColorSwatchButton(
            self.store.get_setting("highlight_color", DEFAULT_HIGHLIGHT_COLOR)
            or DEFAULT_HIGHLIGHT_COLOR,
            HIGHLIGHT_COLORS,
            "Highlight colour",
            self,
        )
        self.highlight_color_button.colorChanged.connect(self._push_highlight_style)
        bar.addWidget(self.highlight_color_button)

        bar.addSeparator()
        bar.addAction(self.act_edit_box)
        bar.addAction(self.act_delete)

        # Push the theme toggle to the right-hand end of the second toolbar row.
        spacer = QWidget(self)
        spacer.setObjectName("toolbarSpacer")
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bar.addWidget(spacer)
        bar.addAction(self.act_theme)

        self.font_box.setCurrentText(self.store.get_setting("text_font", "Helvetica"))
        self.size_spin.setValue(float(self.store.get_setting("text_size", "14") or 14))
        self._push_text_style()
        self._push_highlight_style()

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
        if not self.maybe_save():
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
        self.undo_stack.clear()
        self.renderer.set_document(doc)
        self.view.set_document(doc, self.renderer)
        self.chapters.set_loading()
        self.chapter_finder.start(doc)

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

    # -- chapters panel -----------------------------------------------------

    def _build_chapters(self) -> None:
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.chapters)
        self.chapters.setMinimumWidth(200)
        self.resizeDocks([self.chapters], [270], Qt.Orientation.Horizontal)
        visible = (self.store.get_setting("chapters_visible", "1") or "1") == "1"
        self.chapters.setVisible(visible)
        self._suppress_sync = True
        self.act_chapters.setChecked(visible)
        self._suppress_sync = False

    @Slot(bool)
    def _on_chapters_toggled(self, checked: bool) -> None:
        if self._suppress_sync:
            return
        self.chapters.setVisible(checked)
        self.store.set_setting("chapters_visible", "1" if checked else "0")

    @Slot(bool)
    def _on_chapters_visibility(self, visible: bool) -> None:
        """Keep the toolbar toggle in step when the dock is closed by its own button."""
        if self._suppress_sync:
            return
        self._suppress_sync = True
        self.act_chapters.setChecked(visible)
        self._suppress_sync = False
        self.store.set_setting("chapters_visible", "1" if visible else "0")

    @Slot(list, str)
    def _on_chapters_ready(self, chapters: list, source: str) -> None:
        self.chapters.set_chapters(chapters, source)
        self.chapters.set_current_page(self.view.current_page)

    @Slot(int, float)
    def _on_chapter_activated(self, pno: int, y: float) -> None:
        self.view.goto_position(pno, None if y < 0 else y)
        self._sync_page_widgets(self.view.current_page)

    # -- window geometry ----------------------------------------------------

    def _restore_geometry(self) -> None:
        saved = self.store.get_setting("geometry")
        if not saved:
            return
        try:
            self.restoreGeometry(bytes.fromhex(saved))
        except ValueError:
            log.debug("ignoring malformed saved geometry")

    def _save_geometry(self) -> None:
        self.store.set_setting("geometry", bytes(self.saveGeometry()).hex())

    # -- theming ------------------------------------------------------------

    def apply_theme(self, name: str) -> None:
        """Apply a theme to the application, the canvas and the open text box."""
        colors = apply_theme(QApplication.instance(), name)
        self.view.apply_colors(colors)
        self.renderer.invalidate()
        self.view.viewport().update()
        self.store.set_setting("theme", name)
        self._theme = name
        self._suppress_sync = True
        self.act_theme.setChecked(name == "light")
        self.act_theme.setText("Dark theme" if name == "light" else "Light theme")
        self._suppress_sync = False

    @Slot(bool)
    def _on_theme_toggled(self, checked: bool) -> None:
        if self._suppress_sync:
            return
        self.apply_theme("light" if checked else "dark")

    # -- tools --------------------------------------------------------------

    @Slot()
    def _push_text_style(self) -> None:
        """Send the toolbar's font settings to the view (and any open text box)."""
        if self._suppress_sync:
            return
        family = self.font_box.currentText() or "Helvetica"
        size = self.size_spin.value()
        color = self.text_color_button.color()
        self.view.set_text_style(size, color, family)
        self.store.set_setting("text_font", family)
        self.store.set_setting("text_size", str(int(size)))
        self.store.set_setting("text_color", color)
        self._restyle_selection(size, color, family)

    def _restyle_selection(self, size: float, color: str, family: str) -> None:
        """Apply a toolbar style change to the selected box, if there is one."""
        annot = self.view.selected_annot
        if self.doc is None or annot is None:
            return
        fontname = FREETEXT_FONTS.get(family, "helv")
        rgb = to_pdf_rgb(color)
        if (
            abs(annot.fontsize - size) < 0.01
            and annot.fontname == fontname
            and max(abs(a - b) for a, b in zip(annot.color, rgb)) < 0.004
        ):
            return
        fitted = self.doc.fit_text_rect(
            annot.rect, annot.text, size, fontname, grow_only=False
        )
        self.undo_stack.push(
            UpdateFreeText(
                doc=self.doc,
                ref=self.undo_stack.refs.ref_for(annot.pno, annot.xref),
                before={
                    "fontsize": annot.fontsize,
                    "fontname": annot.fontname,
                    "color": annot.color,
                    "rect": annot.rect,
                },
                after={
                    "fontsize": float(size),
                    "fontname": fontname,
                    "color": rgb,
                    "rect": fitted,
                },
                label="Restyle text box",
            )
        )
        self.view.select_xref(annot.pno, annot.xref)

    @Slot()
    def _push_highlight_style(self) -> None:
        color = self.highlight_color_button.color()
        self.view.set_highlight_color(color)
        self.store.set_setting("highlight_color", color)

    @Slot()
    def clear_tool(self) -> None:
        """Fall back to the select tool (Escape, or after placing a text box)."""
        self.act_select.setChecked(True)

    @Slot(bool)
    def _on_tool_toggled(self, _checked: bool) -> None:
        checked = self.tool_group.checkedAction()
        if checked is self.act_text:
            self.view.set_tool(Tool.TEXT)
            self.status_right.setText("Text tool: click a page to place a text box")
        elif checked is self.act_highlight:
            self.view.set_tool(Tool.HIGHLIGHT)
            self.status_right.setText("Highlight tool: drag across text to highlight")
        else:
            self.view.set_tool(Tool.SELECT)
            self.status_right.setText("")

    @Slot(int, QRectF, str, float, str, str)
    def _on_text_committed(
        self, pno: int, rect: QRectF, text: str, fontsize: float, color: str, fontname: str
    ) -> None:
        if self.doc is None:
            return
        box = pymupdf.Rect(rect.left(), rect.top(), rect.right(), rect.bottom())
        # MuPDF lets overflowing FreeText spill out of its rectangle rather than
        # clipping, so the box is always grown to hold the wrapped text.
        box = self.doc.fit_text_rect(box, text, float(fontsize), fontname)
        ref = AnnotRef(pno)
        self.undo_stack.push(
            AddFreeText(
                doc=self.doc,
                ref=ref,
                rect=box,
                text=text,
                fontsize=float(fontsize),
                color=to_pdf_rgb(color),
                fontname=fontname,
            )
        )
        # Drop back to the select tool with the new box selected, so it can be
        # positioned straight away.
        self.clear_tool()
        if ref.xref is not None:
            self.view.select_xref(pno, ref.xref)
        self.status_right.setText(f"Text added on page {pno + 1}")

    @Slot(int, list)
    def _on_highlight_requested(self, pno: int, rects: list) -> None:
        if self.doc is None or not rects:
            return
        boxes = [
            pymupdf.Rect(r.left(), r.top(), r.right(), r.bottom())
            for r in rects
            if r.width() > 0.5 and r.height() > 0.5
        ]
        if not boxes:
            return
        self.undo_stack.push(
            AddHighlight(
                doc=self.doc,
                ref=AnnotRef(pno),
                rects=boxes,
                color=to_pdf_rgb(self.highlight_color_button.color()),
            )
        )
        lines = "line" if len(boxes) == 1 else "lines"
        self.status_right.setText(f"Highlighted {len(boxes)} {lines} on page {pno + 1}")

    @Slot(int, int)
    def _on_selection_changed(self, pno: int, xref: int) -> None:
        """Mirror the selected box's styling into the annotation toolbar."""
        selected = pno >= 0 and xref >= 0
        self.act_delete.setEnabled(selected)
        self.act_edit_box.setEnabled(selected)
        annot = self.view.selected_annot if selected else None
        if annot is None:
            self.status_right.setText("")
            return
        self._suppress_sync = True
        self.font_box.setCurrentText(annot.font_label)
        self.size_spin.setValue(annot.fontsize)
        self.text_color_button.set_color(QColor.fromRgbF(*annot.color).name())
        self._suppress_sync = False
        self.status_right.setText(
            "Text box selected - drag to move, handles to resize, double-click to edit"
        )

    @Slot(bool)
    def _on_editing_changed(self, editing: bool) -> None:
        """The editor has no chrome of its own, so the hint lives in the status bar."""
        if editing:
            self.status_right.setText(
                "Editing in place - click away or Ctrl+Enter to keep, Esc to discard"
            )
        elif self.status_right.text().startswith("Editing in place"):
            self.status_right.setText("")

    @Slot(int, int, QRectF, QRectF)
    def _on_annot_geometry_changed(
        self, pno: int, xref: int, old: QRectF, new: QRectF
    ) -> None:
        if self.doc is None:
            return
        annot = self.doc.find_text_annot(pno, xref)
        if annot is None:
            return
        target = pymupdf.Rect(new.left(), new.top(), new.right(), new.bottom())
        # If the drag changed the height the user has stated one, so it is honoured as a
        # minimum. A width-only drag leaves the height to the re-wrapped content.
        height_set = abs(new.height() - old.height()) > 0.01
        target = self.doc.fit_text_rect(
            target, annot.text, annot.fontsize, annot.fontname, grow_only=height_set
        )
        moved = abs(new.width() - old.width()) < 0.01 and not height_set
        self.undo_stack.push(
            UpdateFreeText(
                doc=self.doc,
                ref=self.undo_stack.refs.ref_for(pno, xref),
                before={"rect": pymupdf.Rect(old.left(), old.top(), old.right(), old.bottom())},
                after={"rect": target},
                label="Move text box" if moved else "Resize text box",
            )
        )

    @Slot(int, int, str)
    def _on_annot_text_changed(self, pno: int, xref: int, text: str) -> None:
        if self.doc is None:
            return
        annot = self.doc.find_text_annot(pno, xref)
        if annot is None or text == annot.text:
            return
        # Editing the content re-fits the box to it, in both directions.
        fitted = self.doc.fit_text_rect(
            annot.rect, text, annot.fontsize, annot.fontname, grow_only=False
        )
        self.undo_stack.push(
            UpdateFreeText(
                doc=self.doc,
                ref=self.undo_stack.refs.ref_for(pno, xref),
                before={"text": annot.text, "rect": annot.rect},
                after={"text": text, "rect": fitted},
            )
        )
        self.view.select_xref(pno, xref)
        self.status_right.setText("Text box updated")

    @Slot(int, int)
    def _on_annot_delete_requested(self, pno: int, xref: int) -> None:
        if self.doc is None:
            return
        snapshot = self.doc.find_text_annot(pno, xref)
        if snapshot is None:
            return
        self.view.clear_selection()
        self.undo_stack.push(
            DeleteFreeText(
                doc=self.doc,
                ref=self.undo_stack.refs.ref_for(pno, xref),
                snapshot=snapshot,
            )
        )
        self.status_right.setText("Text box deleted")

    @Slot(int)
    def _on_page_dirty(self, pno: int) -> None:
        self.view.invalidate_page(pno)
        self.view.refresh_selection()
        self._update_title()
        self._update_enabled()

    @Slot()
    def _update_undo_actions(self) -> None:
        self.act_undo.setEnabled(self.undo_stack.can_undo)
        self.act_redo.setEnabled(self.undo_stack.can_redo)
        self.act_undo.setText(self.undo_stack.undo_label)
        self.act_redo.setText(self.undo_stack.redo_label)

    # -- saving -------------------------------------------------------------

    @Slot()
    def save(self) -> bool:
        if self.doc is None:
            return False
        if self.doc.path is None:
            return self.save_as()
        return self._write(self.doc.path)

    @Slot()
    def save_as(self) -> bool:
        if self.doc is None:
            return False
        suggested = str(self.doc.path or Path.home() / "untitled.pdf")
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save PDF as", suggested, "PDF documents (*.pdf)"
        )
        if not path:
            return False
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        return self._write(path)

    def _write(self, path: str | Path) -> bool:
        assert self.doc is not None
        try:
            xrefs_kept = self.doc.save(path)
        except PdfError as exc:
            QMessageBox.critical(self, APP_NAME, f"Could not save:\n{exc}")
            return False
        if not xrefs_kept:
            # A full rewrite may renumber objects, so xref-keyed history is no longer
            # safe to replay.
            self.undo_stack.clear()
        self.renderer.invalidate()
        self.view.viewport().update()
        self.persist_state()
        self._update_title()
        self._update_enabled()
        mode = "incremental" if xrefs_kept else "rewritten"
        self.status_right.setText(f"Saved ({mode})")
        self.status_file.setText(str(self.doc.path))
        return True

    def maybe_save(self) -> bool:
        """Ask about unsaved annotations. Returns False to abort the pending action."""
        if self.doc is None or not self.doc.dirty:
            return True
        answer = QMessageBox.question(
            self,
            APP_NAME,
            f"{self.doc.display_name} has unsaved annotations.",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Save:
            return self.save()
        return answer == QMessageBox.StandardButton.Discard

    # -- ui sync ------------------------------------------------------------

    def _update_title(self) -> None:
        if self.doc is None:
            self.setWindowTitle(APP_NAME)
            return
        marker = "* " if self.doc.dirty else ""
        self.setWindowTitle(f"{marker}{self.doc.display_name} - {APP_NAME}")

    def _update_enabled(self) -> None:
        has_doc = self.doc is not None
        self.act_save.setEnabled(has_doc and self.doc.dirty)
        self.act_save_as.setEnabled(has_doc)
        self.act_text.setEnabled(has_doc)
        self.act_highlight.setEnabled(has_doc)
        self.highlight_color_button.setEnabled(has_doc)
        self.font_box.setEnabled(has_doc)
        self.size_spin.setEnabled(has_doc)
        self.text_color_button.setEnabled(has_doc)
        self._update_undo_actions()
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
        self.chapters.set_current_page(pno)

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
        if not self.maybe_save():
            event.ignore()
            return
        self.persist_state()
        self._save_geometry()
        self.chapter_finder.shutdown()
        self.renderer.shutdown()
        if self.doc is not None:
            self.doc.close()
        super().closeEvent(event)
