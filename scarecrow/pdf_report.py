"""PDF report generation via WeasyPrint.

Renders Scarecrow's print-mode HTML digest to PDF without launching a browser.
All failures are non-fatal: a warning is logged and ``False`` is returned so
the caller can continue without a PDF.

Public API
----------
render_pdf(html_path, pdf_path) -> bool
    Render *html_path* to *pdf_path* using WeasyPrint. Returns True on success,
    False on any error.
"""

from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)


def render_pdf(
    html_path: Path,
    pdf_path: Path,
) -> bool:
    """Render *html_path* to *pdf_path* using WeasyPrint.

    Args:
        html_path: Source HTML file (must already exist).
        pdf_path: Destination PDF path (created or overwritten).

    Returns:
        True if the PDF was written successfully, False otherwise.
    """
    if not html_path.exists():
        log.warning("PDF render: source HTML not found: %s", html_path)
        return False

    try:
        from weasyprint import HTML
    except Exception:
        log.warning("WeasyPrint is unavailable; skipping PDF generation", exc_info=True)
        return False

    try:
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        HTML(filename=str(html_path), base_url=str(html_path.parent)).write_pdf(
            target=str(pdf_path)
        )
    except Exception:
        log.warning("WeasyPrint PDF render failed for %s", html_path, exc_info=True)
        return False

    if not pdf_path.exists() or pdf_path.stat().st_size == 0:
        log.warning(
            "WeasyPrint PDF render completed but output is missing or empty: %s",
            pdf_path,
        )
        return False

    log.info("PDF report written to %s (%d bytes)", pdf_path, pdf_path.stat().st_size)
    return True
