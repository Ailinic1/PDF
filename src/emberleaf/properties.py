"""Document properties and PDF metadata editor dialog."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from .document import DocumentMetadata, DocumentProperties


class DocumentPropertiesDialog(QDialog):
    """Display technical PDF file details alongside editable metadata fields."""

    def __init__(self, props: DocumentProperties, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._initial = props.metadata
        self.setObjectName("propertiesDialog")
        self.setWindowTitle("Document Properties")
        self.setModal(True)
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)

        # ---- Read-only technical file details ------------------------------
        info_group = QGroupBox("File Details", self)
        info_form = QFormLayout(info_group)
        info_form.setContentsMargins(10, 12, 10, 8)
        info_form.setHorizontalSpacing(14)
        info_form.setVerticalSpacing(6)
        info_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.file_label = self._make_value_label(props.filename)
        if props.path is not None:
            self.file_label.setToolTip(str(props.path))
        self.pages_label = self._make_value_label(str(props.page_count))
        self.page_size_label = self._make_value_label(props.page_size_label)
        self.pdf_version_label = self._make_value_label(props.pdf_version)
        self.file_size_label = self._make_value_label(props.file_size_label)

        for key_text, value_widget in (
            ("File:", self.file_label),
            ("Pages:", self.pages_label),
            ("Page size:", self.page_size_label),
            ("PDF version:", self.pdf_version_label),
            ("File size:", self.file_size_label),
        ):
            info_form.addRow(self._make_key_label(key_text), value_widget)
        layout.addWidget(info_group)

        # ---- Editable PDF metadata fields ----------------------------------
        meta_group = QGroupBox("Metadata", self)
        meta_form = QFormLayout(meta_group)
        meta_form.setContentsMargins(10, 12, 10, 8)
        meta_form.setHorizontalSpacing(14)
        meta_form.setVerticalSpacing(8)
        meta_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.title_edit = QLineEdit(props.metadata.title, self)
        self.title_edit.setObjectName("propertiesTitle")
        self.title_edit.setPlaceholderText("Document title")

        self.author_edit = QLineEdit(props.metadata.author, self)
        self.author_edit.setObjectName("propertiesAuthor")
        self.author_edit.setPlaceholderText("Document author")

        self.subject_edit = QLineEdit(props.metadata.subject, self)
        self.subject_edit.setObjectName("propertiesSubject")
        self.subject_edit.setPlaceholderText("Subject or description")

        self.keywords_edit = QLineEdit(props.metadata.keywords, self)
        self.keywords_edit.setObjectName("propertiesKeywords")
        self.keywords_edit.setPlaceholderText("Comma-separated keywords")

        for key_text, field in (
            ("Title:", self.title_edit),
            ("Author:", self.author_edit),
            ("Subject:", self.subject_edit),
            ("Keywords:", self.keywords_edit),
        ):
            meta_form.addRow(self._make_key_label(key_text), field)
        layout.addWidget(meta_group)

        # ---- Dialog buttons ------------------------------------------------
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        self.ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText("Save")
        self.ok_button.setDefault(True)
        self.cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.title_edit.setFocus()

    def _make_key_label(self, text: str) -> QLabel:
        label = QLabel(text, self)
        label.setObjectName("propertiesKey")
        return label

    def _make_value_label(self, text: str) -> QLabel:
        label = QLabel(text, self)
        label.setObjectName("propertiesValue")
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setWordWrap(True)
        return label

    def metadata(self) -> DocumentMetadata:
        """Return the current values entered in the metadata fields."""
        return DocumentMetadata(
            title=self.title_edit.text().strip(),
            author=self.author_edit.text().strip(),
            subject=self.subject_edit.text().strip(),
            keywords=self.keywords_edit.text().strip(),
        )

    def has_changes(self) -> bool:
        """Return ``True`` if any editable metadata field differs from the initial state."""
        return self.metadata() != self._initial
