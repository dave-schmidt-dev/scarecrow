"""PDF report generation via headless Chrome.

Renders a print-mode HTML file to PDF using Chrome's ``--print-to-pdf`` flag.
All failures are non-fatal: a warning is logged and ``False`` is returned so
the caller can continue without a PDF.

Public API
----------
find_chrome() -> str | None
    Return the path to a usable Chrome/Chromium binary, or None if not found.

render_pdf(html_path, pdf_path, *, chrome_path=None, timeout=60.0) -> bool
    Render *html_path* to *pdf_path* using headless Chrome.  Returns True on
    success, False on any error (missing binary, timeout, non-zero exit).
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Known Chrome/Chromium locations in descending preference order.
# ---------------------------------------------------------------------------

_KNOWN_PATHS: list[str] = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
]


def find_chrome(config_override: str | None = None) -> str | None:
    """Return the path to a Chrome/Chromium binary, or None if not found.

    Args:
        config_override: Explicit binary path from ``PDF_CHROME_PATH`` config.
            When provided and the binary exists, it is returned immediately
            without consulting the known-path list.

    Returns:
        An absolute path string, or None if nothing usable is found.
    """
    if config_override:
        if Path(config_override).is_file():
            return config_override
        log.warning(
            "PDF_CHROME_PATH set to %r but file not found; auto-discovering",
            config_override,
        )

    for candidate in _KNOWN_PATHS:
        if Path(candidate).is_file():
            return candidate

    return None


def render_pdf(
    html_path: Path,
    pdf_path: Path,
    *,
    chrome_path: str | None = None,
    timeout: float = 60.0,
) -> bool:
    """Render *html_path* to *pdf_path* using headless Chrome.

    Uses ``--headless=new`` (Chrome 112+) with ``--print-to-pdf`` and
    ``--no-pdf-header-footer`` to produce a clean paginated PDF.
    Dark background colors are preserved because the print-mode HTML sets
    ``-webkit-print-color-adjust: exact``.

    Args:
        html_path: Source HTML file (must already exist).
        pdf_path: Destination PDF path (created or overwritten).
        chrome_path: Explicit Chrome binary path.  None triggers auto-discover
            via ``find_chrome()``; if still not found, returns False.
        timeout: Subprocess timeout in seconds.  Returns False on timeout.

    Returns:
        True if the PDF was written successfully, False otherwise.
    """
    from scarecrow import config as _cfg

    binary = chrome_path or find_chrome(_cfg.PDF_CHROME_PATH)
    if binary is None:
        log.warning(
            "No Chrome/Chromium binary found; skipping PDF generation. "
            "Set PDF_CHROME_PATH in scarecrow/config.py to specify a path."
        )
        return False

    if not html_path.exists():
        log.warning("PDF render: source HTML not found: %s", html_path)
        return False

    cmd = [
        binary,
        "--headless=new",
        "--disable-gpu",
        f"--print-to-pdf={pdf_path}",
        "--no-pdf-header-footer",
        "--run-all-compositor-stages-before-draw",
        # Suppress Chrome's own crash-reporter, logging noise
        "--disable-crash-reporter",
        "--disable-logging",
        str(html_path),
    ]

    log.debug("Running Chrome PDF render: %s", " ".join(cmd))
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        log.warning(
            "Chrome PDF render timed out after %.0fs for %s", timeout, html_path
        )
        return False
    except OSError as exc:
        log.warning("Chrome PDF render failed to start: %s", exc)
        return False

    if result.returncode != 0:
        stderr_snippet = (result.stderr or b"").decode(errors="replace")[:300]
        log.warning(
            "Chrome PDF render exited with code %d for %s: %s",
            result.returncode,
            html_path,
            stderr_snippet,
        )
        return False

    if not pdf_path.exists() or pdf_path.stat().st_size == 0:
        log.warning(
            "Chrome PDF render completed but output is missing or empty: %s", pdf_path
        )
        return False

    log.info("PDF report written to %s (%d bytes)", pdf_path, pdf_path.stat().st_size)
    return True
