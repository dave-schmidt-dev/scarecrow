"""Synthetic causal coverage for bounded human history and machine revisions."""

import hashlib
import json
from dataclasses import replace

import pytest

from scarecrow import recording_document_io as document_io
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.recording_document import (
    MAX_DOCUMENT_BYTES,
    MAX_ENTRY_TEXT_BYTES,
    MAX_HISTORY_BYTES,
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentNotFoundError,
    HistoryEntry,
    RecordingEntryEdit,
    compute_digest,
    parse_sidecar_data,
)
from scarecrow.recording_document_history import (
    NonUndoableAcknowledgementRequiredError,
    encoded,
    history_bytes,
    make_delta,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    budget_document_response_payload,
)


def session(tmp_path, budget=MAX_HISTORY_BYTES):
    directory = tmp_path / "synthetic"
    directory.mkdir()
    source = b'{"type":"transcript","text":"original","elapsed":0}\n'
    (directory / "transcript.jsonl").write_bytes(source)
    return directory, RecordingDocumentStore(tmp_path, history_byte_budget=budget)


def guards(doc):
    return {
        "expected_revision": doc.revision,
        "expected_source_sha256": doc.source_sha256,
    }


def test_nonundoable_acknowledgement_has_distinct_runtime_code(tmp_path):
    directory, _ = session(tmp_path, budget=1024)
    session_id = directory.name
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        runtime.document_store.history_byte_budget = 1024
        document = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_DOCUMENT,
                request_id="req_nonundoable_document",
                payload={"session_id": session_id},
            )
        )
        entry = document.payload["entries"][0]
        mutation_id = "mut_nonundoable_same_identity"
        edit_payload = {
            "session_id": session_id,
            "mutation_id": mutation_id,
            "expected_revision": document.payload["revision"],
            "expected_source_sha256": document.payload["source_sha256"],
            "edits": [
                {
                    "entry_id": entry["entry_id"],
                    "expected_digest": entry["source_digest"],
                    "text": "a" * (48 * 1024),
                }
            ],
        }
        refusal = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_EDIT,
                request_id="req_nonundoable_refusal",
                payload=edit_payload,
            )
        )
        assert not refusal.ok
        assert (
            refusal.error_code == RuntimeErrorCode.NONUNDOABLE_ACKNOWLEDGEMENT_REQUIRED
        )
        assert "cannot be undone" in refusal.error
        assert not (directory / "recording_document.json").exists()
        unchanged = runtime.document_store.load_document(session_id)
        assert unchanged.entries[0].text == "original"
        assert unchanged.revision == 0 and unchanged.history == []

        generic_capacity = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_DOCUMENT,
                request_id="req_generic_document_capacity",
                payload={"session_id": session_id, "byte_budget": 1},
            )
        )
        assert generic_capacity.error_code == RuntimeErrorCode.DOCUMENT_CAPACITY

        acknowledged = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_EDIT,
                request_id="req_nonundoable_acknowledged",
                payload={**edit_payload, "acknowledge_nonundoable": True},
            )
        )
        assert acknowledged.ok
        assert acknowledged.payload["mutation_id"] == mutation_id
        assert acknowledged.payload["revision"] == 1
        persisted = runtime.document_store.load_document(session_id)
        assert persisted.entries[0].text == edit_payload["edits"][0]["text"]
        assert persisted.base_revision == persisted.revision == 1
        assert persisted.history == []
        assert persisted.history_metadata()["horizon_shortened"]
    finally:
        runtime.shutdown()


def test_archive_oversized_single_entry_rejected(tmp_path):
    session_id = "session_oversized_01"
    sdir = tmp_path / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    giant_text = "A" * (MAX_ENTRY_TEXT_BYTES + 1024)
    lines = [
        {"type": "transcript", "id": "e0", "text": giant_text, "speaker": "SPEAKER_00"}
    ]
    (sdir / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_DOCUMENT,
                request_id="giant_req_1",
                payload={"session_id": session_id},
            )
        )
        assert response.ok is False
        assert "exceeds complete frame budget" in (response.error or "")
    finally:
        runtime.shutdown()


