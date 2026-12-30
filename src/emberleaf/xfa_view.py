"""Interactive PySide6 form editor for XFA (XML Forms Architecture) PDFs.

Replicates the continuous US Letter page modality of PDF-XChange Editor / Adobe
Acrobat for Dynamic XFA forms (such as FDA eSTAR templates):

- Renders exact XFA ``position`` subforms (e.g., Page 1 Header & Key) at their
  template ``(x, y, w, h)`` coordinates.
- Packs XFA ``lr-tb`` subforms into multi-column horizontal rows respecting
  exact template widths, ``caption`` reserves, red/green/grey indicator bars,
  inline ``Add Attachment`` buttons, and clickable blue ``?`` Help Text popups.
- Flows content continuously across uniform ``612 × 792 pt`` (``816 × 1056 px``)
  US Letter white pages with automatic pagination and ``Page N of M`` footers.
- Saves every edit back into the PDF's ``/AcroForm /XFA`` ``datasets`` XML
  packet via :class:`~emberleaf.document.PdfDocument`.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .xfa import (
    DataPath,
    XfaButton,
    XfaDocument,
    XfaField,
    XfaGroup,
    XfaImageBlock,
    XfaSection,
    XfaTextBlock,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .document import PdfDocument

#: 96-DPI conversion factor from PDF points (1/72 in) to screen pixels.
PT_TO_PX = 96.0 / 72.0
#: Default US Letter page dimensions at 96 DPI (612 × 792 pt).
PAGE_WIDTH_PX = round(612.0 * PT_TO_PX)   # 816 px
PAGE_HEIGHT_PX = round(792.0 * PT_TO_PX)  # 1056 px


def _pt(val_pt: float) -> int:
    """Convert points to integer pixels at 96 DPI."""
    if val_pt <= 0.0:
        return 0
    return max(1, round(val_pt * PT_TO_PX))


def _format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _contrast_ink(bg_hex: str) -> str:
    """Return high-contrast dark or light ink for a ``#rrggbb`` background."""
    hx = bg_hex.lstrip("#")
    if len(hx) != 6:
        return "#111827"
    try:
        r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
    except ValueError:
        return "#111827"
    luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
    return "#111827" if luminance > 0.45 else "#ffffff"


class _CommittingPlainTextEdit(QPlainTextEdit):
    """QPlainTextEdit that emits ``editingFinished`` when focus leaves."""

    editingFinished = Signal()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.editingFinished.emit()


