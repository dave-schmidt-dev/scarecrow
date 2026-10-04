"""Tests for Python recording document data model and durable store (INV-11)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentCorruptError,
    DocumentNotFoundError,
    DocumentReadOnlyError,
    DocumentValidationError,
    RecordingEntryEdit,
)
from scarecrow.recording_document_store import (
    RecordingDocumentStore,
)


def _apply_current(store, address, **kwargs):
    """Model a client that loaded current anchors; explicit stale guards remain."""
    doc = store.load_document(address)
    kwargs.setdefault("expected_revision", doc.revision)
    kwargs.setdefault("expected_source_sha256", doc.source_sha256)
    anchors = {entry.entry_id: entry.source_digest for entry in doc.entries}
    edits = []
    for edit in kwargs["edits"]:
        data = edit.to_dict() if isinstance(edit, RecordingEntryEdit) else dict(edit)
        if data.get("entry_id") in anchors:
            data.setdefault("expected_digest", anchors[data["entry_id"]])
        edits.append(data)
    kwargs["edits"] = edits
    return store.apply_edits(address, **kwargs)


def _undo_current(store, address, **kwargs):
    """Model guarded undo using the client's loaded document identity."""
    doc = store.load_document(address)
    kwargs.setdefault("expected_revision", doc.revision)
    kwargs.setdefault("expected_source_sha256", doc.source_sha256)
    return store.undo(address, **kwargs)


def _create_synthetic_session(
    root: Path,
    session_id: str,
    lines: list[dict] | None = None,
    summary_text: str = "Summary of session.",
    audio_bytes: bytes = b"RIFFsynthetic_wav_data",
) -> Path:
    session_dir = root / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    if lines is None:
        lines = [
            {
                "id": "e0",
                "text": "Hello world.",
                "speaker": "SPEAKER_00",
                "start": 0.0,
                "end": 2.0,
            },
            {
                "id": "e1",
                "text": "The quick brown fox jumps.",
                "speaker": "SPEAKER_01",
                "start": 2.0,
                "end": 5.0,
            },
            {
                "id": "e2",
                "text": "Over the lazy dog.",
                "speaker": "SPEAKER_00",
                "start": 5.0,
                "end": 7.5,
            },
        ]

    lines = [{"type": "transcript", **line} for line in lines]
    jsonl_content = "".join(json.dumps(line) + "\n" for line in lines)
    (session_dir / "transcript.jsonl").write_text(jsonl_content, encoding="utf-8")
    (session_dir / "summary.md").write_text(summary_text, encoding="utf-8")
    (session_dir / "audio.wav").write_bytes(audio_bytes)
    return session_dir


def test_source_bytes_and_artifacts_remain_immutable(tmp_path: Path) -> None:
    """INV-11 gate test: raw artifacts must remain immutable across edits/undos."""
    session_id = "session_20261001_100000"
    session_dir = _create_synthetic_session(tmp_path, session_id)

    raw_transcript_path = session_dir / "transcript.jsonl"
    raw_summary_path = session_dir / "summary.md"
    raw_audio_path = session_dir / "audio.wav"

    original_transcript_bytes = raw_transcript_path.read_bytes()
    original_transcript_sha = hashlib.sha256(original_transcript_bytes).hexdigest()
    original_summary_bytes = raw_summary_path.read_bytes()
    original_audio_bytes = raw_audio_path.read_bytes()

    store = RecordingDocumentStore(recordings_dir=tmp_path)
    doc = store.load_document(session_id)
    assert doc.revision == 0
    assert len(doc.entries) == 3

    # Apply an edit to entry 1
    edit = RecordingEntryEdit(
        entry_id=doc.entries[1].entry_id,
        expected_digest=doc.entries[1].entry_digest,
        text="The slow brown snail crawls.",
    )
    receipt = _apply_current(
        store,
        address=session_id,
        mutation_id="mut_1",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
        edits=[edit],
    )
    assert receipt.revision == 1

    # Verify sidecar exists
    has_sidecar = (session_dir / "recording_document.json").exists() or (
        session_dir / "corrections.json"
    ).exists()
    assert has_sidecar

    # Apply an undo
    undo_receipt = _undo_current(
        store,
        address=session_id,
        mutation_id="mut_2",
        expected_revision=1,
    )
    assert undo_receipt.revision == 2

    # Assert raw artifacts are strictly unchanged
    assert raw_transcript_path.read_bytes() == original_transcript_bytes
    current_sha = hashlib.sha256(raw_transcript_path.read_bytes()).hexdigest()
    assert current_sha == original_transcript_sha
    assert raw_summary_path.read_bytes() == original_summary_bytes
    assert raw_audio_path.read_bytes() == original_audio_bytes


