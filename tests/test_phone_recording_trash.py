"""Receipt-bound Trash admission and recovery for synthetic phone imports."""

import hashlib
import json
import uuid

import pytest

from scarecrow.native_runtime.recording_trash import (
    TOKEN_FILE,
    RootTrashLedger,
    source_identity,
)
from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentReadOnlyError,
    DocumentValidationError,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from tests.test_recording_trash_admission import begin, journal, prepare, result
from tests.test_trash_tombstones import phone_recording


def test_phone_tombstone_retains_exact_receipt_through_ledger(tmp_path):
    root, address, _package, original = phone_recording(tmp_path)
    store = RecordingDocumentStore(root)
    ledger = RootTrashLedger(root, store=store)
    record = prepare(ledger, root / address)
    retained = ledger.read(address)["phone_receipt"]
    assert retained["receipt_sha256"] == hashlib.sha256(original).hexdigest()
    with pytest.raises(DocumentReadOnlyError):
        store.load_document(address)
    assert ledger.read(address)["state"] == record["state"]
    store.close()


def test_verified_phone_import_without_transcript_trashes_and_restores_exact_assets(
    tmp_path,
):
    root, address, _package, receipt = phone_recording(tmp_path)
    directory = root / address
    (directory / "transcript.jsonl").unlink()
    marker = {
        "owner": "local-capture",
        "origin": "phone-import",
        "pid": 2**22 + 7,
        "create_time": 1.0,
        "start": "2026-11-25T12:00:00",
        "phase": "summarize",
    }
    marker_bytes = json.dumps(marker, sort_keys=True).encode()
    (directory / ".active").write_bytes(marker_bytes)
    store = RecordingDocumentStore(root)
    ledger = RootTrashLedger(root, store=store)
    receipt_digest = hashlib.sha256(receipt).hexdigest()
    document = store.load_document(address)

    assert document.source_sha256 == receipt_digest
    assert document.entries == []
    assert not document.has_conflict
    assert document.is_read_only
    assert document.conflict_reason == "phone import transcript is not available"
    with pytest.raises(DocumentReadOnlyError, match="phone import transcript"):
        store.apply_edits(
            address,
            edits=[],
            mutation_id="receipt-only-edit",
            expected_revision=document.revision,
            expected_source_sha256=document.source_sha256,
        )

    record = prepare(
        ledger,
        directory,
        expected_source_sha256=receipt_digest,
        phone_import_receipt_sha256=receipt_digest,
    )

    assert record["state"] == "prepared"
    assert record["phone_import_receipt_sha256"] == receipt_digest
    assert ledger.read(address)["phone_receipt"]["receipt_sha256"] == receipt_digest
    begin(ledger, record)
    destination = tmp_path / ".synthetic-trash"
    directory.rename(destination)
    assert result(ledger, record, "trashed", destination)["state"] == "trashed"
    assert (destination / "audio.wav").read_bytes() == b"RIFF-closed-phone-audio"
    assert (destination / "phone_import.json").read_bytes() == receipt
    assert (destination / ".active").read_bytes() == marker_bytes

    restoring = ledger.reconcile(
        intent_id=record["intent_id"],
        action="prepare_restore",
        location=str(destination),
    )
    destination.rename(directory)
    journal(ledger, restoring, "restored", directory)
    restored = ledger.reconcile(
        intent_id=record["intent_id"],
        action="restore_result",
        restore_ticket=restoring["restore_ticket"],
        native_result_persisted=True,
        outcome="restored",
    )

    assert restored["state"] == "restored"
    assert (directory / "audio.wav").read_bytes() == b"RIFF-closed-phone-audio"
    assert (directory / "iphone_events.jsonl").read_bytes()
    assert (directory / "phone_import.json").read_bytes() == receipt
    assert (directory / ".active").read_bytes() == marker_bytes
    assert store.load_document(address).source_sha256 == receipt_digest
    store.close()


