"""Offscreen UI tests for dark and light themes: visibility, contrast and widget states.

Renders the main window, find bar and print dialog in both themes under the offscreen
Qt platform and checks the painted pixels directly so stylesheet regressions cannot
hide behind property checks alone.
"""
from __future__ import annotations

import math
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf  # noqa: E402
from PySide6.QtCore import QEventLoop, QRect, QTimer  # noqa: E402
from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from emberleaf.db import StateStore  # noqa: E402
from emberleaf.mainwindow import MainWindow  # noqa: E402
from emberleaf.printing import PDF_PRINTER  # noqa: E402
from emberleaf.theme import PALETTES, build_qss  # noqa: E402

ERROR_BORDER = QColor("#d84315")


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def make_sample_pdf(path: Path) -> None:
    doc = pymupdf.open()
    for index in range(3):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 120), f"Emberleaf sample page {index + 1}", fontsize=18)
    doc.save(path)
    doc.close()


def relative_luminance(color: QColor) -> float:
    def channel(value: float) -> float:
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * channel(color.redF())
        + 0.7152 * channel(color.greenF())
        + 0.0722 * channel(color.blueF())
    )


def contrast_ratio(first: QColor, second: QColor) -> float:
    l1 = relative_luminance(first)
    l2 = relative_luminance(second)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def color_distance(first: QColor, second: QColor) -> float:
    return math.sqrt(
        (first.red() - second.red()) ** 2
        + (first.green() - second.green()) ** 2
        + (first.blue() - second.blue()) ** 2
    )


def grab(widget: QWidget) -> QImage:
    return widget.grab().toImage()


def _bounds(image: QImage, rect: QRect | None) -> tuple[int, int, int, int]:
    if rect is None:
        return 0, 0, image.width(), image.height()
    x0 = max(0, rect.left())
    y0 = max(0, rect.top())
    x1 = min(image.width(), rect.left() + rect.width())
    y1 = min(image.height(), rect.top() + rect.height())
    return x0, y0, x1, y1


def count_near(
    image: QImage,
    target: QColor,
    tolerance: float = 30.0,
    rect: QRect | None = None,
) -> int:
    x0, y0, x1, y1 = _bounds(image, rect)
    count = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            if color_distance(image.pixelColor(x, y), target) <= tolerance:
                count += 1
    return count


def count_border_near(
    image: QImage,
    target: QColor,
    band: int = 3,
    tolerance: float = 20.0,
) -> int:
    w, h = image.width(), image.height()
    count = 0
    for y in range(h):
        for x in range(w):
            if x < band or x >= w - band or y < band or y >= h - band:
                if color_distance(image.pixelColor(x, y), target) <= tolerance:
                    count += 1
    return count


def max_contrast(
    image: QImage,
    background: QColor,
    rect: QRect | None = None,
) -> float:
    x0, y0, x1, y1 = _bounds(image, rect)
    best = 1.0
    for y in range(y0, y1):
        for x in range(x0, x1):
            ratio = contrast_ratio(image.pixelColor(x, y), background)
            if ratio > best:
                best = ratio
    return best


def mean_pixel_diff(first: QImage, second: QImage) -> float:
    w = min(first.width(), second.width())
    h = min(first.height(), second.height())
    assert w > 0 and h > 0
    total = 0.0
    count = 0
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            total += color_distance(first.pixelColor(x, y), second.pixelColor(x, y))
            count += 1
    return total / max(1, count)


