"""Wire-level runtime values shared by the TUI and native bridge.

Wire values are independent of capture, audio, and presentation code.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from scarecrow.meeting_types import normalize_meeting_type
from scarecrow.mic_speaker_defaults import (
    normalize_mic_speaker_default_identity,
    normalize_mic_speaker_defaults,
)
from scarecrow.recording_document_wire import (
    budget_document_response_payload as budget_document_response_payload,
)
from scarecrow.runtime_commands import (
    ARCHIVE_COMMANDS,
    VOICE_CLIP_COMMANDS,
    VOICE_INFERENCE_COMMANDS,
    CommandName,
)
from scarecrow.session_layout import NATIVE_PROCESSING_CONTROL

RUNTIME_PROTOCOL = "scarecrow.native.runtime"
RUNTIME_VERSION = 1
DEFAULT_EVENT_CAPACITY = 256
MAX_EVENT_TEXT = 16_384
MAX_DECISION_WAIT_SECONDS = 300.0
PROCESSING_CONTROL_FILENAME = NATIVE_PROCESSING_CONTROL.name
PROCESSING_STEP_HEARTBEAT_SECONDS = 5.0
MAX_PROCESSING_STEP_TEXT = 200


class RuntimeState(StrEnum):
    """States visible to both presentation layers."""

    IDLE = "idle"
    RECORDING = "recording"
    PAUSED = "paused"
    PROCESSING = "processing"
    STOPPED = "stopped"
    DISCARDED = "discarded"
    ERROR = "error"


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
    RECORDING_AUDIO_REPAIRED = "recording_audio_repaired"
    PIPELINE_FINISHED = "pipeline_finished"
    RECORDING_LIVE = "recording_live"
    LIVE_SPEAKERS = "live_speakers"
    # Only to a client that opted in at hello (native_bridge/live_speaker_deltas.py).
    LIVE_SPEAKERS_DELTA = "live_speakers_delta"
    LIVE_SUMMARY = "live_summary"
    TRANSCRIPT_FORMAT = "transcript_format"
    ENRICHMENT = "enrichment"
    PROCESSING_STEP = "processing_step"
    AGENDA = "agenda"


class ProcessingStepName(StrEnum):
    """Process steps, declared in their fixed display order."""

    ADMISSION = "admission"
    DIARIZE = "diarize"
    SPEAKER_REVIEW = "speaker_review"
    GENERATE = "generate"
    REVIEW = "review"
    PUBLISH = "publish"
    COMPRESS = "compress"


PROCESSING_STEP_ORDER = tuple(ProcessingStepName)


class ProcessingStepState(StrEnum):
    """State of one Process step; ``waiting`` means blocked on a human decision."""

    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


TERMINAL_STEP_STATES = frozenset(
    {ProcessingStepState.DONE, ProcessingStepState.FAILED, ProcessingStepState.SKIPPED}
)


COMPONENT_COMMANDS = frozenset(
    {
        CommandName.COMPONENT_LIST,
        CommandName.COMPONENT_STATUS,
        CommandName.COMPONENT_SETTINGS,
        CommandName.COMPONENT_SELECT,
        CommandName.COMPONENT_INSPECT,
        CommandName.COMPONENT_CLEAR,
    }
)

# Strict-envelope commands: integer version and object payload are mandatory.
_STRICT_COMMANDS = (
    COMPONENT_COMMANDS
    | VOICE_CLIP_COMMANDS
    | VOICE_INFERENCE_COMMANDS
    | {CommandName.RECORDING_ENRICHMENT, CommandName.RECORDING_AGENDA}
)


class DecisionKind(StrEnum):
    """Human decisions requested by post-processing or the native shell."""

    SPEAKER = "speaker"
    SUMMARY = "summary"
    TASK = "task"


class RuntimeErrorCode(StrEnum):
    """Stable command failure categories for the bridge."""

    INVALID_COMMAND = "invalid_command"
    INVALID_STATE = "invalid_state"
    DOCUMENT_VALIDATION = "document_validation"
    DOCUMENT_CAPACITY = "document_capacity"
    NONUNDOABLE_ACKNOWLEDGEMENT_REQUIRED = "nonundoable_acknowledgement_required"
    BUSY = "busy"
    CAPTURE_FAILURE = "capture_failure"
    TIMEOUT = "timeout"
    SHUTTING_DOWN = "shutting_down"
    UNAVAILABLE = "unavailable"
    STALE = "stale"
    TRANSCRIPT_CHANGED = "transcript_changed"
    TRANSCRIPTION_GAP = "transcription_gap"


class RuntimeCommandError(RuntimeError):
    """Expected, typed command failure raised by the concrete executor."""

    def __init__(self, code: RuntimeErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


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


CAPTURE_ROUTING_DETAILS_CAPABILITY = "capture_routing_details_v1"


def capture_routing_details_version(payload: Mapping[str, object]) -> int | None:
    """Validate optional presentation negotiation, never routing authorization."""
    if "routing_details_version" not in payload:
        return None
    value = payload["routing_details_version"]
    if type(value) is not int or value != 1:
        raise ValueError("routing_details_version must be integer 1")
    return value


def capture_control_request(name: CommandName, payload: Mapping[str, object]):
    """Validate wire fields and decode arguments; never invoke an owner effect."""
    action = {
        CommandName.CAPTURE_SNAPSHOT: "capture_controls_snapshot",
        CommandName.CAPTURE_PREFERENCES: "capture_preferences",
        CommandName.CAPTURE_INVENTORY: "capture_inventory",
        CommandName.CAPTURE_PREFERENCES_UPDATE: "update_capture_preferences",
    }[name]
    detailed = None
    if name in (CommandName.CAPTURE_SNAPSHOT, CommandName.CAPTURE_PREFERENCES_UPDATE):
        detailed = capture_routing_details_version(payload)
        allowed = {"routing_details_version"}
        if name is CommandName.CAPTURE_PREFERENCES_UPDATE:
            allowed |= {"changes", "expected_revision"}
        if set(payload) - allowed:
            raise ValueError("unexpected capture control payload field")
    if name is CommandName.CAPTURE_SNAPSHOT:
        return (
            action,
            (),
            ({"routing_details_version": 1} if detailed == 1 else {}),
            detailed,
        )
    if name is CommandName.CAPTURE_PREFERENCES:
        return action, (), {}, detailed
    if name is CommandName.CAPTURE_INVENTORY:
        return action, (payload.get("expected_revision"),), {}, detailed
    changes = payload.get("changes")
    if not isinstance(changes, Mapping):
        raise ValueError("changes must be an object")
    return action, (changes, payload.get("expected_revision")), {}, detailed


def capture_control_projection(
    name: CommandName, result: Mapping[str, object], detailed: int | None
) -> dict[str, object]:
    """Project negotiated diagnostics without upgrading legacy routing evidence."""
    result = dict(result)
    if name not in (
        CommandName.CAPTURE_SNAPSHOT,
        CommandName.CAPTURE_PREFERENCES_UPDATE,
    ):
        return result
    if detailed == 1:
        result["routing_details_version"] = 1
    else:
        result.pop("routing_details_version", None)
        routing = result.get("routing")
        if isinstance(routing, Mapping):
            result["routing"] = {
                "desired": routing.get("desired"),
                "applied": None,
                "state": "unsupported",
                "error": routing.get("error")
                if routing.get("state") == "unsupported"
                else "app routing details unavailable on this client",
                "timing": routing.get("timing")
                if routing.get("timing", {}).get("availability") == "unavailable"
                else {"availability": "unavailable"},
            }
    return result


@dataclass(frozen=True, slots=True)
class RuntimeCommand:
    """Validated command crossing the TUI/native boundary."""

    name: CommandName
    request_id: str = field(default_factory=_request_id)
    payload: dict[str, object] = field(default_factory=dict)
    version: int = RUNTIME_VERSION

    def __post_init__(self) -> None:
        """Reject invalid meeting types before a START or MEETING_TYPE
        command reaches capture.
        """
        if self.name is CommandName.START and "mic_speaker_defaults" in self.payload:
            normalize_mic_speaker_defaults(self.payload["mic_speaker_defaults"])
        if (
            self.name is CommandName.START
            and "mic_speaker_default_identity" in self.payload
        ):
            normalize_mic_speaker_default_identity(
                self.payload["mic_speaker_default_identity"]
            )
        if self.name is CommandName.START and "automatic_report" in self.payload:
            val = self.payload["automatic_report"]
            if type(val) is not bool:
                raise ValueError("automatic_report must be a boolean")
        if (
            self.name is CommandName.START
            and "automatic_report_template" in self.payload
        ):
            tmpl = self.payload["automatic_report_template"]
            if (
                not isinstance(tmpl, str)
                or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", tmpl) is None
            ):
                raise ValueError(
                    "automatic_report_template must be a valid template id"
                )
            if self.payload.get("automatic_report", False) is not True:
                raise ValueError(
                    "automatic_report_template requires automatic_report opt-in"
                )
        if self.name is CommandName.MEETING_TYPE:
            value = self.payload.get("meeting_type")
            if not isinstance(value, str):
                raise ValueError("meeting_type must be one of: general, class, work")
            normalize_meeting_type(value, strict=True)
            return
        if self.name is not CommandName.START or "meeting_type" not in self.payload:
            return
        value = self.payload["meeting_type"]
        if not isinstance(value, str):
            raise ValueError("meeting_type must be one of: general, class, work")
        normalize_meeting_type(value, strict=True)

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
        if name in _STRICT_COMMANDS and type(raw_version) is not int:
            raise ValueError("component/clip version must be an integer")
        raw_payload = message.get("payload", message.get("data", {}))
        if raw_payload is None:
            if name in _STRICT_COMMANDS:
                raise ValueError("component/clip payload must be an object")
            raw_payload = {}
        if not isinstance(raw_payload, Mapping):
            raise ValueError("command payload must be an object")
        payload = dict(raw_payload)
        for key, value in message.items():
            # The bridge envelope is transport metadata, never a command
            # argument: the Mac client sends ``protocol`` on every command and
            # ``recording_document_epoch`` (fenced by the bridge) on document
            # commands, and strict payload validators reject unknown keys.
            if key not in {
                "protocol",
                "recording_document_epoch",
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
    state_sequence: int | None = None

    def to_message(self) -> dict[str, object]:
        body: dict[str, object] = {
            "version": self.version,
            "type": "response",
            "request_id": self.request_id,
            "ok": self.ok,
            "state": self.state.value,
            "payload": dict(self.payload),
        }
        if self.state_sequence is not None:
            body["state_sequence"] = self.state_sequence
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
class ProcessingStepUpdate:
    """One validated ``processing_step`` payload (wire shape: processing_steps)."""

    step: ProcessingStepName
    state: ProcessingStepState
    index: int
    total: int
    detail: str = ""
    elapsed_s: float = 0.0
    error: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.step, ProcessingStepName):
            raise ValueError("step must be a ProcessingStepName")
        if not isinstance(self.state, ProcessingStepState):
            raise ValueError("state must be a ProcessingStepState")
        if type(self.index) is not int or type(self.total) is not int:
            raise ValueError("index and total must be integers")
        if not 1 <= self.index <= self.total:
            raise ValueError("index must be within 1..total")
        if type(self.elapsed_s) not in (int, float) or not (
            math.isfinite(self.elapsed_s) and self.elapsed_s >= 0
        ):
            raise ValueError("elapsed_s must be a finite non-negative number")
        for name, value in (("detail", self.detail), ("error", self.error)):
            if value is None and name == "error":
                continue
            if not isinstance(value, str) or len(value) > MAX_PROCESSING_STEP_TEXT:
                raise ValueError(
                    f"{name} must be a string of at most "
                    f"{MAX_PROCESSING_STEP_TEXT} characters"
                )
        if (self.error is not None) != (self.state is ProcessingStepState.FAILED):
            raise ValueError("error is required for, and only for, a failed step")

    def to_payload(self) -> dict[str, object]:
        return {
            "step": self.step.value,
            "state": self.state.value,
            "index": self.index,
            "total": self.total,
            "detail": self.detail,
            "elapsed_s": float(self.elapsed_s),
            "error": self.error,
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
    "ARCHIVE_COMMANDS",
    "DEFAULT_EVENT_CAPACITY",
    "MAX_DECISION_WAIT_SECONDS",
    "MAX_EVENT_TEXT",
    "MAX_PROCESSING_STEP_TEXT",
    "PROCESSING_CONTROL_FILENAME",
    "PROCESSING_STEP_HEARTBEAT_SECONDS",
    "PROCESSING_STEP_ORDER",
    "RUNTIME_PROTOCOL",
    "RUNTIME_VERSION",
    "TERMINAL_STEP_STATES",
    "CommandName",
    "DecisionKind",
    "DecisionRequest",
    "DecisionResult",
    "EventName",
    "ProcessingStepName",
    "ProcessingStepState",
    "ProcessingStepUpdate",
    "RuntimeCommand",
    "RuntimeErrorCode",
    "RuntimeEvent",
    "RuntimeResponse",
    "RuntimeState",
    "_bounded_text",
    "_request_id",
]
