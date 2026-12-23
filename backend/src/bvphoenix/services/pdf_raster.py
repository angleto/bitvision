"""PDF page to image, the only place that calls PDFium.

PDFium is not thread-safe, and the library says so. The API runs renders in
the event loop's thread pool, so a folder with several PDFs asked for its
thumbnails in parallel. Measured on 2026-12-22 with 17 one-page PDFs: six
threads never came back from ``get_page``, each at full CPU and each holding
an open database transaction, and logins, which hash in the same pool, timed
out behind them.

One lock per process therefore covers every PDFium call, including the closes
(they free memory inside the library). Rejected: a process pool, which also
isolates a crash of the renderer, but costs an interpreter per worker for
pages that render in milliseconds. Not covered: a single malformed PDF that
makes PDFium loop on its own still holds the lock.
"""

from __future__ import annotations

import threading
from types import TracebackType

import pypdfium2 as pdfium
from PIL import Image

_PDFIUM_LOCK = threading.Lock()


class PdfRaster:
    """An open PDF whose pages can be rendered from any thread.

    The lock is taken per call and not for the life of the object, so a long
    OCR run does not keep the other renders waiting between two pages.
    """

    def __init__(self, data: bytes) -> None:
        with _PDFIUM_LOCK:
            self._pdf = pdfium.PdfDocument(data)
            self._page_count = len(self._pdf)

    def __enter__(self) -> PdfRaster:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        with _PDFIUM_LOCK:
            self._pdf.close()

    def __len__(self) -> int:
        return self._page_count

    def render(
        self, index: int, *, scale: float | None = None, max_side: int | None = None
    ) -> Image.Image:
        """Render one page, at ``scale`` (1.0 is 72 dpi) or so that its long
        edge lands near ``max_side`` pixels."""
        if (scale is None) == (max_side is None):
            raise ValueError("pass exactly one of scale and max_side")
        with _PDFIUM_LOCK:
            page = self._pdf[index]
            try:
                if scale is None:
                    scale = max(0.5, min(4.0, max_side / max(page.get_size())))
                bitmap = page.render(scale=scale)
                try:
                    # The PIL image may view the bitmap's own buffer: copy it
                    # before that buffer is released.
                    return bitmap.to_pil().copy()
                finally:
                    bitmap.close()
            finally:
                page.close()
