"""The sole pure effective recording projection (no disk or model access)."""

from __future__ import annotations

import json
import math

from .recording_document import (
    DocumentCorruptError,
    DocumentReadOnlyError,
    DocumentSourceConflictError,
    RecordingDocument,
    compute_entry_digest,
)

VOICE_KEY = "__recording_voices_v1__"
SUMMARY_KEY = "__selected_summary_v1__"
ROSTER_NAMES_KEY = "__recording_roster_names_v1__"
METADATA_KEYS = frozenset({VOICE_KEY, SUMMARY_KEY, ROSTER_NAMES_KEY})


def scope_key(
    run_id: str | None, segment_id: str | int, source: str, cluster: str
) -> str:
    """Serialize an exact scope; null run remains unknown, never inferred."""
    return json.dumps([run_id, str(segment_id), source, cluster], separators=(",", ":"))


def effective_mapping(base: dict, overrides: dict) -> dict:
    """Merge evidence with explicit human decisions winning exact scopes."""
    return {**base, **overrides}


def confident_membership(event: dict, intervals: list[dict]) -> str | None:
    """Resolve a whole explicit span only if one cluster covers it exclusively."""
    start, end = event.get("audio_start_s"), event.get("audio_end_s")
    if (
        type(start) not in (int, float)
        or type(end) not in (int, float)
        or not math.isfinite(start)
        or not math.isfinite(end)
        or end <= start
    ):
        return None
    hits = [s for s in intervals if s["start"] < end and s["end"] > start]
    labels = {s["speaker"] for s in hits}
    if len(labels) != 1:
        return None
    cursor = start
    for span in sorted(hits, key=lambda s: s["start"]):
        if span["start"] > cursor:
            return None
        cursor = max(cursor, span["end"])
    return next(iter(labels)) if cursor >= end else None


def project_recording_document(doc: RecordingDocument) -> dict:
    """Return detached effective fields and digests for one accepted revision."""
    if not doc.correction_state_available:
        raise DocumentReadOnlyError("correction state unavailable")
    if doc.has_conflict:
        raise DocumentSourceConflictError("recording projection source conflict")
    mapping = effective_mapping(doc.voice_base, doc.voice_assignments)
    roster = doc.roster_names.get("members", [])
    roster_lines = doc.roster_names.get("entries", {})
    fields = []
    for entry in doc.entries:
        value = entry.to_dict()
        display_name = legacy_display_name(entry, doc.voice_evidence, doc.voice_base)
        if display_name is not None:
            value["speaker"] = display_name
        if entry.entry_id in roster_lines:
            # An automatic roster guess beats diarization names and loses to
            # every human decision below.
            value["speaker"] = roster[roster_lines[entry.entry_id]]
        key = scope_key(
            entry.run_id, entry.segment_id, entry.source, entry.cluster_label or ""
        )
        decision = mapping.get(key)
        if decision and entry.membership_proven:
            value["speaker"] = decision["name"]
        explicit = doc.entry_voice_overrides.get(entry.entry_id)
        if explicit:
            value["speaker"] = explicit["name"]
        fields.append(value)
    transcript = [
        v for v in fields if v["entry_type"] == "transcript" and not v["is_deleted"]
    ]
    annotations = [
        v for v in fields if v["entry_type"] == "note" and not v["is_deleted"]
    ]
    visibility = {v["entry_id"]: not v["is_deleted"] for v in fields}
    digests = {
        "source_digest": doc.source_sha256,
        "voice_evidence_digest": compute_entry_digest(doc.voice_evidence),
        "checkpoint_digest": compute_entry_digest(doc.history_checkpoint),
        "effective_transcript_digest": compute_entry_digest({"entries": transcript}),
        "annotations_digest": compute_entry_digest({"entries": annotations}),
        "mapping_digest": compute_entry_digest(
            {
                "assignments": mapping,
                "entries": doc.entry_voice_overrides,
            }
        ),
        "visibility_digest": compute_entry_digest(visibility),
    }
    # Input identity is content-bound; selecting metadata does not invalidate it.
    input_digest = compute_entry_digest(
        {k: v for k, v in digests.items() if k != "checkpoint_digest"}
    )
    selected = doc.summary_selection
    result = {
        "schema_version": 1,
        "document_schema_version": 2,
        "recording_id": doc.session_id,
        "base_revision": doc.base_revision,
        "revision": doc.revision,
        "source_prefix": doc.source_sha256,
        "checkpoint": doc.history_checkpoint,
        "entries": fields,
        "effective_transcript": transcript,
        "annotations": annotations,
        "effective_mapping": mapping,
        "visibility": visibility,
        "entry_voice_overrides": doc.entry_voice_overrides,
        **digests,
        "input_digest": input_digest,
        "selected_summary_version_id": selected.get("version_id"),
        "selected_summary_input_digest": selected.get("input_digest"),
        "selected_summary_stale": bool(
            selected
            and selected.get("current_input_digest", selected.get("input_digest"))
            != input_digest
        ),
        "history_metadata": doc.history_metadata(),
    }
    result["projection_digest"] = compute_entry_digest(
        {
            "recording_id": doc.session_id,
            "revision": doc.revision,
            "input_digest": input_digest,
            "selected_summary": selected,
        }
    )
    # Round-trip eliminates all aliases to mutable document/history state.
    return json.loads(json.dumps(result, sort_keys=True))


