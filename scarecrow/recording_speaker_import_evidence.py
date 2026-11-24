"""Verify imported speaker projections before summary input rebinding."""

from __future__ import annotations

import math
import re
from pathlib import Path


def verified_import_speaker_projection(
    current: dict, doc, session_dir: Path | None = None
) -> bool:
    """Allow only import-bound Mac evidence to add automatic speaker labels."""
    if doc.origin == "audio-file-import":
        return _verified_audio_import_projection(current, doc)
    if session_dir is None:
        return False
    return _verified_phone_import_projection(current, doc, session_dir)


def _verified_audio_import_projection(current: dict, doc) -> bool:
    """Check that imported membership fields came from the verified source."""
    evidence = doc.voice_evidence
    run_id, labels = evidence.get("imported_run_id"), evidence.get("imported_labels")
    if (
        not isinstance(run_id, str)
        or not run_id
        or not isinstance(labels, list)
        or any(not isinstance(label, str) or not label for label in labels)
    ):
        return False
    from .recording_document import compute_entry_digest

    if current.get("voice_evidence_digest") != compute_entry_digest(evidence):
        return False
    entries = {entry.entry_id: entry for entry in doc.entries}
    rows = current.get("entries")
    if not isinstance(rows, list) or len(rows) != len(entries):
        return False
    for row in rows:
        entry = entries.get(row.get("entry_id"))
        if entry is None or row.get("source_digest") != entry.source_digest:
            return False
        if entry.entry_type != "transcript":
            continue
        if (
            not entry.is_audio_import
            or row.get("is_audio_import") is not True
            or row.get("run_id") != entry.run_id
            or row.get("segment_id") != entry.segment_id
            or row.get("cluster_label") != entry.cluster_label
            or row.get("membership_proven") is not entry.membership_proven
        ):
            return False
        if entry.membership_proven and (
            entry.source != "sys"
            or entry.run_id != run_id
            or entry.segment_id != "1"
            or entry.cluster_label not in labels
        ):
            return False
    return True


def _verified_phone_import_projection(current: dict, doc, session_dir: Path) -> bool:
    """Bind phone-derived automatic labels to the verified original Mac audio."""
    from .recording_document import compute_entry_digest
    from .recording_document_io import load_display_evidence
    from .session.phone_import_processing import validate_phone_admission

    try:
        evidence = validate_phone_admission(
            session_dir.parent, directory_name=session_dir.name
        )
        if doc.session_id != session_dir.name:
            return False
        live = load_display_evidence(session_dir, phone_admission_evidence=evidence)
        if live != doc.voice_evidence or current.get(
            "voice_evidence_digest"
        ) != compute_entry_digest(live):
            return False
        sidecars = live.get("sidecars")
        if not isinstance(sidecars, dict) or set(sidecars) != {"1"}:
            return False
        sidecar = sidecars["1"]
        receipt = evidence["receipt"]
        if (
            not isinstance(sidecar, dict)
            or sidecar.get("channel") != "mic"
            or sidecar.get("segment") != 1
            or sidecar.get("audio_sha256") != receipt.get("audio_sha256")
            or not isinstance(sidecar.get("run_id"), str)
            or re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                sidecar["run_id"],
            )
            is None
            or not isinstance(sidecar.get("speaker_names"), list)
            or any(
                not isinstance(name, str) or not name
                for name in sidecar["speaker_names"]
            )
            or not isinstance(sidecar.get("segments"), list)
        ):
            return False
        if not all(
            isinstance(segment, dict)
            and isinstance(segment.get("speaker"), str)
            and bool(segment["speaker"])
            and type(segment.get("start")) in (int, float)
            and math.isfinite(segment["start"])
            and type(segment.get("end")) in (int, float)
            and math.isfinite(segment["end"])
            and 0 <= segment["start"] < segment["end"]
            for segment in sidecar["segments"]
        ):
            return False
        from .recording_document_projection import scope_key

        reconciliation = live.get("poststop_reconciliation")
        memberships = (
            reconciliation.get("memberships")
            if isinstance(reconciliation, dict)
            else None
        )
        rows = current.get("entries")
        if not isinstance(memberships, dict) or not isinstance(rows, list):
            return False
        entries = {entry.entry_id: entry for entry in doc.entries}
        if len(rows) != len(entries):
            return False
        labels = {segment["speaker"] for segment in sidecar["segments"]}
        expected_memberships = {}
        for row in rows:
            if not isinstance(row, dict):
                return False
            entry = entries.get(row.get("entry_id"))
            if entry is None or row.get("source_digest") != entry.source_digest:
                return False
            if entry.entry_type != "transcript":
                continue
            if entry.source != "mic" or entry.is_audio_import:
                return False
            expected = {
                "run_id": entry.run_id,
                "segment_id": entry.segment_id,
                "cluster_label": entry.cluster_label,
                "membership_proven": entry.membership_proven,
            }
            if any(row.get(key) != value for key, value in expected.items()):
                return False
            if entry.membership_proven:
                key = scope_key(
                    entry.run_id,
                    entry.segment_id,
                    entry.source,
                    entry.cluster_label,
                )
                if (
                    entry.run_id != sidecar.get("run_id")
                    or entry.segment_id != "1"
                    or entry.cluster_label not in labels
                ):
                    return False
                expected_memberships[entry.entry_id] = key
        return memberships == expected_memberships
    except (OSError, KeyError, TypeError, ValueError):
        return False
