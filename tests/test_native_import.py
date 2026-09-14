"""Native phone-package import, cursor, and decision lifecycle gates."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scarecrow.native_import import (
    DurableChangeConsumer,
    NativeImportError,
    NativeImportStore,
    NativePostProcessingQueue,
    PhonePackage,
    TerminalDisposition,
    ZoneChange,
)
from scarecrow.session import PHASE_AWAITING_DECISION, read_active_marker


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _package(tmp_path: Path, *, session_id: str = "phone-uuid-1") -> PhonePackage:
    source = tmp_path / f"source-{session_id}"
    source.mkdir()
    audio = source / "audio.wav"
    audio.write_bytes(b"RIFF-closed-phone-audio")
    events = source / "events.jsonl"
    events.write_text(
        json.dumps(
            {"schema_version": 1, "text": "hello", "type": "transcript"},
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    return PhonePackage(
        session_id=session_id,
        manifest_digest=hashlib.sha256(f"manifest-{session_id}".encode()).hexdigest(),
        created_at=datetime(2026, 8, 24, 1, 2, 3, tzinfo=UTC),
        audio_path=audio,
        audio_sha256=_digest(audio),
        audio_bytes=audio.stat().st_size,
        events_path=events,
        events_sha256=_digest(events),
        events_bytes=events.stat().st_size,
    )


def _canonical_name(package: PhonePackage) -> str:
    return package.created_at.astimezone().strftime("%Y-%m-%d_%H-%M-%S_phone")


def test_import_commits_timestamp_session_receipt_marker_and_atomic_index(
    tmp_path: Path,
) -> None:
    recordings = tmp_path / "recordings"
    store = NativeImportStore(recordings)

    package = _package(tmp_path)
    result = store.import_package(package)

    assert result.disposition is TerminalDisposition.IMPORTED
    assert result.session_dir == recordings / _canonical_name(package)
    assert (result.session_dir / "audio.wav").exists()
    assert (
        result.session_dir / "iphone_events.jsonl"
    ).read_bytes() == package.events_path.read_bytes()  # type: ignore[union-attr]
    assert (result.session_dir / "transcript.jsonl").exists()
    receipt = json.loads((result.session_dir / "phone_import.json").read_text())
    assert receipt["session_id"] == "phone-uuid-1"
    assert receipt["event_counts"] == {
        "context": 0,
        "lifecycle": 0,
        "note": 0,
        "speaker_hint": 0,
        "task": 0,
        "transcript_segment": 1,
    }
    marker = read_active_marker(result.session_dir)
    assert marker is not None
    assert marker["owner"] == "native-import-supervisor"
    index = json.loads(store.index_path.read_text())
    assert index["phone-uuid-1"] == {
        "audio_bytes": package.audio_bytes,
        "audio_sha256": package.audio_sha256,
        "directory": result.session_dir.name,
        "events_bytes": package.events_bytes,
        "events_sha256": package.events_sha256,
        "manifest_digest": receipt["manifest_digest"],
    }
    assert not any(store.staging_dir.iterdir())


def test_import_accepts_swift_canonical_unicode_metadata_and_skips_future_kinds(
    tmp_path: Path,
) -> None:
    package = _package(tmp_path)
    assert package.events_path is not None
    rows = [
        {
            "id": "transcript-1",
            "kind": "transcript_segment",
            "metadata": {
                "annotation_source_id": "  mic-main  ",
                "capture_offset_ms": "9",
                "commit_sequence": "7",
                "range_end_ms": "42",
                "range_start_ms": "12",
            },
            "text": "Héllo 😀\n\t\u0001",
            "timestamp": "1970-01-01T00:16:40Z",
        },
        {
            "id": "future-1",
            "kind": "future_annotation",
            "timestamp": "1970-01-01T00:00:00Z",
        },
    ]
    encoded = b"".join(
        json.dumps(
            row, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        + b"\n"
        for row in rows
    )
    assert "Héllo 😀".encode() in encoded
    assert b"\\u00e9" not in encoded
    package.events_path.write_bytes(encoded)
    package = replace(
        package,
        events_sha256=_digest(package.events_path),
        events_bytes=package.events_path.stat().st_size,
    )

    result = NativeImportStore(tmp_path / "recordings").import_package(package)

    assert result.disposition is TerminalDisposition.IMPORTED
    assert result.session_dir is not None
    receipt = json.loads((result.session_dir / "phone_import.json").read_text())
    assert receipt["event_counts"] == {
        "context": 0,
        "lifecycle": 0,
        "note": 0,
        "speaker_hint": 0,
        "task": 0,
        "transcript_segment": 1,
    }


@pytest.mark.parametrize("source_id", ["   ", "a" * 129])
def test_import_rejects_unbounded_annotation_source_ids(
    tmp_path: Path, source_id: str
) -> None:
    package = _package(tmp_path)
    assert package.events_path is not None
    row = {
        "id": "note-1",
        "kind": "note",
        "metadata": {"annotation_source_id": source_id},
        "text": "note",
        "timestamp": "1970-01-01T00:00:00Z",
    }
    package.events_path.write_text(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n",
        encoding="utf-8",
    )
    package = replace(
        package,
        events_sha256=_digest(package.events_path),
        events_bytes=package.events_path.stat().st_size,
    )

    result = NativeImportStore(tmp_path / "recordings").import_package(package)
    assert result.disposition is TerminalDisposition.QUARANTINED


def test_duplicate_replay_is_idempotent_and_digest_collision_is_quarantined(
    tmp_path: Path,
) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    package = _package(tmp_path)
    first = store.import_package(package)
    replay = store.import_package(package)
    assert replay == type(replay)(TerminalDisposition.DUPLICATE, first.session_dir)

    other_source = tmp_path / "other"
    other_source.mkdir()
    collision = _package(other_source)
    collision = PhonePackage(**{**collision.__dict__, "manifest_digest": "f" * 64})
    outcome = store.import_package(collision)
    assert outcome.disposition is TerminalDisposition.QUARANTINED
    assert list(store.quarantine_dir.glob("*/quarantine.json"))


def test_canonical_directory_collision_quarantines_without_overwrite(
    tmp_path: Path,
) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    store.recordings_dir.mkdir()
    package = _package(tmp_path)
    occupied = store.recordings_dir / _canonical_name(package)
    occupied.mkdir()
    sentinel = occupied / "keep"
    sentinel.write_text("owned", encoding="utf-8")

    result = store.import_package(package)

    assert result.disposition is TerminalDisposition.QUARANTINED
    assert sentinel.read_text(encoding="utf-8") == "owned"
    assert not store.index_path.exists()


def test_replay_repairs_index_after_atomic_directory_commit(tmp_path: Path) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    package = _package(tmp_path)
    first = store.import_package(package)
    store.index_path.unlink()

    replay = store.import_package(package)

    assert replay.disposition is TerminalDisposition.DUPLICATE
    assert replay.session_dir == first.session_dir
    assert (
        json.loads(store.index_path.read_text())[package.session_id]["manifest_digest"]
        == package.manifest_digest
    )


def test_asset_mismatch_never_becomes_canonical(tmp_path: Path) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    package = _package(tmp_path)
    bad = PhonePackage(**{**package.__dict__, "audio_sha256": "0" * 64})

    result = store.import_package(bad)
    assert result.disposition is TerminalDisposition.QUARANTINED

    assert not (store.recordings_dir / _canonical_name(package)).exists()


def test_import_keeps_canonical_events_and_projects_legacy_consumers(
    tmp_path: Path,
) -> None:
    package = _package(tmp_path)
    assert package.events_path is not None
    rows = [
        {
            "id": "start",
            "kind": "lifecycle",
            "lifecycle_event": "recording_started",
            "timestamp": "2026-08-24T01:02:03Z",
        },
        {
            "id": "name",
            "kind": "context",
            "metadata": {"key": "recording_name"},
            "text": "Weekly sync",
            "timestamp": "2026-08-24T01:02:04Z",
        },
        {
            "id": "speech",
            "kind": "transcript_segment",
            "metadata": {"range_start_ms": "1000", "range_end_ms": "4500"},
            "text": "hello phone",
            "timestamp": "2026-08-24T01:02:05Z",
        },
        {
            "id": "hint",
            "kind": "speaker_hint",
            "speaker_label": "SPEAKER_00",
            "speaker_name": "Ada",
            "timestamp": "2026-08-24T01:02:06Z",
        },
        {
            "id": "gap",
            "kind": "lifecycle",
            "lifecycle_event": "transcript_coverage_gap",
            "metadata": {"range_start_ms": "4500", "range_end_ms": "6000"},
            "timestamp": "2026-08-24T01:02:06Z",
        },
        {
            "id": "end",
            "kind": "lifecycle",
            "lifecycle_event": "recording_stopped",
            "timestamp": "2026-08-24T01:02:07Z",
        },
    ]
    package.events_path.write_bytes(b"".join(_canonical_row(row) for row in rows))
    package = replace(
        package,
        events_sha256=_digest(package.events_path),
        events_bytes=package.events_path.stat().st_size,
    )

    result = NativeImportStore(tmp_path / "recordings").import_package(package)

    assert result.disposition is TerminalDisposition.IMPORTED
    assert result.session_dir is not None
    assert (
        result.session_dir / "iphone_events.jsonl"
    ).read_bytes() == package.events_path.read_bytes()
    projected = [
        json.loads(line)
        for line in (result.session_dir / "transcript.jsonl").read_text().splitlines()
    ]
    assert {event["type"] for event in projected} >= {
        "session_start",
        "session_end",
        "session_renamed",
        "transcript",
        "session_metrics",
    }
    assert (
        next(event for event in projected if event["type"] == "transcript")["source"]
        == "mic"
    )
    assert not any(event.get("tag") == "SPEAKERS" for event in projected)
    assert any(event.get("text") == "Phone speaker hint: Ada" for event in projected)
    assert any(
        event.get("text") == "Transcript coverage unavailable from 4500ms to 6000ms."
        for event in projected
    )
    assert (
        next(event for event in projected if event["type"] == "session_metrics")[
            "elapsed"
        ]
        == 6
    )


def test_conflicting_annotation_source_is_terminally_quarantined(
    tmp_path: Path,
) -> None:
    package = _package(tmp_path)
    assert package.events_path is not None
    rows = [
        {
            "id": "one",
            "kind": "note",
            "metadata": {"annotation_source_id": "shared"},
            "text": "first",
            "timestamp": "2026-08-24T01:02:03Z",
        },
        {
            "id": "two",
            "kind": "note",
            "metadata": {"annotation_source_id": "shared"},
            "text": "conflict",
            "timestamp": "2026-08-24T01:02:04Z",
        },
    ]
    package.events_path.write_bytes(b"".join(_canonical_row(row) for row in rows))
    package = replace(
        package,
        events_sha256=_digest(package.events_path),
        events_bytes=package.events_path.stat().st_size,
    )

    result = NativeImportStore(tmp_path / "recordings").import_package(package)

    assert result.disposition is TerminalDisposition.QUARANTINED


@pytest.mark.parametrize(
    ("row_update", "reason"),
    [
        ({"text": "   "}, "invalid annotation text"),
        ({"tag": "SPEAKERS"}, "invalid annotation tag"),
    ],
)
def test_invalid_source_annotation_content_is_terminally_quarantined(
    tmp_path: Path, row_update: dict[str, object], reason: str
) -> None:
    package = _package(tmp_path)
    assert package.events_path is not None
    row: dict[str, object] = {
        "id": "note-1",
        "kind": "note",
        "text": "valid note",
        "timestamp": "2026-08-24T01:02:03Z",
    }
    row.update(row_update)
    package.events_path.write_bytes(_canonical_row(row))
    package = replace(
        package,
        events_sha256=_digest(package.events_path),
        events_bytes=package.events_path.stat().st_size,
    )

    result = NativeImportStore(tmp_path / "recordings").import_package(package)

    assert result.disposition is TerminalDisposition.QUARANTINED
    assert reason in (result.reason or "")


def test_replay_receipt_io_error_is_retryable_without_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    package = _package(tmp_path)
    session_dir = store.import_package(package).session_dir
    assert session_dir is not None
    original = Path.read_text

    def fail_receipt_read(path: Path, *args: object, **kwargs: object) -> str:
        if path.name == "phone_import.json":
            raise OSError("transient read failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_receipt_read)

    with pytest.raises(OSError, match="transient read failure"):
        store.import_package(package)
    assert not store.quarantine_dir.exists()


def _canonical_row(value: dict[str, object]) -> bytes:
    return (
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        + b"\n"
    )


def test_same_manifest_digest_with_changed_asset_identity_is_quarantined(
    tmp_path: Path,
) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    package = _package(tmp_path)
    store.import_package(package)
    altered_audio = tmp_path / "altered.wav"
    altered_audio.write_bytes(b"different-closed-audio")
    altered = PhonePackage(
        **{
            **package.__dict__,
            "audio_path": altered_audio,
            "audio_sha256": _digest(altered_audio),
            "audio_bytes": altered_audio.stat().st_size,
        }
    )

    result = store.import_package(altered)

    assert result.disposition is TerminalDisposition.QUARANTINED
    assert result.reason == "session identity conflicts with index"


def test_prior_index_replay_with_corrupt_canonical_audio_is_quarantined(
    tmp_path: Path,
) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    package = _package(tmp_path)
    session_dir = store.import_package(package).session_dir
    assert session_dir is not None
    (session_dir / "audio.wav").write_bytes(b"corrupt")

    replay = store.import_package(package)

    assert replay.disposition is TerminalDisposition.QUARANTINED
    assert replay.reason == "session identity conflicts with index"


def test_processing_and_all_explicit_decisions_own_active_marker(
    tmp_path: Path,
) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    session_dir = store.import_package(_package(tmp_path)).session_dir
    assert session_dir is not None

    store.mark_processing_complete(session_dir, ["speaker", "summary", "task"])
    marker = read_active_marker(session_dir)
    assert marker is not None and marker["phase"] == PHASE_AWAITING_DECISION
    assert store.resolve_decision(session_dir, "speaker") is False
    assert store.resolve_decision(session_dir, "summary") is False
    assert (session_dir / ".active").exists()
    assert store.resolve_decision(session_dir, "task") is True
    assert not (session_dir / ".active").exists()


def test_explicit_archive_can_clear_unresolved_decisions(tmp_path: Path) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    session_dir = store.import_package(_package(tmp_path)).session_dir
    assert session_dir is not None
    store.mark_processing_complete(session_dir, ["summary"])
    store.archive(session_dir)
    assert not (session_dir / ".active").exists()


def test_post_processing_queue_is_independent_and_persists_decisions(
    tmp_path: Path,
) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    session_dir = store.import_package(_package(tmp_path)).session_dir
    assert session_dir is not None
    observed: list[Path] = []
    queue = NativePostProcessingQueue(store)

    decisions = queue.process(
        session_dir,
        lambda path: observed.append(path) or ["summary", "speaker"],
    )

    assert observed == [session_dir]
    assert decisions == ["speaker", "summary"]
    marker = read_active_marker(session_dir)
    assert marker is not None
    assert marker["phase"] == PHASE_AWAITING_DECISION
    assert marker["pending_decisions"] == ["speaker", "summary"]


def test_zero_decision_processing_remains_protected_until_explicit_archive(
    tmp_path: Path,
) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    session_dir = store.import_package(_package(tmp_path)).session_dir
    assert session_dir is not None

    NativePostProcessingQueue(store).process(session_dir, lambda _path: [])

    marker = read_active_marker(session_dir)
    assert marker is not None
    assert marker["phase"] == PHASE_AWAITING_DECISION
    assert marker["pending_decisions"] == []
    assert marker["archive_required"] is True
    store.archive(session_dir)
    assert not (session_dir / ".active").exists()


def test_simultaneous_imports_preserve_every_index_entry(tmp_path: Path) -> None:
    store = NativeImportStore(tmp_path / "recordings")
    first = _package(tmp_path, session_id="phone-concurrent-1")
    second = _package(tmp_path, session_id="phone-concurrent-2")
    second = replace(second, created_at=second.created_at.replace(second=4))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(store.import_package, [first, second]))

    assert [result.disposition for result in results] == [
        TerminalDisposition.IMPORTED,
        TerminalDisposition.IMPORTED,
    ]
    index = json.loads(store.index_path.read_text())
    assert set(index) == {"phone-concurrent-1", "phone-concurrent-2"}
    assert not any(store.staging_dir.iterdir())


def test_cursor_advances_only_after_every_change_has_terminal_disposition(
    tmp_path: Path,
) -> None:
    consumer = DurableChangeConsumer(tmp_path / "sync")
    changes = [
        ZoneChange("manifest-a", "SessionManifest"),
        ZoneChange("ack-a", "SessionAck"),
        ZoneChange("deleted-a", deleted=True),
        ZoneChange("future-a", "FutureRecord"),
    ]

    def fail(_change: ZoneChange) -> TerminalDisposition:
        raise NativeImportError("not durable")

    with pytest.raises(NativeImportError):
        consumer.consume(changes, b"token-1", fail)
    assert not consumer.token_path.exists()

    outcomes = consumer.consume(
        changes, b"token-1", lambda _change: TerminalDisposition.IMPORTED
    )
    assert outcomes == [
        TerminalDisposition.IMPORTED,
        TerminalDisposition.IGNORED_ACKNOWLEDGEMENT,
        TerminalDisposition.NOTED_DELETION,
        TerminalDisposition.IGNORED_UNKNOWN,
    ]
    assert consumer.token_path.read_bytes() == b"token-1"
    journal = json.loads(consumer.dispositions_path.read_text())
    assert journal["ack-a"] == "ignored-acknowledgement"


def test_mac_receipt_does_not_trigger_import_or_ack_loop(tmp_path: Path) -> None:
    consumer = DurableChangeConsumer(tmp_path / "sync")
    calls: list[str] = []
    outcomes = consumer.consume(
        [ZoneChange("ack-phone-uuid-1", "SessionAck")],
        b"next",
        lambda change: calls.append(change.record_name),  # type: ignore[arg-type,return-value]
    )
    assert outcomes == [TerminalDisposition.IGNORED_ACKNOWLEDGEMENT]
    assert calls == []
