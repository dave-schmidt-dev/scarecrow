"""Contained selected-bundle presentation through the canonical document field."""

from .recording_document import DocumentCorruptError, compute_digest
from .recording_root_summary import legacy_root_summary


def resolve_selected_summary(session, doc):
    """Verify selected identity and bytes; never silently display legacy on drift."""
    selected = doc.summary_selection
    if not selected:
        from .recording_document import MAX_DOCUMENT_BYTES, _read_file_safe

        path = legacy_root_summary(session)
        if path is not None:
            try:
                doc.summary_text = _read_file_safe(
                    path, max_bytes=MAX_DOCUMENT_BYTES
                ).decode("utf-8")
            except (OSError, ValueError) as exc:
                raise DocumentCorruptError(
                    "legacy summary integrity unavailable"
                ) from exc
        return
    from .summarizer.requests import safe_id
    from .summarizer.versions import read_summary_version

    try:
        version = read_summary_version(session, safe_id(selected["version_id"]))
        if (
            compute_digest(version.manifest_json) != selected["manifest_digest"]
            or version.manifest["input_digest"] != selected["input_digest"]
            or version.manifest["artifacts"] != selected["artifacts"]
        ):
            raise ValueError("selected identity mismatch")
        doc.summary_text = version.summary
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DocumentCorruptError("selected summary integrity unavailable") from exc
