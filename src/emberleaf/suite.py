"""The editing suite: the menus, tools and page organiser on top of the reader.

:class:`EditingSuite` hangs off the main window. It adds a menu bar, the drawing and
markup tools, the pages dock, and every whole-document command (merge, split,
rotate, page numbers, watermark, redaction, passwords, export, print). Edits go
through the tab's undo stack like everything else in Emberleaf; the work itself is
done by :mod:`emberleaf.ops` and :class:`~emberleaf.document.PdfDocument`.

Methods that would ask the user something take the answer as an optional argument,
so the same code runs from a menu (which asks) and from the tests (which do not).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, Slot
from PySide6.QtGui import QAction, QActionGroup, QColor, QImage, QKeySequence, QPainter, QTransform
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFileDialog,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QToolButton,
)

from . import APP_NAME, ops
from .commands import AddAnnot, AnnotRef, DocumentEdit, UpdateAnnotRect, WHOLE_DOCUMENT
from .dialogs import (
    CropDialog,
    ExportImagesDialog,
    InsertBlankDialog,
    InsertFileDialog,
    MergeDialog,
    MetadataDialog,
    OptimizeDialog,
    PagesDialog,
    RedactSearchDialog,
    RotateDialog,
    SecurityDialog,
    SignatureDialog,
    SplitDialog,
    StampTextDialog,
    StylePropertiesDialog,
    WatermarkDialog,
    image_png_bytes,
)
from .document import STAMPS, PdfDocument, PdfError, pymupdf
from .pages import PagesPanel, page_menu
from .viewer import Tool
from .widgets import ColorSwatchButton

if TYPE_CHECKING:  # pragma: no cover
    from .mainwindow import MainWindow

log = logging.getLogger(__name__)

DRAW_COLORS = ["#d32f2f", "#1565c0", "#2e7d32", "#f9a825", "#6a1b9a", "#000000", "#ffffff"]
DEFAULT_DRAW_COLOR = "#d32f2f"
PDF_FILTER = "PDF documents (*.pdf)"
PICTURE_FILTER = "Pictures (*.png *.jpg *.jpeg *.bmp *.gif *.tif *.tiff *.webp)"

#: The drawing and markup tools: (attribute, label, shortcut, tool, hint).
TOOLS = (
    ("act_underline", "Underline", "", Tool.UNDERLINE, "Underline tool: drag across text to underline it"),
    ("act_squiggly", "Squiggly", "", Tool.SQUIGGLY, "Squiggly tool: drag across text to give it a wavy underline"),
    ("act_rect", "Rectangle", "", Tool.RECT, "Rectangle tool: drag a box on the page"),
    ("act_ellipse", "Ellipse", "O", Tool.ELLIPSE, "Ellipse tool: drag an ellipse on the page"),
    ("act_line", "Line", "L", Tool.LINE, "Line tool: drag a straight line"),
    ("act_arrow", "Arrow", "A", Tool.ARROW, "Arrow tool: drag from the tail to the point"),
    ("act_pen", "Pen", "P", Tool.INK, "Pen tool: draw freehand on the page"),
    ("act_note", "Note", "N", Tool.NOTE, "Note tool: click where the sticky note goes"),
    ("act_stamp", "Stamp", "", Tool.STAMP, "Stamp tool: click or drag where the stamp goes"),
    ("act_image", "Picture", "", Tool.IMAGE, "Picture tool: click or drag where the picture goes"),
    ("act_signature", "Sign", "", Tool.IMAGE, "Sign: click or drag where your signature goes"),
    ("act_redact", "Redact", "", Tool.REDACT, "Redact tool: drag across text to mark it for removal"),
    ("act_fill", "Fill form", "F", Tool.FORM, "Fill form: click a field to fill it in"),
)


class EditingSuite(QObject):
    """Everything Emberleaf can do to a document beyond reading and marking it up."""

    def __init__(self, window: "MainWindow"):
        super().__init__(window)
        self.w = window
        #: The picture the picture or sign tool places, as PNG or JPEG bytes.
        self.image_bytes: bytes = b""
        #: The signature drawn this session; offered again the next time.
        self.signature: bytes = b""
        self.stamp_choice = 0
        #: When False, choosing the picture or sign tool does not open a dialog (tests).
        self.prompt_for_images = True
        self.tool_actions: dict[QAction, Tool] = {}
        self._tool_hints: dict[QAction, str] = {}
        self._build_tool_actions()
        self._build_document_actions()
        self._build_menus()
        self._extend_toolbar()
        self._build_pages_dock()

    # -- shortcuts to the window's state --------------------------------------

    @property
    def doc(self) -> PdfDocument | None:
        return self.w.doc

    @property
    def view(self):
        return self.w.view

    def _status(self, text: str) -> None:
        self.w.status_right.setText(text)

    def _start_dir(self) -> str:
        doc = self.doc
        if doc is not None and doc.path is not None:
            return str(doc.path.parent)
        return self.w.store.get_setting("last_dir") or str(Path.home())

    def _stem(self) -> str:
        doc = self.doc
        if doc is not None and doc.path is not None:
            return doc.path.stem
        return "document"

    def current_page(self) -> int:
        view = self.view
        return view.current_page if view is not None else 0

    def chosen_pages(self) -> list[int]:
        """Pages picked in the pages dock, or else the page in view."""
        picked = self.pages.selected_pages() if self.pages.isVisible() else []
        if picked:
            return picked
        return [self.current_page()]

    # -- construction -----------------------------------------------------------

    def _action(self, label: str, slot=None, shortcut: str = "", tip: str = "") -> QAction:
        action = QAction(label, self.w)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        if tip:
            action.setToolTip(tip)
            action.setStatusTip(tip)
        if slot is not None:
            action.triggered.connect(lambda _checked=False: slot())
        self.w.addAction(action)
        return action

    def _build_tool_actions(self) -> None:
        group = self.w.tool_group
        for attribute, label, shortcut, tool, hint in TOOLS:
            action = QAction(label, self.w)
            action.setCheckable(True)
            if shortcut:
                action.setShortcut(QKeySequence(shortcut))
                action.setToolTip(f"{hint} ({shortcut})")
            else:
                action.setToolTip(hint)
            action.toggled.connect(self.w._on_tool_toggled)
            group.addAction(action)
            self.w.addAction(action)
            setattr(self, attribute, action)
            self.tool_actions[action] = tool
            self._tool_hints[action] = hint
        self.act_image.triggered.connect(self._on_image_action)
        self.act_signature.triggered.connect(self._on_signature_action)

    def _build_document_actions(self) -> None:
        a = self._action
        # File
        self.act_combine = a("Combine files into one PDF...", self.combine_files)
        self.act_images_to_pdf = a("Make a PDF from pictures...", self.images_to_pdf)
        self.act_split = a("Split into files...", self.split_document)
        self.act_extract = a("Extract pages to a new PDF...", self.extract_pages)
        self.act_optimize = a("Save a smaller copy...", self.optimize_copy)
        self.act_protect = a("Protect with a password...", self.protect_copy)
        self.act_unprotect = a("Save a copy without the password...", self.unprotect_copy)
        self.act_export_images = a("Export pages as pictures...", self.export_page_images)
        self.act_export_text = a("Export text...", self.export_text)
        self.act_extract_images = a("Save embedded pictures...", self.extract_embedded_images)
        self.act_print = a("Print...", self.print_document, "", "Print the document (Ctrl+P)")
        self.act_properties = a("Document properties...", self.edit_metadata)
        # Pages
        self.act_rotate_right = a("Rotate right", lambda: self.rotate(90), "", "Turn the page clockwise (Ctrl+R)")
        self.act_rotate_left = a("Rotate left", lambda: self.rotate(-90), "", "Turn the page counter-clockwise (Ctrl+Shift+R)")
        self.act_rotate_dialog = a("Rotate pages...", self.rotate_dialog)
        self.act_delete_pages = a("Delete pages...", self.delete_pages_dialog)
        self.act_duplicate = a("Duplicate page", lambda: self.duplicate_pages(self.chosen_pages()))
        self.act_insert_blank = a("Insert blank pages...", self.insert_blank)
        self.act_insert_file = a("Insert pages from a file...", self.insert_from_file)
        self.act_move_up = a("Move page up", lambda: self.move(self.chosen_pages(), -1))
        self.act_move_down = a("Move page down", lambda: self.move(self.chosen_pages(), 1))
        self.act_reverse = a("Reverse page order", self.reverse_pages)
        self.act_crop = a("Crop pages...", self.crop_dialog)
        # Document
        self.act_page_numbers = a("Add page numbers...", lambda: self.stamp_dialog("numbers"))
        self.act_header = a("Add header or footer...", lambda: self.stamp_dialog("header"))
        self.act_watermark = a("Add watermark...", self.watermark_dialog)
        self.act_flatten = a("Flatten annotations and forms", self.flatten)
        self.act_find_redact = a("Find and redact...", self.find_and_redact)
        self.act_apply_redactions = a("Apply redactions", self.apply_redactions)
        self.act_sanitize = a("Remove hidden information", self.sanitize)
        self.act_reset_form = a("Clear form", self.reset_form)
        # View
        self.act_pages_panel = QAction("Pages panel", self.w)
        self.act_pages_panel.setCheckable(True)
        self.act_pages_panel.setShortcut(QKeySequence("F4"))
        self.act_pages_panel.setToolTip("Show or hide page thumbnails (F4)")
        self.w.addAction(self.act_pages_panel)

        self.doc_actions = [
            action
            for name, action in vars(self).items()
            if name.startswith("act_") and isinstance(action, QAction)
            and action not in self.tool_actions
            and action not in (self.act_pages_panel, self.act_combine, self.act_images_to_pdf)
        ]

    def _build_menus(self) -> None:
        w = self.w
        if hasattr(w, "app_bar"):
            file_menu = w.file_menu
            file_menu.addSeparator()
            file_menu.addAction(self.act_combine)
            file_menu.addAction(self.act_images_to_pdf)
            file_menu.addAction(self.act_split)
            file_menu.addAction(self.act_extract)
            file_menu.addSeparator()
            export = file_menu.addMenu("Export")
            for action in (self.act_export_images, self.act_export_text, self.act_extract_images):
                export.addAction(action)
            file_menu.addAction(self.act_optimize)
            file_menu.addAction(self.act_protect)
            file_menu.addAction(self.act_unprotect)
            file_menu.addSeparator()
            file_menu.addAction(self.act_properties)

            edit = QMenu("&Edit", w)
            edit.addAction(w.act_undo)
            edit.addAction(w.act_redo)
            edit.addSeparator()
            edit.addAction(w.act_edit_box)
            edit.addAction(w.act_delete)
            edit.addSeparator()
            edit.addAction(w.act_find)
            edit.addAction(w.act_find_next)
            edit.addAction(w.act_find_previous)

            view = w.view_menu
            view.addAction(self.act_pages_panel)

            pages = QMenu("&Pages", w)
            for action in (
                self.act_rotate_right,
                self.act_rotate_left,
                self.act_rotate_dialog,
                None,
                self.act_insert_blank,
                self.act_insert_file,
                self.act_duplicate,
                self.act_delete_pages,
                None,
                self.act_move_up,
                self.act_move_down,
                self.act_reverse,
                None,
                self.act_crop,
                self.act_extract,
                self.act_split,
            ):
                pages.addSeparator() if action is None else pages.addAction(action)

            annotate = QMenu("&Annotate", w)
            annotate.addAction(w.act_select)
            annotate.addSeparator()
            annotate.addAction(w.act_text)
            annotate.addAction(w.act_edit_text)
            annotate.addSeparator()
            for action in (w.act_highlight, w.act_strikethrough, self.act_underline, self.act_squiggly):
                annotate.addAction(action)
            annotate.addSeparator()
            for action in (self.act_rect, self.act_ellipse, self.act_line, self.act_arrow, self.act_pen):
                annotate.addAction(action)
            annotate.addSeparator()
            annotate.addAction(self.act_note)
            annotate.addMenu(self._stamp_menu())
            annotate.addAction(self.act_image)
            annotate.addAction(self.act_signature)

            document = QMenu("&Document", w)
            for action in (
                self.act_page_numbers,
                self.act_header,
                self.act_watermark,
                None,
                self.act_fill,
                self.act_reset_form,
                None,
                self.act_redact,
                self.act_find_redact,
                self.act_apply_redactions,
                None,
                self.act_flatten,
                self.act_sanitize,
                self.act_properties,
            ):
                document.addSeparator() if action is None else document.addAction(action)

            help_menu = QMenu("&Help", w)
            help_menu.addAction(w.act_check_updates)
            help_menu.addAction(w.act_auto_updates)
            help_menu.addSeparator()
            help_menu.addAction(w.act_about)

            w.app_bar.add_menu_button("Edit", edit)
            w.app_bar.add_menu_button("Pages", pages)
            w.app_bar.add_menu_button("Annotate", annotate)
            w.app_bar.add_menu_button("Document", document)
            w.app_bar.add_menu_button("Help", help_menu)

            file_menu_obj = QMenu("&File", w)
            for action in file_menu.actions():
                file_menu_obj.addAction(action)
            view_menu_obj = QMenu("&View", w)
            for action in view.actions():
                view_menu_obj.addAction(action)
            self.menus = {
                "file": file_menu_obj,
                "edit": edit,
                "view": view_menu_obj,
                "pages": pages,
                "annotate": annotate,
                "document": document,
                "help": help_menu,
            }
            return

        bar = w.menuBar()
        bar.setObjectName("menuBar")

        file_menu = bar.addMenu("&File")
        file_menu.addAction(w.act_open)
        file_menu.addMenu(w.recent_menu)
        file_menu.addAction(w.act_save)
        file_menu.addAction(w.act_save_as)
        file_menu.addSeparator()
        file_menu.addAction(self.act_combine)
        file_menu.addAction(self.act_images_to_pdf)
        file_menu.addAction(self.act_split)
        file_menu.addAction(self.act_extract)
        file_menu.addSeparator()
        export = file_menu.addMenu("Export")
        for action in (self.act_export_images, self.act_export_text, self.act_extract_images):
            export.addAction(action)
        file_menu.addAction(self.act_optimize)
        file_menu.addAction(self.act_protect)
        file_menu.addAction(self.act_unprotect)
        file_menu.addSeparator()
        file_menu.addAction(self.act_properties)
        file_menu.addAction(self.act_print)
        file_menu.addSeparator()
        file_menu.addAction(w.act_close_tab)
        file_menu.addAction(w.act_quit)

        edit = bar.addMenu("&Edit")
        edit.addAction(w.act_undo)
        edit.addAction(w.act_redo)
        edit.addSeparator()
        edit.addAction(w.act_edit_box)
        edit.addAction(w.act_delete)
        edit.addSeparator()
        edit.addAction(w.act_find)
        edit.addAction(w.act_find_next)
        edit.addAction(w.act_find_previous)

        view = bar.addMenu("&View")
        view.addAction(w.act_chapters)
        view.addAction(self.act_pages_panel)
        view.addSeparator()
        for action in (w.act_zoom_in, w.act_zoom_out, w.act_fit_width, w.act_fit_page):
            view.addAction(action)
        view.addSeparator()
        view.addAction(w.act_prev)
        view.addAction(w.act_next)
        view.addSeparator()
        view.addAction(w.act_theme)

        pages = bar.addMenu("&Pages")
        for action in (
            self.act_rotate_right,
            self.act_rotate_left,
            self.act_rotate_dialog,
            None,
            self.act_insert_blank,
            self.act_insert_file,
            self.act_duplicate,
            self.act_delete_pages,
            None,
            self.act_move_up,
            self.act_move_down,
            self.act_reverse,
            None,
            self.act_crop,
            self.act_extract,
            self.act_split,
        ):
            pages.addSeparator() if action is None else pages.addAction(action)

        annotate = bar.addMenu("&Annotate")
        annotate.addAction(w.act_select)
        annotate.addSeparator()
        annotate.addAction(w.act_text)
        annotate.addAction(w.act_edit_text)
        annotate.addSeparator()
        for action in (w.act_highlight, w.act_strikethrough, self.act_underline, self.act_squiggly):
            annotate.addAction(action)
        annotate.addSeparator()
        for action in (self.act_rect, self.act_ellipse, self.act_line, self.act_arrow, self.act_pen):
            annotate.addAction(action)
        annotate.addSeparator()
        annotate.addAction(self.act_note)
        annotate.addMenu(self._stamp_menu())
        annotate.addAction(self.act_image)
        annotate.addAction(self.act_signature)

        document = bar.addMenu("&Document")
        for action in (
            self.act_page_numbers,
            self.act_header,
            self.act_watermark,
            None,
            self.act_fill,
            self.act_reset_form,
            None,
            self.act_redact,
            self.act_find_redact,
            self.act_apply_redactions,
            None,
            self.act_flatten,
            self.act_sanitize,
            self.act_properties,
        ):
            document.addSeparator() if action is None else document.addAction(action)

        help_menu = bar.addMenu("&Help")
        help_menu.addAction(w.act_check_updates)
        help_menu.addAction(w.act_auto_updates)
        help_menu.addSeparator()
        help_menu.addAction(w.act_about)
        self.menus = {
            "file": file_menu,
            "edit": edit,
            "view": view,
            "pages": pages,
            "annotate": annotate,
            "document": document,
            "help": help_menu,
        }

    def _stamp_menu(self) -> QMenu:
        menu = QMenu("Stamp", self.w)
        group = QActionGroup(menu)
        for index, name in enumerate(STAMPS):
            action = menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(index == self.stamp_choice)
            group.addAction(action)
            action.triggered.connect(lambda _checked=False, i=index: self.choose_stamp(i))
        return menu

    def _extend_toolbar(self) -> None:
        w = self.w
        bar = w.annotate_toolbar
        # Insert before the Edit box / Delete box pair, keeping the theme toggle last.
        anchor = w.act_edit_box
        markup = self._menu_button("Markup", [self.act_underline, self.act_squiggly])
        bar.insertWidget(anchor, markup)
        bar.insertSeparator(anchor)
        draw = self._menu_button(
            "Draw", [self.act_rect, self.act_ellipse, self.act_line, self.act_arrow, self.act_pen]
        )
        bar.insertWidget(anchor, draw)

        self.draw_color_button = ColorSwatchButton(
            w.store.get_setting("draw_color", DEFAULT_DRAW_COLOR) or DEFAULT_DRAW_COLOR,
            DRAW_COLORS,
            "Drawing colour",
            w,
        )
        self.draw_color_button.colorChanged.connect(self.push_draw_style)
        bar.insertWidget(anchor, self.draw_color_button)
        self.width_spin = QDoubleSpinBox(w)
        self.width_spin.setRange(0.5, 20.0)
        self.width_spin.setSingleStep(0.5)
        self.width_spin.setDecimals(1)
        self.width_spin.setSuffix(" pt")
        self.width_spin.setFixedWidth(70)
        self.width_spin.setToolTip("Line width")
        self.width_spin.setValue(float(w.store.get_setting("draw_width", "2") or 2))
        self.width_spin.valueChanged.connect(self.push_draw_style)
        bar.insertWidget(anchor, self.width_spin)
        bar.insertSeparator(anchor)

        bar.insertAction(anchor, self.act_note)
        stamp = QToolButton(w)
        stamp.setDefaultAction(self.act_stamp)
        stamp.setMenu(self._stamp_menu())
        stamp.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        bar.insertWidget(anchor, stamp)
        bar.insertAction(anchor, self.act_image)
        bar.insertAction(anchor, self.act_signature)
        bar.insertSeparator(anchor)
        bar.insertAction(anchor, self.act_redact)
        bar.insertAction(anchor, self.act_fill)
        bar.insertSeparator(anchor)
        self.tool_buttons = {"markup": markup, "draw": draw, "stamp": stamp}

    def _menu_button(self, label: str, actions: list[QAction]) -> QToolButton:
        """A toolbar button that shows the last-used tool of a family, with the rest in a menu."""
        button = QToolButton(self.w)
        menu = QMenu(button)
        for action in actions:
            menu.addAction(action)
            action.triggered.connect(lambda _c=False, a=action, b=button: b.setDefaultAction(a))
        button.setDefaultAction(actions[0])
        button.setMenu(menu)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        button.setToolTip(f"{label} tools")
        return button

    def _build_pages_dock(self) -> None:
        w = self.w
        self.pages = PagesPanel(w)
        w.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.pages)
        w.tabifyDockWidget(w.chapters, self.pages)
        visible = (w.store.get_setting("pages_visible", "0") or "0") == "1"
        self.pages.setVisible(visible)
        self.act_pages_panel.setChecked(visible)
        self.act_pages_panel.toggled.connect(self._on_pages_toggled)
        self.pages.visibilityChanged.connect(self._on_pages_visibility)
        self.pages.navigate.connect(self._on_page_clicked)
        self.pages.reorderRequested.connect(self.reorder)
        self.pages.actionRequested.connect(self.page_action)
        w.toolbar.insertAction(w.act_open, self.act_pages_panel)

    # -- wiring a tab ---------------------------------------------------------------

    def connect_tab(self, tab) -> None:
        view = tab.view
        active = self.w._when_active
        view.markupRequested.connect(active(tab, self._on_markup))
        view.redactRequested.connect(active(tab, self._on_redact))
        view.shapeRequested.connect(active(tab, self._on_shape))
        view.lineRequested.connect(active(tab, self._on_line))
        view.inkRequested.connect(active(tab, self._on_ink))
        view.noteRequested.connect(active(tab, self._on_note))
        view.fieldActivated.connect(active(tab, self._on_field))
        view.annotMenuRequested.connect(active(tab, self._on_annot_menu))
        view.pageMenuRequested.connect(active(tab, self._on_page_menu))
        view.annotEditRequested.connect(active(tab, self.edit_annotation))
        view.annotGeometryChanged.connect(active(tab, self._on_geometry))
        view.annotDeleteRequested.connect(active(tab, self._on_delete))
        view.selectionChanged.connect(active(tab, self._on_selection))
        view.pageChanged.connect(active(tab, self.pages.set_current_page))

    def on_tab_changed(self, tab) -> None:
        if tab is None or tab.doc is None:
            self.pages.set_document(None)
            return
        self.push_draw_style()
        self.pages.set_document(tab.doc, tab.view.current_page)

    def on_document_changed(self, pno: int) -> None:
        """The window's page-dirty handler calls this after redrawing the canvas."""
        doc = self.doc
        if pno == WHOLE_DOCUMENT or doc is None:
            self.pages.set_document(doc, self.current_page())
        else:
            self.pages.refresh_page(pno)

    def update_enabled(self, has_doc: bool) -> None:
        for action in list(self.tool_actions) + self.doc_actions:
            action.setEnabled(has_doc)
        for widget in (self.draw_color_button, self.width_spin, *self.tool_buttons.values()):
            widget.setEnabled(has_doc)
        doc = self.doc
        if has_doc and doc is not None:
            self.act_unprotect.setEnabled(doc.is_encrypted)
            self.act_reset_form.setEnabled(doc.has_forms)

    # -- tools ------------------------------------------------------------------

    def tool_for(self, action: QAction | None) -> Tool | None:
        return self.tool_actions.get(action)

    def tool_hint(self, action: QAction) -> str:
        return self._tool_hints.get(action, "")

    @Slot()
    def push_draw_style(self, *_args) -> None:
        color = self.draw_color_button.color()
        width = self.width_spin.value()
        view = self.view
        if view is not None:
            view.set_draw_style(color, width)
        self.w.store.set_setting("draw_color", color)
        self.w.store.set_setting("draw_width", str(width))

    def _draw_rgb(self) -> tuple[float, float, float]:
        color = QColor(self.draw_color_button.color())
        return (color.redF(), color.greenF(), color.blueF())

    def choose_stamp(self, index: int) -> None:
        self.stamp_choice = max(0, min(len(STAMPS) - 1, int(index)))
        self.act_stamp.setText(f"Stamp: {STAMPS[self.stamp_choice]}")
        self.act_stamp.setChecked(True)

    def use_image(self, data: bytes) -> None:
        """Pick up the picture tool with this picture (PNG/JPEG bytes)."""
        self.image_bytes = data
        image = QImage.fromData(data)
        if not image.isNull() and self.view is not None:
            self.view.image_aspect = image.width() / max(1, image.height())
        previous, self.prompt_for_images = self.prompt_for_images, False
        try:
            self.act_image.setChecked(True)
        finally:
            self.prompt_for_images = previous

    def use_signature(self, png: bytes) -> None:
        self.signature = png
        self.use_image(png)
        self._status("Sign: click or drag where your signature goes")

    def _on_image_action(self, checked: bool) -> None:
        if not checked or not self.prompt_for_images:
            return
        path, _f = QFileDialog.getOpenFileName(self.w, "Choose a picture", self._start_dir(), PICTURE_FILTER)
        if not path:
            self.w.clear_tool()
            return
        self.use_image(Path(path).read_bytes())

    def _on_signature_action(self, checked: bool) -> None:
        if not checked or not self.prompt_for_images:
            return
        if self.signature:
            answer = QMessageBox.question(
                self.w,
                APP_NAME,
                "Use the signature you drew earlier?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.use_signature(self.signature)
                self.act_signature.setChecked(True)
                return
        dialog = SignatureDialog(self._start_dir(), self.w)
        if dialog.exec() != dialog.DialogCode.Accepted or not dialog.png():
            self.w.clear_tool()
            return
        self.use_signature(dialog.png())
        self.act_signature.setChecked(True)

    # -- canvas requests ------------------------------------------------------------

    def _push(self, command) -> bool:
        try:
            self.w.undo_stack.push(command)
        except PdfError as exc:
            QMessageBox.warning(self.w, APP_NAME, str(exc))
            return False
        except Exception as exc:  # MuPDF can refuse an odd page
            log.exception("edit failed")
            QMessageBox.warning(self.w, APP_NAME, f"That did not work:\n{exc}")
            return False
        return True

    def _add(self, pno: int, create, label: str) -> int | None:
        ref = AnnotRef(pno)
        if not self._push(AddAnnot(doc=self.doc, ref=ref, create=create, label=label)):
            return None
        return ref.xref

    @Slot(int, str, list)
    def _on_markup(self, pno: int, kind: str, rects: list) -> None:
        doc = self.doc
        boxes = _boxes(rects)
        if doc is None or not boxes:
            return
        color = self._draw_rgb()
        label = "Underline" if kind == "underline" else "Squiggly underline"
        self._add(pno, lambda: doc.add_text_markup(pno, kind, boxes, color), label)
        self._status(f"{label} added on page {pno + 1}")

    @Slot(int, list)
    def _on_redact(self, pno: int, rects: list) -> None:
        doc = self.doc
        boxes = _boxes(rects)
        if doc is None or not boxes:
            return

        def mark(document):
            page = document[pno]
            for box in boxes:
                annot = page.add_redact_annot(box, fill=(0, 0, 0))
                annot.set_info(title="Emberleaf")
                annot.update()
            return len(boxes)

        self._push(DocumentEdit(doc=doc, operation=mark, label="Mark for redaction", pno=pno))
        self._status(
            f"Marked {len(boxes)} line(s) for redaction. Nothing is removed until "
            "Document > Apply redactions."
        )

    @Slot(int, str, QRectF)
    def _on_shape(self, pno: int, kind: str, rect: QRectF) -> None:
        doc = self.doc
        if doc is None:
            return
        box = pymupdf.Rect(rect.left(), rect.top(), rect.right(), rect.bottom())
        if kind in ("rect", "ellipse"):
            color, width = self._draw_rgb(), self.width_spin.value()
            label = "Rectangle" if kind == "rect" else "Ellipse"
            xref = self._add(pno, lambda: doc.add_shape(pno, kind, box, color, width), label)
        elif kind == "stamp":
            stamp = self.stamp_choice
            xref = self._add(pno, lambda: doc.add_stamp(pno, box, stamp), "Stamp")
            label = f"{STAMPS[stamp]} stamp"
        elif kind == "image":
            if not self.image_bytes:
                self._status("Choose a picture first")
                return
            data = _upright(self.image_bytes, doc.rotation(pno))
            label = "Signature" if self.act_signature.isChecked() else "Picture"
            xref = self._add(pno, lambda: doc.add_stamp(pno, box, data), label)
        else:
            return
        if xref is not None:
            self.w.clear_tool()
            self.view.select_xref(pno, xref)
            self._status(f"{label} added on page {pno + 1}")

    @Slot(int, QPointF, QPointF, bool)
    def _on_line(self, pno: int, start: QPointF, end: QPointF, arrow: bool) -> None:
        doc = self.doc
        if doc is None:
            return
        a = pymupdf.Point(start.x(), start.y())
        b = pymupdf.Point(end.x(), end.y())
        color, width = self._draw_rgb(), self.width_spin.value()
        label = "Arrow" if arrow else "Line"
        self._add(pno, lambda: doc.add_line(pno, a, b, color, width, arrow), label)
        self._status(f"{label} added on page {pno + 1}")

    @Slot(int, list)
    def _on_ink(self, pno: int, points: list) -> None:
        doc = self.doc
        if doc is None or len(points) < 2:
            return
        color, width = self._draw_rgb(), self.width_spin.value()
        self._add(pno, lambda: doc.add_ink(pno, [points], color, width), "Drawing")
        self._status(f"Drawing added on page {pno + 1}")

    @Slot(int, QPointF)
    def _on_note(self, pno: int, point: QPointF, text: str | None = None) -> None:
        doc = self.doc
        if doc is None:
            return
        if text is None:
            text, ok = QInputDialog.getMultiLineText(self.w, "Sticky note", "Note text:")
            if not ok:
                return
        where = pymupdf.Point(point.x(), point.y())
        xref = self._add(pno, lambda: doc.add_note(pno, where, text), "Note")
        self.w.clear_tool()
        if xref is not None:
            self.view.select_xref(pno, xref)
        self._status(f"Note added on page {pno + 1}")

    @Slot(int, int, QPointF)
    def _on_field(self, pno: int, xref: int, where: QPointF, value=None) -> None:
        """Fill one form field: tick boxes toggle, lists and text ask for a value."""
        doc = self.doc
        if doc is None:
            return
        field = next((f for f in doc.form_fields(pno) if f.xref == xref), None)
        if field is None:
            return
        if field.readonly:
            self._status(f"The field {field.name or ''} is read-only")
            return
        if value is None:
            if field.kind == "checkbox":
                value = not field.checked
            elif field.kind == "radio":
                value = True
            elif field.kind in ("combobox", "listbox") and field.choices:
                labels = [c[1] if isinstance(c, tuple) else c for c in field.choices]
                exports = [c[0] if isinstance(c, tuple) else c for c in field.choices]
                current = exports.index(field.value) if field.value in exports else 0
                choice, ok = QInputDialog.getItem(
                    self.w, "Fill in", field.name or "Choose", labels, current, False
                )
                if not ok:
                    return
                value = exports[labels.index(choice)] if choice in labels else choice
            elif field.kind == "text":
                if field.multiline:
                    value, ok = QInputDialog.getMultiLineText(
                        self.w, "Fill in", field.name or "Text", field.value
                    )
                else:
                    value, ok = QInputDialog.getText(
                        self.w, "Fill in", field.name or "Text", QLineEdit.EchoMode.Normal, field.value
                    )
                if not ok:
                    return
            else:
                self._status("Emberleaf cannot fill this kind of field")
                return
        self._push(
            DocumentEdit(
                doc=doc,
                operation=lambda _document: doc.set_field_value(pno, xref, value),
                label="Fill in form",
                pno=pno,
            )
        )
        self._status(f"Filled in {field.name or 'the field'}")

    @Slot(int, int)
    def _on_selection(self, pno: int, xref: int) -> None:
        view = self.view
        annot = view.selected_any if view is not None and pno >= 0 else None
        if annot is None or view.selected_annot is not None:
            return
        if annot.movable:
            self._status(f"{annot.kind} selected - drag to move, handles to resize, Del to delete")
        else:
            self._status(f"{annot.kind} selected - Del to delete, double-click for properties")

    @Slot(int, int, QRectF, QRectF)
    def _on_geometry(self, pno: int, xref: int, old: QRectF, new: QRectF) -> None:
        doc = self.doc
        if (
            doc is None
            or doc.find_text_annot(pno, xref) is not None
            or doc.find_redact_annot(pno, xref) is not None
            or doc.find_markup_annot(pno, xref) is not None
        ):
            return  # text boxes are the window's own business
        annot = doc.find_annot(pno, xref)
        if annot is None:
            return
        before = pymupdf.Rect(old.left(), old.top(), old.right(), old.bottom())
        after = pymupdf.Rect(new.left(), new.top(), new.right(), new.bottom())
        moved = abs(new.width() - old.width()) < 0.01 and abs(new.height() - old.height()) < 0.01
        self._push(
            UpdateAnnotRect(
                doc=doc,
                ref=self.w.undo_stack.refs.ref_for(pno, xref),
                before=before,
                after=after,
                label=f"{'Move' if moved else 'Resize'} {annot.kind.lower()}",
            )
        )
        self.view.select_xref(pno, xref)

    @Slot(int, int)
    def _on_delete(self, pno: int, xref: int) -> None:
        doc = self.doc
        if (
            doc is None
            or doc.find_text_annot(pno, xref) is not None
            or doc.find_redact_annot(pno, xref) is not None
            or doc.find_markup_annot(pno, xref) is not None
        ):
            return
        self.delete_annotation(pno, xref)

    def delete_annotation(self, pno: int, xref: int) -> None:
        doc = self.doc
        annot = doc.find_annot(pno, xref) if doc is not None else None
        if annot is None:
            return
        self.view.clear_selection()
        self._push(
            DocumentEdit(
                doc=doc,
                operation=lambda _document: doc.delete_annot(pno, xref),
                label=f"Delete {annot.kind.lower()}",
                pno=pno,
            )
        )
        self._status(f"{annot.kind} deleted")

    def edit_annotation(self, pno: int, xref: int, values: dict | None = None) -> None:
        """Change an annotation's colour, opacity or comment (a note's text)."""
        doc = self.doc
        annot = doc.find_annot(pno, xref) if doc is not None else None
        if annot is None:
            return
        if values is None:
            if annot.kind == "Text":
                text, ok = QInputDialog.getMultiLineText(
                    self.w, "Sticky note", "Note text:", annot.content
                )
                if not ok:
                    return
                values = {"content": text}
            else:
                color = None
                if annot.kind not in ("Stamp", "FreeText") and annot.color is not None:
                    color = QColor.fromRgbF(*annot.color).name()
                dialog = StylePropertiesDialog(annot.kind, color, annot.opacity, annot.content, self.w)
                if dialog.exec() != dialog.DialogCode.Accepted:
                    return
                values = dialog.values()
        self._push(
            DocumentEdit(
                doc=doc,
                operation=lambda _document: doc.set_annot_style(
                    pno,
                    xref,
                    color=values.get("color"),
                    opacity=values.get("opacity"),
                    content=values.get("content"),
                ),
                label=f"Change {annot.kind.lower()}",
                pno=pno,
            )
        )
        self.view.select_xref(pno, xref)

    @Slot(int, int, QPointF)
    def _on_annot_menu(self, pno: int, xref: int, where: QPointF) -> None:
        doc = self.doc
        annot = doc.find_annot(pno, xref) if doc is not None else None
        if annot is None:
            text = doc.find_text_annot(pno, xref) if doc is not None else None
            if text is None:
                return
            menu = QMenu(self.w)
            menu.addAction(self.w.act_edit_box)
            menu.addAction(self.w.act_delete)
            menu.exec(where.toPoint())
            return
        menu = QMenu(self.w)
        edit = menu.addAction("Edit note..." if annot.kind == "Text" else "Properties...")
        edit.triggered.connect(lambda: self.edit_annotation(pno, xref))
        menu.addSeparator()
        delete = menu.addAction("Delete")
        delete.triggered.connect(lambda: self.delete_annotation(pno, xref))
        menu.exec(where.toPoint())

    @Slot(int, QPointF)
    def _on_page_menu(self, pno: int, where: QPointF) -> None:
        menu = page_menu(self.w, [pno], self.page_action)
        menu.exec(where.toPoint())

    # -- page organisation -----------------------------------------------------------

    def _edit(self, operation, label: str, pno: int = WHOLE_DOCUMENT):
        """Run a whole-document edit through the undo stack. Returns its result, or None."""
        doc = self.doc
        if doc is None:
            return None
        command = DocumentEdit(doc=doc, operation=operation, label=label, pno=pno)
        if not self._push(command):
            return None
        return command.result if command.result is not None else True

    def _go(self, pno: int) -> None:
        view = self.view
        if view is not None and view.page_count:
            view.goto_page(max(0, min(pno, view.page_count - 1)))

    def rotate(self, degrees: int, pages: list[int] | None = None) -> None:
        pages = pages if pages is not None else self.chosen_pages()
        current = self.current_page()
        if self._edit(lambda d: ops.rotate_pages(d, pages, degrees), "Rotate pages"):
            self._go(current)
            self._status(f"Turned {_count(pages)}")

    def rotate_dialog(self) -> None:
        doc = self.doc
        if doc is None:
            return
        dialog = RotateDialog(doc.page_count, self.current_page(), self._selection(), self.w)
        if dialog.exec() == dialog.DialogCode.Accepted:
            values = dialog.values()
            self.rotate(values["degrees"], values["pages"])

    def delete_pages(self, pages: list[int]) -> None:
        doc = self.doc
        if doc is None or not pages:
            return
        if len(set(pages)) >= doc.page_count:
            QMessageBox.information(self.w, APP_NAME, "A PDF needs at least one page.")
            return
        first = min(pages)
        if self._edit(lambda d: ops.delete_pages(d, pages), "Delete pages"):
            self._go(first)
            self._status(f"Deleted {_count(pages)}")

    def delete_pages_dialog(self) -> None:
        doc = self.doc
        if doc is None:
            return
        dialog = PagesDialog("Delete pages", "Delete", doc.page_count, self.current_page(), self._selection(), self.w)
        if dialog.exec() == dialog.DialogCode.Accepted:
            self.delete_pages(dialog.values()["pages"])

    def duplicate_pages(self, pages: list[int]) -> None:
        result = self._edit(lambda d: ops.duplicate_pages(d, pages), "Duplicate pages")
        if result:
            self._go(result[0] if isinstance(result, list) and result else self.current_page())
            self._status(f"Duplicated {_count(pages)}")

    def move(self, pages: list[int], step: int) -> None:
        doc = self.doc
        if doc is None or not pages:
            return
        pages = sorted(set(pages))
        if step < 0:
            before = max(0, pages[0] - 1)
        else:
            before = min(doc.page_count, pages[-1] + 2)
        self.move_to(pages, before)

    def move_to(self, pages: list[int], before: int) -> None:
        result = self._edit(lambda d: ops.move_pages(d, pages, before), "Move pages")
        if isinstance(result, list) and result:
            self._go(result[0])
            self._status(f"Moved {_count(pages)}")

    def reorder(self, order: list[int]) -> None:
        if self._edit(lambda d: ops.reorder_pages(d, order), "Reorder pages"):
            self._status("Pages reordered")

    def reverse_pages(self) -> None:
        if self._edit(lambda d: ops.reverse_pages(d), "Reverse pages"):
            self._go(0)
            self._status("Page order reversed")

    def insert_blank(self, at: int | None = None, count: int = 1, size=None) -> None:
        doc = self.doc
        if doc is None:
            return
        if at is None:
            dialog = InsertBlankDialog(doc.page_count, self.current_page(), self.w)
            if dialog.exec() != dialog.DialogCode.Accepted:
                return
            values = dialog.values()
            at, count, size = values["at"], values["count"], values["size"]
        result = self._edit(lambda d: ops.insert_blank_pages(d, at, count, size), "Insert blank pages")
        if result:
            self._go(at)
            self._status(f"Inserted {count} blank page{'s' if count != 1 else ''}")

    def insert_from_file(self, path: str | None = None, at: int | None = None, pages: str | None = None) -> None:
        doc = self.doc
        if doc is None:
            return
        if path is None:
            path, _f = QFileDialog.getOpenFileName(
                self.w, "Insert pages from", self._start_dir(), MergeDialog.FILTER
            )
            if not path:
                return
            dialog = InsertFileDialog(path, doc.page_count, self.current_page(), self.w)
            if dialog.exec() != dialog.DialogCode.Accepted:
                return
            values = dialog.values()
            at, pages = values["at"], values["pages"]
        at = doc.page_count if at is None else at
        password = self._password_for(path)
        result = self._edit(
            lambda d: ops.insert_file(d, path, at, pages, password), f"Insert {Path(path).name}"
        )
        if result:
            self._go(at)
            added = len(result) if isinstance(result, list) else 0
            self._status(f"Inserted {added} page{'s' if added != 1 else ''} from {Path(path).name}")

    def crop(self, pages: list[int], left: float, top: float, right: float, bottom: float) -> None:
        current = self.current_page()
        if self._edit(lambda d: ops.crop_pages(d, pages, left, top, right, bottom), "Crop pages"):
            self._go(current)
            self._status(f"Cropped {_count(pages)}")

    def crop_dialog(self, pages: list[int] | None = None) -> None:
        doc = self.doc
        if doc is None:
            return
        dialog = CropDialog(doc.page_count, self.current_page(), pages or self._selection(), self.w)
        if dialog.exec() == dialog.DialogCode.Accepted:
            values = dialog.values()
            self.crop(values["pages"], values["left"], values["top"], values["right"], values["bottom"])

    def page_action(self, name: str, pages: list) -> None:
        """One entry of the page menu (pages dock or canvas)."""
        pages = sorted(int(p) for p in pages)
        if not pages or self.doc is None:
            return
        if name == "rotate_right":
            self.rotate(90, pages)
        elif name == "rotate_left":
            self.rotate(-90, pages)
        elif name == "rotate_180":
            self.rotate(180, pages)
        elif name == "duplicate":
            self.duplicate_pages(pages)
        elif name == "move_up":
            self.move(pages, -1)
        elif name == "move_down":
            self.move(pages, 1)
        elif name == "move_first":
            self.move_to(pages, 0)
        elif name == "move_last":
            self.move_to(pages, self.doc.page_count)
        elif name == "insert_blank_before":
            self.insert_blank(pages[0], 1, None)
        elif name == "insert_blank_after":
            self.insert_blank(pages[-1] + 1, 1, None)
        elif name == "insert_file":
            self.insert_from_file_at(pages[-1] + 1)
        elif name == "extract":
            self.extract_pages(pages)
        elif name == "export_images":
            self.export_page_images(pages=pages)
        elif name == "crop":
            self.crop_dialog(pages)
        elif name == "delete":
            self.delete_pages(pages)

    def insert_from_file_at(self, at: int) -> None:
        path, _f = QFileDialog.getOpenFileName(
            self.w, "Insert pages from", self._start_dir(), MergeDialog.FILTER
        )
        if path:
            self.insert_from_file(path, at, None)

    def _selection(self) -> list[int]:
        return self.pages.selected_pages() if self.pages.isVisible() else []

    # -- whole-document edits ---------------------------------------------------------

    def stamp_text(self, **values) -> None:
        doc = self.doc
        if doc is None:
            return
        filename = doc.path.name if doc.path is not None else doc.display_name
        current = self.current_page()
        count = self._edit(
            lambda d: ops.stamp_text(d, filename=filename, **values), "Add page text"
        )
        if count:
            self._go(current)
            self._status(f"Added text to {count} page{'s' if count != 1 else ''}")

    def stamp_dialog(self, mode: str = "numbers") -> None:
        doc = self.doc
        if doc is None:
            return
        dialog = StampTextDialog(doc.page_count, self.current_page(), mode, self.w)
        if dialog.exec() == dialog.DialogCode.Accepted:
            self.stamp_text(**dialog.values())

    def watermark(self, **values) -> None:
        current = self.current_page()
        count = self._edit(lambda d: ops.add_watermark(d, **values), "Add watermark")
        if count:
            self._go(current)
            self._status(f"Watermarked {count} page{'s' if count != 1 else ''}")

    def watermark_dialog(self) -> None:
        doc = self.doc
        if doc is None:
            return
        dialog = WatermarkDialog(doc.page_count, self.current_page(), self.w)
        if dialog.exec() == dialog.DialogCode.Accepted:
            self.watermark(**dialog.values())

    def set_metadata(self, values: dict[str, str]) -> None:
        if self._edit(lambda d: ops.set_metadata(d, values), "Change properties", pno=0):
            self._status("Document properties updated")

    def edit_metadata(self) -> None:
        doc = self.doc
        if doc is None:
            return
        dialog = MetadataDialog(doc.metadata, self.w)
        if dialog.exec() == dialog.DialogCode.Accepted:
            self.set_metadata(dialog.values())

    def flatten(self, confirm: bool = True) -> None:
        if self.doc is None:
            return
        if confirm and not self._confirm(
            "Flatten makes every annotation and form field part of the page. They can no "
            "longer be moved or edited (Undo still works until you close the file)."
        ):
            return
        current = self.current_page()
        if self._edit(lambda d: ops.flatten(d), "Flatten"):
            self._go(current)
            self._status("Annotations and forms are now part of the pages")

    def find_and_redact(self, needle: str | None = None, pages: list[int] | None = None) -> int:
        doc = self.doc
        if doc is None:
            return 0
        if needle is None:
            dialog = RedactSearchDialog(doc.page_count, self.current_page(), self.w)
            if dialog.exec() != dialog.DialogCode.Accepted:
                return 0
            values = dialog.values()
            needle, pages = values["needle"], values["pages"]
        count = self._edit(
            lambda d: ops.mark_text_for_redaction(d, needle, pages), "Mark for redaction"
        )
        count = count if isinstance(count, int) and count is not True else 0
        self._status(
            f"Marked {count} match{'es' if count != 1 else ''} for redaction"
            + (" - Document > Apply redactions removes them" if count else "")
        )
        return count

    def apply_redactions(self, confirm: bool = True) -> int:
        doc = self.doc
        if doc is None:
            return 0
        pending = _redactions(doc)
        if not pending:
            QMessageBox.information(
                self.w,
                APP_NAME,
                "Nothing is marked for redaction. Use the Redact tool or Find and redact first.",
            )
            return 0
        if confirm and not self._confirm(
            f"Permanently remove what is under {pending} redaction mark"
            f"{'s' if pending != 1 else ''}? The text and pictures beneath are deleted "
            "from the file when you save."
        ):
            return 0
        current = self.current_page()
        if not self._edit(lambda d: ops.apply_redactions(d), "Apply redactions"):
            return 0
        self._go(current)
        self._status(f"Applied {pending} redaction{'s' if pending != 1 else ''}")
        return pending

    def sanitize(self, confirm: bool = True) -> None:
        if self.doc is None:
            return
        if confirm and not self._confirm(
            "Remove the document's metadata, scripts, attached files, hidden layers' "
            "leftovers and thumbnails?"
        ):
            return
        if self._edit(lambda d: ops.scrub(d), "Remove hidden information"):
            self._status("Hidden information removed")

    def reset_form(self) -> None:
        doc = self.doc
        if doc is None or not doc.has_forms:
            return
        if self._edit(lambda _d: doc.reset_form(), "Clear form"):
            self._status("Form cleared")

    # -- new files ------------------------------------------------------------------------

    def _save_path(self, title: str, suggested: str) -> str:
        path, _f = QFileDialog.getSaveFileName(self.w, title, suggested, PDF_FILTER)
        if path and not path.lower().endswith(".pdf"):
            path += ".pdf"
        return path

    def _write_new(self, document, path: str, options: ops.SaveOptions | None = None, open_it: bool = True) -> bool:
        try:
            ops.save_document(document, path, options or ops.SaveOptions(subset_fonts=False))
        except ops.OpsError as exc:
            QMessageBox.warning(self.w, APP_NAME, str(exc))
            return False
        finally:
            document.close()
        if open_it:
            self.w.open_path(path)
        return True

    def combine_files(self, paths: list[str] | None = None, out_path: str | None = None, bookmarks: bool = True) -> bool:
        first: list[str] = []
        if self.doc is not None and self.doc.path is not None:
            first = [str(self.doc.path)]
        if paths is None:
            dialog = MergeDialog(self._start_dir(), first, parent=self.w)
            if dialog.exec() != dialog.DialogCode.Accepted:
                return False
            values = dialog.values()
            paths, bookmarks = values["paths"], values["bookmarks"]
        if out_path is None:
            out_path = self._save_path("Save the combined PDF as", str(Path(self._start_dir()) / "combined.pdf"))
            if not out_path:
                return False
        passwords = {p: self._password_for(p) for p in paths}
        try:
            merged = ops.merge_files(paths, {k: v for k, v in passwords.items() if v}, bookmarks)
        except ops.OpsError as exc:
            QMessageBox.warning(self.w, APP_NAME, str(exc))
            return False
        return self._write_new(merged, out_path)

    def images_to_pdf(self, paths: list[str] | None = None, out_path: str | None = None, page_size: str | None = None) -> bool:
        if paths is None:
            paths, _f = QFileDialog.getOpenFileNames(self.w, "Pictures to make into a PDF", self._start_dir(), PICTURE_FILTER)
            if not paths:
                return False
        if out_path is None:
            out_path = self._save_path("Save the PDF as", str(Path(paths[0]).with_suffix(".pdf")))
            if not out_path:
                return False
        try:
            document = ops.images_to_pdf(paths, page_size)
        except ops.OpsError as exc:
            QMessageBox.warning(self.w, APP_NAME, str(exc))
            return False
        return self._write_new(document, out_path)

    def _copy(self):
        """A private copy of the document as it stands, unsaved edits included."""
        return pymupdf.open("pdf", self.doc.snapshot())

    def extract_pages(self, pages: list[int] | None = None, out_path: str | None = None, open_it: bool = True) -> bool:
        doc = self.doc
        if doc is None:
            return False
        if pages is None:
            dialog = PagesDialog("Extract pages", "Extract", doc.page_count, self.current_page(), self._selection(), self.w)
            if dialog.exec() != dialog.DialogCode.Accepted:
                return False
            pages = dialog.values()["pages"]
        if out_path is None:
            suggested = Path(self._start_dir()) / f"{self._stem()}-pages-{ops.format_ranges(pages).replace(', ', '_')}.pdf"
            out_path = self._save_path("Save the extracted pages as", str(suggested))
            if not out_path:
                return False
        with doc.lock:
            source = self._copy()
        try:
            extracted = ops.extract_pages(source, pages)
        finally:
            source.close()
        return self._write_new(extracted, out_path, open_it=open_it)

    def split_document(self, plan: ops.SplitPlan | None = None, folder: str | None = None, stem: str | None = None) -> list[Path]:
        doc = self.doc
        if doc is None:
            return []
        if plan is None:
            with doc.lock:
                has_marks = bool(doc.doc.get_toc())
            dialog = SplitDialog(doc.page_count, self._start_dir(), self._stem(), has_marks, self.w)
            if dialog.exec() != dialog.DialogCode.Accepted:
                return []
            values = dialog.values()
            plan, folder, stem = values["plan"], values["folder"], values["stem"]
        with doc.lock:
            source = self._copy()
        try:
            written = ops.split_to_files(source, folder or self._start_dir(), plan, stem or self._stem())
        except ops.OpsError as exc:
            QMessageBox.warning(self.w, APP_NAME, str(exc))
            return []
        finally:
            source.close()
        self._status(f"Wrote {len(written)} file{'s' if len(written) != 1 else ''} to {folder}")
        return written

    def save_copy(self, path: str, options: ops.SaveOptions) -> Path | None:
        """Write the document as it stands to ``path`` with ``options``; the tab is unchanged."""
        doc = self.doc
        if doc is None:
            return None
        with doc.lock:
            copy = self._copy()
        try:
            if copy.needs_pass:
                copy.authenticate(doc.password)
            return ops.save_document(copy, path, options)
        except ops.OpsError as exc:
            QMessageBox.warning(self.w, APP_NAME, str(exc))
            return None
        finally:
            copy.close()

    def optimize_copy(self, values: dict | None = None, out_path: str | None = None) -> Path | None:
        doc = self.doc
        if doc is None:
            return None
        if values is None:
            dialog = OptimizeDialog(self.w)
            if dialog.exec() != dialog.DialogCode.Accepted:
                return None
            values = dialog.values()
        if out_path is None:
            out_path = self._save_path("Save the smaller copy as", str(Path(self._start_dir()) / f"{self._stem()}-small.pdf"))
            if not out_path:
                return None
        written = self.save_copy(out_path, ops.SaveOptions(**values))
        if written is not None:
            before = doc.path.stat().st_size if doc.path is not None and doc.path.exists() else 0
            after = written.stat().st_size
            if before:
                self._status(f"Saved {written.name}: {_size(before)} to {_size(after)}")
            else:
                self._status(f"Saved {written.name} ({_size(after)})")
        return written

    def protect_copy(self, values: dict | None = None, out_path: str | None = None) -> Path | None:
        if self.doc is None:
            return None
        if values is None:
            dialog = SecurityDialog(self.w)
            if dialog.exec() != dialog.DialogCode.Accepted:
                return None
            values = dialog.values()
        if out_path is None:
            out_path = self._save_path("Save the protected copy as", str(Path(self._start_dir()) / f"{self._stem()}-protected.pdf"))
            if not out_path:
                return None
        written = self.save_copy(out_path, ops.SaveOptions(subset_fonts=False, **values))
        if written is not None:
            self._status(f"Saved a password-protected copy: {written.name}")
        return written

    def unprotect_copy(self, out_path: str | None = None) -> Path | None:
        if self.doc is None:
            return None
        if out_path is None:
            out_path = self._save_path("Save the copy without a password as", str(Path(self._start_dir()) / f"{self._stem()}-unlocked.pdf"))
            if not out_path:
                return None
        written = self.save_copy(out_path, ops.SaveOptions(subset_fonts=False, decrypt=True))
        if written is not None:
            self._status(f"Saved {written.name} without a password")
        return written

    def export_page_images(self, values: dict | None = None, pages: list[int] | None = None) -> list[Path]:
        doc = self.doc
        if doc is None:
            return []
        if values is None:
            dialog = ExportImagesDialog(doc.page_count, self.current_page(), self._start_dir(), self._stem(), pages or self._selection(), self.w)
            if dialog.exec() != dialog.DialogCode.Accepted:
                return []
            values = dialog.values()
        with doc.lock:
            written = ops.export_images(
                doc.doc, values["folder"], values["pages"], values["dpi"], values["fmt"], values["stem"]
            )
        self._status(f"Exported {len(written)} picture{'s' if len(written) != 1 else ''} to {values['folder']}")
        return written

    def export_text(self, out_path: str | None = None) -> Path | None:
        doc = self.doc
        if doc is None:
            return None
        if out_path is None:
            out_path, _f = QFileDialog.getSaveFileName(
                self.w, "Save the text as", str(Path(self._start_dir()) / f"{self._stem()}.txt"), "Text (*.txt)"
            )
            if not out_path:
                return None
        with doc.lock:
            text = ops.export_text(doc.doc)
        Path(out_path).write_text(text, encoding="utf-8")
        self._status(f"Saved the text to {Path(out_path).name}")
        return Path(out_path)

    def extract_embedded_images(self, folder: str | None = None) -> list[Path]:
        doc = self.doc
        if doc is None:
            return []
        if folder is None:
            folder = QFileDialog.getExistingDirectory(self.w, "Save the pictures into", self._start_dir())
            if not folder:
                return []
        with doc.lock:
            written = ops.extract_images(doc.doc, folder)
        self._status(f"Saved {len(written)} picture{'s' if len(written) != 1 else ''} to {folder}")
        return written

    # -- printing ----------------------------------------------------------------------

    def print_document(self, printer=None) -> bool:
        doc = self.doc
        if doc is None:
            return False
        if printer is None:
            dialog = self.w.print_document()
            return dialog is not None and bool(dialog.result())
        return print_pages(doc, printer)

    # -- small helpers -------------------------------------------------------------------

    def _confirm(self, text: str) -> bool:
        answer = QMessageBox.question(
            self.w,
            APP_NAME,
            text,
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return answer == QMessageBox.StandardButton.Ok

    def _password_for(self, path: str) -> str | None:
        """Ask for a password if ``path`` is a locked PDF; None when it is not locked."""
        if Path(path).suffix.lower() != ".pdf":
            return None
        try:
            probe = pymupdf.open(path)
        except Exception:
            return None
        try:
            if not probe.needs_pass:
                return None
            for _attempt in range(3):
                password = self.ask_password(Path(path).name)
                if password is None:
                    return None
                if probe.authenticate(password):
                    return password
            return None
        finally:
            probe.close()

    def ask_password(self, name: str, wrong: bool = False) -> str | None:
        """Ask for a document's password. Tests replace this."""
        label = f"{name} is password protected.\nPassword:"
        if wrong:
            label = f"That password does not open {name}.\nPassword:"
        text, ok = QInputDialog.getText(self.w, "Password", label, QLineEdit.EchoMode.Password)
        return text if ok else None

    def _on_pages_toggled(self, checked: bool) -> None:
        self.pages.setVisible(checked)
        if checked:
            self.pages.raise_()
        self.w.store.set_setting("pages_visible", "1" if checked else "0")

    def _on_pages_visibility(self, _visible: bool) -> None:
        """Keep the toggle in step when the dock is closed by its own button.

        A dock that shares a tab with the chapters reports itself invisible when the
        other tab is raised, so only an actual close unticks the toggle.
        """
        shown = not self.pages.isHidden()
        if self.act_pages_panel.isChecked() == shown:
            return
        self.act_pages_panel.blockSignals(True)
        self.act_pages_panel.setChecked(shown)
        self.act_pages_panel.blockSignals(False)
        self.w.store.set_setting("pages_visible", "1" if shown else "0")

    def _on_page_clicked(self, pno: int) -> None:
        self._go(pno)
        self.w._sync_page_widgets(pno)


def print_pages(doc: PdfDocument, printer, pages: list[int] | None = None) -> bool:
    """Send pages to ``printer``, each scaled to fit the paper and centred."""
    from PySide6.QtPrintSupport import QPrinter

    count = doc.page_count
    if pages is None:
        first, last = printer.fromPage(), printer.toPage()
        if first and last:
            pages = list(range(first - 1, min(last, count)))
        else:
            pages = list(range(count))
    if not pages:
        return False
    dpi = max(150, min(printer.resolution(), 300))
    painter = QPainter()
    if not painter.begin(printer):
        return False
    try:
        for index, pno in enumerate(pages):
            if index:
                printer.newPage()
            with doc.lock:
                page = doc.doc[pno]
                pix = page.get_pixmap(dpi=dpi, alpha=False, annots=True)
                samples, width, height, stride = pix.samples, pix.width, pix.height, pix.stride
            image = QImage(samples, width, height, stride, QImage.Format.Format_RGB888).copy()
            area = printer.pageRect(QPrinter.Unit.DevicePixel)
            target = QRectF(0, 0, area.width(), area.height())
            scale = min(target.width() / image.width(), target.height() / image.height())
            w, h = image.width() * scale, image.height() * scale
            painter.drawImage(
                QRectF((target.width() - w) / 2, (target.height() - h) / 2, w, h), image
            )
    finally:
        painter.end()
    return True


def _boxes(rects: list) -> list:
    return [
        pymupdf.Rect(r.left(), r.top(), r.right(), r.bottom())
        for r in rects
        if r.width() > 0.5 and r.height() > 0.5
    ]


def _upright(data: bytes, rotation: int) -> bytes:
    """Turn a picture so it reads upright on a page that is displayed turned."""
    if not rotation:
        return data
    image = QImage.fromData(data)
    if image.isNull():
        return data
    turned = image.transformed(QTransform().rotate(-rotation))
    return image_png_bytes(turned)


def _redactions(doc: PdfDocument) -> int:
    with doc.lock:
        return ops.redaction_count(doc.doc)


def _count(pages: list[int]) -> str:
    if len(pages) == 1:
        return f"page {pages[0] + 1}"
    return f"{len(pages)} pages"


def _size(nbytes: int) -> str:
    if nbytes >= 1024 * 1024:
        return f"{nbytes / (1024 * 1024):.1f} MB"
    return f"{max(1, nbytes // 1024)} KB"