def test_document_validation_capacity_and_missing_guards_have_permanent_codes(tmp_path):
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        validation = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_EDIT, "missing-guards", {"session_id": "anything"}
            )
        )
        assert validation.error_code == RuntimeErrorCode.DOCUMENT_VALIDATION
        assert validation.command == "recording_edit"

        def exhausted(_address):
            raise DocumentCapacityError("permanent archive capacity exhausted")

        runtime.document_store.load_document = exhausted
        capacity = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_DOCUMENT, "capacity", {"session_id": "anything"}
            )
        )
        assert capacity.error_code == RuntimeErrorCode.DOCUMENT_CAPACITY
        assert capacity.error_code != RuntimeErrorCode.BUSY
    finally:
        runtime.shutdown()


def edit(store, directory, number, text=None, **kwargs):
    doc = store.load_document(directory.name)
    entry = doc.entries[0]
    return store.apply_edits(
        directory.name,
        mutation_id=f"edit-{number}",
        **guards(doc),
        edits=[
            RecordingEntryEdit(
                entry.entry_id,
                expected_digest=entry.source_digest,
                text=text if text is not None else f"correction {number}",
            )
        ],
        **kwargs,
    )


def projection_digest(doc):
    return compute_digest(
        json.dumps([e.to_dict() for e in doc.entries], sort_keys=True)
    )


def test_501_edits_additive_undo_restore_and_501_machine_updates(tmp_path):
    directory, store = session(tmp_path)
    original = (directory / "transcript.jsonl").read_bytes()
    for number in range(501):
        edit(store, directory, number)
    doc = store.load_document(directory.name)
    assert doc.revision == 501 and len(doc.history) == 100 and doc.base_revision == 401
    expected = projection_digest(doc)
    history_before = [h.to_storage_dict() for h in doc.history]
    for number in range(501):
        assert (
            store.update_machine_state(directory.name, {"synthetic_progress": number})
            == number + 1
        )
    restarted = RecordingDocumentStore(tmp_path)
    doc = restarted.load_document(directory.name)
    assert projection_digest(doc) == expected
    assert [h.to_storage_dict() for h in doc.history] == history_before
    assert doc.revision == 501 and doc.machine_revision == 501
    duplicate = restarted.apply_edits(
        directory.name,
        mutation_id="edit-500",
        expected_revision=500,
        expected_source_sha256=doc.source_sha256,
        edits=[
            RecordingEntryEdit(
                doc.entries[0].entry_id,
                expected_digest=doc.entries[0].source_digest,
                text="correction 500",
            )
        ],
    )
    assert duplicate.revision == 501
    restarted.undo(
        directory.name, mutation_id="undo", target_revision=498, **guards(doc)
    )
    undone = restarted.load_document(directory.name)
    assert undone.revision == 502 and undone.entries[0].text == "correction 497"
    restarted.undo(
        directory.name, mutation_id="restore", target_revision=501, **guards(undone)
    )
    restored = restarted.load_document(directory.name)
    assert restored.revision == 503 and projection_digest(restored) == expected
    assert restored.history[-1].action == "undo"
    assert history_bytes(restored.history) <= MAX_HISTORY_BYTES
    assert (directory / "recording_document.json").stat().st_size <= MAX_DOCUMENT_BYTES
    assert (directory / "transcript.jsonl").read_bytes() == original
    with pytest.raises(DocumentNotFoundError, match=r"expired.*resync"):
        restarted.undo(
            directory.name, mutation_id="expired", target_revision=0, **guards(restored)
        )


