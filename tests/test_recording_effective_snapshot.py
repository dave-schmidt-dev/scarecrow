"""Synthetic durable typing, guarded nonmodel publication and recovery."""

import json

import pytest

from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentCorruptError,
    DocumentReadOnlyError,
    DocumentRevisionConflictError,
)
from scarecrow.recording_document_history import NonUndoableAcknowledgementRequiredError
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_human_drafts import DRAFT_FILENAME, read_draft


def seed(tmp_path, *, budget=None):
    session = tmp_path / "recording"
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        json.dumps(
            {"type": "transcript", "text": "synthetic original", "source": "sys"}
        )
        + "\n"
    )
    (session / "summary.md").write_text(
        "## Summary\nSynthetic original.\n\n## Action Items\n- [ ] Original task\n"
    )
    (session / "raw.wav").write_bytes(b"synthetic immutable audio")
    return RecordingDocumentStore(
        tmp_path, **({"history_byte_budget": budget} if budget else {})
    ), session


def save(store, *, sequence=1, intent="human-1-test", kind="summary", payload=None):
    doc = store.load_document("recording")
    from scarecrow.recording_document_projection import project_recording_document

    return store.save_human_draft(
        "recording",
        kind=kind,
        payload=payload or {"text": "Human text"},
        intent_id=intent,
        draft_sequence=sequence,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        expected_input_digest=project_recording_document(doc)["input_digest"],
    )


def seal(store, *, intent="human-1-test", sequence=1, **kwargs):
    return store.finish_human_draft(
        "recording",
        intent_id=intent,
        draft_sequence=sequence,
        html_renderer=lambda *_args, **_kwargs: "<html>synthetic</html>",
        **kwargs,
    )


def test_150_debounces_cross_history_and_receipt_bounds_without_formal_commits(
    tmp_path,
):
    store, session = seed(tmp_path)
    originals = {
        n: (session / n).read_bytes()
        for n in ("summary.md", "transcript.jsonl", "raw.wav")
    }
    # Fill both actual formal horizons before typing; debounces consume neither.
    for number in range(260):
        doc = store.load_document("recording")
        store.apply_edits(
            "recording",
            edits=[
                {
                    "entry_id": "line_0",
                    "expected_digest": doc.entries[0].source_digest,
                    "text": f"prior formal edit {number}",
                }
            ],
            mutation_id=f"prior-{number}",
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
        )
    baseline = store.load_document("recording")
    assert len(baseline.history) == 100 and len(baseline.receipts) == 256
    for number in range(1, 151):
        save(store, sequence=number, payload={"text": f"Human typing {number}"})
    doc = store.load_document("recording")
    assert (
        doc.revision == 260
        and doc.history == baseline.history
        and doc.receipts == baseline.receipts
    )
    restarted = RecordingDocumentStore(tmp_path)
    snapshot = restarted.snapshot_for_job("recording", 260).to_dict()
    assert "Human typing 150" in snapshot["summary_text"]
    assert snapshot["tasks"] == ["Original task"]
    receipt = seal(restarted, sequence=150)
    assert receipt["revision"] == 261
    assert seal(restarted, sequence=150) == receipt
    doc = restarted.load_document("recording")
    assert len(doc.history) == 100 and len(doc.receipts) == 256
    assert doc.summary_selection["version_id"] == "human-1-test"
    restarted.undo(
        "recording",
        mutation_id="undo",
        expected_revision=261,
        expected_source_sha256=doc.source_sha256,
    )
    assert (
        restarted.load_document("recording").summary_text
        == originals["summary.md"].decode()
    )
    assert all((session / n).read_bytes() == raw for n, raw in originals.items())


def test_capacity_retains_exact_draft_and_acknowledges_same_intent(tmp_path):
    store, session = seed(tmp_path, budget=300)
    doc = store.load_document("recording")
    edit = {
        "entry_id": doc.entries[0].entry_id,
        "expected_digest": doc.entries[0].source_digest,
        "text": "human large edit" * 100,
    }
    for sequence in range(1, 151):
        save(store, sequence=sequence, kind="transcript", payload={"edits": [edit]})
    with pytest.raises(NonUndoableAcknowledgementRequiredError):
        seal(store, sequence=150)
    durable = read_draft(session)
    assert durable["state"] == "saved" and durable["intent_id"] == "human-1-test"
    restarted = RecordingDocumentStore(tmp_path, history_byte_budget=300)
    assert (
        restarted.snapshot_for_job("recording", 0)["entries"][0]["text"] == edit["text"]
    )
    with pytest.raises(DocumentConflictError, match="pending"):
        save(
            restarted,
            sequence=151,
            intent="human-151-reminted",
            kind="transcript",
            payload={"edits": [edit]},
        )
    for sequence in range(151, 301):
        edit["text"] = f"latest durable words {sequence}" * 100
        save(restarted, sequence=sequence, kind="transcript", payload={"edits": [edit]})
    receipt = seal(restarted, sequence=300, acknowledge_nonundoable=True)
    assert receipt["mutation_id"] == durable["intent_id"]
    assert restarted.load_document("recording").revision == 1
    assert seal(restarted, sequence=300) == receipt


def test_tasks_share_human_publisher_without_preserving_old_action_items(tmp_path):
    store, session = seed(tmp_path)
    raw = (session / "summary.md").read_bytes()
    save(store, kind="tasks", payload={"tasks": ["Human replacement"]})
    seal(store)
    snapshot = store.snapshot_for_job("recording", 1).to_dict()
    assert snapshot["tasks"] == ["Human replacement"]
    assert "Original task" not in snapshot["summary_text"]
    assert (session / "summary.md").read_bytes() == raw
    assert (
        json.loads((session / "summary_versions/human-1-test/input.json").read_text())[
            "origin"
        ]
        == "human"
    )


