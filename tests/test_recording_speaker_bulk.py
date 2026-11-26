"""Tests for recording-wide bulk speaker assignment, preview, and undo."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from scarecrow.live_speaker_labels import append_op, journal_transaction
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    DocumentValidationError,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_speaker_bulk import (
    MAX_BULK_SELECTION_BYTES,
    bulk_assign_speakers,
    preview_bulk_speaker_assignment,
    validate_bulk_speaker_items,
)
from scarecrow.session_layout import SPEAKER_OPS


def seed_recording(root: Path, name: str = "test_recording", count: int = 5):
    session = root / name
    session.mkdir(parents=True, exist_ok=True)
    events = []
    for i in range(count):
        events.append(
            {
                "type": "transcript",
                "text": f"Line {i} content",
                "speaker": f"SPEAKER_{i % 2}",
                "source": "sys",
                "run_id": "run-1",
                "segment_id": "seg-1",
                "cluster_label": f"SPEAKER_{i % 2}",
                "membership_proven": True,
                "elapsed": float(i) * 2.0,
                "timestamp": f"00:0{i}",
            }
        )
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(ev) + "\n" for ev in events)
    )
    (session / "summary.md").write_text("Synthetic summary")
    store = RecordingDocumentStore(root)
    return store, session, events


def selection_item(entry):
    return {"entry_id": entry.entry_id, "expected_digest": entry.source_digest}


def test_preview_uses_effective_labels_and_excludes_live_split_lines(tmp_path):
    store, session, events = seed_recording(tmp_path, count=2)
    events[0]["words"] = [[0.0, 0.3, "Line"], [0.3, 0.6, "0"], [0.6, 0.9, "content"]]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    doc = store.load_document("test_recording")
    split_entry = doc.entries[0]
    append_op(
        session,
        {
            "op": "split",
            "entry_id": split_entry.entry_id,
            "at_words": [1],
        },
    )
    append_op(
        session,
        {
            "op": "label",
            "speaker_id": "ls:sys",
            "name": "Town Clerk",
        },
    )

    preview = preview_bulk_speaker_assignment(store, "test_recording")

    assert preview["total_count"] == 1
    assert preview["entries"][0]["entry_id"] == doc.entries[1].entry_id
    assert preview["entries"][0]["speaker"] == "Town Clerk"


@pytest.mark.parametrize(
    ("page_cursor", "page_size"),
    [(-1, 10), (True, 10), (0, 0), (0, 51), (0, True)],
)
def test_preview_rejects_invalid_paging_values(tmp_path, page_cursor, page_size):
    store, _, _ = seed_recording(tmp_path, count=2)

    with pytest.raises(DocumentValidationError):
        preview_bulk_speaker_assignment(
            store,
            "test_recording",
            page_cursor=page_cursor,
            page_size=page_size,
        )


def test_preview_paging_and_digest_freeze(tmp_path):
    store, _session, _events = seed_recording(tmp_path, count=10)
    doc = store.load_document("test_recording")

    # Preview page 0 with size 4
    preview = preview_bulk_speaker_assignment(
        store,
        "test_recording",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        page_cursor=0,
        page_size=4,
    )
    assert preview["total_count"] == 10
    assert len(preview["entries"]) == 4
    assert preview["cursor"] == 0
    assert preview["next_cursor"] == 4
    assert preview["revision"] == 0
    assert preview["source_sha256"] == doc.source_sha256
    bound_digest = preview["projection_digest"]
    assert isinstance(bound_digest, str) and len(bound_digest) == 64

    # Preview page 1 with frozen digest
    preview_page2 = preview_bulk_speaker_assignment(
        store,
        "test_recording",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        expected_projection_digest=bound_digest,
        page_cursor=4,
        page_size=4,
    )
    assert len(preview_page2["entries"]) == 4
    assert preview_page2["cursor"] == 4
    assert preview_page2["next_cursor"] == 8

    # Preview with mismatched expected projection digest rejects
    with pytest.raises(
        DocumentConflictError, match="effective projection digest changed"
    ):
        preview_bulk_speaker_assignment(
            store,
            "test_recording",
            expected_projection_digest="0" * 64,
        )

    # Preview with mismatched revision rejects
    with pytest.raises(DocumentConflictError, match="revision changed"):
        preview_bulk_speaker_assignment(
            store,
            "test_recording",
            expected_revision=99,
        )

    # Filter preview by speaker
    filtered = preview_bulk_speaker_assignment(
        store,
        "test_recording",
        speaker="SPEAKER_0",
        page_size=20,
    )
    assert filtered["total_count"] == 5
    assert all(e["speaker"] == "SPEAKER_0" for e in filtered["entries"])


def test_bulk_speaker_assignment_atomic_commit_and_undo(tmp_path):
    store, session, _events = seed_recording(tmp_path, count=5)
    source_bytes_before = (session / "transcript.jsonl").read_bytes()
    doc_initial = store.load_document("test_recording")

    preview = preview_bulk_speaker_assignment(store, "test_recording")
    bound_digest = preview["projection_digest"]
    target_entries = [
        selection_item(doc_initial.entries[0]),
        selection_item(doc_initial.entries[2]),
    ]

    receipt = bulk_assign_speakers(
        store,
        "test_recording",
        name="Alice Allison",
        entry_ids=target_entries,
        expected_revision=doc_initial.revision,
        expected_source_sha256=doc_initial.source_sha256,
        expected_projection_digest=bound_digest,
        mutation_id="bulk-mut-1",
    )
    assert receipt.ok
    assert receipt.revision == 1
    assert receipt.session_id == "test_recording"

    # Verify updated projection
    doc_updated = store.load_document("test_recording")
    assert doc_updated.revision == 1
    assert doc_updated.entries[0].speaker == "Alice Allison"
    assert doc_updated.entries[1].speaker == "SPEAKER_1"  # preserved
    assert doc_updated.entries[2].speaker == "Alice Allison"
    assert doc_updated.entries[3].speaker == "SPEAKER_1"  # preserved
    assert doc_updated.source_sha256 == doc_initial.source_sha256

    # Verify source digest and source file unchanged
    assert (session / "transcript.jsonl").read_bytes() == source_bytes_before
    for orig, updated in zip(doc_initial.entries, doc_updated.entries, strict=False):
        assert updated.source_digest == orig.source_digest

    # Relaunch from disk
    restarted_store = RecordingDocumentStore(tmp_path)
    reloaded_doc = restarted_store.load_document("test_recording")
    assert reloaded_doc.entries[0].speaker == "Alice Allison"
    assert reloaded_doc.entries[2].speaker == "Alice Allison"

    # Reversible: Undo restores original speaker labels
    undo_receipt = restarted_store.undo(
        "test_recording",
        mutation_id="undo-bulk-1",
        expected_revision=1,
        expected_source_sha256=reloaded_doc.source_sha256,
    )
    assert undo_receipt.ok

    reverted_doc = restarted_store.load_document("test_recording")
    assert reverted_doc.revision == 2
    assert reverted_doc.entries[0].speaker == "SPEAKER_0"
    assert reverted_doc.entries[1].speaker == "SPEAKER_1"
    assert reverted_doc.entries[2].speaker == "SPEAKER_0"
    assert (session / "transcript.jsonl").read_bytes() == source_bytes_before
    assert reverted_doc.source_sha256 == doc_initial.source_sha256


def test_bulk_speaker_assignment_above_split_limit(tmp_path):
    # Test bulk selection with > 64 entries (above split limit)
    store, _session, _events = seed_recording(tmp_path, count=80)
    doc = store.load_document("test_recording")
    preview = preview_bulk_speaker_assignment(store, "test_recording", page_size=50)
    assert preview["total_count"] == 80

    selected_items = [selection_item(entry) for entry in doc.entries]
    assert len(selected_items) == 80  # exceeds 64 split limit

    receipt = bulk_assign_speakers(
        store,
        "test_recording",
        name="Bob Builder",
        entry_ids=selected_items,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        expected_projection_digest=preview["projection_digest"],
        mutation_id="bulk-mut-80",
    )
    assert receipt.ok
    updated = store.load_document("test_recording")
    assert all(e.speaker == "Bob Builder" for e in updated.entries)


def test_refuse_oversized_selection_upfront(tmp_path):
    store, _session, _ = seed_recording(tmp_path, count=2)
    doc = store.load_document("test_recording")

    # Generate an artificially huge selection exceeding MAX_BULK_SELECTION_BYTES
    huge_selection = [
        {"entry_id": "entry_" + "x" * 200, "expected_digest": "a" * 64}
        for _ in range(MAX_BULK_SELECTION_BYTES // 50)
    ]

    with pytest.raises(
        DocumentCapacityError, match="compact selection exceeds bridge budget"
    ):
        bulk_assign_speakers(
            store,
            "test_recording",
            name="Charlie",
            entry_ids=huge_selection,
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            expected_projection_digest="0" * 64,
            mutation_id="huge-mut",
        )


def test_reject_split_or_modified_lines(tmp_path):
    store, _session, _ = seed_recording(tmp_path, count=3)
    doc = store.load_document("test_recording")
    preview = preview_bulk_speaker_assignment(store, "test_recording")

    # A selected line must still match the exact source digest from preview.
    with pytest.raises(DocumentConflictError, match="source digest mismatch"):
        bulk_assign_speakers(
            store,
            "test_recording",
            name="Diana",
            entry_ids=[
                {
                    "entry_id": doc.entries[0].entry_id,
                    "expected_digest": "0" * 64,
                }
            ],
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            expected_projection_digest=preview["projection_digest"],
            mutation_id="bulk-content-mismatch",
        )
    assert store.load_document("test_recording").revision == doc.revision

    # Save a speaker split on entry 0
    from scarecrow.recording_speaker_splits import save_speaker_splits

    save_speaker_splits(
        store,
        "test_recording",
        items=[
            {
                "entry_id": doc.entries[0].entry_id,
                "expected_digest": doc.entries[0].source_digest,
                "at_words": [],
                "speakers": ["SplitA"],
            }
        ],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="split-test-1",
    )

    doc_after_split = store.load_document("test_recording")
    new_preview = preview_bulk_speaker_assignment(store, "test_recording")

    # Attempting to bulk-assign the split entry must fail
    with pytest.raises(DocumentConflictError, match="has speaker split"):
        bulk_assign_speakers(
            store,
            "test_recording",
            name="Diana",
            entry_ids=[selection_item(doc_after_split.entries[0])],
            expected_revision=doc_after_split.revision,
            expected_source_sha256=doc_after_split.source_sha256,
            expected_projection_digest=new_preview["projection_digest"],
            mutation_id="bulk-split-fail",
        )


def test_legacy_rows_need_membership_or_exact_line_binding(tmp_path):
    session = tmp_path / "legacy_rec"
    session.mkdir()
    events = [
        {
            "type": "transcript",
            "text": "proven line",
            "speaker": "Speaker 1",
            "source": "sys",
            "run_id": "run-leg",
            "segment_id": "1",
            "cluster_label": "C1",
            "membership_proven": True,
        },
        {
            "type": "transcript",
            "text": "legacy populated fields",
            "speaker": "Remote Guest",
            "source": "mic",
            "run_id": "run-leg",
            "segment_id": "2",
            "cluster_label": "C1",
            "membership_proven": False,
        },
        {
            "type": "transcript",
            "text": "legacy missing fields",
            "speaker": "Unknown",
            "source": "sys",
            "membership_proven": False,
        },
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("legacy_rec")

    preview = preview_bulk_speaker_assignment(store, "legacy_rec")
    assert preview["total_count"] == 3
    assert preview["ineligible_identity_count"] == 0
    assert [entry["entry_id"] for entry in preview["entries"]] == [
        entry.entry_id for entry in doc.entries
    ]
    # Unproven scope fields are ignored; the exact line-bound entries get
    # per-entry overrides and do not alter the proven row or inferred cluster.
    stale_item = selection_item(doc.entries[1])
    stale_item["expected_digest"] = "0" * 64
    with pytest.raises(DocumentConflictError, match="source digest mismatch"):
        bulk_assign_speakers(
            store,
            "legacy_rec",
            name="Local Host",
            entry_ids=[stale_item],
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            expected_projection_digest=preview["projection_digest"],
            mutation_id="legacy-stale-digest",
        )

    receipt = bulk_assign_speakers(
        store,
        "legacy_rec",
        name="Local Host",
        entry_ids=[selection_item(doc.entries[1]), selection_item(doc.entries[2])],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        expected_projection_digest=preview["projection_digest"],
        mutation_id="legacy-line-overrides",
    )
    assert receipt.ok
    updated = store.load_document("legacy_rec")
    assert [entry.speaker for entry in updated.entries] == [
        "Speaker 1",
        "Local Host",
        "Local Host",
    ]
    assert updated.entry_voice_overrides[doc.entries[1].entry_id]["cluster_label"] == (
        "unknown"
    )
    assert updated.entry_voice_overrides[doc.entries[2].entry_id]["run_id"] == (
        "unknown"
    )


def test_legacy_row_without_unique_line_anchor_is_ineligible(tmp_path):
    session = tmp_path / "legacy_identity_rec"
    session.mkdir()
    path = session / "transcript.jsonl"
    path.write_text(
        json.dumps(
            {
                "type": "transcript",
                "text": "ambiguous legacy line",
                "speaker": "Remote Guest",
                "source": "mic",
                "run_id": "populated-but-unproven",
                "segment_id": "1",
                "cluster_label": "C1",
                "membership_proven": False,
            }
        )
        + "\n"
    )
    store = RecordingDocumentStore(tmp_path)
    loaded = store.load_document("legacy_identity_rec")
    renamed = replace(loaded.entries[0], entry_id="opaque_legacy_id")
    loaded.entries[0] = renamed

    with pytest.raises(DocumentConflictError, match="stable line identity"):
        validate_bulk_speaker_items(
            loaded,
            [selection_item(renamed)],
            "0" * 64,
            session_dir=session,
        )


def test_preview_pages_recordings_over_5000_lines(tmp_path):
    store, _session, _events = seed_recording(tmp_path, count=5001)
    doc = store.load_document("test_recording")

    page = preview_bulk_speaker_assignment(
        store,
        "test_recording",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        page_cursor=5000,
        page_size=50,
    )

    assert page["total_count"] == 5001
    assert page["cursor"] == 5000
    assert page["next_cursor"] is None
    assert len(page["entries"]) == 1


def test_race_concurrent_journal_append(tmp_path):
    store, session, _ = seed_recording(tmp_path, count=4)
    doc = store.load_document("test_recording")

    # Step 1: Preview freezes effective projection digest
    preview = preview_bulk_speaker_assignment(store, "test_recording")
    frozen_digest = preview["projection_digest"]

    # Step 2: Concurrent writer appends to speaker journal
    ops_path = SPEAKER_OPS.at(session)
    with journal_transaction(session), open(ops_path, "a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "op": "label",
                    "op_id": "concurrent-op-1",
                    "ts": 12345.0,
                    "speaker_id": "spk-concurrent",
                    "name": "Concurrent Speaker",
                }
            )
            + "\n"
        )

    # Step 3: Now attempt bulk assign with the previously frozen projection digest.
    # Inside the writer lock, revalidation of the frozen preview MUST reject!
    with pytest.raises(
        DocumentConflictError,
        match="effective projection digest changed; reload required",
    ):
        bulk_assign_speakers(
            store,
            "test_recording",
            name="Late Speaker",
            entry_ids=[selection_item(doc.entries[0])],
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            expected_projection_digest=frozen_digest,
            mutation_id="concurrent-commit",
        )
