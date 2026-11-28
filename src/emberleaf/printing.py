"""Printing: Ctrl+P opens one dialog with a live sheet preview and every setting.

The work is split in two so it can be tested without a printer:

* :class:`PrintJob` turns a document and a :class:`PrintSettings` into a list of
  *sheets* (the pieces of paper that come out, each holding one or more pages) and
  paints any sheet onto any ``QPainter`` - a ``QPrinter`` for the real job, or a
  ``QImage`` for the preview. Both go through :meth:`PrintJob.paint_sheet`, so the
  preview cannot drift away from what is printed.
* :class:`PrintDialog` holds the controls, a :class:`SheetPreview` that renders only
  the sheet on screen (a 500-page document opens the dialog as fast as a 5-page one),
  and drives a ``QPrinter`` - a system printer from CUPS, or a PDF file.

Pages are rasterised by MuPDF at the chosen quality, the same way the canvas draws
them, so what prints is what the reader sees: annotations and unsaved edits included.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from PySide6.QtCore import QLocale, QMarginsF, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QImage,
    QKeySequence,
    QLinearGradient,
    QPageLayout,
    QPageSize,
    QPainter,
    QPen,
    QShortcut,
)
from PySide6.QtPrintSupport import QPageSetupDialog, QPrinter, QPrinterInfo
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .document import PdfDocument

log = logging.getLogger(__name__)

#: Choices offered for "pages per sheet".
PAGES_PER_SHEET = (1, 2, 4, 6, 9, 16)
#: ``pages per sheet -> (count along the long edge, count along the short edge)``.
_GRIDS = {1: (1, 1), 2: (2, 1), 4: (2, 2), 6: (3, 2), 9: (3, 3), 16: (4, 4)}
#: Raster quality presets, in dots per inch.
QUALITY_DPI = {"Draft (150 dpi)": 150, "Normal (300 dpi)": 300, "High (600 dpi)": 600}
#: Paper sizes offered when the printer does not say what it takes.
COMMON_PAPER = (
    QPageSize.PageSizeId.A4,
    QPageSize.PageSizeId.Letter,
    QPageSize.PageSizeId.Legal,
    QPageSize.PageSizeId.A3,
    QPageSize.PageSizeId.A5,
    QPageSize.PageSizeId.B5,
    QPageSize.PageSizeId.Executive,
    QPageSize.PageSizeId.Tabloid,
)
#: Gap between pages printed several to a sheet, in millimetres.
N_UP_GAP_MM = 4.0
#: Ceiling on one page's raster, so a huge custom scale cannot exhaust memory.
MAX_RASTER_PIXELS = 48_000_000
#: Name of the printer entry that writes a PDF file instead.
PDF_PRINTER = "Save as PDF file"
#: Setting key under which the last-used options are remembered.
SETTINGS_KEY = "print_settings"


# -- settings -------------------------------------------------------------------


@dataclass
class PrintSettings:
    """Everything the dialog lets the user choose, as plain values."""

    #: ``"all"``, ``"current"`` or ``"range"``.
    pages: str = "all"
    #: The range typed in, such as ``"1-3, 5, 9-"``. Used when ``pages == "range"``.
    range_text: str = ""
    #: ``"all"``, ``"odd"`` or ``"even"`` pages of the chosen range.
    subset: str = "all"
    reverse: bool = False
    copies: int = 1
    collate: bool = True
    #: A ``QPageSize`` key such as ``"A4"``, or ``""`` for the printer's default.
    paper: str = ""
    #: ``"auto"``, ``"portrait"`` or ``"landscape"``.
    orientation: str = "auto"
    #: ``"none"``, ``"long"`` or ``"short"`` (the edge the sheet flips on).
    duplex: str = "none"
    #: ``"fit"``, ``"shrink"``, ``"actual"`` or ``"custom"``.
    scaling: str = "fit"
    custom_scale: int = 100
    auto_rotate: bool = True
    center: bool = True
    per_sheet: int = 1
    #: ``"horizontal"`` (across, then down) or ``"vertical"`` (down, then across).
    order: str = "horizontal"
    borders: bool = False
    margin_mm: float = 6.0
    color: bool = True
    dpi: int = 300
    annotations: bool = True
    #: Printer name, or :data:`PDF_PRINTER`; ``""`` means the system default.
    printer: str = ""

    #: Per-job choices that should not carry over to the next time the dialog opens:
    #: a remembered "reverse" or "odd pages only" would silently waste paper.
    TRANSIENT = ("pages", "range_text", "copies", "subset", "reverse")

    def to_json(self) -> str:
        data = asdict(self)
        for key in self.TRANSIENT:
            data.pop(key, None)
        return json.dumps(data, sort_keys=True)

    @classmethod
    def from_json(cls, text: str | None) -> "PrintSettings":
        settings = cls()
        if not text:
            return settings
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return settings
        if not isinstance(data, dict):
            return settings
        known = {f.name: f for f in fields(cls)}
        for key, value in data.items():
            if key in known and key not in cls.TRANSIENT:
                default = getattr(settings, key)
                if isinstance(default, bool):
                    value = bool(value)
                elif isinstance(default, int):
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        continue
                elif isinstance(default, float):
                    try:
                        value = float(value)
                    except (TypeError, ValueError):
                        continue
                elif not isinstance(value, str):
                    continue
                setattr(settings, key, value)
        settings.normalise()
        return settings

    def normalise(self) -> None:
        """Pull anything out of range back to a value the job can use."""
        if self.pages not in ("all", "current", "range"):
            self.pages = "all"
        if self.subset not in ("all", "odd", "even"):
            self.subset = "all"
        if self.orientation not in ("auto", "portrait", "landscape"):
            self.orientation = "auto"
        if self.duplex not in ("none", "long", "short"):
            self.duplex = "none"
        if self.scaling not in ("fit", "shrink", "actual", "custom"):
            self.scaling = "fit"
        if self.order not in ("horizontal", "vertical"):
            self.order = "horizontal"
        if self.per_sheet not in PAGES_PER_SHEET:
            self.per_sheet = 1
        if self.dpi not in QUALITY_DPI.values():
            self.dpi = 300
        self.custom_scale = max(10, min(400, int(self.custom_scale)))
        self.copies = max(1, min(999, int(self.copies)))
        self.margin_mm = max(0.0, min(50.0, float(self.margin_mm)))


def parse_page_ranges(text: str, count: int) -> list[int]:
    """``"1-3, 5, 9-"`` -> zero-based page numbers, in the order written.

    ``a-b`` is inclusive and may run backwards (``5-3`` prints 5, 4, 3); ``a-`` runs to
    the last page and ``-b`` from the first. Commas, semicolons and spaces separate
    parts. Raises :class:`ValueError` with a message fit for the user.
    """
    # "1 - 3" means "1-3": close up the spaces around dashes before splitting.
    cleaned = re.sub(r"\s*-\s*", "-", text.strip())
    merged = [part for part in re.split(r"[,;\s]+", cleaned) if part]
    if not merged:
        raise ValueError("Type the pages to print, such as 1-3, 5")
    pages: list[int] = []
    for part in merged:
        if part.count("-") > 1:
            raise ValueError(f"'{part}' is not a page range")
        if "-" in part:
            first_text, last_text = part.split("-")
            first = _page_number(first_text, count) if first_text else 1
            last = _page_number(last_text, count) if last_text else count
            step = 1 if last >= first else -1
            pages.extend(number - 1 for number in range(first, last + step, step))
        else:
            pages.append(_page_number(part, count) - 1)
    return pages


def _page_number(text: str, count: int) -> int:
    if not text.isdigit():
        raise ValueError(f"'{text}' is not a page number")
    number = int(text)
    if not 1 <= number <= count:
        raise ValueError(f"There is no page {number}; the document has {count}")
    return number


def select_pages(settings: PrintSettings, count: int, current: int) -> list[int]:
    """The zero-based pages to print, in print order. May raise :class:`ValueError`."""
    if count <= 0:
        return []
    if settings.pages == "current":
        pages = [max(0, min(count - 1, current))]
    elif settings.pages == "range":
        pages = parse_page_ranges(settings.range_text, count)
    else:
        pages = list(range(count))
    # Odd and even mean the page numbers printed on the pages, which count from 1.
    if settings.subset == "odd":
        pages = [pno for pno in pages if pno % 2 == 0]
    elif settings.subset == "even":
        pages = [pno for pno in pages if pno % 2 == 1]
    if settings.reverse:
        pages.reverse()
    return pages


def grid_for(per_sheet: int, landscape: bool) -> tuple[int, int]:
    """``(columns, rows)`` of an n-up sheet in the given orientation."""
    long_edge, short_edge = _GRIDS.get(per_sheet, (1, 1))
    return (long_edge, short_edge) if landscape else (short_edge, long_edge)


def _fit(width: float, height: float, box_w: float, box_h: float) -> float:
    if width <= 0 or height <= 0:
        return 0.0
    return min(box_w / width, box_h / height)


# -- the job --------------------------------------------------------------------


@dataclass
class Placement:
    """Where one page lands on a sheet, in the sheet's device units."""

    pno: int
    #: The cell the page is confined to.
    cell: QRectF
    #: The page's own (unrotated) width and height as drawn, and its centre.
    width: float
    height: float
    center: QPointF
    rotated: bool
    #: Device units per PDF point.
    scale: float