def check_theme(win: MainWindow, theme_name: str) -> None:
    colors = PALETTES[theme_name]
    window_bg = QColor(colors["window"])
    base_bg = QColor(colors["base"])
    surface_bg = QColor(colors["surface"])
    text_color = QColor(colors["text"])
    text_dim = QColor(colors["text_dim"])
    accent = QColor(colors["accent"])
    accent2 = QColor(colors["accent2"])

    qss = build_qss(theme_name)
    assert not re.findall(r"@[a-z0-9_]+", qss), f"unresolved tokens in {theme_name}"

    win.apply_theme(theme_name)
    win.status_right.setText("Printed 3 sheet(s) to sample.pdf")
    spin(120)

    # --- 1. MainWindow and status bar contrast ------------------------------
    win_img = grab(win)
    assert win_img.width() > 0 and win_img.height() > 0

    status_img = grab(win.status_right)
    status_contrast = max_contrast(status_img, surface_bg)
    assert status_contrast >= 4.5, (
        f"{theme_name}: status bar text contrast {status_contrast:.2f} < 4.5"
    )
    assert count_near(status_img, text_color, tolerance=45.0) > 10, (
        f"{theme_name}: status bar message should render in readable @text colour"
    )
    if theme_name == "light":
        yellow_pixels = count_near(status_img, accent2, tolerance=35.0)
        assert yellow_pixels == 0, (
            f"light: status bar message still uses low-contrast yellow ({yellow_pixels} px)"
        )

    # --- 2. FindBar visibility, contrast and failed-search border -----------
    win.open_find()
    win.find_bar.field.setText("Emberleaf")
    win.find_bar._pause.stop()
    win.find_bar.set_status("1 of 3", failed=False)
    spin(80)

    find_img = grab(win.find_bar)
    assert count_near(find_img, surface_bg, tolerance=25.0) > 100, (
        f"{theme_name}: find bar background did not render with @surface"
    )
    find_status_img = grab(win.find_bar.status)
    find_status_contrast = max_contrast(find_status_img, surface_bg)
    assert find_status_contrast >= 4.0, (
        f"{theme_name}: find bar status contrast {find_status_contrast:.2f} < 4.0"
    )

    valid_field_img = grab(win.find_bar.field)
    assert count_border_near(valid_field_img, ERROR_BORDER) == 0, (
        f"{theme_name}: normal find field should not have error border"
    )

    win.find_bar.set_status("No matches", failed=True)
    spin(60)
    failed_field_img = grab(win.find_bar.field)
    assert count_border_near(failed_field_img, ERROR_BORDER) > 20, (
        f"{theme_name}: failed find field should highlight its border"
    )
    win.find_bar.close_bar()
    spin(40)

    # --- 3. PrintDialog: indicators, disabled controls and invalid range ----
    dialog = win.print_document(exec_dialog=False)
    assert dialog is not None
    dialog.show()
    pdf_idx = dialog.printer_box.findData(PDF_PRINTER)
    if pdf_idx >= 0:
        dialog.printer_box.setCurrentIndex(pdf_idx)
    dialog.refresh()
    spin(120)

    dialog_img = grab(dialog)
    assert dialog_img.width() > 0 and dialog_img.height() > 0

    # 3a. Unchecked checkbox and radio button show clear indicator borders
    assert not dialog.reverse_check.isChecked()
    assert not dialog.radio_current.isChecked()
    for label, widget in (
        ("unchecked checkbox", dialog.reverse_check),
        ("unchecked radio", dialog.radio_current),
    ):
        img = grab(widget)
        indicator_rect = QRect(0, 0, min(24, img.width()), img.height())
        border_px = count_near(img, text_dim, tolerance=45.0, rect=indicator_rect)
        assert border_px >= 12, (
            f"{theme_name}: {label} indicator border not clearly visible ({border_px} px)"
        )
        ind_contrast = max_contrast(img, window_bg, rect=indicator_rect)
        assert ind_contrast >= 3.0, (
            f"{theme_name}: {label} indicator contrast {ind_contrast:.2f} < 3.0"
        )

    # Checked checkbox and radio button show accent fill/dot
    assert dialog.rotate_check.isChecked()
    assert dialog.radio_all.isChecked()
    for label, widget in (
        ("checked checkbox", dialog.rotate_check),
        ("checked radio", dialog.radio_all),
    ):
        img = grab(widget)
        indicator_rect = QRect(0, 0, min(24, img.width()), img.height())
        accent_px = count_near(img, accent, tolerance=45.0, rect=indicator_rect)
        assert accent_px >= 10, (
            f"{theme_name}: {label} should show accent indicator ({accent_px} px)"
        )

    # 3b. Disabled inputs appear visually muted compared to enabled state
    assert not dialog.scale_spin.isEnabled()
    scale_disabled = grab(dialog.scale_spin)
    dialog.scaling_box.setCurrentIndex(dialog.scaling_box.findData("custom"))
    dialog.refresh()
    spin(60)
    assert dialog.scale_spin.isEnabled()
    scale_enabled = grab(dialog.scale_spin)
    assert mean_pixel_diff(scale_disabled, scale_enabled) > 4.0, (
        f"{theme_name}: disabled spinbox looks too similar to enabled spinbox"
    )
    assert max_contrast(scale_disabled, surface_bg) < max_contrast(scale_enabled, base_bg), (
        f"{theme_name}: disabled spinbox should have lower contrast than enabled spinbox"
    )

    assert not dialog.order_box.isEnabled()
    order_disabled = grab(dialog.order_box)
    dialog.per_sheet_box.setCurrentIndex(dialog.per_sheet_box.findData(4))
    dialog.refresh()
    spin(60)
    assert dialog.order_box.isEnabled()
    order_enabled = grab(dialog.order_box)
    assert mean_pixel_diff(order_disabled, order_enabled) > 4.0, (
        f"{theme_name}: disabled combobox looks too similar to enabled combobox"
    )

    assert not dialog.collate_check.isEnabled() and dialog.collate_check.isChecked()
    collate_disabled = grab(dialog.collate_check)
    dialog.copies_spin.setValue(2)
    dialog.refresh()
    spin(60)
    assert dialog.collate_check.isEnabled()
    collate_enabled = grab(dialog.collate_check)
    collate_rect = QRect(0, 0, 24, collate_disabled.height())
    assert count_near(collate_disabled, accent, tolerance=45.0, rect=collate_rect) == 0, (
        f"{theme_name}: disabled checked checkbox should not glow in full accent"
    )
    assert count_near(collate_enabled, accent, tolerance=45.0, rect=collate_rect) >= 10, (
        f"{theme_name}: enabled checked checkbox should show accent"
    )

    # 3c. Disabled normal button appears visually muted
    cancel_enabled = grab(dialog.cancel_button)
    dialog.cancel_button.setEnabled(False)
    spin(40)
    cancel_disabled = grab(dialog.cancel_button)
    dialog.cancel_button.setEnabled(True)
    spin(40)
    assert mean_pixel_diff(cancel_disabled, cancel_enabled) > 4.0, (
        f"{theme_name}: disabled push button looks too similar to enabled push button"
    )

    # 3d. Invalid print page range highlights border and mutes disabled default button
    assert dialog.print_button.isEnabled()
    print_enabled = grab(dialog.print_button)
    assert count_near(print_enabled, accent, tolerance=50.0) > 40, (
        f"{theme_name}: enabled default print button should show accent fill"
    )
    range_valid = grab(dialog.range_edit)
    assert count_border_near(range_valid, ERROR_BORDER) == 0, (
        f"{theme_name}: valid print range should not have error border"
    )

    dialog.radio_range.setChecked(True)
    dialog.range_edit.setText("2-99")
    dialog.range_edit.setFocus()
    dialog.refresh()
    spin(80)

    assert dialog.range_edit.property("failed") is True
    assert not dialog.range_error.isHidden()
    assert not dialog.print_button.isEnabled()

    range_invalid = grab(dialog.range_edit)
    assert count_border_near(range_invalid, ERROR_BORDER) > 20, (
        f"{theme_name}: invalid print page range should highlight its border"
    )
    assert mean_pixel_diff(range_valid, range_invalid) > 5.0, (
        f"{theme_name}: invalid print range should visibly differ from valid range"
    )

    print_disabled = grab(dialog.print_button)
    assert count_near(print_disabled, accent, tolerance=45.0) == 0, (
        f"{theme_name}: disabled default print button should not remain bright orange"
    )
    assert mean_pixel_diff(print_disabled, print_enabled) > 20.0, (
        f"{theme_name}: disabled default print button should appear visually muted"
    )

    dialog.close()
    dialog.deleteLater()
    spin(40)


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="emberleaf-theme-ui-"))
    sample = workdir / "sample.pdf"
    make_sample_pdf(sample)

    app = QApplication(sys.argv[:1])
    store = StateStore(workdir / "state.db")
    win = MainWindow(store)
    win.resize(1100, 820)
    win.show()
    assert win.open_path(sample)
    spin(250)

    for theme_name in ("dark", "light"):
        check_theme(win, theme_name)

    for tab in win.tabs.tabs():
        tab.doc.dirty = False
    win.close()
    store.close()
    spin(50)
    print("theme_ui: all checks passed")
    app.quit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
