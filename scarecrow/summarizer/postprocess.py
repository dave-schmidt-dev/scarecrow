"""
Post-summary side effects: Obsidian sync, in-process HTML render call, PDF generation.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path

from scarecrow import config

from .footer import log

# ---------------------------------------------------------------------------
# Obsidian sync
# ---------------------------------------------------------------------------


def _sync_to_obsidian(
    summary_path: Path, session_name: str, vault: Path | None
) -> None:
    """Copy summary to Obsidian vault if configured."""
    if vault is None or not vault.is_dir():
        return
    dest = vault / f"{session_name}.md"
    try:
        shutil.copy2(summary_path, dest)
    except OSError:
        log.warning("Failed to sync summary to Obsidian", exc_info=True)
        return
    try:
        os.chmod(dest, 0o600)
    except OSError:
        log.warning(
            "Could not restrict permissions on synced summary %s", dest, exc_info=True
        )
    log.info("Summary synced to Obsidian: %s", dest)


def _render_html_report(
    session_dir: Path,
    summary_text: str,
    events: list[dict],
    *,
    stats: dict,
) -> None:
    """Render summary.html alongside summary.md. Failures are non-fatal."""
    try:
        from scarecrow.html_report import render_session_report

        render_session_report(
            session_dir,
            summary_md_text=summary_text,
            events=events,
            stats=stats,
        )
    except Exception:
        log.warning("Failed to render HTML report", exc_info=True)


def _generate_pdf(
    session_dir: Path,
    events: list[dict],
    summary_text: str,
    *,
    stats: dict | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> bool:
    """Generate summary.pdf in *session_dir* using a transient print-mode HTML.

    Writes ``summary.print.html`` temporarily, renders it with WeasyPrint, then
    deletes the intermediate file to keep the session directory clean.

    Returns True if the PDF was written, False otherwise (WeasyPrint missing,
    PDF disabled, or render error).  Never raises.
    """

    def _progress(msg: str) -> None:
        log.info(msg)
        if progress_callback:
            progress_callback(msg)

    try:
        if not config.PDF_REPORT_ENABLED:
            log.debug("PDF generation disabled (PDF_REPORT_ENABLED=False)")
            return False

        from scarecrow.html_report import render_session_report
        from scarecrow.pdf_report import render_pdf

        _progress("Generating PDF report…")

        # Write the transient print-mode HTML.
        print_html_path = session_dir / "summary.print.html"
        try:
            render_session_report(
                session_dir,
                summary_md_text=summary_text,
                events=events,
                stats=stats or {},
                output_name="summary.print.html",
                print_mode=True,
            )
        except Exception:
            log.warning("Failed to render print-mode HTML for PDF", exc_info=True)
            return False

        pdf_path = session_dir / "summary.pdf"
        ok = render_pdf(print_html_path, pdf_path)

        # Always delete the transient file, success or not.
        with contextlib.suppress(OSError):
            print_html_path.unlink(missing_ok=True)

        if ok:
            size_kb = pdf_path.stat().st_size // 1024
            _progress(f"PDF report written ({size_kb} KB) — {pdf_path.name}")

        return ok

    except Exception:
        log.exception("PDF generation failed")
        return False