def test_receipt_only_source_identity_requires_and_binds_receipt(tmp_path):
    root, address, _package, receipt = phone_recording(tmp_path)
    directory = root / address
    (directory / "transcript.jsonl").unlink()
    receipt_digest = hashlib.sha256(receipt).hexdigest()

    assert source_identity(
        directory,
        require_transcript=False,
        expected_phone_import_receipt_sha256=receipt_digest,
    )[0]
    with pytest.raises(DocumentConflictError, match="receipt digest changed"):
        source_identity(
            directory,
            require_transcript=False,
            expected_phone_import_receipt_sha256="0" * 64,
        )

    (directory / "phone_import.json").unlink()
    with pytest.raises(DocumentValidationError, match="receipt missing"):
        source_identity(directory, require_transcript=False)


def test_wrong_phone_receipt_digest_never_grants_movement_ticket(tmp_path):
    root, address, _package, receipt = phone_recording(tmp_path)
    directory = root / address
    (directory / "transcript.jsonl").unlink()
    info = directory.stat()
    ledger = RootTrashLedger(root, store=RecordingDocumentStore(root))

    with pytest.raises(DocumentConflictError, match="receipt digest changed"):
        ledger.prepare(
            address=address,
            intent_id=str(uuid.uuid4()),
            native_handles_drained=True,
            bookmark="c3ludGhldGlj",
            resource_identity=f"{info.st_dev}:{info.st_ino}",
            expected_source_sha256="0" * 64,
            phone_import_receipt_sha256="0" * 64,
        )

    failed = ledger.read(address)
    assert failed["state"] == "failed"
    assert "movement_ticket" not in failed
    assert not (directory / TOKEN_FILE).exists()
    assert (directory / "phone_import.json").read_bytes() == receipt
    assert (directory / "audio.wav").read_bytes() == b"RIFF-closed-phone-audio"


def test_receipt_change_after_admission_blocks_movement(tmp_path):
    root, address, _package, receipt = phone_recording(tmp_path)
    directory = root / address
    (directory / "transcript.jsonl").unlink()
    receipt_digest = hashlib.sha256(receipt).hexdigest()
    ledger = RootTrashLedger(root, store=RecordingDocumentStore(root))
    record = prepare(
        ledger,
        directory,
        expected_source_sha256=receipt_digest,
        phone_import_receipt_sha256=receipt_digest,
    )
    (directory / "phone_import.json").write_bytes(b"changed synthetic receipt")

    with pytest.raises(DocumentConflictError, match="receipt digest changed"):
        ledger.move(
            intent_id=record["intent_id"],
            movement_ticket=record["movement_ticket"],
        )

    assert ledger.read(address)["state"] == "prepared"
    assert (directory / "audio.wav").read_bytes() == b"RIFF-closed-phone-audio"


def test_corrupt_receipt_allows_only_confirmed_unticketed_cancel(tmp_path):
    root, address, _package, receipt = phone_recording(tmp_path)
    directory = root / address
    (directory / "transcript.jsonl").unlink()
    receipt_digest = hashlib.sha256(receipt).hexdigest()
    store = RecordingDocumentStore(root)
    ledger = RootTrashLedger(root, store=store)
    store.trash_drain = lambda _address: (_ for _ in ()).throw(
        KeyboardInterrupt("synthetic admission interruption")
    )
    info = directory.stat()
    with pytest.raises(KeyboardInterrupt):
        ledger.prepare(
            address=address,
            intent_id=str(uuid.uuid4()),
            native_handles_drained=True,
            bookmark="c3ludGhldGlj",
            resource_identity=f"{info.st_dev}:{info.st_ino}",
            expected_source_sha256=receipt_digest,
            phone_import_receipt_sha256=receipt_digest,
        )

    interrupted = ledger.read(address)
    assert interrupted["state"] == "preparing"
    assert "movement_ticket" not in interrupted
    (directory / "phone_import.json").write_bytes(b"corrupted synthetic receipt")
    assert (
        ledger.reconcile(
            intent_id=interrupted["intent_id"],
            action="cancel_prepare",
            confirmed=True,
        )["state"]
        == "cancelled"
    )
    assert (directory / "audio.wav").read_bytes() == b"RIFF-closed-phone-audio"
    assert not (directory / TOKEN_FILE).exists()
    store.close()