def test_missing_sidecar_loads_legacy_recording(tmp_path: Path) -> None:
    session_id = "session_legacy_01"
    _create_synthetic_session(tmp_path, session_id)

    store = RecordingDocumentStore(recordings_dir=tmp_path)
    doc = store.load_document(session_id)

    assert doc.session_id == session_id
    assert doc.revision == 0
    assert len(doc.entries) == 3
    assert doc.entries[0].text == "Hello world."
    assert doc.entries[0].is_modified is False
    assert len(doc.history) == 0


def test_atomic_sidecar_persistence_and_restart(tmp_path: Path) -> None:
    session_id = "session_persist_01"
    _create_synthetic_session(tmp_path, session_id)

    store = RecordingDocumentStore(recordings_dir=tmp_path)
    doc = store.load_document(session_id)

    edit = RecordingEntryEdit(
        entry_id=doc.entries[0].entry_id,
        expected_digest=doc.entries[0].entry_digest,
        text="Greetings, universe.",
    )
    receipt = _apply_current(
        store,
        address=session_id,
        mutation_id="mut_restart_01",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
        edits=[edit],
    )
    assert receipt.revision == 1

    # Check atomic write left no .tmp file
    tmp_files = list((tmp_path / session_id).glob("*.tmp"))
    assert len(tmp_files) == 0

    # Simulate process restart by instantiating a fresh store
    store2 = RecordingDocumentStore(recordings_dir=tmp_path)
    doc2 = store2.load_document(session_id)
    assert doc2.revision == 1
    assert doc2.entries[0].text == "Greetings, universe."
    assert doc2.entries[0].is_modified is True
    assert len(doc2.history) == 1
    assert doc2.history[0].mutation_id == "mut_restart_01"


def test_stale_expected_revision_rejected(tmp_path: Path) -> None:
    session_id = "session_stale_01"
    _create_synthetic_session(tmp_path, session_id)

    store = RecordingDocumentStore(recordings_dir=tmp_path)
    doc = store.load_document(session_id)

    # First edit advances revision to 1
    edit1 = RecordingEntryEdit(
        entry_id=doc.entries[0].entry_id,
        expected_digest=doc.entries[0].entry_digest,
        text="Revision 1 text",
    )
    _apply_current(
        store,
        address=session_id,
        mutation_id="mut_1",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
        edits=[edit1],
    )

    # Concurrently attempting another edit with expected_revision=0 must fail
    edit2 = RecordingEntryEdit(
        entry_id=doc.entries[0].entry_id,
        expected_digest=doc.entries[0].entry_digest,
        text="Conflicting revision text",
    )
    with pytest.raises(DocumentConflictError, match="stale expected revision"):
        _apply_current(
            store,
            address=session_id,
            mutation_id="mut_2",
            expected_revision=0,
            expected_source_sha256=doc.source_sha256,
            edits=[edit2],
        )


def test_changed_source_hash_conflict(tmp_path: Path) -> None:
    session_id = "session_reprocess_01"
    session_dir = _create_synthetic_session(tmp_path, session_id)

    store = RecordingDocumentStore(recordings_dir=tmp_path)
    doc = store.load_document(session_id)

    # Underlying transcript is modified externally (e.g. reprocessing)
    new_lines = [
        {
            "id": "e0",
            "text": "Completely new transcript line.",
            "speaker": "SPEAKER_00",
        },
    ]
    (session_dir / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in new_lines), encoding="utf-8"
    )

    edit = RecordingEntryEdit(
        entry_id=doc.entries[0].entry_id,
        expected_digest=doc.entries[0].entry_digest,
        text="Human edit against old transcript",
    )
    with pytest.raises(DocumentConflictError, match="stale source sha"):
        _apply_current(
            store,
            address=session_id,
            mutation_id="mut_conflict",
            expected_revision=0,
            expected_source_sha256=doc.source_sha256,
            edits=[edit],
        )


