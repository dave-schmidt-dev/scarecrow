"""Focused contracts for the transport-neutral runtime value types."""

from scarecrow.native_runtime import (
    CommandName as LegacyCommandName,
)
from scarecrow.native_runtime import (
    RuntimeCommand as LegacyRuntimeCommand,
)
from scarecrow.native_runtime import (
    RuntimeEvent as LegacyRuntimeEvent,
)
from scarecrow.native_runtime import (
    RuntimeResponse as LegacyRuntimeResponse,
)
from scarecrow.runtime_protocol import (
    CommandName,
    EventName,
    RuntimeCommand,
    RuntimeEvent,
    RuntimeResponse,
    RuntimeState,
)


def test_protocol_values_are_reexported_without_duplicate_types() -> None:
    assert LegacyCommandName is CommandName
    assert LegacyRuntimeCommand is RuntimeCommand
    assert LegacyRuntimeEvent is RuntimeEvent
    assert LegacyRuntimeResponse is RuntimeResponse


def test_command_and_event_wire_shapes_remain_stable() -> None:
    command = RuntimeCommand.from_message(
        {
            "version": 1,
            "command": "note",
            "request_id": "r1",
            "payload": {"text": "hello"},
        }
    )
    assert command.name is CommandName.NOTE
    assert command.to_message() == {
        "version": 1,
        "type": "command",
        "command": "note",
        "request_id": "r1",
        "payload": {"text": "hello"},
    }

    event = RuntimeEvent(
        sequence=3,
        name=EventName.STATUS,
        state=RuntimeState.IDLE,
        timestamp=1.5,
        payload={"message": "ready"},
    )
    assert event.to_message()["event"] == "status"
    assert event.to_message()["state"] == "idle"


def test_recording_snapshot_wire_reply_stays_bounded_for_a_long_recording(tmp_path):
    """A real call's snapshot exceeds the frame budget; its identity must not."""
    import json

    from scarecrow.native_runtime.recording_documents import RecordingDocumentsMixin
    from scarecrow.recording_document import DEFAULT_PAGE_BYTES
    from scarecrow.runtime_protocol import RuntimeState

    class SyntheticArchive(RecordingDocumentsMixin):
        state = RuntimeState.IDLE

    directory = tmp_path / "synthetic"
    directory.mkdir()
    (directory / "transcript.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "type": "transcript",
                    "text": f"synthetic line {index} " + "word " * 40,
                    "elapsed": index,
                    "source": "sys",
                }
            )
            + "\n"
            for index in range(400)
        )
    )
    runtime = SyntheticArchive()
    runtime._init_recording_documents(tmp_path)
    try:
        full = runtime.document_store.snapshot_for_job(directory.name, 0).to_dict()
        assert len(json.dumps(full).encode()) > DEFAULT_PAGE_BYTES
        reply = runtime.dispatch_archive_command(
            RuntimeCommand.from_message(
                {
                    "command": "recording_snapshot",
                    "payload": {"recording_id": directory.name, "expected_revision": 0},
                }
            )
        )
        assert reply.ok, reply.error
        assert len(json.dumps(reply.payload).encode()) < 4096
        for key in ("recording_id", "revision", "source_digest", "projection_digest"):
            assert reply.payload[key] == full[key]
        assert "entries" not in reply.payload
        assert "effective_transcript" not in reply.payload
        stale = runtime.dispatch_archive_command(
            RuntimeCommand.from_message(
                {
                    "command": "recording_snapshot",
                    "payload": {"recording_id": directory.name, "expected_revision": 1},
                }
            )
        )
        assert not stale.ok and stale.error_code.value == "stale"
    finally:
        runtime.shutdown_recording_documents()


def test_history_wire_metadata_and_stale_cursor_are_bounded(tmp_path):
    from scarecrow.native_runtime.recording_documents import RecordingDocumentsMixin
    from scarecrow.recording_document import RecordingEntryEdit
    from scarecrow.runtime_protocol import RuntimeState

    class SyntheticArchive(RecordingDocumentsMixin):
        state = RuntimeState.IDLE

    directory = tmp_path / "synthetic"
    directory.mkdir()
    (directory / "transcript.jsonl").write_text(
        '{"type":"transcript","text":"original","elapsed":0}\n'
    )
    runtime = SyntheticArchive()
    runtime._init_recording_documents(tmp_path)
    try:
        doc = runtime.document_store.load_document(directory.name)
        entry = doc.entries[0]
        runtime.document_store.apply_edits(
            directory.name,
            mutation_id="edit",
            expected_revision=0,
            expected_source_sha256=doc.source_sha256,
            edits=[
                RecordingEntryEdit(
                    entry.entry_id,
                    expected_digest=entry.source_digest,
                    text="correction",
                )
            ],
        )
        read = runtime.dispatch_archive_command(
            RuntimeCommand.from_message(
                {
                    "command": "recording_document",
                    "payload": {"session_id": directory.name},
                }
            )
        )
        assert read.ok and read.payload["history_version"] == 2
        assert read.payload["history_metadata"]["retained_count"] == 1
        assert "details" not in read.payload["history"][0]
        stale = runtime.dispatch_archive_command(
            RuntimeCommand.from_message(
                {
                    "command": "recording_document",
                    "payload": {
                        "session_id": directory.name,
                        "cursor": 1,
                        "expected_revision": 0,
                        "expected_source_sha256": doc.source_sha256,
                    },
                }
            )
        )
        assert not stale.ok and stale.error_code.value == "stale"
        invalid = runtime.dispatch_archive_command(
            RuntimeCommand.from_message(
                {
                    "command": "recording_edit",
                    "payload": {
                        "session_id": directory.name,
                        "expected_revision": 1,
                        "expected_source_sha256": doc.source_sha256,
                        "acknowledge_nonundoable": "yes",
                        "mutation_id": "bad",
                        "edits": [],
                    },
                }
            )
        )
        assert not invalid.ok and invalid.error_code.value == "document_validation"
    finally:
        runtime.shutdown_recording_documents()


