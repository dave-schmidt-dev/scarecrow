"""Pure intent binding shared by edits and durable receipt reconciliation."""

from .recording_document import (
    DocumentValidationError,
    RecordingEntryEdit,
    compute_entry_digest,
)


def edit_request_intent(edits, revision, source, acknowledge=False):
    """Bind exact normalized edits, original guards, action and acknowledgement."""
    if type(revision) is not int or revision < 0:
        raise DocumentValidationError("expected revision is required")
    if (
        not isinstance(source, str)
        or len(source) != 64
        or any(c not in "0123456789abcdef" for c in source)
    ):
        raise DocumentValidationError("expected source SHA256 is required")
    if type(acknowledge) is not bool:
        raise DocumentValidationError("nonundoable acknowledgement must be boolean")
    if not isinstance(edits, list) or not 1 <= len(edits) <= 256:
        raise DocumentValidationError("edits must be a nonempty bounded list")
    normalized = []
    for raw in edits:
        edit = (
            raw
            if isinstance(raw, RecordingEntryEdit)
            else RecordingEntryEdit.from_dict(raw)
        )
        value = RecordingEntryEdit.from_dict(edit.to_dict()).to_dict()
        # Elapsed is the only floating field; use portable round-trip decimal text.
        if "elapsed" in value:
            value["elapsed"] = format(value["elapsed"], ".17g")
        normalized.append(value)
    return compute_entry_digest(
        {
            "action": "edit",
            "edits": normalized,
            "expected_revision": revision,
            "source_sha256": source,
            "acknowledge_nonundoable": acknowledge,
        }
    )
