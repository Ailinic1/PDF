"""Interactive PySide6 form editor for XFA (XML Forms Architecture) PDFs.

Renders Dynamic XFA forms (such as FDA eSTAR templates) as a centered white
document sheet on Emberleaf's canvas—preserving embedded images (logos), rich
HTML ``exData`` blocks, XFA typography, section banners, dividers, and
Adobe-style tinted fillable controls—while saving every edit back into the
PDF's ``/AcroForm /XFA`` ``datasets`` XML packet via
:class:`~emberleaf.document.PdfDocument`.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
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
    QVBoxLayout,
    QWidget,
)

from .xfa import (
    DataPath,
    XfaDocument,
    XfaField,
    XfaGroup,
    XfaImageBlock,
    XfaSection,
    XfaTextBlock,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .document import PdfDocument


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
    return "#111827" if luminance > 0.48 else "#ffffff"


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


class XfaFormView(QWidget):
    """Document-style interactive form editor for XFA PDFs."""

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
        self._current_section_index = 0
        self._search_text = ""
        self._show_hidden = False

        # Map data_path -> list of (widget, kind, field_ref, indicator_frame)
        self._mounted_controls: dict[
            DataPath, list[tuple[QWidget, str, XfaField, QFrame | None]]
        ] = {}
        self._mounted_radios: dict[
            DataPath, tuple[list[tuple[QRadioButton, str]], XfaField, QFrame | None]
        ] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -- top toolbar / banner -------------------------------------------
        self._banner = QFrame(self)
        self._banner.setObjectName("xfaBanner")
        banner_layout = QHBoxLayout(self._banner)
        banner_layout.setContentsMargins(12, 8, 12, 8)
        banner_layout.setSpacing(8)

        badge_text = (
            "Dynamic XFA Form"
            if (self._xfa is not None and self._xfa.is_dynamic)
            else "XFA Form"
        )
        self._badge = QLabel(badge_text, self._banner)
        self._badge.setObjectName("xfaBadge")
        banner_layout.addWidget(self._badge)

        self._progress_label = QLabel("", self._banner)
        self._progress_label.setObjectName("xfaProgress")
        banner_layout.addWidget(self._progress_label)

        banner_layout.addSpacing(8)
        self._search_edit = QLineEdit(self._banner)
        self._search_edit.setObjectName("xfaSearchEdit")
        self._search_edit.setPlaceholderText("Filter fields by label, name, or tooltip...")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setMinimumWidth(200)
        self._search_edit.textChanged.connect(self._on_search_changed)
        banner_layout.addWidget(self._search_edit, 1)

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
        self._section_list.setMinimumWidth(210)
        self._section_list.setMaximumWidth(340)
        self._section_list.currentRowChanged.connect(self._on_section_selected)
        self._splitter.addWidget(self._section_list)

        # Scroll area styled as the PDF canvas backdrop, holding a centered white sheet
        self._scroll = QScrollArea(self._splitter)
        self._scroll.setObjectName("xfaScrollArea")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._canvas_host = QWidget(self._scroll)
        self._canvas_host.setObjectName("xfaCanvasHost")
        canvas_layout = QHBoxLayout(self._canvas_host)
        canvas_layout.setContentsMargins(24, 20, 24, 28)
        canvas_layout.setSpacing(0)
        canvas_layout.addStretch(1)

        self._paper_sheet = QFrame(self._canvas_host)
        self._paper_sheet.setObjectName("xfaPaperSheet")
        self._paper_sheet.setMinimumWidth(680)
        self._paper_sheet.setMaximumWidth(860)
        self._paper_sheet.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        self._form_layout = QVBoxLayout(self._paper_sheet)
        self._form_layout.setContentsMargins(36, 28, 36, 36)
        self._form_layout.setSpacing(10)

        canvas_layout.addWidget(self._paper_sheet, 10)
        canvas_layout.addStretch(1)
        self._scroll.setWidget(self._canvas_host)
        self._splitter.addWidget(self._scroll)

        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        root.addWidget(self._splitter, 1)

        self._populate_sections()
        self._update_header_counts()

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
        page = colors.get("page", "#fdfdfd")
        page_edge = colors.get("page_edge", "#4c5057")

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
                padding: 7px 10px;
                border-radius: 4px;
                margin: 1px 0px;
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

            /* White PDF paper sheet — explicit dark ink so dark theme never bleeds */
            QFrame#xfaPaperSheet {{
                background: {page};
                color: #111827;
                border: 1px solid {page_edge};
                border-radius: 2px;
            }}
            QFrame#xfaPaperSheet QLabel {{
                color: #111827;
                background: transparent;
            }}
            QFrame#xfaPaperSheet QLabel#xfaNote {{
                color: #374151;
                font-weight: normal;
            }}
            QFrame#xfaPaperSheet QLabel#xfaFieldLabel {{
                color: #111827;
                font-weight: 500;
            }}
            QFrame#xfaPaperSheet QGroupBox {{
                background: #ffffff;
                color: #111827;
                border: 1px solid #d1d5db;
                border-radius: 4px;
                margin-top: 12px;
                padding: 14px 12px 10px 12px;
                font-weight: 600;
            }}
            QFrame#xfaPaperSheet QGroupBox::title {{
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
                color: #1f2937;
                background: #ffffff;
            }}
            QFrame#xfaPaperSheet QLineEdit,
            QFrame#xfaPaperSheet QPlainTextEdit,
            QFrame#xfaPaperSheet QComboBox {{
                background: #edf4ff;
                color: #111827;
                border: 1px solid #93b4e8;
                border-radius: 3px;
                padding: 4px 7px;
                selection-background-color: #2563eb;
                selection-color: #ffffff;
            }}
            QFrame#xfaPaperSheet QLineEdit:focus,
            QFrame#xfaPaperSheet QPlainTextEdit:focus,
            QFrame#xfaPaperSheet QComboBox:focus {{
                background: #ffffff;
                border: 1.5px solid #2563eb;
            }}
            QFrame#xfaPaperSheet QLineEdit:read-only,
            QFrame#xfaPaperSheet QPlainTextEdit:read-only {{
                background: #f3f4f6;
                color: #4b5563;
                border: 1px solid #d1d5db;
            }}
            QFrame#xfaPaperSheet QComboBox QAbstractItemView {{
                background: #ffffff;
                color: #111827;
                border: 1px solid #94a3b8;
                selection-background-color: #dbeafe;
                selection-color: #1e3a8a;
            }}
            QFrame#xfaPaperSheet QCheckBox,
            QFrame#xfaPaperSheet QRadioButton {{
                color: #111827;
                background: transparent;
                spacing: 6px;
            }}
            QFrame#xfaPaperSheet QPushButton {{
                background: #f3f4f6;
                color: #111827;
                border: 1px solid #cbd5e1;
                border-radius: 3px;
                padding: 3px 10px;
            }}
            QFrame#xfaPaperSheet QPushButton:hover {{
                background: #e5e7eb;
            }}
            """
        )

    # -- public lifecycle ---------------------------------------------------

    def commit_active_edit(self) -> None:
        """Flush any currently focused text editor before saving or closing."""
        focus = self.focusWidget()
        if isinstance(focus, QLineEdit):
            focus.editingFinished.emit()
        elif isinstance(focus, _CommittingPlainTextEdit):
            focus.editingFinished.emit()

    def refresh_values(self) -> None:
        """Sync mounted Qt widgets from the underlying XfaDocument (e.g. after Undo/Redo)."""
        if self._xfa is None:
            return
        self._suppress_signals = True
        try:
            for path, entries in self._mounted_controls.items():
                val = self._xfa.get_value(path)
                for widget, kind, xfa_field, indicator in entries:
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
                    self._style_indicator(indicator, xfa_field)
            for path, (buttons, xfa_field, indicator) in self._mounted_radios.items():
                val = self._xfa.get_value(path)
                for btn, opt_val in buttons:
                    should_check = val == opt_val
                    if btn.isChecked() != should_check:
                        btn.setChecked(should_check)
                self._style_indicator(indicator, xfa_field)
        finally:
            self._suppress_signals = False
        self._update_header_counts()
        self._refresh_section_labels()

    # -- visibility helpers -------------------------------------------------

    def _is_item_visible(
        self,
        item: XfaField | XfaTextBlock | XfaImageBlock | XfaGroup,
        query: str,
    ) -> bool:
        if self._show_hidden or query:
            return True
        pres = getattr(item, "presence", "visible")
        if pres == "visible":
            return True
        # Always reveal hidden fields/groups if they already contain user data
        if isinstance(item, XfaField) and item.is_filled:
            return True
        if isinstance(item, XfaGroup) and any(f.is_filled for f in item.all_fields()):
            return True
        return False

    # -- section list & rendering -------------------------------------------

    def _populate_sections(self) -> None:
        self._section_list.blockSignals(True)
        self._section_list.clear()
        if self._xfa is None or not self._xfa.sections:
            self._section_list.blockSignals(False)
            self._render_empty_message("No XFA form sections were found in this PDF.")
            return

        query = self._search_text.lower()
        first_visible = -1
        for idx, sec in enumerate(self._xfa.sections):
            matches = not query or self._section_matches(sec, query)
            label = self._section_label(sec)
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, idx)
            item.setHidden(not matches)
            self._section_list.addItem(item)
            if matches and first_visible < 0:
                first_visible = idx

        target = self._current_section_index
        if (
            target < 0
            or target >= len(self._xfa.sections)
            or self._section_list.item(target).isHidden()
        ):
            target = first_visible if first_visible >= 0 else 0
        self._current_section_index = target
        if 0 <= target < self._section_list.count():
            self._section_list.setCurrentRow(target)
        self._section_list.blockSignals(False)

        if first_visible < 0:
            self._render_empty_message(f'No fields match "{self._search_text}".')
        else:
            self._render_section(self._xfa.sections[target])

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

    def _clear_form_host(self) -> None:
        self._mounted_controls.clear()
        self._mounted_radios.clear()
        while self._form_layout.count():
            child = self._form_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
            elif child.layout() is not None:
                self._clear_sublayout(child.layout())

    def _clear_sublayout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
            elif item.layout() is not None:
                self._clear_sublayout(item.layout())

    def _render_empty_message(self, message: str) -> None:
        self._clear_form_host()
        lbl = QLabel(message, self._paper_sheet)
        lbl.setObjectName("xfaNote")
        lbl.setWordWrap(True)
        self._form_layout.addWidget(lbl)

    def _render_section(self, section: XfaSection) -> None:
        self._clear_form_host()
        query = self._search_text.lower()

        # Check if the section already starts with a styled XFA banner/header
        has_native_banner = any(
            isinstance(it, XfaTextBlock) and (it.bg_color or it.font_size_pt >= 16.0)
            for it in section.items[:5]
        ) or any(
            isinstance(it, XfaGroup) and it.name.lower() == "header"
            for it in section.items[:3]
        )
        if not has_native_banner:
            title_lbl = QLabel(section.title, self._paper_sheet)
            title_lbl.setStyleSheet(
                "font-size: 18px; font-weight: 700; color: #111827; "
                "padding-bottom: 6px; border-bottom: 2px solid #111827;"
            )
            self._form_layout.addWidget(title_lbl)

        self._render_items(section.items, self._form_layout, query)
        self._scroll.verticalScrollBar().setValue(0)

    def _render_items(
        self,
        items: list[XfaField | XfaTextBlock | XfaImageBlock | XfaGroup],
        target_layout: QVBoxLayout,
        query: str,
    ) -> None:
        pending_form: QFormLayout | None = None

        def flush_form() -> None:
            nonlocal pending_form
            pending_form = None

        def ensure_form() -> QFormLayout:
            nonlocal pending_form
            if pending_form is None:
                pending_form = QFormLayout()
                pending_form.setContentsMargins(0, 4, 0, 4)
                pending_form.setSpacing(8)
                pending_form.setFieldGrowthPolicy(
                    QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow
                )
                target_layout.addLayout(pending_form)
            return pending_form

        for item in items:
            if not self._is_item_visible(item, query):
                continue

            if isinstance(item, XfaImageBlock):
                if query:
                    continue
                flush_form()
                img_lbl = self._build_image_label(item)
                if img_lbl is not None:
                    target_layout.addWidget(img_lbl)
            elif isinstance(item, XfaTextBlock):
                if item.is_divider:
                    if query:
                        continue
                    flush_form()
                    bar = QFrame(self._paper_sheet)
                    bar.setFixedHeight(2)
                    bar.setStyleSheet(
                        f"background: {item.bg_color or '#111827'}; border: none;"
                    )
                    target_layout.addWidget(bar)
                    continue
                if query and query not in item.text.lower():
                    continue
                flush_form()
                target_layout.addWidget(self._build_text_block(item))
            elif isinstance(item, XfaField):
                if query and not self._field_matches(item, query):
                    continue
                form = ensure_form()
                self._add_field_row(form, item)
            elif isinstance(item, XfaGroup):
                if query and not any(
                    self._field_matches(f, query) for f in item.all_fields()
                ):
                    continue
                flush_form()
                self._add_group_widget(target_layout, item, query)

    def _build_image_label(self, img: XfaImageBlock) -> QLabel | None:
        try:
            raw = base64.b64decode(img.data_b64)
        except Exception:
            return None
        pm = QPixmap()
        if not pm.loadFromData(raw):
            return None
        w = img.width_px or pm.width()
        h = img.height_px or pm.height()
        if w > 0 and h > 0:
            pm = pm.scaled(
                min(w, 220),
                min(h, 160),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        lbl = QLabel(self._paper_sheet)
        lbl.setPixmap(pm)
        lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return lbl

    def _build_text_block(self, block: XfaTextBlock) -> QLabel:
        lbl = QLabel(self._paper_sheet)
        lbl.setWordWrap(True)
        lbl.setOpenExternalLinks(True)
        lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )

        if block.html_content:
            lbl.setTextFormat(Qt.TextFormat.RichText)
            lbl.setText(block.html_content)
        else:
            lbl.setTextFormat(Qt.TextFormat.PlainText)
            lbl.setText(block.text)

        if block.h_align == "center":
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        elif block.h_align == "right":
            lbl.setAlignment(Qt.AlignmentFlag.AlignRight)

        # Build document-faithful CSS from XFA font/fill metadata
        styles: list[str] = []
        if block.bg_color:
            ink = block.font_color or _contrast_ink(block.bg_color)
            styles.append(f"background: {block.bg_color};")
            styles.append(f"color: {ink};")
            styles.append("padding: 6px 10px; border-radius: 2px;")
        elif block.font_color:
            styles.append(f"color: {block.font_color};")
        else:
            styles.append("color: #111827;" if block.is_heading else "color: #1f2937;")

        if block.font_size_pt > 0:
            px = max(11, min(26, round(block.font_size_pt * 1.25)))
            styles.append(f"font-size: {px}px;")
        elif block.is_heading:
            styles.append("font-size: 14px;")

        if block.font_weight == "bold" or block.is_heading or block.bg_color:
            styles.append("font-weight: 700;")

        lbl.setStyleSheet(" ".join(styles))
        return lbl

    def _add_group_widget(
        self, target_layout: QVBoxLayout, group: XfaGroup, query: str
    ) -> None:
        # Special document-style Header composition (logo on left + titles centered)
        visible_children = [
            it for it in group.items if self._is_item_visible(it, query)
        ]
        if not visible_children:
            return

        if group.name.lower() == "header" and not group.repeatable:
            header_frame = QFrame(self._paper_sheet)
            header_frame.setStyleSheet(
                "background: #ffffff; border: 1px solid #d1d5db; "
                "border-radius: 3px; padding: 10px 14px;"
            )
            h_row = QHBoxLayout(header_frame)
            h_row.setContentsMargins(10, 8, 10, 8)
            h_row.setSpacing(14)

            images = [it for it in visible_children if isinstance(it, XfaImageBlock)]
            others = [it for it in visible_children if not isinstance(it, XfaImageBlock)]
            for img in images:
                lbl = self._build_image_label(img)
                if lbl is not None:
                    h_row.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)

            text_col = QVBoxLayout()
            text_col.setSpacing(4)
            self._render_items(others, text_col, query)
            h_row.addLayout(text_col, 1)
            target_layout.addWidget(header_frame)
            return

        title = group.title
        if group.repeatable:
            title = f"{group.title} (#{group.instance_index + 1})"
        box = QGroupBox(title, self._paper_sheet)
        box_layout = QVBoxLayout(box)
        box_layout.setSpacing(8)

        if group.repeatable:
            ctrl_row = QHBoxLayout()
            ctrl_row.addStretch(1)
            btn_add = QPushButton(f"+ Add {group.title}", box)
            btn_add.clicked.connect(
                lambda _=False, p=group.data_path: self._on_add_instance(p)
            )
            ctrl_row.addWidget(btn_add)
            if group.instance_count > max(1, group.min_occur):
                btn_rm = QPushButton("Remove", box)
                btn_rm.clicked.connect(
                    lambda _=False, p=group.data_path: self._on_remove_instance(p)
                )
                ctrl_row.addWidget(btn_rm)
            box_layout.addLayout(ctrl_row)

        self._render_items(visible_children, box_layout, query)
        target_layout.addWidget(box)

    def _style_indicator(self, indicator: QFrame | None, f: XfaField) -> None:
        if indicator is None:
            return
        if f.is_filled:
            color = "#16a34a"  # Green bar: answered
        elif f.required:
            color = "#dc2626"  # Red bar: required & unanswered
        else:
            color = "#9ca3af"  # Grey bar: optional
        indicator.setStyleSheet(f"background: {color}; border-radius: 1px;")

    def _add_field_row(self, form: QFormLayout, f: XfaField) -> None:
        label_host = QWidget(self._paper_sheet)
        l_row = QHBoxLayout(label_host)
        l_row.setContentsMargins(0, 0, 4, 0)
        l_row.setSpacing(6)

        indicator = QFrame(label_host)
        indicator.setFixedWidth(4)
        indicator.setMinimumHeight(18)
        self._style_indicator(indicator, f)
        l_row.addWidget(indicator)

        label_text = f.display_label
        if f.required:
            label_text = f"{label_text} *"
        label_widget = QLabel(label_text, label_host)
        label_widget.setObjectName("xfaFieldLabel")
        label_widget.setWordWrap(True)
        label_widget.setMaximumWidth(270)
        if f.tooltip:
            label_widget.setToolTip(f.tooltip)
        l_row.addWidget(label_widget, 1)

        control = self._build_control(f, indicator)
        if f.tooltip:
            control.setToolTip(f.tooltip)
        form.addRow(label_host, control)

    def _build_control(self, f: XfaField, indicator: QFrame | None) -> QWidget:
        if f.kind == "checkbox":
            cb = QCheckBox(self._paper_sheet)
            cb.setChecked(f.value == f.on_value)
            cb.setEnabled(not f.read_only)
            cb.stateChanged.connect(
                lambda state, field_ref=f, ind=indicator: self._on_checkbox_changed(
                    field_ref, state == Qt.CheckState.Checked.value, ind
                )
            )
            self._mounted_controls.setdefault(f.data_path, []).append(
                (cb, "checkbox", f, indicator)
            )
            return cb

        if f.kind == "combobox":
            combo = QComboBox(self._paper_sheet)
            combo.setEnabled(not f.read_only)
            for opt in f.options:
                combo.addItem(opt.label, opt.value)
            idx = self._find_combo_index(combo, f.value)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            elif f.value:
                combo.addItem(f.value, f.value)
                combo.setCurrentIndex(combo.count() - 1)
            combo.currentIndexChanged.connect(
                lambda _i, c=combo, field_ref=f, ind=indicator: self._on_combo_changed(
                    field_ref, c, ind
                )
            )
            self._mounted_controls.setdefault(f.data_path, []).append(
                (combo, "combobox", f, indicator)
            )
            return combo

        if f.kind == "radio":
            container = QWidget(self._paper_sheet)
            row = QVBoxLayout(container)
            row.setContentsMargins(0, 2, 0, 2)
            row.setSpacing(4)
            group = QButtonGroup(container)
            mounted: list[tuple[QRadioButton, str]] = []
            for opt in f.options:
                rb = QRadioButton(opt.label, container)
                rb.setEnabled(not f.read_only)
                if f.value == opt.value:
                    rb.setChecked(True)
                group.addButton(rb)
                row.addWidget(rb)
                mounted.append((rb, opt.value))
                rb.toggled.connect(
                    lambda checked, val=opt.value, field_ref=f, ind=indicator: self._on_radio_toggled(
                        field_ref, val, checked, ind
                    )
                )
            self._mounted_radios[f.data_path] = (mounted, f, indicator)
            return container

        if f.kind == "multiline":
            edit = _CommittingPlainTextEdit(self._paper_sheet)
            edit.setPlainText(f.value)
            edit.setReadOnly(f.read_only)
            edit.setMinimumHeight(76)
            edit.setMaximumHeight(180)
            edit.editingFinished.connect(
                lambda e=edit, field_ref=f, ind=indicator: self._on_text_committed(
                    field_ref, e.toPlainText(), ind
                )
            )
            self._mounted_controls.setdefault(f.data_path, []).append(
                (edit, "multiline", f, indicator)
            )
            return edit

        if f.kind == "signature":
            lbl = QLabel(
                f.value or "(Digital signature field — sign in Adobe Acrobat)",
                self._paper_sheet,
            )
            lbl.setObjectName("xfaNote")
            return lbl

        line = QLineEdit(self._paper_sheet)
        line.setText(f.value)
        line.setReadOnly(f.read_only)
        if f.maxlen > 0:
            line.setMaxLength(f.maxlen)
        if f.kind == "date":
            line.setPlaceholderText("YYYY-MM-DD")
        elif f.kind == "numeric":
            line.setPlaceholderText("0")
        line.editingFinished.connect(
            lambda le=line, field_ref=f, ind=indicator: self._on_text_committed(
                field_ref, le.text(), ind
            )
        )
        self._mounted_controls.setdefault(f.data_path, []).append(
            (line, f.kind, f, indicator)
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

    # -- user edit handlers -------------------------------------------------

    def _emit_field_edit(
        self, f: XfaField, new_value: str, indicator: QFrame | None
    ) -> None:
        if self._suppress_signals or self._xfa is None or f.read_only:
            return
        before = self._xfa.get_value(f.data_path)
        if before == new_value:
            return
        self.fieldChanged.emit(f.data_path, before, new_value, f.display_label)
        self._style_indicator(indicator, f)
        self._update_header_counts()
        self._refresh_section_labels()

    def _on_text_committed(
        self, f: XfaField, text: str, indicator: QFrame | None
    ) -> None:
        self._emit_field_edit(f, text, indicator)

    def _on_checkbox_changed(
        self, f: XfaField, checked: bool, indicator: QFrame | None
    ) -> None:
        self._emit_field_edit(f, f.on_value if checked else f.off_value, indicator)

    def _on_combo_changed(
        self, f: XfaField, combo: QComboBox, indicator: QFrame | None
    ) -> None:
        val = combo.currentData()
        if val is None:
            val = combo.currentText()
        self._emit_field_edit(f, str(val), indicator)

    def _on_radio_toggled(
        self, f: XfaField, opt_val: str, checked: bool, indicator: QFrame | None
    ) -> None:
        if checked:
            self._emit_field_edit(f, opt_val, indicator)

    def _on_section_selected(self, row: int) -> None:
        if self._xfa is None or row < 0 or row >= len(self._xfa.sections):
            return
        self.commit_active_edit()
        self._current_section_index = row
        self._render_section(self._xfa.sections[row])

    def _on_search_changed(self, text: str) -> None:
        self._search_text = text.strip()
        self._populate_sections()

    def _on_show_hidden_toggled(self, checked: bool) -> None:
        self._show_hidden = checked
        self._populate_sections()

    def _on_add_instance(self, group_path: DataPath) -> None:
        self.commit_active_edit()
        new_idx = self._doc.add_xfa_instance(group_path)
        if new_idx >= 0:
            self._xfa = self._doc.xfa()
            self._populate_sections()
            self._update_header_counts()
            self.structureChanged.emit(f"Added repeating item #{new_idx + 1}")

    def _on_remove_instance(self, group_path: DataPath) -> None:
        self.commit_active_edit()
        if self._doc.remove_xfa_instance(group_path):
            self._xfa = self._doc.xfa()
            self._populate_sections()
            self._update_header_counts()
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
        self._populate_sections()
        self._update_header_counts()
        self.structureChanged.emit(f"Imported XFA XML ({count} fields populated)")
