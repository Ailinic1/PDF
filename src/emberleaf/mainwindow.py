"""The Emberleaf main window: toolbar, page canvas and status bar."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from PySide6.QtCore import QPoint, QRectF, QSize, Qt, QTimer, QUrl, Slot
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QDesktopServices,
    QGuiApplication,
    QIcon,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, APP_VERSION, x11
from .commands import (
    AddFreeText,
    AddHighlight,
    AddRedaction,
    AddSquiggly,
    AddStrikethrough,
    AddStrikeout,
    AddUnderline,
    AnnotRef,
    DeleteFreeText,
    DeleteMarkup,
    DeleteRedaction,
    ReplacePageText,
    RotatePage,
    UndoStack,
    UpdateFormField,
    UpdateXfaField,
    UpdateFreeText,
    UpdateMarkup,
    UpdateRedaction,
)
from .annotations import AnnotationsPanel
from .chapters import ChaptersPanel
from .thumbnails import InsertBlankPageDialog, InsertPdfPagesDialog, ThumbnailsPanel
from .config import icon_path
from .db import StateStore, ViewState
from .document import (
    DocumentMetadata,
    FREETEXT_FONTS,
    MarkupAnnot,
    PasswordRequired,
    PdfDocument,
    PdfError,
    PdfLink,
    PdfPasswordRequired,
    RedactAnnot,
    TextAnnot,
    pymupdf,
)
from .findbar import FindBar
from .icons import tool_icon
from .navhistory import NavLocation, NavigationHistory
from .pdffont import register_base14
from .printing import PDF_PRINTER, PrintDialog, PrintSettings
from .printing import SETTINGS_KEY as PRINT_SETTINGS_KEY
from .properties import DocumentPropertiesDialog
from .ribbon import AppBar, RibbonBar, ToolbarProxy, ToolInfo
from .search import DocumentSearch, Match
from .suite import EditingSuite
from .groups import TabGroup
from .tabs import DocumentTab, DocumentTabs, Workspace
from .updater import (
    STARTUP_CHECK_DELAY_MS,
    RestartRequest,
    UpdateBuildResult,
    UpdateCheckResult,
    UpdateCheckWorker,
    UpdateDialog,
    UpdateInfo,
    detect_running_commit,
    discover_repo_path,
)
from .textedit import EditFont
from .theme import (
    DEFAULT_HIGHLIGHT_COLOR,
    DEFAULT_REDACT_COLOR,
    DEFAULT_SQUIGGLY_COLOR,
    DEFAULT_STRIKETHROUGH_COLOR,
    DEFAULT_TEXT_COLOR,
    DEFAULT_UNDERLINE_COLOR,
    HIGHLIGHT_COLORS,
    REDACT_COLORS,
    SQUIGGLY_COLORS,
    STRIKETHROUGH_COLORS,
    TEXT_COLORS,
    UNDERLINE_COLORS,
    apply_theme,
    palette,
    to_pdf_rgb,
)
from .viewer import (
    MAX_ZOOM,
    MIN_ZOOM,
    CanvasContext,
    PageLayout,
    PdfView,
    Tool,
    parse_page_layout,
)
from .widgets import ColorSwatchButton, PasswordDialog, swatch_icon

log = logging.getLogger(__name__)

ZOOM_PRESETS = ["Fit width", "Fit page", "50%", "75%", "100%", "125%", "150%", "200%", "400%"]
#: How often the current page/zoom is flushed to SQLite while reading.
STATE_FLUSH_MS = 4000
#: Debounce delay before automatically saving annotations after the last edit.
AUTOSAVE_DELAY_MS = 1500
#: Upper bound on deferring autosave during continuous uninterrupted edits.
AUTOSAVE_MAX_WAIT_MS = 6000


class MainWindow(QMainWindow):
    def __init__(
        self,
        store: StateStore,
        parent: QWidget | None = None,
        *,
        verbose: bool = False,
    ):
        super().__init__(parent)
        # Before any widget has laid text out: see register_base14().
        register_base14()
        self.store = store
        self._verbose = verbose
        self.restart_request: RestartRequest | None = None
        self._restart_confirmed = False
        self._update_check_worker: UpdateCheckWorker | None = None
        self._update_dialog: UpdateDialog | None = None
        self._startup_update_timer: QTimer | None = None
        self._running_repo: Path | None = discover_repo_path(store=self.store)
        self._running_commit: str | None = detect_running_commit(self._running_repo)
        self.tabs = DocumentTabs(self)
        self.workspace = Workspace(self.tabs, self)
        self.chapters = ChaptersPanel(self)
        self.annotations = AnnotationsPanel(self)
        self.thumbnails = ThumbnailsPanel(self)
        self.find_bar = FindBar(self)
        self.search = DocumentSearch(self)
        #: The tab the last search ran against, and the hit the find bar is on.
        self._find_tab: DocumentTab | None = None
        self._find_current: Match | None = None
        #: Page the search started from, while it still has to land on a first hit.
        self._find_origin: int | None = None
        self._suppress_sync = False
        self._closing = False
        self._theme = "dark"
        self._autosave_enabled = (self.store.get_setting("autosave", "1") or "1") == "1"
        self.autosave_delay_ms = AUTOSAVE_DELAY_MS
        self.autosave_max_wait_ms = AUTOSAVE_MAX_WAIT_MS
        self._page_layout = parse_page_layout(
            self.store.get_setting("page_layout", PageLayout.CONTINUOUS.value)
        )
        self._cover_page = self.store.get_setting("cover_page", "0") == "1"
        self._link_hover_preview: str | None = None
        self._status_before_link = ""

        self.setWindowTitle(APP_NAME)
        central = QWidget(self)
        central.setObjectName("central")
        column = QVBoxLayout(central)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(self.find_bar)
        column.addWidget(self.workspace, 1)
        self.setCentralWidget(central)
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
        self._build_annotations()
        self._build_thumbnails()
        #: Menus, drawing tools, the pages dock and every whole-document command.
        self.suite = EditingSuite(self)
        self.apply_theme(self.store.get_setting("theme", "dark") or "dark")

        self.chapters.navigate.connect(self._on_chapter_activated)
        self.chapters.visibilityChanged.connect(self._on_chapters_visibility)
        self.annotations.annotationActivated.connect(self._on_annotation_activated)
        self.annotations.pageActivated.connect(self._on_annotation_page_activated)
        self.annotations.deleteRequested.connect(self._on_annot_delete_requested)
        self.annotations.editRequested.connect(self._on_annotation_edit_requested)
        self.annotations.visibilityChanged.connect(self._on_annotations_visibility)
        self.thumbnails.pageActivated.connect(self._on_thumbnail_activated)
        self.thumbnails.pagesMoved.connect(self._on_thumbnails_moved)
        self.thumbnails.insertBlankRequested.connect(self._on_insert_blank_dialog)
        self.thumbnails.insertBlankAtRequested.connect(self._on_insert_blank_at)
        self.thumbnails.insertPdfRequested.connect(self._on_insert_pdf_dialog)
        self.thumbnails.deleteRequested.connect(self._on_thumbnails_delete)
        self.thumbnails.extractRequested.connect(self._on_thumbnails_extract)
        self.thumbnails.rotateRequested.connect(self._on_thumbnails_rotate)
        self.thumbnails.externalPdfDropped.connect(self._on_thumbnails_external_drop)
        self.thumbnails.visibilityChanged.connect(self._on_thumbnails_visibility)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.tabs.closeRequested.connect(self.close_tab)
        self.tabs.closeGroupRequested.connect(self.close_group)
        self.tabs.openInGroupRequested.connect(self.open_in_group)
        self.tabs.groupsChanged.connect(self._on_groups_changed)
        self.tabs.message.connect(self.status_right.setText)
        self.find_bar.searchRequested.connect(self._run_search)
        self.find_bar.nextRequested.connect(self.find_next)
        self.find_bar.previousRequested.connect(self.find_previous)
        self.find_bar.closed.connect(self._on_find_closed)
        self.search.updated.connect(self._on_search_updated)

        self._flush_timer = QTimer(self)
        self._flush_timer.setInterval(STATE_FLUSH_MS)
        self._flush_timer.timeout.connect(self.persist_state)
        self._flush_timer.start()

        self._sync_layout_actions()
        self._update_enabled()

    # -- the open documents -------------------------------------------------

    @property
    def tab(self) -> DocumentTab | None:
        """The tab in front, or ``None`` when nothing is open."""
        return self.tabs.current_tab()

    @property
    def doc(self) -> PdfDocument | None:
        tab = self.tab
        return tab.doc if tab is not None else None

    @property
    def view(self) -> PdfView | None:
        tab = self.tab
        return tab.view if tab is not None else None

    @property
    def undo_stack(self) -> UndoStack | None:
        tab = self.tab
        return tab.undo_stack if tab is not None else None

    @property
    def nav_history(self) -> NavigationHistory | None:
        tab = self.tab
        return tab.nav_history if tab is not None else None

    @property
    def renderer(self):
        tab = self.tab
        return tab.renderer if tab is not None else None

    def _connect_tab(self, tab: DocumentTab) -> None:
        """Wire one tab's canvas and history to the window's slots.

        Everything but the chapter scan is wrapped so that a tab in the background
        cannot drive the toolbars: a hidden canvas still gets resize events, and a
        re-fit from one of those would otherwise rewrite the zoom box of the tab the
        user is actually looking at.
        """
        view = tab.view
        active = self._when_active
        view.pageChanged.connect(active(tab, self._on_page_changed))
        view.zoomChanged.connect(active(tab, self._on_zoom_changed))
        view.layoutChanged.connect(active(tab, self._on_layout_changed))
        view.textCommitted.connect(
            lambda pno, rect, text, fontsize, color, fontname, target=tab: self._on_text_committed(
                pno, rect, text, fontsize, color, fontname, tab=target
            )
        )
        view.highlightRequested.connect(active(tab, self._on_highlight_requested))
        view.strikethroughRequested.connect(active(tab, self._on_strikethrough_requested))
        view.underlineRequested.connect(active(tab, self._on_underline_requested))
        view.squigglyRequested.connect(active(tab, self._on_squiggly_requested))
        view.redactionRequested.connect(active(tab, self._on_redaction_requested))
        view.toolCleared.connect(active(tab, self.clear_tool))
        view.selectionChanged.connect(active(tab, self._on_selection_changed))
        view.textSelectionChanged.connect(active(tab, self._on_text_selection_changed))
        view.annotGeometryChanged.connect(active(tab, self._on_annot_geometry_changed))
        view.annotTextChanged.connect(
            lambda pno, xref, text, target=tab: self._on_annot_text_changed(
                pno, xref, text, tab=target
            )
        )
        view.editingChanged.connect(
            lambda editing, target=tab: self._on_tab_editing_changed(target, editing)
        )
        view.uncommittedEditChanged.connect(active(tab, self._on_uncommitted_edit_changed))
        view.pageTextChanged.connect(
            lambda pno, block, text, target=tab: self._on_page_text_changed(
                pno, block, text, tab=target
            )
        )
        view.annotDeleteRequested.connect(active(tab, self._on_annot_delete_requested))
        view.linkHovered.connect(active(tab, self._on_link_hovered))
        view.linkActivated.connect(active(tab, self._on_link_activated))
        view.formFieldChanged.connect(
            lambda pno, xref, before, after, before_target, target=tab: self._on_form_field_changed(
                pno, xref, before, after, before_target, tab=target
            )
        )
        view.formEditingChanged.connect(
            lambda editing, target=tab: self._on_tab_form_editing_changed(target, editing)
        )
        view.contextMenuRequested.connect(active(tab, self._on_canvas_context_menu))
        tab.undo_stack.pageDirty.connect(
            lambda pno, target=tab: self._on_page_dirty(pno, tab=target)
        )
        tab.undo_stack.changed.connect(active(tab, self._update_undo_actions))
        if tab.xfa_view is not None:
            tab.xfa_view.fieldChanged.connect(
                lambda data_path, before, after, label, target=tab: self._on_xfa_field_changed(
                    data_path, before, after, label, tab=target
                )
            )
            tab.xfa_view.structureChanged.connect(
                lambda msg, target=tab: self._on_xfa_structure_changed(msg, tab=target)
            )
            tab.undo_stack.changed.connect(
                lambda target=tab: target.xfa_view.refresh_values() if target.xfa_view is not None else None
            )
        tab.autosave_timer.timeout.connect(
            lambda target=tab: self._autosave_tab(target)
        )
        self.suite.connect_tab(tab)
        tab.nav_history.changed.connect(active(tab, self._update_nav_actions))
        # The chapter scan has to land even when its tab is in the background, so the
        # panel is right the moment that tab comes forward.
        tab.chapter_finder.ready.connect(
            lambda chapters, source, target=tab: self._on_chapters_ready(
                target, chapters, source
            )
        )

    def _when_active(self, tab: DocumentTab, slot):
        """Wrap ``slot`` so it only runs for whichever tab is in front."""

        def run(*args):
            if tab is self.tab:
                slot(*args)

        return run

    def _forward(self, name: str):
        """A toolbar action that calls ``name`` on whichever canvas is in front."""

        def run(*_args):
            view = self.view
            if view is not None:
                getattr(view, name)()

        return run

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

        self.act_autosave = QAction("Autosave", self)
        self.act_autosave.setCheckable(True)
        self.act_autosave.setChecked(self._autosave_enabled)
        self.act_autosave.setToolTip(
            "Automatically save annotations into the PDF shortly after editing"
        )
        self.act_autosave.toggled.connect(self._on_autosave_toggled)

        self.act_print = QAction("Print", self)
        self.act_print.setShortcut(QKeySequence.StandardKey.Print)
        self.act_print.setToolTip("Print with a preview and every print setting (Ctrl+P)")
        self.act_print.triggered.connect(lambda _checked=False: self.print_document())
        self.addAction(self.act_print)

        self.act_print_current = QAction("Print current page...", self)
        self.act_print_current.triggered.connect(
            lambda _checked=False: self.print_document(pages="current")
        )

        self.act_print_pdf = QAction("Print to PDF file...", self)
        self.act_print_pdf.triggered.connect(
            lambda _checked=False: self.print_document(to_pdf=True)
        )

        self.act_properties = QAction("Properties...", self)
        self.act_properties.setShortcut(QKeySequence("Ctrl+D"))
        self.act_properties.setToolTip("Inspect and edit document properties and metadata (Ctrl+D)")
        self.act_properties.triggered.connect(self.show_properties)

        self.act_undo = QAction("Undo", self)
        self.act_undo.setShortcut(QKeySequence.StandardKey.Undo)
        self.act_undo.triggered.connect(self.undo)

        self.act_redo = QAction("Redo", self)
        self.act_redo.setShortcuts(
            [QKeySequence.StandardKey.Redo, QKeySequence("Ctrl+Shift+Z")]
        )
        self.act_redo.triggered.connect(self.redo)

        self.act_thumbnails = QAction("Thumbnails", self)
        self.act_thumbnails.setCheckable(True)
        self.act_thumbnails.setShortcut(QKeySequence("F7"))
        self.act_thumbnails.setToolTip("Show or hide the page thumbnails panel (F7)")
        self.act_thumbnails.toggled.connect(self._on_thumbnails_toggled)

        self.act_chapters = QAction("Chapters", self)
        self.act_chapters.setCheckable(True)
        self.act_chapters.setShortcut(QKeySequence("F9"))
        self.act_chapters.setToolTip("Show or hide the chapters panel (F9)")
        self.act_chapters.toggled.connect(self._on_chapters_toggled)

        self.act_annotations = QAction("Annotations", self)
        self.act_annotations.setCheckable(True)
        self.act_annotations.setShortcut(QKeySequence("F8"))
        self.act_annotations.setToolTip("Show or hide the annotations panel (F8)")
        self.act_annotations.toggled.connect(self._on_annotations_toggled)

        self.act_select = QAction("Select", self)
        self.act_select.setCheckable(True)
        self.act_select.setChecked(True)
        self.act_select.setShortcut(QKeySequence("S"))
        self.act_select.setToolTip(
            "Select tool: fill form fields, drag across text to select it, or click a text box, highlight or strikethrough (S)"
        )
        self.act_select.toggled.connect(self._on_tool_toggled)

        self.act_text_select = QAction("Select text", self)
        self.act_text_select.setCheckable(True)
        self.act_text_select.setShortcut(QKeySequence("I"))
        self.act_text_select.setToolTip(
            "Select text tool: drag across text to copy without editing (multi-column aware) (I)"
        )
        self.act_text_select.toggled.connect(self._on_tool_toggled)

        self.act_hand = QAction("Hand", self)
        self.act_hand.setCheckable(True)
        self.act_hand.setShortcut(QKeySequence("G"))
        self.act_hand.setToolTip("Hand tool: drag to pan pages without selecting or editing (G)")
        self.act_hand.toggled.connect(self._on_tool_toggled)

        self.act_copy = QAction("Copy", self)
        self.act_copy.setShortcut(QKeySequence.StandardKey.Copy)
        self.act_copy.setToolTip("Copy selected text to clipboard (Ctrl+C)")
        self.act_copy.triggered.connect(self.copy_selection)
        self.act_copy.setEnabled(False)

        self.act_delete = QAction("Delete", self)
        self.act_delete.setToolTip("Delete the selected annotation (Del)")
        self.act_delete.triggered.connect(self._forward("delete_selected"))
        self.act_delete.setEnabled(False)

        self.act_edit_box = QAction("Edit box", self)
        self.act_edit_box.setToolTip("Edit the selected text box (Enter or double-click)")
        self.act_edit_box.triggered.connect(self._forward("edit_selected"))
        self.act_edit_box.setEnabled(False)

        self.act_text = QAction("Text", self)
        self.act_text.setCheckable(True)
        self.act_text.setShortcut(QKeySequence("T"))
        self.act_text.setToolTip("Text tool: click a page to place a text box (T)")
        self.act_text.toggled.connect(self._on_tool_toggled)

        self.act_edit_text = QAction("Edit text", self)
        self.act_edit_text.setCheckable(True)
        self.act_edit_text.setShortcut(QKeySequence("E"))
        self.act_edit_text.setToolTip(
            "Edit text tool: click a paragraph to change the PDF's own words (E)"
        )
        self.act_edit_text.toggled.connect(self._on_tool_toggled)

        self.act_highlight = QAction("Highlight", self)
        self.act_highlight.setCheckable(True)
        self.act_highlight.setShortcut(QKeySequence("H"))
        self.act_highlight.setToolTip("Highlight tool: drag across text to highlight it (H)")
        self.act_highlight.toggled.connect(self._on_tool_toggled)

        self.act_strikethrough = QAction("Strikethrough", self)
        self.act_strikethrough.setCheckable(True)
        self.act_strikethrough.setShortcuts(
            [
                QKeySequence("K"),
                QKeySequence("Shift+S"),
                QKeySequence("X"),
                QKeySequence("Alt+S"),
                QKeySequence("D"),
                QKeySequence("Ctrl+Shift+X"),
            ]
        )
        self.act_strikethrough.setToolTip(
            "Strikethrough tool: drag across text to strike it out (K)"
        )
        self.act_strikethrough.toggled.connect(self._on_tool_toggled)
        self.act_strikeout = self.act_strikethrough

        self.act_underline = QAction("Underline", self)
        self.act_underline.setCheckable(True)
        self.act_underline.setShortcut(QKeySequence("U"))
        self.act_underline.setToolTip("Underline tool: drag across text to underline it (U)")
        self.act_underline.toggled.connect(self._on_tool_toggled)

        self.act_squiggly = QAction("Squiggly", self)
        self.act_squiggly.setCheckable(True)
        self.act_squiggly.setShortcut(QKeySequence("Q"))
        self.act_squiggly.setToolTip("Squiggly tool: drag across text for wavy underline (Q)")
        self.act_squiggly.toggled.connect(self._on_tool_toggled)

        self.act_redact = QAction("Redact", self)
        self.act_redact.setCheckable(True)
        self.act_redact.setShortcut(QKeySequence("R"))
        self.act_redact.setToolTip(
            "Redaction tool: drag across text or drag a rectangle to mark for permanent removal (R)"
        )
        self.act_redact.toggled.connect(self._on_tool_toggled)

        self.act_apply_redactions = QAction("Apply redactions", self)
        self.act_apply_redactions.setToolTip(
            "Permanently apply all pending redactions and strip underlying text and graphics"
        )
        self.act_apply_redactions.triggered.connect(
            lambda _checked=False: self.apply_redactions()
        )
        self.act_apply_redactions.setEnabled(False)

        self.tool_group = QActionGroup(self)
        self.tool_group.setExclusionPolicy(
            QActionGroup.ExclusionPolicy.ExclusiveOptional
        )
        self.tool_group.addAction(self.act_hand)
        self.tool_group.addAction(self.act_select)
        self.tool_group.addAction(self.act_text_select)
        self.tool_group.addAction(self.act_text)
        self.tool_group.addAction(self.act_edit_text)
        self.tool_group.addAction(self.act_highlight)
        self.tool_group.addAction(self.act_strikethrough)
        self.tool_group.addAction(self.act_underline)
        self.tool_group.addAction(self.act_squiggly)
        self.tool_group.addAction(self.act_redact)

        self.act_zoom_in = QAction("Zoom in", self)
        self.act_zoom_in.setShortcuts([QKeySequence.StandardKey.ZoomIn, QKeySequence("Ctrl+=")])
        self.act_zoom_in.triggered.connect(self._forward("zoom_in"))

        self.act_zoom_out = QAction("Zoom out", self)
        self.act_zoom_out.setShortcut(QKeySequence.StandardKey.ZoomOut)
        self.act_zoom_out.triggered.connect(self._forward("zoom_out"))

        self.act_fit_width = QAction("Fit width", self)
        self.act_fit_width.setShortcut(QKeySequence("Ctrl+1"))
        self.act_fit_width.triggered.connect(self._forward("fit_width"))

        self.act_fit_page = QAction("Fit page", self)
        self.act_fit_page.setShortcut(QKeySequence("Ctrl+2"))
        self.act_fit_page.triggered.connect(self._forward("fit_page"))

        self.act_actual_size = QAction("Actual size", self)
        self.act_actual_size.setShortcut(QKeySequence("Ctrl+0"))
        self.act_actual_size.setToolTip("Reset zoom to 100% actual size (Ctrl+0)")
        self.act_actual_size.triggered.connect(self._forward("actual_size"))

        self.act_layout_continuous = QAction("Continuous", self)
        self.act_layout_continuous.setCheckable(True)
        self.act_layout_continuous.setToolTip("Continuous vertical scroll layout")
        self.act_layout_continuous.triggered.connect(
            lambda _checked=False: self.set_page_layout(PageLayout.CONTINUOUS)
        )

        self.act_layout_single = QAction("Single page", self)
        self.act_layout_single.setCheckable(True)
        self.act_layout_single.setToolTip("Single-page view layout")
        self.act_layout_single.triggered.connect(
            lambda _checked=False: self.set_page_layout(PageLayout.SINGLE)
        )

        self.act_layout_facing = QAction("Two-page facing", self)
        self.act_layout_facing.setCheckable(True)
        self.act_layout_facing.setToolTip("Two-page facing spreads layout")
        self.act_layout_facing.triggered.connect(
            lambda _checked=False: self.set_page_layout(PageLayout.FACING)
        )

        self.layout_group = QActionGroup(self)
        self.layout_group.setExclusionPolicy(QActionGroup.ExclusionPolicy.Exclusive)
        self.layout_group.addAction(self.act_layout_continuous)
        self.layout_group.addAction(self.act_layout_single)
        self.layout_group.addAction(self.act_layout_facing)

        self.act_cover_page = QAction("Show cover page", self)
        self.act_cover_page.setCheckable(True)
        self.act_cover_page.setToolTip(
            "Show page 1 alone as a cover page in two-page facing layout"
        )
        self.act_cover_page.toggled.connect(self._on_cover_page_toggled)

        self.act_rotate_left = QAction("Rotate left", self)
        self.act_rotate_left.setShortcuts(
            [QKeySequence("Ctrl+Shift+R"), QKeySequence("Ctrl+[")]
        )
        self.act_rotate_left.setToolTip(
            "Rotate current page counterclockwise (Ctrl+Shift+R)"
        )
        self.act_rotate_left.triggered.connect(self.rotate_counterclockwise)
        self.addAction(self.act_rotate_left)
        self.act_rotate_ccw = self.act_rotate_left

        self.act_rotate_right = QAction("Rotate right", self)
        self.act_rotate_right.setShortcuts(
            [QKeySequence("Ctrl+R"), QKeySequence("Ctrl+]")]
        )
        self.act_rotate_right.setToolTip("Rotate current page clockwise (Ctrl+R)")
        self.act_rotate_right.triggered.connect(self.rotate_clockwise)
        self.addAction(self.act_rotate_right)
        self.act_rotate_cw = self.act_rotate_right

        def _nav_shortcuts(
            primary: str, standard: QKeySequence.StandardKey
        ) -> list[QKeySequence]:
            keys = [QKeySequence(primary)]
            for seq in QKeySequence.keyBindings(standard):
                if seq not in keys:
                    keys.append(seq)
            return keys

        self.act_nav_back = QAction("Back", self)
        self.act_nav_back.setToolTip("Back to previous reading position (Alt+Left)")
        self.act_nav_back.setShortcuts(_nav_shortcuts("Alt+Left", QKeySequence.StandardKey.Back))
        self.act_nav_back.triggered.connect(self.navigate_back)
        self.act_nav_back.setEnabled(False)

        self.act_nav_forward = QAction("Forward", self)
        self.act_nav_forward.setToolTip("Forward to next reading position (Alt+Right)")
        self.act_nav_forward.setShortcuts(
            _nav_shortcuts("Alt+Right", QKeySequence.StandardKey.Forward)
        )
        self.act_nav_forward.triggered.connect(self.navigate_forward)
        self.act_nav_forward.setEnabled(False)

        self.act_prev = QAction("Prev", self)
        self.act_prev.setToolTip("Previous page (Ctrl+Left)")
        self.act_prev.setShortcut(QKeySequence("Ctrl+Left"))
        self.act_prev.triggered.connect(self._forward("prev_page"))

        self.act_next = QAction("Next", self)
        self.act_next.setToolTip("Next page (Ctrl+Right)")
        self.act_next.setShortcut(QKeySequence("Ctrl+Right"))
        self.act_next.triggered.connect(self._forward("next_page"))

        self.act_find = QAction("Find", self)
        self.act_find.setShortcut(QKeySequence.StandardKey.Find)
        self.act_find.setToolTip("Find text in the document (Ctrl+F)")
        self.act_find.triggered.connect(self.open_find)

        self.act_find_next = QAction("Find next", self)
        self.act_find_next.setShortcuts([QKeySequence("F3"), QKeySequence("Ctrl+G")])
        self.act_find_next.triggered.connect(self.find_next)
        self.addAction(self.act_find_next)

        self.act_find_previous = QAction("Find previous", self)
        self.act_find_previous.setShortcuts(
            [QKeySequence("Shift+F3"), QKeySequence("Ctrl+Shift+G")]
        )
        self.act_find_previous.triggered.connect(self.find_previous)
        self.addAction(self.act_find_previous)

        self.act_close_tab = QAction("Close tab", self)
        self.act_close_tab.setShortcuts(
            [QKeySequence.StandardKey.Close, QKeySequence("Ctrl+W")]
        )
        self.act_close_tab.setToolTip("Close the document in front (Ctrl+W)")
        self.act_close_tab.triggered.connect(self.close_current_tab)
        self.addAction(self.act_close_tab)

        self.act_next_tab = QAction("Next tab", self)
        self.act_next_tab.setShortcuts(
            [QKeySequence("Ctrl+Tab"), QKeySequence("Ctrl+PgDown")]
        )
        self.act_next_tab.triggered.connect(lambda: self.tabs.step(1))
        self.addAction(self.act_next_tab)

        self.act_prev_tab = QAction("Previous tab", self)
        self.act_prev_tab.setShortcuts(
            [QKeySequence("Ctrl+Shift+Tab"), QKeySequence("Ctrl+PgUp")]
        )
        self.act_prev_tab.triggered.connect(lambda: self.tabs.step(-1))
        self.addAction(self.act_prev_tab)

        # Alt+1..9 jumps straight to a tab; Alt+9 is always the last one, as in
        # every browser, so it still works with more than nine documents open.
        for slot in range(1, 10):
            action = QAction(f"Tab {slot}", self)
            action.setShortcut(QKeySequence(f"Alt+{slot}"))
            action.triggered.connect(
                lambda _checked=False, number=slot: self._select_tab(number)
            )
            self.addAction(action)

        self.act_quit = QAction("Quit", self)
        self.act_quit.setShortcut(QKeySequence.StandardKey.Quit)
        self.act_quit.triggered.connect(self.close)
        self.addAction(self.act_quit)

        self.act_theme = QAction("Light theme", self)
        self.act_theme.setCheckable(True)
        self.act_theme.setShortcut(QKeySequence("Ctrl+Shift+L"))
        self.act_theme.setToolTip("Switch between the dark and light gray themes")
        self.act_theme.toggled.connect(self._on_theme_toggled)

        self.act_check_updates = QAction("Check for Updates...", self)
        self.act_check_updates.setToolTip(
            "Scan the Emberleaf repository for a newer version"
        )
        self.act_check_updates.triggered.connect(
            lambda _checked=False: self.check_for_updates(interactive=True)
        )

        self.act_auto_updates = QAction("Check for Updates on Startup", self)
        self.act_auto_updates.setCheckable(True)
        self.act_auto_updates.setChecked(
            (self.store.get_setting("auto_check_updates", "1") or "1") == "1"
        )
        self.act_auto_updates.setToolTip(
            "Automatically scan the repository for updates when Emberleaf starts"
        )
        self.act_auto_updates.toggled.connect(self._on_auto_updates_toggled)

        self.act_about = QAction("About Emberleaf", self)
        self.act_about.triggered.connect(self._show_about)

        # Register every shortcut-bearing action on the window so shortcuts work
        # regardless of which ribbon tab is currently displayed.
        for action in (
            self.act_open,
            self.act_save,
            self.act_save_as,
            self.act_properties,
            self.act_undo,
            self.act_redo,
            self.act_thumbnails,
            self.act_chapters,
            self.act_annotations,
            self.act_hand,
            self.act_select,
            self.act_text_select,
            self.act_copy,
            self.act_text,
            self.act_edit_text,
            self.act_highlight,
            self.act_strikethrough,
            self.act_underline,
            self.act_squiggly,
            self.act_zoom_in,
            self.act_zoom_out,
            self.act_fit_width,
            self.act_fit_page,
            self.act_actual_size,
            self.act_nav_back,
            self.act_nav_forward,
            self.act_prev,
            self.act_next,
            self.act_find,
            self.act_theme,
            self.act_about,
        ):
            self.addAction(action)

    def _build_toolbar(self) -> None:
        """Build the IndependentCAD-style AppBar, tabbed Ribbon, and hover readout."""
        self.ribbon = RibbonBar(self)

        # Color-coded vector icons for every action.
        self._tool_infos: dict[QAction, ToolInfo] = {
            self.act_open: ToolInfo("Open", "Ctrl+O", "Open a PDF document", "open"),
            self.act_save: ToolInfo("Save", "Ctrl+S", "Save annotations into the PDF", "save"),
            self.act_save_as: ToolInfo(
                "Save As", "Ctrl+Shift+S", "Write a copy to a new file", "save_as"
            ),
            self.act_print: ToolInfo(
                "Print", "Ctrl+P", "Print with live preview and layout settings", "print"
            ),
            self.act_print_current: ToolInfo(
                "Print Current Page", "", "Print only the page in view", "print"
            ),
            self.act_print_pdf: ToolInfo(
                "Print to PDF", "", "Export laid-out sheets to a PDF file", "print"
            ),
            self.act_properties: ToolInfo(
                "Document Properties",
                "Ctrl+D",
                "View file details and edit PDF metadata",
                "properties",
            ),
            self.act_undo: ToolInfo("Undo", "Ctrl+Z", "Undo the last change", "undo"),
            self.act_redo: ToolInfo("Redo", "Ctrl+Shift+Z", "Redo the last undone change", "redo"),
            self.act_thumbnails: ToolInfo(
                "Thumbnails",
                "F7",
                "Show or hide the page thumbnails panel",
                "thumbnails",
            ),
            self.act_chapters: ToolInfo(
                "Chapters", "F9", "Show or hide the chapters outline panel", "chapters"
            ),
            self.act_annotations: ToolInfo(
                "Annotations",
                "F8",
                "Show or hide the annotations inspector panel",
                "annotations",
            ),
            self.act_find: ToolInfo("Find", "Ctrl+F", "Search text in the current PDF", "find"),
            self.act_hand: ToolInfo(
                "Hand", "G", "Drag to pan pages without selecting or editing", "hand"
            ),
            self.act_select: ToolInfo(
                "Select", "S", "Fill form fields, select/move annotations, or drag across text", "select"
            ),
            self.act_text_select: ToolInfo(
                "Select Text",
                "I",
                "Read-only text selection without editing (multi-column aware)",
                "text_select",
            ),
            self.act_copy: ToolInfo(
                "Copy", "Ctrl+C", "Copy selected page text to clipboard", "copy"
            ),
            self.act_highlight: ToolInfo(
                "Highlight", "H", "Drag across text to add a PDF highlight", "highlight"
            ),
            self.act_strikethrough: ToolInfo(
                "Strikethrough", "K", "Drag across text to strike it out", "strikethrough"
            ),
            self.act_underline: ToolInfo(
                "Underline", "U", "Drag across text to underline it", "underline"
            ),
            self.act_squiggly: ToolInfo(
                "Squiggly", "Q", "Drag across text for a wavy underline", "squiggly"
            ),
            self.act_redact: ToolInfo(
                "Redact",
                "R",
                "Drag across text or drag an area (Shift for rectangle) to mark for redaction",
                "redact",
            ),
            self.act_apply_redactions: ToolInfo(
                "Apply Redactions",
                "",
                "Permanently strip marked text and graphics from the PDF",
                "apply_redactions",
            ),
            self.act_text: ToolInfo(
                "Text Box", "T", "Click or drag to add a FreeText note", "text_box"
            ),
            self.act_edit_text: ToolInfo(
                "Edit Text", "E", "Click a paragraph to edit the PDF's own words", "edit_text"
            ),
            self.act_edit_box: ToolInfo(
                "Edit Box", "Enter", "Edit the selected text box in place", "edit_box"
            ),
            self.act_delete: ToolInfo(
                "Delete", "Del", "Delete the selected annotation", "delete"
            ),
            self.act_zoom_out: ToolInfo("Zoom Out", "Ctrl+-", "Decrease zoom level", "zoom_out"),
            self.act_zoom_in: ToolInfo("Zoom In", "Ctrl++", "Increase zoom level", "zoom_in"),
            self.act_fit_width: ToolInfo(
                "Fit Width", "Ctrl+1", "Fit page width to the viewport", "fit_width"
            ),
            self.act_fit_page: ToolInfo(
                "Fit Page", "Ctrl+2", "Fit the entire page in the viewport", "fit_page"
            ),
            self.act_actual_size: ToolInfo(
                "Actual Size", "Ctrl+0", "Reset zoom to 100%", "actual_size"
            ),
            self.act_layout_continuous: ToolInfo(
                "Continuous", "", "Scroll pages in a single vertical column", "layout_continuous"
            ),
            self.act_layout_single: ToolInfo(
                "Single Page", "", "Display one page at a time", "layout_single"
            ),
            self.act_layout_facing: ToolInfo(
                "Two-Page Facing", "", "Display two pages side by side as spreads", "layout_facing"
            ),
            self.act_cover_page: ToolInfo(
                "Show Cover Page", "", "Show page 1 alone before facing spreads", "layout_cover"
            ),
            self.act_rotate_left: ToolInfo(
                "Rotate Left", "Ctrl+Shift+R", "Rotate current page 90° counterclockwise", "rotate_left"
            ),
            self.act_rotate_right: ToolInfo(
                "Rotate Right", "Ctrl+R", "Rotate current page 90° clockwise", "rotate_right"
            ),
            self.act_nav_back: ToolInfo(
                "Back", "Alt+Left", "Return to the previous reading position", "nav_back"
            ),
            self.act_nav_forward: ToolInfo(
                "Forward", "Alt+Right", "Go forward to the next reading position", "nav_forward"
            ),
            self.act_prev: ToolInfo("Previous Page", "Ctrl+Left", "Jump to previous page", "prev_page"),
            self.act_next: ToolInfo("Next Page", "Ctrl+Right", "Jump to next page", "next_page"),
            self.act_theme: ToolInfo(
                "Theme", "Ctrl+Shift+L", "Switch between dark and light themes", "theme_light"
            ),
            self.act_check_updates: ToolInfo(
                "Check for Updates",
                "",
                "Scan the repository for a newer version and rebuild",
                "update",
            ),
        }
        for action, info in self._tool_infos.items():
            self.ribbon.register_action_icon(action, info.icon_name)

        # ---- Menus (File & View, in the IndependentCAD-style AppBar) --------
        self.recent_menu = QMenu("Open recent", self)
        self.recent_menu.setIcon(tool_icon("recent", self._theme, size=16))
        self.recent_menu.aboutToShow.connect(self._populate_recent)

        self.print_menu = QMenu("Print", self)
        self.print_menu.setIcon(tool_icon("print", self._theme, size=16))
        self.print_menu.addAction(self.act_print)
        self.print_menu.addAction(self.act_print_current)
        self.print_menu.addAction(self.act_print_pdf)

        self.file_menu = QMenu("File", self)
        self.file_menu.addAction(self.act_open)
        self.file_menu.addMenu(self.recent_menu)
        self.file_menu.addSeparator()
        self.file_menu.addAction(self.act_save)
        self.file_menu.addAction(self.act_save_as)
        self.file_menu.addAction(self.act_autosave)
        self.file_menu.addSeparator()
        self.file_menu.addMenu(self.print_menu)
        self.file_menu.addSeparator()
        self.file_menu.addAction(self.act_properties)
        self.file_menu.addSeparator()
        self.file_menu.addAction(self.act_close_tab)
        self.file_menu.addAction(self.act_quit)

        self.view_menu = QMenu("View", self)
        self.view_menu.addAction(self.act_thumbnails)
        self.view_menu.addAction(self.act_chapters)
        self.view_menu.addAction(self.act_annotations)
        self.view_menu.addAction(self.act_find)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.act_nav_back)
        self.view_menu.addAction(self.act_nav_forward)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.act_zoom_in)
        self.view_menu.addAction(self.act_zoom_out)
        self.view_menu.addAction(self.act_fit_width)
        self.view_menu.addAction(self.act_fit_page)
        self.view_menu.addAction(self.act_actual_size)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.act_layout_continuous)
        self.view_menu.addAction(self.act_layout_single)
        self.view_menu.addAction(self.act_layout_facing)
        self.view_menu.addAction(self.act_cover_page)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.act_rotate_left)
        self.view_menu.addAction(self.act_rotate_right)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.act_theme)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.act_about)

        self.app_bar = AppBar(
            APP_NAME,
            self.windowIcon(),
            self.file_menu,
            self.view_menu,
            self.ribbon.hover_tracker,
            self,
        )

        # Quick-access square icon buttons at the right of the AppBar
        for action in (self.act_open, self.act_save):
            self.app_bar.add_quick_widget(
                self.ribbon.make_tool_button(
                    action,
                    self._tool_infos[action],
                    object_name="appQuickButton",
                    button_size=(26, 24),
                    icon_px=15,
                )
            )

        self.print_button = QToolButton(self)
        self.print_button.setObjectName("appPrintButton")
        self.print_button.setDefaultAction(self.act_print)
        self.print_button.setMenu(self.print_menu)
        self.print_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.print_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.print_button.setIconSize(QSize(15, 15))
        self.print_button.setFixedSize(36, 24)
        self.print_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ribbon.hover_tracker.register(self.print_button, self._tool_infos[self.act_print])
        self.app_bar.add_quick_widget(self.print_button)

        for action in (
            self.act_undo,
            self.act_redo,
            self.act_thumbnails,
            self.act_chapters,
            self.act_annotations,
            self.act_find,
            self.act_theme,
        ):
            self.app_bar.add_quick_widget(
                self.ribbon.make_tool_button(
                    action,
                    self._tool_infos[action],
                    object_name="appQuickButton",
                    button_size=(26, 24),
                    icon_px=15,
                )
            )

        # ---- Shared stateful widgets hosted inside the ribbon tabs ----------
        self.zoom_box = QComboBox(self)
        self.zoom_box.setEditable(True)
        self.zoom_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.zoom_box.addItems(ZOOM_PRESETS)
        self.zoom_box.setFixedSize(82, 28)
        self.zoom_box.setToolTip("Zoom level")
        self.zoom_box.activated.connect(self._on_zoom_box)
        self.zoom_box.lineEdit().returnPressed.connect(
            lambda: self._on_zoom_text(self.zoom_box.currentText())
        )
        self.ribbon.register_shared_widget(
            "zoom_box",
            self.zoom_box,
            ToolInfo("Zoom Level", "", "Choose or type a zoom percentage", "zoom_in"),
        )

        self.page_spin = QSpinBox(self)
        self.page_spin.setMinimum(1)
        self.page_spin.setMaximum(1)
        self.page_spin.setFixedSize(48, 28)
        self.page_spin.setToolTip("Go to page")
        self.page_spin.valueChanged.connect(self._on_page_spin)
        self.ribbon.register_shared_widget(
            "page_spin",
            self.page_spin,
            ToolInfo("Page Number", "", "Jump directly to a page", "next_page"),
        )

        self.page_total = QLabel(" / 0", self)
        self.page_total.setObjectName("pageTotal")
        self.page_total.setFixedHeight(28)
        self.ribbon.register_shared_widget("page_total", self.page_total)

        self.font_box = QComboBox(self)
        self.font_box.addItems(list(FREETEXT_FONTS))
        self.font_box.setFixedSize(78, 28)
        self.font_box.setToolTip("Text font")
        self.font_box.currentTextChanged.connect(self._push_text_style)
        self.ribbon.register_shared_widget(
            "font_box",
            self.font_box,
            ToolInfo("Text Font", "", "Typeface for text boxes", "text_box"),
        )

        self.size_spin = QDoubleSpinBox(self)
        self.size_spin.setRange(6.0, 96.0)
        self.size_spin.setDecimals(0)
        self.size_spin.setSingleStep(1.0)
        self.size_spin.setSuffix(" pt")
        self.size_spin.setFixedSize(56, 28)
        self.size_spin.setToolTip("Text size")
        self.size_spin.valueChanged.connect(self._push_text_style)
        self.ribbon.register_shared_widget(
            "size_spin",
            self.size_spin,
            ToolInfo("Text Size", "", "Font size in points for text boxes", "text_box"),
        )

        self.text_color_button = ColorSwatchButton(
            self.store.get_setting("text_color", DEFAULT_TEXT_COLOR) or DEFAULT_TEXT_COLOR,
            TEXT_COLORS,
            "Text colour",
            self,
        )
        self.text_color_button.setFixedSize(22, 28)
        self.text_color_button.colorChanged.connect(self._push_text_style)
        self.ribbon.register_shared_widget(
            "text_color",
            self.text_color_button,
            ToolInfo("Text Colour", "", "Ink colour for text boxes", "text_box"),
        )

        self.highlight_color_button = ColorSwatchButton(
            self.store.get_setting("highlight_color", DEFAULT_HIGHLIGHT_COLOR)
            or DEFAULT_HIGHLIGHT_COLOR,
            HIGHLIGHT_COLORS,
            "Highlight colour",
            self,
        )
        self.highlight_color_button.setFixedSize(20, 28)
        self.highlight_color_button.colorChanged.connect(self._push_highlight_style)
        self.ribbon.register_shared_widget(
            "highlight_color",
            self.highlight_color_button,
            ToolInfo("Highlight Colour", "", "Choose highlight marker colour", "highlight"),
        )

        self.strikethrough_color_button = ColorSwatchButton(
            self.store.get_setting("strikethrough_color", DEFAULT_STRIKETHROUGH_COLOR)
            or DEFAULT_STRIKETHROUGH_COLOR,
            STRIKETHROUGH_COLORS,
            "Strikethrough colour",
            self,
        )
        self.strikethrough_color_button.setFixedSize(20, 28)
        self.strikethrough_color_button.colorChanged.connect(self._push_strikethrough_style)
        self.strikeout_color_button = self.strikethrough_color_button
        self.ribbon.register_shared_widget(
            "strikethrough_color",
            self.strikethrough_color_button,
            ToolInfo("Strikethrough Colour", "", "Choose strikethrough line colour", "strikethrough"),
        )

        self.underline_color_button = ColorSwatchButton(
            self.store.get_setting("underline_color", DEFAULT_UNDERLINE_COLOR)
            or DEFAULT_UNDERLINE_COLOR,
            UNDERLINE_COLORS,
            "Underline colour",
            self,
        )
        self.underline_color_button.setFixedSize(20, 28)
        self.underline_color_button.colorChanged.connect(self._push_underline_style)
        self.ribbon.register_shared_widget(
            "underline_color",
            self.underline_color_button,
            ToolInfo("Underline Colour", "", "Choose underline colour", "underline"),
        )

        self.squiggly_color_button = ColorSwatchButton(
            self.store.get_setting("squiggly_color", DEFAULT_SQUIGGLY_COLOR)
            or DEFAULT_SQUIGGLY_COLOR,
            SQUIGGLY_COLORS,
            "Squiggly colour",
            self,
        )
        self.squiggly_color_button.setFixedSize(20, 28)
        self.squiggly_color_button.colorChanged.connect(self._push_squiggly_style)
        self.ribbon.register_shared_widget(
            "squiggly_color",
            self.squiggly_color_button,
            ToolInfo("Squiggly Colour", "", "Choose wavy underline colour", "squiggly"),
        )

        self.redact_color_button = ColorSwatchButton(
            self.store.get_setting("redact_color", DEFAULT_REDACT_COLOR)
            or DEFAULT_REDACT_COLOR,
            REDACT_COLORS,
            "Redaction fill colour",
            self,
        )
        self.redact_color_button.setFixedSize(20, 28)
        self.redact_color_button.colorChanged.connect(self._push_redact_style)
        self.ribbon.register_shared_widget(
            "redact_color",
            self.redact_color_button,
            ToolInfo(
                "Redaction Fill", "", "Fill colour applied when redactions are committed", "redact"
            ),
        )

        def btn(action: QAction) -> QToolButton:
            return self.ribbon.make_tool_button(action, self._tool_infos[action])

        # ---- Tab 1: HOME (all everyday tools in compact color-coded groups) -
        home = self.ribbon.add_tab("HOME")
        g_tools = home.add_group("TOOLS")
        for action in (self.act_hand, self.act_select, self.act_text_select, self.act_copy):
            g_tools.add_widget(btn(action))

        g_markup = home.add_group("MARKUP")
        for action, slot_key in (
            (self.act_highlight, "highlight_color"),
            (self.act_strikethrough, "strikethrough_color"),
            (self.act_underline, "underline_color"),
            (self.act_squiggly, "squiggly_color"),
        ):
            g_markup.add_pair(btn(action), g_markup.add_slot(slot_key, 20))

        g_text = home.add_group("TEXT")
        g_text.add_widget(btn(self.act_text))
        g_text.add_widget(btn(self.act_edit_text))
        g_text.add_slot("font_box", 78)
        g_text.add_slot("size_spin", 56)
        g_text.add_slot("text_color", 22)
        g_text.add_widget(btn(self.act_edit_box))
        g_text.add_widget(btn(self.act_delete))

        g_redact = home.add_group("REDACT")
        g_redact.add_pair(btn(self.act_redact), g_redact.add_slot("redact_color", 20))
        g_redact.add_widget(btn(self.act_apply_redactions))

        g_page = home.add_group("PAGE")
        g_page.add_widget(btn(self.act_nav_back))
        g_page.add_widget(btn(self.act_nav_forward))
        g_page.add_widget(btn(self.act_prev))
        g_page.add_slot("page_spin", 48)
        g_page.add_slot("page_total")
        g_page.add_widget(btn(self.act_next))
        g_page.add_widget(btn(self.act_rotate_left))
        g_page.add_widget(btn(self.act_rotate_right))

        g_zoom = home.add_group("VIEW")
        g_zoom.add_widget(btn(self.act_zoom_out))
        g_zoom.add_slot("zoom_box", 82)
        g_zoom.add_widget(btn(self.act_zoom_in))
        g_zoom.add_widget(btn(self.act_fit_width))
        g_zoom.add_widget(btn(self.act_fit_page))
        home.finish()

        # ---- Tab 2: ANNOTATE ------------------------------------------------
        annotate = self.ribbon.add_tab("ANNOTATE")
        ga_sel = annotate.add_group("SELECT")
        for action in (self.act_select, self.act_text_select, self.act_copy):
            ga_sel.add_widget(btn(action))

        ga_mark = annotate.add_group("MARKUP")
        for action, slot_key in (
            (self.act_highlight, "highlight_color"),
            (self.act_strikethrough, "strikethrough_color"),
            (self.act_underline, "underline_color"),
            (self.act_squiggly, "squiggly_color"),
        ):
            ga_mark.add_pair(btn(action), ga_mark.add_slot(slot_key, 20))

        ga_text = annotate.add_group("TEXT & STYLE")
        ga_text.add_widget(btn(self.act_text))
        ga_text.add_slot("font_box", 78)
        ga_text.add_slot("size_spin", 56)
        ga_text.add_slot("text_color", 22)
        ga_text.add_widget(btn(self.act_edit_text))
        ga_text.add_widget(btn(self.act_edit_box))
        ga_text.add_widget(btn(self.act_delete))

        ga_redact = annotate.add_group("REDACT")
        ga_redact.add_pair(btn(self.act_redact), ga_redact.add_slot("redact_color", 20))
        ga_redact.add_widget(btn(self.act_apply_redactions))

        ga_hist = annotate.add_group("HISTORY")
        ga_hist.add_widget(btn(self.act_undo))
        ga_hist.add_widget(btn(self.act_redo))

        ga_inspect = annotate.add_group("INSPECT")
        ga_inspect.add_widget(btn(self.act_annotations))
        annotate.finish()

        # ---- Tab 3: VIEW ----------------------------------------------------
        view_tab = self.ribbon.add_tab("VIEW")
        gv_nav = view_tab.add_group("NAVIGATE")
        gv_nav.add_widget(btn(self.act_hand))
        gv_nav.add_widget(btn(self.act_text_select))
        gv_nav.add_widget(btn(self.act_nav_back))
        gv_nav.add_widget(btn(self.act_nav_forward))
        gv_nav.add_widget(btn(self.act_prev))
        gv_nav.add_slot("page_spin", 48)
        gv_nav.add_slot("page_total")
        gv_nav.add_widget(btn(self.act_next))

        gv_zoom = view_tab.add_group("ZOOM")
        gv_zoom.add_widget(btn(self.act_zoom_out))
        gv_zoom.add_slot("zoom_box", 82)
        gv_zoom.add_widget(btn(self.act_zoom_in))
        gv_zoom.add_widget(btn(self.act_fit_width))
        gv_zoom.add_widget(btn(self.act_fit_page))
        gv_zoom.add_widget(btn(self.act_actual_size))

        gv_layout = view_tab.add_group("LAYOUT")
        gv_layout.add_widget(btn(self.act_layout_continuous))
        gv_layout.add_widget(btn(self.act_layout_single))
        gv_layout.add_widget(btn(self.act_layout_facing))
        gv_layout.add_widget(btn(self.act_cover_page))

        gv_page = view_tab.add_group("ROTATE")
        gv_page.add_widget(btn(self.act_rotate_left))
        gv_page.add_widget(btn(self.act_rotate_right))

        gv_work = view_tab.add_group("WORKSPACE")
        gv_work.add_widget(btn(self.act_thumbnails))
        gv_work.add_widget(btn(self.act_chapters))
        gv_work.add_widget(btn(self.act_annotations))
        gv_work.add_widget(btn(self.act_find))
        gv_work.add_widget(btn(self.act_theme))
        view_tab.finish()

        # ---- Tab 4: FILE ----------------------------------------------------
        file_tab = self.ribbon.add_tab("FILE")
        gf_doc = file_tab.add_group("DOCUMENT")
        for action in (self.act_open, self.act_save, self.act_save_as, self.act_properties):
            gf_doc.add_widget(btn(action))
        gf_out = file_tab.add_group("OUTPUT")
        for action in (self.act_print, self.act_print_current, self.act_print_pdf):
            gf_out.add_widget(btn(action))
        gf_hist = file_tab.add_group("HISTORY")
        gf_hist.add_widget(btn(self.act_undo))
        gf_hist.add_widget(btn(self.act_redo))
        file_tab.finish()

        # Mount AppBar + Ribbon across the full window width above the docks.
        chrome = QWidget(self)
        chrome.setObjectName("topChrome")
        chrome_layout = QVBoxLayout(chrome)
        chrome_layout.setContentsMargins(0, 0, 0, 0)
        chrome_layout.setSpacing(0)
        chrome_layout.addWidget(self.app_bar)
        chrome_layout.addWidget(self.ribbon)
        self.setMenuWidget(chrome)

        self.ribbon.set_active_tab("HOME")

        # Backward-compatible toolbar facades for tests and callers.
        self.toolbar = ToolbarProxy(
            self.ribbon,
            [
                self.act_thumbnails,
                self.act_chapters,
                self.act_annotations,
                self.act_open,
                self.act_save,
                self.act_properties,
                self.act_print,
                self.act_zoom_out,
                self.act_zoom_in,
                self.act_fit_width,
                self.act_fit_page,
                self.act_actual_size,
                self.act_layout_continuous,
                self.act_layout_single,
                self.act_layout_facing,
                self.act_cover_page,
                self.act_rotate_left,
                self.act_rotate_right,
                self.act_nav_back,
                self.act_nav_forward,
                self.act_prev,
                self.act_next,
                self.act_find,
                self.act_undo,
                self.act_redo,
            ],
            tab_name="HOME",
        )
        self.annotate_toolbar = ToolbarProxy(
            self.ribbon,
            [
                self.act_hand,
                self.act_select,
                self.act_text_select,
                self.act_text,
                self.act_edit_text,
                self.act_highlight,
                self.act_strikethrough,
                self.act_underline,
                self.act_squiggly,
                self.act_copy,
                self.act_edit_box,
                self.act_delete,
                self.act_theme,
            ],
            tab_name="ANNOTATE",
        )

        self.font_box.setCurrentText(self.store.get_setting("text_font", "Helvetica"))
        self.size_spin.setValue(float(self.store.get_setting("text_size", "14") or 14))
        self._push_text_style()
        self._push_highlight_style()
        self._push_strikethrough_style()
        self._push_underline_style()
        self._push_squiggly_style()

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

    def open_path(
        self, path: str | Path, focus: bool = True, password: str | None = None
    ) -> bool:
        """Open a PDF in a new tab (or bring its existing tab forward)."""
        path = Path(path).expanduser()
        if not path.is_file():
            QMessageBox.warning(self, APP_NAME, f"No such file:\n{path}")
            return False

        already = self.tabs.find_path(path)
        if already >= 0:
            self.tabs.setCurrentIndex(already)
            self.status_right.setText(f"{path.name} is already open")
            return True

        try:
            doc = PdfDocument(path, password=password)
        except PdfPasswordRequired as exc:
            initial_error = "Incorrect password. Please try again." if exc.wrong_password else None
            doc = self._open_protected(path, initial_error=initial_error)
            if doc is None:
                return False
        except PdfError as exc:
            QMessageBox.critical(self, APP_NAME, f"Could not open {path.name}:\n{exc}")
            return False

        tab = DocumentTab(doc, self)
        tab.apply_colors(palette(self._theme))
        tab.view.set_page_layout(self._page_layout, cover_page=self._cover_page)
        self._connect_tab(tab)
        index = self.tabs.add_document(tab)
        self.workspace.refresh()
        if focus or self.tabs.count() == 1:
            self.tabs.setCurrentIndex(index)

        self.store.set_setting("last_dir", str(path.parent))
        self.store.add_recent(path)
        self.chapters.set_loading()
        tab.chapter_finder.start(doc)
        self._save_session()
        self._update_title()
        self._update_enabled()
        if tab is self.tab:
            self.status_file.setText(str(path))
        return True

    def _open_protected(
        self, path: Path, initial_error: str | None = None
    ) -> PdfDocument | None:
        """Prompt for a password until PyMuPDF accepts it or the user cancels."""
        if "ask_password" in self.suite.__dict__:
            wrong = initial_error is not None
            for _attempt in range(3):
                password = self.suite.ask_password(path.name, wrong)
                if password is None:
                    return None
                try:
                    return PdfDocument(path, password=password)
                except PdfPasswordRequired:
                    wrong = True
            QMessageBox.warning(self, APP_NAME, f"Could not unlock {path.name}.")
            return None

        opened: PdfDocument | None = None
        fatal: PdfError | None = None

        def try_password(password: str) -> bool:
            nonlocal opened, fatal
            try:
                opened = PdfDocument(path, password=password)
                return True
            except PdfPasswordRequired:
                return False
            except PdfError as exc:
                fatal = exc
                return True

        dialog = PasswordDialog(
            path.name, verify=try_password, initial_error=initial_error, parent=self
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        if fatal is not None:
            QMessageBox.critical(self, APP_NAME, f"Could not open {path.name}:\n{fatal}")
            return None
        return opened

    def open_files(self, paths: list[str | Path]) -> int:
        """Open several documents, one tab each; the first is the one left in front."""
        opened = 0
        for path in paths:
            if self.open_path(path, focus=opened == 0):
                opened += 1
        return opened

    @Slot(list, str)
    def receive_launch(self, paths: list, startup_id: str = "") -> None:
        """Another launch handed its files over: open them here and come forward."""
        self.open_files(paths)
        self.bring_forward(startup_id)

    def bring_forward(self, startup_id: str = "") -> None:
        """Un-minimise, raise and focus the window for a launch the user just made."""
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        on_x11 = QGuiApplication.platformName() == "xcb"
        # The launcher's click time is what persuades the window manager this is not
        # focus stealing; without one, Qt's request is the best there is.
        if not (on_x11 and x11.activate_window(int(self.winId()), startup_id)):
            self.activateWindow()
        if on_x11:
            x11.complete_startup(startup_id)

    def restore_state(self, tab: DocumentTab | None = None) -> None:
        """Put the reader back where they left off in this document."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return
        tab.restored = True
        doc, view = tab.doc, tab.view
        state = self.store.get_state(doc.content_hash, doc.path)
        if state is None:
            view.fit_width()
            view.goto_page(0)
        elif state.fit_mode == "width":
            view.fit_width()
        elif state.fit_mode == "page":
            view.fit_page()
        else:
            view.set_zoom(state.zoom)
        page = 0 if state is None else max(0, min(state.page, doc.page_count - 1))
        view.goto_page(page)
        if tab is self.tab:
            self._sync_page_widgets(page)
            if state is not None:
                self.status_right.setText(f"Resumed page {page + 1}")

    def persist_state(self, tab: DocumentTab | None = None) -> None:
        """Remember where the reader is in one document (default: all of them)."""
        targets = [tab] if tab is not None else self.tabs.tabs()
        for target in targets:
            doc = target.doc
            if doc is None or doc.path is None or not target.restored:
                continue
            state = ViewState(
                page=target.view.current_page,
                zoom=target.view.zoom,
                fit_mode=target.view.fit_mode,
            )
            try:
                self.store.save_state(doc.content_hash, doc.path, state)
            except Exception as exc:  # pragma: no cover - db should not break reading
                log.warning("could not persist view state: %s", exc)

    # -- tabs ---------------------------------------------------------------

    @Slot(int)
    def _on_tab_changed(self, index: int) -> None:
        """Point the toolbars, the chapters dock and the title at the tab in front."""
        tab = self.tabs.tab_at(index)
        for other in self.tabs.tabs():
            other.set_active(other is tab)
        self.workspace.refresh()
        self._update_title()
        self._update_enabled()
        self.suite.on_tab_changed(tab)
        if tab is None or tab.doc is None:
            self.chapters.clear()
            self.annotations.clear()
            self.thumbnails.clear()
            self.act_copy.setEnabled(False)
            self.act_delete.setEnabled(False)
            self.act_edit_box.setEnabled(False)
            self.status_file.setText("No document")
            self.status_right.setText("")
            if self.find_bar.isVisible():
                self.find_bar.close_bar()
            return

        if not tab.restored:
            # First time this tab has been on screen, so now it has a size to fit to.
            self.restore_state(tab)

        self._suppress_sync = True
        self.page_spin.setMaximum(max(1, tab.doc.page_count))
        self.page_total.setText(f" / {tab.doc.page_count}")
        self.page_spin.setValue(tab.view.current_page + 1)
        self._suppress_sync = False

        if tab.chapters_source == "loading":
            self.chapters.set_loading()
        else:
            self.chapters.set_chapters(tab.chapters, tab.chapters_source)
        self.chapters.set_current_page(tab.view.current_page)
        self.annotations.set_document(tab.doc)
        self.thumbnails.set_document(tab.doc, current_page=tab.view.current_page)

        # A canvas that has just come forward has none of the toolbar's state yet.
        tab.view.set_text_style(
            self.size_spin.value(),
            self.text_color_button.color(),
            self.font_box.currentText() or "Helvetica",
        )
        tab.view.set_highlight_color(self.highlight_color_button.color())
        tab.view.set_strikethrough_color(self.strikethrough_color_button.color())
        tab.view.set_underline_color(self.underline_color_button.color())
        tab.view.set_squiggly_color(self.squiggly_color_button.color())
        tab.view.set_redact_color(self.redact_color_button.color())
        self._on_tool_toggled(True)
        selected = tab.view.selected_annot
        if selected is not None:
            self._on_selection_changed(selected.pno, selected.xref)
        else:
            self._on_selection_changed(-1, -1)
        self.act_copy.setEnabled(
            tab.view.has_text_selection and not tab.view.text_editor_active
        )
        self._on_zoom_changed(tab.view.zoom)
        self._sync_layout_actions(tab.view.page_layout, tab.view.cover_page)
        self._update_enabled()
        self.status_file.setText(str(tab.doc.path or tab.doc.display_name))
        self._link_hover_preview = None
        self._status_before_link = ""
        self.status_right.setText("")
        tab.view.setFocus(Qt.FocusReason.OtherFocusReason)
        if self.find_bar.active and tab is not self._find_tab:
            # The find bar follows the tab in front, the way a browser's does.
            self._run_search()

    @Slot()
    def close_current_tab(self) -> bool:
        return self.close_tab(self.tabs.currentIndex())

    @Slot(int)
    def close_tab(self, index: int) -> bool:
        """Close one document, asking about unsaved annotations first."""
        tab = self.tabs.tab_at(index)
        if tab is None:
            return False
        if not self._maybe_save_tab(tab):
            return False
        self.persist_state(tab)
        name = tab.doc.display_name if tab.doc is not None else "document"
        if tab is self._find_tab:
            self.search.clear()
            self._find_tab = None
            self._find_current = None
        self.tabs.removeTab(index)
        self.thumbnails.release_document(tab.doc)
        tab.shutdown()
        tab.deleteLater()
        self.workspace.refresh()
        self._save_session()
        if self.tabs.count() == 0:
            self._on_tab_changed(-1)
        self.status_right.setText(f"Closed {name}")
        return True

    @Slot(object)
    def close_group(self, group: TabGroup) -> bool:
        """Close every tab in a group, asking about each unsaved one; stop if refused."""
        for tab in self.tabs.members(group):
            if not self.close_tab(self.tabs.indexOf(tab)):
                return False
        return True

    @Slot(object)
    def open_in_group(self, group: TabGroup) -> None:
        """Pick a PDF and open it as the last tab of ``group``."""
        start = self.store.get_setting("last_dir") or str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self, "Open PDF in group", start, "PDF documents (*.pdf);;All files (*)"
        )
        if path:
            self.open_path_in_group(path, group)

    def open_path_in_group(self, path: str | Path, group: TabGroup) -> bool:
        """Open ``path`` (or take its tab, if it is already open) into ``group``."""
        if not self.open_path(path):
            return False
        tab = self.tabs.tab_at(self.tabs.find_path(Path(path)))
        if tab is not None and group in self.tabs.groups:
            self.tabs.add_to_group(tab, group)
            self.tabs.setCurrentWidget(tab)
        return True

    def _on_groups_changed(self) -> None:
        self._save_session()
        self._update_enabled()

    def _select_tab(self, number: int) -> None:
        """Alt+1..8 pick a tab by position; Alt+9 is always the last one.

        Tabs folded away in a group are not counted, the way they are skipped by
        Ctrl+Tab.
        """
        reachable = self.tabs.reachable()
        if not reachable:
            return
        position = len(reachable) - 1 if number == 9 else number - 1
        if 0 <= position < len(reachable):
            self.tabs.setCurrentIndex(reachable[position])

    def _refresh_tab_title(self, tab: DocumentTab | None = None) -> None:
        tab = tab or self.tab
        if tab is not None:
            self.tabs.refresh_title(tab)

    # -- find ---------------------------------------------------------------

    @Slot()
    def open_find(self) -> None:
        """Ctrl+F: open the find bar on the tab in front."""
        if self.tab is None:
            return
        self.find_bar.open_bar()
        if self.find_bar.query.strip() and self._find_tab is not self.tab:
            self._run_search()

    @Slot()
    def find_next(self) -> None:
        self._step_match(1)

    @Slot()
    def find_previous(self) -> None:
        self._step_match(-1)

    def _run_search(self, *_args) -> None:
        """Search the tab in front for whatever the find bar holds."""
        self._clear_find_hits()
        tab = self.tab
        query = self.find_bar.query
        self._find_tab = tab
        self._find_current = None
        if tab is None or tab.doc is None or not query.strip():
            self._find_origin = None
            self.search.clear()
            self.find_bar.set_status("")
            return
        self._find_origin = tab.view.current_page
        self.find_bar.set_status("Searching...")
        self.search.start(
            tab.doc, query, self.find_bar.match_case, from_page=tab.view.current_page
        )

    def _search_is_current(self) -> bool:
        """Whether the last search still answers the find bar, on the tab in front."""
        return (
            self._find_tab is not None
            and self._find_tab is self.tab
            and self.search.doc is self._find_tab.doc
            and self.search.query == self.find_bar.query
            and self.search.match_case == self.find_bar.match_case
        )

    def _step_match(self, delta: int) -> None:
        if self.tab is None:
            return
        if not self.find_bar.isVisible() or not self.find_bar.query.strip():
            self.open_find()
            return
        if not self._search_is_current():
            self._run_search()
            return
        matches = self.search.matches
        if not matches:
            return
        index = self._current_match_index()
        if index < 0:
            index = self._first_match_from(self.tab.view.current_page)
            if delta < 0:
                index -= 1
        else:
            index += delta
        self._select_match(index % len(matches))

    def _current_match_index(self) -> int:
        if self._find_current is None:
            return -1
        try:
            return self.search.matches.index(self._find_current)
        except ValueError:
            return -1

    def _first_match_from(self, pno: int) -> int:
        """Index of the first hit on or after ``pno``, wrapping to the start."""
        for index, match in enumerate(self.search.matches):
            if match.pno >= pno:
                return index
        return 0

    def _select_match(self, index: int) -> None:
        tab = self._find_tab
        if tab is None:
            return
        match = self.search.matches[index]
        self._find_current = match
        self._find_origin = None
        tab.view.set_search_matches(self.search.matches, index)
        origin = tab.view.nav_location(intended=True)
        tab.view.show_search_match(match)
        self._record_jump_if_moved(tab, origin)
        if tab is self.tab:
            self._sync_page_widgets(match.pno)
            self.chapters.set_current_page(match.pno)
            self.thumbnails.set_current_page(match.pno)
        self._show_find_status()

    @Slot(bool)
    def _on_search_updated(self, _finished: bool) -> None:
        tab = self._find_tab
        if tab is None or tab is not self.tab:
            return
        matches = self.search.matches
        origin = self._find_origin
        if origin is not None and matches:
            # The scan starts where the reader is and wraps, so the first hit at or
            # after that page is final the moment it exists; one before it only
            # turns up once everything after has been searched, and is then first.
            later = [index for index, match in enumerate(matches) if match.pno >= origin]
            self._select_match(later[0] if later else 0)
            return
        tab.view.set_search_matches(matches, self._current_match_index())
        self._show_find_status()

    def _show_find_status(self) -> None:
        matches = self.search.matches
        scanning = self.search.running
        if not self.find_bar.query.strip():
            self.find_bar.set_status("")
        elif not matches:
            if scanning:
                self.find_bar.set_status("Searching...")
            else:
                self.find_bar.set_status("No matches", failed=True)
        else:
            index = self._current_match_index()
            total = f"{len(matches)}{'+' if scanning else ''}"
            where = f"{index + 1} of {total}" if index >= 0 else f"{total} matches"
            self.find_bar.set_status(where)

    @Slot()
    def _on_find_closed(self) -> None:
        self.search.cancel()
        self._clear_find_hits()
        self._find_tab = None
        self._find_current = None
        self._find_origin = None
        view = self.view
        if view is not None:
            view.setFocus(Qt.FocusReason.OtherFocusReason)

    def _clear_find_hits(self) -> None:
        tab = self._find_tab
        if tab is not None and tab.doc is not None:
            tab.view.set_search_matches([])

    # -- session ------------------------------------------------------------

    def _save_session(self) -> None:
        """Remember which documents are open, so they come back next time."""
        paths = [str(tab.path) for tab in self.tabs.tabs() if tab.path is not None]
        self.store.set_setting("session", "\n".join(paths))
        self.store.set_setting("session_active", str(max(self.tabs.currentIndex(), 0)))
        groups = [
            {
                "name": group.name,
                "color": group.color,
                "collapsed": group.collapsed,
                "paths": [str(tab.path) for tab in self.tabs.members(group) if tab.path],
            }
            for group in self.tabs.groups
        ]
        self.store.set_setting("session_groups", json.dumps(groups))

    def restore_session(self) -> int:
        """Reopen the documents that were open when the window was last closed."""
        raw = self.store.get_setting("session", "") or ""
        # Read every setting up front: opening each tab writes the session back out,
        # which would otherwise move the remembered index out from under us.
        try:
            active = int(self.store.get_setting("session_active", "0") or 0)
        except ValueError:
            active = 0
        try:
            groups = json.loads(self.store.get_setting("session_groups", "[]") or "[]")
        except ValueError:
            groups = []
        wanted = [line for line in raw.splitlines() if line and Path(line).is_file()]
        for path in wanted:
            self.open_path(path, focus=False)
        if 0 <= active < self.tabs.count():
            self.tabs.setCurrentIndex(active)
        folded = []
        for saved in groups if isinstance(groups, list) else []:
            if not isinstance(saved, dict):
                continue
            found = [self.tabs.tab_at(self.tabs.find_path(Path(p))) for p in saved.get("paths", [])]
            members = [tab for tab in found if tab is not None and tab.group is None]
            if not members:
                continue
            group = self.tabs.new_group(
                members, name=str(saved.get("name", "")), color=saved.get("color")
            )
            if saved.get("collapsed"):
                folded.append(group)
        # Fold last, once every group is in place and the right tab is in front.
        for group in folded:
            self.tabs.set_collapsed(group, True)
        return self.tabs.count()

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

    def _on_chapters_ready(self, tab: DocumentTab, chapters: list, source: str) -> None:
        """A scan finished. Keep it on its own tab; show it if that tab is in front."""
        tab.chapters = chapters
        tab.chapters_source = source
        if tab is not self.tab:
            return
        self.chapters.set_chapters(chapters, source)
        self.chapters.set_current_page(tab.view.current_page)

    @Slot(int, float)
    def _on_chapter_activated(self, pno: int, y: float) -> None:
        tab = self.tab
        view = self.view
        if tab is None or view is None:
            return
        origin = view.nav_location(intended=True)
        view.goto_position(pno, None if y < 0 else y)
        self._record_jump_if_moved(tab, origin)
        self._sync_page_widgets(view.current_page)
        self.thumbnails.set_current_page(view.current_page)

    # -- annotations panel --------------------------------------------------

    def _build_annotations(self) -> None:
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.annotations)
        self.annotations.setMinimumWidth(220)
        self.resizeDocks([self.annotations], [280], Qt.Orientation.Horizontal)
        visible = (self.store.get_setting("annotations_visible", "0") or "0") == "1"
        self.annotations.setVisible(visible)
        self._suppress_sync = True
        self.act_annotations.setChecked(visible)
        self._suppress_sync = False

    @Slot(bool)
    def _on_annotations_toggled(self, checked: bool) -> None:
        if self._suppress_sync:
            return
        self.annotations.setVisible(checked)
        self.store.set_setting("annotations_visible", "1" if checked else "0")

    @Slot(bool)
    def _on_annotations_visibility(self, visible: bool) -> None:
        """Keep the toolbar toggle in step when the dock is closed by its own button."""
        if self._suppress_sync or (not visible and (self._closing or not self.isVisible())):
            return
        self._suppress_sync = True
        self.act_annotations.setChecked(visible)
        self._suppress_sync = False
        self.store.set_setting("annotations_visible", "1" if visible else "0")

    @Slot(int, int)
    def _on_annotation_activated(self, pno: int, xref: int) -> None:
        tab = self.tab
        view = self.view
        if tab is None or view is None:
            return
        view.put_down_text()
        if view.tool is not Tool.SELECT:
            self.act_select.setChecked(True)
        origin = view.nav_location(intended=True)
        annot = view.show_annot(pno, xref)
        if annot is not None:
            self._record_jump_if_moved(tab, origin)
            self._sync_page_widgets(pno)
            self.chapters.set_current_page(pno)
            self.thumbnails.set_current_page(pno)

    @Slot(int)
    def _on_annotation_page_activated(self, pno: int) -> None:
        tab = self.tab
        view = self.view
        if tab is None or view is None:
            return
        origin = view.nav_location(intended=True)
        view.goto_page(pno)
        self._record_jump_if_moved(tab, origin)
        self._sync_page_widgets(view.current_page)
        self.chapters.set_current_page(view.current_page)
        self.thumbnails.set_current_page(view.current_page)

    @Slot(int, int)
    def _on_annotation_edit_requested(self, pno: int, xref: int) -> None:
        self._on_annotation_activated(pno, xref)
        view = self.view
        if view is not None and isinstance(view.selected_annot, TextAnnot):
            view.edit_annot(view.selected_annot)

    # -- thumbnails panel & page organisation -------------------------------

    def _build_thumbnails(self) -> None:
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.thumbnails)
        self.thumbnails.setMinimumWidth(180)
        self.resizeDocks([self.thumbnails], [210], Qt.Orientation.Horizontal)
        visible = (self.store.get_setting("thumbnails_visible", "0") or "0") == "1"
        self.thumbnails.setVisible(visible)
        self._suppress_sync = True
        self.act_thumbnails.setChecked(visible)
        self._suppress_sync = False

    @Slot(bool)
    def _on_thumbnails_toggled(self, checked: bool) -> None:
        if self._suppress_sync:
            return
        self.thumbnails.setVisible(checked)
        self.store.set_setting("thumbnails_visible", "1" if checked else "0")

    @Slot(bool)
    def _on_thumbnails_visibility(self, visible: bool) -> None:
        """Keep the toolbar toggle in step when the dock is closed by its own button."""
        if self._suppress_sync or (not visible and (self._closing or not self.isVisible())):
            return
        self._suppress_sync = True
        self.act_thumbnails.setChecked(visible)
        self._suppress_sync = False
        self.store.set_setting("thumbnails_visible", "1" if visible else "0")

    @Slot(int)
    def _on_thumbnail_activated(self, pno: int) -> None:
        tab = self.tab
        view = self.view
        if tab is None or view is None:
            return
        origin = view.nav_location(intended=True)
        view.goto_page(pno)
        self._record_jump_if_moved(tab, origin)
        self._sync_page_widgets(view.current_page)
        self.chapters.set_current_page(view.current_page)

    def _after_structure_change(
        self,
        tab: DocumentTab,
        target_page: int,
        *,
        selected_pages: list[int] | None = None,
        status_message: str = "",
    ) -> None:
        """Synchronise canvas, zoom, page numbering, docks and dirty indicators after a page edit."""
        assert tab.doc is not None
        tab.undo_stack.clear()
        tab.nav_history.clear()
        tab.renderer.invalidate()
        tab.view.relayout(target_page=target_page, keep_selection=False)
        self._refresh_tab_title(tab)

        tab.chapters = []
        tab.chapters_source = "loading"
        tab.chapter_finder.start(tab.doc)
        self._schedule_autosave(tab)

        if tab is not self.tab:
            return

        count = tab.doc.page_count
        current = tab.view.current_page
        self._suppress_sync = True
        self.page_spin.setMaximum(max(1, count))
        self.page_total.setText(f" / {count}")
        self.page_spin.setValue(current + 1)
        self._suppress_sync = False

        self._on_zoom_changed(tab.view.zoom)
        self.chapters.set_loading()
        self.annotations.set_document(tab.doc)
        self.thumbnails.set_document(
            tab.doc,
            current_page=current,
            selected_pages=selected_pages if selected_pages is not None else [current],
        )
        if self.find_bar.isVisible() and self._find_tab is tab:
            self._run_search()
        self._update_title()
        self._update_enabled()
        if status_message:
            self.status_right.setText(status_message)

    def reorder_pages(self, new_order: list[int], tab: DocumentTab | None = None) -> bool:
        """Reorder all pages of ``tab`` according to ``new_order``."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return False
        tab.view.put_down_text()
        old_current = tab.view.current_page
        try:
            changed = tab.doc.reorder_pages(new_order)
        except (PdfError, ValueError) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return False
        if not changed:
            return False
        try:
            target = new_order.index(old_current)
        except ValueError:
            target = 0
        self._after_structure_change(
            tab, target, selected_pages=[target], status_message="Pages reordered"
        )
        return True

    def move_pages(
        self, pages: list[int], target_index: int, tab: DocumentTab | None = None
    ) -> bool:
        """Move ``pages`` to insertion gap ``target_index`` (``0..N``)."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return False
        tab.view.put_down_text()
        try:
            changed, new_indices = tab.doc.move_pages(pages, target_index)
        except (PdfError, ValueError) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return False
        if not changed:
            return False
        target = new_indices[0] if new_indices else 0
        noun = "page" if len(new_indices) == 1 else f"{len(new_indices)} pages"
        self._after_structure_change(
            tab,
            target,
            selected_pages=new_indices,
            status_message=f"Moved {noun}",
        )
        return True

    def insert_blank_page(
        self,
        index: int | None = None,
        width: float | None = None,
        height: float | None = None,
        tab: DocumentTab | None = None,
    ) -> int | None:
        """Insert a blank page at ``index`` (default: after current page)."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return None
        tab.view.put_down_text()
        if index is None:
            index = tab.view.current_page + 1 if tab.doc.page_count > 0 else 0
        try:
            pos = tab.doc.insert_blank_page(index=index, width=width, height=height)
        except (PdfError, ValueError) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return None
        self._after_structure_change(
            tab,
            pos,
            selected_pages=[pos],
            status_message=f"Inserted blank page at page {pos + 1}",
        )
        return pos

    def insert_pages_from_pdf(
        self,
        source: PdfDocument | str | Path,
        *,
        start_at: int | None = None,
        from_page: int = 0,
        to_page: int = -1,
        pages: list[int] | None = None,
        password: str | None = None,
        tab: DocumentTab | None = None,
    ) -> int:
        """Insert pages from ``source`` PDF into ``tab`` at ``start_at``."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return 0
        tab.view.put_down_text()
        if start_at is None:
            start_at = tab.view.current_page + 1 if tab.doc.page_count > 0 else 0
        try:
            pos, inserted = tab.doc.insert_pdf_pages(
                source,
                start_at=start_at,
                from_page=from_page,
                to_page=to_page,
                pages=pages,
                password=password,
            )
        except PdfPasswordRequired as exc:
            if isinstance(source, (str, Path)):
                initial_error = "Incorrect password. Please try again." if exc.wrong_password else None
                src_doc = self._open_protected(Path(source), initial_error=initial_error)
                if src_doc is None:
                    return 0
                try:
                    pos, inserted = tab.doc.insert_pdf_pages(
                        src_doc,
                        start_at=start_at,
                        from_page=from_page,
                        to_page=to_page,
                        pages=pages,
                    )
                except (PdfError, ValueError) as inner_exc:
                    QMessageBox.warning(self, APP_NAME, str(inner_exc))
                    return 0
                finally:
                    src_doc.close()
            else:
                QMessageBox.warning(self, APP_NAME, str(exc))
                return 0
        except (PdfError, ValueError) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return 0

        noun = "page" if inserted == 1 else "pages"
        selected = list(range(pos, pos + inserted))
        self._after_structure_change(
            tab,
            pos,
            selected_pages=selected,
            status_message=f"Inserted {inserted} {noun} at page {pos + 1}",
        )
        return inserted

    def delete_pages(self, pages: list[int], tab: DocumentTab | None = None) -> bool:
        """Delete the specified 0-based ``pages`` from ``tab``."""
        tab = tab or self.tab
        if tab is None or tab.doc is None or not pages:
            return False
        tab.view.put_down_text()
        old_current = tab.view.current_page
        try:
            deleted = tab.doc.delete_pages(pages)
        except (PdfError, ValueError) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return False
        if not deleted:
            return False
        deleted_set = set(deleted)
        new_count = tab.doc.page_count
        if old_current in deleted_set:
            target = min(deleted[0], new_count - 1)
        else:
            shift = sum(1 for p in deleted if p < old_current)
            target = max(0, min(old_current - shift, new_count - 1))
        noun = "page" if len(deleted) == 1 else "pages"
        self._after_structure_change(
            tab,
            target,
            selected_pages=[target],
            status_message=f"Deleted {len(deleted)} {noun}",
        )
        return True

    def extract_pages(
        self, pages: list[int], destination: str | Path, tab: DocumentTab | None = None
    ) -> int:
        """Extract ``pages`` from ``tab`` into a new PDF file without dirtying ``tab``."""
        tab = tab or self.tab
        if tab is None or tab.doc is None or not pages:
            return 0
        tab.view.put_down_text()
        target = Path(destination).expanduser()
        try:
            written = tab.doc.extract_pages(pages, target)
        except (PdfError, ValueError) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return 0
        noun = "page" if written == 1 else "pages"
        if tab is self.tab:
            self.status_right.setText(f"Extracted {written} {noun} to {target.name}")
        return written

    @Slot(list, int)
    def _on_thumbnails_moved(self, pages: list, target_index: int) -> None:
        self.move_pages([int(p) for p in pages], int(target_index))

    @Slot(int)
    def _on_insert_blank_at(self, insert_index: int) -> None:
        self.insert_blank_page(index=int(insert_index))

    @Slot(int)
    def _on_insert_blank_dialog(self, anchor_page: int) -> None:
        doc = self.doc
        if doc is None:
            return
        dialog = InsertBlankPageDialog(doc.page_count, anchor_page, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        width, height = dialog.page_dimensions()
        self.insert_blank_page(index=dialog.insert_index(), width=width, height=height)

    @Slot(int)
    def _on_insert_pdf_dialog(self, default_insert_index: int) -> None:
        tab = self.tab
        if tab is None or tab.doc is None:
            return
        start = self.store.get_setting("last_dir") or str(Path.home())
        path_str, _filter = QFileDialog.getOpenFileName(
            self, "Insert pages from PDF", start, "PDF documents (*.pdf);;All files (*)"
        )
        if not path_str:
            return
        source_path = Path(path_str)
        self.store.set_setting("last_dir", str(source_path.parent))
        try:
            src_doc = PdfDocument(source_path)
        except PdfPasswordRequired as exc:
            initial_error = "Incorrect password. Please try again." if exc.wrong_password else None
            src_doc = self._open_protected(source_path, initial_error=initial_error)
            if src_doc is None:
                return
        except PdfError as exc:
            QMessageBox.critical(self, APP_NAME, f"Could not open {source_path.name}:\n{exc}")
            return

        try:
            anchor = self.thumbnails.current_page
            dialog = InsertPdfPagesDialog(
                source_path.name,
                src_doc.page_count,
                tab.doc.page_count,
                anchor,
                default_insert_index=default_insert_index,
                parent=self,
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            self.insert_pages_from_pdf(
                src_doc,
                start_at=dialog.insert_index(),
                pages=dialog.selected_pages(),
                tab=tab,
            )
        finally:
            src_doc.close()

    @Slot(list)
    def _on_thumbnails_delete(self, pages: list) -> None:
        self.delete_pages([int(p) for p in pages])

    @Slot(list)
    def _on_thumbnails_extract(self, pages: list) -> None:
        tab = self.tab
        if tab is None or tab.doc is None or not pages:
            return
        base_dir = (
            tab.doc.path.parent
            if tab.doc.path is not None
            else Path(self.store.get_setting("last_dir") or str(Path.home()))
        )
        stem = tab.doc.path.stem if tab.doc.path is not None else "extracted"
        suggested = str(base_dir / f"{stem}-pages.pdf")
        path, _filter = QFileDialog.getSaveFileName(
            self, "Extract pages to PDF", suggested, "PDF documents (*.pdf)"
        )
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        self.store.set_setting("last_dir", str(Path(path).parent))
        self.extract_pages([int(p) for p in pages], path, tab=tab)

    @Slot(list, int)
    def _on_thumbnails_rotate(self, pages: list, delta: int) -> None:
        if self.doc is None or self.view is None or self.undo_stack is None or not pages:
            return
        self.view.put_down_text()
        label = "Rotate page right" if delta > 0 else "Rotate page left"
        rotated = 0
        for pno in sorted({int(p) for p in pages}):
            if not (0 <= pno < self.doc.page_count):
                continue
            before = self.doc.page_rotation(pno)
            after = (before + delta) % 360
            if after != before:
                self.undo_stack.push(
                    RotatePage(doc=self.doc, pno=pno, before=before, after=after, label=label)
                )
                rotated += 1
        if rotated:
            noun = "page" if rotated == 1 else "pages"
            self.status_right.setText(f"Rotated {rotated} {noun}")

    @Slot(list, int)
    def _on_thumbnails_external_drop(self, paths: list, target_gap: int) -> None:
        tab = self.tab
        if tab is None or tab.doc is None or not paths:
            return
        cursor = max(0, min(int(target_gap), tab.doc.page_count))
        for raw_path in paths:
            added = self.insert_pages_from_pdf(Path(raw_path), start_at=cursor, tab=tab)
            cursor += added

    @Slot(object)
    def _on_link_hovered(self, link: PdfLink | None) -> None:
        if link is not None and link.preview_text:
            if self._link_hover_preview is None:
                self._status_before_link = self.status_right.text()
            self._link_hover_preview = link.preview_text
            self.status_right.setText(self._link_hover_preview)
            return
        if self._link_hover_preview is not None:
            if self.status_right.text() == self._link_hover_preview:
                self.status_right.setText(self._status_before_link)
            self._link_hover_preview = None
            self._status_before_link = ""

    @Slot(object)
    def _on_link_activated(self, link: PdfLink) -> None:
        tab = self.tab
        view = self.view
        if tab is None or view is None or link is None:
            return
        self._link_hover_preview = None
        self._status_before_link = ""
        if link.kind == "internal" and link.target_page is not None:
            origin = view.nav_location(intended=True)
            view.goto_position(link.target_page, link.target_y, smooth=True)
            self._record_jump_if_moved(tab, origin)
            self._sync_page_widgets(link.target_page)
            self.chapters.set_current_page(link.target_page)
            self.thumbnails.set_current_page(link.target_page)
            self.status_right.setText(f"Jumped to page {link.target_page + 1}")
        elif link.kind == "external" and link.uri:
            url = QUrl(link.uri)
            if not url.isValid() or not url.scheme():
                return
            if self._open_external_url(url):
                self.status_right.setText(f"Opened {link.uri}")
            else:
                self.status_right.setText(f"Could not open {link.uri}")

    def _open_external_url(self, url: QUrl) -> bool:
        return QDesktopServices.openUrl(url)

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
        self.tabs.set_colors(colors)
        for tab in self.tabs.tabs():
            tab.apply_colors(colors)
            tab.renderer.invalidate()
            tab.view.viewport().update()
        self.store.set_setting("theme", name)
        self._theme = name
        self._suppress_sync = True
        self.act_theme.setChecked(name == "light")
        self.act_theme.setText("Dark theme" if name == "light" else "Light theme")
        self._suppress_sync = False
        self.ribbon.set_theme(name)
        self.thumbnails.apply_theme(name, colors)
        theme_icon_name = "theme_dark" if name == "light" else "theme_light"
        self.act_theme.setIcon(tool_icon(theme_icon_name, name, size=20))
        self.recent_menu.setIcon(tool_icon("recent", name, size=16))
        self.print_menu.setIcon(tool_icon("print", name, size=16))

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
        view = self.view
        if view is not None:
            view.set_text_style(size, color, family)
        self.store.set_setting("text_font", family)
        self.store.set_setting("text_size", str(int(size)))
        self.store.set_setting("text_color", color)
        self._restyle_selection(size, color, family)

    def _restyle_selection(self, size: float, color: str, family: str) -> None:
        """Apply a toolbar style change to the selected box, if there is one."""
        if self.view is None or self.doc is None:
            return
        annot = self.view.selected_annot
        if not isinstance(annot, TextAnnot):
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
        if self._suppress_sync:
            return
        color = self.highlight_color_button.color()
        view = self.view
        if view is not None:
            view.set_highlight_color(color)
        self.store.set_setting("highlight_color", color)
        self._recolor_selection("Highlight", color)

    @Slot()
    def _push_strikethrough_style(self) -> None:
        if self._suppress_sync:
            return
        color = self.strikethrough_color_button.color()
        view = self.view
        if view is not None:
            view.set_strikethrough_color(color)
        self.store.set_setting("strikethrough_color", color)
        self._recolor_selection("StrikeOut", color)

    @Slot()
    def _push_underline_style(self) -> None:
        if self._suppress_sync:
            return
        color = self.underline_color_button.color()
        view = self.view
        if view is not None:
            view.set_underline_color(color)
        self.store.set_setting("underline_color", color)
        self._recolor_selection("Underline", color)

    @Slot()
    def _push_squiggly_style(self) -> None:
        if self._suppress_sync:
            return
        color = self.squiggly_color_button.color()
        view = self.view
        if view is not None:
            view.set_squiggly_color(color)
        self.store.set_setting("squiggly_color", color)
        self._recolor_selection("Squiggly", color)

    @Slot()
    def _push_redact_style(self) -> None:
        if self._suppress_sync:
            return
        color = self.redact_color_button.color()
        view = self.view
        if view is not None:
            view.set_redact_color(color)
        self.store.set_setting("redact_color", color)
        if view is None or self.doc is None or self.undo_stack is None:
            return
        annot = view.selected_annot
        if not isinstance(annot, RedactAnnot):
            return
        rgb = to_pdf_rgb(color)
        if max(abs(a - b) for a, b in zip(annot.fill_color, rgb)) < 0.004:
            return
        self.undo_stack.push(
            UpdateRedaction(
                doc=self.doc,
                ref=self.undo_stack.refs.ref_for(annot.pno, annot.xref),
                before={"fill_color": annot.fill_color},
                after={"fill_color": rgb},
                label="Recolor redaction",
            )
        )
        view.select_xref(annot.pno, annot.xref)
        self.status_right.setText("Redaction fill colour updated")

    def _recolor_selection(self, kind: str, color: str) -> None:
        """Apply a toolbar swatch change to a selected text-markup annotation."""
        if self.view is None or self.doc is None or self.undo_stack is None:
            return
        annot = self.view.selected_annot
        if not isinstance(annot, MarkupAnnot) or annot.kind != kind:
            return
        rgb = to_pdf_rgb(color)
        if max(abs(a - b) for a, b in zip(annot.color, rgb)) < 0.004:
            return
        names = {
            "StrikeOut": ("Recolor strikethrough", "Strikethrough"),
            "Underline": ("Recolor underline", "Underline"),
            "Squiggly": ("Recolor squiggly", "Squiggly"),
        }
        label, kind_name = names.get(kind, ("Recolor highlight", "Highlight"))
        self.undo_stack.push(
            UpdateMarkup(
                doc=self.doc,
                ref=self.undo_stack.refs.ref_for(annot.pno, annot.xref),
                before=annot.color,
                after=rgb,
                label=label,
            )
        )
        self.view.select_xref(annot.pno, annot.xref)
        self.status_right.setText(f"{kind_name} colour updated")

    @Slot()
    def clear_tool(self) -> None:
        """Fall back to the select tool (Escape, or after placing a text box)."""
        self.act_select.setChecked(True)

    @Slot(bool)
    def _on_tool_toggled(self, _checked: bool) -> None:
        checked = self.tool_group.checkedAction()
        active_action = checked if checked in self._tool_infos else self.act_select
        self.ribbon.hover_readout.set_active_tool(self._tool_infos[active_action])
        view = self.view
        if view is None:
            return
        if checked is self.act_text_select:
            view.set_tool(Tool.TEXT_SELECT)
            self.status_right.setText(
                "Select text tool: drag to copy text without editing (multi-column aware)"
            )
        elif checked is self.act_hand:
            view.set_tool(Tool.HAND)
            self.status_right.setText("Hand tool: drag to pan pages without editing")
        elif checked is self.act_text:
            view.set_tool(Tool.TEXT)
            self.status_right.setText("Text tool: click a page to place a text box")
        elif checked is self.act_edit_text:
            view.set_tool(Tool.PAGE_TEXT)
            self.status_right.setText(
                "Edit text tool: click a paragraph to rewrite the PDF's own words"
            )
        elif checked is self.act_highlight:
            view.set_tool(Tool.HIGHLIGHT)
            self.status_right.setText("Highlight tool: drag across text to highlight")
        elif checked in (self.act_strikethrough, getattr(self, "act_strikeout", None)):
            view.set_tool(Tool.STRIKETHROUGH)
            self.status_right.setText("Strikethrough tool: drag across text to strike it out")
        elif self.suite.tool_for(checked) is not None:
            view.set_tool(self.suite.tool_for(checked))
            self.status_right.setText(self.suite.tool_hint(checked))
        elif checked is self.act_underline:
            view.set_tool(Tool.UNDERLINE)
            self.status_right.setText("Underline tool: drag across text to underline")
        elif checked is self.act_squiggly:
            view.set_tool(Tool.SQUIGGLY)
            self.status_right.setText("Squiggly tool: drag across text for a wavy underline")
        elif checked is self.act_redact:
            view.set_tool(Tool.REDACT)
            self.status_right.setText(
                "Redaction tool: drag across text or drag an area (Shift for rectangle) to mark for removal"
            )
        else:
            view.set_tool(Tool.SELECT)
            self.status_right.setText("")

    def _on_text_committed(
        self,
        pno: int,
        rect: QRectF,
        text: str,
        fontsize: float,
        color: str,
        fontname: str,
        tab: DocumentTab | None = None,
    ) -> None:
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return
        box = pymupdf.Rect(rect.left(), rect.top(), rect.right(), rect.bottom())
        # MuPDF lets overflowing FreeText spill out of its rectangle rather than
        # clipping, so the box is always grown to hold the wrapped text.
        box = tab.doc.fit_text_rect(box, text, float(fontsize), fontname)
        ref = AnnotRef(pno)
        tab.undo_stack.push(
            AddFreeText(
                doc=tab.doc,
                ref=ref,
                rect=box,
                text=text,
                fontsize=float(fontsize),
                color=to_pdf_rgb(color),
                fontname=fontname,
            )
        )
        # Drop back to the select tool with the new box selected, so it can be
        # positioned straight away - unless the box was put down by picking up
        # another tool, which stays picked up.
        if tab is self.tab and self.tool_group.checkedAction() is self.act_text:
            self.clear_tool()
        if ref.xref is not None:
            tab.view.select_xref(pno, ref.xref)
        if tab is self.tab:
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

    @Slot(int, list)
    def _on_strikethrough_requested(self, pno: int, rects: list) -> None:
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
            AddStrikethrough(
                doc=self.doc,
                ref=AnnotRef(pno),
                rects=boxes,
                color=to_pdf_rgb(self.strikethrough_color_button.color()),
            )
        )
        lines = "line" if len(boxes) == 1 else "lines"
        self.status_right.setText(f"Struck through {len(boxes)} {lines} on page {pno + 1}")

    @Slot(int, list)
    def _on_underline_requested(self, pno: int, rects: list) -> None:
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
            AddUnderline(
                doc=self.doc,
                ref=AnnotRef(pno),
                rects=boxes,
                color=to_pdf_rgb(self.underline_color_button.color()),
            )
        )
        lines = "line" if len(boxes) == 1 else "lines"
        self.status_right.setText(f"Underlined {len(boxes)} {lines} on page {pno + 1}")

    @Slot(int, list)
    def _on_squiggly_requested(self, pno: int, rects: list) -> None:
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
            AddSquiggly(
                doc=self.doc,
                ref=AnnotRef(pno),
                rects=boxes,
                color=to_pdf_rgb(self.squiggly_color_button.color()),
            )
        )
        lines = "line" if len(boxes) == 1 else "lines"
        self.status_right.setText(f"Squiggly-underlined {len(boxes)} {lines} on page {pno + 1}")

    @Slot(int, list)
    def _on_redaction_requested(self, pno: int, rects: list) -> None:
        if self.doc is None or self.undo_stack is None or not rects:
            return
        boxes = [
            pymupdf.Rect(r.left(), r.top(), r.right(), r.bottom())
            for r in rects
            if r.width() >= 2.0 and r.height() >= 2.0
        ]
        if not boxes:
            return
        refs = [AnnotRef(pno) for _ in boxes]
        self.undo_stack.push(
            AddRedaction(
                doc=self.doc,
                pno=pno,
                refs=refs,
                rects=boxes,
                fill_color=to_pdf_rgb(self.redact_color_button.color()),
            )
        )
        pending = self.doc.pending_redaction_count()
        noun = "area" if len(boxes) == 1 else "areas"
        total_noun = "mark" if pending == 1 else "marks"
        self.status_right.setText(
            f"Marked {len(boxes)} {noun} for redaction on page {pno + 1} "
            f"({pending} pending {total_noun} - click Apply Redactions to commit permanently)"
        )

    def _confirm_apply_redactions(self, count: int, pages: list[int]) -> bool:
        """Ask the user to confirm permanent, irreversible redaction."""
        mark_noun = "redaction" if count == 1 else "redactions"
        page_noun = "page" if len(pages) == 1 else "pages"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(f"{APP_NAME} - Apply Redactions")
        box.setText(
            f"Permanently apply {count} {mark_noun} on {len(pages)} {page_noun}?"
        )
        box.setInformativeText(
            "Applying redactions permanently strips the underlying PDF text, images, "
            "and graphics from the marked regions. This operation cannot be undone "
            "and clears the undo history."
        )
        apply_btn = box.addButton(
            "Apply redactions", QMessageBox.ButtonRole.DestructiveRole
        )
        cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel_btn)
        box.exec()
        return box.clickedButton() is apply_btn

    def apply_redactions(
        self,
        *,
        confirm: bool = True,
        tab: DocumentTab | None = None,
    ) -> bool:
        """Permanently apply all pending redaction marks in ``tab`` after confirmation."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return False
        self._commit_tab_editor(tab)
        pages = tab.doc.pages_with_redactions()
        count = tab.doc.pending_redaction_count()
        if count == 0 or not pages:
            if tab is self.tab:
                self.status_right.setText("No pending redactions to apply")
            return False
        if confirm and not self._confirm_apply_redactions(count, pages):
            if tab is self.tab:
                self.status_right.setText("Redaction cancelled - pending marks kept")
            return False

        applied, affected_pages = tab.doc.apply_redactions(pages)
        if applied == 0:
            return False

        # Permanent redaction cannot be undone; discard any pre-redaction history.
        tab.undo_stack.clear()
        tab.view.clear_selection()
        tab.view.clear_text_selection()
        tab.renderer.invalidate()
        for pno in affected_pages:
            tab.view.invalidate_page(pno)
        self._refresh_tab_title(tab)
        self._schedule_autosave(tab)

        if tab is self.tab:
            for pno in affected_pages:
                self.annotations.refresh_page(tab.doc, pno)
                self.thumbnails.refresh_page(tab.doc, pno)
            self.annotations.select_annotation(-1, -1)
            if self.find_bar.isVisible() and self._find_tab is tab:
                for pno in affected_pages:
                    self.search.refresh_page(pno)
            self._update_title()
            self._update_enabled()
            mark_noun = "redaction" if applied == 1 else "redactions"
            page_noun = "page" if len(affected_pages) == 1 else "pages"
            self.status_right.setText(
                f"Applied {applied} {mark_noun} permanently across {len(affected_pages)} "
                f"{page_noun} - save the document to write changes"
            )
        return True

    @Slot()
    def copy_selection(self) -> None:
        """Copy the selected page text (or focused input text) to the clipboard."""
        focus = QApplication.focusWidget()
        if focus is not None and focus is not self.view and hasattr(focus, "copy"):
            focus.copy()
            return
        view = self.view
        if view is None:
            return
        if view.copy_selected_text():
            self.status_right.setText("Copied text to clipboard")

    @Slot(str)
    def _on_text_selection_changed(self, text: str) -> None:
        has_text = bool(text)
        view = self.view
        self.act_copy.setEnabled(
            has_text and view is not None and not view.text_editor_active
        )
        if has_text:
            self.status_right.setText("Text selected - press Ctrl+C to copy, Esc to clear")
        elif self.status_right.text().startswith(("Text selected", "Copied text")):
            self.status_right.setText("")

    @Slot(int, int)
    def _on_selection_changed(self, pno: int, xref: int) -> None:
        """Mirror the selected annotation's styling into the annotation toolbar."""
        selected = pno >= 0 and xref >= 0
        annot = self.view.selected_annot if selected and self.view is not None else None
        is_text = isinstance(annot, TextAnnot)
        is_redact = isinstance(annot, RedactAnnot)
        is_markup = isinstance(annot, MarkupAnnot)
        self.act_delete.setEnabled(annot is not None)
        self.act_edit_box.setEnabled(is_text)
        if annot is None:
            self.annotations.select_annotation(-1, -1)
            self.status_right.setText("")
            return
        self.annotations.select_annotation(annot.pno, annot.xref)
        self._suppress_sync = True
        if is_text:
            self.font_box.setCurrentText(annot.font_label)
            self.size_spin.setValue(annot.fontsize)
            self.text_color_button.set_color(QColor.fromRgbF(*annot.color).name())
            self._suppress_sync = False
            self.status_right.setText(
                "Text box selected - drag to move, handles to resize, double-click to edit"
            )
            return
        if is_redact:
            self.redact_color_button.set_color(QColor.fromRgbF(*annot.fill_color).name())
            self._suppress_sync = False
            self.status_right.setText(
                "Pending redaction selected - drag to adjust, pick a fill colour, or press Del to remove"
            )
            return
        if is_markup:
            hex_color = QColor.fromRgbF(*annot.color).name()
            if annot.kind == "StrikeOut":
                self.strikethrough_color_button.set_color(hex_color)
                kind_label = "Strikethrough"
            elif annot.kind == "Underline":
                self.underline_color_button.set_color(hex_color)
                kind_label = "Underline"
            elif annot.kind == "Squiggly":
                self.squiggly_color_button.set_color(hex_color)
                kind_label = "Squiggly"
            else:
                self.highlight_color_button.set_color(hex_color)
                kind_label = "Highlight"
            self._suppress_sync = False
            self.status_right.setText(
                f"{kind_label} selected - pick a colour swatch to recolor, or press Del to delete"
            )
            return
        self._suppress_sync = False

    def _on_page_text_changed(
        self, pno: int, block, text, tab: DocumentTab | None = None
    ) -> None:
        """Commit an edit to the page's own text (plain, or styled runs)."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return
        command = ReplacePageText(doc=tab.doc, pno=pno, block=block, text=text)
        tab.undo_stack.push(command)
        if tab is not self.tab:
            return
        if command.after is None:
            self.status_right.setText("Nothing changed")
            return
        message = (
            f"Rewrote a paragraph on page {pno + 1} {_font_story(tab.doc.edit_fonts(block, text))}"
        )
        if command.lines_added:
            # Nothing below the paragraph moves, so say so rather than let the reader
            # discover it.
            lines = "line" if command.lines_added == 1 else "lines"
            message += f" - it grew by {command.lines_added} {lines}"
        self.status_right.setText(message)

    def _on_tab_editing_changed(self, tab: DocumentTab, editing: bool) -> None:
        if editing:
            tab.autosave_timer.stop()
        else:
            self._schedule_autosave(tab)
        if tab is self.tab:
            self._on_editing_changed(editing)

    @Slot(bool)
    def _on_editing_changed(self, editing: bool) -> None:
        """The editor has no chrome of its own, so the hint lives in the status bar."""
        if editing:
            if self.view is not None and self.view.editing_page_text:
                hint = "click away or Ctrl+Enter to keep, Esc to discard"
            else:
                hint = "click away, Esc or Ctrl+Enter to keep"
            self.status_right.setText(f"Editing in place - {hint}")
        elif self.status_right.text().startswith("Editing in place"):
            self.status_right.setText("")
        self._update_enabled()

    @Slot(bool)
    def _on_uncommitted_edit_changed(self, _dirty: bool) -> None:
        self._update_enabled()

    def _on_tab_form_editing_changed(self, tab: DocumentTab, editing: bool) -> None:
        if editing:
            tab.autosave_timer.stop()
        else:
            self._schedule_autosave(tab)
        if tab is self.tab:
            self._on_form_editing_changed(editing)

    @Slot(bool)
    def _on_form_editing_changed(self, editing: bool) -> None:
        """Show a status-bar hint while an interactive PDF form editor is open."""
        if editing:
            editor = self.view.form_editor if self.view is not None else None
            if editor is not None and editor.field.multiline:
                hint = "Ctrl+Enter or click away to apply, Tab for next field, Esc to cancel"
            else:
                hint = "Enter or click away to apply, Tab for next field, Esc to cancel"
            self.status_right.setText(f"Editing form field - {hint}")
        elif self.status_right.text().startswith("Editing form field"):
            self.status_right.setText("")
        self._update_enabled()

    def _on_form_field_changed(
        self,
        pno: int,
        xref: int,
        before: str,
        after: str,
        before_target: tuple[int, int] | None = None,
        tab: DocumentTab | None = None,
    ) -> None:
        """Record an interactive PDF form field edit on the tab's undo stack."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return
        if before == after and before_target is None:
            return
        field = tab.doc.find_form_field(pno, xref)
        if field is None or field.read_only:
            return
        labels = {
            "checkbox": "Toggle checkbox",
            "radio": "Select radio option",
            "combobox": "Select dropdown option",
            "listbox": "Select list option",
        }
        label = labels.get(field.kind, "Edit form field")
        tab.undo_stack.push(
            UpdateFormField(
                doc=tab.doc,
                pno=pno,
                xref=xref,
                before=before,
                after=after,
                before_target=before_target,
                label=label,
            )
        )
        if tab is self.tab:
            name = field.label or field.name
            self.status_right.setText(
                f"Updated form field '{name}'" if name else "Form field updated"
            )

    def _on_xfa_field_changed(
        self,
        data_path: tuple[tuple[str, int], ...],
        before: str,
        after: str,
        label: str,
        tab: DocumentTab | None = None,
    ) -> None:
        """Record an XFA form field edit on the tab's undo stack."""
        tab = tab or self.tab
        if tab is None or tab.doc is None or before == after:
            return
        tab.undo_stack.push(
            UpdateXfaField(
                doc=tab.doc,
                data_path=data_path,
                before=before,
                after=after,
                label=f"Edit '{label}'" if label else "Edit XFA field",
            )
        )
        self.tabs.refresh_title(tab)
        self._schedule_autosave(tab)
        if tab is self.tab:
            self._update_title()
            self._update_enabled()
            self.status_right.setText(
                f"Updated XFA field '{label}'" if label else "XFA field updated"
            )

    def _on_xfa_structure_changed(
        self, message: str, tab: DocumentTab | None = None
    ) -> None:
        """Refresh window dirty/autosave state after structural XFA edits."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return
        self.tabs.refresh_title(tab)
        self._schedule_autosave(tab)
        if tab is self.tab:
            self._update_title()
            self._update_enabled()
            if message:
                self.status_right.setText(message)

    @Slot(int, int, QRectF, QRectF)
    def _on_annot_geometry_changed(
        self, pno: int, xref: int, old: QRectF, new: QRectF
    ) -> None:
        if self.doc is None or self.undo_stack is None:
            return
        redact = self.doc.find_redact_annot(pno, xref)
        if redact is not None:
            target = pymupdf.Rect(new.left(), new.top(), new.right(), new.bottom())
            moved = (
                abs(new.width() - old.width()) < 0.01
                and abs(new.height() - old.height()) < 0.01
            )
            self.undo_stack.push(
                UpdateRedaction(
                    doc=self.doc,
                    ref=self.undo_stack.refs.ref_for(pno, xref),
                    before={
                        "rect": pymupdf.Rect(
                            old.left(), old.top(), old.right(), old.bottom()
                        )
                    },
                    after={"rect": target},
                    label="Move redaction" if moved else "Resize redaction",
                )
            )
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

    def _on_annot_text_changed(
        self, pno: int, xref: int, text: str, tab: DocumentTab | None = None
    ) -> None:
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return
        annot = tab.doc.find_text_annot(pno, xref)
        if annot is None or text == annot.text:
            return
        # Editing the content re-fits the box to it, in both directions.
        fitted = tab.doc.fit_text_rect(
            annot.rect, text, annot.fontsize, annot.fontname, grow_only=False
        )
        tab.undo_stack.push(
            UpdateFreeText(
                doc=tab.doc,
                ref=tab.undo_stack.refs.ref_for(pno, xref),
                before={"text": annot.text, "rect": annot.rect},
                after={"text": text, "rect": fitted},
            )
        )
        tab.view.select_xref(pno, xref)
        if tab is self.tab:
            self.status_right.setText("Text box updated")

    @Slot(int, int)
    def _on_annot_delete_requested(self, pno: int, xref: int) -> None:
        if self.doc is None or self.undo_stack is None:
            return
        if self.view is not None and self.view.text_editor_active:
            self.view.put_down_text()
        text_snapshot = self.doc.find_text_annot(pno, xref)
        if text_snapshot is not None:
            self.view.clear_selection()
            self.undo_stack.push(
                DeleteFreeText(
                    doc=self.doc,
                    ref=self.undo_stack.refs.ref_for(pno, xref),
                    snapshot=text_snapshot,
                )
            )
            self.status_right.setText("Text box deleted")
            return
        redact_snapshot = self.doc.find_redact_annot(pno, xref)
        if redact_snapshot is not None:
            self.view.clear_selection()
            self.undo_stack.push(
                DeleteRedaction(
                    doc=self.doc,
                    ref=self.undo_stack.refs.ref_for(pno, xref),
                    snapshot=redact_snapshot,
                )
            )
            self.status_right.setText("Pending redaction deleted")
            return
        markup_snapshot = self.doc.find_markup_annot(pno, xref)
        if markup_snapshot is None:
            return
        self.view.clear_selection()
        kind_names = {
            "StrikeOut": ("Delete strikethrough", "Strikethrough deleted"),
            "Underline": ("Delete underline", "Underline deleted"),
            "Squiggly": ("Delete squiggly", "Squiggly deleted"),
        }
        del_label, status_msg = kind_names.get(
            markup_snapshot.kind, ("Delete highlight", "Highlight deleted")
        )
        self.undo_stack.push(
            DeleteMarkup(
                doc=self.doc,
                ref=self.undo_stack.refs.ref_for(pno, xref),
                snapshot=markup_snapshot,
                label=del_label,
            )
        )
        self.status_right.setText(status_msg)

    # -- canvas context menus -----------------------------------------------

    def recolor_annotation(self, pno: int, xref: int, color: str) -> bool:
        """Change the colour of a text box or markup annotation with undo support."""
        if self.doc is None or self.undo_stack is None or self.view is None:
            return False
        qcol = QColor(color)
        if not qcol.isValid():
            return False
        hex_color = qcol.name()
        annot = (
            self.doc.find_text_annot(pno, xref)
            or self.doc.find_redact_annot(pno, xref)
            or self.doc.find_markup_annot(pno, xref)
        )
        if annot is None:
            return False
        rgb = to_pdf_rgb(hex_color)
        if max(abs(a - b) for a, b in zip(annot.color, rgb)) < 0.004:
            return False
        if isinstance(annot, TextAnnot):
            self.undo_stack.push(
                UpdateFreeText(
                    doc=self.doc,
                    ref=self.undo_stack.refs.ref_for(annot.pno, annot.xref),
                    before={"color": annot.color},
                    after={"color": rgb},
                    label="Recolor text box",
                )
            )
            self._suppress_sync = True
            self.text_color_button.set_color(hex_color)
            self._suppress_sync = False
            self.view.select_xref(annot.pno, annot.xref)
            self.status_right.setText("Text box colour updated")
            return True
        if isinstance(annot, RedactAnnot):
            self.undo_stack.push(
                UpdateRedaction(
                    doc=self.doc,
                    ref=self.undo_stack.refs.ref_for(annot.pno, annot.xref),
                    before={"fill_color": annot.fill_color},
                    after={"fill_color": rgb},
                    label="Recolor redaction",
                )
            )
            self._suppress_sync = True
            self.redact_color_button.set_color(hex_color)
            self._suppress_sync = False
            self.view.select_xref(annot.pno, annot.xref)
            self.status_right.setText("Redaction fill colour updated")
            return True
        if isinstance(annot, MarkupAnnot):
            names = {
                "StrikeOut": ("Recolor strikethrough", "Strikethrough", self.strikethrough_color_button),
                "Underline": ("Recolor underline", "Underline", self.underline_color_button),
                "Squiggly": ("Recolor squiggly", "Squiggly", self.squiggly_color_button),
            }
            label, kind_name, button = names.get(
                annot.kind, ("Recolor highlight", "Highlight", self.highlight_color_button)
            )
            self.undo_stack.push(
                UpdateMarkup(
                    doc=self.doc,
                    ref=self.undo_stack.refs.ref_for(annot.pno, annot.xref),
                    before=annot.color,
                    after=rgb,
                    label=label,
                )
            )
            self._suppress_sync = True
            button.set_color(hex_color)
            self._suppress_sync = False
            self.view.select_xref(annot.pno, annot.xref)
            self.status_right.setText(f"{kind_name} colour updated")
            return True
        return False

    def _pick_custom_annot_color(self, pno: int, xref: int, initial_hex: str) -> None:
        chosen = QColorDialog.getColor(QColor(initial_hex), self, "Choose colour")
        if chosen.isValid():
            self.recolor_annotation(pno, xref, chosen.name())

    def _apply_text_selection_markup(
        self, kind: str, pno: int, rects: list[QRectF]
    ) -> None:
        handlers = {
            "Highlight": self._on_highlight_requested,
            "Underline": self._on_underline_requested,
            "StrikeOut": self._on_strikethrough_requested,
            "Squiggly": self._on_squiggly_requested,
            "Redact": self._on_redaction_requested,
        }
        handler = handlers.get(kind)
        if handler is None or not rects:
            return
        handler(pno, rects)
        if self.view is not None:
            self.view.clear_text_selection()

    def _insert_text_box_at(self, pno: int, viewport_pos: QPoint) -> None:
        view = self.view
        if view is None or not (0 <= pno < len(view._items)):
            return
        if view.tool not in (Tool.SELECT, Tool.TEXT):
            self.clear_tool()
        view.begin_text(view._items[pno], viewport_pos)

    def canvas_context_menu(self, viewport_pos: QPoint) -> QMenu | None:
        """Build the context-sensitive right-click menu for ``viewport_pos``."""
        view = self.view
        if view is None or self.doc is None:
            return None
        ctx: CanvasContext | None = view.context_at(viewport_pos)
        if ctx is None:
            return None

        menu = QMenu(self)
        menu.setObjectName("canvasContextMenu")

        if ctx.kind == "text_selection":
            rects = list(ctx.selection_rects)
            menu.addAction("Copy").triggered.connect(self.copy_selection)
            menu.addSeparator()
            menu.addAction(
                swatch_icon(self.highlight_color_button.color(), 14), "Highlight"
            ).triggered.connect(
                lambda _checked=False, p=ctx.pno, r=rects: self._apply_text_selection_markup(
                    "Highlight", p, r
                )
            )
            menu.addAction(
                swatch_icon(self.underline_color_button.color(), 14), "Underline"
            ).triggered.connect(
                lambda _checked=False, p=ctx.pno, r=rects: self._apply_text_selection_markup(
                    "Underline", p, r
                )
            )
            menu.addAction(
                swatch_icon(self.strikethrough_color_button.color(), 14), "Strikethrough"
            ).triggered.connect(
                lambda _checked=False, p=ctx.pno, r=rects: self._apply_text_selection_markup(
                    "StrikeOut", p, r
                )
            )
            menu.addAction(
                swatch_icon(self.squiggly_color_button.color(), 14), "Squiggly"
            ).triggered.connect(
                lambda _checked=False, p=ctx.pno, r=rects: self._apply_text_selection_markup(
                    "Squiggly", p, r
                )
            )
            menu.addAction(
                swatch_icon(self.redact_color_button.color(), 14), "Mark for redaction"
            ).triggered.connect(
                lambda _checked=False, p=ctx.pno, r=rects: self._apply_text_selection_markup(
                    "Redact", p, r
                )
            )
            menu.addSeparator()
            menu.addAction("Clear selection").triggered.connect(view.clear_text_selection)
            return menu

        if ctx.kind == "annotation" and ctx.annot is not None:
            annot = ctx.annot
            if view.selected_annot != annot:
                view.select_annot(annot)
            if isinstance(annot, TextAnnot):
                menu.addAction("Edit text box").triggered.connect(
                    lambda _checked=False, a=annot, pt=ctx.page_point: view.edit_annot(
                        a, caret_at=pt
                    )
                )
                presets = TEXT_COLORS
            elif isinstance(annot, RedactAnnot):
                menu.addAction("Apply all redactions...").triggered.connect(
                    lambda _checked=False: self.apply_redactions()
                )
                presets = REDACT_COLORS
            else:
                presets = {
                    "StrikeOut": STRIKETHROUGH_COLORS,
                    "Underline": UNDERLINE_COLORS,
                    "Squiggly": SQUIGGLY_COLORS,
                }.get(annot.kind, HIGHLIGHT_COLORS)

            recolor_label = "Fill colour" if isinstance(annot, RedactAnnot) else "Recolor"
            recolor_menu = menu.addMenu(recolor_label)
            current_rgb = annot.color
            current_hex = QColor.fromRgbF(*current_rgb).name()
            for preset in presets:
                act = recolor_menu.addAction(swatch_icon(preset, 14), preset.upper())
                act.setCheckable(True)
                preset_rgb = to_pdf_rgb(preset)
                if max(abs(a - b) for a, b in zip(current_rgb, preset_rgb)) < 0.02:
                    act.setChecked(True)
                act.triggered.connect(
                    lambda _checked=False, p=annot.pno, x=annot.xref, c=preset: (
                        self.recolor_annotation(p, x, c)
                    )
                )
            recolor_menu.addSeparator()
            recolor_menu.addAction("Custom colour...").triggered.connect(
                lambda _checked=False, p=annot.pno, x=annot.xref, c=current_hex: (
                    self._pick_custom_annot_color(p, x, c)
                )
            )
            menu.addSeparator()
            delete_label = (
                "Delete redaction" if isinstance(annot, RedactAnnot) else "Delete annotation"
            )
            menu.addAction(delete_label).triggered.connect(
                lambda _checked=False, p=annot.pno, x=annot.xref: (
                    self._on_annot_delete_requested(p, x)
                )
            )
            return menu

        # Empty area on a page: page actions.
        menu.addAction("Insert text box").triggered.connect(
            lambda _checked=False, p=ctx.pno, pos=ctx.viewport_pos: (
                self._insert_text_box_at(p, pos)
            )
        )
        menu.addSeparator()
        menu.addAction("Rotate page left").triggered.connect(
            lambda _checked=False, p=ctx.pno: self.rotate_current_page(-90, pno=p)
        )
        menu.addAction("Rotate page right").triggered.connect(
            lambda _checked=False, p=ctx.pno: self.rotate_current_page(90, pno=p)
        )
        menu.addSeparator()
        menu.addAction("Print current page...").triggered.connect(
            lambda _checked=False, p=ctx.pno: self.print_document(
                pages="current", current_page=p
            )
        )
        menu.addSeparator()
        menu.addAction("Select all text").triggered.connect(
            lambda _checked=False, p=ctx.pno: view.select_all_page_text(p)
        )
        return menu

    @Slot(QPoint)
    def _on_canvas_context_menu(self, viewport_pos: QPoint) -> None:
        menu = self.canvas_context_menu(viewport_pos)
        if menu is not None and self.view is not None:
            menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            menu.popup(self.view.viewport().mapToGlobal(viewport_pos))

    def _on_page_dirty(self, pno: int, tab: DocumentTab | None = None) -> None:
        tab = tab or self.tab
        if tab is None:
            return
        if pno < 0:
            self._on_document_restructured()
        else:
            tab.view.invalidate_page(pno)
            tab.view.refresh_selection()
            if tab is self.tab and self.find_bar.isVisible() and self._find_tab is tab:
                # Editing the page's text can add or remove hits on it.
                self.search.refresh_page(pno)
        self._refresh_tab_title(tab)
        self._schedule_autosave(tab)
        if tab is not self.tab:
            return
        self.suite.on_document_changed(pno)
        self.annotations.refresh_page(tab.doc, pno)
        self.thumbnails.refresh_page(tab.doc, pno)
        selected = tab.view.selected_annot
        if selected is not None:
            self.annotations.select_annotation(selected.pno, selected.xref)
        else:
            self.annotations.select_annotation(-1, -1)
        self._update_title()
        self._update_enabled()

    def _on_document_restructured(self) -> None:
        """Pages were added, removed, reordered or turned: rebuild the canvas around them."""
        tab = self.tab
        if tab is None or tab.doc is None:
            return
        current = tab.view.current_page
        tab.view.clear_selection()
        tab.renderer.invalidate()
        tab.view.rebuild_scene()
        count = tab.doc.page_count
        tab.view.goto_page(max(0, min(current, count - 1)))
        self._suppress_sync = True
        self.page_spin.setMaximum(max(1, count))
        self.page_total.setText(f" / {count}")
        self.page_spin.setValue(tab.view.current_page + 1)
        self._suppress_sync = False
        # Chapter page numbers and search hits may both have moved.
        self.chapters.set_loading()
        tab.chapter_finder.start(tab.doc)
        if self.find_bar.isVisible() and self._find_tab is tab:
            self._run_search()

    @Slot()
    def undo(self) -> None:
        if self.tab is not None and self.tab.xfa_view is not None:
            self.tab.xfa_view.commit_active_edit()
        if self.view is not None and self.view.form_editor_active:
            self.view.commit_form_field()
        stack = self.undo_stack
        if stack is not None:
            stack.undo()

    @Slot()
    def redo(self) -> None:
        if self.tab is not None and self.tab.xfa_view is not None:
            self.tab.xfa_view.commit_active_edit()
        if self.view is not None and self.view.form_editor_active:
            self.view.commit_form_field()
        stack = self.undo_stack
        if stack is not None:
            stack.redo()

    def rotate_current_page(self, delta: int, pno: int | None = None) -> None:
        """Rotate ``pno`` (or the current page) by ``delta`` degrees clockwise."""
        if self.doc is None or self.view is None or self.undo_stack is None:
            return
        self.view.put_down_text()
        target = self.view.current_page if pno is None else int(pno)
        if not (0 <= target < self.doc.page_count):
            return
        before = self.doc.page_rotation(target)
        after = (before + delta) % 360
        if after == before:
            return
        label = "Rotate page right" if delta > 0 else "Rotate page left"
        self.undo_stack.push(
            RotatePage(doc=self.doc, pno=target, before=before, after=after, label=label)
        )
        self.status_right.setText(f"Page {target + 1} rotated to {after}\u00b0")

    @Slot()
    def rotate_clockwise(self) -> None:
        self.rotate_current_page(90)

    @Slot()
    def rotate_counterclockwise(self) -> None:
        self.rotate_current_page(-90)

    @Slot()
    def _update_undo_actions(self) -> None:
        stack = self.undo_stack
        self.act_undo.setEnabled(stack is not None and stack.can_undo)
        self.act_redo.setEnabled(stack is not None and stack.can_redo)
        self.act_undo.setText(stack.undo_label if stack is not None else "Undo")
        self.act_redo.setText(stack.redo_label if stack is not None else "Redo")

    # -- navigation history -------------------------------------------------

    def _record_jump_if_moved(
        self, tab: DocumentTab | None, origin: NavLocation | None
    ) -> None:
        if tab is None or origin is None:
            return
        after = tab.view.nav_location(intended=True)
        if not origin.is_close(after):
            tab.nav_history.record(origin)

    @Slot()
    def navigate_back(self) -> bool:
        """Return to the previous reading position in the active tab."""
        tab = self.tab
        if tab is None or tab.doc is None:
            return False
        current = tab.view.nav_location(intended=True)
        target = tab.nav_history.go_back(current)
        if target is None:
            return False
        tab.view.goto_nav_location(target)
        self._sync_page_widgets(tab.view.current_page)
        self.chapters.set_current_page(tab.view.current_page)
        self.thumbnails.set_current_page(tab.view.current_page)
        self.status_right.setText(f"Back to page {tab.view.current_page + 1}")
        return True

    @Slot()
    def navigate_forward(self) -> bool:
        """Move forward to the next reading position in the active tab."""
        tab = self.tab
        if tab is None or tab.doc is None:
            return False
        current = tab.view.nav_location(intended=True)
        target = tab.nav_history.go_forward(current)
        if target is None:
            return False
        tab.view.goto_nav_location(target)
        self._sync_page_widgets(tab.view.current_page)
        self.chapters.set_current_page(tab.view.current_page)
        self.thumbnails.set_current_page(tab.view.current_page)
        self.status_right.setText(f"Forward to page {tab.view.current_page + 1}")
        return True

    def _update_nav_actions(self) -> None:
        history = self.nav_history
        can_back = history is not None and history.can_go_back
        can_forward = history is not None and history.can_go_forward
        self.act_nav_back.setEnabled(can_back)
        self.act_nav_forward.setEnabled(can_forward)
        if can_back and history.back_target is not None:
            self.act_nav_back.setToolTip(
                f"Back to page {history.back_target.pno + 1} (Alt+Left)"
            )
        else:
            self.act_nav_back.setToolTip("Back to previous reading position (Alt+Left)")
        if can_forward and history.forward_target is not None:
            self.act_nav_forward.setToolTip(
                f"Forward to page {history.forward_target.pno + 1} (Alt+Right)"
            )
        else:
            self.act_nav_forward.setToolTip("Forward to next reading position (Alt+Right)")

    # -- printing -----------------------------------------------------------

    def print_document(
        self,
        pages: str | None = None,
        to_pdf: bool = False,
        exec_dialog: bool = True,
        current_page: int | None = None,
    ) -> PrintDialog | None:
        """Open the print dialog for the document in front.

        ``pages="current"`` starts on just the page being read, and ``to_pdf`` picks
        the PDF-file printer. The settings last used are restored, and remembered
        again when the job is sent. With ``exec_dialog=False`` the dialog is built
        and returned without being shown, which is what the tests drive.
        """
        tab = self.tab
        if tab is None or tab.doc is None:
            return None
        view = tab.view
        # A text box still being typed into prints with what it holds, as Escape
        # would leave it. An edit to the page's own text is left open: it has not
        # been applied yet, so the page prints as it was.
        if view.text_editor_active and not view.editing_page_text:
            view.put_down_text()
        if view.form_editor_active:
            view.commit_form_field()
        settings = PrintSettings.from_json(self.store.get_setting(PRINT_SETTINGS_KEY))
        if pages is not None:
            settings.pages = pages
        if to_pdf:
            settings.printer = PDF_PRINTER
        target_page = view.current_page if current_page is None else int(current_page)
        dialog = PrintDialog(tab.doc, target_page, settings, self)
        dialog.accepted.connect(lambda: self._on_printed(dialog))
        if exec_dialog:
            dialog.exec()
            dialog.deleteLater()
        return dialog

    def _on_printed(self, dialog: PrintDialog) -> None:
        settings = dialog.settings
        self.store.set_setting(PRINT_SETTINGS_KEY, settings.to_json())
        job = dialog.job
        sheets = job.sheet_count if job is not None else 0
        if settings.printer == PDF_PRINTER:
            where = dialog.file_edit.text().strip()
            self.status_right.setText(f"Printed {sheets} sheet(s) to {where}")
        else:
            self.status_right.setText(f"Sent {sheets} sheet(s) to the printer")

    # -- saving -------------------------------------------------------------

    def _commit_tab_editor(self, tab: DocumentTab | None) -> None:
        """Commit any open in-place or form editor on ``tab`` before saving or closing it."""
        if tab is None:
            return
        if tab.view.text_editor_active:
            tab.view.commit_text()
        if tab.view.form_editor_active:
            tab.view.commit_form_field()
        if tab.xfa_view is not None:
            tab.xfa_view.commit_active_edit()

    @Slot()
    def show_properties(self) -> bool:
        """Open the Document Properties dialog for the current document."""
        tab = self.tab
        if tab is None or tab.doc is None:
            return False
        dialog = DocumentPropertiesDialog(tab.doc.properties(), self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        return self.apply_metadata(dialog.metadata(), tab=tab)

    def apply_metadata(self, metadata: DocumentMetadata, tab: DocumentTab | None = None) -> bool:
        """Apply updated metadata to ``tab`` and refresh dirty indicators if changed."""
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return False
        changed = tab.doc.set_metadata(
            title=metadata.title,
            author=metadata.author,
            subject=metadata.subject,
            keywords=metadata.keywords,
        )
        if not changed:
            return False
        self._update_title()
        self._refresh_tab_title(tab)
        self._update_enabled()
        self._schedule_autosave(tab)
        if tab is self.tab:
            self.status_right.setText("Document properties updated")
        return True

    @property
    def autosave_enabled(self) -> bool:
        return self._autosave_enabled

    def set_autosave_enabled(self, enabled: bool) -> None:
        """Enable or disable automatic saving of edits and persist the setting."""
        value = bool(enabled)
        self._autosave_enabled = value
        self.store.set_setting("autosave", "1" if value else "0")
        self._suppress_sync = True
        self.act_autosave.setChecked(value)
        self._suppress_sync = False
        if value:
            for tab in self.tabs.tabs():
                self._schedule_autosave(tab)
        else:
            for tab in self.tabs.tabs():
                tab.autosave_timer.stop()
                tab.autosave_first_dirty = None

    @Slot(bool)
    def _on_autosave_toggled(self, checked: bool) -> None:
        if self._suppress_sync:
            return
        self.set_autosave_enabled(checked)
        self.status_right.setText("Autosave enabled" if checked else "Autosave disabled")

    def _schedule_autosave(self, tab: DocumentTab | None) -> None:
        """Arm (or reset) a tab's debounced autosave timer when it has unsaved changes."""
        if tab is None:
            return
        if (
            not self._autosave_enabled
            or self._closing
            or tab.doc is None
            or tab.doc.closed
            or tab.doc.path is None
            or not tab.doc.dirty
        ):
            tab.autosave_timer.stop()
            tab.autosave_first_dirty = None
            return
        if tab.view.text_editor_active or tab.view.form_editor_active:
            tab.autosave_timer.stop()
            return
        now = time.monotonic()
        if tab.autosave_first_dirty is None:
            tab.autosave_first_dirty = now
        elapsed_ms = (now - tab.autosave_first_dirty) * 1000.0
        remaining_max = max(0, int(self.autosave_max_wait_ms - elapsed_ms))
        delay = max(0, min(int(self.autosave_delay_ms), remaining_max))
        tab.autosave_timer.start(delay)

    def _autosave_tab(self, tab: DocumentTab | None) -> bool:
        """Flush a single tab's dirty annotations to disk quietly and safely."""
        if (
            not self._autosave_enabled
            or self._closing
            or tab is None
            or self.tabs.indexOf(tab) < 0
            or tab.doc is None
            or tab.doc.closed
            or tab.doc.path is None
            or not tab.doc.dirty
        ):
            if tab is not None:
                tab.autosave_first_dirty = None
            return False
        if tab.view.text_editor_active or tab.view.form_editor_active:
            return False
        return self._write(tab.doc.path, tab, autosave=True)

    @Slot()
    def save(self) -> bool:
        return self.save_tab(self.tab)

    def save_tab(self, tab: DocumentTab | None) -> bool:
        if tab is None or tab.doc is None:
            return False
        self._commit_tab_editor(tab)
        if tab.doc.path is None:
            return self.save_as(tab)
        return self._write(tab.doc.path, tab)

    @Slot()
    def save_as(self, tab: DocumentTab | None = None) -> bool:
        tab = tab or self.tab
        if tab is None or tab.doc is None:
            return False
        self._commit_tab_editor(tab)
        suggested = str(tab.doc.path or Path.home() / "untitled.pdf")
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save PDF as", suggested, "PDF documents (*.pdf)"
        )
        if not path:
            return False
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        return self._write(path, tab)

    def _write(
        self, path: str | Path, tab: DocumentTab | None = None, *, autosave: bool = False
    ) -> bool:
        tab = tab or self.tab
        assert tab is not None and tab.doc is not None
        tab.autosave_timer.stop()
        tab.autosave_first_dirty = None
        if not autosave:
            self._commit_tab_editor(tab)
        try:
            xrefs_kept = tab.doc.save(path, compact=not autosave)
        except PdfError as exc:
            if autosave:
                log.warning("autosave failed for %s: %s", path, exc)
                if tab is self.tab:
                    self.status_right.setText(f"Autosave failed: {exc}")
                return False
            QMessageBox.critical(self, APP_NAME, f"Could not save:\n{exc}")
            return False
        if not xrefs_kept:
            # A full rewrite may renumber objects, so xref-keyed history is no longer
            # safe to replay.
            tab.undo_stack.clear()
            tab.view.clear_selection()
            if tab is self.tab:
                self.annotations.set_document(tab.doc)
        else:
            tab.view.refresh_selection()
        if not autosave or not xrefs_kept:
            tab.renderer.invalidate()
            tab.view.viewport().update()
        self.persist_state(tab)
        self._update_title()
        self._refresh_tab_title(tab)
        self._update_enabled()
        self._save_session()
        if tab is self.tab:
            if autosave:
                if self._link_hover_preview is None:
                    self.status_right.setText("Autosaved")
            else:
                mode = "incremental" if xrefs_kept else "rewritten"
                self.status_right.setText(f"Saved ({mode})")
                self.status_file.setText(str(tab.doc.path))
        return True

    def maybe_save(self) -> bool:
        """Ask about unsaved annotations in the tab in front."""
        return self._maybe_save_tab(self.tab)

    def _maybe_save_tab(self, tab: DocumentTab | None) -> bool:
        """Ask about one tab's unsaved annotations. False aborts whatever prompted it."""
        if tab is None or tab.doc is None:
            return True
        had_editor = tab.view.text_editor_active or tab.view.form_editor_active
        self._commit_tab_editor(tab)
        if not tab.doc.dirty:
            return True
        if not had_editor and self._autosave_enabled and tab.doc.path is not None:
            if self._write(tab.doc.path, tab, autosave=True):
                return True
        if tab is not self.tab:
            # Make it obvious which document is being asked about.
            index = self.tabs.indexOf(tab)
            if index >= 0:
                self.tabs.setCurrentIndex(index)
        answer = QMessageBox.question(
            self,
            APP_NAME,
            f"{tab.doc.display_name} has unsaved changes.",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Save:
            return self.save_tab(tab)
        return answer == QMessageBox.StandardButton.Discard

    # -- ui sync ------------------------------------------------------------

    def _update_title(self) -> None:
        doc = self.doc
        if doc is None:
            self.setWindowTitle(APP_NAME)
            self.app_bar.set_document_name("No document", dirty=False)
            return
        marker = "* " if doc.dirty else ""
        count = self.tabs.count()
        suffix = f" - {APP_NAME}" if count < 2 else f" (+{count - 1}) - {APP_NAME}"
        self.setWindowTitle(f"{marker}{doc.display_name}{suffix}")
        self.app_bar.set_document_name(doc.display_name, dirty=doc.dirty)

    def _update_enabled(self) -> None:
        doc = self.doc
        view = self.view
        has_doc = doc is not None
        self.act_save.setEnabled(
            has_doc and (doc.dirty or (view is not None and view.has_uncommitted_edit))
        )
        self.act_close_tab.setEnabled(has_doc)
        for action in (self.act_find, self.act_find_next, self.act_find_previous):
            action.setEnabled(has_doc)
        for action in (self.act_next_tab, self.act_prev_tab):
            action.setEnabled(len(self.tabs.reachable()) > 1)
        self.act_save_as.setEnabled(has_doc)
        self.act_properties.setEnabled(has_doc)
        for action in (self.act_print, self.act_print_current, self.act_print_pdf):
            action.setEnabled(has_doc)
        self.print_button.setEnabled(has_doc)
        self.act_hand.setEnabled(has_doc)
        self.act_text_select.setEnabled(has_doc)
        self.act_text.setEnabled(has_doc)
        self.act_edit_text.setEnabled(has_doc)
        self.act_highlight.setEnabled(has_doc)
        self.act_copy.setEnabled(
            view is not None and view.has_text_selection and not view.text_editor_active
        )
        self.highlight_color_button.setEnabled(has_doc)
        self.act_strikethrough.setEnabled(has_doc)
        self.strikethrough_color_button.setEnabled(has_doc)
        self.act_underline.setEnabled(has_doc)
        self.underline_color_button.setEnabled(has_doc)
        self.act_squiggly.setEnabled(has_doc)
        self.squiggly_color_button.setEnabled(has_doc)
        self.act_redact.setEnabled(has_doc)
        self.redact_color_button.setEnabled(has_doc)
        pending_redactions = doc.pending_redaction_count() if doc is not None else 0
        self.act_apply_redactions.setEnabled(has_doc and pending_redactions > 0)
        if pending_redactions > 0:
            noun = "redaction" if pending_redactions == 1 else "redactions"
            self.act_apply_redactions.setToolTip(
                f"Permanently apply {pending_redactions} pending {noun} and strip underlying text and graphics"
            )
        else:
            self.act_apply_redactions.setToolTip(
                "Permanently apply all pending redactions and strip underlying text and graphics"
            )
        self.font_box.setEnabled(has_doc)
        self.size_spin.setEnabled(has_doc)
        self.text_color_button.setEnabled(has_doc)
        self._update_undo_actions()
        self._update_nav_actions()
        for action in (
            self.act_zoom_in,
            self.act_zoom_out,
            self.act_fit_width,
            self.act_fit_page,
            self.act_actual_size,
            self.act_layout_continuous,
            self.act_layout_single,
            self.act_layout_facing,
            self.act_rotate_left,
            self.act_rotate_right,
            self.act_prev,
            self.act_next,
        ):
            action.setEnabled(has_doc)
        active_layout = view.page_layout if view is not None else self._page_layout
        self.act_cover_page.setEnabled(has_doc and active_layout is PageLayout.FACING)
        self.zoom_box.setEnabled(has_doc)
        self.page_spin.setEnabled(has_doc)
        self.suite.update_enabled(has_doc)

    # -- page layout --------------------------------------------------------

    def set_page_layout(
        self, layout: PageLayout | str, cover_page: bool | None = None
    ) -> None:
        """Change the active page layout mode and persist it as the user preference."""
        target = parse_page_layout(layout)
        self._page_layout = target
        self.store.set_setting("page_layout", target.value)
        if cover_page is not None:
            self._cover_page = bool(cover_page)
            self.store.set_setting("cover_page", "1" if self._cover_page else "0")
        view = self.view
        if view is not None:
            view.set_page_layout(self._page_layout, cover_page=self._cover_page)
        self._sync_layout_actions()
        self._update_enabled()

    def set_cover_page(self, enabled: bool) -> None:
        """Toggle the standalone cover page option for two-page facing layout."""
        self._cover_page = bool(enabled)
        self.store.set_setting("cover_page", "1" if self._cover_page else "0")
        view = self.view
        if view is not None:
            view.set_cover_page(self._cover_page)
        self._sync_layout_actions()

    def _on_cover_page_toggled(self, checked: bool) -> None:
        if self._suppress_sync:
            return
        self.set_cover_page(checked)

    def _on_layout_changed(self, layout: PageLayout, cover_page: bool) -> None:
        self._page_layout = layout
        self._cover_page = bool(cover_page)
        self.store.set_setting("page_layout", layout.value)
        self.store.set_setting("cover_page", "1" if self._cover_page else "0")
        self._sync_layout_actions(layout, cover_page)
        self._update_enabled()

    def _sync_layout_actions(
        self, layout: PageLayout | None = None, cover_page: bool | None = None
    ) -> None:
        active_layout = self._page_layout if layout is None else layout
        active_cover = self._cover_page if cover_page is None else bool(cover_page)
        self._suppress_sync = True
        self.act_layout_continuous.setChecked(active_layout is PageLayout.CONTINUOUS)
        self.act_layout_single.setChecked(active_layout is PageLayout.SINGLE)
        self.act_layout_facing.setChecked(active_layout is PageLayout.FACING)
        self.act_cover_page.setChecked(active_cover)
        self._suppress_sync = False

    def _sync_page_widgets(self, pno: int) -> None:
        self._suppress_sync = True
        self.page_spin.setValue(pno + 1)
        self._suppress_sync = False

    @Slot(int)
    def _on_page_changed(self, pno: int) -> None:
        self._sync_page_widgets(pno)
        self.chapters.set_current_page(pno)
        self.thumbnails.set_current_page(pno)

    @Slot(float)
    def _on_zoom_changed(self, zoom: float) -> None:
        view = self.view
        if view is None:
            return
        self._suppress_sync = True
        mode = view.fit_mode
        if mode == "width":
            self.zoom_box.setCurrentText("Fit width")
        elif mode == "page":
            self.zoom_box.setCurrentText("Fit page")
        else:
            self.zoom_box.setCurrentText(f"{round(zoom * 100)}%")
        self._suppress_sync = False

    @Slot(int)
    def _on_page_spin(self, value: int) -> None:
        tab = self.tab
        if self._suppress_sync or tab is None:
            return
        origin = tab.view.nav_location(intended=True)
        tab.view.goto_page(value - 1)
        self._record_jump_if_moved(tab, origin)

    @Slot(int)
    def _on_zoom_box(self, index: int) -> None:
        self._on_zoom_text(self.zoom_box.itemText(index))

    def _on_zoom_text(self, text: str) -> None:
        if self._suppress_sync or self.view is None:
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

    # -- self-updates -------------------------------------------------------

    def show_post_update_notice(self) -> None:
        """Show a status notice once after restarting into a newly built version."""
        updated = (self.store.get_setting("just_updated_to", "") or "").strip()
        if not updated:
            return
        self.store.set_setting("just_updated_to", "")
        self.status_right.setText(f"Updated to {updated}")

    @Slot(bool)
    def _on_auto_updates_toggled(self, checked: bool) -> None:
        self.store.set_setting("auto_check_updates", "1" if checked else "0")

    def schedule_startup_update_check(
        self,
        delay_ms: int = STARTUP_CHECK_DELAY_MS,
        repo_path: Path | None = None,
    ) -> None:
        """Schedule a non-blocking repository scan shortly after startup."""
        if (self.store.get_setting("auto_check_updates", "1") or "1") != "1":
            return
        if self._startup_update_timer is not None:
            self._startup_update_timer.stop()
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(
            lambda: self.check_for_updates(interactive=False, repo_path=repo_path)
        )
        self._startup_update_timer = timer
        timer.start(max(0, int(delay_ms)))

    def check_for_updates(
        self,
        *,
        interactive: bool = True,
        repo_path: Path | None = None,
        running_commit: str | None = None,
        fetch: bool = True,
    ) -> bool:
        """Scan the Emberleaf repository in the background for a newer version."""
        if self._closing:
            return False
        if self._update_check_worker is not None and self._update_check_worker.isRunning():
            return False
        if interactive:
            self.status_right.setText("Checking for updates...")
        effective_commit = running_commit
        if effective_commit is None:
            if repo_path is None or (
                self._running_repo is not None
                and repo_path.resolve() == self._running_repo.resolve()
            ):
                effective_commit = self._running_commit
        worker = UpdateCheckWorker(
            repo_path=repo_path,
            store=self.store,
            running_commit=effective_commit,
            fetch=fetch,
            parent=self,
        )
        worker.resultReady.connect(
            lambda result, manual=interactive: self._on_update_check_done(
                result, interactive=manual
            )
        )
        self._update_check_worker = worker
        worker.start()
        return True

    def _on_update_check_done(
        self, result: UpdateCheckResult, *, interactive: bool
    ) -> None:
        if self._closing:
            return
        if result.status == "update_available" and result.update is not None:
            skipped = (self.store.get_setting("skipped_update_commit", "") or "").strip()
            if not interactive and skipped and skipped == result.update.target_commit:
                log.debug("skipping update %s per user preference", skipped[:8])
                return
            self.status_right.setText(
                f"Update available: {result.update.target_version}"
            )
            self.show_update_dialog(result.update)
            return

        if not interactive:
            if result.status == "error":
                log.debug("startup update check skipped: %s", result.error)
            return

        if result.status == "up_to_date":
            short = result.current_commit[:8] if result.current_commit else ""
            suffix = f" ({short})" if short else ""
            self.status_right.setText("Up to date")
            QMessageBox.information(
                self,
                f"Updates - {APP_NAME}",
                f"{APP_NAME} {APP_VERSION}{suffix} is up to date.",
            )
        elif result.status == "no_repo":
            self.status_right.setText("No repository found")
            QMessageBox.information(
                self,
                f"Updates - {APP_NAME}",
                "No Emberleaf Git repository was found.\n"
                "Set EMBERLEAF_REPO to the repository directory to enable self-updates.",
            )
        else:
            self.status_right.setText("Update check failed")
            QMessageBox.warning(
                self,
                f"Updates - {APP_NAME}",
                f"Could not check for updates:\n{result.error}",
            )

    def show_update_dialog(
        self,
        update: UpdateInfo,
        *,
        build_command: list[str] | None = None,
        target_executable: Path | None = None,
    ) -> bool:
        """Display the update dialog and restart if the user builds the update."""
        dialog = UpdateDialog(
            update,
            store=self.store,
            build_command=build_command,
            target_executable=target_executable,
            verbose=self._verbose,
            parent=self,
        )
        self._update_dialog = dialog
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            # Sync the menu checkbox in case the user toggled it inside the dialog.
            auto_enabled = (
                self.store.get_setting("auto_check_updates", "1") or "1"
            ) == "1"
            if self.act_auto_updates.isChecked() != auto_enabled:
                self.act_auto_updates.blockSignals(True)
                self.act_auto_updates.setChecked(auto_enabled)
                self.act_auto_updates.blockSignals(False)
            if accepted and dialog.build_result is not None and dialog.build_result.success:
                return self.restart_with_update(dialog.build_result)
            return False
        finally:
            self._update_dialog = None

    def restart_with_update(self, build_result: UpdateBuildResult) -> bool:
        """Persist every open PDF and view state, then close so main() restarts."""
        if not build_result.success or build_result.restart_request is None:
            return False
        for tab in self.tabs.tabs():
            if not self._maybe_save_tab(tab):
                return False
        self.persist_state()
        self._save_session()
        self._save_geometry()
        short = build_result.new_commit[:8] if build_result.new_commit else ""
        label = (
            f"{build_result.new_version} ({short})"
            if short
            else build_result.new_version
        )
        self.store.set_setting("just_updated_to", label)
        self.store.set_setting("skipped_update_commit", "")
        self.restart_request = build_result.restart_request
        self._restart_confirmed = True
        self.close()
        return True

    # -- drag & drop --------------------------------------------------------

    def dragEnterEvent(self, event) -> None:
        urls = event.mimeData().urls() if event.mimeData().hasUrls() else []
        if any(url.toLocalFile().lower().endswith(".pdf") for url in urls):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        local = [url.toLocalFile() for url in event.mimeData().urls()]
        # Drop a handful of files at once and each gets its own tab; the first one
        # dropped is the one you end up looking at.
        if self.open_files([path for path in local if path.lower().endswith(".pdf")]):
            event.acceptProposedAction()

    # -- shutdown -----------------------------------------------------------

    def closeEvent(self, event) -> None:
        # Ask about every unsaved document, not just the one in front.
        if not self._restart_confirmed:
            for tab in self.tabs.tabs():
                if not self._maybe_save_tab(tab):
                    event.ignore()
                    return
        self._closing = True
        if self._startup_update_timer is not None:
            self._startup_update_timer.stop()
        if self._update_check_worker is not None and self._update_check_worker.isRunning():
            self._update_check_worker.cancel()
            self._update_check_worker.wait(3000)
        self.persist_state()
        self._save_session()
        self._save_geometry()
        self.thumbnails.shutdown()
        for tab in self.tabs.tabs():
            tab.shutdown()
        super().closeEvent(event)


#: Base-14 face families, by the first two letters of their short names.
_BASE14_FAMILIES = {"he": "Helvetica", "ti": "Times", "co": "Courier"}


def _font_story(fonts: dict) -> str:
    """How the status bar says which faces an edit to page text was set in."""
    sources = {font.source for font in fonts.values()}
    if sources == {EditFont.DOCUMENT}:
        return "in the document's own font"
    stand_ins = sorted(
        {_BASE14_FAMILIES.get(font.short[:2], font.short)
         for font in fonts.values() if font.source == EditFont.BASE14}
    )
    if not stand_ins:
        return "in the document's own typeface"
    return f"partly in {' and '.join(stand_ins)}, as the document's font is not installed"
