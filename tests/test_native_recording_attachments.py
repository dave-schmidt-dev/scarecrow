"""Runtime command tests for saved recording attachments."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

import scarecrow.native_runtime.recording_attachments as command_module
import scarecrow.recording_attachments as attachment_store
from scarecrow import session_layout as layout
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import (
    ARCHIVE_COMMANDS,
    CommandName,
    EventName,
    RuntimeCommand,
    RuntimeErrorCode,
)
from tests._session_layout_support import (
    make_recording,
    write_dead_marker,
)


@pytest.fixture
def runtime(tmp_path):
    coordinator = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        yield coordinator
    finally:
        coordinator.shutdown()


def _source(
    root: Path, name: str = "deck.pdf", data: bytes = b"deck", folder: str = "sources"
) -> Path:
    directory = root / folder
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(data)
    return path


def _command(action: str, **payload: object) -> RuntimeCommand:
    return RuntimeCommand(
        CommandName.RECORDING_ATTACHMENTS,
        payload={"action": action, **payload},
    )


def _snapshot(root: Path) -> dict[str, tuple[str, bytes]]:
    found: dict[str, tuple[str, bytes]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[rel] = ("l", os.readlink(path).encode())
        elif path.is_dir():
            found[rel] = ("d", b"")
        else:
            found[rel] = ("f", path.read_bytes())
    return found


def test_command_is_archive_command_without_new_event():
    assert CommandName.RECORDING_ATTACHMENTS.value == "recording_attachments"
    assert CommandName.RECORDING_ATTACHMENTS in ARCHIVE_COMMANDS
    assert not hasattr(EventName, "RECORDING_ATTACHMENTS")


@pytest.mark.parametrize("layout_name", ["flat", "hidden"])
def test_command_round_trip_list_add_remove(tmp_path, runtime, layout_name):
    recording = make_recording(tmp_path, layout_name)
    source = _source(tmp_path, "slides.pdf", b"slide-bytes")

    listed = runtime.dispatch(_command("list", address=recording.name))
    assert listed.ok
    assert listed.command == "recording_attachments"
    assert listed.payload == {"revision": 0, "items": []}

    added = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(source))
    )
    assert added.ok, added.error
    assert set(added.payload) == {"revision", "items", "attachment_id", "duplicate"}
    assert added.payload["revision"] == 1
    assert added.payload["duplicate"] is False
    row = added.payload["items"][0]
    assert set(row) == {"id", "name", "stored_name", "bytes", "added_at", "available"}
    assert row["id"] == added.payload["attachment_id"]
    assert row["name"] == "slides.pdf"
    assert row["bytes"] == len(b"slide-bytes")
    assert row["available"] is True

    listed = runtime.dispatch(_command("list", address=recording.name))
    assert listed.payload == {"revision": 1, "items": [row]}
    stored = layout.attachments_dir(recording) / row["stored_name"]
    assert stored.read_bytes() == b"slide-bytes"

    removed = runtime.dispatch(
        _command("remove", address=recording.name, attachment_id=row["id"])
    )
    assert removed.ok
    assert set(removed.payload) == {"revision", "items"}
    assert removed.payload == {"revision": 2, "items": []}
    assert stored.is_file()


def test_duplicate_and_same_name_different_bytes(tmp_path, runtime):
    recording = make_recording(tmp_path, "flat")
    first_source = _source(tmp_path, "deck.pdf", b"one", folder="a")
    first = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(first_source))
    )
    assert first.ok and first.payload["duplicate"] is False
    duplicate = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(first_source))
    )
    assert duplicate.ok and duplicate.payload["duplicate"] is True
    assert duplicate.payload["revision"] == 1
    assert duplicate.payload["attachment_id"] == first.payload["attachment_id"]
    assert len(duplicate.payload["items"]) == 1

    second_source = _source(tmp_path, "deck.pdf", b"two", folder="b")
    second = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(second_source))
    )
    assert second.ok and second.payload["duplicate"] is False
    assert second.payload["revision"] == 2
    assert second.payload["attachment_id"] != first.payload["attachment_id"]
    rows = second.payload["items"]
    assert [row["name"] for row in rows] == ["deck.pdf", "deck.pdf"]
    assert rows[0]["stored_name"] != rows[1]["stored_name"]


def test_refused_type_and_size_and_count_messages(tmp_path, runtime, monkeypatch):
    recording = make_recording(tmp_path, "flat")
    bad = _source(tmp_path, "tool.exe", b"x")
    refused = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(bad))
    )
    assert refused.ok is False
    assert refused.error_code is RuntimeErrorCode.DOCUMENT_VALIDATION
    assert refused.error == "This file type can't be attached."

    monkeypatch.setattr(attachment_store, "MAX_ATTACHMENT_BYTES", 4)
    big = _source(tmp_path, "big.pdf", b"12345")
    too_big = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(big))
    )
    assert too_big.ok is False
    assert too_big.error_code is RuntimeErrorCode.DOCUMENT_CAPACITY
    assert too_big.error == "Files over 100 MB can't be attached."
    assert not layout.ATTACHMENTS.at(recording).exists()

    monkeypatch.setattr(attachment_store, "MAX_ATTACHMENT_BYTES", 1024)
    monkeypatch.setattr(attachment_store, "MAX_ATTACHMENTS", 1)
    first = _source(tmp_path, "first.pdf", b"1", folder="first")
    second = _source(tmp_path, "second.pdf", b"2", folder="second")
    added = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(first))
    )
    assert added.ok
    limited = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(second))
    )
    assert limited.ok is False
    assert limited.error_code is RuntimeErrorCode.DOCUMENT_CAPACITY
    assert "50 attachments" in limited.error
    duplicate = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(first))
    )
    assert duplicate.ok and duplicate.payload["duplicate"] is True


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "list"},
        {"action": "list", "address": "recording", "extra": 1},
        {"action": "bogus", "address": "recording"},
        {"action": "add", "address": "recording", "source_path": 5},
        {"action": "remove", "address": "recording", "attachment_id": True},
        {"action": "list", "address": 5},
        {"action": "list", "address": "   "},
    ],
)
def test_invalid_payloads_are_invalid_command(tmp_path, runtime, payload):
    make_recording(tmp_path, "flat", "recording")
    response = runtime.dispatch(
        RuntimeCommand(
            CommandName.RECORDING_ATTACHMENTS,
            payload=payload,
        )
    )
    assert response.ok is False
    assert response.error_code is RuntimeErrorCode.INVALID_COMMAND
    assert response.error == "Invalid attachments request."


def test_source_refusals_have_plain_messages_without_paths(tmp_path, runtime, caplog):
    caplog.set_level(logging.DEBUG)
    recording = make_recording(tmp_path, "flat")
    real = _source(tmp_path, "real.pdf", b"x")
    link = tmp_path / "link.pdf"
    link.symlink_to(real)
    directory = tmp_path / "folder.pdf"
    directory.mkdir()
    fifo = tmp_path / "fifo.pdf"
    os.mkfifo(fifo)
    for source in (link, directory, fifo, "relative.pdf"):
        response = runtime.dispatch(
            _command("add", address=recording.name, source_path=str(source))
        )
        assert response.ok is False
        assert response.error == "That file can't be attached."
        assert str(tmp_path) not in response.error
    assert str(tmp_path) not in caplog.text
    assert not layout.attachments_dir(recording).exists()


def test_list_writes_nothing(tmp_path, runtime):
    recording = make_recording(tmp_path, "flat")
    _source(tmp_path, "deck.pdf", b"deck")
    before = _snapshot(tmp_path)
    response = runtime.dispatch(_command("list", address=recording.name))
    assert response.ok
    assert _snapshot(tmp_path) == before
    assert not layout.attachments_dir(recording).exists()
    assert not layout.ATTACHMENTS.at(recording).exists()

    added = runtime.dispatch(
        _command(
            "add",
            address=recording.name,
            source_path=str(tmp_path / "sources" / "deck.pdf"),
        )
    )
    assert added.ok
    after_add = _snapshot(tmp_path)
    listed = runtime.dispatch(_command("list", address=recording.name))
    assert listed.ok
    assert _snapshot(tmp_path) == after_add


def test_active_recording_refuses_mutations_but_allows_list(tmp_path, runtime):
    recording = make_recording(tmp_path, "flat")
    source = _source(tmp_path, "deck.pdf", b"deck")
    added = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(source))
    )
    assert added.ok
    attachment_id = added.payload["attachment_id"]
    write_dead_marker(recording)
    listed = runtime.dispatch(_command("list", address=recording.name))
    assert listed.ok and len(listed.payload["items"]) == 1
    refused_add = runtime.dispatch(
        _command(
            "add",
            address=recording.name,
            source_path=str(_source(tmp_path, "more.pdf", b"more")),
        )
    )
    assert refused_add.ok is False
    assert refused_add.error_code is RuntimeErrorCode.INVALID_STATE
    assert refused_add.error == "This recording is still active."
    refused_remove = runtime.dispatch(
        _command("remove", address=recording.name, attachment_id=attachment_id)
    )
    assert refused_remove.ok is False
    assert refused_remove.error_code is RuntimeErrorCode.INVALID_STATE
    assert (
        len(runtime.dispatch(_command("list", address=recording.name)).payload["items"])
        == 1
    )


def test_corrupt_manifest_never_overwritten_and_returns_plain_error(tmp_path, runtime):
    recording = make_recording(tmp_path, "flat")
    manifest = layout.ATTACHMENTS.at(recording)
    raw = b'{"schema": 99, "revision": 0, "items": []}'
    manifest.write_bytes(raw)
    source = _source(tmp_path, "deck.pdf", b"deck")
    for request in (
        _command("list", address=recording.name),
        _command("add", address=recording.name, source_path=str(source)),
        _command("remove", address=recording.name, attachment_id="a" * 32),
    ):
        response = runtime.dispatch(request)
        assert response.ok is False
        assert response.error_code is RuntimeErrorCode.DOCUMENT_VALIDATION
        assert response.error == "The attachments for this recording can't be read."
    assert manifest.read_bytes() == raw
    assert not layout.attachments_dir(recording).exists()


def test_missing_file_unavailable_and_remove_keeps_file(tmp_path, runtime):
    recording = make_recording(tmp_path, "flat")
    source = _source(tmp_path, "deck.pdf", b"deck")
    added = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(source))
    )
    row = added.payload["items"][0]
    stored = layout.attachments_dir(recording) / row["stored_name"]
    stored.unlink()
    listed = runtime.dispatch(_command("list", address=recording.name))
    assert listed.ok and listed.payload["items"][0]["available"] is False

    second_source = _source(tmp_path, "other.pdf", b"other", folder="other")
    second = runtime.dispatch(
        _command("add", address=recording.name, source_path=str(second_source))
    )
    second_row = second.payload["items"][1]
    second_stored = layout.attachments_dir(recording) / second_row["stored_name"]
    removed = runtime.dispatch(
        _command("remove", address=recording.name, attachment_id=second_row["id"])
    )
    assert removed.ok and removed.payload["revision"] == 3
    assert second_stored.is_file()
    missing = runtime.dispatch(
        _command("remove", address=recording.name, attachment_id=second_row["id"])
    )
    assert missing.ok is False
    assert missing.error_code is RuntimeErrorCode.INVALID_COMMAND
    assert missing.error == "That attachment doesn't exist."
    assert second_stored.is_file()


def test_unknown_address_is_unavailable_without_path(tmp_path, runtime):
    response = runtime.dispatch(_command("list", address="does-not-exist"))
    assert response.ok is False
    assert response.error_code is RuntimeErrorCode.UNAVAILABLE
    assert response.error == "That recording isn't available."
    assert str(tmp_path) not in response.error


def test_unexpected_failure_is_bounded_and_logs_no_absolute_path(
    tmp_path, runtime, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    recording = make_recording(tmp_path, "flat")

    def boom(_self):
        raise RuntimeError(f"failure at {tmp_path}")

    monkeypatch.setattr(command_module.AttachmentStore, "load", boom)
    response = runtime.dispatch(_command("list", address=recording.name))
    assert response.ok is False
    assert response.error_code is RuntimeErrorCode.UNAVAILABLE
    assert response.error == "Attachments are unavailable."
    assert str(tmp_path) not in response.error
    assert str(tmp_path) not in caplog.text


def test_wire_message_parses_for_archive_command(tmp_path, runtime):
    recording = make_recording(tmp_path, "flat")
    response = runtime.dispatch(
        {
            "version": 1,
            "command": "recording_attachments",
            "request_id": "attach-1",
            "payload": {"action": "list", "address": recording.name},
        }
    )
    assert response.ok
    assert response.request_id == "attach-1"
    assert response.command == "recording_attachments"
    assert response.payload == {"revision": 0, "items": []}