class PrintJob:
    """A document, the options chosen, and the sheets that follow from them."""

    def __init__(self, doc: PdfDocument, settings: PrintSettings, current_page: int = 0):
        self.doc = doc
        self.settings = settings
        self.current_page = current_page
        self.pages: list[int] = []
        self.error = ""
        self._sizes = doc.page_sizes()
        try:
            self.pages = select_pages(settings, len(self._sizes), current_page)
        except ValueError as exc:
            self.error = str(exc)
        if not self.pages and not self.error:
            self.error = "No pages match these settings"
        per = max(1, settings.per_sheet)
        self.sheets: list[list[int]] = [
            self.pages[start:start + per] for start in range(0, len(self.pages), per)
        ]

    @property
    def ok(self) -> bool:
        return not self.error and bool(self.sheets)

    @property
    def sheet_count(self) -> int:
        return len(self.sheets)

    def page_size(self, pno: int) -> tuple[float, float]:
        return self._sizes[pno]

    # -- paper --------------------------------------------------------------

    def landscape_for(self, paper: QPageSize) -> bool:
        """The sheet orientation: as chosen, or for "auto" whichever prints larger."""
        orientation = self.settings.orientation
        if orientation == "landscape":
            return True
        if orientation == "portrait" or not self.pages:
            return False
        size = paper.size(QPageSize.Unit.Point)
        short, long_ = sorted((size.width(), size.height()))
        width, height = self.page_size(self.pages[0])
        scores = []
        for landscape in (False, True):
            sheet_w, sheet_h = (long_, short) if landscape else (short, long_)
            cols, rows = grid_for(self.settings.per_sheet, landscape)
            # Unrotated fit only: paper that matches the page's own shape beats
            # turning the page sideways on the other orientation.
            scores.append(_fit(width, height, sheet_w / cols, sheet_h / rows))
        # Portrait wins a tie: it is what a printer expects.
        return scores[1] > scores[0] * 1.001

    # -- layout -------------------------------------------------------------

    def placements(self, sheet: int, rect: QRectF, device_dpi: float) -> list[Placement]:
        """Lay the pages of ``sheet`` out inside ``rect`` (the printable area)."""
        settings = self.settings
        landscape = rect.width() > rect.height()
        cols, rows = grid_for(settings.per_sheet, landscape)
        gap = 0.0 if settings.per_sheet == 1 else N_UP_GAP_MM / 25.4 * device_dpi
        cell_w = max(1.0, (rect.width() - gap * (cols - 1)) / cols)
        cell_h = max(1.0, (rect.height() - gap * (rows - 1)) / rows)
        natural = device_dpi / 72.0
        out = []
        for index, pno in enumerate(self.sheets[sheet]):
            if settings.order == "vertical":
                col, row = divmod(index, rows)
            else:
                row, col = divmod(index, cols)
            cell = QRectF(
                rect.left() + col * (cell_w + gap),
                rect.top() + row * (cell_h + gap),
                cell_w,
                cell_h,
            )
            width, height = self.page_size(pno)
            fit_straight = _fit(width, height, cell_w, cell_h)
            fit_turned = _fit(height, width, cell_w, cell_h)
            rotated = settings.auto_rotate and fit_turned > fit_straight * 1.001
            fit = fit_turned if rotated else fit_straight
            if settings.scaling == "fit":
                scale = fit
            elif settings.scaling == "shrink":
                scale = min(fit, natural)
            elif settings.scaling == "actual":
                scale = natural
            else:
                scale = natural * settings.custom_scale / 100.0
            drawn_w, drawn_h = width * scale, height * scale
            box_w, box_h = (drawn_h, drawn_w) if rotated else (drawn_w, drawn_h)
            if settings.center:
                center = cell.center()
            else:
                center = QPointF(cell.left() + box_w / 2, cell.top() + box_h / 2)
            out.append(Placement(pno, cell, drawn_w, drawn_h, center, rotated, scale))
        return out

    # -- painting -----------------------------------------------------------

    def render_page(self, pno: int, zoom: float) -> QImage:
        """One page as an image, ``zoom`` pixels per point, with the job's options."""
        samples, width, height, stride, gray = self.doc.render_for_print(
            pno, zoom, annots=self.settings.annotations, gray=not self.settings.color
        )
        fmt = QImage.Format.Format_Grayscale8 if gray else QImage.Format.Format_RGB888
        return QImage(samples, width, height, stride, fmt).copy()

    def paint_sheet(
        self,
        painter: QPainter,
        sheet: int,
        rect: QRectF,
        device_dpi: float,
        max_dpi: float | None = None,
    ) -> None:
        """Paint one sheet's pages into ``rect`` on ``painter``'s device.

        ``device_dpi`` is the device's resolution (``rect`` is in its pixels); pages
        are rasterised at the job's quality, never finer than the device can show
        and never finer than ``max_dpi`` when that is given (the preview's limit).
        """
        if not (0 <= sheet < len(self.sheets)):
            return
        quality = float(self.settings.dpi)
        if max_dpi is not None:
            quality = min(quality, max_dpi)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        for place in self.placements(sheet, rect, device_dpi):
            # Pixels per point of the raster: the quality asked for, scaled with the
            # page, but no finer than the device itself resolves.
            zoom = min(place.scale, place.scale * quality / device_dpi)
            width, height = self.page_size(place.pno)
            pixels = width * height * zoom * zoom
            if pixels > MAX_RASTER_PIXELS:
                zoom *= math.sqrt(MAX_RASTER_PIXELS / pixels)
            zoom = max(zoom, 0.05)
            try:
                image = self.render_page(place.pno, zoom)
            except Exception as exc:  # pragma: no cover - MuPDF failures are rare
                log.warning("could not render page %s for printing: %s", place.pno, exc)
                continue
            painter.save()
            painter.setClipRect(place.cell)
            painter.translate(place.center)
            if place.rotated:
                painter.rotate(90)
            target = QRectF(-place.width / 2, -place.height / 2, place.width, place.height)
            painter.drawImage(target, image)
            if self.settings.borders:
                pen = QPen(QColor("#000000"))
                pen.setWidthF(max(1.0, device_dpi / 300.0))
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(target)
            painter.restore()
        painter.restore()

    def sequence(self, copies: int, collate: bool) -> list[int]:
        """The order sheets come out in when copies have to be made by hand."""
        sheets = list(range(len(self.sheets)))
        copies = max(1, copies)
        if collate:
            return sheets * copies
        return [sheet for sheet in sheets for _ in range(copies)]