def test_malformed_sidecar_fails_visibly_and_is_not_overwritten(tmp_path: Path) -> None:
    session_id = "session_corrupt_01"
    session_dir = _create_synthetic_session(tmp_path, session_id)

    corrupt_content = "NOT VALID JSON {[[["
    (session_dir / "recording_document.json").write_text(
        corrupt_content, encoding="utf-8"
    )

    store = RecordingDocumentStore(recordings_dir=tmp_path)

    with pytest.raises(DocumentCorruptError):
        store.load_document(session_id)

    edit = RecordingEntryEdit(
        entry_id="e0",
        expected_digest="some_digest",
        text="Attempted edit",
    )
    with pytest.raises(DocumentCorruptError):
        _apply_current(
            store,
            address=session_id,
            mutation_id="mut_corrupt",
            expected_revision=0,
            expected_source_sha256="any_sha",
            edits=[edit],
        )

    # Verify corrupt file was not overwritten
    assert (session_dir / "recording_document.json").read_text(
        encoding="utf-8"
    ) == corrupt_content


def test_undo_records_additive_revision(tmp_path: Path) -> None:
    session_id = "session_undo_01"
    _create_synthetic_session(tmp_path, session_id)

    store = RecordingDocumentStore(recordings_dir=tmp_path)
    doc = store.load_document(session_id)
    original_text = doc.entries[0].text

    edit = RecordingEntryEdit(
        entry_id=doc.entries[0].entry_id,
        expected_digest=doc.entries[0].entry_digest,
        text="Changed text",
    )
    receipt1 = _apply_current(
        store,
        address=session_id,
        mutation_id="m1",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
        edits=[edit],
    )
    assert receipt1.revision == 1

    receipt2 = _undo_current(
        store,
        address=session_id,
        mutation_id="m2",
        expected_revision=1,
    )
    assert receipt2.revision == 2

    doc_after_undo = store.load_document(session_id)
    assert doc_after_undo.entries[0].text == original_text
    assert doc_after_undo.revision == 2
    assert len(doc_after_undo.history) == 2
    assert doc_after_undo.history[1].action == "undo"


def test_address_validation_containment_and_rejections(tmp_path: Path) -> None:
    store = RecordingDocumentStore(recordings_dir=tmp_path)

    # Rejection of traversal
    with pytest.raises(DocumentValidationError, match="invalid recording address"):
        store.load_document("../other")

    with pytest.raises(DocumentValidationError, match="invalid recording address"):
        store.load_document("session/../../etc")

    # Rejection of absolute path
    with pytest.raises(DocumentValidationError, match="invalid recording address"):
        store.load_document("/etc/passwd")

    # Rejection of non-existent session
    with pytest.raises(DocumentNotFoundError):
        store.load_document("does_not_exist")

    # Rejection of symlink
    real_session = _create_synthetic_session(tmp_path, "real_session")
    symlink_dir = tmp_path / "symlink_session"
    symlink_dir.symlink_to(real_session, target_is_directory=True)

    with pytest.raises(DocumentValidationError, match="symlinks rejected"):
        store.load_document("symlink_session")


def test_active_and_processing_sessions_rejected(tmp_path: Path) -> None:
    session_id = "session_live_01"
    session_dir = _create_synthetic_session(tmp_path, session_id)
    store = RecordingDocumentStore(tmp_path)
    for phase in ("recording", "compress", "awaiting-decision"):
        (session_dir / ".active").write_text(
            json.dumps({"pid": 99999999, "phase": phase})
        )
        doc = store.load_document(session_id)
        assert doc.is_read_only
        with pytest.raises(DocumentReadOnlyError):
            _apply_current(
                store,
                session_id,
                mutation_id=phase,
                edits=[RecordingEntryEdit(doc.entries[0].entry_id, text="blocked")],
            )


