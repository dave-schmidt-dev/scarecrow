"""Locate the summary text a daily or weekly report should read for a recording."""

from __future__ import annotations

import logging
from pathlib import Path

from scarecrow.session_layout import SUMMARY_VERSIONS, LayoutInTransitionError

log = logging.getLogger(__name__)


def selected_summary_path(session_dir: Path) -> Path | None:
    """Return the selected summary file for *session_dir*, or ``None``.

    Newer recordings keep their summary in an immutable bundle under
    ``summary_versions/<version_id>/`` chosen by the recording document; older
    ones have only the root ``summary.md``. Loading the document verifies the
    selected bundle, so a bundle that fails verification returns ``None``
    rather than silently falling back to legacy text. Any other load failure
    (no document, unreadable sidecar) falls back to the root ``summary.md`` so
    one bad recording never aborts a report.

    Args:
        session_dir: The recording folder.

    Returns:
        The path to read, or ``None`` when the selected bundle failed
        verification or no legacy root ``summary.md`` original exists (an
        owned root copy is not a legacy original).
    """
    from scarecrow.recording_document import DocumentCorruptError
    from scarecrow.recording_document_store import RecordingDocumentStore
    from scarecrow.recording_root_summary import legacy_root_summary

    try:
        legacy = legacy_root_summary(session_dir)
    except LayoutInTransitionError:
        log.warning(
            "Report skipped the summary of %s: layout in transition",
            session_dir.name,
        )
        return None
    try:
        doc = RecordingDocumentStore(session_dir.parent).load_document(session_dir.name)
    except DocumentCorruptError:
        log.warning(
            "Report skipped the summary of %s: selected version failed verification",
            session_dir.name,
        )
        return None
    except Exception as exc:
        log.warning(
            "Report read the root summary of %s: document unavailable (%s)",
            session_dir.name,
            type(exc).__name__,
        )
        return legacy
    version_id = (doc.summary_selection or {}).get("version_id")
    if not version_id:
        return legacy
    return SUMMARY_VERSIONS.at(session_dir) / version_id / "summary.md"