def projection_delta(previous: dict | None, current: dict, limit: int = 64) -> dict:
    """Bounded changed-entry delta between two projections of one recording."""
    before = {v["entry_id"]: v for v in (previous or {}).get("entries", [])}
    after = {v["entry_id"]: v for v in current["entries"]}
    changed = [v for k, v in after.items() if before.get(k) != v]
    return {
        "recording_id": current["recording_id"],
        "base_projection_digest": (previous or {}).get("projection_digest"),
        "projection_digest": current["projection_digest"],
        "revision": current["revision"],
        "changed": changed[:limit],
        "removed": sorted(before.keys() - after.keys())[:limit],
        "truncated": len(changed) > limit or len(before.keys() - after.keys()) > limit,
    }


def apply_projection(doc: RecordingDocument) -> None:
    """Publish the same effective labels into the legacy document entry API."""
    from .recording_document import RecordingEntry

    projected = project_recording_document(doc)
    doc.entries = [RecordingEntry.from_dict(v) for v in projected["entries"]]


def reference_quarantined(sample: dict, corrected_origins: list[dict]) -> bool:
    """Exclude proven or ambiguous corrected origins without guessing ownership."""
    meta = sample.get("meta", sample)
    for origin in corrected_origins:
        recording = meta.get("recording_id", meta.get("session"))
        if recording != origin.get("recording_id"):
            continue
        # Missing provenance is ambiguous, never evidence for another owner.
        if all(
            meta.get(k) is None or meta[k] == origin.get(k)
            for k in ("run_id", "segment_id", "source", "cluster_label")
        ):
            return True
    return bool(sample.get("quarantined", False))