def test_search_corrected_terms_and_deleted_terms(tmp_path: Path) -> None:
    session_id = "session_search_01"
    _create_synthetic_session(tmp_path, session_id)

    store = RecordingDocumentStore(recordings_dir=tmp_path)
    doc = store.load_document(session_id)

    # Original text had "The quick brown fox jumps."
    # Apply edit: replace "quick" with "slow", "fox" with "turtle"
    edit = RecordingEntryEdit(
        entry_id=doc.entries[1].entry_id,
        expected_digest=doc.entries[1].entry_digest,
        text="The slow brown turtle crawls.",
    )
    _apply_current(
        store,
        address=session_id,
        mutation_id="search_mut_01",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
        edits=[edit],
    )

    # Search for corrected term "slow"
    res_slow = store.search(query="slow", batch_size=10)
    assert len(res_slow.results) == 1
    assert res_slow.results[0].session_id == session_id
    assert "slow" in res_slow.results[0].snippet.lower()

    # Search for deleted term "quick" -> must NOT match
    res_quick = store.search(query="quick", batch_size=10)
    assert len(res_quick.results) == 0

    # Search for unchanged common term "brown" -> matches
    res_brown = store.search(query="brown", batch_size=10)
    assert len(res_brown.results) == 1


def test_search_pagination_cursor_and_bounds(tmp_path: Path) -> None:
    # Create 5 sessions
    for i in range(5):
        sid = f"session_page_{i:02d}"
        lines = [
            {"id": "e0", "text": f"Apple banana cherry fruit session {i}."},
        ]
        _create_synthetic_session(tmp_path, sid, lines=lines)

    store = RecordingDocumentStore(recordings_dir=tmp_path)

    # Batch 1 of size 2
    page1 = store.search(query="Apple", batch_size=2)
    assert len(page1.results) == 2
    assert page1.next_cursor is not None

    # Batch 2 of size 2
    page2 = store.search(query="Apple", cursor=page1.next_cursor, batch_size=2)
    assert len(page2.results) == 2
    assert page2.next_cursor is not None

    # Batch 3 of size 2
    page3 = store.search(query="Apple", cursor=page2.next_cursor, batch_size=2)
    assert len(page3.results) == 1
    assert page3.next_cursor is None

    # Check distinct results across pages
    all_sids = [r.session_id for r in page1.results + page2.results + page3.results]
    assert len(set(all_sids)) == 5


def test_search_excludes_dot_and_discarded_sessions(tmp_path: Path) -> None:
    # Valid session
    _create_synthetic_session(tmp_path, "session_valid")

    # Dot directory
    _create_synthetic_session(tmp_path, ".hidden_session")

    # A malformed marker remains protected even without a trustworthy live PID.
    active_dir = _create_synthetic_session(tmp_path, "session_active")
    (active_dir / ".active").touch()

    import os

    import psutil

    from scarecrow.session.active_marker import session_awaits_decision, session_is_live

    live_dir = _create_synthetic_session(tmp_path, "session_live")
    (live_dir / ".active").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "create_time": psutil.Process().create_time(),
                "phase": "recording",
            }
        )
    )
    assert session_is_live(live_dir)
    decision_dir = _create_synthetic_session(tmp_path, "session_decision")
    (decision_dir / ".active").write_text(
        json.dumps(
            {
                "pid": 99999999,
                "phase": "awaiting-decision",
            }
        )
    )
    assert session_awaits_decision(decision_dir)

    # Discarded session
    discarded_dir = _create_synthetic_session(tmp_path, "session_discarded")
    (discarded_dir / ".discarded").touch()

    store = RecordingDocumentStore(recordings_dir=tmp_path)
    for address in ("session_active", "session_live", "session_decision"):
        assert store.load_document(address).is_read_only
    page = store.search(query="Hello", batch_size=10)

    matched_sids = [r.session_id for r in page.results]
    assert "session_valid" in matched_sids
    assert ".hidden_session" not in matched_sids
    assert "session_active" not in matched_sids
    assert "session_live" not in matched_sids
    assert "session_decision" not in matched_sids
    assert "session_discarded" not in matched_sids


def test_boundary_anchor_and_annotation_projection(tmp_path: Path) -> None:
    session = _create_synthetic_session(
        tmp_path,
        "anchors",
        lines=[
            {"type": "session_start"},
            {"type": "transcript", "text": "speech", "elapsed": 2.0},
            {
                "type": "note",
                "annotation_id": "n1",
                "tag": "TASK",
                "text": "old",
                "elapsed": 3.0,
            },
            {
                "type": "annotation_update",
                "annotation_id": "n1",
                "operation_id": "u1",
                "text": "updated",
            },
        ],
    )
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("anchors")
    assert [e.line_index for e in doc.entries] == [1, 2]
    assert doc.entries[1].annotation_id == "n1"
    assert doc.entries[1].text == "updated"
    original = (session / "transcript.jsonl").read_bytes()
    _apply_current(
        store,
        "anchors",
        mutation_id="edit",
        edits=[
            RecordingEntryEdit(
                entry_id=doc.entries[1].entry_id,
                expected_digest=doc.entries[1].source_digest,
                text="human",
                is_deleted=True,
            )
        ],
    )
    changed = store.load_document("anchors").entries[1]
    assert changed.is_deleted and changed.tag == "TASK" and changed.elapsed == 3.0
    assert (session / "transcript.jsonl").read_bytes() == original


