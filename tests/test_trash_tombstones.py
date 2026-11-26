"""Retained Trash tombstone proofs derived from committed phone imports."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from scarecrow.trash_tombstones import (
    TrashTombstoneError,
    prepare_trash_tombstone,
    restore_trash_tombstone,
)


@dataclass(frozen=True)
class Package:
    session_id: str
    manifest_digest: str
    audio_path: Path
    audio_sha256: str
    audio_bytes: int
    events_path: Path | None
    events_sha256: str | None
    events_bytes: int | None


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def phone_recording(tmp_path: Path) -> tuple[Path, str, Package, bytes]:
    root = tmp_path / "recordings"
    address = "phone-uuid-1"
    directory = root / address
    directory.mkdir(parents=True)
    audio = b"RIFF-closed-phone-audio"
    events = b'{"schema_version":1,"text":"hello","type":"transcript"}\n'
    transcript = b'{"type":"transcript","source":"sys","text":"Synthetic"}\n'
    (directory / "audio.wav").write_bytes(audio)
    (directory / "iphone_events.jsonl").write_bytes(events)
    (directory / "transcript.jsonl").write_bytes(transcript)
    receipt = {
        "v": 1,
        "status": "imported",
        "session_id": address,
        "manifest_digest": _digest(b"manifest"),
        "audio_sha256": _digest(audio),
        "audio_byte_count": len(audio),
        "events_sha256": _digest(events),
        "events_byte_count": len(events),
    }
    raw = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    (directory / "phone_import.json").write_bytes(raw)
    index = {
        address: {
            "directory": address,
            "audio_sha256": receipt["audio_sha256"],
            "audio_bytes": receipt["audio_byte_count"],
            "manifest_digest": receipt["manifest_digest"],
            "events_sha256": receipt["events_sha256"],
            "events_bytes": receipt["events_byte_count"],
        }
    }
    (root / ".native-import-index.json").write_bytes(
        json.dumps(index, sort_keys=True, separators=(",", ":")).encode()
    )
    package = Package(
        session_id=address,
        manifest_digest=receipt["manifest_digest"],
        audio_path=directory / "audio.wav",
        audio_sha256=receipt["audio_sha256"],
        audio_bytes=receipt["audio_byte_count"],
        events_path=directory / "iphone_events.jsonl",
        events_sha256=receipt["events_sha256"],
        events_bytes=receipt["events_byte_count"],
    )
    return root, address, package, raw


def test_prepare_and_restore_retain_exact_receipt(tmp_path: Path) -> None:
    root, address, _package, raw = phone_recording(tmp_path)
    source_digest = _digest(b"source")
    intent_id = "intent-1"

    retained = prepare_trash_tombstone(root, address, intent_id, source_digest)

    assert retained == {
        "schema": 1,
        "address": address,
        "intent_id": intent_id,
        "source_digest": source_digest,
        "receipt_data": base64.b64encode(raw).decode("ascii"),
        "receipt_sha256": _digest(raw),
    }
    restore_trash_tombstone(root, address, intent_id, source_digest, retained)


def test_restore_rejects_changed_context_and_prepare_rejects_changed_assets(
    tmp_path: Path,
) -> None:
    root, address, _package, _raw = phone_recording(tmp_path)
    source_digest = _digest(b"source")
    retained = prepare_trash_tombstone(root, address, "intent-1", source_digest)

    with pytest.raises(TrashTombstoneError, match="context changed"):
        restore_trash_tombstone(root, address, "intent-2", source_digest, retained)

    (root / address / "audio.wav").write_bytes(b"different audio")
    with pytest.raises(TrashTombstoneError):
        prepare_trash_tombstone(root, address, "intent-2", source_digest)


def test_restore_rejects_corrupted_receipt_without_rewriting_it(tmp_path: Path) -> None:
    root, address, _package, raw = phone_recording(tmp_path)
    source_digest = _digest(b"source")
    retained = prepare_trash_tombstone(root, address, "intent-1", source_digest)
    corrupted = b'{"status":"imported","synthetic":"corrupted"}'
    (root / address / "phone_import.json").write_bytes(corrupted)

    with pytest.raises(TrashTombstoneError, match="differs from original"):
        restore_trash_tombstone(root, address, "intent-1", source_digest, retained)

    assert (root / address / "phone_import.json").read_bytes() == corrupted
    assert corrupted != raw


def _phone_processing_marker(
    *, pid=2**22 + 7, create_time=1.0, phase="summarize", **extra
):
    return {
        "owner": "local-capture",
        "origin": "phone-import",
        "pid": pid,
        "create_time": create_time,
        "start": "2026-11-25T12:00:00",
        "phase": phase,
        **extra,
    }


def test_stale_phone_import_marker_keeps_exact_proof_and_can_be_restored(
    tmp_path: Path,
) -> None:
    root, address, _package, raw = phone_recording(tmp_path)
    marker = json.dumps(_phone_processing_marker(), sort_keys=True).encode()
    (root / address / ".active").write_bytes(marker)

    retained = prepare_trash_tombstone(
        root,
        address,
        "intent-1",
        _digest(b"source"),
        allow_stale_phone_processing=True,
    )
    restore_trash_tombstone(root, address, "intent-1", _digest(b"source"), retained)

    assert (root / address / "phone_import.json").read_bytes() == raw
    assert (root / address / ".active").read_bytes() == marker


def test_default_phone_tombstone_still_refuses_any_active_marker(
    tmp_path: Path,
) -> None:
    root, address, _package, _raw = phone_recording(tmp_path)
    (root / address / ".active").write_bytes(
        json.dumps(_phone_processing_marker()).encode()
    )

    with pytest.raises(TrashTombstoneError, match="active or pending import"):
        prepare_trash_tombstone(root, address, "intent-1", _digest(b"source"))


@pytest.mark.parametrize(
    "marker",
    [
        _phone_processing_marker(pid=1, create_time=1.0),
        _phone_processing_marker(phase="awaiting-decision"),
        _phone_processing_marker(phase=None),
        _phone_processing_marker(owner="foreign-owner"),
        _phone_processing_marker(phase="unknown-stage"),
        {"owner": "local-capture", "origin": "phone-import"},
    ],
)
def test_live_pending_or_unreadable_phone_marker_still_blocks_trash(
    tmp_path: Path, marker: dict
) -> None:
    import os

    root, address, _package, _raw = phone_recording(tmp_path)
    if marker.get("pid") == 1:
        psutil = pytest.importorskip("psutil")
        marker = _phone_processing_marker(
            pid=os.getpid(), create_time=psutil.Process().create_time()
        )
    (root / address / ".active").write_text(json.dumps(marker))

    with pytest.raises(TrashTombstoneError):
        prepare_trash_tombstone(root, address, "intent-1", _digest(b"source"))
