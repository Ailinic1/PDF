"""Background page rasterisation with a size-capped cache.

Pages are rendered off the GUI thread so scrolling and zooming stay smooth; results
arrive via :attr:`PageRenderer.pageReady`. A generation counter lets us discard results
that were already in flight when the page changed (for example after an annotation
edit), so stale bitmaps never land in the cache.
"""

from __future__ import annotations

import logging
from collections import OrderedDict

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal
from PySide6.QtGui import QImage

from .document import PdfDocument

log = logging.getLogger(__name__)

#: Rough ceiling for decoded page bitmaps. Keeps the footprint small on a laptop.
DEFAULT_CACHE_BYTES = 160 * 1024 * 1024


def _zkey(zoom: float) -> float:
    return round(float(zoom), 4)


class _RenderTask(QRunnable):
    def __init__(self, sink: "PageRenderer", doc: PdfDocument, pno: int, zoom: float, gen: int):
        super().__init__()
        self._sink = sink
        self._doc = doc
        self._pno = pno
        self._zoom = zoom
        self._gen = gen

    def run(self) -> None:  # pragma: no cover - worker thread
        try:
            samples, width, height, stride = self._doc.render(self._pno, self._zoom)
            image = QImage(samples, width, height, stride, QImage.Format.Format_RGB888).copy()
        except Exception as exc:
            log.warning("render failed for page %s at %.3f: %s", self._pno, self._zoom, exc)
            self._sink.renderFailed.emit(self._pno, self._zoom, self._gen)
            return
        self._sink.pageRendered.emit(self._pno, self._zoom, self._gen, image)


class PageRenderer(QObject):
    """Caches rendered pages and serves them to the view."""

    #: Internal: a worker finished. ``(page, zoom, generation, image)``
    pageRendered = Signal(int, float, int, QImage)
    renderFailed = Signal(int, float, int)
    #: Public: a page is now available in the cache at this zoom.
    pageReady = Signal(int, float)

    def __init__(self, parent: QObject | None = None, cache_bytes: int = DEFAULT_CACHE_BYTES):
        super().__init__(parent)
        self._doc: PdfDocument | None = None
        self._cache: OrderedDict[tuple[int, float], QImage] = OrderedDict()
        self._bytes = 0
        self._cache_bytes = cache_bytes
        self._pending: set[tuple[int, float]] = set()
        self._generation = 0
        self._pool = QThreadPool(self)
        # One worker: MuPDF access is serialised by the document lock anyway, and a
        # single worker keeps peak memory predictable.
        self._pool.setMaxThreadCount(1)
        self.pageRendered.connect(self._on_rendered)
        self.renderFailed.connect(self._on_failed)

    # -- lifecycle ----------------------------------------------------------

    def set_document(self, doc: PdfDocument | None) -> None:
        self._doc = doc
        self.invalidate()

    def set_cache_bytes(self, limit: int) -> None:
        """Change the bitmap budget, trimming straight away if it shrank.

        Tabs use this to hand the page cache to whichever document is in front: a
        window with eight tabs open should not be holding eight full caches.
        """
        self._cache_bytes = max(int(limit), 1)
        while self._bytes > self._cache_bytes and self._cache:
            key, image = next(iter(self._cache.items()))
            self._cache.pop(key)
            self._bytes -= image.sizeInBytes()

    def invalidate(self, pno: int | None = None) -> None:
        """Drop cached bitmaps (for one page, or all) and ignore in-flight renders."""
        self._generation += 1
        self._pending.clear()
        if pno is None:
            self._cache.clear()
            self._bytes = 0
            return
        for key in [k for k in self._cache if k[0] == pno]:
            self._bytes -= self._cache[key].sizeInBytes()
            del self._cache[key]

    def shutdown(self) -> None:
        self._generation += 1
        self._pending.clear()
        self._pool.clear()
        self._pool.waitForDone(2000)
        self._cache.clear()
        self._bytes = 0

    # -- queries ------------------------------------------------------------

    def get(self, pno: int, zoom: float) -> QImage | None:
        key = (pno, _zkey(zoom))
        image = self._cache.get(key)
        if image is not None:
            self._cache.move_to_end(key)
        return image

    def get_any(self, pno: int) -> QImage | None:
        """Any cached bitmap for this page, used as a stand-in while zooming."""
        best: QImage | None = None
        for (cached_pno, _zoom), image in self._cache.items():
            if cached_pno == pno and (best is None or image.width() > best.width()):
                best = image
        return best

    def render_now(self, pno: int, zoom: float) -> None:
        """Rasterise a page on the calling thread and cache it straight away.

        Used where a frame of stale bitmap would be visible: opening an in-place editor
        hides the annotation it is standing in for, and the page has to come back
        without that annotation immediately, not one worker round-trip later.
        """
        if self._doc is None:
            return
        key = (pno, _zkey(zoom))
        if key in self._cache:
            return
        try:
            samples, width, height, stride = self._doc.render(pno, key[1])
            image = QImage(samples, width, height, stride, QImage.Format.Format_RGB888).copy()
        except Exception as exc:
            log.warning("immediate render failed for page %s: %s", pno, exc)
            return
        self._pending.discard(key)
        self._cache[key] = image
        self._bytes += image.sizeInBytes()
        self._cache.move_to_end(key)
        self._trim(protect=key)
        self.pageReady.emit(pno, key[1])

    def request(self, pno: int, zoom: float) -> None:
        if self._doc is None:
            return
        key = (pno, _zkey(zoom))
        if key in self._cache or key in self._pending:
            return
        self._pending.add(key)
        self._pool.start(_RenderTask(self, self._doc, pno, key[1], self._generation))

    # -- slots --------------------------------------------------------------

    def _on_rendered(self, pno: int, zoom: float, generation: int, image: QImage) -> None:
        key = (pno, _zkey(zoom))
        self._pending.discard(key)
        if generation != self._generation:
            return  # superseded by an edit or a new document
        self._cache[key] = image
        self._bytes += image.sizeInBytes()
        self._cache.move_to_end(key)
        self._trim(protect=key)
        self.pageReady.emit(pno, key[1])

    def _on_failed(self, pno: int, zoom: float, _generation: int) -> None:
        self._pending.discard((pno, _zkey(zoom)))

    def _trim(self, protect: tuple[int, float]) -> None:
        while self._bytes > self._cache_bytes and len(self._cache) > 1:
            key, image = next(iter(self._cache.items()))
            if key == protect:
                break
            self._cache.pop(key)
            self._bytes -= image.sizeInBytes()
