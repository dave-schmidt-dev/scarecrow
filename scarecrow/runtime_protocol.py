"""Wire-level runtime values shared by the TUI and native bridge.

This module intentionally imports no capture, audio, or presentation code.  It
owns only the stable enums and serializable value objects that cross the
runtime boundary.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from scarecrow.meeting_types import normalize_meeting_type
from scarecrow.mic_speaker_defaults import (
    normalize_mic_speaker_default_identity,
    normalize_mic_speaker_defaults,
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
    MEETING_TYPE = "meeting_type"
    SPEAKER = "speaker"
    ANNOTATION_UPDATE = "annotation_update"
    ANNOTATION_DELETE = "annotation_delete"
    ANNOTATIONS = "annotations"
    SPEAKER_RECALL = "speaker_recall"
    FLUSH = "flush"
    MUTE = "mute"
    GAIN = "gain"
    COMPONENT_LIST = "component_list"
    COMPONENT_STATUS = "component_status"
    COMPONENT_SETTINGS = "component_settings"
    COMPONENT_SELECT = "component_select"
    COMPONENT_INSPECT = "component_inspect"
    COMPONENT_CLEAR = "component_clear"
    CAPTURE_SNAPSHOT = "capture_snapshot"
    CAPTURE_PREFERENCES = "capture_preferences"
    CAPTURE_PREFERENCES_UPDATE = "capture_preferences_update"
    CAPTURE_INVENTORY = "capture_inventory"
    INPUT_DEVICES = "input_devices"
    SWITCH_INPUT = "switch_input"
    DECISION = "decision"
    RECORDING_DOCUMENT = "recording_document"
    RECORDING_READ = "recording_read"
    RECORDING_EDIT = "recording_edit"
    RECORDING_UNDO = "recording_undo"
    RECORDING_SEARCH = "recording_search"
    RECORDING_VOICE_READ = "recording_voice_read"
    RECORDING_VOICE_ASSIGN = "recording_voice_assign"
    RECORDING_SNAPSHOT = "recording_snapshot"
    RECORDING_EXPORT = "recording_export"
    RECORDING_TRASH_PREPARE = "recording_trash_prepare"
    RECORDING_TRASH_STATUS = "recording_trash_status"
    RECORDING_TRASH_MOVE = "recording_trash_move"
    RECORDING_TRASH_RESULT = "recording_trash_result"
    RECORDING_TRASH_RECONCILE = "recording_trash_reconcile"
    RECORDING_REPORT_TEMPLATES = "recording_report_templates"
    RECORDING_REPORT_SUBMIT = "recording_report_submit"
    RECORDING_REPORT_STATUS = "recording_report_status"
    RECORDING_REPORT_CANCEL = "recording_report_cancel"
    RECORDING_SUMMARY_SELECT = "recording_summary_select"
    RECORDING_SUMMARY_ADMIT = "recording_summary_admit"
    RECORDING_SUMMARY_REGENERATE = "recording_summary_regenerate"
    RECORDING_SUMMARY_LIST = "recording_summary_list"
    RECORDING_SUMMARY_READ = "recording_summary_read"
    RECORDING_ENRICHMENT = "recording_enrichment"
    PRIOR_CONTEXT = "prior_context"
    ARCHIVE_JOB_ADMIT = "archive_job_admit"
    ARCHIVE_JOB_START = "archive_job_start"
    ARCHIVE_JOB_STATUS = "archive_job_status"
    ARCHIVE_JOB_CANCEL = "archive_job_cancel"
    VOICE_CLIP_OPEN = "voice_clip_open"
    VOICE_CLIP_PAGE = "voice_clip_page"
    VOICE_CLIP_CANCEL = "voice_clip_cancel"
    VOICE_INFERENCE_SUBMIT = "voice_inference_submit"
    VOICE_INFERENCE_STATUS = "voice_inference_status"
    VOICE_INFERENCE_CANCEL = "voice_inference_cancel"
    VOICE_INFERENCE_STOP = "voice_inference_stop"
    RECORDING_VOICE_REFERENCE = "recording_voice_reference"
    HEARTBEAT = "heartbeat"
    RECOVER = "recover"
    LIVE_SPEAKER_OP = "live_speaker_op"
    LIVE_SUMMARY_SNAPSHOT = "live_summary_snapshot"


VOICE_CLIP_COMMANDS = frozenset(
    {
        CommandName.VOICE_CLIP_OPEN,
        CommandName.VOICE_CLIP_PAGE,
        CommandName.VOICE_CLIP_CANCEL,
    }
)

VOICE_INFERENCE_COMMANDS = frozenset(
    {
        CommandName.VOICE_INFERENCE_SUBMIT,
        CommandName.VOICE_INFERENCE_STATUS,
        CommandName.VOICE_INFERENCE_CANCEL,
        CommandName.VOICE_INFERENCE_STOP,
        CommandName.RECORDING_VOICE_REFERENCE,
    }
)

ARCHIVE_COMMANDS = frozenset(
    {
        CommandName.ARCHIVE_JOB_ADMIT,
        CommandName.ARCHIVE_JOB_START,
        CommandName.ARCHIVE_JOB_STATUS,
        CommandName.ARCHIVE_JOB_CANCEL,
        CommandName.RECORDING_DOCUMENT,
        CommandName.RECORDING_READ,
        CommandName.RECORDING_EDIT,
        CommandName.RECORDING_UNDO,
        CommandName.RECORDING_SEARCH,
        CommandName.RECORDING_VOICE_READ,
        CommandName.RECORDING_VOICE_ASSIGN,
        CommandName.RECORDING_SNAPSHOT,
        CommandName.RECORDING_EXPORT,
        CommandName.RECORDING_TRASH_PREPARE,
        CommandName.RECORDING_TRASH_STATUS,
        CommandName.RECORDING_TRASH_MOVE,
        CommandName.RECORDING_TRASH_RESULT,
        CommandName.RECORDING_TRASH_RECONCILE,
        CommandName.RECORDING_REPORT_TEMPLATES,
        CommandName.RECORDING_REPORT_SUBMIT,
        CommandName.RECORDING_REPORT_STATUS,
        CommandName.RECORDING_REPORT_CANCEL,
        CommandName.RECORDING_SUMMARY_SELECT,
        CommandName.RECORDING_SUMMARY_ADMIT,
        CommandName.RECORDING_SUMMARY_REGENERATE,
        CommandName.RECORDING_SUMMARY_LIST,
        CommandName.RECORDING_SUMMARY_READ,
        CommandName.PRIOR_CONTEXT,
        CommandName.RECORDING_ENRICHMENT,
    }
)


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
    RECORDING_LIVE = "recording_live"
    LIVE_SPEAKERS = "live_speakers"
    # Only to a client that opted in at hello (native_bridge/live_speaker_deltas.py).
    LIVE_SPEAKERS_DELTA = "live_speakers_delta"
    LIVE_SUMMARY = "live_summary"
    TRANSCRIPT_FORMAT = "transcript_format"
    ENRICHMENT = "enrichment"
    PROCESSING_STEP = "processing_step"


class ProcessingStepName(StrEnum):
    """Process steps, declared in their fixed display order."""

    ADMISSION = "admission"
    COMPRESS = "compress"
    DIARIZE = "diarize"
    SPEAKER_REVIEW = "speaker_review"
    GENERATE = "generate"
    REVIEW = "review"
    PUBLISH = "publish"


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
    | {CommandName.RECORDING_ENRICHMENT}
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
    TRANSCRIPTION_GAP = "transcription_gap"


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


def budget_document_response_payload(
    doc,
    cursor: int,
    byte_budget: int,
    request_id: str,
    command_name: str,
    state_str: str,
    recovered_intervals: list[dict] | None = None,
    recovered_intervals_identity: dict | None = None,
) -> dict[str, object]:
    """Page all sections using the actual encoded bridge response size."""
    from .native_bridge.framing import BRIDGE_PROTOCOL, encode_frame
    from .recording_document import (
        MAX_DOCUMENT_BYTES,
        MAX_FRAME_BYTES,
        DocumentCapacityError,
        DocumentValidationError,
    )

    units = [("entries", e.to_dict()) for e in doc.entries]
    units += [("history", h.to_dict()) for h in doc.history]
    units += [("receipts", r.to_dict()) for r in doc.receipts]
    units += [
        ("retained_corrections", {"entry_id": k, **v})
        for k, v in doc.retained_corrections.items()
    ]
    summary = doc.summary_text or ""
    units += [
        ("summary_chunks", summary[i : i + 8192]) for i in range(0, len(summary), 8192)
    ]
    if recovered_intervals is not None:
        if not isinstance(recovered_intervals_identity, dict) or set(
            recovered_intervals_identity
        ) != {"state", "sha256"}:
            raise DocumentValidationError("invalid recovered interval identity")
        sidecar_state = recovered_intervals_identity["state"]
        sidecar_sha = recovered_intervals_identity["sha256"]
        valid_sha = (
            isinstance(sidecar_sha, str)
            and len(sidecar_sha) == 64
            and all(character in "0123456789abcdef" for character in sidecar_sha)
        )
        if (
            not isinstance(sidecar_state, str)
            or sidecar_state
            not in {
                "absent",
                "present",
                "unavailable",
            }
            or (sidecar_state == "present" and not valid_sha)
            or (sidecar_state != "present" and sidecar_sha is not None)
        ):
            raise DocumentValidationError("invalid recovered interval identity")
        if not isinstance(recovered_intervals, list) or len(recovered_intervals) > 512:
            raise DocumentCapacityError("recovered interval capacity exceeded")
        seen_ids = set()
        previous_start = -math.inf

        def finite_number(value):
            try:
                return type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                return False

        for row in recovered_intervals:
            if not isinstance(row, dict) or set(row) != {
                "interval_id",
                "start_s",
                "duration_s",
                "text",
            }:
                raise DocumentValidationError("invalid recovered interval row")
            interval_id, start, duration, text = (
                row["interval_id"],
                row["start_s"],
                row["duration_s"],
                row["text"],
            )
            if (
                not isinstance(interval_id, str)
                or not interval_id
                or len(interval_id.encode("utf-8")) > 128
                or interval_id in seen_ids
                or not finite_number(start)
                or start < previous_start
                or not finite_number(duration)
                or duration < 0
                or not isinstance(text, str)
                or len(text.encode("utf-8")) > 32_000
                or "\x00" in text
            ):
                raise DocumentValidationError("invalid recovered interval row")
            seen_ids.add(interval_id)
            previous_start = start
        if recovered_intervals and sidecar_state != "present":
            raise DocumentValidationError("recovered rows require a present sidecar")
        units += [("recovered_intervals", row) for row in recovered_intervals]
    if type(cursor) is not int or cursor < 0 or cursor > len(units):
        raise DocumentValidationError("invalid document cursor")
    if type(byte_budget) is not int or byte_budget <= 0:
        raise DocumentValidationError("invalid byte budget")
    budget = min(byte_budget, MAX_FRAME_BYTES)
    payload = {
        **doc.to_summary_dict(),
        "session_id": doc.session_id,
        "source_sha256": doc.source_sha256,
        "revision": doc.revision,
        "has_conflict": doc.has_conflict,
        "conflict_reason": doc.conflict_reason,
        "is_read_only": doc.is_read_only,
        "entries": [],
        "history": [],
        **(
            {"history_version": 2, "history_metadata": doc.history_metadata()}
            if doc.correction_state_available
            else {"history_version": 1}
        ),
        "receipts": [],
        "retained_corrections": [],
        "summary_chunks": [],
        "summary_available": doc.summary_text is not None,
        "next_cursor": None,
        "has_more": False,
    }
    if recovered_intervals is not None:
        payload["recovered_intervals"] = []
        payload["recovered_intervals_identity"] = recovered_intervals_identity

    def size() -> int:
        response = RuntimeResponse(
            request_id=request_id,
            command=command_name,
            ok=True,
            state=RuntimeState(state_str),
            payload=payload,
        )
        return len(
            encode_frame(
                {"protocol": BRIDGE_PROTOCOL, **response.to_message()},
                max_bytes=MAX_DOCUMENT_BYTES * 2,
            )
        )

    idx = cursor
    payload["has_more"] = idx < len(units)
    payload["next_cursor"] = idx if idx < len(units) else None
    if size() > budget:
        raise DocumentCapacityError("byte budget too small for response envelope")
    while idx < len(units):
        section, value = units[idx]
        payload[section].append(value)
        payload["has_more"] = idx + 1 < len(units)
        payload["next_cursor"] = idx + 1 if idx + 1 < len(units) else None
        if size() > budget:
            payload[section].pop()
            payload["has_more"] = True
            payload["next_cursor"] = idx
            if idx == cursor:
                raise DocumentCapacityError(
                    f"{section} row exceeds complete frame budget"
                )
            break
        idx += 1
    return payload
