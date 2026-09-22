"""Wire-level runtime values shared by the TUI and native bridge.

This module intentionally imports no capture, audio, or presentation code.  It
owns only the stable enums and serializable value objects that cross the
runtime boundary.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

RUNTIME_PROTOCOL = "scarecrow.native.runtime"
RUNTIME_VERSION = 1
DEFAULT_EVENT_CAPACITY = 256
MAX_EVENT_TEXT = 16_384
MAX_DECISION_WAIT_SECONDS = 300.0
PROCESSING_CONTROL_FILENAME = ".native-processing-control.json"


class RuntimeState(StrEnum):
    """States visible to both presentation layers."""

    IDLE = "idle"
    RECORDING = "recording"
    PAUSED = "paused"
    PROCESSING = "processing"
    STOPPED = "stopped"
    DISCARDED = "discarded"
    ERROR = "error"


class CommandName(StrEnum):
    """Commands understood by the owner."""

    START = "start"
    PAUSE = "pause"
    RESUME = "resume"
    STOP = "stop"
    STOP_WITHOUT_SUMMARY = "stop_without_summary"
    SKIP_PROCESSING = "skip_processing"
    DISCARD_PROCESSING = "discard_processing"
    DISCARD = "discard"
    STATUS = "status"
    SHUTDOWN = "shutdown"
    NAME = "name"
    NOTE = "note"
    CONTEXT = "context"
    TASK = "task"
    SPEAKER = "speaker"
    ANNOTATION_UPDATE = "annotation_update"
    ANNOTATION_DELETE = "annotation_delete"
    ANNOTATIONS = "annotations"
    SPEAKER_RECALL = "speaker_recall"
    FLUSH = "flush"
    MUTE = "mute"
    GAIN = "gain"
    INPUT_DEVICES = "input_devices"
    SWITCH_INPUT = "switch_input"
    DECISION = "decision"
    HEARTBEAT = "heartbeat"
    RECOVER = "recover"


class EventName(StrEnum):
    """Bounded events emitted by the owner."""

    STATUS = "status"
    STATE = "state"
    METER = "meter"
    TRANSCRIPT = "transcript"
    WARNING = "warning"
    ERROR = "error"
    DECISION_REQUEST = "decision_request"
    DECISION_RESULT = "decision_result"
    LIFECYCLE = "lifecycle"
    PIPELINE_FINISHED = "pipeline_finished"


class DecisionKind(StrEnum):
    """Human decisions requested by post-processing or the native shell."""

    SPEAKER = "speaker"
    SUMMARY = "summary"
    TASK = "task"


class RuntimeErrorCode(StrEnum):
    """Stable command failure categories for the bridge."""

    INVALID_COMMAND = "invalid_command"
    INVALID_STATE = "invalid_state"
    BUSY = "busy"
    CAPTURE_FAILURE = "capture_failure"
    TIMEOUT = "timeout"
    SHUTTING_DOWN = "shutting_down"
    UNAVAILABLE = "unavailable"
    STALE = "stale"


def _bounded_text(value: object, *, field_name: str = "text") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    text = value.strip()
    if len(text) > MAX_EVENT_TEXT:
        raise ValueError(f"{field_name} exceeds {MAX_EVENT_TEXT} characters")
    return text


def _request_id(value: object | None = None) -> str:
    if value is None or value == "":
        return uuid.uuid4().hex
    if not isinstance(value, (str, int)):
        raise ValueError("request_id must be a string or integer")
    result = str(value).strip()
    if not result or len(result) > 128:
        raise ValueError("request_id must be non-empty and at most 128 characters")
    return result


@dataclass(frozen=True, slots=True)
class RuntimeCommand:
    """Validated command crossing the TUI/native boundary."""

    name: CommandName
    request_id: str = field(default_factory=_request_id)
    payload: dict[str, object] = field(default_factory=dict)
    version: int = RUNTIME_VERSION

    @classmethod
    def from_message(cls, message: Mapping[str, object]) -> RuntimeCommand:
        if not isinstance(message, Mapping):
            raise ValueError("command must be an object")
        raw_version = message.get(
            "version", message.get("protocol_version", RUNTIME_VERSION)
        )
        if raw_version != RUNTIME_VERSION:
            raise ValueError(f"unsupported runtime version: {raw_version!r}")
        raw_name = message.get("command", message.get("name", message.get("type")))
        if raw_name == "command":
            raw_name = message.get("name", message.get("command"))
        try:
            name = CommandName(str(raw_name))
        except (ValueError, TypeError) as exc:
            raise ValueError(f"unknown command: {raw_name!r}") from exc
        raw_payload = message.get("payload", message.get("data", {}))
        if raw_payload is None:
            raw_payload = {}
        if not isinstance(raw_payload, Mapping):
            raise ValueError("command payload must be an object")
        payload = dict(raw_payload)
        for key, value in message.items():
            if key not in {
                "version",
                "protocol_version",
                "command",
                "name",
                "type",
                "payload",
                "data",
                "request_id",
                "id",
            }:
                payload.setdefault(key, value)
        return cls(
            name=name,
            request_id=_request_id(message.get("request_id", message.get("id"))),
            payload=payload,
            version=int(raw_version),
        )

    def to_message(self) -> dict[str, object]:
        return {
            "version": self.version,
            "type": "command",
            "command": self.name.value,
            "request_id": self.request_id,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    """One bounded, serializable live event."""

    sequence: int
    name: EventName
    state: RuntimeState
    timestamp: float
    payload: dict[str, object] = field(default_factory=dict)
    version: int = RUNTIME_VERSION

    def to_message(self) -> dict[str, object]:
        return {
            "version": self.version,
            "type": "event",
            "sequence": self.sequence,
            "event": self.name.value,
            "state": self.state.value,
            "timestamp": self.timestamp,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True, slots=True)
class RuntimeResponse:
    """Typed command response returned by the runtime coordinator."""

    request_id: str
    ok: bool
    state: RuntimeState
    payload: dict[str, object] = field(default_factory=dict)
    error_code: RuntimeErrorCode | None = None
    error: str | None = None
    version: int = RUNTIME_VERSION
    command: str = ""

    def to_message(self) -> dict[str, object]:
        body: dict[str, object] = {
            "version": self.version,
            "type": "response",
            "request_id": self.request_id,
            "ok": self.ok,
            "state": self.state.value,
            "payload": dict(self.payload),
        }
        if self.command:
            body["command"] = self.command
        if self.error_code is not None:
            body["error_code"] = self.error_code.value
        if self.error is not None:
            body["error"] = self.error
        return body


@dataclass(frozen=True, slots=True)
class DecisionRequest:
    """A typed request for a speaker, summary, or task decision."""

    request_id: str
    kind: DecisionKind
    prompt: str
    options: tuple[str, ...] = ()
    context: dict[str, object] = field(default_factory=dict)
    version: int = RUNTIME_VERSION

    def to_payload(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "kind": self.kind.value,
            "prompt": self.prompt,
            "options": list(self.options),
            "context": dict(self.context),
        }


@dataclass(frozen=True, slots=True)
class DecisionResult:
    """Validated answer to a :class:`DecisionRequest`."""

    request_id: str
    kind: DecisionKind
    value: object
    accepted: bool = True
    note: str | None = None


__all__ = [
    "DEFAULT_EVENT_CAPACITY",
    "MAX_DECISION_WAIT_SECONDS",
    "MAX_EVENT_TEXT",
    "PROCESSING_CONTROL_FILENAME",
    "RUNTIME_PROTOCOL",
    "RUNTIME_VERSION",
    "CommandName",
    "DecisionKind",
    "DecisionRequest",
    "DecisionResult",
    "EventName",
    "RuntimeCommand",
    "RuntimeErrorCode",
    "RuntimeEvent",
    "RuntimeResponse",
    "RuntimeState",
    "_bounded_text",
    "_request_id",
]
