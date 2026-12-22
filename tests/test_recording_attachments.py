"""Tests for the saved-recording attachment store and layout tolerance."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import uuid
from datetime import datetime
from pathlib import Path

import pytest

import scarecrow.recording_attachments as attachments
from scarecrow import session_layout as layout
from scarecrow.recording_attachments import (
    AttachmentDocument,
    AttachmentInvalidSourceError,
    AttachmentItem,
    AttachmentLimitError,
    AttachmentSourceChangedError,
    AttachmentStore,
    AttachmentTooLargeError,
    AttachmentUnsupportedTypeError,
)
from scarecrow.recording_document import (
    DocumentCorruptError,
    DocumentNotFoundError,
)
from scarecrow.session.empty_capture import (
    is_dead_empty_capture,
    is_dead_interrupted_capture,
)
from tests._session_layout_support import (
    make_recording,
    write_dead_marker,
    write_transcript,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import cleanup as cleanup_script  # noqa: E402


def _source(
    root: Path,
    name: str = "deck.pdf",
    data: bytes = b"deck-bytes",
    folder: str = "sources",
) -> Path:
    directory = root / folder
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(data)
    return path


def test_add_load_round_trip_manifest_and_permissions(tmp_path):
    recording = make_recording(tmp_path, "flat")
    source = _source(tmp_path, "Quarterly Deck.PDF", b"pdf-content")
    store = AttachmentStore(recording)
    assert store.load() == AttachmentDocument()

    item = store.add(source)
    assert isinstance(item, AttachmentItem)
    assert len(item.id) == 32 and all(c in "0123456789abcdef" for c in item.id)
    assert item.name == "Quarterly Deck.PDF"
    assert item.stored_name == f"{item.id[:8]}-Quarterly Deck.PDF"
    assert item.bytes == len(b"pdf-content")
    assert item.sha256 == hashlib.sha256(b"pdf-content").hexdigest()
    assert item.available is True
    parsed = datetime.fromisoformat(item.added_at.replace("Z", "+00:00"))
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 0
    assert item.added_at.endswith("Z")

    document = store.load()
    assert document.revision == 1
    assert document.items == (item,)
    manifest = layout.ATTACHMENTS.at(recording)
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
    payload = json.loads(manifest.read_text())
    assert payload["schema"] == 1 and payload["revision"] == 1
    assert set(payload["items"][0]) == {
        "id",
        "name",
        "stored_name",
        "bytes",
        "sha256",
        "added_at",
    }
    folder = layout.attachments_dir(recording)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    stored = folder / item.stored_name
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600
    assert stored.read_bytes() == b"pdf-content"


def test_add_duplicate_returns_existing_item_without_copying(tmp_path):
    recording = make_recording(tmp_path, "flat")
    source = _source(tmp_path, "deck.pdf", b"same-bytes")
    store = AttachmentStore(recording)
    first = store.add(source)
    other = _source(tmp_path, "renamed.pdf", b"same-bytes", folder="other")
    second = store.add(other)
    assert second == first
    assert store.load().revision == 1
    assert [p.name for p in layout.attachments_dir(recording).iterdir()] == [
        first.stored_name
    ]


def test_same_names_with_different_bytes_keep_distinct_rows(tmp_path):
    recording = make_recording(tmp_path, "flat")
    first = AttachmentStore(recording).add(
        _source(tmp_path, "deck.pdf", b"one", folder="a")
    )
    second = AttachmentStore(recording).add(
        _source(tmp_path, "deck.pdf", b"two", folder="b")
    )
    assert first.name == second.name == "deck.pdf"
    assert first.id != second.id
    assert first.stored_name != second.stored_name
    assert first.stored_name.startswith(first.id[:8])
    assert second.stored_name.startswith(second.id[:8])
    folder = layout.attachments_dir(recording)
    assert (folder / first.stored_name).read_bytes() == b"one"
    assert (folder / second.stored_name).read_bytes() == b"two"
    document = AttachmentStore(recording).load()
    assert document.revision == 2
    assert [item.id for item in document.items] == [first.id, second.id]


def test_source_must_be_absolute_regular_and_not_symlink(tmp_path, monkeypatch):
    recording = make_recording(tmp_path, "flat")
    store = AttachmentStore(recording)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(AttachmentInvalidSourceError):
        store.add("deck.pdf")

    real = _source(tmp_path, "real.pdf", b"real")
    link = tmp_path / "link.pdf"
    link.symlink_to(real)
    with pytest.raises(AttachmentInvalidSourceError):
        store.add(link)

    directory = tmp_path / "folder.pdf"
    directory.mkdir()
    with pytest.raises(AttachmentInvalidSourceError):
        store.add(directory)

    fifo = tmp_path / "pipe.pdf"
    os.mkfifo(fifo)
    with pytest.raises(AttachmentInvalidSourceError):
        store.add(fifo)
    assert not layout.ATTACHMENTS.at(recording).exists()
    assert not layout.attachments_dir(recording).exists()


@pytest.mark.parametrize(
    "name",
    [
        "file.exe",
        "file.app",
        "file.sh",
        "file.py",
        "file.zip",
        "file.docm",
        "file.xlsm",
        "file.pptm",
        "file",
        "file.pdf.exe",
        ".pdf",
    ],
)
def test_refused_file_types(tmp_path, name):
    recording = make_recording(tmp_path, "flat")
    source = _source(tmp_path, name, b"evil")
    with pytest.raises(AttachmentUnsupportedTypeError):
        AttachmentStore(recording).add(source)
    assert not layout.attachments_dir(recording).exists()


@pytest.mark.parametrize(
    "name",
    [
        "deck.pdf",
        "scan.PNG",
        "photo.jpeg",
        "notes.md",
        "numbers.numbers",
        "event.ICS",
        "letter.docx",
        "sheet.xlsx",
        "slides.pptx",
    ],
)
def test_allowed_extensions_are_case_insensitive(tmp_path, name):
    recording = make_recording(tmp_path, "flat")
    item = AttachmentStore(recording).add(_source(tmp_path, name, b"ok"))
    assert item.available is True


def test_size_limit_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "MAX_ATTACHMENT_BYTES", 8)
    recording = make_recording(tmp_path, "flat")
    store = AttachmentStore(recording)
    exact = _source(tmp_path, "exact.txt", b"12345678", folder="exact")
    assert store.add(exact).bytes == 8
    too_big = _source(tmp_path, "big.txt", b"123456789", folder="big")
    with pytest.raises(AttachmentTooLargeError):
        store.add(too_big)
    document = store.load()
    assert document.revision == 1 and len(document.items) == 1
    assert [p.name for p in layout.attachments_dir(recording).iterdir()] == [
        document.items[0].stored_name
    ]


def test_count_limit_and_duplicate_at_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "MAX_ATTACHMENTS", 2)
    recording = make_recording(tmp_path, "flat")
    store = AttachmentStore(recording)
    first = store.add(_source(tmp_path, "a.txt", b"a", folder="a"))
    second = store.add(_source(tmp_path, "b.txt", b"b", folder="b"))
    with pytest.raises(AttachmentLimitError):
        store.add(_source(tmp_path, "c.txt", b"c", folder="c"))
    assert store.add(_source(tmp_path, "a2.txt", b"a", folder="a2")) == first
    document = store.load()
    assert document.revision == 2
    assert [item.id for item in document.items] == [first.id, second.id]


def test_hostile_names_are_sanitized_and_bounded(tmp_path):
    recording = make_recording(tmp_path, "flat")
    store = AttachmentStore(recording)
    folder = layout.attachments_dir(recording)

    decomposed = store.add(_source(tmp_path, "Cafe\u0301\n\x01.pdf", b"nfc"))
    assert decomposed.name == "Caf\u00e9.pdf"
    assert decomposed.stored_name == f"{decomposed.id[:8]}-Caf\u00e9.pdf"

    hidden = store.add(_source(tmp_path, ".hidden.pdf", b"dot", folder="dot"))
    assert hidden.name == ".hidden.pdf"
    assert not hidden.stored_name.startswith(".")
    assert (folder / hidden.stored_name).is_file()

    long_name = "a" * 230 + ".pdf"
    long_item = store.add(_source(tmp_path, long_name, b"long", folder="long"))
    assert len(long_item.name) <= attachments.MAX_NAME_CHARS
    assert len(long_item.stored_name.encode("utf-8")) <= 255
    assert (folder / long_item.stored_name).is_file()

    emoji_item = store.add(
        _source(tmp_path, "\U0001f4c4" * 62 + ".pdf", b"emoji", folder="emoji")
    )
    assert len(emoji_item.name) <= attachments.MAX_NAME_CHARS
    assert len(emoji_item.stored_name.encode("utf-8")) <= 255
    assert (folder / emoji_item.stored_name).is_file()
    for item in (long_item, emoji_item):
        assert item.name.endswith(".pdf") and item.stored_name.endswith(".pdf")
    for item in (decomposed, hidden, long_item, emoji_item):
        stored = (folder / item.stored_name).resolve()
        assert stored.parent == folder.resolve()


def test_source_changing_size_during_copy_is_refused(tmp_path, monkeypatch):
    recording = make_recording(tmp_path, "flat")
    source = _source(tmp_path, "changing.pdf", b"12345678")
    real_read = attachments.os.read
    calls = {"count": 0}

    def changing_read(fd, size):
        if calls["count"] == 0:
            with source.open("ab") as handle:
                handle.write(b"9")
        calls["count"] += 1
        return real_read(fd, size)

    monkeypatch.setattr(attachments.os, "read", changing_read)
    with pytest.raises(AttachmentSourceChangedError):
        AttachmentStore(recording).add(source)
    assert not layout.ATTACHMENTS.at(recording).exists()
    assert layout.attachments_dir(recording).exists()
    assert list(layout.attachments_dir(recording).iterdir()) == []


def test_manifest_failure_after_placement_removes_only_placed_file(
    tmp_path, monkeypatch
):
    recording = make_recording(tmp_path, "flat")
    source = _source(tmp_path, "deck.pdf", b"content")
    real_write = attachments.atomic_write_text

    def failing_write(*_args, **_kwargs):
        raise OSError("synthetic manifest failure")

    monkeypatch.setattr(attachments, "atomic_write_text", failing_write)
    with pytest.raises(OSError):
        AttachmentStore(recording).add(source)
    assert not layout.ATTACHMENTS.at(recording).exists()
    assert list(layout.attachments_dir(recording).iterdir()) == []
    monkeypatch.setattr(attachments, "atomic_write_text", real_write)
    item = AttachmentStore(recording).add(source)
    assert AttachmentStore(recording).load().items == (item,)


def test_interrupted_add_leftover_does_not_clash_with_next_add(tmp_path, monkeypatch):
    recording = make_recording(tmp_path, "flat")
    source = _source(tmp_path, "deck.pdf", b"new-content")
    folder = layout.attachments_dir(recording)
    folder.mkdir(mode=0o700)
    fixed_id = "a" * 32
    leftover = folder / f"{fixed_id[:8]}-deck.pdf"
    leftover.write_bytes(b"unlisted leftover")
    monkeypatch.setattr(
        attachments.uuid,
        "uuid4",
        lambda: uuid.UUID(hex=fixed_id),
    )
    item = AttachmentStore(recording).add(source)
    assert item.id != fixed_id
    assert item.stored_name != leftover.name
    assert leftover.read_bytes() == b"unlisted leftover"
    assert (folder / item.stored_name).read_bytes() == b"new-content"
    document = AttachmentStore(recording).load()
    assert document.revision == 1 and document.items == (item,)


@pytest.mark.parametrize(
    "raw",
    [
        b"{not-json",
        b"[]",
        b'{"schema": 2, "revision": 0, "items": []}',
        b'{"schema": true, "revision": 0, "items": []}',
        b'{"schema": 1, "revision": -1, "items": []}',
        b'{"schema": 1, "revision": 0, "items": {}}',
        (
            b'{"schema": 1, "revision": 0, "items": ['
            b'{"id":"' + b"a" * 32 + b'","name":"x.pdf",'
            b'"stored_name":"../escape.pdf","bytes":1,'
            b'"sha256":"' + b"b" * 64 + b'",'
            b'"added_at":"2026-07-01T10:00:00Z"}]}'
        ),
        (
            b'{"schema": 1, "revision": 0, "items": ['
            b'{"id":"' + b"a" * 32 + b'","name":"x.pdf",'
            b'"stored_name":".hidden.pdf","bytes":1,'
            b'"sha256":"' + b"b" * 64 + b'",'
            b'"added_at":"2026-07-01T10:00:00Z"}]}'
        ),
    ],
)
def test_corrupt_or_unknown_manifest_is_never_overwritten(tmp_path, raw):
    recording = make_recording(tmp_path, "flat")
    source = _source(tmp_path, "deck.pdf", b"content")
    manifest = layout.ATTACHMENTS.at(recording)
    manifest.write_bytes(raw)
    store = AttachmentStore(recording)
    with pytest.raises(DocumentCorruptError):
        store.load()
    with pytest.raises(DocumentCorruptError):
        store.add(source)
    with pytest.raises(DocumentCorruptError):
        store.remove("a" * 32)
    assert manifest.read_bytes() == raw
    assert not layout.attachments_dir(recording).exists()


def test_missing_file_reports_unavailable_and_edited_file_stays_available(tmp_path):
    recording = make_recording(tmp_path, "flat")
    store = AttachmentStore(recording)
    item = store.add(_source(tmp_path, "deck.pdf", b"content"))
    stored = layout.attachments_dir(recording) / item.stored_name
    stored.unlink()
    assert store.load().items[0].available is False
    stored.write_bytes(b"edited after attaching")
    assert store.load().items[0].available is True
    target = tmp_path / "target.bin"
    target.write_bytes(b"content")
    stored.unlink()
    stored.symlink_to(target)
    assert store.load().items[0].available is False


def test_adding_again_replaces_a_missing_copy_and_keeps_an_edited_one(tmp_path):
    recording = make_recording(tmp_path, "flat")
    store = AttachmentStore(recording)
    source = _source(tmp_path, "deck.pdf", b"content")
    folder = layout.attachments_dir(recording)

    first = store.add(source)
    (folder / first.stored_name).unlink()
    second = store.add(source)
    assert second.id != first.id
    assert [item.id for item in store.load().items] == [second.id]
    assert (folder / second.stored_name).read_bytes() == b"content"

    (folder / second.stored_name).write_bytes(b"edited!")
    third = store.add(source)
    assert [item.id for item in store.load().items] == [second.id, third.id]
    assert (folder / second.stored_name).read_bytes() == b"edited!"
    assert store.add(source).id == third.id


def test_remove_drops_row_only_and_keeps_file(tmp_path):
    recording = make_recording(tmp_path, "flat")
    store = AttachmentStore(recording)
    source = _source(tmp_path, "deck.pdf", b"keep-me")
    item = store.add(source)
    stored = layout.attachments_dir(recording) / item.stored_name
    updated = store.remove(item.id)
    assert updated.revision == 2 and updated.items == ()
    assert store.load() == AttachmentDocument(revision=2, items=())
    assert stored.read_bytes() == b"keep-me"
    with pytest.raises(DocumentNotFoundError):
        store.remove(item.id)
    assert stored.exists()


def test_remove_succeeds_when_stored_file_is_already_gone(tmp_path):
    recording = make_recording(tmp_path, "flat")
    store = AttachmentStore(recording)
    item = store.add(_source(tmp_path, "deck.pdf", b"content"))
    (layout.attachments_dir(recording) / item.stored_name).unlink()
    store.remove(item.id)
    assert store.load().items == ()


@pytest.mark.parametrize("layout_name", ["flat", "hidden"])
def test_store_works_in_flat_and_hidden_layouts(tmp_path, layout_name):
    recording = make_recording(tmp_path, layout_name)
    source = _source(tmp_path, "deck.pdf", b"layout-bytes")
    store = AttachmentStore(recording)
    item = store.add(source)
    manifest = layout.ATTACHMENTS.at(recording)
    assert manifest.is_file()
    if layout_name == "hidden":
        assert manifest.parent == recording / layout.STATE_DIR_NAME
        assert not (recording / "attachments.json").exists()
    else:
        assert manifest.parent == recording
        assert not (recording / layout.STATE_DIR_NAME).exists()
    assert layout.attachments_dir(recording) == recording / "attachments"
    assert (recording / "attachments" / item.stored_name).is_file()
    assert layout.is_root_allowed("attachments")
    assert layout.is_state_name("attachments.json")
    assert store.load().items == (item,)


@pytest.mark.parametrize("layout_name", ["flat", "hidden"])
def test_recording_with_attachments_is_not_an_empty_capture(tmp_path, layout_name):
    recording = make_recording(tmp_path, layout_name)
    write_transcript(recording)
    write_dead_marker(recording)
    assert is_dead_empty_capture(recording) is True
    item = AttachmentStore(recording).add(_source(tmp_path, "slides.pdf", b"slides"))
    assert is_dead_empty_capture(recording) is False
    assert is_dead_interrupted_capture(recording) is False
    AttachmentStore(recording).remove(item.id)
    assert is_dead_empty_capture(recording) is False


def test_layout_migration_keeps_attachments_folder(tmp_path, monkeypatch):
    from scripts import _migrate_session_layout_steps as steps
    from scripts import migrate_session_layout as mig

    monkeypatch.setattr(mig, "_verify", lambda recording: None)
    monkeypatch.setattr(steps, "reconcile_root_summary", lambda recording: True)
    root = tmp_path / "recordings"
    root.mkdir()
    (root / layout.LAYOUT_CLIENT_MARKER_NAME).write_text("{}\n")
    recording = root / "2026-07-01_10-00-00_attached"
    recording.mkdir()
    write_transcript(recording)
    item = AttachmentStore(recording).add(
        _source(tmp_path, "slides.pdf", b"slide-bytes")
    )
    stored = layout.attachments_dir(recording) / item.stored_name

    code = mig.main(
        [str(recording), "--apply"],
        runtime_running=lambda: False,
        log_dir=tmp_path / "logs",
    )
    assert code == 0
    assert not (recording / "attachments.json").exists()
    assert (recording / layout.STATE_DIR_NAME / "attachments.json").is_file()
    assert stored.read_bytes() == b"slide-bytes"
    assert layout.attachments_dir(recording).is_dir()
    document = AttachmentStore(recording).load()
    assert document.revision == 1 and document.items[0].available is True

    code = mig.main(
        ["--to", "flat", str(recording), "--apply"],
        runtime_running=lambda: False,
        log_dir=tmp_path / "logs",
    )
    assert code == 0
    assert (recording / "attachments.json").is_file()
    assert stored.read_bytes() == b"slide-bytes"
    assert AttachmentStore(recording).load().items[0].available is True


def test_cleanup_tolerates_and_moves_attachments(tmp_path):
    recording = make_recording(tmp_path, "flat", "2026-07-01_10-00-00_notes")
    write_transcript(recording)
    _source(tmp_path, "deck.pdf", b"deck")
    item = AttachmentStore(recording).add(tmp_path / "sources" / "deck.pdf")
    (recording / "summary.md").write_text("## Summary\n\nShort.\n")
    assert cleanup_script.cleanup_protection(recording, force=False) is None
    discarded = tmp_path / ".discarded"
    discarded.mkdir()
    assert cleanup_script.discard_session(tmp_path, recording, force=True) is None
    moved = discarded / recording.name
    stored = layout.attachments_dir(moved) / item.stored_name
    assert stored.read_bytes() == b"deck"
    assert (layout.ATTACHMENTS.at(moved)).is_file()


def test_manifest_validation_rejects_excess_items(tmp_path):
    recording = make_recording(tmp_path, "flat")
    manifest = layout.ATTACHMENTS.at(recording)
    items = [
        {
            "id": f"{index:032x}",
            "name": f"{index}.pdf",
            "stored_name": f"{index:08x}-{index}.pdf",
            "bytes": 1,
            "sha256": "a" * 64,
            "added_at": "2026-07-01T10:00:00Z",
        }
        for index in range(attachments.MAX_ATTACHMENTS + 1)
    ]
    manifest.write_text(json.dumps({"schema": 1, "revision": 1, "items": items}))
    with pytest.raises(DocumentCorruptError):
        AttachmentStore(recording).load()
