"""Closed correction metadata validation, separated from projection logic."""

from .recording_document import DocumentCorruptError
from .recording_document_split_metadata import HUMAN_SPEAKER_SPLITS_KEY

VOICE_KEY = "__recording_voices_v1__"
SUMMARY_KEY = "__selected_summary_v1__"
ROSTER_NAMES_KEY = "__recording_roster_names_v1__"
PARTICIPANTS_KEY = "__participants_v1__"
HUMAN_DRAFTS_KEY = "__human_drafts_v1__"
AUTOMATIC_PROVENANCE_KEY = "__automatic_provenance_v1__"

FEATURE_KEYS = frozenset({PARTICIPANTS_KEY, HUMAN_DRAFTS_KEY, AUTOMATIC_PROVENANCE_KEY})
V4_FEATURE_KEYS = frozenset({HUMAN_SPEAKER_SPLITS_KEY})
ALL_FEATURE_KEYS = FEATURE_KEYS | V4_FEATURE_KEYS


def scope_key(run_id, segment_id, source, cluster):
    from .recording_document_projection import scope_key as serialize

    return serialize(run_id, segment_id, source, cluster)


def validate_projection_metadata(key: str, correction: object) -> None:
    """Reject malformed or unknown extension semantics before projecting state."""
    if (
        not isinstance(correction, dict)
        or type(correction.get("metadata_version")) is not int
        or correction.get("metadata_version") != 1
        or not isinstance(correction.get("value"), dict)
    ):
        raise DocumentCorruptError("unsupported recording metadata")
    if key in ALL_FEATURE_KEYS:
        if set(correction) != {
            "text",
            "is_deleted",
            "line_index",
            "source_digest",
            "metadata_version",
            "value",
        }:
            raise DocumentCorruptError("unexpected recording metadata fields")
        if (
            correction["text"] != ""
            or correction["is_deleted"] is not False
            or type(correction["line_index"]) is not int
            or correction["line_index"] != -1
            or correction["source_digest"] != ""
        ):
            raise DocumentCorruptError("invalid recording metadata anchor")
    import json

    if key in ALL_FEATURE_KEYS and len(json.dumps(correction).encode()) > 128 * 1024:
        raise DocumentCorruptError("recording metadata exceeds bounded wire size")
    value = correction["value"]
    if key == PARTICIPANTS_KEY:
        from .participant_metadata import validate_metadata

        try:
            validate_metadata(value)
        except ValueError as exc:
            raise DocumentCorruptError(str(exc)) from exc
        return
    if key == HUMAN_DRAFTS_KEY:
        if (
            set(value) != {"version", "drafts"}
            or type(value.get("version")) is not int
            or value["version"] != 1
            or not isinstance(value["drafts"], dict)
        ):
            raise DocumentCorruptError("invalid human draft metadata")
        return
    if key == AUTOMATIC_PROVENANCE_KEY:
        if (
            set(value) != {"version", "entries"}
            or type(value.get("version")) is not int
            or value["version"] != 1
            or not isinstance(value["entries"], dict)
        ):
            raise DocumentCorruptError("invalid automatic provenance metadata")
        return
    if key == HUMAN_SPEAKER_SPLITS_KEY:
        from .recording_document_split_metadata import validate_split_metadata

        validate_split_metadata(value)
        return
    if key == ROSTER_NAMES_KEY:
        members, lines = value.get("members"), value.get("entries")
        if (
            not all(
                isinstance(value.get(k), str) for k in ("recording_id", "source_sha256")
            )
            or not isinstance(members, list)
            or not all(isinstance(name, str) and name for name in members)
            or not isinstance(lines, dict)
            or not all(
                isinstance(entry_id, str)
                and type(index) is int
                and 0 <= index < len(members)
                for entry_id, index in lines.items()
            )
        ):
            raise DocumentCorruptError("invalid roster name metadata")
        return
    if key == SUMMARY_KEY:
        if not all(
            isinstance(value.get(k), str) and value[k]
            for k in ("version_id", "input_digest", "manifest_digest")
        ) or not isinstance(value.get("artifacts"), dict):
            raise DocumentCorruptError("invalid summary selection metadata")
        if not isinstance(value.get("current_input_digest", ""), str):
            raise DocumentCorruptError("invalid summary selection metadata")
        return
    if set(value) != {"assignments", "entries"}:
        raise DocumentCorruptError("invalid voice metadata fields")
    for bucket in ("assignments", "entries"):
        if not isinstance(value[bucket], dict):
            raise DocumentCorruptError("invalid voice mapping")
        for identity, decision in value[bucket].items():
            if not isinstance(identity, str) or not isinstance(decision, dict):
                raise DocumentCorruptError("invalid voice identity")
            if (
                not all(
                    isinstance(decision.get(k), str) and decision[k]
                    for k in (
                        "recording_id",
                        "run_id",
                        "segment_id",
                        "source",
                        "cluster_label",
                        "name",
                    )
                )
                or type(decision.get("remember")) is not bool
                or decision.get("provenance") not in {"human", "live_detect"}
            ):
                raise DocumentCorruptError("invalid human voice decision")
            if decision.get("provenance") == "live_detect" and (
                decision.get("remember") is not False
                or decision.get("library_person_id") is not None
                or decision.get("action") != "publish_live_speakers"
            ):
                raise DocumentCorruptError(
                    "automatic voice is not verified human identity"
                )
            if bucket == "assignments" and identity != scope_key(
                decision["run_id"],
                decision["segment_id"],
                decision["source"],
                decision["cluster_label"],
            ):
                raise DocumentCorruptError("voice scope key mismatch")
            if bucket == "entries" and (
                decision.get("entry_id") != identity
                or decision.get("confirm_whole_entry") is not True
            ):
                raise DocumentCorruptError("whole-entry confirmation missing")


def feature_metadata(corrections: dict) -> dict:
    """Detach B wire metadata from legacy values and separately typed participants."""
    return {
        key: value
        for key, value in corrections.items()
        if key in ALL_FEATURE_KEYS and key != PARTICIPANTS_KEY
    }
