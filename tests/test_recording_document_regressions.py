"""Causal durable-document review regressions with canonical synthetic artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from scarecrow import recording_document_io as document_io
from scarecrow import recording_document_mutations as mutations
from scarecrow.native_bridge.framing import BRIDGE_PROTOCOL, encode_frame
from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentCorruptError,
    DocumentNotFoundError,
    DocumentValidationError,
    RecordingEntryEdit,
    budget_document_response_payload,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.runtime_protocol import RuntimeResponse, RuntimeState


def _session(root: Path, count: int = 4) -> tuple[Path, RecordingDocumentStore]:
    session = root / "original"
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        "".join(
            json.dumps({"type": "transcript", "text": f"row {index}", "elapsed": index})
            + "\n"
            for index in range(count)
        )
    )
    (session / "audio.wav").write_bytes(b"RIFFsynthetic audio")
    return session, RecordingDocumentStore(root)


def _guards(doc) -> dict:
    return {
        "expected_revision": doc.revision,
        "expected_source_sha256": doc.source_sha256,
    }


def test_large_local_history_remains_bounded_on_wire_and_undoable(tmp_path):
    session, store = _session(tmp_path)
    base = store.load_document(session.name)
    store.apply_edits(
        session.name,
        mutation_id="large",
        **_guards(base),
        edits=[
            RecordingEntryEdit(
                e.entry_id, expected_digest=e.source_digest, text="x" * 40_960
            )
            for e in base.entries
        ],
    )
    assert (session / "recording_document.json").stat().st_size > 262_144
    restarted = RecordingDocumentStore(tmp_path)
    doc = restarted.load_document(session.name)
    assert len(json.dumps(doc.history[0].to_dict())) < 512
    assert doc.history[0].details["delta"]
    assert "snapshot" not in doc.history[0].details
    cursor, histories, entries = 0, [], []
    while True:
        payload = budget_document_response_payload(
            doc, cursor, 120_000, "req", "recording_document", "idle"
        )
        response = RuntimeResponse(
            request_id="req",
            ok=True,
            state=RuntimeState.IDLE,
            command="recording_document",
            payload=payload,
        )
        assert (
            len(encode_frame({"protocol": BRIDGE_PROTOCOL, **response.to_message()}))
            <= 120_000
        )
        histories.extend(payload["history"])
        entries.extend(payload["entries"])
        if not payload["has_more"]:
            break
        assert payload["next_cursor"] > cursor
        cursor = payload["next_cursor"]
    assert histories == [doc.history[0].to_dict()]
    assert all("details" not in row for row in histories)
    assert len(entries) == 4
    restarted.undo(session.name, mutation_id="undo", **_guards(doc))
    assert [e.text for e in restarted.load_document(session.name).entries] == [
        e.text for e in base.entries
    ]


def test_note_type_rejection_metadata_merge_and_utc_creation(tmp_path, monkeypatch):
    session, store = _session(tmp_path)
    utc = time.struct_time((2026, 10, 2, 13, 0, 0, 4, 275, 0))
    monkeypatch.setattr(mutations.time, "gmtime", lambda: utc)
    base = store.load_document(session.name)
    note = RecordingEntryEdit(
        "task",
        text="todo",
        entry_type="note",
        tag="TASK",
        source="human",
        elapsed=7,
        speaker="Dave",
    )
    store.apply_edits(session.name, mutation_id="note", **_guards(base), edits=[note])
    doc = store.load_document(session.name)
    original = doc.entries[-1]
    assert original.timestamp == "2026-10-02T13:00:00Z"
    sidecar = session / "recording_document.json"
    before = sidecar.read_bytes()
    with pytest.raises(DocumentValidationError, match="only explicit notes"):
        store.apply_edits(
            session.name,
            mutation_id="badtype",
            **_guards(doc),
            edits=[
                RecordingEntryEdit(
                    "task", expected_digest="", text="bad", entry_type="transcript"
                )
            ],
        )
    assert sidecar.read_bytes() == before
    store.apply_edits(
        session.name,
        mutation_id="text",
        **_guards(doc),
        edits=[RecordingEntryEdit("task", expected_digest="", text="finished")],
    )
    edited = store.load_document(session.name).entries[-1]
    assert edited.text == "finished"
    for name in ("tag", "source", "elapsed", "timestamp", "speaker"):
        assert getattr(edited, name) == getattr(original, name)
    invalid = json.loads(sidecar.read_bytes())
    invalid["corrections"]["task"]["entry_type"] = "transcript"
    before = sidecar.read_bytes()
    with pytest.raises(DocumentCorruptError):
        store._commit(session, invalid)
    assert sidecar.read_bytes() == before


def test_portable_sidecar_receipt_history_and_undo_keep_source_identity(tmp_path):
    session, store = _session(tmp_path)
    base = store.load_document(session.name)
    edit = RecordingEntryEdit(
        base.entries[0].entry_id,
        expected_digest=base.entries[0].source_digest,
        text="corrected",
    )
    store.apply_edits(session.name, mutation_id="one", **_guards(base), edits=[edit])
    renamed = session.with_name("renamed")
    session.rename(renamed)
    with pytest.raises(DocumentNotFoundError):
        store.load_document("original")
    restarted = RecordingDocumentStore(tmp_path)
    doc = restarted.load_document("renamed")
    assert doc.entries[0].text == "corrected" and len(doc.history) == 1
    assert doc.receipts[0].session_id == "renamed"
    receipt = restarted.apply_edits(
        "renamed", mutation_id="one", edits=[edit], **_guards(base)
    )
    assert receipt.session_id == "renamed" and receipt.revision == 1
    restarted.undo("renamed", mutation_id="undo", **_guards(doc))
    assert restarted.load_document("renamed").entries[0].text == base.entries[0].text
    (renamed / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": "different"}) + "\n"
    )
    changed = restarted.load_document("renamed")
    assert changed.has_conflict and changed.is_read_only
    with pytest.raises(DocumentConflictError):
        changed.get_corrected_transcript_text()


@pytest.mark.parametrize(
    "missing", ["expected_revision", "expected_source_sha256", "expected_digest"]
)
def test_missing_edit_guard_cannot_publish(tmp_path, missing):
    session, store = _session(tmp_path)
    doc = store.load_document(session.name)
    guards = _guards(doc)
    edit = {
        "entry_id": doc.entries[0].entry_id,
        "expected_digest": doc.entries[0].source_digest,
        "text": "bad",
    }
    (edit if missing == "expected_digest" else guards).pop(missing)
    with pytest.raises((DocumentValidationError, DocumentConflictError)):
        store.apply_edits(session.name, mutation_id="missing", edits=[edit], **guards)
    assert not (session / "recording_document.json").exists()


def test_undo_source_guards_and_receipt_first_retry(tmp_path):
    session, store = _session(tmp_path)
    doc = store.load_document(session.name)
    edit = RecordingEntryEdit(
        doc.entries[0].entry_id,
        expected_digest=doc.entries[0].source_digest,
        text="saved",
    )
    receipt = store.apply_edits(
        session.name, mutation_id="one", edits=[edit], **_guards(doc)
    )
    assert (
        store.apply_edits(session.name, mutation_id="one", edits=[edit], **_guards(doc))
        == receipt
    )
    sidecar = session / "recording_document.json"
    before = sidecar.read_bytes()
    for guard in (
        {"expected_revision": 1},
        {"expected_revision": 1, "expected_source_sha256": "0" * 64},
    ):
        with pytest.raises((DocumentValidationError, DocumentConflictError)):
            store.undo(session.name, mutation_id="badundo", **guard)
        assert sidecar.read_bytes() == before


def _import_proof(root, session):
    """Use the real native importer receipt/index serialization keys."""
    (session / "iphone_events.jsonl").write_bytes(b"")
    audio = (session / "audio.wav").read_bytes()
    digest = hashlib.sha256(audio).hexdigest()
    manifest = "a" * 64
    receipt = {
        "v": 1,
        "status": "imported",
        "session_id": "phone-id",
        "manifest_digest": manifest,
        "audio_byte_count": len(audio),
        "audio_sha256": digest,
    }
    index = {
        "phone-id": {
            "directory": session.name,
            "manifest_digest": manifest,
            "audio_bytes": len(audio),
            "audio_sha256": digest,
            "events_bytes": None,
            "events_sha256": None,
        }
    }
    (session / "phone_import.json").write_text(json.dumps(receipt))
    (root / ".native-import-index.json").write_text(json.dumps(index))


@pytest.mark.parametrize(
    "dependency",
    [
        "audio.wav",
        "iphone_events.jsonl",
        "phone_import.json",
        ".native-import-index.json",
        "transcript.jsonl",
    ],
)
def test_verified_import_cache_reuses_then_invalidates_each_dependency(
    tmp_path, monkeypatch, dependency
):
    session, store = _session(tmp_path)
    _import_proof(tmp_path, session)
    audio_inode = (session / "audio.wav").stat().st_ino
    original_read, reads = os.read, []

    def counted_read(fd, count):
        if os.fstat(fd).st_ino == audio_inode:
            reads.append(count)
        return original_read(fd, count)

    monkeypatch.setattr(document_io.os, "read", counted_read)
    assert not store.load_document(session.name).is_read_only
    assert reads
    reads.clear()
    assert not store.load_document(session.name).is_read_only
    assert reads == []
    target = (
        tmp_path / dependency if dependency.startswith(".") else session / dependency
    )
    before = target.stat()
    if dependency == "transcript.jsonl":
        target.write_bytes(target.read_bytes().replace(b"row 0", b"row X"))
    elif dependency == "audio.wav":
        target.write_bytes(b"X" + target.read_bytes()[1:])
    else:
        target.write_bytes(b"bad")
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    result = store.load_document(session.name)
    if dependency == "transcript.jsonl":
        assert not result.is_read_only and reads
    else:
        assert result.is_read_only
        assert not store._import_cache.proofs
    assert len(store._import_cache.proofs) <= 64


def test_import_cache_detects_change_during_hash_and_bounds_cardinality(
    tmp_path, monkeypatch
):
    session, _ = _session(tmp_path)
    _import_proof(tmp_path, session)
    cache = document_io.ImportVerificationCache(capacity=1)
    audio = session / "audio.wav"
    inode, original_read = audio.stat().st_ino, os.read

    def changing_read(fd, count):
        data = original_read(fd, count)
        if data and os.fstat(fd).st_ino == inode:
            audio.write_bytes(b"X" + audio.read_bytes()[1:])
        return data

    monkeypatch.setattr(document_io.os, "read", changing_read)
    with pytest.raises(DocumentValidationError, match="changed during verification"):
        document_io.verify_import_provenance(tmp_path, session, cache)
    assert not cache.proofs
    monkeypatch.setattr(document_io.os, "read", original_read)
    _import_proof(tmp_path, session)
    document_io.verify_import_provenance(tmp_path, session, cache)
    second = tmp_path / "second"
    second.mkdir()
    for filename in ("transcript.jsonl", "audio.wav"):
        (second / filename).write_bytes((session / filename).read_bytes())
    _import_proof(tmp_path, second)
    document_io.verify_import_provenance(tmp_path, second, cache)
    assert list(cache.proofs) == [str(second)]


def _two_undo_edits(root):
    session, store = _session(root, count=1)
    for index in range(2):
        doc = store.load_document(session.name)
        entry = doc.entries[0]
        store.apply_edits(
            session.name,
            mutation_id=f"edit-{index}",
            edits=[
                RecordingEntryEdit(
                    entry.entry_id,
                    text=f"edit {index}",
                    expected_digest=entry.source_digest,
                )
            ],
            **_guards(doc),
        )
    return session, store, store.load_document(session.name)


def test_undo_intent_changed_target_cannot_reuse_success(tmp_path):
    session, store, doc = _two_undo_edits(tmp_path)
    original = (session / "transcript.jsonl").read_bytes()
    store.undo(session.name, mutation_id="undo", target_revision=0, **_guards(doc))
    sidecar = session / "recording_document.json"
    before = sidecar.read_bytes()
    with pytest.raises(DocumentConflictError, match="collision"):
        store.undo(session.name, mutation_id="undo", target_revision=1, **_guards(doc))
    assert sidecar.read_bytes() == before
    result = store.load_document(session.name)
    assert result.revision == 3 and result.entries[0].text == "row 0"
    assert result.history[-1].reverted_revision == 0
    assert (session / "transcript.jsonl").read_bytes() == original


def test_undo_intent_exact_retry_after_restart_later_revision_and_rename(tmp_path):
    session, store, doc = _two_undo_edits(tmp_path)
    receipt = store.undo(session.name, mutation_id="undo", **_guards(doc))
    assert receipt.request_digest is not None and len(receipt.request_digest) == 64
    changed = store.load_document(session.name)
    entry = changed.entries[0]
    store.apply_edits(
        session.name,
        mutation_id="later",
        **_guards(changed),
        edits=[
            RecordingEntryEdit(
                entry.entry_id, text="later", expected_digest=entry.source_digest
            )
        ],
    )
    renamed = session.with_name("renamed")
    session.rename(renamed)
    restarted = RecordingDocumentStore(tmp_path)
    sidecar = renamed / "recording_document.json"
    before = sidecar.read_bytes()
    for target in (None, doc.revision - 1):
        duplicate = restarted.undo(
            renamed.name, mutation_id="undo", target_revision=target, **_guards(doc)
        )
        assert duplicate.to_dict() == {**receipt.to_dict(), "session_id": renamed.name}
        assert sidecar.read_bytes() == before
    assert restarted.load_document(renamed.name).revision == 4
    assert restarted.load_document(renamed.name).entries[0].text == "later"


@pytest.mark.parametrize(
    "changed",
    [
        {"expected_source_sha256": "0" * 64},
        {"expected_revision": 1},
        {"acknowledge_nonundoable": True},
    ],
)
def test_undo_intent_changed_guards_or_ack_conflict(tmp_path, changed):
    session, store, doc = _two_undo_edits(tmp_path)
    store.undo(session.name, mutation_id="undo", target_revision=0, **_guards(doc))
    sidecar = session / "recording_document.json"
    before = sidecar.read_bytes()
    with pytest.raises(DocumentConflictError, match="collision"):
        store.undo(
            session.name,
            mutation_id="undo",
            target_revision=0,
            **{**_guards(doc), **changed},
        )
    assert sidecar.read_bytes() == before


@pytest.mark.parametrize(
    "changed",
    [
        {"expected_revision": None},
        {"expected_revision": True},
        {"expected_revision": -1},
        {"expected_source_sha256": None},
        {"expected_source_sha256": "not-a-hash"},
        {"expected_source_sha256": "A" * 64},
        {"target_revision": True},
        {"target_revision": -1},
        {"target_revision": 2},
        {"target_revision": "0"},
        {"acknowledge_nonundoable": 1},
    ],
)
@pytest.mark.parametrize("retry", [False, True])
def test_undo_intent_invalid_inputs_preserve_bytes(tmp_path, changed, retry):
    session, store, doc = _two_undo_edits(tmp_path)
    if retry:
        store.undo(session.name, mutation_id="undo", target_revision=0, **_guards(doc))
    sidecar = session / "recording_document.json"
    before = sidecar.read_bytes()
    with pytest.raises(DocumentValidationError):
        store.undo(
            session.name,
            mutation_id="undo",
            **{
                **_guards(doc),
                "target_revision": 0,
                **changed,
            },
        )
    assert sidecar.read_bytes() == before


@pytest.mark.parametrize("operation", ["edit", "undo"])
def test_undo_intent_legacy_digestless_receipts_require_resync(tmp_path, operation):
    session, store, doc = _two_undo_edits(tmp_path)
    mutation_id = "edit-1"
    if operation == "undo":
        mutation_id = "undo"
        store.undo(
            session.name, mutation_id=mutation_id, target_revision=0, **_guards(doc)
        )
    sidecar = session / "recording_document.json"
    payload = json.loads(sidecar.read_bytes())
    for receipt in payload["receipts"]:
        receipt.pop("request_digest", None)
    sidecar.write_text(json.dumps(payload))
    before = sidecar.read_bytes()
    restarted = RecordingDocumentStore(tmp_path)
    loaded = restarted.load_document(session.name)
    assert not loaded.is_read_only and loaded.history_complete
    with pytest.raises(DocumentConflictError, match=r"legacy.*resync"):
        restarted.undo(
            session.name, mutation_id=mutation_id, target_revision=0, **_guards(doc)
        )
    assert sidecar.read_bytes() == before


def test_undo_intent_cannot_retry_as_an_edit(tmp_path):
    session, store, doc = _two_undo_edits(tmp_path)
    store.undo(session.name, mutation_id="undo", target_revision=0, **_guards(doc))
    sidecar = session / "recording_document.json"
    before = sidecar.read_bytes()
    current = store.load_document(session.name)
    entry = current.entries[0]
    with pytest.raises(DocumentConflictError, match="collision"):
        store.apply_edits(
            session.name,
            mutation_id="undo",
            **_guards(current),
            edits=[
                RecordingEntryEdit(
                    entry.entry_id, text="other", expected_digest=entry.source_digest
                )
            ],
        )
    assert sidecar.read_bytes() == before


@pytest.mark.parametrize("operation", ["voice", "summary"])
def test_undo_intent_other_operation_receipts_conflict(tmp_path, operation):
    from scarecrow.recording_document_projection import project_recording_document

    session, store = _session(tmp_path, count=1)
    source = session / "transcript.jsonl"
    source.write_text(
        json.dumps(
            {
                "type": "transcript",
                "text": "base",
                "source": "sys",
                "run_id": "run",
                "segment_id": "1",
                "cluster_label": "SPEAKER_00",
                "membership_proven": True,
            }
        )
        + "\n"
    )
    doc = store.load_document(session.name)
    if operation == "voice":
        store.recording_voice_assign(
            session.name,
            mutation_id="foreign",
            run_id="run",
            segment_id="1",
            source="sys",
            cluster_label="SPEAKER_00",
            name="Owner",
            **_guards(doc),
        )
    else:
        bundle = session / "summary_versions" / "version-1"
        bundle.mkdir(parents=True)
        (bundle / "summary.md").write_text("Synthetic summary")
        (bundle / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "recording_id": session.name,
                    "version_id": "version-1",
                    "input_digest": project_recording_document(doc)["input_digest"],
                    "artifacts": {
                        "summary.md": hashlib.sha256(b"Synthetic summary").hexdigest()
                    },
                }
            )
        )
        store.select_summary_version(session.name, "version-1", 0, "foreign")
    sidecar = session / "recording_document.json"
    before = sidecar.read_bytes()
    with pytest.raises(DocumentConflictError, match="collision"):
        store.undo(
            session.name,
            mutation_id="foreign",
            target_revision=0,
            **_guards(store.load_document(session.name)),
        )
    assert sidecar.read_bytes() == before


def test_undo_intent_nonundoable_ack_and_protections(tmp_path):
    from scarecrow.recording_document import (
        DocumentReadOnlyError,
        DocumentSourceConflictError,
    )
    from scarecrow.recording_document_history import (
        NonUndoableAcknowledgementRequiredError,
    )

    session, store, doc = _two_undo_edits(tmp_path)
    sidecar = session / "recording_document.json"
    before = sidecar.read_bytes()
    constrained = RecordingDocumentStore(tmp_path, history_byte_budget=2)
    with pytest.raises(NonUndoableAcknowledgementRequiredError):
        constrained.undo(
            session.name, mutation_id="undo", target_revision=0, **_guards(doc)
        )
    assert sidecar.read_bytes() == before
    receipt = constrained.undo(
        session.name,
        mutation_id="undo",
        target_revision=0,
        acknowledge_nonundoable=True,
        **_guards(doc),
    )
    after = sidecar.read_bytes()
    assert (
        constrained.undo(
            session.name,
            mutation_id="undo",
            target_revision=0,
            acknowledge_nonundoable=True,
            **_guards(doc),
        )
        == receipt
    )
    with pytest.raises(DocumentConflictError, match="collision"):
        constrained.undo(
            session.name, mutation_id="undo", target_revision=0, **_guards(doc)
        )
    assert sidecar.read_bytes() == after
    (session / "phone_import.json").write_text("{}")
    with pytest.raises(DocumentReadOnlyError):
        store.undo(
            session.name, mutation_id="protected", target_revision=0, **_guards(doc)
        )
    assert sidecar.read_bytes() == after
    (session / "phone_import.json").unlink()
    (session / "transcript.jsonl").write_bytes(
        b'{"type":"transcript","text":"changed"}\n'
    )
    with pytest.raises(DocumentSourceConflictError):
        store.undo(
            session.name, mutation_id="source", target_revision=0, **_guards(doc)
        )
    assert sidecar.read_bytes() == after
