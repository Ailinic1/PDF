"""Interactive PySide6 form editor for XFA (XML Forms Architecture) PDFs.

Provides a native section-navigated form workspace for Dynamic XFA forms such
as FDA eSTAR templates, where MuPDF can only render the fallback "Please wait..."
placeholder page. All edits write back into the PDF's ``/AcroForm /XFA``
``datasets`` XML packet via :class:`~emberleaf.document.PdfDocument`.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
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
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .xfa import DataPath, XfaDocument, XfaField, XfaGroup, XfaSection, XfaTextBlock

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .document import PdfDocument


def _format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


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
    """Section-navigated interactive form editor for XFA PDFs."""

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

        # Map data_path -> list of (widget, kind, field_ref) currently mounted
        self._mounted_controls: dict[DataPath, list[tuple[QWidget, str, XfaField]]] = {}
        self._mounted_radios: dict[DataPath, list[tuple[QRadioButton, str]]] = {}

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
        self._search_edit.setPlaceholderText("Filter fields by label, name, or tooltip...")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setMinimumWidth(220)
        self._search_edit.textChanged.connect(self._on_search_changed)
        banner_layout.addWidget(self._search_edit, 1)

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

        self._scroll = QScrollArea(self._splitter)
        self._scroll.setObjectName("xfaScrollArea")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._form_host = QWidget(self._scroll)
        self._form_host.setObjectName("xfaFormHost")
        self._form_layout = QVBoxLayout(self._form_host)
        self._form_layout.setContentsMargins(20, 16, 20, 24)
        self._form_layout.setSpacing(12)
        self._scroll.setWidget(self._form_host)
        self._splitter.addWidget(self._scroll)

        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        root.addWidget(self._splitter, 1)

        self._populate_sections()
        self._update_header_counts()

    # -- theming ------------------------------------------------------------

    def apply_colors(self, colors: dict[str, str]) -> None:
        self._colors = dict(colors)
        bg = colors.get("bg", "#1e1e1e")
        surface = colors.get("surface", colors.get("panel", "#252526"))
        border = colors.get("border", "#3c3c3c")
        text = colors.get("text", "#e0e0e0")
        text_dim = colors.get("text_dim", "#9e9e9e")
        accent = colors.get("accent", "#3b82f6")

        self.setStyleSheet(
            f"""
            QWidget#xfaFormView, QWidget#xfaFormHost {{
                background: {bg};
                color: {text};
            }}
            QFrame#xfaBanner {{
                background: {surface};
                border-bottom: 1px solid {border};
            }}
            QLabel#xfaBadge {{
                background: {accent};
                color: #ffffff;
                font-weight: 600;
                padding: 3px 8px;
                border-radius: 4px;
            }}
            QLabel#xfaProgress {{
                color: {text_dim};
            }}
            QListWidget#xfaSectionList {{
                background: {surface};
                border: none;
                border-right: 1px solid {border};
                padding: 6px;
                outline: none;
            }}
            QListWidget#xfaSectionList::item {{
                padding: 7px 10px;
                border-radius: 4px;
                margin: 1px 0px;
            }}
            QListWidget#xfaSectionList::item:selected {{
                background: {accent};
                color: #ffffff;
            }}
            QGroupBox {{
                border: 1px solid {border};
                border-radius: 6px;
                margin-top: 10px;
                padding: 12px 12px 10px 12px;
                font-weight: 600;
            }}
            QGroupBox::title {{
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 4px;
            }}
            QLabel#xfaNote {{
                color: {text_dim};
                font-weight: normal;
            }}
            QLabel#xfaHeading {{
                color: {text};
                font-weight: 600;
                font-size: 13px;
                padding-top: 4px;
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
            for path, buttons in self._mounted_radios.items():
                val = self._xfa.get_value(path)
                for btn, opt_val in buttons:
                    should_check = val == opt_val
                    if btn.isChecked() != should_check:
                        btn.setChecked(should_check)
        finally:
            self._suppress_signals = False
        self._update_header_counts()
        self._refresh_section_labels()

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
        if target < 0 or target >= len(self._xfa.sections) or self._section_list.item(target).isHidden():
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

    def _render_empty_message(self, message: str) -> None:
        self._clear_form_host()
        lbl = QLabel(message, self._form_host)
        lbl.setObjectName("xfaNote")
        lbl.setWordWrap(True)
        self._form_layout.addWidget(lbl)
        self._form_layout.addStretch(1)

    def _render_section(self, section: XfaSection) -> None:
        self._clear_form_host()
        query = self._search_text.lower()

        title_lbl = QLabel(section.title, self._form_host)
        title_lbl.setStyleSheet("font-size: 17px; font-weight: 700; padding-bottom: 4px;")
        self._form_layout.addWidget(title_lbl)

        self._render_items(section.items, self._form_layout, query)
        self._form_layout.addStretch(1)
        self._scroll.verticalScrollBar().setValue(0)

    def _render_items(
        self,
        items: list[XfaField | XfaTextBlock | XfaGroup],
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
                pending_form.setContentsMargins(0, 2, 0, 2)
                pending_form.setSpacing(8)
                pending_form.setFieldGrowthPolicy(
                    QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow
                )
                target_layout.addLayout(pending_form)
            return pending_form

        for item in items:
            if isinstance(item, XfaTextBlock):
                if query and query not in item.text.lower():
                    continue
                flush_form()
                lbl = QLabel(item.text, self._form_host)
                lbl.setWordWrap(True)
                lbl.setObjectName("xfaHeading" if item.is_heading else "xfaNote")
                lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                target_layout.addWidget(lbl)
            elif isinstance(item, XfaField):
                if query and not self._field_matches(item, query):
                    continue
                form = ensure_form()
                self._add_field_row(form, item)
            elif isinstance(item, XfaGroup):
                if query and not any(self._field_matches(f, query) for f in item.all_fields()):
                    continue
                flush_form()
                self._add_group_box(target_layout, item, query)

    def _add_group_box(
        self, target_layout: QVBoxLayout, group: XfaGroup, query: str
    ) -> None:
        title = group.title
        if group.repeatable:
            title = f"{group.title} (#{group.instance_index + 1})"
        box = QGroupBox(title, self._form_host)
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

        self._render_items(group.items, box_layout, query)
        target_layout.addWidget(box)

    def _add_field_row(self, form: QFormLayout, f: XfaField) -> None:
        label_text = f.display_label
        if f.required:
            label_text = f"{label_text} *"
        label_widget = QLabel(label_text, self._form_host)
        label_widget.setWordWrap(True)
        label_widget.setMaximumWidth(280)
        if f.tooltip:
            label_widget.setToolTip(f.tooltip)

        control = self._build_control(f)
        if f.tooltip:
            control.setToolTip(f.tooltip)
        form.addRow(label_widget, control)

    def _build_control(self, f: XfaField) -> QWidget:
        if f.kind == "checkbox":
            cb = QCheckBox(self._form_host)
            cb.setChecked(f.value == f.on_value)
            cb.setEnabled(not f.read_only)
            cb.stateChanged.connect(
                lambda state, field_ref=f: self._on_checkbox_changed(
                    field_ref, state == Qt.CheckState.Checked.value
                )
            )
            self._mounted_controls.setdefault(f.data_path, []).append((cb, "checkbox", f))
            return cb

        if f.kind == "combobox":
            combo = QComboBox(self._form_host)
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
                lambda _i, c=combo, field_ref=f: self._on_combo_changed(field_ref, c)
            )
            self._mounted_controls.setdefault(f.data_path, []).append((combo, "combobox", f))
            return combo

        if f.kind == "radio":
            container = QWidget(self._form_host)
            row = QVBoxLayout(container)
            row.setContentsMargins(0, 0, 0, 0)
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
                    lambda checked, val=opt.value, field_ref=f: self._on_radio_toggled(
                        field_ref, val, checked
                    )
                )
            self._mounted_radios[f.data_path] = mounted
            return container

        if f.kind == "multiline":
            edit = _CommittingPlainTextEdit(self._form_host)
            edit.setPlainText(f.value)
            edit.setReadOnly(f.read_only)
            edit.setMinimumHeight(76)
            edit.setMaximumHeight(180)
            edit.editingFinished.connect(
                lambda e=edit, field_ref=f: self._on_text_committed(
                    field_ref, e.toPlainText()
                )
            )
            self._mounted_controls.setdefault(f.data_path, []).append((edit, "multiline", f))
            return edit

        if f.kind == "signature":
            lbl = QLabel(f.value or "(Digital signature field — sign in Adobe Acrobat)", self._form_host)
            lbl.setObjectName("xfaNote")
            return lbl

        # Default: text / numeric / date
        line = QLineEdit(self._form_host)
        line.setText(f.value)
        line.setReadOnly(f.read_only)
        if f.maxlen > 0:
            line.setMaxLength(f.maxlen)
        if f.kind == "date":
            line.setPlaceholderText("YYYY-MM-DD")
        elif f.kind == "numeric":
            line.setPlaceholderText("0")
        line.editingFinished.connect(
            lambda le=line, field_ref=f: self._on_text_committed(field_ref, le.text())
        )
        self._mounted_controls.setdefault(f.data_path, []).append((line, f.kind, f))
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

    def _on_section_selected(self, row: int) -> None:
        if self._xfa is None or row < 0 or row >= len(self._xfa.sections):
            return
        self.commit_active_edit()
        self._current_section_index = row
        self._render_section(self._xfa.sections[row])

    def _on_search_changed(self, text: str) -> None:
        self._search_text = text.strip()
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
