"""The sole pure effective recording projection (no disk or model access)."""

from __future__ import annotations

import json
import math

from .recording_document import (
    DocumentReadOnlyError,
    DocumentSourceConflictError,
    RecordingDocument,
    compute_entry_digest,
)
from .recording_document_metadata import ALL_FEATURE_KEYS
from .recording_document_metadata import (
    validate_projection_metadata as validate_projection_metadata,
)

VOICE_KEY = "__recording_voices_v1__"
SUMMARY_KEY = "__selected_summary_v1__"
ROSTER_NAMES_KEY = "__recording_roster_names_v1__"

METADATA_KEYS = frozenset({VOICE_KEY, SUMMARY_KEY, ROSTER_NAMES_KEY}) | ALL_FEATURE_KEYS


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
        if explicit and (
            explicit.get("provenance") == "human"
            or not (
                decision
                and decision.get("provenance") == "human"
                and entry.membership_proven
            )
        ):
            value["speaker"] = explicit["name"]
        fields.append(value)
    transcript = [
        v for v in fields if v["entry_type"] == "transcript" and not v["is_deleted"]
    ]
    from .recording_speaker_splits import project_speaker_parts, split_value

    effective_transcript = project_speaker_parts(doc, transcript)
    annotations = [
        v for v in fields if v["entry_type"] == "note" and not v["is_deleted"]
    ]
    visibility = {v["entry_id"]: not v["is_deleted"] for v in fields}
    digests = {
        "source_digest": doc.source_sha256,
        "voice_evidence_digest": compute_entry_digest(doc.voice_evidence),
        "checkpoint_digest": compute_entry_digest(doc.history_checkpoint),
        "effective_transcript_digest": compute_entry_digest(
            {"entries": effective_transcript}
        ),
        "annotations_digest": compute_entry_digest({"entries": annotations}),
        "mapping_digest": compute_entry_digest(
            {
                "assignments": mapping,
                "entries": doc.entry_voice_overrides,
            }
        ),
        "visibility_digest": compute_entry_digest(visibility),
    }
    participants = doc.participant_metadata.get("participants", [])
    if any(
        row.get("organization") or row.get("organizationRole") != "absent"
        for row in participants
    ):
        digests["participant_metadata_digest"] = compute_entry_digest(
            {"participants": participants}
        )
    # Input identity is content-bound; selecting metadata does not invalidate it.
    input_digest = compute_entry_digest(
        {k: v for k, v in digests.items() if k != "checkpoint_digest"}
    )
    selected = doc.summary_selection
    result = {
        "schema_version": 1,
        "document_schema_version": doc.document_version,
        **(
            {"participant_metadata": doc.participant_metadata}
            if doc.document_version >= 3
            else {}
        ),
        "recording_id": doc.session_id,
        "base_revision": doc.base_revision,
        "revision": doc.revision,
        "source_prefix": doc.source_sha256,
        "checkpoint": doc.history_checkpoint,
        "entries": fields,
        "effective_transcript": effective_transcript,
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
        "mixed_exclusions": split_value(doc).get("mixed_exclusions", []),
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
    by_digest: dict[str, list[dict]] = {}
    for entry in projection["entries"]:
        if entry["source_digest"]:
            by_digest.setdefault(entry["source_digest"], []).append(entry)
    by_line_index = {v["line_index"]: v for v in projection["entries"]}
    by_annotation = {
        v["annotation_id"]: v
        for v in projection["entries"]
        if v.get("annotation_id") and v["entry_type"] == "note"
    }
    parts_by_parent: dict[str, list[dict]] = {}
    for part in projection.get("effective_transcript", []):
        parent_id = part.get("parent_entry_id")
        if isinstance(parent_id, str):
            parts_by_parent.setdefault(parent_id, []).append(part)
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
        line_index = event.get("_raw_line_index")
        value = by_line_index.get(line_index) if type(line_index) is int else None
        if value is not None and value.get("source_digest") != digest:
            value = None
        if value is None:
            candidates = by_digest.get(digest, [])
            value = candidates[0] if len(candidates) == 1 else None
        if value is None and event.get("type") == "note":
            value = by_annotation.get(event.get("annotation_id"))
        output = dict(event)
        output["_source_entry_digest"] = digest
        if value:
            if value["is_deleted"]:
                continue
            parts = parts_by_parent.get(value["entry_id"], [])
            if parts:
                for part in parts:
                    child = dict(output)
                    child.update(
                        entry_id=part["entry_id"],
                        parent_entry_id=value["entry_id"],
                        text=part["text"],
                        _source_entry_digest=value["source_digest"],
                        _sidecar_entry_id=value["entry_id"],
                        elapsed=part.get("elapsed", output.get("elapsed")),
                        _recording_projection_digest=projection["projection_digest"],
                        _human_voice_override=(
                            "parent_source_digest" in part
                            or part.get("speaker_auto") is False
                        ),
                    )
                    # Live splits can retain an unnamed child. Its resolved
                    # identity replaces the parent's, including an absent name.
                    child.pop("speaker", None)
                    if part.get("speaker") is not None:
                        child["speaker"] = part["speaker"]
                    # Saved human splits carry exact character ranges. Live
                    # word splits carry parent identity but can normalize spaces,
                    # so never invent a character range for their summary text.
                    child.pop("_source_range", None)
                    if "parent_source_digest" in part:
                        child["_source_range"] = {
                            "start": part["source_start"],
                            "end": part["source_end"],
                        }

                    child.pop("words", None)
                    child.pop("audio_start_s", None)
                    child.pop("audio_end_s", None)
                    child.pop("speaker_auto", None)
                    if not child["_human_voice_override"]:
                        child["speaker_auto"] = True
                    result.append(child)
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
            ) or projection.get("entry_voice_overrides", {}).get(
                value["entry_id"], {}
            ).get("provenance") == "human"
            if not output["_human_voice_override"] and (
                projection.get("entry_voice_overrides", {})
                .get(value["entry_id"], {})
                .get("provenance")
                == "live_detect"
                or decision.get("provenance") == "live_detect"
            ):
                output["speaker_auto"] = True
            else:
                output.pop("speaker_auto", None)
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
    if entry.is_audio_import:
        if not entry.membership_proven or not entry.cluster_label:
            return None
        try:
            segment = int(entry.segment_id)
        except (TypeError, ValueError):
            return None
        key = scope_key(entry.run_id, segment, entry.source, entry.cluster_label)
        exact = base_mapping.get(key)
        if isinstance(exact, dict) and isinstance(exact.get("name"), str):
            return exact["name"]
        legacy_key = scope_key(None, segment, "unknown", entry.cluster_label)
        legacy = base_mapping.get(legacy_key)
        if (
            isinstance(legacy, dict)
            and legacy.get("provenance") == "legacy_unknown"
            and isinstance(legacy.get("name"), str)
        ):
            return legacy["name"]
        labels = evidence.get("imported_labels", [])
        if entry.cluster_label in labels:
            index = labels.index(entry.cluster_label)
            letter = chr(ord("A") + index) if index < 26 else str(index)
            return f"Speaker {letter}"
        return entry.cluster_label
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