def test_schema1_500_snapshots_migrate_without_changing_effective_state(tmp_path):
    directory, store = session(tmp_path)
    doc = store.load_document(directory.name)
    entry = doc.entries[0]
    correction = {
        "line_index": 0,
        "source_digest": entry.source_digest,
        "text": "legacy",
        "is_deleted": False,
    }
    snapshots = []
    for number in range(500):
        correction = {**correction, "text": f"legacy {number}"}
        snapshots.append(
            HistoryEntry(
                number + 1,
                1.0,
                f"old-{number}",
                "edit",
                {"snapshot": {entry.entry_id: correction}},
            ).to_storage_dict()
        )
    legacy = {
        "version": 1,
        "session_id": directory.name,
        "revision": 500,
        "source_sha256": doc.source_sha256,
        "corrections": {entry.entry_id: correction},
        "history": snapshots,
        "receipts": [],
    }
    sidecar = directory / "recording_document.json"
    sidecar.write_bytes(encoded(legacy))
    original = sidecar.read_bytes()
    loaded = store.load_document(directory.name)
    assert loaded.entries[0].text == "legacy 499"
    assert loaded.base_revision == 400 and len(loaded.history) == 100
    assert sidecar.read_bytes() == original  # reading does not migrate real bytes
    store.undo(
        directory.name, mutation_id="restore", target_revision=499, **guards(loaded)
    )
    migrated = store.load_document(directory.name)
    assert migrated.revision == 501 and migrated.entries[0].text == "legacy 498"
    data = json.loads(sidecar.read_bytes())
    assert data["version"] == data["history_version"] == 2
    assert all("snapshot" not in h["details"] for h in data["history"])
    assert all("delta" in h["details"] for h in data["history"])
    assert parse_sidecar_data(sidecar.read_bytes())[2] == data["corrections"]


def test_64k_before_after_byte_budget_shortens_visible_horizon(tmp_path):
    directory, store = session(tmp_path)
    for number in range(22):
        edit(store, directory, number, chr(65 + number) * (64 * 1024))
    doc = store.load_document(directory.name)
    metadata = doc.history_metadata()
    assert 0 < metadata["retained_count"] < 100
    assert metadata["retained_bytes"] <= MAX_HISTORY_BYTES
    assert metadata["horizon_shortened"] and metadata["older_history_compacted"]
    assert (
        metadata["earliest_undoable_revision"]
        == metadata["base_revision"]
        == doc.base_revision
    )
    payload = budget_document_response_payload(
        doc, 0, 120_000, "test", "recording_document", "idle"
    )
    assert payload["history_version"] == 2 and payload["history_metadata"] == metadata
    assert all("details" not in row for row in payload["history"])
    store.undo(
        directory.name,
        mutation_id="earliest",
        target_revision=doc.base_revision,
        **guards(doc),
    )
    assert store.load_document(directory.name).entries[0].text == chr(
        65 + doc.base_revision - 1
    ) * (64 * 1024)


def test_oversized_delta_requires_explanation_then_ack_no_false_undo(tmp_path):
    directory, store = session(tmp_path, budget=1024)
    with pytest.raises(
        NonUndoableAcknowledgementRequiredError, match=r"cannot be undone.*Acknowledge"
    ):
        edit(store, directory, 0, "a" * (64 * 1024))
    assert not (directory / "recording_document.json").exists()
    receipt = edit(store, directory, 0, "a" * (64 * 1024), acknowledge_nonundoable=True)
    doc = store.load_document(directory.name)
    assert receipt.revision == doc.base_revision == doc.revision == 1
    assert doc.entries[0].text == "a" * (64 * 1024) and not doc.history
    assert doc.history_metadata()["retained_count"] == 0
    with pytest.raises(DocumentNotFoundError, match="expired"):
        store.undo(directory.name, mutation_id="no-undo", **guards(doc))
    assert (
        store.apply_edits(
            directory.name,
            mutation_id="edit-0",
            expected_revision=0,
            expected_source_sha256=doc.source_sha256,
            acknowledge_nonundoable=True,
            edits=[
                RecordingEntryEdit(
                    doc.entries[0].entry_id,
                    expected_digest=doc.entries[0].source_digest,
                    text="a" * (64 * 1024),
                )
            ],
        )
        == receipt
    )


