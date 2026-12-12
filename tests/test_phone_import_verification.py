"""Bounded and fail-closed verification for phone import operations."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow import recording_document_io
from scarecrow.phone_import_verification import PhoneImportIndexSnapshot
from scarecrow.recording_document import DocumentConflictError
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session import phone_import_processing as processing
from scarecrow.session import phone_import_reconciliation as reconciliation
from tests.test_ios_mac_saved_recording import FIXTURE

PAIR_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_imports(
    root: Path, count: int, *, completed: bool
) -> list[tuple[Path, dict]]:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    audio = base64.b64decode(fixture["audio_base64"])
    events = fixture["events_jsonl"].encode()
    manifest_source = json.loads(fixture["manifest_json"])
    receipt_source = json.loads(fixture["receipt_json"])
    records = []
    index: dict[str, dict] = {}

    for number in range(count):
        directory_name = f"session_snapshot_{number:02d}"
        session_id = f"fictional-snapshot-{number:02d}"
        session = root / directory_name
        session.mkdir()

        manifest = {**manifest_source, "session_id": session_id}
        manifest_identity = {
            field: manifest[field]
            for field in (
                "v",
                "session_id",
                "chunk_sha256",
                "chunk_bytes",
                "events_sha256",
                "events_bytes",
                "sample_rate",
                "channel_count",
                "pcm_encoding",
                "created_at",
            )
        }
        manifest_digest = _sha(
            json.dumps(
                manifest_identity, sort_keys=True, separators=(",", ":")
            ).encode()
        )
        receipt = {
            **receipt_source,
            "session_id": session_id,
            "manifest_digest": manifest_digest,
        }
        receipt_bytes = json.dumps(
            receipt, sort_keys=True, separators=(",", ":")
        ).encode()
        transcript_rows = [
            json.loads(line)
            for line in fixture["transcript_jsonl"].splitlines()
            if line.strip()
        ]
        transcript_rows[0]["session_dir"] = directory_name
        transcript = b"".join(
            json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n"
            for row in transcript_rows
        )
        for filename, content in (
            ("audio.wav", audio),
            ("iphone_events.jsonl", events),
            ("transcript.jsonl", transcript),
            ("phone_import.json", receipt_bytes),
        ):
            (session / filename).write_bytes(content)

        receipt_digest = _sha(receipt_bytes)
        admission = {
            "v": 1,
            "pair_id": PAIR_ID,
            "session_id": session_id,
            "manifest_digest": manifest_digest,
            "receipt_sha256": receipt_digest,
            "directory": directory_name,
            "intent_id": session_id,
            "intent_digest": receipt_digest,
            "bound_at": "2026-01-02T03:04:05Z",
            "state": "completed" if completed else "bound",
            "defer_reason": None,
        }
        (session / processing.ADMISSION_FILENAME).write_text(
            json.dumps(admission, sort_keys=True), encoding="utf-8"
        )
        index[session_id] = {
            "directory": directory_name,
            "manifest_digest": manifest_digest,
            "audio_bytes": len(audio),
            "audio_sha256": _sha(audio),
            "events_bytes": len(events),
            "events_sha256": _sha(events),
        }
        if completed:
            processing.record_completion(session, admission)
        records.append((session, admission))

    (root / ".native-import-index.json").write_text(
        json.dumps(index, sort_keys=True), encoding="utf-8"
    )
    return records


@pytest.mark.parametrize("count", [1, 10])
def test_reconcile_keeps_index_reads_and_decodes_constant_for_completed_rows(
    tmp_path, monkeypatch, count
):
    records = _write_imports(tmp_path, count, completed=True)
    store = RecordingDocumentStore(tmp_path)
    runtime = SimpleNamespace(document_store=store)
    warm = reconciliation.reconcile_phone_imports(runtime)
    assert warm["completed"] == count

    index_reads = 0
    index_decodes = 0
    original_read = recording_document_io._read_file_safe
    original_json_loads = json.loads
    index_bytes = (tmp_path / ".native-import-index.json").read_bytes()
    index_text = index_bytes.decode("utf-8")

    def count_index_read(path, max_bytes=recording_document_io.MAX_DOCUMENT_BYTES):
        nonlocal index_reads
        if Path(path).name == ".native-import-index.json":
            index_reads += 1
        return original_read(path, max_bytes)

    def count_index_decode(raw, *args, **kwargs):
        nonlocal index_decodes
        if raw in (index_bytes, index_text):
            index_decodes += 1
        return original_json_loads(raw, *args, **kwargs)

    monkeypatch.setattr(recording_document_io, "_read_file_safe", count_index_read)
    monkeypatch.setattr(json, "loads", count_index_decode)
    audio_inodes = {(session / "audio.wav").stat().st_ino for session, _ in records}
    audio_bytes_hashed = 0
    original_os_read = os.read

    def count_audio_hash_reads(fd, size):
        nonlocal audio_bytes_hashed
        data = original_os_read(fd, size)
        if os.fstat(fd).st_ino in audio_inodes:
            audio_bytes_hashed += len(data)
        return data

    monkeypatch.setattr(recording_document_io.os, "read", count_audio_hash_reads)
    result = reconciliation.reconcile_phone_imports(runtime)

    assert result["completed"] == count
    assert index_reads == 2
    assert index_decodes == 1
    assert audio_bytes_hashed == 0


def test_reconcile_preserves_processing_error_when_index_changes_during_scan(
    tmp_path, monkeypatch
):
    _write_imports(tmp_path, 1, completed=False)
    store = RecordingDocumentStore(tmp_path)
    runtime = SimpleNamespace(document_store=store)
    index_path = tmp_path / ".native-import-index.json"
    before = index_path.stat()
    original = index_path.read_bytes()

    def fail_after_index_change(*_args, **_kwargs):
        changed = original.replace(b"fictional-snapshot-00", b"fictional-snapshot-01")
        assert changed != original and len(changed) == len(original)
        index_path.write_bytes(changed)
        os.utime(index_path, ns=(before.st_atime_ns, before.st_mtime_ns))
        raise RuntimeError("primary processing failure")

    monkeypatch.setattr(reconciliation, "admit_phone_import", fail_after_index_change)
    with pytest.raises(RuntimeError, match="primary processing failure"):
        reconciliation.reconcile_phone_imports(runtime)
    assert not store._import_cache.proofs


def test_status_hold_and_busy_retry_reuse_verified_audio_hashes(tmp_path, monkeypatch):
    session, _ = _write_imports(tmp_path, 1, completed=False)[0]
    store = RecordingDocumentStore(tmp_path)
    admission = processing.validate_phone_admission(
        tmp_path,
        directory_name=session.name,
        verification_cache=store._import_cache,
    )["admission"]
    runtime = SimpleNamespace(
        document_store=store,
        hold_imported_postprocessing=lambda _directory: None,
    )
    audio_inode = (session / "audio.wav").stat().st_ino
    audio_bytes_hashed = 0
    original_os_read = os.read

    def count_audio_hash_reads(fd, size):
        nonlocal audio_bytes_hashed
        data = original_os_read(fd, size)
        if os.fstat(fd).st_ino == audio_inode:
            audio_bytes_hashed += len(data)
        return data

    monkeypatch.setattr(recording_document_io.os, "read", count_audio_hash_reads)
    status = processing.phone_import_status(
        runtime,
        directory=session.name,
        intent_id=admission["intent_id"],
        intent_digest=admission["intent_digest"],
    )
    assert status["transfer_received"] is True

    held = processing.hold_phone_import(runtime, directory=session.name)
    assert held["state"] == "held"

    from scarecrow.capture_executor import imported_postprocessing as handoff

    monkeypatch.setattr(processing, "_model_available", lambda _runtime: True)
    monkeypatch.setattr(handoff, "mark_import_for_processing", lambda *_a, **_k: None)

    def busy(*_args, **_kwargs):
        raise ValueError("The recording processor is busy")

    monkeypatch.setattr(handoff, "start_phone_imported_postprocessing", busy)
    deferred = processing.admit_phone_import(
        runtime,
        directory=session.name,
        pair_id=PAIR_ID,
        intent_id=admission["intent_id"],
        intent_digest=admission["intent_digest"],
    )
    assert deferred["defer_reason"] == "busy"
    assert audio_bytes_hashed == 0


def test_changed_index_invalidates_only_phone_proofs_with_restored_mtime(tmp_path):
    session, _ = _write_imports(tmp_path, 1, completed=False)[0]
    store = RecordingDocumentStore(tmp_path)
    snapshot = PhoneImportIndexSnapshot.read(tmp_path)
    processing.validate_phone_admission(
        tmp_path,
        directory_name=session.name,
        verification_cache=store._import_cache,
        phone_index_snapshot=snapshot,
    )
    assert store._import_cache.proofs
    store._import_cache.audio_proofs["unrelated"] = ("retained",)

    path = tmp_path / ".native-import-index.json"
    before = path.stat()
    old = path.read_bytes()
    entry = next(iter(snapshot.entries.values()))
    changed = old.replace(entry["manifest_digest"].encode(), b"0" * 64, 1)
    assert changed != old and len(changed) == len(old)
    path.write_bytes(changed)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    with pytest.raises(DocumentConflictError, match="index changed"):
        snapshot.assert_current(store._import_cache)
    assert not store._import_cache.proofs
    assert store._import_cache.audio_proofs == {"unrelated": ("retained",)}


def test_admission_rechecks_index_before_creating_processing_marker(
    tmp_path, monkeypatch
):
    session, admission = _write_imports(tmp_path, 1, completed=False)[0]
    store = RecordingDocumentStore(tmp_path)
    snapshot = PhoneImportIndexSnapshot.read(tmp_path)
    from scarecrow.capture_executor import imported_postprocessing as handoff

    monkeypatch.setattr(processing, "_model_available", lambda _runtime: True)
    marker_calls = []
    monkeypatch.setattr(
        handoff,
        "mark_import_for_processing",
        lambda *args, **kwargs: marker_calls.append((args, kwargs)),
    )
    index_path = tmp_path / ".native-import-index.json"
    before = index_path.stat()
    raw = index_path.read_bytes()
    changed = raw.replace(admission["manifest_digest"].encode(), b"0" * 64, 1)
    assert changed != raw and len(changed) == len(raw)
    index_path.write_bytes(changed)
    os.utime(index_path, ns=(before.st_atime_ns, before.st_mtime_ns))

    runtime = SimpleNamespace(document_store=store)
    with pytest.raises(DocumentConflictError, match="index changed"):
        processing.admit_phone_import(
            runtime,
            directory=session.name,
            pair_id=PAIR_ID,
            intent_id=admission["intent_id"],
            intent_digest=admission["intent_digest"],
            phone_index_snapshot=snapshot,
        )
    assert marker_calls == []
    assert not (session / ".active").exists()
    assert not store._import_cache.proofs


def test_direct_busy_retry_checks_index_before_return_when_state_is_unchanged(
    tmp_path, monkeypatch
):
    session, admission = _write_imports(tmp_path, 1, completed=False)[0]
    store = RecordingDocumentStore(tmp_path)
    processing.validate_phone_admission(
        tmp_path,
        directory_name=session.name,
        verification_cache=store._import_cache,
    )
    processing.persist_admission_state(
        session, admission, state="deferred", defer_reason="busy"
    )
    runtime = SimpleNamespace(document_store=store)
    marker = {
        "origin": processing.ORIGIN,
        "phase": "processing",
        "import_held": False,
    }
    monkeypatch.setattr(processing, "_model_available", lambda _runtime: True)
    monkeypatch.setattr(processing, "read_active_marker", lambda _directory: marker)

    from scarecrow.capture_executor import imported_postprocessing as handoff

    def tamper_then_busy(*_args, **_kwargs):
        index_path = tmp_path / ".native-import-index.json"
        before = index_path.stat()
        raw = index_path.read_bytes()
        changed = raw.replace(admission["manifest_digest"].encode(), b"0" * 64, 1)
        index_path.write_bytes(changed)
        os.utime(index_path, ns=(before.st_atime_ns, before.st_mtime_ns))
        raise ValueError("The recording processor is busy")

    monkeypatch.setattr(
        handoff, "start_phone_imported_postprocessing", tamper_then_busy
    )
    with pytest.raises(DocumentConflictError, match="index changed"):
        processing.admit_phone_import(
            runtime,
            directory=session.name,
            pair_id=PAIR_ID,
            intent_id=admission["intent_id"],
            intent_digest=admission["intent_digest"],
        )
    assert not store._import_cache.proofs


def test_reconcile_defers_a_held_race_and_admits_the_next_unheld_row(
    tmp_path, monkeypatch
):
    records = _write_imports(tmp_path, 2, completed=False)
    held_session = records[0][0]
    next_session, _next_admission = records[1]
    store = RecordingDocumentStore(tmp_path)
    runtime = SimpleNamespace(document_store=store)

    from scarecrow.capture_executor import imported_postprocessing as handoff

    def raced_marker(directory):
        if Path(directory).name == held_session.name:
            return {
                "origin": processing.ORIGIN,
                "import_held": True,
                "phase": "held",
            }
        return None

    def start(_runtime, directory, **_kwargs):
        if directory == held_session.name:
            raise ValueError("Import processing is held")
        return True

    monkeypatch.setattr(processing, "_model_available", lambda _runtime: True)
    monkeypatch.setattr(processing, "read_active_marker", raced_marker)
    monkeypatch.setattr(handoff, "mark_import_for_processing", lambda *_a, **_k: None)
    monkeypatch.setattr(handoff, "start_phone_imported_postprocessing", start)

    result = reconciliation.reconcile_phone_imports(runtime)

    assert result["deferred"] == 1
    assert result["admitted"] == 1
    assert result["results"][0]["directory"] == held_session.name
    assert result["results"][0]["held"] is True
    assert result["results"][1]["directory"] == next_session.name


@pytest.mark.parametrize("count", [1, 10])
def test_warm_busy_reconciliation_skips_unchanged_state_writes_and_index_checks(
    tmp_path, monkeypatch, count
):
    _write_imports(tmp_path, count, completed=False)
    store = RecordingDocumentStore(tmp_path)
    runtime = SimpleNamespace(document_store=store)
    marker = {
        "origin": processing.ORIGIN,
        "phase": "processing",
        "import_held": False,
    }

    from scarecrow.capture_executor import imported_postprocessing as handoff

    monkeypatch.setattr(processing, "_model_available", lambda _runtime: True)
    monkeypatch.setattr(processing, "read_active_marker", lambda _directory: marker)
    monkeypatch.setattr(reconciliation, "read_active_marker", lambda _directory: marker)

    def busy(*_args, **_kwargs):
        raise ValueError("The recording processor is busy")

    monkeypatch.setattr(handoff, "start_phone_imported_postprocessing", busy)
    first = reconciliation.reconcile_phone_imports(runtime)
    assert first["deferred"] == count

    index_reads = 0
    index_decodes = 0
    admission_writes = 0
    original_read = recording_document_io._read_file_safe
    original_json_loads = json.loads
    original_write = processing._write_json
    index_bytes = (tmp_path / ".native-import-index.json").read_bytes()
    index_text = index_bytes.decode("utf-8")

    def count_index_read(path, max_bytes=recording_document_io.MAX_DOCUMENT_BYTES):
        nonlocal index_reads
        if Path(path).name == ".native-import-index.json":
            index_reads += 1
        return original_read(path, max_bytes)

    def count_index_decode(raw, *args, **kwargs):
        nonlocal index_decodes
        if raw in (index_bytes, index_text):
            index_decodes += 1
        return original_json_loads(raw, *args, **kwargs)

    def count_admission_write(path, payload):
        nonlocal admission_writes
        if Path(path).name == processing.ADMISSION_FILENAME:
            admission_writes += 1
        return original_write(path, payload)

    monkeypatch.setattr(recording_document_io, "_read_file_safe", count_index_read)
    monkeypatch.setattr(json, "loads", count_index_decode)
    monkeypatch.setattr(processing, "_write_json", count_admission_write)
    repeated = reconciliation.reconcile_phone_imports(runtime)

    assert repeated["deferred"] == count
    assert index_reads == 2
    assert index_decodes == 1
    assert admission_writes == 0