# -- the printer ----------------------------------------------------------------


def default_paper() -> QPageSize:
    """A4, or US Letter where the locale measures in inches."""
    if QLocale().measurementSystem() == QLocale.MeasurementSystem.ImperialUSSystem:
        return QPageSize(QPageSize.PageSizeId.Letter)
    return QPageSize(QPageSize.PageSizeId.A4)


def page_size_for_key(key: str) -> QPageSize | None:
    for size_id in QPageSize.PageSizeId:
        if size_id == QPageSize.PageSizeId.Custom:
            continue
        if QPageSize.key(size_id) == key:
            return QPageSize(size_id)
    return None


def configure_printer(printer: QPrinter, job: PrintJob, output_file: str = "") -> None:
    """Apply a job's paper, margins, copies, duplex and colour to ``printer``."""
    settings = job.settings
    if settings.printer == PDF_PRINTER:
        printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        printer.setOutputFileName(output_file)
    else:
        printer.setOutputFormat(QPrinter.OutputFormat.NativeFormat)
        if settings.printer:
            printer.setPrinterName(settings.printer)
    paper = page_size_for_key(settings.paper) if settings.paper else None
    if paper is None:
        paper = printer_default_paper(settings.printer)
    landscape = job.landscape_for(paper)
    margin = settings.margin_mm
    layout = QPageLayout(
        paper,
        QPageLayout.Orientation.Landscape if landscape else QPageLayout.Orientation.Portrait,
        QMarginsF(margin, margin, margin, margin),
        QPageLayout.Unit.Millimeter,
    )
    # The printer may raise margins to what its hardware can reach.
    layout.setMode(QPageLayout.Mode.StandardMode)
    printer.setFullPage(False)
    if not printer.setPageLayout(layout):
        printer.setPageSize(paper)
        printer.setPageOrientation(layout.orientation())
        printer.setPageMargins(QMarginsF(margin, margin, margin, margin),
                               QPageLayout.Unit.Millimeter)
    printer.setColorMode(
        QPrinter.ColorMode.Color if settings.color else QPrinter.ColorMode.GrayScale
    )
    printer.setDuplex(
        {
            "long": QPrinter.DuplexMode.DuplexLongSide,
            "short": QPrinter.DuplexMode.DuplexShortSide,
        }.get(settings.duplex, QPrinter.DuplexMode.DuplexNone)
    )
    printer.setCopyCount(settings.copies)
    printer.setCollateCopies(settings.collate)
    printer.setDocName(job.doc.display_name)


def printer_default_paper(name: str) -> QPageSize:
    if name and name != PDF_PRINTER:
        info = QPrinterInfo.printerInfo(name)
        if not info.isNull() and info.defaultPageSize().isValid():
            return info.defaultPageSize()
    elif not name:
        info = QPrinterInfo.defaultPrinter()
        if not info.isNull() and info.defaultPageSize().isValid():
            return info.defaultPageSize()
    return default_paper()


