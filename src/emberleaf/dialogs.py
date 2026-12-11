"""Dialogs for the document tools: pages, merge and split, stamping, security, export.

Each dialog only collects choices and hands them back from ``values()``; the window
does the work. That keeps them small, and lets tests drive the same code paths
without a person clicking through them.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from . import ops
from .widgets import ColorSwatchButton

STAMP_COLORS = ["#000000", "#444444", "#1565c0", "#c62828", "#2e7d32", "#9e9e9e"]
POSITION_LABELS = {
    "top-left": "Top left",
    "top-center": "Top centre",
    "top-right": "Top right",
    "bottom-left": "Bottom left",
    "bottom-center": "Bottom centre",
    "bottom-right": "Bottom right",
}


def _buttons(dialog: QDialog, ok_text: str = "OK") -> QDialogButtonBox:
    box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, dialog
    )
    box.button(QDialogButtonBox.StandardButton.Ok).setText(ok_text)
    box.accepted.connect(dialog.accept)
    box.rejected.connect(dialog.reject)
    return box


class PageChooser(QWidget):
    """Current page / all pages / a range like ``1-3, 7, 10-``."""

    def __init__(self, page_count: int, current: int, default: str = "all", selected=None, parent=None):
        super().__init__(parent)
        self._count = page_count
        self._current = current
        self._selected = list(selected or [])
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.group = QButtonGroup(self)
        self.all_button = QRadioButton("All", self)
        self.current_button = QRadioButton(f"Page {current + 1}", self)
        self.range_button = QRadioButton("Pages:", self)
        self.range_edit = QLineEdit(self)
        self.range_edit.setPlaceholderText("e.g. 1-3, 7, 10-")
        if self._selected and len(self._selected) > 1:
            self.range_edit.setText(ops.format_ranges(self._selected))
            default = "range"
        for button in (self.all_button, self.current_button, self.range_button):
            self.group.addButton(button)
            row.addWidget(button)
        row.addWidget(self.range_edit, 1)
        {"all": self.all_button, "current": self.current_button}.get(
            default, self.range_button
        ).setChecked(True)
        self.range_edit.textEdited.connect(lambda _t: self.range_button.setChecked(True))

    def pages(self) -> list[int]:
        """The chosen pages, 0-based. Raises :class:`ops.OpsError` for a bad range."""
        if self.all_button.isChecked():
            return list(range(self._count))
        if self.current_button.isChecked():
            return [self._current]
        return ops.parse_ranges(self.range_edit.text(), self._count)


class _FormDialog(QDialog):
    """A titled form with OK and Cancel, and a line for a mistake in what was typed."""

    def __init__(self, title: str, parent=None, ok_text: str = "OK"):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(460)
        self.column = QVBoxLayout(self)
        self.form = QFormLayout()
        self.column.addLayout(self.form)
        self.error = QLabel("", self)
        self.error.setObjectName("dialogError")
        self.error.setStyleSheet("color: #e57373;")
        self.error.setWordWrap(True)
        self.error.hide()
        self.column.addWidget(self.error)
        self.buttons = _buttons(self, ok_text)
        self.column.addWidget(self.buttons)

    def accept(self) -> None:  # noqa: D401 - Qt override
        try:
            self.values()
        except ops.OpsError as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        super().accept()

    def values(self) -> dict:  # pragma: no cover - overridden
        return {}


class RotateDialog(_FormDialog):
    def __init__(self, page_count: int, current: int, selected=None, parent=None):
        super().__init__("Rotate pages", parent, "Rotate")
        self.pages = PageChooser(page_count, current, "current", selected, self)
        self.form.addRow("Pages", self.pages)
        self.angle = QComboBox(self)
        self.angle.addItem("90° clockwise", 90)
        self.angle.addItem("90° counter-clockwise", -90)
        self.angle.addItem("180°", 180)
        self.form.addRow("Turn", self.angle)

    def values(self) -> dict:
        return {"pages": self.pages.pages(), "degrees": int(self.angle.currentData())}


class PagesDialog(_FormDialog):
    """Just a page choice: delete, extract, duplicate."""

    def __init__(self, title: str, ok_text: str, page_count: int, current: int, selected=None, parent=None):
        super().__init__(title, parent, ok_text)
        self.pages = PageChooser(page_count, current, "current", selected, self)
        self.form.addRow("Pages", self.pages)

    def values(self) -> dict:
        return {"pages": self.pages.pages()}


class InsertBlankDialog(_FormDialog):
    def __init__(self, page_count: int, current: int, parent=None):
        super().__init__("Insert blank pages", parent, "Insert")
        self._count = page_count
        self._current = current
        self.count = QSpinBox(self)
        self.count.setRange(1, 500)
        self.form.addRow("How many", self.count)
        self.where = QComboBox(self)
        self.where.addItem(f"After page {current + 1}", current + 1)
        self.where.addItem(f"Before page {current + 1}", current)
        self.where.addItem("At the start", 0)
        self.where.addItem("At the end", page_count)
        self.form.addRow("Where", self.where)
        self.size = QComboBox(self)
        self.size.addItem("Same as that page", None)
        for name in ops.PAGE_SIZES:
            self.size.addItem(name, name)
        self.form.addRow("Size", self.size)

    def values(self) -> dict:
        return {
            "at": int(self.where.currentData()),
            "count": self.count.value(),
            "size": self.size.currentData(),
        }


class InsertFileDialog(_FormDialog):
    def __init__(self, path: str, page_count: int, current: int, parent=None):
        super().__init__("Insert pages from a file", parent, "Insert")
        self.path = path
        self.form.addRow("File", QLabel(Path(path).name, self))
        self.range_edit = QLineEdit(self)
        self.range_edit.setPlaceholderText("All pages, or e.g. 1-3, 7")
        self.form.addRow("Its pages", self.range_edit)
        self.where = QComboBox(self)
        self.where.addItem(f"After page {current + 1}", current + 1)
        self.where.addItem(f"Before page {current + 1}", current)
        self.where.addItem("At the start", 0)
        self.where.addItem("At the end", page_count)
        self.form.addRow("Where", self.where)

    def values(self) -> dict:
        return {
            "path": self.path,
            "at": int(self.where.currentData()),
            "pages": self.range_edit.text().strip() or None,
        }


class CropDialog(_FormDialog):
    """Margins to trim, in millimetres, as the page is seen."""

    def __init__(self, page_count: int, current: int, selected=None, parent=None):
        super().__init__("Crop pages", parent, "Crop")
        self.pages = PageChooser(page_count, current, "current", selected, self)
        self.form.addRow("Pages", self.pages)
        self.margins = {}
        grid = QGridLayout()
        for row, (name, label) in enumerate(
            (("left", "Left"), ("top", "Top"), ("right", "Right"), ("bottom", "Bottom"))
        ):
            spin = QDoubleSpinBox(self)
            spin.setRange(0.0, 500.0)
            spin.setDecimals(1)
            spin.setSuffix(" mm")
            self.margins[name] = spin
            grid.addWidget(QLabel(label, self), row // 2, (row % 2) * 2)
            grid.addWidget(spin, row // 2, (row % 2) * 2 + 1)
        self.form.addRow("Trim", grid)

    def values(self) -> dict:
        to_pt = 72.0 / 25.4
        values = {name: spin.value() * to_pt for name, spin in self.margins.items()}
        values["pages"] = self.pages.pages()
        return values


class MergeDialog(_FormDialog):
    """An ordered list of files to join; PDFs and pictures can be mixed."""

    FILTER = "PDFs and pictures (*.pdf *.png *.jpg *.jpeg *.tif *.tiff *.bmp *.gif *.webp);;All files (*)"

    def __init__(self, start_dir: str, first: list[str] | None = None, title: str = "Combine files", parent=None):
        super().__init__(title, parent, "Combine")
        self._start = start_dir
        self.files = QListWidget(self)
        self.files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.files.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        for path in first or []:
            self.files.addItem(path)
        side = QVBoxLayout()
        for label, slot in (
            ("Add files...", self._add),
            ("Remove", self._remove),
            ("Move up", lambda: self._move(-1)),
            ("Move down", lambda: self._move(1)),
        ):
            button = QPushButton(label, self)
            button.clicked.connect(slot)
            side.addWidget(button)
        side.addStretch(1)
        row = QHBoxLayout()
        row.addWidget(self.files, 1)
        row.addLayout(side)
        self.form.addRow(QLabel("Files are joined top to bottom. Drag to reorder.", self))
        self.form.addRow(row)
        self.bookmarks = QCheckBox("Add a bookmark for each file", self)
        self.bookmarks.setChecked(True)
        self.form.addRow(self.bookmarks)

    def _add(self) -> None:
        paths, _f = QFileDialog.getOpenFileNames(self, "Add files", self._start, self.FILTER)
        for path in paths:
            self.files.addItem(path)

    def _remove(self) -> None:
        for item in self.files.selectedItems():
            self.files.takeItem(self.files.row(item))

    def _move(self, step: int) -> None:
        row = self.files.currentRow()
        target = row + step
        if row < 0 or not 0 <= target < self.files.count():
            return
        item = self.files.takeItem(row)
        self.files.insertItem(target, item)
        self.files.setCurrentRow(target)

    def paths(self) -> list[str]:
        return [self.files.item(i).text() for i in range(self.files.count())]

    def values(self) -> dict:
        paths = self.paths()
        if not paths:
            raise ops.OpsError("Add at least one file.")
        return {"paths": paths, "bookmarks": self.bookmarks.isChecked()}


class SplitDialog(_FormDialog):
    def __init__(self, page_count: int, start_dir: str, stem: str, has_bookmarks: bool, parent=None):
        super().__init__("Split into files", parent, "Split")
        self._count = page_count
        self.group = QButtonGroup(self)
        self.each = QRadioButton("One file per page", self)
        self.every = QRadioButton("Every", self)
        self.every_spin = QSpinBox(self)
        self.every_spin.setRange(1, max(1, page_count))
        self.every_spin.setValue(min(2, max(1, page_count)))
        self.every_spin.setSuffix(" pages")
        self.ranges = QRadioButton("At these ranges:", self)
        self.ranges_edit = QLineEdit(self)
        self.ranges_edit.setPlaceholderText("1-3; 4-10; 11-")
        self.marks = QRadioButton("One file per top-level bookmark", self)
        self.marks.setEnabled(has_bookmarks)
        for button in (self.each, self.every, self.ranges, self.marks):
            self.group.addButton(button)
        self.each.setChecked(True)
        every_row = QHBoxLayout()
        every_row.addWidget(self.every)
        every_row.addWidget(self.every_spin)
        every_row.addStretch(1)
        ranges_row = QHBoxLayout()
        ranges_row.addWidget(self.ranges)
        ranges_row.addWidget(self.ranges_edit, 1)
        self.form.addRow(self.each)
        self.form.addRow(every_row)
        self.form.addRow(ranges_row)
        self.form.addRow(self.marks)
        self.folder = _FolderField(start_dir, self)
        self.form.addRow("Save into", self.folder)
        self.stem = QLineEdit(stem, self)
        self.form.addRow("File names", self.stem)
        self.form.addRow("", QLabel("Files are named like name-01.pdf, name-02.pdf ...", self))

    def values(self) -> dict:
        if self.every.isChecked():
            plan = ops.SplitPlan(every=self.every_spin.value())
        elif self.ranges.isChecked():
            parts = [p for p in self.ranges_edit.text().replace(";", "|").split("|") if p.strip()]
            if not parts:
                raise ops.OpsError("Type the ranges, separated by semicolons.")
            for part in parts:
                ops.parse_ranges(part, self._count)
            plan = ops.SplitPlan(ranges=parts)
        elif self.marks.isChecked():
            plan = ops.SplitPlan(by_bookmarks=True)
        else:
            plan = ops.SplitPlan()
        folder = self.folder.path()
        if not folder:
            raise ops.OpsError("Choose a folder to save into.")
        return {"plan": plan, "folder": folder, "stem": self.stem.text().strip() or "document"}


class _FolderField(QWidget):
    def __init__(self, start: str, parent=None):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.edit = QLineEdit(start, self)
        button = QPushButton("Choose...", self)
        button.clicked.connect(self._choose)
        row.addWidget(self.edit, 1)
        row.addWidget(button)

    def _choose(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Choose a folder", self.edit.text())
        if folder:
            self.edit.setText(folder)

    def path(self) -> str:
        return self.edit.text().strip()


class StampTextDialog(_FormDialog):
    """Page numbers, headers and footers, Bates numbering."""

    def __init__(self, page_count: int, current: int, mode: str = "numbers", parent=None):
        title = "Add page numbers" if mode == "numbers" else "Add header or footer"
        super().__init__(title, parent, "Add")
        self.pages = PageChooser(page_count, current, "all", None, self)
        self.form.addRow("Pages", self.pages)
        self.template = QLineEdit("Page {n} of {total}" if mode == "numbers" else "{filename}", self)
        self.form.addRow("Text", self.template)
        self.form.addRow(
            "",
            QLabel(
                "{n} page number, {n:06} padded (Bates), {total} page count, "
                "{filename} file name, {date} today",
                self,
            ),
        )
        self.position = QComboBox(self)
        for key in ops.POSITIONS:
            self.position.addItem(POSITION_LABELS[key], key)
        self.position.setCurrentIndex(
            list(ops.POSITIONS).index("bottom-center" if mode == "numbers" else "top-center")
        )
        self.form.addRow("Position", self.position)
        self.start = QSpinBox(self)
        self.start.setRange(0, 10_000_000)
        self.start.setValue(1)
        self.form.addRow("First number", self.start)
        self.size = QDoubleSpinBox(self)
        self.size.setRange(5.0, 72.0)
        self.size.setValue(10.0)
        self.size.setSuffix(" pt")
        self.form.addRow("Size", self.size)
        self.color = ColorSwatchButton("#000000", STAMP_COLORS, "Text colour", self)
        self.form.addRow("Colour", self.color)

    def values(self) -> dict:
        if not self.template.text().strip():
            raise ops.OpsError("Type the text to add.")
        return {
            "pages": self.pages.pages(),
            "template": self.template.text(),
            "position": self.position.currentData(),
            "start": self.start.value(),
            "fontsize": self.size.value(),
            "color": _rgb(self.color.color()),
        }


class WatermarkDialog(_FormDialog):
    def __init__(self, page_count: int, current: int, parent=None):
        super().__init__("Add watermark", parent, "Add")
        self.pages = PageChooser(page_count, current, "all", None, self)
        self.form.addRow("Pages", self.pages)
        self.text = QLineEdit("CONFIDENTIAL", self)
        self.form.addRow("Text", self.text)
        self.size = QDoubleSpinBox(self)
        self.size.setRange(8.0, 300.0)
        self.size.setValue(64.0)
        self.size.setSuffix(" pt")
        self.form.addRow("Size", self.size)
        self.angle = QSpinBox(self)
        self.angle.setRange(-180, 180)
        self.angle.setValue(45)
        self.angle.setSuffix("°")
        self.form.addRow("Angle", self.angle)
        self.opacity = QSpinBox(self)
        self.opacity.setRange(5, 100)
        self.opacity.setValue(30)
        self.opacity.setSuffix(" %")
        self.form.addRow("Opacity", self.opacity)
        self.color = ColorSwatchButton("#9e9e9e", STAMP_COLORS, "Watermark colour", self)
        self.form.addRow("Colour", self.color)
        self.behind = QCheckBox("Put it behind the page's contents", self)
        self.form.addRow(self.behind)

    def values(self) -> dict:
        if not self.text.text().strip():
            raise ops.OpsError("Type the watermark text.")
        return {
            "pages": self.pages.pages(),
            "text": self.text.text(),
            "fontsize": self.size.value(),
            "angle": float(self.angle.value()),
            "opacity": self.opacity.value() / 100.0,
            "color": _rgb(self.color.color()),
            "behind": self.behind.isChecked(),
        }


class MetadataDialog(_FormDialog):
    def __init__(self, metadata: dict[str, str], parent=None):
        super().__init__("Document properties", parent, "Apply")
        self.fields: dict[str, QLineEdit] = {}
        for key in ops.METADATA_KEYS:
            edit = QLineEdit(metadata.get(key, ""), self)
            self.fields[key] = edit
            self.form.addRow(key.capitalize(), edit)

    def values(self) -> dict:
        return {key: edit.text() for key, edit in self.fields.items()}


class SecurityDialog(_FormDialog):
    """Passwords and permissions for a protected copy."""

    LABELS = {
        "print": "Print",
        "copy": "Copy text and pictures",
        "modify": "Change the document",
        "annotate": "Add comments",
        "forms": "Fill in forms",
        "assemble": "Insert, rotate or delete pages",
    }

    def __init__(self, parent=None):
        super().__init__("Protect with a password", parent, "Save protected copy...")
        self.user = QLineEdit(self)
        self.user.setEchoMode(QLineEdit.EchoMode.Password)
        self.form.addRow("Password to open", self.user)
        self.confirm = QLineEdit(self)
        self.confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self.form.addRow("Type it again", self.confirm)
        self.owner = QLineEdit(self)
        self.owner.setEchoMode(QLineEdit.EchoMode.Password)
        self.owner.setPlaceholderText("Optional: needed to change these permissions")
        self.form.addRow("Permissions password", self.owner)
        self.allowed: dict[str, QCheckBox] = {}
        for key, label in self.LABELS.items():
            box = QCheckBox(label, self)
            box.setChecked(True)
            self.allowed[key] = box
            self.form.addRow("" if self.allowed and len(self.allowed) > 1 else "Allow", box)
        self.form.addRow("", QLabel("Encrypted with AES-256.", self))

    def values(self) -> dict:
        if not self.user.text() and not self.owner.text():
            raise ops.OpsError("Type a password.")
        if self.user.text() != self.confirm.text():
            raise ops.OpsError("The two passwords are different.")
        return {
            "user_password": self.user.text(),
            "owner_password": self.owner.text(),
            "permissions": tuple(k for k, box in self.allowed.items() if box.isChecked()),
        }


class OptimizeDialog(_FormDialog):
    def __init__(self, parent=None):
        super().__init__("Reduce file size", parent, "Save smaller copy...")
        self.images = QCheckBox("Shrink pictures to", self)
        self.images.setChecked(True)
        self.dpi = QSpinBox(self)
        self.dpi.setRange(36, 600)
        self.dpi.setValue(150)
        self.dpi.setSuffix(" dpi")
        row = QHBoxLayout()
        row.addWidget(self.images)
        row.addWidget(self.dpi)
        row.addStretch(1)
        self.form.addRow(row)
        self.quality = QSpinBox(self)
        self.quality.setRange(10, 100)
        self.quality.setValue(75)
        self.form.addRow("JPEG quality", self.quality)
        self.fonts = QCheckBox("Keep only the font characters that are used", self)
        self.fonts.setChecked(True)
        self.form.addRow(self.fonts)
        self.scrub = QCheckBox("Remove metadata, scripts, attachments and thumbnails", self)
        self.form.addRow(self.scrub)

    def values(self) -> dict:
        return {
            "image_dpi": self.dpi.value() if self.images.isChecked() else 0,
            "image_quality": self.quality.value(),
            "subset_fonts": self.fonts.isChecked(),
            "scrub": self.scrub.isChecked(),
        }


class ExportImagesDialog(_FormDialog):
    def __init__(self, page_count: int, current: int, start_dir: str, stem: str, selected=None, parent=None):
        super().__init__("Export pages as pictures", parent, "Export")
        self.pages = PageChooser(page_count, current, "all", selected, self)
        self.form.addRow("Pages", self.pages)
        self.fmt = QComboBox(self)
        self.fmt.addItem("PNG", "png")
        self.fmt.addItem("JPEG", "jpg")
        self.form.addRow("Format", self.fmt)
        self.dpi = QSpinBox(self)
        self.dpi.setRange(36, 1200)
        self.dpi.setValue(150)
        self.dpi.setSuffix(" dpi")
        self.form.addRow("Resolution", self.dpi)
        self.folder = _FolderField(start_dir, self)
        self.form.addRow("Save into", self.folder)
        self.stem = QLineEdit(stem, self)
        self.form.addRow("File names", self.stem)

    def values(self) -> dict:
        if not self.folder.path():
            raise ops.OpsError("Choose a folder to save into.")
        return {
            "pages": self.pages.pages(),
            "fmt": self.fmt.currentData(),
            "dpi": self.dpi.value(),
            "folder": self.folder.path(),
            "stem": self.stem.text().strip() or "page",
        }


class RedactSearchDialog(_FormDialog):
    def __init__(self, page_count: int, current: int, parent=None):
        super().__init__("Find and redact", parent, "Mark for redaction")
        self.text = QLineEdit(self)
        self.text.setPlaceholderText("A name, a number, any words")
        self.form.addRow("Text", self.text)
        self.pages = PageChooser(page_count, current, "all", None, self)
        self.form.addRow("Pages", self.pages)
        self.form.addRow(
            "",
            QLabel(
                "Every match gets a red mark. Nothing is removed until you choose "
                "Apply redactions.",
                self,
            ),
        )

    def values(self) -> dict:
        if not self.text.text().strip():
            raise ops.OpsError("Type the text to find.")
        return {"needle": self.text.text().strip(), "pages": self.pages.pages()}


class StylePropertiesDialog(_FormDialog):
    """Colour, opacity and note text of one annotation."""

    def __init__(self, kind: str, color: str | None, opacity: float, content: str, parent=None):
        super().__init__(f"{kind} properties", parent, "Apply")
        self.color = None
        if color is not None:
            self.color = ColorSwatchButton(
                color, ["#d32f2f", "#1565c0", "#2e7d32", "#f9a825", "#6a1b9a", "#000000"], "Colour", self
            )
            self.form.addRow("Colour", self.color)
        self.opacity = QSpinBox(self)
        self.opacity.setRange(5, 100)
        self.opacity.setValue(int(round(opacity * 100)))
        self.opacity.setSuffix(" %")
        self.form.addRow("Opacity", self.opacity)
        self.content = QLineEdit(content, self)
        self.form.addRow("Comment", self.content)

    def values(self) -> dict:
        return {
            "color": _rgb(self.color.color()) if self.color is not None else None,
            "opacity": self.opacity.value() / 100.0,
            "content": self.content.text(),
        }


class SignaturePad(QWidget):
    """Draw a signature with the mouse or a pen tablet."""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(440, 170)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("background: white; border: 1px solid #999;")
        self.strokes: list[list[QPointF]] = []
        self.pen_color = QColor("#0d2a6b")

    def clear(self) -> None:
        self.strokes = []
        self.update()
        self.changed.emit()

    def is_empty(self) -> bool:
        return not any(len(s) > 1 for s in self.strokes)

    def add_stroke(self, points: list[tuple[float, float]]) -> None:
        """For tests and scripted use: add a stroke in widget coordinates."""
        self.strokes.append([QPointF(x, y) for x, y in points])
        self.update()
        self.changed.emit()

    def mousePressEvent(self, event) -> None:
        self.strokes.append([QPointF(event.position())])
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if self.strokes and event.buttons() & Qt.MouseButton.LeftButton:
            self.strokes[-1].append(QPointF(event.position()))
            self.update()

    def mouseReleaseEvent(self, _event) -> None:
        self.changed.emit()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QColor("#bbbbbb"))
        baseline = self.height() * 0.75
        painter.drawLine(QPointF(20, baseline), QPointF(self.width() - 20, baseline))
        self._draw(painter, QPointF(0, 0))
        painter.end()

    def _draw(self, painter: QPainter, offset: QPointF) -> None:
        pen = QPen(self.pen_color)
        pen.setWidthF(2.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        for stroke in self.strokes:
            if len(stroke) < 2:
                continue
            path = QPainterPath(stroke[0] - offset)
            for point in stroke[1:]:
                path.lineTo(point - offset)
            painter.drawPath(path)

    def to_png(self) -> bytes:
        """The signature, cropped to its ink, on a transparent background."""
        points = [p for stroke in self.strokes for p in stroke]
        if not points:
            return b""
        left = min(p.x() for p in points) - 4
        top = min(p.y() for p in points) - 4
        right = max(p.x() for p in points) + 4
        bottom = max(p.y() for p in points) + 4
        scale = 3  # print-quality ink
        width = max(1, int((right - left) * scale))
        height = max(1, int((bottom - top) * scale))
        image = QImage(width, height, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(scale, scale)
        self._draw(painter, QPointF(left, top))
        painter.end()
        return image_png_bytes(image)


class SignatureDialog(QDialog):
    """Draw a signature, or load a picture of one. ``png()`` returns the result."""

    def __init__(self, start_dir: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Signature")
        self._start = start_dir
        self._loaded: bytes = b""
        column = QVBoxLayout(self)
        column.addWidget(QLabel("Sign in the box, then click a page to place it.", self))
        self.pad = SignaturePad(self)
        column.addWidget(self.pad, 1)
        row = QHBoxLayout()
        clear = QPushButton("Clear", self)
        clear.clicked.connect(self._clear)
        load = QPushButton("Use a picture...", self)
        load.clicked.connect(self._load)
        row.addWidget(clear)
        row.addWidget(load)
        row.addStretch(1)
        column.addLayout(row)
        column.addWidget(_buttons(self, "Place signature"))

    def _clear(self) -> None:
        self._loaded = b""
        self.pad.clear()

    def _load(self) -> None:
        path, _f = QFileDialog.getOpenFileName(
            self, "Signature picture", self._start, "Pictures (*.png *.jpg *.jpeg *.bmp *.gif)"
        )
        if path:
            self._loaded = Path(path).read_bytes()
            self.pad.clear()

    def png(self) -> bytes:
        return self._loaded or self.pad.to_png()


def image_png_bytes(image: QImage) -> bytes:
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice

    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    buffer.close()
    return bytes(data.data())


def _rgb(color: str) -> tuple[float, float, float]:
    value = QColor(color)
    return (value.redF(), value.greenF(), value.blueF())


__all__ = [
    "CropDialog",
    "ExportImagesDialog",
    "InsertBlankDialog",
    "InsertFileDialog",
    "MergeDialog",
    "MetadataDialog",
    "OptimizeDialog",
    "PageChooser",
    "PagesDialog",
    "RedactSearchDialog",
    "RotateDialog",
    "SecurityDialog",
    "SignatureDialog",
    "SignaturePad",
    "SplitDialog",
    "StampTextDialog",
    "StylePropertiesDialog",
    "WatermarkDialog",
    "image_png_bytes",
]
