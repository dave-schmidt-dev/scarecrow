"""Versioned phone result pages from one verified import and original pair."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace

import pytest

from scarecrow import recording_document_io
from scarecrow.native_runtime import phone_results as phone_results_module
from scarecrow.native_runtime.phone_result_projection import labels as project_labels
from scarecrow.native_runtime.phone_results import (
    MAX_RESULT_LABELS,
    MAX_SUMMARY_BYTES,
    _content,
    build_result_page,
    read_pair_binding,
    result_response,
)
from scarecrow.native_runtime.phone_results import (
    _page as _paged_result,
)
from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentNotFoundError,
    DocumentReadOnlyError,
    DocumentValidationError,
    RecordingDocumentError,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.runtime_commands import ARCHIVE_COMMANDS, CommandName
from scarecrow.runtime_protocol import RuntimeCommand, RuntimeState
from tests.test_ios_mac_saved_recording import FIXTURE, materialize

PAIR_A = "11111111-1111-4111-8111-111111111111"
PAIR_B = "22222222-2222-4222-8222-222222222222"


def _rows(count: int = 2, *, texts: list[str] | None = None) -> list[dict]:
    rows = [
        {
            "schema_version": 1,
            "session_dir": "session_fixture_paper_crane",
            "timestamp": "2026-01-02T03:04:05Z",
            "type": "session_start",
        }
    ]
    for index in range(count):
        rows.append(
            {
                "elapsed": index + 1,
                "source": "mic",
                "text": texts[index] if texts is not None else f"Line {index}",
                "speaker": "Avery" if index == 0 else f"Speaker {index + 1}",
                "timestamp": "2026-01-02T03:04:05Z",
                "type": "transcript",
                "run_id": "run-fixture",
                "segment_id": "1",
                "cluster_label": f"SPEAKER_{index % 2:02d}",
                "membership_proven": True,
            }
        )
    rows.append({"timestamp": "2026-01-02T03:04:05Z", "type": "session_end"})
    return rows


def _archive(tmp_path, *, rows: int = 2, admission_pair: str | None = PAIR_A):
    contract = json.loads(FIXTURE.read_text(encoding="utf-8"))
    session = materialize(tmp_path, contract)
    receipt_path = session / "phone_import.json"
    receipt = json.loads(receipt_path.read_bytes())
    if rows == 2:
        source_rows = []
        for line in contract["events_jsonl"].splitlines():
            event = json.loads(line)
            if event.get("kind") == "transcript_segment":
                source_rows.append(event)
        texts = [row["text"] for row in source_rows]
        elapsed = [
            int(row["metadata"]["range_start_ms"]) // 1000 for row in source_rows
        ]
        transcript_rows = _rows(rows, texts=texts)
        for index, seconds in enumerate(elapsed):
            transcript_rows[index + 1]["elapsed"] = seconds
    else:
        events = [
            {
                "id": "start",
                "kind": "lifecycle",
                "lifecycle_event": "recording_started",
                "timestamp": "2026-01-02T03:04:05Z",
            }
        ]
        for index in range(rows):
            events.append(
                {
                    "id": f"speech-{index:05d}",
                    "kind": "transcript_segment",
                    "metadata": {
                        "capture_offset_ms": str((index + 1) * 1000),
                        "commit_sequence": str(index + 1),
                        "range_end_ms": str((index + 1) * 1000 + 500),
                        "range_start_ms": str((index + 1) * 1000),
                    },
                    "text": f"Line {index}",
                    "timestamp": "2026-01-02T03:04:05Z",
                }
            )
        events.append(
            {
                "id": "stop",
                "kind": "lifecycle",
                "lifecycle_event": "recording_stopped",
                "timestamp": "2026-01-02T03:04:05Z",
            }
        )
        transcript_rows = _rows(rows)
        events_bytes = b"".join(
            json.dumps(event, sort_keys=True, separators=(",", ":")).encode() + b"\n"
            for event in events
        )
        (session / "iphone_events.jsonl").write_bytes(events_bytes)
        manifest = json.loads(contract["manifest_json"])
        manifest["events_bytes"] = len(events_bytes)
        manifest["events_sha256"] = hashlib.sha256(events_bytes).hexdigest()
        identity = {
            "v": manifest["v"],
            "session_id": manifest["session_id"],
            "chunk_sha256": manifest["chunk_sha256"],
            "chunk_bytes": manifest["chunk_bytes"],
            "events_sha256": manifest["events_sha256"],
            "events_bytes": manifest["events_bytes"],
            "sample_rate": manifest["sample_rate"],
            "channel_count": manifest["channel_count"],
            "pcm_encoding": manifest["pcm_encoding"],
            "created_at": manifest["created_at"],
        }
        manifest_digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        receipt.update(
            events_byte_count=len(events_bytes),
            events_sha256=hashlib.sha256(events_bytes).hexdigest(),
            event_counts={
                "context": 0,
                "lifecycle": 2,
                "note": 0,
                "speaker_hint": 0,
                "task": 0,
                "transcript_segment": rows,
            },
            manifest_digest=manifest_digest,
        )
        index_path = tmp_path / ".native-import-index.json"
        index = json.loads(index_path.read_text())
        index_entry = index[receipt["session_id"]]
        index_entry.update(
            events_bytes=len(events_bytes),
            events_sha256=hashlib.sha256(events_bytes).hexdigest(),
            manifest_digest=manifest_digest,
        )
        index_path.write_text(json.dumps(index, sort_keys=True))
    (session / "transcript.jsonl").write_text(
        "\n".join(
            json.dumps(row, sort_keys=True, separators=(",", ":"))
            for row in transcript_rows
        )
        + "\n"
    )
    receipt_bytes = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    receipt_path.write_bytes(receipt_bytes)
    if admission_pair is not None:
        receipt_sha256 = hashlib.sha256(receipt_bytes).hexdigest()
        admission = {
            "v": 1,
            "pair_id": admission_pair,
            "session_id": receipt["session_id"],
            "manifest_digest": receipt["manifest_digest"],
            "receipt_sha256": receipt_sha256,
            "directory": session.name,
            "intent_id": receipt["session_id"],
            "intent_digest": receipt_sha256,
            "bound_at": "2026-01-02T03:04:05Z",
            "state": "deferred",
            "defer_reason": "model_unavailable",
            "updated_at": 1.0,
        }
        (session / "phone_processing_admission.json").write_text(
            json.dumps(admission, sort_keys=True)
        )
    return session, receipt


def _page(store, receipt, *, pair=PAIR_A, cursor=0, budget=120_000, **guards):
    return build_result_page(
        store,
        session_id=receipt["session_id"],
        pair_id=pair,
        manifest_digest=receipt["manifest_digest"],
        cursor=cursor,
        byte_budget=budget,
        **guards,
    )


def test_phone_run_ids_without_verified_mac_evidence_return_no_labels(tmp_path):
    session, receipt = _archive(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    page = _page(store, receipt)
    assert page["v"] == 1
    assert page["pair_id"] == PAIR_A
    assert page["session_id"] == receipt["session_id"]
    assert page["manifest_digest"] == receipt["manifest_digest"]
    assert page["labels"] == []
    assert page["summary_chunk"] == ""
    assert page["summary_complete"] is True
    assert page["summary_currency"] == "current"
    assert page["has_more"] is False
    assert len(page["extraction_digest"]) == 64
    assert page["label_total"] == 0
    # The original flat archive is unchanged by a read.
    before = {
        name: (session / name).read_bytes()
        for name in (
            "audio.wav",
            "iphone_events.jsonl",
            "transcript.jsonl",
            "phone_import.json",
        )
    }
    _page(store, receipt)
    assert all((session / name).read_bytes() == value for name, value in before.items())


def test_pages_stay_within_the_bridge_budget_and_reject_archive_mutation(tmp_path):
    session, receipt = _archive(tmp_path, rows=240)
    operations = [
        {
            "op": "detect",
            "op_id": f"detect-{index}",
            "entry_id": f"line_{index}",
            "speaker_id": f"ls:{index}",
            "confidence": 0.99,
        }
        for index in range(1, 241)
    ]
    (session / "speaker_ops.jsonl").write_text(
        "".join(json.dumps(op, sort_keys=True) + "\n" for op in operations)
    )
    store = RecordingDocumentStore(tmp_path)
    first = _page(store, receipt, budget=4096)
    assert first["has_more"] is True
    labels = list(first["labels"])
    cursor = first["next_cursor"]
    assert 0 < cursor < first["label_total"]
    assert len(json.dumps(first, ensure_ascii=False).encode()) <= 4096
    guards = {
        "expected_revision": first["revision"],
        "expected_source_sha256": first["source_sha256"],
    }
    while cursor is not None:
        page = _page(store, receipt, cursor=cursor, budget=4096, **guards)
        assert page["revision"] == first["revision"]
        assert page["source_sha256"] == first["source_sha256"]
        assert page["extraction_digest"] == first["extraction_digest"]
        assert len(json.dumps(page, ensure_ascii=False).encode()) <= 4096
        labels.extend(page["labels"])
        cursor = page["next_cursor"]
    assert len(labels) == first["label_total"]
    assert labels == sorted(labels)

    # Archive mutation after page 0 cannot be stitched into one snapshot.
    index = json.loads((tmp_path / ".native-import-index.json").read_text())
    transcript = (
        store.validate_address(next(iter(index.values()))["directory"])
        / "transcript.jsonl"
    )
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "elapsed": 999,
                    "source": "mic",
                    "text": "Late line",
                    "speaker": "Blake",
                    "timestamp": "2026-01-02T03:04:05Z",
                    "type": "transcript",
                }
            )
            + "\n"
        )
    with pytest.raises(DocumentConflictError):
        _page(store, receipt, cursor=first["next_cursor"], budget=4096, **guards)


def test_legacy_and_foreign_admissions_cannot_grant_results(tmp_path):
    legacy, receipt = _archive(tmp_path, admission_pair=None)
    store = RecordingDocumentStore(tmp_path)
    with pytest.raises(DocumentNotFoundError):
        _page(store, receipt)
    # A foreign pair writes its own admission over the same verified import.
    legacy_receipt = (legacy / "phone_import.json").read_bytes()
    admission = {
        "v": 1,
        "pair_id": PAIR_B,
        "session_id": receipt["session_id"],
        "manifest_digest": receipt["manifest_digest"],
        "receipt_sha256": hashlib.sha256(legacy_receipt).hexdigest(),
        "directory": legacy.name,
        "intent_id": receipt["session_id"],
        "intent_digest": hashlib.sha256(legacy_receipt).hexdigest(),
        "bound_at": "2026-01-02T03:04:05Z",
        "state": "bound",
        "defer_reason": None,
    }
    (legacy / "phone_processing_admission.json").write_text(json.dumps(admission))
    with pytest.raises(DocumentNotFoundError):
        _page(store, receipt, pair=PAIR_A)


def test_native_admission_without_python_update_fields_is_accepted(tmp_path):
    session, receipt = _archive(tmp_path)
    receipt_bytes = (session / "phone_import.json").read_bytes()
    admission_path = session / "phone_processing_admission.json"
    admission = json.loads(admission_path.read_text())
    admission.pop("updated_at")
    admission["state"] = "bound"
    admission["defer_reason"] = None
    admission_path.write_text(json.dumps(admission, sort_keys=True))
    assert (
        read_pair_binding(
            session,
            pair_id=PAIR_A,
            session_id=receipt["session_id"],
            manifest_digest=receipt["manifest_digest"],
            receipt_bytes=receipt_bytes,
        )
        == PAIR_A
    )


def test_tampered_receipt_or_asset_stops_before_archive_reads(tmp_path):
    session, receipt = _archive(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    audio = session / "audio.wav"
    data = bytearray(audio.read_bytes())
    data[-1] ^= 1
    audio.write_bytes(bytes(data))
    with pytest.raises(DocumentValidationError):
        _page(store, receipt)


def test_transcript_projection_must_keep_phone_event_timing(tmp_path):
    session, receipt = _archive(tmp_path)
    transcript = session / "transcript.jsonl"
    rows = [json.loads(line) for line in transcript.read_text().splitlines()]
    rows[1]["timestamp"] = "2026-01-02T03:04:06Z"
    transcript.write_text(
        "".join(
            json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
            for row in rows
        )
    )
    store = RecordingDocumentStore(tmp_path)
    with pytest.raises(DocumentConflictError):
        _page(store, receipt)


def test_trash_intent_fences_result_pages(tmp_path):
    session, receipt = _archive(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    ledger = tmp_path / ".trash-intents"
    ledger.mkdir(mode=0o700)
    key = hashlib.sha256(session.name.encode()).hexdigest()
    (ledger / f"{key}.json").write_text(
        json.dumps(
            {
                "address": session.name,
                "state": "prepared",
            }
        )
    )
    with pytest.raises(DocumentReadOnlyError):
        _page(store, receipt)


def test_result_command_is_registered_and_returns_one_bounded_page(tmp_path):
    _, receipt = _archive(tmp_path)
    assert CommandName.PHONE_RESULT_SNAPSHOT in ARCHIVE_COMMANDS
    store = RecordingDocumentStore(tmp_path)
    command = RuntimeCommand(
        name=CommandName.PHONE_RESULT_SNAPSHOT,
        payload={
            "session_id": receipt["session_id"],
            "pair_id": PAIR_A,
            "manifest_digest": receipt["manifest_digest"],
            "byte_budget": 4096,
        },
    )
    response = result_response(store, command, RuntimeState.IDLE)
    assert response.ok is True
    assert response.command == "phone_result_snapshot"
    assert response.payload["session_id"] == receipt["session_id"]


def test_result_labels_are_bounded(tmp_path):
    assert MAX_RESULT_LABELS == 20_000


def test_only_explicit_human_speaker_labels_return_as_names(tmp_path):
    session, receipt = _archive(tmp_path)
    operations = [
        {
            "op": "detect",
            "op_id": "detect-1",
            "entry_id": "line_1",
            "speaker_id": "ls:phone-result",
            "confidence": 0.99,
            "name": "Avery",
        },
        {
            "op": "label",
            "op_id": "label-1",
            "speaker_id": "ls:phone-result",
            "name": "Avery",
        },
    ]
    (session / "speaker_ops.jsonl").write_text(
        "".join(json.dumps(op, sort_keys=True) + "\n" for op in operations)
    )
    store = RecordingDocumentStore(tmp_path)
    page = _page(store, receipt)
    assert page["labels"][0] == ["speech-1", "confirmed", "Avery"]


def test_unnamed_detect_returns_recording_local_identity(tmp_path):
    session, receipt = _archive(tmp_path)
    operation = {
        "op": "detect",
        "op_id": "detect-anonymous",
        "entry_id": "line_1",
        "speaker_id": "ls:phone-result",
        "confidence": 0.99,
    }
    (session / "speaker_ops.jsonl").write_text(
        json.dumps(operation, sort_keys=True) + "\n"
    )

    store = RecordingDocumentStore(tmp_path)
    page = _page(store, receipt)
    local_id = (
        "local_"
        + hashlib.sha256(
            f"{receipt['session_id']}\0ls:phone-result".encode()
        ).hexdigest()[:24]
    )
    assert page["labels"] == [
        ["speech-1", "recording_local", local_id],
    ]

    (session / "speaker_ops.jsonl").write_text(
        json.dumps(operation, sort_keys=True)
        + "\n"
        + json.dumps(
            {
                "op": "undo",
                "op_id": "undo-anonymous",
                "target_op_id": "detect-anonymous",
            },
            sort_keys=True,
        )
        + "\n"
    )
    assert _page(store, receipt)["labels"] == []


def test_verified_mac_membership_uses_its_source_cluster_tuple(tmp_path):
    _, receipt = _archive(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("session_fixture_paper_crane")
    source_row = next(entry for entry in doc.entries if entry.line_index == 1)
    # Supply the archive reader's verified output to this projection unit test.
    parent = replace(
        source_row,
        run_id="00000000-0000-4000-8000-000000000003",
        segment_id="1",
        cluster_label="SPEAKER_00",
        membership_proven=True,
    )
    doc = replace(doc, entries=[parent])
    membership_key = json.dumps(
        [parent.run_id, parent.segment_id, parent.source, parent.cluster_label],
        separators=(",", ":"),
    )
    doc.voice_evidence["poststop_reconciliation"] = {
        "memberships": {parent.entry_id: membership_key}
    }
    labels = project_labels(
        {
            "effective_transcript": [
                {**parent.to_dict(), "speaker": "Unconfirmed display"}
            ]
        },
        doc=doc,
        session_id=receipt["session_id"],
        phone_event_ids={parent.line_index: "speech-1"},
        speaker_evidence={},
    )
    expected_key = json.dumps(
        [parent.run_id, parent.segment_id, parent.source, parent.cluster_label],
        separators=(",", ":"),
    )
    local_id = (
        "local_"
        + hashlib.sha256(
            f"{receipt['session_id']}\0{expected_key}".encode()
        ).hexdigest()[:24]
    )
    assert labels == [["speech-1", "recording_local", local_id]]


def test_mixed_or_unresolved_mac_split_withdraws_phone_line_label(tmp_path):
    _, receipt = _archive(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("session_fixture_paper_crane")
    parent = next(entry for entry in doc.entries if entry.line_index == 1)
    first = {
        **parent.to_dict(),
        "entry_id": "line_1~part-1",
        "parent_entry_id": parent.entry_id,
        "speaker": "Detected name",
    }
    unresolved = {
        **parent.to_dict(),
        "entry_id": "line_1~part-2",
        "parent_entry_id": parent.entry_id,
    }
    unresolved.pop("speaker", None)
    effective = {"effective_transcript": [first, unresolved]}
    labels = project_labels(
        effective,
        doc=doc,
        session_id=receipt["session_id"],
        phone_event_ids={1: "speech-1"},
        speaker_evidence={
            "line_1~part-1": {
                "speaker_identity": "ls:detected",
                "human_confirmed": False,
            }
        },
    )
    assert labels == []


def test_large_summary_and_labels_page_within_the_bridge_budget():
    expected_summary = "s" * MAX_SUMMARY_BYTES
    labels = [
        [f"line_{index:05d}", "confirmed", "n" * 100 + str(index)]
        for index in range(1_500)
    ]
    content = _content(
        pair_id=PAIR_A,
        session_id="00000000-0000-4000-8000-0000000000e2",
        manifest_digest="a" * 64,
        revision=3,
        source_sha256="b" * 64,
        summary=expected_summary,
        summary_currency="current",
        labels=labels,
    )
    summary, collected = "", []
    summary_cursor, label_cursor = 0, 0
    pages = 0
    while True:
        page = _paged_result(
            content,
            labels,
            cursor=label_cursor,
            summary_cursor=summary_cursor,
            byte_budget=4096,
            projection_digest=None,
        )
        pages += 1
        assert pages <= 1_000
        assert len(json.dumps(page, ensure_ascii=False).encode()) <= 4096
        assert (
            page["extraction_digest"]
            == _paged_result(
                content, labels, cursor=0, summary_cursor=0, byte_budget=120_000
            )["extraction_digest"]
        )
        summary += page["summary_chunk"]
        summary_cursor = page["summary_cursor"]
        if not page["summary_complete"]:
            assert page["has_more"] is True
            continue
        collected.extend(page["labels"])
        if page["next_cursor"] is None:
            break
        label_cursor = page["next_cursor"]
    assert summary == expected_summary
    assert collected == labels


def test_result_page_bounds_index_reads_and_decodes_with_nested_speaker_loads(
    tmp_path, monkeypatch
):
    _session, receipt = _archive(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    _page(store, receipt)

    index_reads = 0
    index_decodes = 0
    original_read = recording_document_io._read_file_safe
    original_json_loads = json.loads
    index_bytes = (tmp_path / ".native-import-index.json").read_bytes()
    index_text = index_bytes.decode("utf-8")

    def count_index_read(path, max_bytes=recording_document_io.MAX_DOCUMENT_BYTES):
        nonlocal index_reads
        if os.fspath(path).endswith(".native-import-index.json"):
            index_reads += 1
        return original_read(path, max_bytes)

    def count_index_decode(raw, *args, **kwargs):
        nonlocal index_decodes
        if raw in (index_bytes, index_text):
            index_decodes += 1
        return original_json_loads(raw, *args, **kwargs)

    monkeypatch.setattr(recording_document_io, "_read_file_safe", count_index_read)
    monkeypatch.setattr(json, "loads", count_index_decode)
    _page(store, receipt)

    assert index_reads == 3
    assert index_decodes == 1


@pytest.mark.parametrize(
    "filename",
    [".native-import-index.json", "phone_import.json", "transcript.jsonl", "audio.wav"],
)
def test_result_page_rejects_same_mtime_source_tamper_during_speaker_load(
    tmp_path, monkeypatch, filename
):
    session, receipt = _archive(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    target = (
        tmp_path / filename
        if filename == ".native-import-index.json"
        else session / filename
    )
    before = target.stat()
    original_labels = phone_results_module._labels

    def tamper_after_load(*args, **kwargs):
        labels = original_labels(*args, **kwargs)
        prior = target.read_bytes()
        if filename == ".native-import-index.json":
            updated = prior.replace(receipt["manifest_digest"].encode(), b"0" * 64, 1)
        elif filename == "phone_import.json":
            updated = prior.replace(b"2026-01-02T03:04:05Z", b"2026-01-03T03:04:05Z", 1)
        elif filename == "transcript.jsonl":
            updated = prior.replace(b"2026-01-02", b"2026-01-03", 1)
        else:
            updated = bytes([prior[0] ^ 1]) + prior[1:]
        assert updated != prior and len(updated) == len(prior)
        target.write_bytes(updated)
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        return labels

    monkeypatch.setattr(phone_results_module, "_labels", tamper_after_load)
    with pytest.raises(RecordingDocumentError):
        _page(store, receipt)


def test_result_page_preserves_primary_error_when_index_changes_during_read(
    tmp_path, monkeypatch
):
    _session, receipt = _archive(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    index_path = tmp_path / ".native-import-index.json"
    before = index_path.stat()
    original = index_path.read_bytes()

    def fail_after_index_change(*_args, **_kwargs):
        changed = original.replace(receipt["manifest_digest"].encode(), b"0" * 64, 1)
        assert changed != original and len(changed) == len(original)
        index_path.write_bytes(changed)
        os.utime(index_path, ns=(before.st_atime_ns, before.st_mtime_ns))
        raise RuntimeError("primary result failure")

    monkeypatch.setattr(phone_results_module, "_labels", fail_after_index_change)
    with pytest.raises(RuntimeError, match="primary result failure"):
        _page(store, receipt)
    assert not store._import_cache.proofs