def run_job(printer: QPrinter, job: PrintJob, progress=None) -> bool:
    """Paint every sheet of ``job`` onto an already configured ``printer``.

    ``progress(done, total) -> bool`` is called before each sheet; returning
    ``False`` abandons the job. Returns whether the job ran to the end.
    """
    if not job.ok:
        return False
    copies = printer.copyCount()
    collate = printer.collateCopies()
    if printer.supportsMultipleCopies() or copies <= 1:
        order = list(range(job.sheet_count))
    else:
        # A PDF file (or a printer that cannot copy) gets every copy written out.
        order = job.sequence(copies, collate)
        printer.setCopyCount(1)
    painter = QPainter()
    if not painter.begin(printer):
        return False
    dpi = float(printer.resolution())
    rect = QRectF(printer.pageRect(QPrinter.Unit.DevicePixel))
    rect.moveTo(0, 0)
    finished = True
    try:
        for done, sheet in enumerate(order):
            if progress is not None and not progress(done, len(order)):
                printer.abort()
                finished = False
                break
            if done:
                printer.newPage()
            job.paint_sheet(painter, sheet, rect, dpi)
    finally:
        if painter.isActive():
            painter.end()
    if progress is not None and finished:
        progress(len(order), len(order))
    return finished


# -- the preview ----------------------------------------------------------------


class SheetPreview(QWidget):
    """Draws one sheet of paper as it will come out of the printer.

    Only the sheet on screen is rendered, and the result is cached until the job or
    the widget size changes, so paging through a long document stays quick.
    """

    sheetChanged = Signal(int)

    #: The preview rasterises pages no finer than this.
    PREVIEW_DPI = 144.0

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("printPreview")
        self.setMinimumSize(320, 360)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._job: PrintJob | None = None
        self._layout: QPageLayout | None = None
        self._sheet = 0
        self._cache: tuple | None = None

    @property
    def sheet(self) -> int:
        return self._sheet

    def set_job(self, job: PrintJob | None, layout: QPageLayout | None) -> None:
        self._job = job
        self._layout = layout
        self._cache = None
        count = job.sheet_count if job is not None and job.ok else 0
        self._sheet = max(0, min(self._sheet, count - 1))
        self.update()
        self.sheetChanged.emit(self._sheet)

    def set_sheet(self, sheet: int) -> None:
        job = self._job
        count = job.sheet_count if job is not None and job.ok else 0
        sheet = max(0, min(sheet, count - 1))
        if sheet != self._sheet:
            self._sheet = sheet
            self.update()
            self.sheetChanged.emit(sheet)

    def paper_rect(self) -> QRectF:
        """Where the sheet of paper sits in the widget."""
        if self._layout is None:
            return QRectF()
        full = self._layout.fullRectPoints()
        pad = 18.0
        avail_w = max(10.0, self.width() - 2 * pad)
        avail_h = max(10.0, self.height() - 2 * pad)
        scale = _fit(full.width(), full.height(), avail_w, avail_h)
        width, height = full.width() * scale, full.height() * scale
        return QRectF((self.width() - width) / 2, (self.height() - height) / 2, width, height)

    def sheet_image(self) -> QImage | None:
        """The current sheet rendered at the widget's resolution."""
        job, layout = self._job, self._layout
        if job is None or layout is None or not job.ok:
            return None
        paper = self.paper_rect()
        ratio = self.devicePixelRatioF() or 1.0
        size = QSize(max(1, round(paper.width() * ratio)), max(1, round(paper.height() * ratio)))
        key = (id(job), self._sheet, size.width(), size.height())
        if self._cache is not None and self._cache[0] == key:
            return self._cache[1]
        full = layout.fullRectPoints()
        # Device pixels per inch of this little sheet.
        dpi = size.width() / (full.width() / 72.0)
        paint = layout.paintRectPoints()
        rect = QRectF(
            paint.left() / 72.0 * dpi,
            paint.top() / 72.0 * dpi,
            paint.width() / 72.0 * dpi,
            paint.height() / 72.0 * dpi,
        )
        image = QImage(size, QImage.Format.Format_RGB32)
        image.fill(QColor("#ffffff"))
        painter = QPainter(image)
        job.paint_sheet(painter, self._sheet, rect, dpi, max_dpi=self.PREVIEW_DPI * ratio)
        painter.end()
        if not job.settings.color:
            image = image.convertToFormat(QImage.Format.Format_Grayscale8)
        image.setDevicePixelRatio(ratio)
        self._cache = (key, image)
        return image

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        canvas = self.palette().color(self.backgroundRole())
        painter.fillRect(self.rect(), canvas.darker(118))
        job = self._job
        if job is None or self._layout is None:
            return
        if not job.ok:
            painter.setPen(self.palette().color(self.foregroundRole()))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, job.error)
            return
        paper = self.paper_rect()
        # A soft drop shadow so a white sheet reads on a light background too.
        shadow = paper.translated(3, 4)
        gradient = QLinearGradient(shadow.topLeft(), shadow.bottomRight())
        gradient.setColorAt(0, QColor(0, 0, 0, 70))
        gradient.setColorAt(1, QColor(0, 0, 0, 110))
        painter.fillRect(shadow, gradient)
        image = self.sheet_image()
        if image is not None:
            painter.drawImage(paper, image)
        else:
            painter.fillRect(paper, QColor("#ffffff"))
        # The printable area, as a faint dashed guide.
        full = self._layout.fullRectPoints()
        paint = self._layout.paintRectPoints()
        scale = paper.width() / full.width() if full.width() else 1.0
        guide = QRectF(
            paper.left() + paint.left() * scale,
            paper.top() + paint.top() * scale,
            paint.width() * scale,
            paint.height() * scale,
        )
        pen = QPen(QColor(120, 120, 120, 90))
        pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(guide)
        painter.setPen(QPen(QColor(0, 0, 0, 80)))
        painter.drawRect(paper)

    def wheelEvent(self, event) -> None:
        steps = event.angleDelta().y()
        if steps:
            self.set_sheet(self._sheet + (1 if steps < 0 else -1))
        event.accept()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (Qt.Key.Key_PageDown, Qt.Key.Key_Right, Qt.Key.Key_Down):
            self.set_sheet(self._sheet + 1)
        elif key in (Qt.Key.Key_PageUp, Qt.Key.Key_Left, Qt.Key.Key_Up):
            self.set_sheet(self._sheet - 1)
        elif key == Qt.Key.Key_Home:
            self.set_sheet(0)
        elif key == Qt.Key.Key_End:
            self.set_sheet(1 << 30)
        else:
            super().keyPressEvent(event)


