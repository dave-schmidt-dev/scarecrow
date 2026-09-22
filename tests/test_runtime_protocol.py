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