def test_snapshots_undo_notes_and_restart_receipts(tmp_path: Path) -> None:
    _create_synthetic_session(tmp_path, "snapshots")
    store = RecordingDocumentStore(tmp_path)
    base = store.load_document("snapshots")
    anchor = base.entries[0].entry_id
    _apply_current(
        store,
        "snapshots",
        mutation_id="one",
        edits=[RecordingEntryEdit(anchor, text="first")],
    )
    _undo_current(store, "snapshots", mutation_id="two", expected_revision=1)
    _apply_current(
        store,
        "snapshots",
        mutation_id="three",
        edits=[RecordingEntryEdit(anchor, text="second")],
    )
    _undo_current(store, "snapshots", mutation_id="four", expected_revision=3)
    assert store.load_document("snapshots").entries[0].text == base.entries[0].text
    note = RecordingEntryEdit(
        "sidecar_note_a", text="Do it", tag="TASK", entry_type="note"
    )
    receipt = _apply_current(store, "snapshots", mutation_id="five", edits=[note])
    assert receipt.session_id == "snapshots"
    restarted = RecordingDocumentStore(tmp_path)
    original = dict(expected_revision=4, expected_source_sha256=base.source_sha256)
    retried = restarted.apply_edits(
        "snapshots", mutation_id="five", edits=[note], **original
    )
    assert retried == receipt
    assert restarted.load_document("snapshots").revision == 5
    _undo_current(restarted, "snapshots", mutation_id="six", target_revision=4)
    assert all(
        e.entry_id != "sidecar_note_a"
        for e in restarted.load_document("snapshots").entries
    )


def test_source_change_retains_draft_without_projecting_or_searching(
    tmp_path: Path,
) -> None:
    session = _create_synthetic_session(tmp_path, "conflict")
    store = RecordingDocumentStore(tmp_path)
    anchor = store.load_document("conflict").entries[0]
    _apply_current(
        store,
        "conflict",
        mutation_id="one",
        edits=[RecordingEntryEdit(anchor.entry_id, text="corrected draft")],
    )
    with (session / "transcript.jsonl").open("a") as handle:
        handle.write(json.dumps({"type": "transcript", "text": "new source"}) + "\n")
    doc = store.load_document("conflict")
    assert doc.has_conflict and doc.is_read_only and doc.revision == 1
    assert doc.entries[0].text == anchor.original_text
    assert doc.retained_corrections[anchor.entry_id]["text"] == "corrected draft"
    assert doc.history and doc.receipts
    with pytest.raises(DocumentConflictError):
        doc.get_corrected_transcript_text()
    assert store.search("corrected draft").results == []


@pytest.mark.parametrize(
    "artifact",
    [
        "transcript.jsonl",
        "summary.md",
        "recording_document.json",
        ".recording_document.lock",
    ],
)
def test_artifact_symlinks_fail_closed(tmp_path: Path, artifact: str) -> None:
    session = _create_synthetic_session(tmp_path, "links")
    outside = tmp_path / "outside"
    outside.write_text("{}")
    path = session / artifact
    path.unlink(missing_ok=True)
    path.symlink_to(outside)
    store = RecordingDocumentStore(tmp_path)
    from scarecrow.recording_document import RecordingDocumentError

    with pytest.raises((RecordingDocumentError, OSError)):
        if artifact.endswith("lock"):
            _apply_current(
                store,
                "links",
                mutation_id="one",
                edits=[RecordingEntryEdit("line_0", text="edit")],
            )
        else:
            store.load_document("links")
    assert outside.read_text() == "{}"


