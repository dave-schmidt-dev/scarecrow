"""
Post-summary side effects: Obsidian sync, in-process HTML render call, PDF generation.
"""

from __future__ import annotations

import json
from pathlib import Path

from .footer import log

# ---------------------------------------------------------------------------
# Obsidian sync
# ---------------------------------------------------------------------------


def _sync_to_obsidian(
    summary_path: Path, session_name: str, vault: Path | None
) -> None:
    """Unbound legacy sync is closed; explicit selected-version sync is required."""
    from scarecrow.legacy_summary.postprocess import _sync_to_obsidian as legacy_sync

    return legacy_sync(summary_path, session_name, vault)


def _render_html_report(
    session_dir: Path, summary_text: str, events: list[dict], *, stats: dict
) -> None:
    """Legacy rendering cannot replace raw originals or completed bundles."""
    from scarecrow.legacy_summary.pipeline import legacy_outputs
    from scarecrow.legacy_summary.postprocess import (
        _render_html_report as legacy_render,
    )

    with legacy_outputs(session_dir, "summary.md"):
        return legacy_render(session_dir, summary_text, events, stats=stats)


def _generate_pdf(
    session_dir: Path,
    events: list[dict],
    summary_text: str,
    *,
    stats: dict | None = None,
    progress_callback=None,
) -> bool:
    """Legacy rendering cannot replace raw originals or completed bundles."""
    from scarecrow.legacy_summary.pipeline import legacy_outputs
    from scarecrow.legacy_summary.postprocess import _generate_pdf as legacy_pdf

    with legacy_outputs(session_dir, "summary.md"):
        return legacy_pdf(
            session_dir,
            events,
            summary_text,
            stats=stats,
            progress_callback=progress_callback,
        )


def sync_selected_version(store, recording_id, outcome, *, sink, enabled=False) -> bool:
    """Explicit sink receives only a currently selected verified version identity."""
    from .requests import digest
    from .versions import read_summary_version

    if (
        not enabled
        or outcome.version is None
        or outcome.selection != "selected"
        or outcome.code != "ok"
    ):
        return False
    snapshot = store.snapshot_for_job(
        recording_id, store.load_document(recording_id).revision
    ).to_dict()
    version = read_summary_version(
        store.validate_address(recording_id), outcome.version.version_id
    )
    if (
        snapshot.get("selected_summary_version_id") != version.version_id
        or snapshot["input_digest"] != version.manifest["input_digest"]
    ):
        return False
    sink(
        {
            "recording_id": recording_id,
            "version_id": version.version_id,
            "input_digest": version.manifest["input_digest"],
            "summary_digest": digest(version.summary_bytes),
            "manifest_digest": digest(version.manifest_json),
        },
        version.summary_bytes,
    )
    return True


DERIVATIVE_NAMES = ("summary.html", "summary.print.html", "summary.pdf")


def deferred_version_exports(
    summary_text: str, provenance: dict
) -> tuple[dict[str, bytes], dict]:
    """Publish only ``summary.md`` now and record every derivative as deferred.

    A human seal must return quickly, and rendering HTML and PDF is the slow part.
    The bundle stays immutable and verifiable (a deferred receipt claims no file);
    ``ensure_version_derivatives`` creates the HTML and PDF on first need.
    """
    from .requests import digest

    raw = summary_text.encode("utf-8")
    receipts: dict = {
        "summary.md": {"available": True, "sha256": digest(raw), **provenance}
    }
    for name in DERIVATIVE_NAMES:
        receipts[name] = {"available": False, "code": "deferred"}
    return {"summary.md": raw}, receipts


def render_version_exports(
    directory: Path,
    *,
    summary_text: str,
    events: list[dict],
    stats: dict,
    provenance: dict,
    html_renderer=None,
    pdf_adapter=None,
) -> tuple[dict[str, bytes], dict]:
    """Render explicit version inputs in fresh staging; no legacy or vault IO.

    Receipts bind provenance externally; this does not claim embedded PDF data.
    Failure leaves an unavailable receipt and excludes partial artifact bytes.
    """
    from scarecrow.html_report import render_session_report
    from scarecrow.pdf_report import render_pdf

    from .requests import canonical, digest
    from .versions import _read_regular

    if (
        directory.is_symlink()
        or not directory.is_dir()
        or not directory.name.startswith(".generation-")
        or any(directory.iterdir())
    ):
        raise ValueError("fresh_export_staging_required")
    from scarecrow import config

    html_renderer = html_renderer or render_session_report
    # An explicit adapter is the caller's choice; the default honours the
    # same PDF_REPORT_ENABLED switch as the legacy path (audit C13).
    pdf_disabled = pdf_adapter is None and not config.PDF_REPORT_ENABLED
    pdf_adapter = pdf_adapter or render_pdf
    artifacts = {"summary.md": summary_text.encode("utf-8")}
    receipts = {
        "summary.md": {
            "available": True,
            "sha256": digest(artifacts["summary.md"]),
            **provenance,
        }
    }

    def collect(name: str) -> None:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid_derivative")
        artifacts[name] = _read_regular(path)
        receipts[name] = {
            "available": True,
            "sha256": digest(artifacts[name]),
            **provenance,
        }

    def fail(name: str, code: str, exc: Exception) -> None:
        receipts[name] = {
            "available": False,
            "code": code,
            "exception_digest": digest(str(exc).encode()),
        }
        (directory / name).unlink(missing_ok=True)

    for name, print_mode in (("summary.html", False), ("summary.print.html", True)):
        try:
            html_renderer(
                directory,
                summary_md_text=summary_text,
                events=json.loads(canonical(events)),
                stats=json.loads(canonical(stats)),
                output_name=name,
                print_mode=print_mode,
                # Staging lives inside the recording; its random name must not
                # become the report title (renders must be reproducible).
                subject_fallback=directory.parent.name,
            )
            collect(name)
        except Exception as exc:
            fail(name, "render_failed", exc)
            log.warning(
                "Version derivative failed: render_failed %s %s",
                name,
                type(exc).__name__,
            )
    name = "summary.pdf"
    if pdf_disabled:
        receipts[name] = {"available": False, "code": "pdf_disabled"}
        log.debug("Version PDF skipped: PDF_REPORT_ENABLED=False")
        return artifacts, receipts
    try:
        if "summary.print.html" not in artifacts:
            raise ValueError("print_unavailable")
        if not pdf_adapter(directory / "summary.print.html", directory / name):
            raise ValueError("pdf_unavailable")
        collect(name)
    except Exception as exc:
        fail(name, "pdf_failed", exc)
        log.warning("Version derivative failed: pdf_failed %s", type(exc).__name__)
    return artifacts, receipts
