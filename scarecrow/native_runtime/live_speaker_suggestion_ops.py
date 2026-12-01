"""Validation and translation for mutation-time saved-name operations."""

from __future__ import annotations

from pathlib import Path

from scarecrow.live_speaker_labels import speaker_entries
from scarecrow.live_speaker_split import split_parent

SUGGESTION_BINDING_FIELDS = frozenset(
    {"session_id", "entry_id", "source", "cluster_key", "library_fingerprint"}
)


def _validate_suggestion_binding(
    coordinator, session_path: Path, payload, entries
) -> None:
    """Validate a clicked saved name against current detector state under lock."""
    session_id = payload["session_id"]
    if coordinator._capture_session_id() != session_id:
        raise ValueError("The recording changed; refresh saved voice names.")
    current_sources = dict(speaker_entries(entries))
    entry_id = payload["entry_id"]
    # A split part (``line_4~2``) is not a transcript entry; it has its line's source.
    # The detector check below still requires the part itself to be current.
    line_id = split_parent(entry_id) or entry_id
    if current_sources.get(line_id) != payload["source"]:
        raise ValueError("This turn's source changed; refresh saved voice names.")
    detector = getattr(coordinator, "live_speaker_detector", None)
    validate = getattr(detector, "validate_current_suggestion_binding", None)
    if not callable(validate):
        raise ValueError("Voice evidence is unavailable; refresh saved voice names.")
    validate(
        session_path,
        session_id=session_id,
        entry_id=payload["entry_id"],
        source=payload["source"],
        cluster_key=payload["cluster_key"],
        library_fingerprint=payload["library_fingerprint"],
    )


def _guarded_assignment(payload) -> tuple[dict[str, object], bool]:
    """Validate a saved-name action and translate it to the journal assign op."""
    binding_fields = SUGGESTION_BINDING_FIELDS | {"op"}
    op_type = payload.get("op")
    if op_type == "validate_suggestion_binding":
        if set(payload) != binding_fields:
            raise ValueError("validate_suggestion_binding takes exactly its binding")
        operation = {"op": "snapshot"}
        return operation, True
    allowed = binding_fields | {"speaker_id", "name", "create_new"}
    if op_type != "assign_saved_name" or set(payload) - allowed:
        raise ValueError("assign_saved_name has unsupported fields")
    if not binding_fields.issubset(payload):
        raise ValueError("assign_saved_name requires a complete suggestion binding")
    create_new = payload.get("create_new", False)
    if type(create_new) is not bool:
        raise ValueError("create_new must be a boolean")
    entry_id = payload["entry_id"]
    if create_new:
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip() or "speaker_id" in payload:
            raise ValueError("create-new assignment requires only a non-empty name")
        operation = {
            "op": "assign",
            "entry_id": entry_id,
            "scope": "turn",
            "create_new": True,
            "name": name,
        }
    else:
        speaker_id = payload.get("speaker_id")
        if not isinstance(speaker_id, str) or not speaker_id or "name" in payload:
            raise ValueError("saved-name assignment requires a speaker_id")
        operation = {
            "op": "assign",
            "entry_id": entry_id,
            "speaker_id": speaker_id,
            "scope": "turn",
        }
    return operation, False


def _validate_binding_payload(payload) -> None:
    """Reject malformed or unbounded mutation-time suggestion evidence."""
    for key in ("session_id", "entry_id", "source", "library_fingerprint"):
        value = payload.get(key)
        limit = 256 if key == "session_id" else (32 if key == "source" else 128)
        if not isinstance(value, str) or not value or len(value) > limit:
            raise ValueError(f"{key} must be a bounded non-empty string")
    cluster_key = payload.get("cluster_key")
    if cluster_key is not None and (
        not isinstance(cluster_key, str) or not cluster_key or len(cluster_key) > 128
    ):
        raise ValueError("cluster_key must be null or a bounded string")
