"""
Post-summary side effects: Obsidian sync, in-process HTML render call, PDF generation.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from pathlib import Path

from scarecrow import config
from scarecrow.annotations import project_annotations
from scarecrow.atomic_io import atomic_write_text
from scarecrow.summarizer.footer import _parse_footer_stats, log

from .pipeline import (
    _apply_speaker_labels,
    _read_events,
    export_directory,
    validate_legacy_output,
)

# ---------------------------------------------------------------------------
# Obsidian sync
# ---------------------------------------------------------------------------


def _sync_to_obsidian(
    summary_path: Path, session_name: str, vault: Path | None
) -> None:
    """Copy summary to Obsidian vault if configured."""
    if vault is None or not vault.is_dir():
        return
    from .pipeline import legacy_address

    legacy_address(summary_path.parent, summary_path.name)
    dest = vault / f"{session_name}.md"
    try:
        if dest.exists():
            import uuid

            dest = vault / f"{session_name}.legacy-{uuid.uuid4().hex}.md"
        with dest.open("xb") as handle:
            handle.write(summary_path.read_bytes())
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
    return dest


def _render_html_report(
    session_dir: Path,
    summary_text: str,
    events: list[dict],
    *,
    stats: dict,
) -> None:
    """Render summary.html alongside summary.md. Failures are non-fatal."""
    from .pipeline import export_directory

    session_dir = export_directory(session_dir)
    try:
        from scarecrow.html_report import render_session_report

        render_session_report(
            session_dir,
            summary_md_text=summary_text,
            events=events,
            stats=stats,
        )
        return session_dir / "summary.html"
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

    from .pipeline import export_directory

    session_dir = export_directory(session_dir)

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

        return pdf_path if ok else False

    except Exception:
        log.exception("PDF generation failed")
        return False


def render_html_and_pdf_from_disk(
    session_dir: Path,
    *,
    obsidian_dir: Path | None = None,
    output_name: str = "summary.md",
    progress_callback: Callable[[str], None] | None = None,
    summary_path: Path | None = None,
) -> bool:
    """Re-render summary.html and summary.pdf from the on-disk *output_name*.

    Reads *output_name* (default ``summary.md``) and transcript.jsonl from
    *session_dir*, re-renders summary.html, re-syncs Obsidian if configured,
    then generates summary.pdf (if PDF_REPORT_ENABLED and WeasyPrint is
    available).

    This is the shared re-render path used both by:
    - app.py post-task-review (when task review rewrote the Action Items)
    - scripts/resummarize.py (so reprocess also regenerates the PDF)

    Callers must pass the same ``output_name`` that was used to write the
    session's summary (e.g. ``summary_gemma4.md`` for a ``--model``-derived
    filename) — otherwise this reads/re-renders the wrong file.

    Returns True if the PDF was generated (or PDF disabled / skipped but no
    error occurred), False only if a fatal error prevented HTML re-render.
    """

    def _progress(msg: str) -> None:
        log.info(msg)
        if progress_callback:
            progress_callback(msg)

    try:
        input_path = summary_path or session_dir / output_name
        summary_path = validate_legacy_output(session_dir, output_name)
        transcript_path = session_dir / "transcript.jsonl"

        if not summary_path.exists():
            log.warning(
                "render_html_and_pdf_from_disk: no %s in %s", output_name, session_dir
            )
            return False

        summary_text = input_path.read_text(encoding="utf-8")
        summary_text += (
            "\n\n*Provenance: unknown legacy; source: original transcript.*\n"
        )
        atomic_write_text(summary_path, summary_text)

        events: list[dict] = []
        if transcript_path.exists():
            events = project_annotations(_read_events(transcript_path))
            # Re-apply diarization speaker labels (sidecar-driven, cheap) so
            # the re-rendered HTML keeps the same labels as the original.
            events = _apply_speaker_labels(events, session_dir, segment=1)

        # Recover render stats from the summary.md footer so the Data band
        # of the re-rendered HTML matches the original render.
        stats = _parse_footer_stats(summary_text)

        # Re-render summary.html from the updated summary.md.
        try:
            from scarecrow.html_report import render_session_report

            render_session_report(
                export_directory(session_dir),
                summary_md_text=summary_text,
                events=events,
                stats=stats,
            )
        except Exception:
            log.warning("Failed to re-render summary.html", exc_info=True)
            return False

        # Re-sync Obsidian from the updated summary.md.
        _sync_to_obsidian(summary_path, session_dir.name, obsidian_dir)

        # Generate PDF (non-fatal if WeasyPrint is missing or rendering fails).
        _generate_pdf(
            session_dir,
            events,
            summary_text,
            stats=stats,
            progress_callback=_progress,
        )
        return True

    except Exception:
        log.exception("render_html_and_pdf_from_disk failed")
        return False
