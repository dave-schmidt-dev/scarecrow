"""PDF report generation via a subprocess-isolated WeasyPrint worker.

Renders Scarecrow's print-mode HTML digest to PDF without launching a
browser. The actual WeasyPrint render runs in a subprocess
(``scarecrow._pdf_render_worker``, invoked with a hard timeout) so a
pathological/slow render can't block process exit, and a crashed or
timed-out render can't leave a stale/partial ``summary.pdf`` masquerading as
a successful one. All failures are non-fatal: a warning is logged, a
post-exit line is printed for the user (INV-6: failures are always surfaced,
never silently swallowed), and ``False`` is returned so the caller can
continue without a PDF.

Public API
----------
render_pdf(html_path, pdf_path) -> bool
    Render *html_path* to *pdf_path* via the subprocess-isolated WeasyPrint
    worker. Returns True on success, False on any error.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from scarecrow.config import config

log = logging.getLogger(__name__)

_FAILURE_MESSAGE = (
    "  ⚠ PDF report generation failed (details in debug.log) — summary is intact."
)


def _worker_env() -> dict[str, str]:
    """Build the child process env, carrying the macOS Homebrew GLib fallback
    WeasyPrint needs to load Pango — mirrors what
    ``runtime.configure_runtime_environment`` sets at app startup, so the
    worker sees it even when the current process hasn't gone through that
    startup hook (e.g. tests, ``scripts/resummarize.py``)."""
    env = os.environ.copy()
    if sys.platform == "darwin":
        env.setdefault("DYLD_FALLBACK_LIBRARY_PATH", "/opt/homebrew/lib")
    return env


def render_pdf(
    html_path: Path,
    pdf_path: Path,
) -> bool:
    """Render *html_path* to *pdf_path* via the subprocess-isolated PDF worker.

    Args:
        html_path: Source HTML file (must already exist).
        pdf_path: Destination PDF path (created or overwritten).

    Returns:
        True if the PDF was written successfully, False otherwise.
    """
    html_path = Path(html_path)
    pdf_path = Path(pdf_path)

    if not html_path.exists():
        log.warning("PDF render: source HTML not found: %s", html_path)
        return False

    try:
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "scarecrow._pdf_render_worker",
                str(html_path),
                str(pdf_path),
            ],
            timeout=config.PDF_RENDER_TIMEOUT_SECONDS,
            env=_worker_env(),
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired:
        pdf_path.unlink(missing_ok=True)
        log.warning(
            "PDF render timed out after %.0fs for %s; removed stale/partial output",
            config.PDF_RENDER_TIMEOUT_SECONDS,
            html_path,
        )
        print(_FAILURE_MESSAGE, flush=True)
        return False
    except OSError as exc:
        pdf_path.unlink(missing_ok=True)
        log.warning(
            "PDF render could not create output or launch worker for %s: %s",
            html_path,
            exc,
        )
        print(_FAILURE_MESSAGE, flush=True)
        return False

    if result.returncode != 0:
        pdf_path.unlink(missing_ok=True)
        log.warning(
            "PDF render worker failed (exit %d) for %s: %s",
            result.returncode,
            html_path,
            (result.stderr or "").strip() or "<no stderr>",
        )
        print(_FAILURE_MESSAGE, flush=True)
        return False

    if not pdf_path.exists() or pdf_path.stat().st_size == 0:
        log.warning(
            "PDF render worker exited 0 but output is missing or empty: %s",
            pdf_path,
        )
        print(_FAILURE_MESSAGE, flush=True)
        return False

    log.info("PDF report written to %s (%d bytes)", pdf_path, pdf_path.stat().st_size)
    return True