def project_events(events: list[dict], projection: dict) -> list[dict]:
    """Apply anchored effective fields to consumer events, preserving raw source."""
    by_digest = {
        v["source_digest"]: v for v in projection["entries"] if v["source_digest"]
    }
    by_annotation = {
        v["annotation_id"]: v
        for v in projection["entries"]
        if v.get("annotation_id") and v["entry_type"] == "note"
    }
    # Resolve append-only annotation history before effective archive corrections.
    from .annotations import project_annotations

    anchored = []
    for event in events:
        if event.get("_sidecar_entry_id"):
            continue  # Regenerate visible additions from the canonical projection.
        value = dict(event)
        raw = {k: v for k, v in value.items() if not k.startswith("_")}
        value["_source_entry_digest"] = value.get(
            "_source_entry_digest", compute_entry_digest(raw)
        )
        anchored.append(value)
    result = []
    for event in project_annotations(anchored):
        raw = {k: v for k, v in event.items() if not k.startswith("_")}
        digest = event.get("_source_entry_digest", compute_entry_digest(raw))
        value = by_digest.get(digest)
        if value is None and event.get("type") == "note":
            value = by_annotation.get(event.get("annotation_id"))
        output = dict(event)
        output["_source_entry_digest"] = digest
        if value:
            if value["is_deleted"]:
                continue
            output["text"] = value["text"]
            if value.get("speaker") is not None:
                output["speaker"] = value["speaker"]
            key = scope_key(
                value.get("run_id"),
                value.get("segment_id", "unknown"),
                value["source"],
                value.get("cluster_label") or "",
            )
            decision = projection["effective_mapping"].get(key, {})
            output["_human_voice_override"] = (
                decision.get("provenance") == "human"
                and value.get("membership_proven") is True
            ) or value["entry_id"] in projection.get("entry_voice_overrides", {})
        output["_recording_projection_digest"] = projection["projection_digest"]
        result.append(output)
    for value in projection["entries"]:
        if (
            value.get("is_sidecar_addition")
            and value["entry_type"] == "note"
            and not value["is_deleted"]
        ):
            result.append(
                {
                    "type": "note",
                    "text": value["text"],
                    "tag": value.get("tag") or "NOTE",
                    "source": value["source"],
                    "elapsed": value["elapsed"],
                    "timestamp": value["timestamp"],
                    "annotation_id": value.get("annotation_id") or value["entry_id"],
                    "_recording_projection_digest": projection["projection_digest"],
                    "_sidecar_entry_id": value["entry_id"],
                }
            )
    return result


def validate_projection_metadata(key: str, correction: object) -> None:
    """Reject malformed or unknown extension semantics before projecting state."""
    if (
        not isinstance(correction, dict)
        or type(correction.get("metadata_version")) is not int
        or correction.get("metadata_version") != 1
        or not isinstance(correction.get("value"), dict)
    ):
        raise DocumentCorruptError("unsupported recording metadata")
    value = correction["value"]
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
                or decision.get("provenance") != "human"
            ):
                raise DocumentCorruptError("invalid human voice decision")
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


def scoped_names(
    mapping: dict, segment: int, source: str | None = None, run_id: str | None = None
) -> dict[str, str]:
    """Select display evidence without upgrading legacy provenance to membership."""
    result = {}
    for key, value in mapping.items():
        run, seg, channel, cluster = json.loads(key)
        if seg == str(segment) and run is None and channel == "unknown":
            result[cluster] = value["name"]
    if source is not None and run_id is not None:
        for key, value in mapping.items():
            run, seg, channel, cluster = json.loads(key)
            if (run, seg, channel) == (run_id, str(segment), source):
                result[cluster] = value["name"]
    return result


def legacy_display_name(entry, evidence: dict, base_mapping: dict) -> str | None:
    """Preserve v1 display fallback while keeping elapsed-only membership unknown."""
    if entry.entry_type != "transcript":
        return None
    segment = evidence.get("display_segments", {}).get(entry.source_digest, 1)
    diar = evidence.get("sidecars", {}).get(str(segment))
    if not diar:
        return None
    channel = diar.get("channel", "sys")
    if entry.source != channel:
        return diar.get("mic_speaker") if entry.source == "mic" else None
    spans = diar.get("segments", [])
    try:
        position = entry.elapsed - diar.get("segment_elapsed_offset", 0)
        raw = next(
            (s["speaker"] for s in spans if s["start"] <= position <= s["end"]), None
        )
        if raw is None:
            nearby = [
                (abs(position - (s["start"] + s["end"]) / 2), s["speaker"])
                for s in spans
            ]
            if nearby:
                distance, nearest = min(nearby)
                raw = nearest if distance < 5 else None
        if raw is None:
            return None
        mapped = scoped_names(base_mapping, segment).get(raw)
        if mapped:
            return mapped
        labels = sorted({s["speaker"] for s in spans})
        index = labels.index(raw)
        names = diar.get("speaker_names", [])
        if (
            segment == 1
            and not evidence.get("segment_map_present")
            and len(names) == len(labels)
        ):
            return names[index]
        letter = chr(ord("A") + index) if index < 26 else str(index)
        return f"Speaker {letter}"
    except (KeyError, TypeError, ValueError):
        return None