def test_canonical_voice_and_snapshot_commands_are_archive_operations():
    from scarecrow.runtime_protocol import ARCHIVE_COMMANDS

    for name in (
        "recording_voice_read",
        "recording_voice_assign",
        "recording_voice_preview",
        "recording_voice_bulk_assign",
        "recording_snapshot",
        "recording_summary_select",
        "prior_context",
        "recording_agenda",
        "recording_summary_regenerate",
        "recording_attachments",
    ):
        command = RuntimeCommand.from_message({"command": name, "payload": {}})
        assert command.name in ARCHIVE_COMMANDS
        assert command.to_message()["command"] == name


def test_prior_context_wire_command_has_no_event_or_special_envelope():
    from scarecrow.runtime_protocol import ARCHIVE_COMMANDS

    command = RuntimeCommand.from_message(
        {
            "command": "prior_context",
            "request_id": "prior-1",
            "payload": {
                "action": "decide",
                "expected_recording_key": "rk:" + "a" * 64,
                "target_key": "rk:" + "b" * 64,
                "state": "confirmed",
            },
        }
    )
    assert command.name is CommandName.PRIOR_CONTEXT
    assert command.name in ARCHIVE_COMMANDS
    assert command.to_message() == {
        "version": 1,
        "type": "command",
        "command": "prior_context",
        "request_id": "prior-1",
        "payload": {
            "action": "decide",
            "expected_recording_key": "rk:" + "a" * 64,
            "target_key": "rk:" + "b" * 64,
            "state": "confirmed",
        },
    }
    assert "prior_context" not in {event.value for event in EventName}


def test_summary_regeneration_command_is_in_the_swift_document_allowlist():
    from pathlib import Path

    wire_types = (
        Path(__file__).parents[1]
        / "native/ScarecrowMac/Models/ScarecrowBridgeWireTypes.swift"
    ).read_text()
    assert '"recording_summary_regenerate"' in wire_types


def test_recording_live_event_wire_shape() -> None:
    assert EventName.RECORDING_LIVE.value == "recording_live"
    event = RuntimeEvent(
        sequence=3,
        name=EventName.RECORDING_LIVE,
        state=RuntimeState.IDLE,
        timestamp=1.0,
        payload={"kind": "delta", "recording_id": "r", "seq": 1},
    )
    assert event.to_message()["event"] == "recording_live"
    assert event.to_message()["payload"]["seq"] == 1


def test_optional_capture_wire_projection_is_pure_and_keeps_legacy_unapplied():
    import pytest

    from scarecrow.runtime_protocol import (
        capture_control_projection,
        capture_control_request,
    )

    name = CommandName.CAPTURE_SNAPSHOT
    for invalid in (True, "1", 0, 2, None):
        with pytest.raises(ValueError):
            capture_control_request(name, {"routing_details_version": invalid})
    with pytest.raises(ValueError, match="unexpected"):
        capture_control_request(name, {"unrecognized": True})
    assert capture_control_request(name, {}) == (
        "capture_controls_snapshot",
        (),
        {},
        None,
    )
    assert capture_control_request(name, {"routing_details_version": 1}) == (
        "capture_controls_snapshot",
        (),
        {"routing_details_version": 1},
        1,
    )
    routing = {
        "desired": "include",
        "applied": "include",
        "state": "active",
        "binding": {"state": "verified"},
        "timing": {"availability": "available"},
    }
    source = {"routing": routing, "routing_details_version": 1}
    legacy = capture_control_projection(name, source, None)
    assert "routing_details_version" not in legacy
    assert legacy["routing"]["applied"] is None
    assert legacy["routing"]["state"] == "unsupported"
    assert "binding" not in legacy["routing"]
    assert legacy["routing"]["timing"] == {"availability": "unavailable"}
    assert capture_control_projection(name, source, 1) == source
    assert source["routing"] is routing and routing["applied"] == "include"