class XfaAttachmentsDialog(QDialog):
    """Manage files embedded inside the PDF (used by FDA eSTAR attachments)."""

    attachmentsChanged = Signal()

    def __init__(self, doc: "PdfDocument", parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Embedded PDF Attachments")
        self.resize(540, 360)
        self._doc = doc

        layout = QVBoxLayout(self)
        info = QLabel(
            "Files attached here are stored directly inside the PDF's embedded "
            "files table and saved when you save the document.",
            self,
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        self._list = QListWidget(self)
        layout.addWidget(self._list, 1)

        btn_row = QHBoxLayout()
        self._btn_add = QPushButton("Attach File...", self)
        self._btn_extract = QPushButton("Save As...", self)
        self._btn_remove = QPushButton("Remove", self)
        self._btn_add.clicked.connect(self._on_add)
        self._btn_extract.clicked.connect(self._on_extract)
        self._btn_remove.clicked.connect(self._on_remove)
        btn_row.addWidget(self._btn_add)
        btn_row.addWidget(self._btn_extract)
        btn_row.addWidget(self._btn_remove)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        box.rejected.connect(self.accept)
        box.accepted.connect(self.accept)
        layout.addWidget(box)

        self._list.currentRowChanged.connect(self._update_buttons)
        self._reload()

    def _reload(self) -> None:
        self._list.clear()
        for entry in self._doc.embedded_files():
            name = str(entry.get("name", ""))
            size = int(entry.get("size", 0) or 0)
            desc = str(entry.get("desc", "") or "")
            label = f"{name}  ({_format_size(size)})"
            if desc:
                label = f"{label} — {desc}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, name)
            self._list.addItem(item)
        self._update_buttons()

    def _selected_name(self) -> str | None:
        item = self._list.currentItem()
        if item is None:
            return None
        return str(item.data(Qt.ItemDataRole.UserRole))

    def _update_buttons(self) -> None:
        has_sel = self._selected_name() is not None
        self._btn_extract.setEnabled(has_sel)
        self._btn_remove.setEnabled(has_sel)

    def _on_add(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select file(s) to attach to PDF", "", "All Files (*)"
        )
        if not paths:
            return
        added = False
        for raw in paths:
            p = Path(raw)
            try:
                data = p.read_bytes()
                self._doc.add_embedded_file(p.name, data)
                added = True
            except Exception as exc:
                QMessageBox.warning(
                    self, "Attach Failed", f"Could not attach {p.name}:\n{exc}"
                )
        if added:
            self._reload()
            self.attachmentsChanged.emit()

    def _on_extract(self) -> None:
        name = self._selected_name()
        if not name:
            return
        dest, _ = QFileDialog.getSaveFileName(self, "Save Attachment As", name)
        if not dest:
            return
        try:
            data = self._doc.get_embedded_file(name)
            Path(dest).write_bytes(data)
        except Exception as exc:
            QMessageBox.warning(
                self, "Save Failed", f"Could not extract {name}:\n{exc}"
            )

    def _on_remove(self) -> None:
        name = self._selected_name()
        if not name:
            return
        if self._doc.remove_embedded_file(name):
            self._reload()
            self.attachmentsChanged.emit()


class _HelpTextDialog(QDialog):
    """Clean popup dialog displaying regulatory Help Text for XFA ``?`` buttons."""

    def __init__(self, title: str, body: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(title or "Help Text")
        self.resize(520, 320)
        lay = QVBoxLayout(self)
        browser = QTextBrowser(self)
        browser.setOpenExternalLinks(True)
        browser.setPlainText(body or "No additional help text is defined for this item.")
        lay.addWidget(browser, 1)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok, self)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.accept)
        lay.addWidget(box)


class XfaFormView(QWidget):
    """PDF-XChange-style continuous US Letter interactive XFA form renderer."""

    #: ``(data_path, before, after, label)``
    fieldChanged = Signal(object, str, str, str)
    #: Emitted after structural XFA edits (repeating row add/remove, XML import, attachments).
    structureChanged = Signal(str)
    #: Emitted when the user clicks "PDF View" to inspect the underlying PDF canvas.
    switchToPdfRequested = Signal()

    def __init__(self, doc: "PdfDocument", parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("xfaFormView")
        self._doc = doc
        self._xfa: XfaDocument | None = doc.xfa()
        self._colors: dict[str, str] = {}
        self._suppress_signals = False
        self._syncing_sidebar = False
        self._search_text = ""
        self._show_hidden = False
        self._highlight_fields = False

        # Computed page geometry from XFA <pageArea> (defaults to US Letter 612×792pt)
        self._page_w_px = PAGE_WIDTH_PX
        self._page_h_px = PAGE_HEIGHT_PX
        self._margin_x_px = 24
        self._margin_y_px = 22
        self._content_w_px = 768
        self._content_h_px = 986
        self._sync_page_metrics()

        # Paginated US Letter sheets and section anchors
        self._page_frames: list[QFrame] = []
        #: Maps section index -> (page_index, y_offset_inside_page)
        self._section_anchors: dict[int, tuple[int, int]] = {}
        self._mounted_controls: dict[
            DataPath, list[tuple[QWidget, str, XfaField]]
        ] = {}
        self._mounted_radios: dict[
            DataPath, tuple[list[tuple[QRadioButton, str]], XfaField]
        ] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -- top PDF-XChange-style XFA bar ----------------------------------
        self._banner = QFrame(self)
        self._banner.setObjectName("xfaBanner")
        banner_layout = QHBoxLayout(self._banner)
        banner_layout.setContentsMargins(12, 7, 12, 7)
        banner_layout.setSpacing(8)

        badge_text = (
            "Dynamic XFA Form"
            if (self._xfa is not None and self._xfa.is_dynamic)
            else "XFA Form"
        )
        self._badge = QLabel(badge_text, self._banner)
        self._badge.setObjectName("xfaBadge")
        banner_layout.addWidget(self._badge)

        self._page_label = QLabel("Page 1 of 1", self._banner)
        self._page_label.setObjectName("xfaProgress")
        banner_layout.addWidget(self._page_label)

        self._progress_label = QLabel("", self._banner)
        self._progress_label.setObjectName("xfaProgress")
        banner_layout.addWidget(self._progress_label)

        banner_layout.addSpacing(6)
        self._search_edit = QLineEdit(self._banner)
        self._search_edit.setObjectName("xfaSearchEdit")
        self._search_edit.setPlaceholderText("Filter fields by label, name, or tooltip...")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setMinimumWidth(180)
        self._search_edit.textChanged.connect(self._on_search_changed)
        banner_layout.addWidget(self._search_edit, 1)

        self._btn_highlight = QPushButton("Highlight Fields", self._banner)
        self._btn_highlight.setCheckable(True)
        self._btn_highlight.setChecked(False)
        self._btn_highlight.setToolTip(
            "Highlight editable XFA form fields (matching PDF-XChange / Acrobat)"
        )
        self._btn_highlight.toggled.connect(self._on_highlight_toggled)
        banner_layout.addWidget(self._btn_highlight)

        self._btn_show_hidden = QPushButton("Show Hidden", self._banner)
        self._btn_show_hidden.setCheckable(True)
        self._btn_show_hidden.setChecked(False)
        self._btn_show_hidden.setToolTip(
            "Reveal conditional XFA fields and subsections that start hidden in the template"
        )
        self._btn_show_hidden.toggled.connect(self._on_show_hidden_toggled)
        banner_layout.addWidget(self._btn_show_hidden)

        self._btn_attachments = QPushButton("Attachments (0)", self._banner)
        self._btn_attachments.clicked.connect(self._on_open_attachments)
        banner_layout.addWidget(self._btn_attachments)

        self._btn_import_xml = QPushButton("Import XML", self._banner)
        self._btn_import_xml.clicked.connect(self._on_import_xml)
        banner_layout.addWidget(self._btn_import_xml)

        self._btn_export_xml = QPushButton("Export XML", self._banner)
        self._btn_export_xml.clicked.connect(self._on_export_xml)
        banner_layout.addWidget(self._btn_export_xml)

        self._btn_pdf_view = QPushButton("PDF View", self._banner)
        self._btn_pdf_view.setToolTip("Switch to the raw PDF canvas view")
        self._btn_pdf_view.clicked.connect(self.switchToPdfRequested.emit)
        banner_layout.addWidget(self._btn_pdf_view)

        root.addWidget(self._banner)

        # -- main split workspace -------------------------------------------
        self._splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._splitter.setChildrenCollapsible(False)

        self._section_list = QListWidget(self._splitter)
        self._section_list.setObjectName("xfaSectionList")
        self._section_list.setMinimumWidth(205)
        self._section_list.setMaximumWidth(300)
        self._section_list.setSpacing(2)
        self._section_list.currentRowChanged.connect(self._on_sidebar_clicked)
        self._splitter.addWidget(self._section_list)

        # Continuous vertical scroll canvas hosting stacked US Letter sheets
        self._scroll = QScrollArea(self._splitter)
        self._scroll.setObjectName("xfaScrollArea")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.verticalScrollBar().valueChanged.connect(self._on_canvas_scrolled)

        self._canvas_host = QWidget(self._scroll)
        self._canvas_host.setObjectName("xfaCanvasHost")
        self._canvas_layout = QVBoxLayout(self._canvas_host)
        self._canvas_layout.setContentsMargins(24, 18, 24, 32)
        self._canvas_layout.setSpacing(16)
        self._canvas_layout.setAlignment(
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop
        )
        self._scroll.setWidget(self._canvas_host)
        self._splitter.addWidget(self._scroll)

        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        root.addWidget(self._splitter, 1)

        self._rebuild_document()
        self._update_header_counts()

    def _sync_page_metrics(self) -> None:
        if self._xfa is None:
            return
        self._page_w_px = max(720, _pt(self._xfa.page_w_pt))
        self._page_h_px = max(900, _pt(self._xfa.page_h_pt))
        self._margin_x_px = max(16, _pt(self._xfa.margin_x_pt))
        self._margin_y_px = max(16, _pt(self._xfa.margin_y_pt))
        cw = _pt(self._xfa.content_w_pt)
        self._content_w_px = min(cw, self._page_w_px - 2 * self._margin_x_px) if cw > 200 else (self._page_w_px - 2 * self._margin_x_px)
        # Reserve 26px at bottom for "Page X of Y" footer
        self._content_h_px = self._page_h_px - 2 * self._margin_y_px - 26

    # -- theming ------------------------------------------------------------

    def apply_colors(self, colors: dict[str, str]) -> None:
        self._colors = dict(colors)
        surface = colors.get("surface", "#2b2d31")
        surface_alt = colors.get("surface_alt", "#303338")
        hover = colors.get("hover", "#35383d")
        border = colors.get("border", "#4c5057")
        text = colors.get("text", "#f2f3f4")
        text_dim = colors.get("text_dim", "#b3b6ba")
        accent = colors.get("accent", "#f2f3f4")
        accent_text = colors.get("accent_text") or _contrast_ink(accent)
        canvas = colors.get("canvas", "#1a1c1f")
        page = colors.get("page", "#ffffff")
        page_edge = colors.get("page_edge", "#4c5057")

        input_bg = "#e8f0fe" if self._highlight_fields else "#ffffff"
        input_border = "#2563eb" if self._highlight_fields else "#4b5563"

        self.setStyleSheet(
            f"""
            QWidget#xfaFormView {{
                background: {canvas};
                color: {text};
            }}
            QFrame#xfaBanner {{
                background: {surface};
                border-bottom: 1px solid {border};
            }}
            QLabel#xfaBadge {{
                background: {accent};
                color: {accent_text};
                font-weight: 600;
                padding: 3px 9px;
                border-radius: 4px;
            }}
            QLabel#xfaProgress {{
                background: transparent;
                color: {text_dim};
            }}
            QLineEdit#xfaSearchEdit {{
                background: {surface_alt};
                color: {text};
                border: 1px solid {border};
                border-radius: 4px;
                padding: 4px 8px;
            }}
            QListWidget#xfaSectionList {{
                background: {surface};
                color: {text};
                border: none;
                border-right: 1px solid {border};
                padding: 6px;
                outline: none;
            }}
            QListWidget#xfaSectionList::item {{
                color: {text};
                padding: 5px 10px;
                border-radius: 4px;
            }}
            QListWidget#xfaSectionList::item:hover {{
                background: {hover};
                color: {text};
            }}
            QListWidget#xfaSectionList::item:selected {{
                background: {accent};
                color: {accent_text};
                font-weight: 600;
            }}
            QScrollArea#xfaScrollArea, QWidget#xfaCanvasHost {{
                background: {canvas};
            }}

            /* Exact US Letter white PDF pages — override global emberleaf.qss QWidget */
            QFrame#xfaPageSheet {{
                background: {page};
                color: #111827;
                border: 1px solid {page_edge};
            }}
            QFrame#xfaPageSheet QWidget {{
                background: transparent;
                color: #111827;
                font-family: Arial, Helvetica, sans-serif;
            }}
            QFrame#xfaPageSheet QLabel {{
                color: #111827;
                background: transparent;
                border: none;
            }}
            QFrame#xfaPageSheet QLabel#xfaPageFooter {{
                color: #374151;
                font-size: 11px;
                background: transparent;
                border: none;
                padding-top: 4px;
            }}
            QFrame#xfaPageSheet QTextBrowser#xfaRichBlock {{
                background: #ffffff;
                color: #111827;
                border: 1px solid #d1d5db;
                padding: 4px 6px;
                font-size: 12px;
            }}
            QFrame#xfaPageSheet QLineEdit,
            QFrame#xfaPageSheet QPlainTextEdit,
            QFrame#xfaPageSheet QComboBox {{
                background: {input_bg};
                color: #111827;
                border: 1px solid {input_border};
                border-radius: 0px;
                padding: 1px 4px;
                font-size: 12px;
                selection-background-color: #2563eb;
                selection-color: #ffffff;
            }}
            QFrame#xfaPageSheet QLineEdit:focus,
            QFrame#xfaPageSheet QPlainTextEdit:focus,
            QFrame#xfaPageSheet QComboBox:focus {{
                background: #ffffff;
                border: 1.5px solid #2563eb;
            }}
            QFrame#xfaPageSheet QLineEdit:read-only,
            QFrame#xfaPageSheet QPlainTextEdit:read-only {{
                background: #f3f4f6;
                color: #4b5563;
                border: 1px solid #9ca3af;
            }}
            QFrame#xfaPageSheet QComboBox::drop-down {{
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 18px;
                border-left: 1px solid #9ca3af;
                background: #f3f4f6;
            }}
            QFrame#xfaPageSheet QComboBox QAbstractItemView {{
                background: #ffffff;
                color: #111827;
                border: 1px solid #6b7280;
                selection-background-color: #dbeafe;
                selection-color: #111827;
            }}
            QFrame#xfaPageSheet QCheckBox,
            QFrame#xfaPageSheet QRadioButton {{
                color: #111827;
                background: transparent;
                font-size: 12px;
                spacing: 6px;
            }}
            QFrame#xfaPageSheet QRadioButton::indicator {{
                width: 13px;
                height: 13px;
                border-radius: 7px;
                border: 1.5px solid #374151;
                background: #ffffff;
            }}
            QFrame#xfaPageSheet QRadioButton::indicator:checked {{
                border: 4px solid #1d4ed8;
                background: #ffffff;
            }}
            QFrame#xfaPageSheet QCheckBox::indicator {{
                width: 13px;
                height: 13px;
                border-radius: 1px;
                border: 1.5px solid #374151;
                background: #ffffff;
            }}
            QFrame#xfaPageSheet QCheckBox::indicator:checked {{
                border: 1.5px solid #1d4ed8;
                background: #1d4ed8;
            }}
            """
        )

    # -- public lifecycle ---------------------------------------------------

    def commit_active_edit(self) -> None:
        focus = self.focusWidget()
        if isinstance(focus, QLineEdit):
            focus.editingFinished.emit()
        elif isinstance(focus, _CommittingPlainTextEdit):
            focus.editingFinished.emit()

    def refresh_values(self) -> None:
        if self._xfa is None:
            return
        self._suppress_signals = True
        try:
            for path, entries in self._mounted_controls.items():
                val = self._xfa.get_value(path)
                for widget, kind, xfa_field in entries:
                    if kind in ("text", "numeric", "date") and isinstance(widget, QLineEdit):
                        if widget.text() != val:
                            widget.setText(val)
                    elif kind == "multiline" and isinstance(widget, QPlainTextEdit):
                        if widget.toPlainText() != val:
                            widget.setPlainText(val)
                    elif kind == "combobox" and isinstance(widget, QComboBox):
                        idx = self._find_combo_index(widget, val)
                        if idx >= 0 and widget.currentIndex() != idx:
                            widget.setCurrentIndex(idx)
                    elif kind == "checkbox" and isinstance(widget, QCheckBox):
                        checked = val == xfa_field.on_value
                        if widget.isChecked() != checked:
                            widget.setChecked(checked)
            for path, (buttons, _xfa_field) in self._mounted_radios.items():
                val = self._xfa.get_value(path)
                for btn, opt_val in buttons:
                    should_check = val == opt_val
                    if btn.isChecked() != should_check:
                        btn.setChecked(should_check)
        finally:
            self._suppress_signals = False
        self._update_header_counts()
        self._refresh_section_labels()

    # -- visibility helpers -------------------------------------------------

    def _is_item_visible(
        self,
        item: XfaField | XfaTextBlock | XfaImageBlock | XfaButton | XfaGroup,
        query: str,
    ) -> bool:
        if self._show_hidden or query:
            return True
        pres = getattr(item, "presence", "visible")
        if pres == "visible":
            return True
        if isinstance(item, XfaField) and item.is_filled:
            return True
        if isinstance(item, XfaGroup) and any(f.is_filled for f in item.all_fields()):
            return True
        return False

    # -- paginated US Letter document builder -------------------------------

    def _clear_canvas(self) -> None:
        self._mounted_controls.clear()
        self._mounted_radios.clear()
        self._page_frames.clear()
        self._section_anchors.clear()
        while self._canvas_layout.count():
            child = self._canvas_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _new_letter_page(self) -> tuple[QFrame, QVBoxLayout, QLabel]:
        sheet = QFrame(self._canvas_host)
        sheet.setObjectName("xfaPageSheet")
        sheet.setFixedSize(self._page_w_px, self._page_h_px)
        sheet.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        outer = QVBoxLayout(sheet)
        outer.setContentsMargins(
            self._margin_x_px, self._margin_y_px, self._margin_x_px, self._margin_y_px - 6
        )
        outer.setSpacing(0)

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        outer.addLayout(body, 1)

        footer = QLabel("", sheet)
        footer.setObjectName("xfaPageFooter")
        footer.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        footer.setFixedHeight(20)
        outer.addWidget(footer, 0)

        self._canvas_layout.addWidget(sheet, 0, Qt.AlignmentFlag.AlignHCenter)
        self._page_frames.append(sheet)
        return sheet, body, footer

    def _rebuild_document(self) -> None:
        self._clear_canvas()
        self._section_list.blockSignals(True)
        self._section_list.clear()

        if self._xfa is None or not self._xfa.sections:
            self._section_list.blockSignals(False)
            self._add_message_page("No XFA form sections were found in this PDF.")
            return

        query = self._search_text.lower()
        visible_sections: list[tuple[int, XfaSection]] = []

        for idx, sec in enumerate(self._xfa.sections):
            matches = not query or self._section_matches(sec, query)
            item = QListWidgetItem(self._section_label(sec))
            item.setData(Qt.ItemDataRole.UserRole, idx)
            item.setHidden(not matches)
            self._section_list.addItem(item)
            if matches:
                visible_sections.append((idx, sec))

        if visible_sections:
            self._section_list.setCurrentRow(visible_sections[0][0])
        self._section_list.blockSignals(False)

        if not visible_sections:
            self._add_message_page(f'No fields match "{self._search_text}".')
            return

        # Build flow blocks across all visible sections and paginate cleanly onto
        # uniform 816 × 1056 px US Letter sheets (matching PDF-XChange Editor).
        cur_sheet, cur_body, cur_footer = self._new_letter_page()
        footers: list[QLabel] = [cur_footer]
        cur_y = 0
        cur_page_idx = 0

        for sec_idx, sec in visible_sections:
            blocks = self._collect_flow_blocks(
                sec.items,
                layout_mode=sec.layout,
                avail_w=self._content_w_px,
                query=query,
            )
            if not blocks:
                continue

            # Start a fresh page if fewer than 72px remain before a new major section
            if cur_y > 0 and (self._content_h_px - cur_y) < 72:
                cur_body.addStretch(1)
                cur_sheet, cur_body, cur_footer = self._new_letter_page()
                footers.append(cur_footer)
                cur_page_idx += 1
                cur_y = 0

            self._section_anchors[sec_idx] = (cur_page_idx, cur_y)

            for widget, block_h in blocks:
                if cur_y > 0 and (cur_y + block_h) > self._content_h_px:
                    cur_body.addStretch(1)
                    cur_sheet, cur_body, cur_footer = self._new_letter_page()
                    footers.append(cur_footer)
                    cur_page_idx += 1
                    cur_y = 0
                    # If this was the very first block of the section, update its anchor
                    if self._section_anchors.get(sec_idx) == (cur_page_idx - 1, cur_y):
                        self._section_anchors[sec_idx] = (cur_page_idx, 0)

                widget.setParent(cur_sheet)
                cur_body.addWidget(widget, 0, Qt.AlignmentFlag.AlignTop)
                cur_y += block_h

            # Subtle vertical breathing room between major sections
            cur_y += 6
            spacer = QWidget(cur_sheet)
            spacer.setFixedSize(1, 6)
            cur_body.addWidget(spacer, 0, Qt.AlignmentFlag.AlignTop)

        cur_body.addStretch(1)

        total_pages = len(self._page_frames)
        for p_idx, ftr in enumerate(footers):
            ftr.setText(f"Page {p_idx + 1} of {total_pages}")
        self._page_label.setText(f"Page 1 of {total_pages}")

        self._canvas_layout.addStretch(1)
        self._scroll.verticalScrollBar().setValue(0)

    def _add_message_page(self, message: str) -> None:
        sheet, body, footer = self._new_letter_page()
        lbl = QLabel(message, sheet)
        lbl.setWordWrap(True)
        lbl.setStyleSheet("color: #374151; font-size: 13px; padding: 12px;")
        body.addWidget(lbl)
        body.addStretch(1)
        footer.setText("Page 1 of 1")
        self._page_label.setText("Page 1 of 1")
        self._canvas_layout.addStretch(1)

    # -- navigation & scroll sync -------------------------------------------

    def _section_scroll_y(self, sec_idx: int) -> int | None:
        anchor = self._section_anchors.get(sec_idx)
        if anchor is None:
            return None
        page_idx, local_y = anchor
        if page_idx < 0 or page_idx >= len(self._page_frames):
            return None
        sheet = self._page_frames[page_idx]
        return max(0, sheet.y() + self._margin_y_px + local_y - 12)

    def scroll_to_section(self, idx: int) -> None:
        self._canvas_layout.activate()
        y = self._section_scroll_y(idx)
        if y is not None:
            self._scroll.verticalScrollBar().setValue(y)

    def _on_sidebar_clicked(self, row: int) -> None:
        if self._syncing_sidebar or row < 0:
            return
        self.commit_active_edit()
        self.scroll_to_section(row)
        QTimer.singleShot(0, lambda r=row: self._settle_scroll(r))

    def _settle_scroll(self, row: int) -> None:
        y = self._section_scroll_y(row)
        if y is not None:
            self._scroll.verticalScrollBar().setValue(y)

    def _on_canvas_scrolled(self, value: int) -> None:
        if not self._page_frames:
            return
        # Update "Page X of Y" indicator
        cur_page = 1
        for idx, sheet in enumerate(self._page_frames):
            if sheet.y() <= value + 140:
                cur_page = idx + 1
            else:
                break
        self._page_label.setText(f"Page {cur_page} of {len(self._page_frames)}")

        # Sync active section in sidebar
        active_sec = -1
        for sec_idx in sorted(self._section_anchors):
            sy = self._section_scroll_y(sec_idx)
            if sy is not None and sy <= value + 90:
                active_sec = sec_idx
            else:
                break
        if active_sec >= 0 and self._section_list.currentRow() != active_sec:
            self._syncing_sidebar = True
            self._section_list.setCurrentRow(active_sec)
            self._syncing_sidebar = False

    # -- XFA layout engine (position + lr-tb + tb) --------------------------

    def _collect_flow_blocks(
        self,
        items: list[XfaField | XfaTextBlock | XfaImageBlock | XfaButton | XfaGroup],
        *,
        layout_mode: str,
        avail_w: int,
        query: str,
    ) -> list[tuple[QWidget, int]]:
        """Convert XFA items into fixed-width flow blocks ``(widget, height_px)``."""
        blocks: list[tuple[QWidget, int]] = []
        row_items: list[tuple[XfaField | XfaTextBlock | XfaImageBlock | XfaButton, int]] = []
        row_w = 0

        def flush_row() -> None:
            nonlocal row_items, row_w
            if not row_items:
                return
            w, h = self._build_horizontal_row(row_items, avail_w)
            blocks.append((w, h))
            row_items = []
            row_w = 0

        for item in items:
            if not self._is_item_visible(item, query):
                continue

            if isinstance(item, XfaGroup):
                if query and not any(
                    self._field_matches(f, query) for f in item.all_fields()
                ):
                    continue
                flush_row()
                if item.layout == "position" and not query:
                    pos_w, pos_h = self._build_positioned_group(item, avail_w)
                    if pos_w is not None:
                        blocks.append((pos_w, pos_h))
                else:
                    sub_w = min(avail_w, _pt(item.w_pt)) if item.w_pt > 40 else avail_w
                    sub_blocks = self._collect_flow_blocks(
                        item.items,
                        layout_mode=item.layout,
                        avail_w=sub_w,
                        query=query,
                    )
                    # For repeatable groups without explicit XFA Add/Remove buttons,
                    # provide a compact inline instance bar.
                    if item.repeatable and sub_blocks:
                        has_native_add = any(
                            isinstance(c, XfaButton)
                            and c.action_kind in ("add_instance", "remove_instance")
                            for c in item.items
                        )
                        if not has_native_add:
                            blocks.append(self._build_repeat_strip(item, sub_w))
                    blocks.extend(sub_blocks)
                continue

            # Filter leaf items during search
            if query:
                if isinstance(item, XfaField) and not self._field_matches(item, query):
                    continue
                if isinstance(item, XfaTextBlock) and (
                    item.is_divider or item.is_indicator or query not in item.text.lower()
                ):
                    continue
                if isinstance(item, (XfaImageBlock, XfaButton)):
                    continue

            # Dividers always occupy their own full-width row
            if isinstance(item, XfaTextBlock) and item.is_divider:
                flush_row()
                bar = QFrame()
                bar.setFixedSize(avail_w, max(2, _pt(item.h_pt) or 2))
                bar.setStyleSheet(
                    f"background: {item.bg_color or '#000000'}; border: none;"
                )
                blocks.append((bar, bar.height()))
                continue

            # Determine item width in pixels
            item_w = _pt(getattr(item, "w_pt", 0.0))
            if item_w <= 0:
                item_w = avail_w
            item_w = min(avail_w, item_w)

            if layout_mode == "tb":
                flush_row()
                row_items.append((item, item_w))
                flush_row()
                continue

            # Indicator bars always start a new row when the current row already
            # holds content (prevents stray bars from attaching to the right edge).
            if (
                isinstance(item, XfaTextBlock)
                and item.is_indicator
                and any(
                    not (isinstance(prev, XfaTextBlock) and prev.is_indicator)
                    for prev, _ in row_items
                )
            ):
                flush_row()
            # lr-tb horizontal packing (with 4px rounding tolerance)
            elif row_items and (row_w + item_w > avail_w + 4):
                flush_row()
            row_items.append((item, item_w))
            row_w += item_w

        flush_row()
        return blocks

    def _build_repeat_strip(self, group: XfaGroup, avail_w: int) -> tuple[QWidget, int]:
        strip = QWidget()
        strip.setFixedWidth(avail_w)
        lay = QHBoxLayout(strip)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(6)
        lbl = QLabel(f"{group.title} (#{group.instance_index + 1})", strip)
        lbl.setStyleSheet("font-size: 11px; font-weight: 600; color: #374151;")
        lay.addWidget(lbl)
        lay.addStretch(1)
        btn_add = QPushButton(f"+ Add {group.title}", strip)
        btn_add.setStyleSheet(
            "background: #668cff; color: #111827; border: 1px solid #374151; "
            "padding: 1px 8px; font-size: 11px; font-weight: 600;"
        )
        btn_add.clicked.connect(
            lambda _=False, p=group.data_path: self._on_add_instance(p)
        )
        lay.addWidget(btn_add)
        if group.instance_count > max(1, group.min_occur):
            btn_rm = QPushButton("Remove", strip)
            btn_rm.setStyleSheet(
                "background: #ff7575; color: #111827; border: 1px solid #374151; "
                "padding: 1px 8px; font-size: 11px; font-weight: 600;"
            )
            btn_rm.clicked.connect(
                lambda _=False, p=group.data_path: self._on_remove_instance(p)
            )
            lay.addWidget(btn_rm)
        strip.setFixedHeight(26)
        return strip, 26

    def _build_positioned_group(
        self, group: XfaGroup, avail_w: int
    ) -> tuple[QWidget | None, int]:
        """Render an XFA ``layout="position"`` subform (e.g., Header, Key) at exact coords."""
        visible = [it for it in group.items if self._is_item_visible(it, "")]
        if not visible:
            return None, 0

        box_w = min(avail_w, _pt(group.w_pt) or avail_w)
        # Compute required height from declared h_pt and children's (y + h)
        max_bottom = _pt(group.h_pt)
        for it in visible:
            by = _pt(getattr(it, "y_pt", 0.0)) + _pt(getattr(it, "h_pt", 0.0))
            if by > max_bottom:
                max_bottom = by
        box_h = max(32, max_bottom)

        container = QWidget()
        container.setFixedSize(box_w, box_h)
        container.setStyleSheet("background: transparent;")

        bg_widgets: list[QWidget] = []
        fg_widgets: list[QWidget] = []

        for it in visible:
            x = _pt(getattr(it, "x_pt", 0.0))
            y = _pt(getattr(it, "y_pt", 0.0))
            w = min(box_w - x, _pt(getattr(it, "w_pt", 0.0)) or (box_w - x))
            h = _pt(getattr(it, "h_pt", 0.0)) or 24
            if w <= 0:
                continue

            if isinstance(it, XfaImageBlock):
                child_w = self._build_image_widget(it, w, h, container)
                if child_w is not None:
                    child_w.setGeometry(x, y, w, h)
                    fg_widgets.append(child_w)
            elif isinstance(it, XfaTextBlock) and it.is_indicator:
                bar = QFrame(container)
                bar.setGeometry(x, y, max(3, w), h)
                if it.bg_color:
                    bar.setStyleSheet(f"background: {it.bg_color}; border: none;")
                else:
                    bar.setStyleSheet("background: transparent; border: none;")
                fg_widgets.append(bar)
            elif isinstance(it, XfaTextBlock):
                lbl, _ = self._build_text_widget(it, w, h, container, positioned=True)
                lbl_h = max(h, lbl.height())
                lbl.setGeometry(x, y, w, lbl_h)
                if y + lbl_h > box_h:
                    box_h = y + lbl_h
                # Large transparent text overlays (like Key's GIText100) sit underneath
                # small colored badges/bars so badges remain crisp on top.
                if not it.bg_color and w >= box_w - 20 and h > 80:
                    bg_widgets.append(lbl)
                else:
                    fg_widgets.append(lbl)
            elif isinstance(it, XfaButton):
                btn = self._build_button_widget(it, w, h, container)
                btn.setGeometry(x, y, w, h)
                fg_widgets.append(btn)
            elif isinstance(it, XfaField):
                fw, fh = self._build_field_widget(it, w, h, container)
                fw.setGeometry(x, y, w, max(h, fh))
                fg_widgets.append(fw)

        for w_bg in bg_widgets:
            w_bg.lower()
        for w_fg in fg_widgets:
            w_fg.raise_()

        container.setFixedSize(box_w, box_h)
        return container, box_h

    def _build_horizontal_row(
        self,
        row_items: list[tuple[XfaField | XfaTextBlock | XfaImageBlock | XfaButton, int]],
        avail_w: int,
    ) -> tuple[QWidget, int]:
        """Build one multi-column ``lr-tb`` row with exact proportional XFA widths."""
        # Scale widths slightly if sum slightly exceeds avail_w (e.g. 770 vs 768)
        total_w = sum(w for _, w in row_items)
        scale = (avail_w / total_w) if total_w > avail_w and total_w > 0 else 1.0

        row_host = QWidget()
        row_host.setFixedWidth(avail_w)
        row_host.setStyleSheet("background: transparent;")
        lay = QHBoxLayout(row_host)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        built_widgets: list[tuple[QWidget, bool]] = []
        row_h = 0

        for it, raw_w in row_items:
            w_px = max(3, int(round(raw_w * scale)))
            decl_h = _pt(getattr(it, "h_pt", 0.0))

            if isinstance(it, XfaTextBlock) and it.is_indicator:
                bar = QFrame(row_host)
                bar.setFixedWidth(w_px)
                if it.bg_color:
                    bar.setStyleSheet(f"background: {it.bg_color}; border: none;")
                else:
                    bar.setStyleSheet("background: transparent; border: none;")
                built_widgets.append((bar, True))
                row_h = max(row_h, decl_h)
            elif isinstance(it, XfaImageBlock):
                img_w = self._build_image_widget(it, w_px, decl_h or 48, row_host)
                if img_w is not None:
                    built_widgets.append((img_w, False))
                    row_h = max(row_h, img_w.height())
            elif isinstance(it, XfaTextBlock):
                tw, th = self._build_text_widget(it, w_px, decl_h, row_host, positioned=False)
                built_widgets.append((tw, bool(it.bg_color)))
                row_h = max(row_h, th)
            elif isinstance(it, XfaButton):
                btn = self._build_button_widget(it, w_px, max(24, decl_h), row_host)
                built_widgets.append((btn, True))
                row_h = max(row_h, max(24, decl_h))
            elif isinstance(it, XfaField):
                fw, fh = self._build_field_widget(it, w_px, decl_h, row_host)
                built_widgets.append((fw, False))
                row_h = max(row_h, fh)

        row_h = max(22, row_h)

        # Apply unified row height to indicator bars, banners, and buttons
        for w, stretch_h in built_widgets:
            if stretch_h:
                w.setFixedHeight(row_h)
            lay.addWidget(w, 0, Qt.AlignmentFlag.AlignVCenter if not stretch_h else Qt.AlignmentFlag.AlignTop)

        if total_w < avail_w - 2:
            lay.addStretch(1)

        row_host.setFixedHeight(row_h)
        return row_host, row_h

    # -- leaf widget builders -----------------------------------------------

    def _build_image_widget(
        self, img: XfaImageBlock, w_px: int, h_px: int, parent: QWidget
    ) -> QLabel | None:
        try:
            raw = base64.b64decode(img.data_b64)
        except Exception:
            return None
        pm = QPixmap()
        if not pm.loadFromData(raw):
            return None
        tw = w_px or img.width_px or pm.width()
        th = h_px or img.height_px or pm.height()
        pm = pm.scaled(
            tw,
            th,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        lbl = QLabel(parent)
        lbl.setPixmap(pm)
        lbl.setFixedSize(tw, th)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet("background: transparent; border: none;")
        return lbl

    def _build_text_widget(
        self,
        block: XfaTextBlock,
        w_px: int,
        decl_h: int,
        parent: QWidget,
        *,
        positioned: bool,
    ) -> tuple[QWidget, int]:
        # Scrollable rich-text blocks (e.g. eSTAR FAQ & Version History) match their
        # exact XFA box height so Page 1 matches PDF-XChange's exact visual density.
        if block.html_content and len(block.text) > 1600:
            browser = QTextBrowser(parent)
            browser.setObjectName("xfaRichBlock")
            browser.setOpenExternalLinks(True)
            browser.setHtml(block.html_content)
            box_h = max(175, min(260, decl_h or 200))
            browser.setFixedSize(w_px, box_h)
            return browser, box_h

        lbl = QLabel(parent)
        lbl.setWordWrap(True)
        lbl.setOpenExternalLinks(True)
        lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )

        if block.html_content:
            lbl.setTextFormat(Qt.TextFormat.RichText)
            # Preserve XFA non-breaking space runs cleanly for Key alignment
            lbl.setText(block.html_content.replace("\xa0", "&nbsp;"))
        else:
            lbl.setTextFormat(Qt.TextFormat.PlainText)
            lbl.setText(block.text)

        h_align_flag = Qt.AlignmentFlag.AlignLeft
        if block.h_align == "center":
            h_align_flag = Qt.AlignmentFlag.AlignHCenter
        elif block.h_align == "right":
            h_align_flag = Qt.AlignmentFlag.AlignRight
        v_align_flag = (
            Qt.AlignmentFlag.AlignTop
            if (positioned and not block.bg_color and decl_h > 60)
            else Qt.AlignmentFlag.AlignVCenter
        )
        lbl.setAlignment(h_align_flag | v_align_flag)

        styles: list[str] = ["font-family: Arial, Helvetica, sans-serif;"]
        if block.bg_color:
            ink = block.font_color or _contrast_ink(block.bg_color)
            styles.append(f"background: {block.bg_color};")
            styles.append(f"color: {ink};")
            if block.border_visible:
                styles.append("border: 1px solid #374151;")
            else:
                styles.append("border: none;")
            is_compact_badge = w_px < 90 and decl_h > 0 and decl_h <= 24
            pad = "0px 2px" if is_compact_badge else ("1px 3px" if w_px < 90 else "2px 8px")
            styles.append(f"padding: {pad};")
        else:
            is_compact_badge = False
            styles.append("background: transparent; border: none;")
            if block.font_color:
                styles.append(f"color: {block.font_color};")
            else:
                styles.append("color: #111827;")
            if not positioned:
                styles.append("padding: 2px 6px;")

        if is_compact_badge:
            styles.append("font-size: 10px;")
            lbl.setWordWrap(False)
        elif block.font_size_pt > 0:
            px = max(10, min(22, round(block.font_size_pt * 1.18)))
            styles.append(f"font-size: {px}px;")
        elif block.is_heading:
            styles.append("font-size: 14px;")
        else:
            styles.append("font-size: 12px;")

        if block.font_weight == "bold" or (block.is_heading and block.bg_color and not is_compact_badge):
            styles.append("font-weight: 600;")

        lbl.setStyleSheet(" ".join(styles))
        lbl.ensurePolished()
        lbl.setFixedWidth(w_px)

        # Compute exact required height accounting for horizontal/vertical padding so text NEVER clips
        pad_x = 0 if positioned else (18 if block.bg_color else 14)
        inner_w = max(20, w_px - pad_x)
        needed = max(
            lbl.heightForWidth(w_px) if lbl.hasHeightForWidth() else 0,
            lbl.heightForWidth(inner_w) if lbl.hasHeightForWidth() else 0,
            lbl.sizeHint().height(),
        )
        final_h = max(decl_h, needed + (12 if positioned else 16), 22 if not positioned else decl_h)
        lbl.setFixedHeight(final_h)
        return lbl, final_h

    def _build_button_widget(
        self, btn_model: XfaButton, w_px: int, h_px: int, parent: QWidget
    ) -> QPushButton:
        btn = QPushButton(btn_model.caption, parent)
        btn.setFixedSize(w_px, h_px)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)

        bg = btn_model.bg_color or "#668cff"
        ink = _contrast_ink(bg)
        border_css = "1px solid #1f2937" if btn_model.border_visible or btn_model.action_kind != "help" else "none"
        font_sz = "13px" if btn_model.action_kind == "help" else "11px"
        weight = "700" if btn_model.action_kind == "help" else "600"
        btn.setStyleSheet(
            f"QPushButton {{ background: {bg}; color: {ink}; border: {border_css}; "
            f"border-radius: 0px; font-size: {font_sz}; font-weight: {weight}; padding: 1px 3px; }}"
            f"QPushButton:hover {{ border: 1px solid #111827; }}"
        )

        if btn_model.action_kind == "help":
            btn.setToolTip("Click for regulatory Help Text")
            btn.clicked.connect(
                lambda _=False, b=btn_model: self._on_help_clicked(b)
            )
        elif btn_model.action_kind == "add_attachment":
            btn.setToolTip("Attach a file directly into this PDF")
            btn.clicked.connect(self._on_quick_add_attachment)
        elif btn_model.action_kind in ("open_attachment", "delete_attachment"):
            btn.clicked.connect(self._on_open_attachments)
        elif btn_model.action_kind == "add_instance" and btn_model.target_path:
            btn.clicked.connect(
                lambda _=False, p=btn_model.target_path: self._on_add_instance(p)
            )
        elif btn_model.action_kind == "remove_instance" and btn_model.target_path:
            btn.clicked.connect(
                lambda _=False, p=btn_model.target_path: self._on_remove_instance(p)
            )
        elif btn_model.help_text:
            btn.clicked.connect(
                lambda _=False, b=btn_model: self._on_help_clicked(b)
            )
        return btn

    def _build_field_widget(
        self, f: XfaField, w_px: int, decl_h: int, parent: QWidget
    ) -> tuple[QWidget, int]:
        """Build one XFA interactive field inside its exact ``w_px`` slot."""
        host = QWidget(parent)
        host.setFixedWidth(w_px)
        host.setStyleSheet("background: transparent;")

        if f.kind == "radio":
            lay = QVBoxLayout(host)
            lay.setContentsMargins(4, 2, 4, 2)
            lay.setSpacing(3)
            if f.label:
                lbl = QLabel(f.label, host)
                lbl.setWordWrap(True)
                lbl.setStyleSheet("font-size: 12px; color: #111827;")
                lay.addWidget(lbl)
            group = QButtonGroup(host)
            mounted: list[tuple[QRadioButton, str]] = []
            for opt in f.options:
                rb = QRadioButton(opt.label, host)
                rb.setEnabled(not f.read_only)
                if f.value == opt.value:
                    rb.setChecked(True)
                group.addButton(rb)
                lay.addWidget(rb)
                mounted.append((rb, opt.value))
                rb.toggled.connect(
                    lambda checked, val=opt.value, field_ref=f: self._on_radio_toggled(
                        field_ref, val, checked
                    )
                )
            self._mounted_radios[f.data_path] = (mounted, f)
            natural_h = max(decl_h, len(f.options) * 23 + (22 if f.label else 6))
            host.setFixedHeight(natural_h)
            return host, natural_h

        lay = QHBoxLayout(host)
        lay.setContentsMargins(3, 2, 4, 2)
        lay.setSpacing(4)

        control = self._create_input_control(f, host)
        if f.tooltip:
            control.setToolTip(f.tooltip)

        label_text = f.label
        if f.kind == "checkbox":
            if label_text:
                control.setText(label_text)
            lay.addWidget(control, 1)
            fh = max(decl_h, 24)
            host.setFixedHeight(fh)
            return host, fh

        label_h = 0
        if label_text and f.caption_placement != "none":
            lbl = QLabel(label_text, host)
            lbl.setWordWrap(True)
            lbl.setStyleSheet("font-family: Arial, Helvetica, sans-serif; font-size: 12px; color: #111827; background: transparent;")
            lbl.ensurePolished()
            if f.tooltip:
                lbl.setToolTip(f.tooltip)

            # Use exact XFA caption reserve width when provided
            res_px = _pt(f.caption_reserve_pt)
            if res_px > 0:
                max_cap = max(36, w_px - 48)
                cap_w = min(res_px, max_cap)
            else:
                cap_w = min(max(60, w_px // 3), max(36, w_px - 60))

            lbl.setFixedWidth(cap_w)
            lbl_needed = lbl.heightForWidth(max(20, cap_w - 4)) if lbl.hasHeightForWidth() else 20
            label_h = max(20, lbl_needed + 6)
            lbl.setFixedHeight(label_h)

            if f.caption_placement == "right":
                lay.addWidget(control, 1, Qt.AlignmentFlag.AlignVCenter)
                lay.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)
            else:
                lay.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)
                lay.addWidget(control, 1, Qt.AlignmentFlag.AlignVCenter)
        else:
            lay.addWidget(control, 1, Qt.AlignmentFlag.AlignVCenter)

        ctrl_h = control.height() if f.kind == "multiline" else 24
        final_h = max(decl_h, label_h + 6, ctrl_h + 6, 28)
        host.setFixedHeight(final_h)
        return host, final_h

    def _create_input_control(self, f: XfaField, parent: QWidget) -> QWidget:
        if f.kind == "checkbox":
            cb = QCheckBox(parent)
            cb.setChecked(f.value == f.on_value)
            cb.setEnabled(not f.read_only)
            cb.stateChanged.connect(
                lambda state, field_ref=f: self._on_checkbox_changed(
                    field_ref, state == Qt.CheckState.Checked.value
                )
            )
            self._mounted_controls.setdefault(f.data_path, []).append(
                (cb, "checkbox", f)
            )
            return cb

        if f.kind == "combobox":
            combo = QComboBox(parent)
            combo.setEnabled(not f.read_only)
            combo.setFixedHeight(24)
            for opt in f.options:
                combo.addItem(opt.label, opt.value)
            idx = self._find_combo_index(combo, f.value)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            elif f.value:
                combo.addItem(f.value, f.value)
                combo.setCurrentIndex(combo.count() - 1)
            combo.currentIndexChanged.connect(
                lambda _i, c=combo, field_ref=f: self._on_combo_changed(field_ref, c)
            )
            self._mounted_controls.setdefault(f.data_path, []).append(
                (combo, "combobox", f)
            )
            return combo

        if f.kind == "multiline":
            edit = _CommittingPlainTextEdit(parent)
            edit.setPlainText(f.value)
            edit.setReadOnly(f.read_only)
            box_h = max(56, min(140, _pt(f.h_pt) or 72))
            edit.setFixedHeight(box_h)
            edit.editingFinished.connect(
                lambda e=edit, field_ref=f: self._on_text_committed(
                    field_ref, e.toPlainText()
                )
            )
            self._mounted_controls.setdefault(f.data_path, []).append(
                (edit, "multiline", f)
            )
            return edit

        if f.kind == "signature":
            lbl = QLabel(
                f.value or "(Digital signature field — sign in Adobe Acrobat)",
                parent,
            )
            lbl.setWordWrap(True)
            lbl.setStyleSheet("color: #4b5563; font-style: italic; font-size: 11px;")
            return lbl

        line = QLineEdit(parent)
        line.setText(f.value)
        line.setReadOnly(f.read_only)
        line.setFixedHeight(24)
        if f.maxlen > 0:
            line.setMaxLength(f.maxlen)
        if f.kind == "date":
            line.setPlaceholderText("YYYY-MM-DD")
        elif f.kind == "numeric":
            line.setPlaceholderText("0")
        line.editingFinished.connect(
            lambda le=line, field_ref=f: self._on_text_committed(field_ref, le.text())
        )
        self._mounted_controls.setdefault(f.data_path, []).append(
            (line, f.kind, f)
        )
        return line

    @staticmethod
    def _find_combo_index(combo: QComboBox, value: str) -> int:
        for i in range(combo.count()):
            if combo.itemData(i) == value:
                return i
        for i in range(combo.count()):
            if combo.itemText(i) == value:
                return i
        return -1

    # -- section metadata helpers -------------------------------------------

    def _section_label(self, sec: XfaSection) -> str:
        total = sec.total_count()
        if total == 0:
            return sec.title
        return f"{sec.title} ({sec.filled_count()}/{total})"

    def _refresh_section_labels(self) -> None:
        if self._xfa is None:
            return
        for idx, sec in enumerate(self._xfa.sections):
            item = self._section_list.item(idx)
            if item is not None:
                item.setText(self._section_label(sec))

    def _update_header_counts(self) -> None:
        if self._xfa is None:
            self._progress_label.setText("")
        else:
            fields = [f for f in self._xfa.all_fields() if not f.read_only]
            filled = sum(1 for f in fields if f.is_filled)
            self._progress_label.setText(f"{filled} / {len(fields)} fields filled")
        att_count = len(self._doc.embedded_files())
        self._btn_attachments.setText(f"Attachments ({att_count})")

    def _section_matches(self, sec: XfaSection, query: str) -> bool:
        if query in sec.title.lower() or query in sec.name.lower():
            return True
        return any(self._field_matches(f, query) for f in sec.all_fields())

    def _field_matches(self, f: XfaField, query: str) -> bool:
        if not query:
            return True
        hay = f"{f.display_label} {f.name} {f.tooltip} {f.value}".lower()
        return query in hay

    # -- user edit & button handlers ----------------------------------------

    def _emit_field_edit(self, f: XfaField, new_value: str) -> None:
        if self._suppress_signals or self._xfa is None or f.read_only:
            return
        before = self._xfa.get_value(f.data_path)
        if before == new_value:
            return
        self.fieldChanged.emit(f.data_path, before, new_value, f.display_label)
        self._update_header_counts()
        self._refresh_section_labels()

    def _on_text_committed(self, f: XfaField, text: str) -> None:
        self._emit_field_edit(f, text)

    def _on_checkbox_changed(self, f: XfaField, checked: bool) -> None:
        self._emit_field_edit(f, f.on_value if checked else f.off_value)

    def _on_combo_changed(self, f: XfaField, combo: QComboBox) -> None:
        val = combo.currentData()
        if val is None:
            val = combo.currentText()
        self._emit_field_edit(f, str(val))

    def _on_radio_toggled(self, f: XfaField, opt_val: str, checked: bool) -> None:
        if checked:
            self._emit_field_edit(f, opt_val)

    def _on_help_clicked(self, btn_model: XfaButton) -> None:
        dlg = _HelpTextDialog(btn_model.name, btn_model.help_text, self)
        dlg.exec()

    def _on_quick_add_attachment(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select file(s) to attach to PDF", "", "All Files (*)"
        )
        if not paths:
            return
        added = 0
        for raw in paths:
            p = Path(raw)
            try:
                self._doc.add_embedded_file(p.name, p.read_bytes())
                added += 1
            except Exception as exc:
                QMessageBox.warning(
                    self, "Attach Failed", f"Could not attach {p.name}:\n{exc}"
                )
        if added:
            self._update_header_counts()
            self.structureChanged.emit(f"Attached {added} file(s) to PDF")

    def _on_highlight_toggled(self, checked: bool) -> None:
        self._highlight_fields = checked
        self.apply_colors(self._colors)

    def _on_search_changed(self, text: str) -> None:
        self._search_text = text.strip()
        self._rebuild_document()

    def _on_show_hidden_toggled(self, checked: bool) -> None:
        self._show_hidden = checked
        self._rebuild_document()

    def _on_add_instance(self, group_path: DataPath) -> None:
        self.commit_active_edit()
        scroll_pos = self._scroll.verticalScrollBar().value()
        new_idx = self._doc.add_xfa_instance(group_path)
        if new_idx >= 0:
            self._xfa = self._doc.xfa()
            self._rebuild_document()
            self._update_header_counts()
            QTimer.singleShot(
                0, lambda v=scroll_pos: self._scroll.verticalScrollBar().setValue(v)
            )
            self.structureChanged.emit(f"Added repeating item #{new_idx + 1}")

    def _on_remove_instance(self, group_path: DataPath) -> None:
        self.commit_active_edit()
        scroll_pos = self._scroll.verticalScrollBar().value()
        if self._doc.remove_xfa_instance(group_path):
            self._xfa = self._doc.xfa()
            self._rebuild_document()
            self._update_header_counts()
            QTimer.singleShot(
                0, lambda v=scroll_pos: self._scroll.verticalScrollBar().setValue(v)
            )
            self.structureChanged.emit("Removed repeating item")

    def _on_open_attachments(self) -> None:
        dlg = XfaAttachmentsDialog(self._doc, self)
        dlg.attachmentsChanged.connect(self._on_attachments_changed)
        dlg.exec()

    def _on_attachments_changed(self) -> None:
        self._update_header_counts()
        self.structureChanged.emit("Updated embedded PDF attachments")

    def _on_export_xml(self) -> None:
        self.commit_active_edit()
        default_name = (
            f"{self._doc.path.stem}_xfa_data.xml"
            if self._doc.path is not None
            else "xfa_data.xml"
        )
        dest, _ = QFileDialog.getSaveFileName(
            self, "Export XFA Form Data (XML)", default_name, "XML Files (*.xml)"
        )
        if not dest:
            return
        try:
            Path(dest).write_bytes(self._doc.export_xfa_data())
        except Exception as exc:
            QMessageBox.warning(self, "Export Failed", f"Could not export XML:\n{exc}")

    def _on_import_xml(self) -> None:
        src, _ = QFileDialog.getOpenFileName(
            self, "Import XFA Form Data (XML)", "", "XML Files (*.xml);;All Files (*)"
        )
        if not src:
            return
        try:
            count = self._doc.import_xfa_data(Path(src).read_bytes())
        except Exception as exc:
            QMessageBox.warning(self, "Import Failed", f"Could not import XML:\n{exc}")
            return
        self._xfa = self._doc.xfa()
        self._rebuild_document()
        self._update_header_counts()
        self.structureChanged.emit(f"Imported XFA XML ({count} fields populated)")