def test_unknown_anchor_and_coerced_correction_rejected(tmp_path: Path) -> None:
    session = _create_synthetic_session(tmp_path, "strict")
    store = RecordingDocumentStore(tmp_path)
    from scarecrow.recording_document import DocumentValidationError

    with pytest.raises(DocumentValidationError, match="unknown edit anchor"):
        _apply_current(
            store,
            "strict",
            mutation_id="bad",
            edits=[RecordingEntryEdit("missing", text="never a note")],
        )
    _apply_current(
        store,
        "strict",
        mutation_id="good",
        edits=[RecordingEntryEdit("line_0", text="saved")],
    )
    sidecar = session / "recording_document.json"
    data = json.loads(sidecar.read_text())
    data["corrections"]["line_0"]["is_deleted"] = "false"
    sidecar.write_text(json.dumps(data))
    with pytest.raises(DocumentCorruptError):
        store.load_document("strict")


def test_all_document_sections_fit_actual_wire_frames(tmp_path: Path) -> None:
    from scarecrow.native_bridge.framing import BRIDGE_PROTOCOL, encode_frame
    from scarecrow.recording_document import budget_document_response_payload
    from scarecrow.runtime_protocol import RuntimeResponse, RuntimeState

    _create_synthetic_session(tmp_path, "pages", summary_text="λ" * 40_000)
    store = RecordingDocumentStore(tmp_path)
    _apply_current(
        store,
        "pages",
        mutation_id="one",
        edits=[RecordingEntryEdit("line_0", text="human")],
    )
    doc = store.load_document("pages")
    cursor = 0
    gathered = {"entries": [], "history": [], "receipts": [], "summary_chunks": []}
    while True:
        payload = budget_document_response_payload(
            doc, cursor, 20_000, "id", "recording_document", "idle"
        )
        response = RuntimeResponse(
            request_id="id",
            ok=True,
            state=RuntimeState.IDLE,
            command="recording_document",
            payload=payload,
        )
        assert (
            len(encode_frame({"protocol": BRIDGE_PROTOCOL, **response.to_message()}))
            <= 20_000
        )
        for section in gathered:
            gathered[section].extend(payload[section])
        if not payload["has_more"]:
            break
        assert payload["next_cursor"] > cursor
        cursor = payload["next_cursor"]
    assert len(gathered["entries"]) == len(doc.entries)
    assert gathered["history"] == [h.to_dict() for h in doc.history]
    assert gathered["receipts"] == [r.to_dict() for r in doc.receipts]
    assert "".join(gathered["summary_chunks"]) == doc.summary_text


def test_search_cursor_query_binding_and_scan_budget(tmp_path: Path) -> None:
    from scarecrow.recording_document import DocumentValidationError

    for index in range(4):
        _create_synthetic_session(tmp_path, f"scan{index}")
    store = RecordingDocumentStore(tmp_path)
    page = store.search("absent", max_scan_per_call=2)
    assert page.incomplete and page.has_more and not page.results
    with pytest.raises(DocumentValidationError):
        store.search("different", cursor=page.next_cursor)
    with pytest.raises(DocumentValidationError):
        store.search("Hello", batch_size=-1)


def test_shutdown_fences_prepared_write_before_atomic_publish(
    tmp_path: Path, monkeypatch
) -> None:
    import os
    import threading

    _create_synthetic_session(tmp_path, "fence")
    store = RecordingDocumentStore(tmp_path)
    prepared = threading.Event()
    release = threading.Event()
    original_fsync = os.fsync
    outcomes = []

    def pause_prepared(descriptor):
        prepared.set()
        assert release.wait(2)
        original_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", pause_prepared)

    def mutate():
        try:
            _apply_current(
                store,
                "fence",
                mutation_id="pending",
                edits=[RecordingEntryEdit("line_0", text="new")],
            )
        except DocumentReadOnlyError as error:
            outcomes.append(error)

    worker = threading.Thread(target=mutate)
    worker.start()
    try:
        assert prepared.wait(1)
        assert store.close()
    finally:
        release.set()
        worker.join(timeout=2)
    assert not worker.is_alive() and len(outcomes) == 1
    assert not (tmp_path / "fence" / "recording_document.json").exists()


def test_shutdown_reports_already_publishing_outcome_as_unknown(tmp_path: Path) -> None:
    import time

    store = RecordingDocumentStore(tmp_path)
    store._publication_lock.acquire()
    started = time.monotonic()
    try:
        assert store.close() is False
        assert time.monotonic() - started < 0.5
        assert store._closed.is_set()
    finally:
        store._publication_lock.release()
