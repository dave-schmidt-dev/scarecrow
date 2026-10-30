"""Synthetic rollback contract for the compatibility reader checkpoint."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scarecrow import recording_document as document_types
from scarecrow.recording_document import (
    DOCUMENT_VERSION,
    MAX_DOCUMENT_BYTES,
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentReadOnlyError,
    DocumentValidationError,
    budget_document_response_payload,
    compute_digest,
)
from scarecrow.recording_document_store import RecordingDocumentStore

# Frozen parser from 1bdc0cf31d3a60cb1b7c68b25d6b54b7e017e247; never refresh.
FROZEN_READER = r'''
def parse_sidecar_data(
    raw_sidecar: bytes,
    expected_session_id: str | None = None,
) -> tuple[
    int,
    str,
    dict[str, dict[str, object]],
    list[HistoryEntry],
    list[MutationReceipt],
]:
    """Parse sidecar schema; legacy expected address is informational only.

    Retain the argument for callers that previously supplied the directory name.
    Immutable source hashes and anchors establish identity across directory renames.
    """
    del expected_session_id
    try:
        data = json.loads(raw_sidecar.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise DocumentCorruptError("malformed recording document sidecar") from exc

    if not isinstance(data, dict):
        raise DocumentCorruptError("sidecar root must be a JSON object")
    if type(data.get("version")) is not int or data.get("version") != DOCUMENT_VERSION:
        raise DocumentCorruptError(
            f"unsupported recording document version: {data.get('version')}"
        )

    if (
        "revision" not in data
        or type(data["revision"]) is not int
        or data["revision"] < 0
    ):
        raise DocumentCorruptError("sidecar revision must be a non-negative integer")
    if "source_sha256" not in data or not isinstance(data["source_sha256"], str):
        raise DocumentCorruptError("sidecar source_sha256 must be a string")
    if "corrections" in data and not isinstance(data["corrections"], dict):
        raise DocumentCorruptError("sidecar corrections must be a dictionary")
    if "history" in data and not isinstance(data["history"], list):
        raise DocumentCorruptError("sidecar history must be a list")
    if "receipts" in data and not isinstance(data["receipts"], list):
        raise DocumentCorruptError("sidecar receipts must be a list")

    # The directory is a current address, not durable identity. Anchors below
    # bind portable sidecars to the immutable transcript across directory renames.
    if not isinstance(data.get("session_id"), str):
        raise DocumentCorruptError("sidecar session address must be a string")
    revision = data["revision"]
    source_sha256 = data["source_sha256"]
    if len(source_sha256) != 64 or any(
        c not in "0123456789abcdef" for c in source_sha256
    ):
        raise DocumentCorruptError("invalid source digest")
    corrections = data.get("corrections", {})
    validate_corrections(corrections)
    if (
        len(data.get("history", [])) > MAX_HISTORY_ENTRIES
        or len(data.get("receipts", [])) > MAX_MUTATION_RECEIPTS
    ):
        raise DocumentCorruptError("sidecar exceeds history or receipt capacity")

    history: list[HistoryEntry] = []
    for h_idx, h_raw in enumerate(data.get("history", [])):
        if (
            not isinstance(h_raw, dict)
            or "revision" not in h_raw
            or "mutation_id" not in h_raw
        ):
            raise DocumentCorruptError(f"malformed history entry at index {h_idx}")
        try:
            history.append(HistoryEntry.from_dict(h_raw))
        except Exception as exc:
            raise DocumentCorruptError(
                f"invalid history entry at index {h_idx}: {exc}"
            ) from exc

    receipts: list[MutationReceipt] = []
    for r_idx, r_raw in enumerate(data.get("receipts", [])):
        if not isinstance(r_raw, dict) or "mutation_id" not in r_raw:
            raise DocumentCorruptError(f"malformed receipt entry at index {r_idx}")
        try:
            receipts.append(MutationReceipt.from_dict(r_raw))
        except Exception as exc:
            raise DocumentCorruptError(
                f"invalid receipt entry at index {r_idx}: {exc}"
            ) from exc

    if [h.revision for h in history] != list(range(1, revision + 1)):
        raise DocumentCorruptError("history revisions do not match document revision")
    if len({h.mutation_id for h in history}) != len(history):
        raise DocumentCorruptError("duplicate history mutation identity")
    if len({r.mutation_id for r in receipts}) != len(receipts):
        raise DocumentCorruptError("duplicate mutation receipt")
    if any(r.revision > revision or r.source_sha256 != source_sha256 for r in receipts):
        raise DocumentCorruptError("receipt identity conflicts with sidecar")
    return revision, source_sha256, corrections, history, receipts
'''.lstrip("\n")
FROZEN_READER_SHA256 = (
    "788049d1e85c5c1a040986cc645285c1b98c3084027223156e7d972d964d60be"
)


def frozen_reader(raw: bytes):
    """Execute immutable pre-checkpoint parser with original schema default."""
    assert hashlib.sha256(FROZEN_READER.encode()).hexdigest() == FROZEN_READER_SHA256
    namespace = dict(vars(document_types), DOCUMENT_VERSION=1, MAX_HISTORY_ENTRIES=500)
    exec(FROZEN_READER, namespace)
    return namespace["parse_sidecar_data"](raw)


def session(root: Path, version: int = 5, summary: bool = True):
    directory = root / "synthetic"
    directory.mkdir()
    source = b'{"type":"transcript","text":"immutable original","elapsed":0}\n'
    (directory / "transcript.jsonl").write_bytes(source)
    if summary:
        (directory / "summary.md").write_text("Original summary")
    overlay = {
        "version": version,
        "session_id": directory.name,
        "revision": 7,
        "source_sha256": compute_digest(source),
        "corrections": {"opaque-future": {"unknown": ["never apply me"]}},
        "history": [{"future": "opaque"}],
        "receipts": [],
    }
    raw = json.dumps(overlay, indent=3).encode() + b"\n"
    (directory / "recording_document.json").write_bytes(raw)
    return directory, RecordingDocumentStore(root), overlay, raw


@pytest.mark.parametrize("version", [5, 6])
@pytest.mark.parametrize("summary", [False, True])
def test_frozen_rejection_and_compatible_raw_read(tmp_path, version, summary):
    directory, store, _, raw = session(tmp_path, version, summary)
    with pytest.raises(DocumentCorruptError, match="unsupported"):
        frozen_reader(raw)
    doc = store.load_document(directory.name)
    assert DOCUMENT_VERSION == 2
    assert doc.is_read_only and not doc.correction_state_available
    assert not doc.history_complete and doc.history == [] and doc.receipts == []
    assert [e.text for e in doc.entries] == ["immutable original"]
    assert all(e.text == e.original_text and not e.is_modified for e in doc.entries)
    assert doc.summary_text == ("Original summary" if summary else None)
    payload = budget_document_response_payload(
        doc, 0, 120_000, "synthetic", "recording_document", "idle"
    )
    assert payload["is_read_only"] and payload["summary_available"] == summary
    assert payload["conflict_reason"].startswith("correction-state-unavailable:")
    assert payload["summary_chunks"] == (["Original summary"] if summary else [])
    assert store.search("immutable").incomplete
    assert store.search("immutable").results == []
    with pytest.raises(DocumentReadOnlyError):
        doc.get_corrected_transcript_text()
    with pytest.raises(DocumentReadOnlyError):
        store.apply_edits(directory.name, mutation_id="no-write", edits=[{}])
    with pytest.raises(DocumentReadOnlyError):
        store.undo(directory.name, mutation_id="no-undo")
    assert (directory / "recording_document.json").read_bytes() == raw


@pytest.mark.parametrize(
    "bad", [b"{", b"[]", b'{"version":true}', b'{"version":2,"revision":NaN}']
)
def test_malformed_sidecar_is_not_compatibility(tmp_path, bad):
    directory, store, _, _ = session(tmp_path)
    (directory / "recording_document.json").write_bytes(bad)
    with pytest.raises(DocumentCorruptError):
        store.load_document(directory.name)


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", "2"),
        ("revision", True),
        ("source_sha256", "invalid"),
        ("session_id", 7),
        ("corrections", []),
        ("history", {}),
        ("receipts", {}),
        ("history_version", False),
    ],
)
def test_invalid_envelope_types_rejected(tmp_path, field, value):
    directory, store, overlay, _ = session(tmp_path)
    overlay[field] = value
    (directory / "recording_document.json").write_text(json.dumps(overlay))
    with pytest.raises(DocumentCorruptError):
        store.load_document(directory.name)


@pytest.mark.parametrize("artifact", ["transcript.jsonl", "recording_document.json"])
def test_oversized_artifact_rejected_independently(tmp_path, artifact):
    directory, store, _, _ = session(tmp_path)
    with (directory / artifact).open("wb") as handle:
        handle.truncate(MAX_DOCUMENT_BYTES + 1)
    with pytest.raises(DocumentCapacityError):
        store.load_document(directory.name)


@pytest.mark.parametrize(
    "source", [b"not json\n", b"\xff", b'{"type":"transcript","text":true}\n']
)
def test_corrupt_source_is_not_hidden_by_future_overlay(tmp_path, source):
    directory, store, _, _ = session(tmp_path)
    (directory / "transcript.jsonl").write_bytes(source)
    with pytest.raises((DocumentCorruptError, DocumentValidationError)):
        store.load_document(directory.name)


@pytest.mark.parametrize("entry_version", [False, True])
def test_unknown_history_is_explicitly_incomplete(tmp_path, entry_version):
    directory, store, overlay, _ = session(tmp_path, version=1)
    overlay["corrections"] = {}
    if entry_version:
        overlay["history"] = [{"version": 2, "future": "opaque"}]
    else:
        overlay["history_version"] = 2
    raw = json.dumps(overlay).encode()
    (directory / "recording_document.json").write_bytes(raw)
    doc = store.load_document(directory.name)
    assert doc.is_read_only and not doc.history_complete
    assert "history" in doc.conflict_reason
    assert store.search("immutable").incomplete
    with pytest.raises(DocumentReadOnlyError):
        store.undo(directory.name, mutation_id="no-undo")
    assert (directory / "recording_document.json").read_bytes() == raw


def test_source_conflict_and_symlinks_still_protected(tmp_path):
    directory, store, overlay, _ = session(tmp_path)
    overlay["source_sha256"] = "0" * 64
    (directory / "recording_document.json").write_text(json.dumps(overlay))
    doc = store.load_document(directory.name)
    assert doc.has_conflict and not doc.correction_state_available
    (directory / "recording_document.json").unlink()
    (directory / "recording_document.json").symlink_to(directory / "summary.md")
    with pytest.raises(DocumentValidationError):
        store.load_document(directory.name)


def test_import_provenance_failure_remains_protected(tmp_path):
    directory, store, _, raw = session(tmp_path)
    (directory / "phone_import.json").write_text("{}")
    doc = store.load_document(directory.name)
    assert doc.is_read_only and "unverified imported recording" in doc.conflict_reason
    assert not doc.correction_state_available
    assert (directory / "recording_document.json").read_bytes() == raw


def test_frozen_schema1_compatibility_and_current_schema2_corruption(tmp_path):
    directory, store, overlay, _ = session(tmp_path, version=1)
    overlay.update(revision=0, corrections={}, history=[], receipts=[])
    raw = json.dumps(overlay).encode()
    (directory / "recording_document.json").write_bytes(raw)
    assert frozen_reader(raw)[:3] == document_types.parse_sidecar_data(raw)[:3]
    assert store.load_document(directory.name).correction_state_available
    overlay.update(
        version=2,
        history_version=2,
        base_revision=0,
        history_checkpoint={},
        horizon_shortened=False,
    )
    raw = json.dumps(overlay).encode()
    with pytest.raises(DocumentCorruptError, match="unsupported"):
        frozen_reader(raw)
    assert document_types.parse_sidecar_data(raw)[:3] == (
        0,
        overlay["source_sha256"],
        {},
    )
    for field, value in (
        ("base_revision", True),
        ("history_checkpoint", []),
        ("horizon_shortened", "yes"),
    ):
        malformed = {**overlay, field: value}
        with pytest.raises(DocumentCorruptError):
            document_types.parse_sidecar_data(json.dumps(malformed).encode())
    assert hashlib.sha256(FROZEN_READER.encode()).hexdigest() == FROZEN_READER_SHA256


def test_undo_split_keeps_exclusion_after_compaction_reopen_and_calibration(
    tmp_path, monkeypatch
):
    from scarecrow.recording_document_projection import project_recording_document
    from scarecrow.recording_document_split_metadata import HUMAN_SPEAKER_SPLITS_KEY
    from scarecrow.recording_speaker_splits import cluster_is_mixed_excluded
    from scarecrow.speaker_bootstrap import calibration_collect

    directory = tmp_path / "synthetic"
    directory.mkdir()
    source = (
        json.dumps(
            {
                "type": "transcript",
                "text": "Mira spoke. Sam replied.",
                "source": "sys",
                "run_id": "run-1",
                "segment_id": "1",
                "cluster_label": "cluster-a",
                "membership_proven": True,
            }
        )
        + "\n"
    ).encode()
    (directory / "transcript.jsonl").write_bytes(source)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document(directory.name)
    entry = doc.entries[0]
    store.save_speaker_splits(
        directory.name,
        items=[
            {
                "entry_id": entry.entry_id,
                "expected_digest": entry.source_digest,
                "at_words": [2],
                "speakers": ["Mira", "Sam"],
            }
        ],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="saved-split",
    )
    monkeypatch.setattr("scarecrow.recording_document_history.MAX_HISTORY_ENTRIES", 1)
    store.undo(
        directory.name,
        mutation_id="undo-split-before-enrollment",
        expected_revision=1,
        target_revision=0,
        expected_source_sha256=doc.source_sha256,
    )
    undone = store.load_document(directory.name)
    feature = undone.feature_metadata[HUMAN_SPEAKER_SPLITS_KEY]["value"]
    assert feature["splits"] == {}
    assert len(feature["mixed_exclusions"]) == 1
    assert [
        row["text"]
        for row in project_recording_document(undone)["effective_transcript"]
    ] == ["Mira spoke. Sam replied."]

    store.apply_edits(
        directory.name,
        edits=[{"entry_id": "after-undo-note", "entry_type": "note", "text": "note"}],
        mutation_id="compact-after-undo",
        expected_revision=undone.revision,
        expected_source_sha256=undone.source_sha256,
    )
    reopened = RecordingDocumentStore(tmp_path).load_document(directory.name)
    assert reopened.document_version == 4
    assert reopened.base_revision >= 2
    assert (
        reopened.history_checkpoint[HUMAN_SPEAKER_SPLITS_KEY]["value"]["splits"] == {}
    )
    assert cluster_is_mixed_excluded(directory, "run-1", "1", "sys", "cluster-a")

    (directory / "embeddings_sys.json").write_text(
        json.dumps({"run_id": "run-1", "labels": ["cluster-a"], "embeddings": [[1, 0]]})
    )
    (directory / "speakers_segments.json").write_text(
        json.dumps({"segments": {"1": {"cluster-a": "Mira"}}})
    )
    collected, _scanned = calibration_collect.collect_labeled_embeddings(tmp_path)
    assert collected == []
    assert (directory / "transcript.jsonl").read_bytes() == source