def test_stale_revision_source_marker_schema_and_nonce_refuse(tmp_path):
    store, session = seed(tmp_path)
    save(store)
    with pytest.raises(DocumentConflictError, match="sequence"):
        save(store, sequence=1, payload={"text": "different"})
    seal(store, cancel=True)
    with pytest.raises(DocumentConflictError, match="nonce"):
        save(store, sequence=2, intent="human-1-expired")
    save(store, sequence=2, intent="human-2-new")
    (session / ".active").write_text("unreadable marker")
    with pytest.raises(DocumentReadOnlyError):
        seal(store, intent="human-2-new", sequence=2)
    (session / ".active").unlink()
    path = session / DRAFT_FILENAME
    draft = json.loads(path.read_text())
    draft["version"] = 999
    path.write_text(json.dumps(draft))
    with pytest.raises(DocumentCorruptError):
        store.snapshot_for_job("recording", 0)


def test_transcript_draft_and_seal_keep_selected_human_summary_visibly_stale(tmp_path):
    store, _ = seed(tmp_path)
    save(store)
    seal(store)
    doc = store.load_document("recording")
    save(
        store,
        sequence=2,
        intent="human-2-text",
        kind="transcript",
        payload={
            "edits": [
                {
                    "entry_id": doc.entries[0].entry_id,
                    "expected_digest": doc.entries[0].source_digest,
                    "text": "edited words",
                }
            ]
        },
    )
    snapshot = store.snapshot_for_job("recording", 1).to_dict()
    assert snapshot["entries"][0]["text"] == "edited words"
    assert snapshot["selected_summary_stale"] is True
    assert snapshot["text_edit_mapping"]["line_0"]["alignment_supported"] is False
    seal(store, intent="human-2-text", sequence=2)
    snapshot = store.snapshot_for_job("recording", 2).to_dict()
    assert snapshot["selected_summary_version_id"] == "human-1-test"
    assert (
        "Human text" in snapshot["summary_text"] and snapshot["selected_summary_stale"]
    )
    with pytest.raises(DocumentRevisionConflictError):
        store.snapshot_for_job("recording", 1)


def test_commit_receipt_reconciles_after_final_draft_write_failure(
    tmp_path, monkeypatch
):
    import scarecrow.recording_human_drafts as drafts

    store, session = seed(tmp_path)
    save(store)
    write = drafts._write

    def fail_final(store, session, draft):
        if draft["state"] == "committed":
            raise OSError("synthetic acknowledgement lost")
        return write(store, session, draft)

    monkeypatch.setattr(drafts, "_write", fail_final)
    with pytest.raises(OSError):
        seal(store)
    assert store.load_document("recording").revision == 1
    assert read_draft(session)["state"] == "sealing"
    assert store.snapshot_for_job("recording", 1)["human_draft"]["state"] == "committed"
    monkeypatch.setattr(drafts, "_write", write)
    assert seal(store)["revision"] == 1
    assert len(store.load_document("recording").history) == 1


def test_draft_parent_drift_and_stale_source_refuse_without_publication(tmp_path):
    store, session = seed(tmp_path)
    save(store)
    (session / "summary.md").write_text("foreign replacement")
    with pytest.raises(DocumentConflictError, match="parent drift"):
        store.snapshot_for_job("recording", 0)
    with pytest.raises(DocumentConflictError, match="parent drift"):
        seal(store)
    assert not (session / "summary_versions").exists()
    (session / "transcript.jsonl").write_text(
        '{"type":"transcript","text":"different"}\n'
    )
    with pytest.raises(DocumentConflictError):
        seal(store)


def test_summary_capacity_precedes_admission_and_allows_same_intent_typing(tmp_path):
    store, session = seed(tmp_path, budget=300)
    save(store)
    with pytest.raises(NonUndoableAcknowledgementRequiredError):
        seal(store)
    assert read_draft(session)["state"] == "saved"
    assert not list((session / "summary_requests").glob("*.jsonl"))
    assert not list((session / "summary_versions").glob("human-*"))
    for sequence in range(2, 152):
        save(
            store, sequence=sequence, payload={"text": f"Latest human text {sequence}"}
        )
    receipt = seal(store, sequence=151, acknowledge_nonundoable=True)
    assert receipt["mutation_id"] == "human-1-test"
    assert (
        "Latest human text 151"
        in store.snapshot_for_job("recording", 1)["summary_text"]
    )
    assert len(list((session / "summary_versions").glob("human-*"))) == 1


def test_first_draft_upgrades_envelope_and_retains_verified_v2_predecessor(tmp_path):
    store, session = seed(tmp_path)
    doc = store.load_document("recording")
    store.apply_edits(
        "recording",
        edits=[
            {
                "entry_id": "line_0",
                "expected_digest": doc.entries[0].source_digest,
                "text": "prior edit",
            }
        ],
        mutation_id="prior",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
    )
    predecessor = (session / "recording_document.json").read_bytes()
    assert json.loads(predecessor)["version"] == 2
    save(store)
    upgraded = json.loads((session / "recording_document.json").read_text())
    assert upgraded["version"] == 3 and upgraded["revision"] == 1
    assert len(upgraded["history"]) == 1 and len(upgraded["receipts"]) == 1
    assert (
        session / ".recording_document.v2.previous.json"
    ).read_bytes() == predecessor
    assert store.load_document("recording").document_version == 3