def test_changed_fields_only_and_presence_roundtrip():
    before = {
        "entry": {
            "line_index": 0,
            "source_digest": "digest",
            "text": "old",
            "is_deleted": False,
        }
    }
    after = {"entry": {**before["entry"], "text": "new"}}
    assert set(make_delta(before, after)["entry"]) == {"text"}
    assert make_delta({}, after)["entry"]["text"]["before_present"] is False


def test_crash_during_compaction_keeps_prior_bytes_and_cleans_temporary(
    tmp_path, monkeypatch
):
    directory, store = session(tmp_path)
    for number in range(100):
        edit(store, directory, number)
    sidecar = directory / "recording_document.json"
    before = sidecar.read_bytes()
    digest = hashlib.sha256(before).hexdigest()
    original_replace = document_io.os.replace

    def crash(source, destination, **kwargs):
        if destination == "recording_document.json":
            raise OSError("synthetic crash before compaction publication")
        return original_replace(source, destination, **kwargs)

    monkeypatch.setattr(document_io.os, "replace", crash)
    with pytest.raises(OSError, match="synthetic crash"):
        edit(store, directory, 100)
    assert hashlib.sha256(sidecar.read_bytes()).hexdigest() == digest
    assert not list(directory.glob(".recording_document.json.*.tmp"))
    monkeypatch.setattr(document_io.os, "replace", original_replace)
    edit(store, directory, 100)
    doc = store.load_document(directory.name)
    assert doc.revision == 101 and doc.base_revision == 1


def test_total_state_cap_rejection_publishes_nothing_even_with_ack(tmp_path):
    directory, store = session(tmp_path)
    doc = store.load_document(directory.name)
    edits = [
        RecordingEntryEdit(f"note-{n}", text="z" * (64 * 1024), entry_type="note")
        for n in range(170)
    ]
    with pytest.raises(DocumentCapacityError):
        store.apply_edits(
            directory.name,
            mutation_id="over-total",
            edits=edits,
            acknowledge_nonundoable=True,
            **guards(doc),
        )
    assert not (directory / "recording_document.json").exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("base_revision", True),
        ("history_checkpoint", []),
        ("horizon_shortened", 1),
        (
            "history",
            [
                {
                    "revision": 1,
                    "timestamp": 1,
                    "mutation_id": "bad",
                    "action": "edit",
                    "details": {"delta": []},
                }
            ],
        ),
    ],
)
def test_recognized_v2_corruption_rejected(tmp_path, field, value):
    directory, store = session(tmp_path)
    edit(store, directory, 0)
    path = directory / "recording_document.json"
    data = json.loads(path.read_bytes())
    data[field] = value
    path.write_text(json.dumps(data))
    with pytest.raises(DocumentCorruptError):
        store.load_document(directory.name)


def test_forced_small_budget_compacts_with_actual_undo_bounds(tmp_path):
    directory, store = session(tmp_path, budget=4096)
    for number in range(25):
        edit(store, directory, number, f"{number}:" + "x" * 200)
    doc = store.load_document(directory.name)
    assert len(doc.history) < 100 and doc.base_revision > 0
    assert doc.horizon_shortened and history_bytes(doc.history) <= 4096
    first = doc.history[0]
    bad = replace(
        first,
        details={
            "delta": {
                "bad": {
                    "text": {
                        "before_present": True,
                        "before": "invented",
                        "after_present": True,
                        "after": "new",
                    }
                }
            }
        },
    )
    data = json.loads((directory / "recording_document.json").read_bytes())
    data["history"][0] = bad.to_storage_dict()
    with pytest.raises(DocumentCorruptError, match="before-state"):
        parse_sidecar_data(encoded(data))