# -- the dialog -----------------------------------------------------------------


class PrintDialog(QDialog):
    """Printer, pages, paper, layout and output settings beside a live preview."""

    def __init__(
        self,
        doc: PdfDocument,
        current_page: int = 0,
        settings: PrintSettings | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("printDialog")
        self.doc = doc
        self.current_page = current_page
        self.settings = settings or PrintSettings()
        self.settings.normalise()
        self.printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        self.job: PrintJob | None = None
        self._loading = True
        self.setWindowTitle(f"Print - {doc.display_name}")
        self.resize(1020, 720)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(120)
        self._refresh_timer.timeout.connect(self.refresh)

        self._build()
        # Page keys move the preview from anywhere in the dialog.
        for key, delta in (("PgDown", 1), ("PgUp", -1)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(
                lambda delta=delta: self.preview.set_sheet(self.preview.sheet + delta)
            )
        self._load(self.settings)
        self._loading = False
        self.refresh()

    # -- construction -------------------------------------------------------

    def _build(self) -> None:
        root = QVBoxLayout(self)
        body = QHBoxLayout()
        root.addLayout(body, 1)

        panel = QWidget(self)
        panel.setObjectName("printSettings")
        column = QVBoxLayout(panel)
        column.setContentsMargins(0, 0, 6, 0)
        column.addWidget(self._build_printer_group())
        column.addWidget(self._build_pages_group())
        column.addWidget(self._build_paper_group())
        column.addWidget(self._build_sizing_group())
        column.addWidget(self._build_output_group())
        column.addStretch(1)
        scroll = QScrollArea(self)
        scroll.setWidget(panel)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(360)
        scroll.setMaximumWidth(420)
        body.addWidget(scroll)

        right = QVBoxLayout()
        self.preview = SheetPreview(self)
        self.preview.sheetChanged.connect(self._on_sheet_changed)
        right.addWidget(self.preview, 1)
        right.addLayout(self._build_navigation())
        body.addLayout(right, 1)

        buttons = QHBoxLayout()
        self.setup_button = QPushButton("Page setup...", self)
        self.setup_button.setToolTip("The system page setup dialog for this printer")
        self.setup_button.clicked.connect(self._system_page_setup)
        buttons.addWidget(self.setup_button)
        self.summary = QLabel("", self)
        self.summary.setObjectName("printSummary")
        buttons.addWidget(self.summary, 1)
        self.cancel_button = QPushButton("Cancel", self)
        self.cancel_button.clicked.connect(self.reject)
        self.print_button = QPushButton("Print", self)
        self.print_button.setDefault(True)
        self.print_button.clicked.connect(self.print_now)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.print_button)
        root.addLayout(buttons)

    def _build_printer_group(self) -> QGroupBox:
        box = QGroupBox("Printer", self)
        form = QFormLayout(box)
        self.printer_box = QComboBox(box)
        default = QPrinterInfo.defaultPrinterName()
        names = QPrinterInfo.availablePrinterNames()
        for name in sorted(names, key=lambda n: (n != default, n.lower())):
            label = f"{name} (default)" if name == default else name
            self.printer_box.addItem(label, name)
        self.printer_box.addItem(PDF_PRINTER, PDF_PRINTER)
        self.printer_box.currentIndexChanged.connect(self._on_printer_changed)
        form.addRow("Name:", self.printer_box)

        self.printer_status = QLabel("", box)
        self.printer_status.setObjectName("printerStatus")
        self.printer_status.setWordWrap(True)
        form.addRow("", self.printer_status)

        file_row = QHBoxLayout()
        self.file_edit = QLineEdit(box)
        self.file_edit.setText(self._default_output_path())
        self.file_edit.textChanged.connect(self._schedule)
        browse = QToolButton(box)
        browse.setText("...")
        browse.setToolTip("Choose where the PDF is written")
        browse.clicked.connect(self._browse_output)
        file_row.addWidget(self.file_edit, 1)
        file_row.addWidget(browse)
        self.file_label = QLabel("File:", box)
        self.file_widget = QWidget(box)
        self.file_widget.setLayout(file_row)
        file_row.setContentsMargins(0, 0, 0, 0)
        form.addRow(self.file_label, self.file_widget)

        copies_row = QHBoxLayout()
        self.copies_spin = QSpinBox(box)
        self.copies_spin.setRange(1, 999)
        self.copies_spin.valueChanged.connect(self._schedule)
        self.collate_check = QCheckBox("Collate", box)
        self.collate_check.setToolTip("Print each copy whole before starting the next")
        self.collate_check.toggled.connect(self._schedule)
        copies_row.addWidget(self.copies_spin)
        copies_row.addWidget(self.collate_check)
        copies_row.addStretch(1)
        form.addRow("Copies:", copies_row)
        return box

    def _build_pages_group(self) -> QGroupBox:
        box = QGroupBox("Pages", self)
        column = QVBoxLayout(box)
        self.pages_group = QButtonGroup(box)
        self.radio_all = QRadioButton(f"All ({self.doc.page_count})", box)
        self.radio_current = QRadioButton(f"Current page ({self.current_page + 1})", box)
        self.radio_range = QRadioButton("Pages:", box)
        for button, mode in (
            (self.radio_all, "all"),
            (self.radio_current, "current"),
            (self.radio_range, "range"),
        ):
            button.setProperty("mode", mode)
            self.pages_group.addButton(button)
        self.pages_group.buttonToggled.connect(self._on_pages_mode)
        column.addWidget(self.radio_all)
        column.addWidget(self.radio_current)
        range_row = QHBoxLayout()
        range_row.addWidget(self.radio_range)
        self.range_edit = QLineEdit(box)
        self.range_edit.setObjectName("printRange")
        self.range_edit.setPlaceholderText("e.g. 1-3, 5, 8-")
        self.range_edit.setToolTip(
            "Pages and ranges separated by commas: 1-3, 5, 8- (8 to the end)"
        )
        self.range_edit.textEdited.connect(lambda _text: self.radio_range.setChecked(True))
        self.range_edit.textChanged.connect(self._schedule)
        range_row.addWidget(self.range_edit, 1)
        column.addLayout(range_row)
        self.range_error = QLabel("", box)
        self.range_error.setObjectName("printRangeError")
        self.range_error.setWordWrap(True)
        self.range_error.setStyleSheet("color: #e65100;")
        self.range_error.hide()
        column.addWidget(self.range_error)

        form = QFormLayout()
        self.subset_box = QComboBox(box)
        self.subset_box.addItem("All pages in range", "all")
        self.subset_box.addItem("Odd pages only", "odd")
        self.subset_box.addItem("Even pages only", "even")
        self.subset_box.currentIndexChanged.connect(self._schedule)
        form.addRow("Include:", self.subset_box)
        column.addLayout(form)
        self.reverse_check = QCheckBox("Reverse order", box)
        self.reverse_check.toggled.connect(self._schedule)
        column.addWidget(self.reverse_check)
        return box

    def _build_paper_group(self) -> QGroupBox:
        box = QGroupBox("Paper", self)
        form = QFormLayout(box)
        self.paper_box = QComboBox(box)
        self.paper_box.currentIndexChanged.connect(self._schedule)
        form.addRow("Size:", self.paper_box)
        self.orientation_box = QComboBox(box)
        self.orientation_box.addItem("Automatic", "auto")
        self.orientation_box.addItem("Portrait", "portrait")
        self.orientation_box.addItem("Landscape", "landscape")
        self.orientation_box.currentIndexChanged.connect(self._schedule)
        form.addRow("Orientation:", self.orientation_box)
        self.duplex_box = QComboBox(box)
        self.duplex_box.addItem("One-sided", "none")
        self.duplex_box.addItem("Two-sided, flip on long edge", "long")
        self.duplex_box.addItem("Two-sided, flip on short edge", "short")
        self.duplex_box.currentIndexChanged.connect(self._schedule)
        form.addRow("Sides:", self.duplex_box)
        self.margin_spin = QDoubleSpinBox(box)
        self.margin_spin.setRange(0.0, 50.0)
        self.margin_spin.setDecimals(1)
        self.margin_spin.setSingleStep(1.0)
        self.margin_spin.setSuffix(" mm")
        self.margin_spin.setToolTip("Blank border around the printed area of each sheet")
        self.margin_spin.valueChanged.connect(self._schedule)
        form.addRow("Margins:", self.margin_spin)
        return box

    def _build_sizing_group(self) -> QGroupBox:
        box = QGroupBox("Page sizing and layout", self)
        form = QFormLayout(box)
        scale_row = QHBoxLayout()
        self.scaling_box = QComboBox(box)
        self.scaling_box.addItem("Fit to printable area", "fit")
        self.scaling_box.addItem("Shrink oversized pages", "shrink")
        self.scaling_box.addItem("Actual size", "actual")
        self.scaling_box.addItem("Custom scale", "custom")
        self.scaling_box.currentIndexChanged.connect(self._on_scaling_changed)
        self.scale_spin = QSpinBox(box)
        self.scale_spin.setRange(10, 400)
        self.scale_spin.setSuffix(" %")
        self.scale_spin.valueChanged.connect(self._schedule)
        scale_row.addWidget(self.scaling_box, 1)
        scale_row.addWidget(self.scale_spin)
        form.addRow("Scale:", scale_row)

        self.per_sheet_box = QComboBox(box)
        for count in PAGES_PER_SHEET:
            self.per_sheet_box.addItem(str(count), count)
        self.per_sheet_box.currentIndexChanged.connect(self._on_per_sheet_changed)
        form.addRow("Pages per sheet:", self.per_sheet_box)
        self.order_box = QComboBox(box)
        self.order_box.addItem("Across, then down", "horizontal")
        self.order_box.addItem("Down, then across", "vertical")
        self.order_box.currentIndexChanged.connect(self._schedule)
        form.addRow("Page order:", self.order_box)

        self.rotate_check = QCheckBox("Auto-rotate pages to fit the paper", box)
        self.rotate_check.toggled.connect(self._schedule)
        form.addRow(self.rotate_check)
        self.center_check = QCheckBox("Center on sheet", box)
        self.center_check.toggled.connect(self._schedule)
        form.addRow(self.center_check)
        self.borders_check = QCheckBox("Print page borders", box)
        self.borders_check.toggled.connect(self._schedule)
        form.addRow(self.borders_check)
        return box

    def _build_output_group(self) -> QGroupBox:
        box = QGroupBox("Output", self)
        form = QFormLayout(box)
        self.color_box = QComboBox(box)
        self.color_box.addItem("Colour", True)
        self.color_box.addItem("Greyscale", False)
        self.color_box.currentIndexChanged.connect(self._schedule)
        form.addRow("Colour:", self.color_box)
        self.quality_box = QComboBox(box)
        for label, dpi in QUALITY_DPI.items():
            self.quality_box.addItem(label, dpi)
        self.quality_box.currentIndexChanged.connect(self._schedule)
        form.addRow("Quality:", self.quality_box)
        self.annots_check = QCheckBox("Print annotations (notes, highlights, marks)", box)
        self.annots_check.toggled.connect(self._schedule)
        form.addRow(self.annots_check)
        return box

    def _build_navigation(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addStretch(1)
        self.first_button = self._nav_button("|<", "First sheet", lambda: self.preview.set_sheet(0))
        self.prev_button = self._nav_button(
            "<", "Previous sheet", lambda: self.preview.set_sheet(self.preview.sheet - 1)
        )
        self.sheet_spin = QSpinBox(self)
        self.sheet_spin.setRange(1, 1)
        self.sheet_spin.setToolTip("Sheet shown in the preview")
        self.sheet_spin.valueChanged.connect(lambda value: self.preview.set_sheet(value - 1))
        self.sheet_total = QLabel("of 1", self)
        self.next_button = self._nav_button(
            ">", "Next sheet", lambda: self.preview.set_sheet(self.preview.sheet + 1)
        )
        self.last_button = self._nav_button(
            ">|", "Last sheet", lambda: self.preview.set_sheet(1 << 30)
        )
        for widget in (
            self.first_button, self.prev_button, self.sheet_spin, self.sheet_total,
            self.next_button, self.last_button,
        ):
            row.addWidget(widget)
        row.addStretch(1)
        self.sheet_info = QLabel("", self)
        self.sheet_info.setObjectName("printSheetInfo")
        row.addWidget(self.sheet_info)
        return row

    def _nav_button(self, text: str, tip: str, slot) -> QToolButton:
        button = QToolButton(self)
        button.setText(text)
        button.setToolTip(tip)
        button.clicked.connect(slot)
        return button

    # -- settings <-> controls ----------------------------------------------

    def _load(self, settings: PrintSettings) -> None:
        index = self.printer_box.findData(settings.printer) if settings.printer else -1
        if index < 0:
            index = 0
        self.printer_box.setCurrentIndex(index)
        self._fill_paper_sizes()
        self.copies_spin.setValue(settings.copies)
        self.collate_check.setChecked(settings.collate)
        {"all": self.radio_all, "current": self.radio_current, "range": self.radio_range}[
            settings.pages
        ].setChecked(True)
        self.range_edit.setText(settings.range_text)
        _select_data(self.subset_box, settings.subset)
        self.reverse_check.setChecked(settings.reverse)
        _select_data(self.paper_box, settings.paper)
        _select_data(self.orientation_box, settings.orientation)
        _select_data(self.duplex_box, settings.duplex)
        self.margin_spin.setValue(settings.margin_mm)
        _select_data(self.scaling_box, settings.scaling)
        self.scale_spin.setValue(settings.custom_scale)
        _select_data(self.per_sheet_box, settings.per_sheet)
        _select_data(self.order_box, settings.order)
        self.rotate_check.setChecked(settings.auto_rotate)
        self.center_check.setChecked(settings.center)
        self.borders_check.setChecked(settings.borders)
        _select_data(self.color_box, settings.color)
        _select_data(self.quality_box, settings.dpi)
        self.annots_check.setChecked(settings.annotations)
        self._sync_enabled()

    def current_settings(self) -> PrintSettings:
        button = self.pages_group.checkedButton()
        settings = PrintSettings(
            pages=button.property("mode") if button is not None else "all",
            range_text=self.range_edit.text().strip(),
            subset=self.subset_box.currentData(),
            reverse=self.reverse_check.isChecked(),
            copies=self.copies_spin.value(),
            collate=self.collate_check.isChecked(),
            paper=self.paper_box.currentData() or "",
            orientation=self.orientation_box.currentData(),
            duplex=self.duplex_box.currentData() if self.duplex_box.isEnabled() else "none",
            scaling=self.scaling_box.currentData(),
            custom_scale=self.scale_spin.value(),
            auto_rotate=self.rotate_check.isChecked(),
            center=self.center_check.isChecked(),
            per_sheet=self.per_sheet_box.currentData(),
            order=self.order_box.currentData(),
            borders=self.borders_check.isChecked(),
            margin_mm=self.margin_spin.value(),
            color=bool(self.color_box.currentData()),
            dpi=self.quality_box.currentData(),
            annotations=self.annots_check.isChecked(),
            printer=self.printer_box.currentData() or "",
        )
        settings.normalise()
        return settings

    def _fill_paper_sizes(self) -> None:
        name = self.printer_box.currentData() or ""
        previous = self.paper_box.currentData()
        self.paper_box.blockSignals(True)
        self.paper_box.clear()
        default = printer_default_paper(name)
        self.paper_box.addItem(f"Printer default ({default.name()})", "")
        sizes: list[QPageSize] = []
        if name and name != PDF_PRINTER:
            info = QPrinterInfo.printerInfo(name)
            if not info.isNull():
                sizes = [size for size in info.supportedPageSizes() if size.isValid()]
        if not sizes:
            sizes = [QPageSize(size_id) for size_id in COMMON_PAPER]
        seen = set()
        for size in sizes:
            key = size.key()
            if key in seen or page_size_for_key(key) is None:
                continue
            seen.add(key)
            self.paper_box.addItem(size.name(), key)
        if previous is not None:
            _select_data(self.paper_box, previous)
        self.paper_box.blockSignals(False)

    def _sync_enabled(self) -> None:
        name = self.printer_box.currentData() or ""
        to_file = name == PDF_PRINTER
        self.file_label.setVisible(to_file)
        self.file_widget.setVisible(to_file)
        if to_file:
            self.printer_status.setText("Writes the printed sheets to a PDF file.")
            duplex_ok = False
        else:
            info = QPrinterInfo.printerInfo(name)
            if info.isNull():
                self.printer_status.setText("")
                duplex_ok = True
            else:
                state = {
                    QPrinter.PrinterState.Idle: "Ready",
                    QPrinter.PrinterState.Active: "Printing",
                    QPrinter.PrinterState.Aborted: "Stopped",
                    QPrinter.PrinterState.Error: "Error",
                }.get(info.state(), "")
                where = info.location() or info.description()
                self.printer_status.setText(" - ".join(part for part in (state, where) if part))
                modes = info.supportedDuplexModes()
                duplex_ok = any(
                    mode in modes
                    for mode in (
                        QPrinter.DuplexMode.DuplexLongSide,
                        QPrinter.DuplexMode.DuplexShortSide,
                        QPrinter.DuplexMode.DuplexAuto,
                    )
                )
        self.duplex_box.setEnabled(duplex_ok)
        if not duplex_ok:
            self.duplex_box.setToolTip("This printer cannot print on both sides")
        else:
            self.duplex_box.setToolTip("")
        self.collate_check.setEnabled(self.copies_spin.value() > 1)
        self.range_edit.setEnabled(True)
        self.scale_spin.setEnabled(self.scaling_box.currentData() == "custom")
        self.order_box.setEnabled((self.per_sheet_box.currentData() or 1) > 1)

    # -- reacting -----------------------------------------------------------

    def _schedule(self, *_args) -> None:
        if self._loading:
            return
        self._sync_enabled()
        self._refresh_timer.start()

    def _on_printer_changed(self, _index: int) -> None:
        if self._loading:
            return
        self._fill_paper_sizes()
        self._schedule()

    def _on_pages_mode(self, _button, checked: bool) -> None:
        if checked:
            self._schedule()

    def _on_scaling_changed(self, _index: int) -> None:
        self._schedule()

    def _on_per_sheet_changed(self, _index: int) -> None:
        self._schedule()

    def refresh(self) -> None:
        """Rebuild the job from the controls and redraw the preview."""
        self._refresh_timer.stop()
        settings = self.current_settings()
        self.settings = settings
        job = PrintJob(self.doc, settings, self.current_page)
        self.job = job
        configure_printer(self.printer, job, self.file_edit.text().strip())
        layout = self.printer.pageLayout()
        self.preview.set_job(job, layout)

        range_problem = settings.pages == "range" and bool(job.error)
        self.range_error.setText(job.error if range_problem else "")
        self.range_error.setVisible(range_problem)
        self.range_edit.setProperty("failed", range_problem)
        self.range_edit.style().unpolish(self.range_edit)
        self.range_edit.style().polish(self.range_edit)

        to_file = settings.printer == PDF_PRINTER
        file_ok = not to_file or bool(self.file_edit.text().strip())
        self.print_button.setEnabled(job.ok and file_ok)
        self.print_button.setText("Save" if to_file else "Print")
        if job.ok:
            sheets = job.sheet_count * settings.copies
            if settings.duplex != "none":
                paper = math.ceil(job.sheet_count / 2) * settings.copies
            else:
                paper = sheets
            pages = len(job.pages)
            text = f"{pages} page{'s' if pages != 1 else ''}"
            text += f" on {paper} sheet{'s' if paper != 1 else ''} of paper"
            if settings.copies > 1:
                text += f" ({settings.copies} copies)"
            self.summary.setText(text)
        else:
            self.summary.setText(job.error)
        count = max(1, job.sheet_count if job.ok else 1)
        self.sheet_spin.blockSignals(True)
        self.sheet_spin.setRange(1, count)
        self.sheet_spin.blockSignals(False)
        self.sheet_total.setText(f"of {count}")
        self._on_sheet_changed(self.preview.sheet)

    def _on_sheet_changed(self, sheet: int) -> None:
        job = self.job
        count = job.sheet_count if job is not None and job.ok else 0
        self.sheet_spin.blockSignals(True)
        self.sheet_spin.setValue(sheet + 1)
        self.sheet_spin.blockSignals(False)
        for button in (self.first_button, self.prev_button):
            button.setEnabled(sheet > 0)
        for button in (self.next_button, self.last_button):
            button.setEnabled(sheet < count - 1)
        if count:
            pages = [str(pno + 1) for pno in job.sheets[sheet]]
            label = "Page" if len(pages) == 1 else "Pages"
            self.sheet_info.setText(f"{label} {', '.join(pages)}")
        else:
            self.sheet_info.setText("")

    def _default_output_path(self) -> str:
        path = self.doc.path
        if path is None:
            return str(Path.home() / "printed.pdf")
        return str(path.with_name(f"{path.stem}-printed.pdf"))

    def _browse_output(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Save printed copy as", self.file_edit.text(), "PDF documents (*.pdf)"
        )
        if chosen:
            if not chosen.lower().endswith(".pdf"):
                chosen += ".pdf"
            self.file_edit.setText(chosen)

    def _system_page_setup(self) -> None:
        """The platform's own page setup, then its choices are read back."""
        self.refresh()
        dialog = QPageSetupDialog(self.printer, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        layout = self.printer.pageLayout()
        key = layout.pageSize().key()
        if self.paper_box.findData(key) < 0 and page_size_for_key(key) is not None:
            self.paper_box.addItem(layout.pageSize().name(), key)
        self._loading = True
        _select_data(self.paper_box, key)
        landscape = layout.orientation() == QPageLayout.Orientation.Landscape
        _select_data(self.orientation_box, "landscape" if landscape else "portrait")
        margins = layout.margins(QPageLayout.Unit.Millimeter)
        self.margin_spin.setValue(
            min(margins.left(), margins.top(), margins.right(), margins.bottom())
        )
        self._loading = False
        self.refresh()

    # -- printing -----------------------------------------------------------

    def print_now(self) -> bool:
        """Send the job to the printer (or file). Accepts the dialog on success."""
        self.refresh()
        job = self.job
        if job is None or not job.ok:
            return False
        if job.settings.printer == PDF_PRINTER:
            target = self.file_edit.text().strip()
            if not target:
                return False
            if self.doc.path is not None and Path(target).resolve() == self.doc.path:
                QMessageBox.warning(
                    self, "Print", "Choose a different file: this one is the document "
                    "being printed."
                )
                return False
            configure_printer(self.printer, job, target)
        total = job.sheet_count * (1 if self.printer.supportsMultipleCopies()
                                   else job.settings.copies)
        progress = QProgressDialog("Printing...", "Cancel", 0, max(1, total), self)
        progress.setWindowTitle("Print")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(400)

        def step(done: int, count: int) -> bool:
            progress.setMaximum(max(1, count))
            progress.setValue(done)
            progress.setLabelText(f"Printing sheet {min(done + 1, count)} of {count}...")
            QApplication.processEvents()
            return not progress.wasCanceled()

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            finished = run_job(self.printer, job, step)
        finally:
            QApplication.restoreOverrideCursor()
            progress.close()
        if not finished:
            if not progress.wasCanceled():
                QMessageBox.critical(self, "Print", "The printer could not be started.")
            return False
        self.accept()
        return True


def _select_data(box: QComboBox, value) -> None:
    index = box.findData(value)
    if index >= 0:
        box.setCurrentIndex(index)


__all__ = [
    "PAGES_PER_SHEET",
    "PDF_PRINTER",
    "PrintDialog",
    "PrintJob",
    "PrintSettings",
    "SETTINGS_KEY",
    "SheetPreview",
    "configure_printer",
    "grid_for",
    "parse_page_ranges",
    "run_job",
    "select_pages",
]
