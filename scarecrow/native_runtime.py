"""Headless Scarecrow runtime shared by the TUI and native bridge.

The Textual application and the native macOS shell are presentation layers.
This module owns the small, thread-safe command/event boundary between them:
one capture owner, typed lifecycle commands, bounded live events, and typed
speaker/summary/task decisions.  Hardware is deliberately injected so this
module can be tested without a microphone, terminal, or speech model.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from scarecrow.aec_recovery import (
    AECObservation,
    AECRecoveryDecision,
    AECRecoveryOutcome,
    AECRecoveryPolicy,
)
from scarecrow.annotations import active_annotations, project_annotations

log = logging.getLogger(__name__)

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


class AECReplacementError(RuntimeError):
    """A tier-2 rebuild that a later attempt could still win.

    Distinct from ``_build_fresh_aec`` returning None, which means the
    aggregate itself is gone and no retry can succeed. Conflating the two
    abandons echo cancellation for the session on the first transient
    failure, which is the defect tiered recovery exists to avoid.
    """


class RebuildGenerationGuard:
    """Thread-safe epoch guard for asynchronous capture rebuilds."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0

    @property
    def current(self) -> int:
        with self._lock:
            return self._generation

    def advance(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def set(self, value: int) -> None:
        with self._lock:
            self._generation = int(value)

    def accepts(self, generation: int) -> bool:
        return generation == self.current


@dataclass(slots=True)
class _PreparedInputSwitch:
    """Replacement resources built off-lock and awaiting epoch validation."""

    mic_recorder: object
    aec_capture: object | None
    actual_device_id: int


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


def _attempted_command(command: object) -> str:
    """The command name a rejected frame claimed to be, or "".

    Reported verbatim rather than validated: an unroutable error should still
    be attributable to whatever the sender said it was sending.
    """
    if isinstance(command, RuntimeCommand):
        return command.name.value
    if isinstance(command, Mapping):
        raw = command.get("command", command.get("name"))
        if isinstance(raw, str):
            return raw.strip()[:64]
    return ""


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
        # Accept compact native frames such as {"command":"note","text":"..."}
        # while preserving a single canonical payload internally.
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
    """Typed command response returned by :meth:`RuntimeCoordinator.dispatch`."""

    request_id: str
    ok: bool
    state: RuntimeState
    payload: dict[str, object] = field(default_factory=dict)
    error_code: RuntimeErrorCode | None = None
    error: str | None = None
    version: int = RUNTIME_VERSION
    #: The command this answers.  A client correlates on ``request_id``, but
    #: it also has to know *what kind* of answer it is holding: an error
    #: carries no payload, and several payloads are shaped alike, so without
    #: this a reply can only be identified by guessing at its contents.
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


#: Operator-facing names for the two capture sources, matching the TUI's mute
#: and gain banners.
_SOURCE_LABELS: dict[str, str] = {"mic": "Mic", "sys": "System audio"}

#: Canonical annotation tags, shared by the persisted ``note`` event and the
#: event-lane echo so a saved note reads the same on disk and on screen.
ANNOTATION_TAGS: dict[str, str] = {
    "name": "NAME",
    "note": "NOTE",
    "context": "CONTEXT",
    "task": "TASK",
    "speaker": "SPEAKERS",
}

#: Reverse of :data:`ANNOTATION_TAGS`, for replaying a projection to a client
#: that addresses annotations by their create command.
_COMMAND_FOR_TAG: dict[str, str] = {tag: kind for kind, tag in ANNOTATION_TAGS.items()}


def _annotation_snapshot_item(note: Mapping[str, object]) -> dict[str, object]:
    """Shape one projected note for a client, with its create command name.

    The tag -> command mapping is done here rather than in the client: the
    canonical tags are defined in this module, and two implementations of the
    same mapping is one implementation too many. Legacy notes with no
    ``annotation_id`` are filtered out by the caller — the client cannot target
    what it cannot address, and offering it an unaddressable row would invite
    an edit that can never be applied.
    """
    tag = str(note.get("tag", ""))
    return {
        "annotation_id": note.get("annotation_id"),
        "command": _COMMAND_FOR_TAG.get(tag, "note"),
        "tag": tag,
        "text": note.get("text", ""),
        "elapsed": note.get("elapsed", 0),
        "source": note.get("source", ""),
    }


def _null_speaker_recall() -> dict[str, object]:
    """The "no prior session" speaker-recall answer shared by every owner."""
    return {"hint": None, "prior_session": None}


@runtime_checkable
class CaptureOwner(Protocol):
    """Minimal capture lifecycle owned by the coordinator."""

    def start(self, payload: Mapping[str, object]) -> object: ...

    def pause(self) -> object: ...

    def resume(self) -> object: ...

    def stop(self) -> object: ...

    def discard(self) -> object: ...

    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object: ...

    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object: ...

    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object: ...

    def annotation_snapshot(self) -> object: ...

    def recall_speaker_hint(self) -> object: ...

    def force_flush(self) -> object: ...

    def set_muted(self, source: str, muted: bool) -> object: ...

    def set_gain(self, source: str, preset: str) -> object: ...

    def input_devices(self) -> object: ...

    def switch_input(self, device_id: int) -> object: ...


class DecisionAdapter(Protocol):
    """Presentation-specific decision sink."""

    def request(self, request: DecisionRequest) -> DecisionResult | None: ...


class NullCaptureOwner:
    """Safe default used by protocol tests and status-only clients."""

    skip_summary: bool = False
    word_count: int = 0

    def start(self, payload: Mapping[str, object]) -> object:
        return None

    def pause(self) -> object:
        return None

    def resume(self) -> object:
        return None

    def stop(self) -> object:
        return None

    def discard(self) -> object:
        return None

    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object:
        return {
            "kind": kind,
            "text": text,
            "source": source,
            "annotation_id": annotation_id,
        }

    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object:
        return {
            "annotation_id": annotation_id,
            "operation_id": operation_id,
            "text": text,
            "source": source,
        }

    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object:
        return {
            "annotation_id": annotation_id,
            "operation_id": operation_id,
            "source": source,
        }

    def recall_speaker_hint(self) -> object:
        return _null_speaker_recall()

    def force_flush(self) -> object:
        return None

    def set_muted(self, source: str, muted: bool) -> object:
        return {"source": source, "muted": muted}

    def set_gain(self, source: str, preset: str) -> object:
        return {"source": source, "preset": preset}

    def input_devices(self) -> object:
        return []

    def switch_input(self, device_id: int) -> object:
        return {"device_id": device_id}


class ScarecrowHeadlessCaptureOwner:
    """Own real Scarecrow capture, batching, recovery, and teardown.

    This is the concrete owner used by the native bridge and can also be
    embedded by the TUI.  Imports of audio/model implementations stay lazy so
    protocol tests do not open devices or require a speech daemon.  Factories
    are injectable for deterministic tests, but the default path constructs
    the same ``Session``/``AudioRecorder``/AEC/aggregate stack as Scarecrow's
    attended recorder.
    """

    _WARMUP_SECONDS = 10.0
    _CAPTURE_STALE_SECONDS = 2.0
    # Writers get twice the callback deadline so normal queue scheduling and
    # short filesystem flushes cannot outpace a healthy capture false-positive.
    _WRITER_STALE_SECONDS = 4.0
    _RECOVERY_BACKOFF_SECONDS = 3.0
    _MAX_RECOVERY_ATTEMPTS = 3

    def __init__(
        self,
        *,
        cfg=None,
        transcriber=None,
        sys_audio: bool = True,
        mic_muted: bool = False,
        sys_muted: bool = False,
        mic_tap_handle: object | None = None,
        session_factory: Callable[..., object] | None = None,
        recorder_factory: Callable[..., object] | None = None,
        sys_capture_factory: Callable[..., object] | None = None,
        aec_factory: Callable[..., object] | None = None,
        batch_factory: Callable[..., object] | None = None,
        device_provider: Callable[[], object] | None = None,
        input_switcher: Callable[[int], object] | None = None,
        backend: CaptureOwner | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._transcriber = transcriber
        self._sys_audio = bool(sys_audio)
        self._mic_muted = bool(mic_muted)
        self._sys_muted = bool(sys_muted)
        self._mic_tap_handle = mic_tap_handle
        self._session_factory = session_factory
        self._recorder_factory = recorder_factory
        self._sys_capture_factory = sys_capture_factory
        self._aec_factory = aec_factory
        self._batch_factory = batch_factory
        self._device_provider = device_provider
        self._input_switcher = input_switcher or self._prepare_input_switch
        # The attended TUI may supply its already-instantiated audio stack
        # during the migration window.  The object is still this same owner;
        # the backend is a resource provider, never a second command router.
        self._backend = backend
        self._monotonic = monotonic_clock

        self._runtime: RuntimeCoordinator | None = None
        self._session = None
        self._audio_recorder = None
        self._sys_capture = None
        self._aec_capture = None
        self._far_sink_holder = None
        self._batch = None
        self._recording = False
        self._paused = False
        self._discarded = False
        self._post_processing_pending = False
        self._lock = threading.RLock()
        self._capture_operation_lock = threading.RLock()
        self._pause_drain_thread: threading.Thread | None = None
        self._pause_drain_error: Exception | None = None
        self._capture_generation = 0
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._started_at = 0.0
        # Wall clock, not the monotonic capture clock: it is the anchor a
        # client labels transcript lines against, and it must survive a
        # pause (which freezes ``elapsed`` while wall time keeps running).
        self._session_started_at = 0.0
        self._elapsed = 0
        self._aec_policy = AECRecoveryPolicy()
        # Last reading of the RAW mic's health, published by
        # _monitor_capture_liveness. Recovery needs it to tell an idle
        # aggregate from a dead one, and _progress_health is not idempotent
        # (it emits incidents), so the value is cached rather than recomputed.
        self._raw_mic_healthy: bool | None = None
        self._last_meter = 0.0
        self._segment = 1
        self._rebuild_guard = RebuildGenerationGuard()
        self._rebuild_busy = False
        self._mic_device_id: int | None = None
        self._aggregate_sample_rate: int = 0
        self._pipeline_thread: threading.Thread | None = None
        self._pipeline_retry_requested = False
        self._postprocessing_resumable = True
        self._recovery_warning: str | None = None
        self._skip_summary: bool = False
        self._word_count: int = 0
        self._annotation_history: list[dict[str, object]] = []
        # Monotonic within a session, bumped on every APPLIED annotation
        # change. A reconnecting client uses it to reject a snapshot that
        # raced past a newer local edit; a no-op mutation must not bump it,
        # or every rejected duplicate would look like fresh state.
        self._annotation_revision: int = 0
        self._liveness_alerts: set[str] = set()
        self._liveness_source_ids: dict[str, int] = {}
        self._liveness_rearm: dict[str, float] = {}
        self._aec_liveness_started_at = 0.0

    def _event_provenance(self, source: str) -> dict[str, object]:
        return {
            "source": source,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "elapsed": self.elapsed,
        }

    @staticmethod
    def _annotation_id(
        value: object | None = None, *, field_name: str = "annotation_id"
    ) -> str:
        """Validate a client ID, generating one only for legacy create callers."""
        if value is None:
            return uuid.uuid4().hex
        if not isinstance(value, str):
            raise ValueError(f"{field_name} must be a string")
        result = value.strip()
        if not result or len(result) > 128:
            raise ValueError(
                f"{field_name} must be non-empty and at most 128 characters"
            )
        return result

    def _refresh_active_annotations(self, session: object) -> list[dict]:
        """Project history and keep pending filename aligned with active Names."""
        active = active_annotations(self._annotation_history)
        names = [note.get("text") for note in active if note.get("tag") == "NAME"]
        pending_name = names[-1] if names else None
        setter = getattr(session, "set_pending_name", None)
        if callable(setter):
            setter(pending_name)
        return active

    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object:
        """Persist one presentation-neutral annotation in canonical JSONL."""
        if self._backend is not None:
            method = getattr(self._backend, "append_annotation", None)
            if callable(method):
                return method(kind, text, source=source, annotation_id=annotation_id)
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeError("capture is not active")
            event = {
                "type": "note",
                "tag": ANNOTATION_TAGS[kind],
                "text": text,
                "annotation_id": self._annotation_id(annotation_id),
                **self._event_provenance(source),
            }
            session.append_event(event)
            session.force_flush()
            self._annotation_history.append(event)
            self._annotation_revision += 1
            self._refresh_active_annotations(session)
        return event

    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object:
        """Append an update control event and return its projected outcome."""
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeError("capture is not active")
            event = {
                "type": "annotation_update",
                "annotation_id": self._annotation_id(annotation_id),
                "operation_id": self._annotation_id(
                    operation_id, field_name="operation_id"
                ),
                "text": text,
                **self._event_provenance(source),
            }
            before = project_annotations(self._annotation_history)
            self._annotation_history.append(event)
            after = project_annotations(self._annotation_history)
            session.append_event(event)
            session.force_flush()
            applied = before != after
            if applied:
                self._annotation_revision += 1
            self._refresh_active_annotations(session)
            return {
                "event": event,
                "applied": applied,
                **self._annotation_snapshot_locked(session),
            }

    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object:
        """Append a delete control event and return its projected outcome."""
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeError("capture is not active")
            event = {
                "type": "annotation_delete",
                "annotation_id": self._annotation_id(annotation_id),
                "operation_id": self._annotation_id(
                    operation_id, field_name="operation_id"
                ),
                **self._event_provenance(source),
            }
            before = project_annotations(self._annotation_history)
            self._annotation_history.append(event)
            after = project_annotations(self._annotation_history)
            session.append_event(event)
            session.force_flush()
            applied = before != after
            if applied:
                self._annotation_revision += 1
            self._refresh_active_annotations(session)
            return {
                "event": event,
                "applied": applied,
                **self._annotation_snapshot_locked(session),
            }

    def _annotation_snapshot_locked(self, session: object) -> dict[str, object]:
        """Snapshot fields for a caller that already holds ``self._lock``."""
        return {
            "session_id": str(getattr(session, "session_dir", "") or ""),
            "revision": self._annotation_revision,
        }

    @property
    def session_id(self) -> str:
        """Identity of the live session, or "" when nothing is recording.

        Carried on the state event so a client can tell whether a reply it is
        holding belongs to the session currently on screen.
        """
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                return ""
            return str(getattr(session, "session_dir", "") or "")

    @property
    def session_started_at(self) -> float:
        """Wall-clock epoch seconds this session began, or 0.0 when idle.

        ``elapsed`` deliberately excludes paused time, so a client deriving
        its anchor as ``now - elapsed`` moves it forward by the length of
        every pause -- relabelling transcript lines that were recorded before
        the pause.  This is the recorder's own answer, so it does not move.
        """
        with self._lock:
            if not self._recording:
                return 0.0
            return self._session_started_at

    @property
    def capture_telemetry(self) -> dict[str, object]:
        """Counters this owner actually measures, and nothing else.

        The batch loss ledger is merged in only when the live coordinator
        keeps one.  A caller that finds no loss keys has been told the truth
        -- that nothing counted them -- rather than being handed zeroes.
        """
        with self._lock:
            telemetry: dict[str, object] = {
                "segment": self._segment,
                "paused": self._paused,
            }
            batch = self._batch
        telemetry["elapsed"] = self.elapsed
        ledger = getattr(batch, "loss", None)
        as_dict = getattr(ledger, "as_dict", None)
        if callable(as_dict):
            with contextlib.suppress(Exception):
                counters = as_dict()
                if isinstance(counters, Mapping):
                    telemetry.update(counters)
        return telemetry

    def annotation_snapshot(self) -> object:
        """Return the canonical annotation projection for a (re)connecting UI.

        A Mac client keeps its annotation list optimistically, so a client that
        attaches to a capture already in progress — or one that reconnects
        after a dropped socket — has no way to learn what is actually durable.
        Replaying the projection is the only correct answer: reissuing the
        mutation commands would duplicate operations, and trusting the client's
        local list would resurrect deleted notes.

        The reply carries ``session_id`` and ``revision`` so the client can
        fence it. A snapshot for a different session, or one older than an
        edit the client has already applied, must be discarded rather than
        rendered — otherwise a reply that arrives late overwrites a newer edit.
        """
        if self._backend is not None:
            method = getattr(self._backend, "annotation_snapshot", None)
            if callable(method):
                return method()
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeError("capture is not active")
            return {
                "annotations": [
                    _annotation_snapshot_item(note)
                    for note in active_annotations(self._annotation_history)
                    if note.get("annotation_id")
                ],
                **self._annotation_snapshot_locked(session),
            }

    def recall_speaker_hint(self) -> object:
        """Recall the prior same-tag session's ``/sp`` names for this session.

        Returns ``{"hint": <names>, "prior_session": <slug>}`` where *names*
        is the TUI's recalled hint string with its leading ``/sp `` prefix
        stripped, so a native editor receives only the speaker names.  When
        no prior session matches -- or the lookup fails for any reason -- the
        null result ``{"hint": None, "prior_session": None}`` is returned
        instead of raising: a missing recall must never break a live capture.
        """
        if self._backend is not None:
            method = getattr(self._backend, "recall_speaker_hint", None)
            if callable(method):
                return method()
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeError("capture is not active")
            base_dir = self._default_cfg().DEFAULT_RECORDINGS_DIR
            session_dir = session.session_dir
        # The lookup walks every sibling session directory and may read a
        # transcript, so it runs outside the owner lock that poll/meter share.
        try:
            from scarecrow.speaker_recall import (
                RecallScanTimeoutError,
                recall_speaker_hint,
            )

            recalled = recall_speaker_hint(Path(base_dir), Path(session_dir))
        except RecallScanTimeoutError as exc:
            # Reported, not swallowed: "the library was too slow to finish"
            # is worth retrying and "there is nothing to recall" is not, so
            # the client must be able to tell them apart.
            log.warning("speaker recall timed out for %s: %s", session_dir, exc)
            return {**_null_speaker_recall(), "timed_out": True}
        except Exception:
            log.exception("speaker recall failed for %s", session_dir)
            return _null_speaker_recall()
        if not recalled:
            return _null_speaker_recall()
        hint, prior_session = recalled
        names = str(hint).strip().removeprefix("/sp ").strip()
        if not names:
            return _null_speaker_recall()
        return {"hint": names, "prior_session": str(prior_session)}

    def force_flush(self) -> object:
        """Drain both active VAD windows and fsync the canonical JSONL."""
        if self._backend is not None:
            method = getattr(self._backend, "force_flush", None)
            if callable(method):
                return method()
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeError("capture is not active")
            batch = self._batch
            mic = self._stt_source()
            system = self._sys_capture
            elapsed = self.elapsed
            if batch is not None:
                boundary_drain = getattr(batch, "boundary_drain", None)
                if callable(boundary_drain):
                    boundary_drain(mic, system, elapsed, check_busy=True)
                else:
                    batch.pause_drain(mic, system, elapsed)
            self._session.force_flush()
        return {"elapsed": elapsed}

    @staticmethod
    def _validate_source(source: str) -> str:
        if source not in {"mic", "sys"}:
            raise ValueError("source must be 'mic' or 'sys'")
        return source

    def set_muted(self, source: str, muted: bool) -> object:
        source = self._validate_source(source)
        if self._backend is not None:
            method = getattr(self._backend, "set_muted", None)
            if callable(method):
                return method(source, muted)
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeError("capture is not active")
            if self._rebuild_busy:
                raise RuntimeError("capture rebuild is busy")
            resource = self._audio_recorder if source == "mic" else self._sys_capture
            if resource is None:
                raise RuntimeError(f"{source} capture is unavailable")
            setattr(self, f"_{source}_muted", bool(muted))
            paused = self._paused
            if muted and not paused:
                drain_source = self._stt_source() if source == "mic" else resource
                if self._batch is not None:
                    # A mute is a hard capture boundary: retain the buffered
                    # pre-mute speech through the same submit path as pause,
                    # scoped to the source being muted.
                    self._batch.pause_drain(
                        drain_source if source == "mic" else None,
                        resource if source == "sys" else None,
                        self.elapsed,
                    )
                else:
                    drain = getattr(drain_source, "drain_buffer", None)
                    if callable(drain):
                        drain()
            if not paused:
                action = getattr(resource, "pause" if muted else "resume", None)
                if callable(action):
                    action()
                aec_action = getattr(
                    self._aec_capture, "pause" if muted else "resume", None
                )
                if callable(aec_action):
                    aec_action(mic=source == "mic", far=source == "sys")
            self._reset_liveness(source, "aec")
            if source == "mic" and not muted:
                self._aec_liveness_started_at = self._monotonic()
            self._session.append_event(
                {
                    "type": "mute" if muted else "unmute",
                    "source": source,
                    **self._event_provenance("native"),
                }
            )
        return {"source": source, "muted": bool(muted)}

    def set_gain(self, source: str, preset: str) -> object:
        source = self._validate_source(source)
        presets = {"low": 0.5, "normal": 1.0, "high": 2.0}
        if preset not in presets:
            raise ValueError("gain preset must be low, normal, or high")
        if self._backend is not None:
            method = getattr(self._backend, "set_gain", None)
            if callable(method):
                return method(source, preset)
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeError("capture is not active")
            cfg = self._default_cfg()
            setattr(cfg, "MIC_GAIN" if source == "mic" else "SYS_GAIN", presets[preset])
            if source == "sys" and self._sys_capture is not None:
                self._sys_capture._gain = presets[preset]
            self._session.append_event(
                {
                    "type": "input_gain",
                    "source": source,
                    "preset": preset,
                    "gain": presets[preset],
                    **self._event_provenance("native"),
                }
            )
        return {"source": source, "preset": preset, "gain": presets[preset]}

    def input_devices(self) -> object:
        provider = self._device_provider
        if provider is None:
            import sounddevice as sd

            provider = sd.query_devices
        try:
            raw = provider()
        except Exception as exc:
            raise RuntimeError("input device inventory is unavailable") from exc
        entries = [raw] if isinstance(raw, Mapping) else list(raw)
        return [
            {"id": index, "name": str(device.get("name", f"Device {index}"))}
            for index, device in enumerate(entries)
            if isinstance(device, Mapping)
            and int(device.get("max_input_channels", 0) or 0) > 0
        ]

    def switch_input(self, device_id: int) -> object:
        """Switch the mic through a guarded owner-provided rebuild seam."""
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeError("capture is not active")
            if self._rebuild_busy:
                raise RuntimeError("capture rebuild is busy")
            devices = self.input_devices()
            if not any(item["id"] == device_id for item in devices):
                raise RuntimeError("input device is unavailable")
            self._rebuild_busy = True
            generation = self._rebuild_guard.advance()
        try:
            with self._capture_operation_lock:
                result = self._input_switcher(device_id)
                with self._lock:
                    if not self._rebuild_guard.accepts(generation):
                        self._discard_prepared_switch(result)
                        raise RuntimeError("stale input switch result")
                    if isinstance(result, _PreparedInputSwitch):
                        self._audio_recorder = result.mic_recorder
                        self._aec_capture = result.aec_capture
                        self._aec_liveness_started_at = self._monotonic()
                        self._reset_liveness("mic", "aec")
                        self._segment += 1
                        device_id = result.actual_device_id
                        self._mic_device_id = device_id
                    self._session.append_event(
                        {
                            "type": "input_device_changed",
                            "device_id": device_id,
                            **self._event_provenance("native"),
                        }
                    )
                return {
                    "device_id": device_id,
                    "generation": generation,
                    "result": result,
                }
        finally:
            with self._lock:
                self._rebuild_busy = False

    @staticmethod
    def _discard_prepared_switch(result: object) -> None:
        if not isinstance(result, _PreparedInputSwitch):
            return
        for resource in (result.aec_capture, result.mic_recorder):
            stop = getattr(resource, "stop", None)
            if callable(stop):
                with contextlib.suppress(Exception):
                    stop()

    def _prepare_input_switch(self, device_id: int) -> _PreparedInputSwitch:
        """Build and start a real replacement mic/AEC pair for production."""
        from scarecrow import devices

        with self._lock:
            session = self._session
            old_recorder = self._audio_recorder
            old_aec = self._aec_capture
            batch = self._batch
            next_segment = self._segment + 1
            mic_muted = self._mic_muted
            cfg = self._default_cfg()
        if session is None or old_recorder is None:
            raise RuntimeError("microphone capture is unavailable")
        device_name = next(
            (
                str(item["name"])
                for item in self.input_devices()
                if item["id"] == device_id
            ),
            None,
        )
        pre_futures: list[Future[str | None]] = []
        if batch is not None:
            reap = getattr(batch, "reap", None)
            if callable(reap):
                reap()
            pending = getattr(batch, "pending", None)
            if callable(pending):
                pre_futures = list(pending())
        if old_aec is not None:
            old_aec.stop()
        result = devices.switch_input_device(
            new_mic_path=session.audio_path_for_segment(next_segment),
            device_id=device_id,
            device_name=device_name,
            cfg=cfg,
            mic_muted=mic_muted,
            pre_futures=pre_futures,
            old_recorder=old_recorder,
            start_recorder=False,
            require_old_stop=True,
        )
        fresh_aec = None
        try:
            fresh_aec = self._make_aec(None)
            fresh_aec.start()
            actual_device_id = devices.start_input_device(
                result.mic_recorder,
                mic_muted=mic_muted,
                device_id=device_id,
                device_name=device_name,
            )
        except Exception:
            self._discard_prepared_switch(
                _PreparedInputSwitch(result.mic_recorder, fresh_aec, device_id)
            )
            raise
        return _PreparedInputSwitch(result.mic_recorder, fresh_aec, actual_device_id)

    def bind_runtime(self, runtime: RuntimeCoordinator) -> None:
        """Attach the typed event owner used for live native/TUI events."""
        self._runtime = runtime

    @property
    def session(self):
        """The active or most recently completed session."""
        return self._session

    @property
    def audio_recorder(self):
        """The raw microphone archive recorder, when active."""
        return self._audio_recorder

    @property
    def sys_capture(self):
        """The aggregate/system archive recorder, when active."""
        return self._sys_capture

    @property
    def aec_capture(self):
        """The cleaned microphone capture, when active."""
        return self._aec_capture

    @property
    def elapsed(self) -> int:
        """Elapsed recording seconds owned by this capture service."""
        with self._lock:
            if self._recording and not self._paused:
                return max(0, int(time.monotonic() - self._started_at))
            return self._elapsed

    @property
    def post_processing_pending(self) -> bool:
        """Whether the completed session still owns its live marker."""
        with self._lock:
            return self._post_processing_pending

    def _runtime_status(
        self, message: str, *, warning: bool = False, error: bool = False
    ) -> None:
        runtime = self._runtime
        if runtime is not None:
            runtime.emit_status(message, warning=warning, error=error)

    def _clear_liveness_alerts(self, *sources: str) -> None:
        """Forget outstanding incidents for the named sources."""
        selected = set(sources or ("mic", "sys", "aec"))
        self._liveness_alerts = {
            key for key in self._liveness_alerts if key.split(":", 1)[0] not in selected
        }

    def _reset_liveness(self, *sources: str) -> None:
        """Rearm checks and restart their grace after a capture boundary."""
        selected = set(sources or ("mic", "sys", "aec"))
        self._clear_liveness_alerts(*selected)
        # The owner keeps its own rearm stamp rather than trusting a resource
        # to rebase its published start: pause, mute and rebuild are owner
        # events, and a resource that survives one may keep an older clock.
        now = self._monotonic()
        for source in selected:
            self._liveness_source_ids.pop(source, None)
            self._liveness_rearm[source] = now

    def _liveness_event(
        self, key: str, message: str | None, *, error: bool = False
    ) -> None:
        """Emit an incident once, then rearm it after observed recovery."""
        if message is None:
            self._liveness_alerts.discard(key)
            return
        if key in self._liveness_alerts:
            return
        self._liveness_alerts.add(key)
        self._runtime_status(message, warning=not error, error=error)

    def _progress_health(
        self, source: str, resource: object | None, *, muted: bool
    ) -> bool | None:
        """Check public frame and archive progress without inspecting internals."""
        if resource is None or muted:
            self._reset_liveness(source)
            return None
        snapshot = getattr(resource, "capture_progress", None)
        if not isinstance(snapshot, Mapping):
            return None
        identity = id(resource)
        if self._liveness_source_ids.get(source) != identity:
            # A replacement source publishes its own fresh start, so only the
            # stale incidents are dropped; the grace is not extended here.
            self._clear_liveness_alerts(source)
            self._liveness_source_ids[source] = identity
        now = self._monotonic()
        rearmed = self._liveness_rearm.get(source, 0.0)
        started = max(float(snapshot.get("started_at", now) or now), rearmed)
        frame_count = int(snapshot.get("frame_count", 0) or 0)
        last_frame = max(float(snapshot.get("last_frame_at", 0.0) or 0.0), rearmed)
        write_count = int(snapshot.get("write_count", 0) or 0)
        last_write = float(snapshot.get("last_write_at", 0.0) or 0.0)
        first_frame = float(snapshot.get("first_frame_at", 0.0) or 0.0)

        frame_problem: str | None = None
        if frame_count == 0 and now - started >= self._WARMUP_SECONDS:
            frame_problem = (
                f"Capture failure: {source} delivered no frames within "
                f"{self._WARMUP_SECONDS:.0f}s"
            )
        elif frame_count and now - last_frame >= self._CAPTURE_STALE_SECONDS:
            frame_problem = (
                f"Capture failure: {source} frames stalled for "
                f"{self._CAPTURE_STALE_SECONDS:.0f}s"
            )
        self._liveness_event(f"{source}:frames", frame_problem, error=True)

        writer_problem: str | None = None
        if bool(snapshot.get("write_failed", False)):
            writer_problem = f"Archive failure: {source} audio file write failed"
        elif frame_count > write_count:
            writer_baseline = max(last_write or first_frame or started, rearmed)
            if now - writer_baseline >= self._WRITER_STALE_SECONDS:
                writer_problem = (
                    f"Archive failure: {source} writer made no progress for "
                    f"{self._WRITER_STALE_SECONDS:.0f}s"
                )
        self._liveness_event(f"{source}:writer", writer_problem, error=True)
        return frame_problem is None

    def _monitor_capture_liveness(self) -> None:
        """Monitor raw/AEC ingress and archive writers while capture is expected."""
        with self._lock:
            if not self._recording or self._paused or self._rebuild_busy:
                self._reset_liveness()
                return
            mic = self._audio_recorder
            system = self._sys_capture
            aec = self._aec_capture
            mic_muted = self._mic_muted
            sys_muted = self._sys_muted
        raw_healthy = self._progress_health("mic", mic, muted=mic_muted)
        self._raw_mic_healthy = raw_healthy
        self._progress_health("sys", system, muted=sys_muted)

        if aec is None or mic_muted or raw_healthy is not True:
            self._liveness_event("aec:frames", None)
            return
        now = self._monotonic()
        received = bool(getattr(aec, "has_received_callback", False))
        age = float(getattr(aec, "seconds_since_last_callback", 0.0) or 0.0)
        started = float(
            getattr(aec, "started_at", self._aec_liveness_started_at)
            or self._aec_liveness_started_at
        )
        degraded = (not received and now - started >= self._WARMUP_SECONDS) or (
            received and age >= self._CAPTURE_STALE_SECONDS
        )
        self._liveness_event(
            "aec:frames",
            "AEC degraded: cleaned microphone frames stalled; continuing with raw mic"
            if degraded
            else None,
        )

    def _runtime_transcript(
        self, text: str, *, source: str, elapsed: int, final: bool = False
    ) -> None:
        runtime = self._runtime
        if runtime is not None:
            with contextlib.suppress(ValueError):
                runtime.emit_transcript(
                    text, source=source, elapsed=elapsed, final=final
                )

    def _runtime_meter(self) -> None:
        runtime = self._runtime
        if runtime is None:
            return
        mic = getattr(self._audio_recorder, "peak_level", 0.0) or 0.0
        system = getattr(self._sys_capture, "peak_level", None)
        with contextlib.suppress(TypeError, ValueError):
            runtime.emit_meter(
                float(mic),
                system,
                elapsed=self.elapsed,
                word_count=self.word_count,
            )

    def _default_cfg(self):
        if self._cfg is None:
            from scarecrow import config

            self._cfg = config.config
        return self._cfg

    def _ensure_transcriber(self):
        if self._transcriber is None:
            from scarecrow.transcriber import Transcriber

            self._transcriber = Transcriber(cfg=self._default_cfg())
        if not getattr(self._transcriber, "is_ready", True):
            self._transcriber.prepare()
        return self._transcriber

    def _build_batch(self):
        transcriber = self._ensure_transcriber()
        if self._batch_factory is not None:
            return self._batch_factory(transcriber=transcriber, owner=self)
        from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings

        # Bind the transcript callback to THIS session (contract §3.4). The
        # coordinator's generation fence already refuses a superseded
        # submission, but the owner outlives every session it opens, so
        # reading ``self._session`` when the result lands would attach a late
        # transcript to whichever session happened to be current. Capturing it
        # at build time makes that impossible rather than unlikely.
        session = self._session
        batch = BatchCoordinator(
            BatchCoordinatorBindings(
                transcriber=transcriber,
                on_transcript=functools.partial(
                    self._on_batch_transcript, session=session
                ),
                on_busy=lambda source: self._runtime_status(
                    f"Transcription backlog on {source}; skipped a batch",
                    warning=True,
                ),
                on_warning=lambda message, **_kw: self._runtime_status(
                    str(message), warning=True
                ),
                on_error=lambda message: self._runtime_status(
                    str(message), warning=True
                ),
                post_to_ui=lambda callback, *args, **kwargs: callback(*args, **kwargs),
                cfg=self._default_cfg(),
                mic_muted=lambda: self._mic_muted,
                sys_muted=lambda: self._sys_muted,
                rotation_guard=lambda: False,
                on_status=lambda message, **_kw: self._runtime_status(str(message)),
            )
        )
        from scarecrow.transcriber import TranscriberBindings

        transcriber.bind(
            TranscriberBindings(
                on_batch_result=batch.on_batch_result,
                on_sys_batch_result=batch.on_sys_batch_result,
                on_loss=lambda source, bucket, samples: batch.loss.record(
                    bucket, samples, sample_rate=self._default_cfg().SAMPLE_RATE
                ),
                on_error=lambda source, message: self._runtime_status(
                    f"{source}: {message}", warning=True
                ),
                on_busy=lambda source: self._runtime_status(
                    f"{source} transcription queued", warning=True
                ),
            )
        )
        return batch

    def _make_session(self, payload: Mapping[str, object]):
        cfg = self._default_cfg()
        name = payload.get("session_name", payload.get("name"))
        if name is not None and not isinstance(name, str):
            raise ValueError("session_name must be a string")
        base_dir = payload.get("recordings_dir")
        if base_dir is not None and not isinstance(base_dir, (str, Path)):
            raise ValueError("recordings_dir must be a path")
        if self._session_factory is not None:
            return self._session_factory(
                base_dir=Path(base_dir) if base_dir is not None else None,
                cfg=cfg,
                name=name,
            )
        from scarecrow.session import Session

        return Session(
            base_dir=(
                Path(base_dir) if base_dir is not None else cfg.DEFAULT_RECORDINGS_DIR
            ),
            cfg=cfg,
            name=name,
        )

    def _make_recorder(self, session):
        cfg = self._default_cfg()
        if self._recorder_factory is not None:
            return self._recorder_factory(
                output_path=session.audio_path,
                sample_rate=cfg.RECORDING_SAMPLE_RATE,
                cfg=cfg,
            )
        from scarecrow.recorder import AudioRecorder

        return AudioRecorder(
            output_path=session.audio_path,
            sample_rate=cfg.RECORDING_SAMPLE_RATE,
            cfg=cfg,
        )

    def _prepare_tap(self):
        if self._mic_tap_handle is not None:
            return self._mic_tap_handle
        with contextlib.suppress(Exception):
            from scarecrow.audio_tap import create_mic_tap_aggregate

            return create_mic_tap_aggregate()
        return None

    def _make_system_capture(self, session, handle):
        if not self._sys_audio or handle is None:
            return None
        sample_rate = getattr(handle, "sample_rate", None)
        if sample_rate is None:
            return None
        if self._sys_capture_factory is not None:
            return self._sys_capture_factory(
                output_path=session.audio_sys_path, sample_rate=int(sample_rate)
            )
        from scarecrow.sys_audio import SystemAudioCapture

        capture = SystemAudioCapture(
            output_path=session.audio_sys_path, sample_rate=int(sample_rate)
        )
        capture._gain = self._default_cfg().SYS_GAIN
        return capture

    def _make_aec(self, handle):
        if self._aec_factory is not None:
            return self._aec_factory(
                cfg=self._default_cfg(),
                mic_tap_handle=handle,
                far_sink_holder=self._far_sink_holder,
            )
        from scarecrow.aec_capture import EchoCancelledCapture

        return EchoCancelledCapture(
            cfg=self._default_cfg(),
            mic_tap_handle=handle,
            far_sink_holder=self._far_sink_holder,
        )

    def start(self, payload: Mapping[str, object]) -> object:
        """Open one raw archive plus optional aggregate/AEC sources."""
        if self._backend is not None:
            result = self._backend.start(payload)
            with self._lock:
                self._recording = True
                self._paused = False
                self._started_at = self._monotonic()
                self._session_started_at = time.time()
                self._elapsed = 0
            return result
        with self._lock:
            if self._recording:
                raise RuntimeError("capture is already active")
            self._discarded = False
            self._post_processing_pending = False
            self._annotation_history = []
            self._annotation_revision = 0
            self._postprocessing_resumable = True
            self._recovery_warning = None
            self._skip_summary = False
            self._word_count = 0
            self._stop_event.clear()
            self._session = self._make_session(payload)
            self._audio_recorder = self._make_recorder(self._session)
            self._far_sink_holder = None
            handle = self._prepare_tap()
            if self._sys_audio or handle is not None:
                from scarecrow.aec_capture import FarFrameSinkHolder

                self._far_sink_holder = FarFrameSinkHolder(required=self._sys_audio)
            try:
                self._audio_recorder.start()
                self._sys_capture = self._make_system_capture(self._session, handle)
                if self._sys_capture is not None:
                    self._sys_capture.start()
                    self._far_sink_holder.target = self._sys_capture.ingest_frames
                self._mic_tap_handle = None
                self._aec_capture = self._make_aec(handle)
                self._aec_capture.start()
                self._batch = self._build_batch()
                if self._mic_muted:
                    self._audio_recorder.pause()
                if self._sys_muted and self._sys_capture is not None:
                    self._sys_capture.pause()
            except Exception:
                self._teardown_sources()
                if self._session is not None:
                    with contextlib.suppress(Exception):
                        self._session.finalize()
                    with contextlib.suppress(Exception):
                        self._session.release_active_marker()
                self._session = None
                raise
            self._recording = True
            self._paused = False
            self._capture_generation += 1
            self._started_at = self._monotonic()
            self._session_started_at = time.time()
            self._aec_liveness_started_at = self._started_at
            self._elapsed = 0
            self._segment = 1
            self._mic_device_id = None
            cfg = self._default_cfg()
            self._aggregate_sample_rate = int(
                getattr(handle, "sample_rate", None) or cfg.RECORDING_SAMPLE_RATE
            )
            self._aec_policy.reset_for_new_session()
            self._raw_mic_healthy = None
            self._reset_liveness()
            self._poll_thread = threading.Thread(
                target=self._poll_loop, name="scarecrow-headless-poll", daemon=True
            )
            self._poll_thread.start()
            self._runtime_status("Recording")
            return str(self._session.session_dir)

    def _stt_source(self):
        aec = self._aec_capture
        if (
            aec is not None
            and bool(getattr(aec, "is_alive", False))
            and bool(getattr(aec, "has_received_callback", False))
        ):
            return aec
        return self._audio_recorder

    def _on_batch_transcript(
        self,
        text: str,
        batch_elapsed: int | None = None,
        *,
        include_ui: bool = True,
        source: str = "mic",
        session: object | None = None,
    ) -> None:
        """Persist and emit live or final transcript callbacks.

        ``BatchCoordinator.flush_final`` includes its presentation flag in the
        callback even though this owner publishes through the runtime event
        surface.  Accepting it keeps the shared batching contract intact; a
        false value also identifies the native shutdown-only final flush.
        """
        if not text:
            return
        with self._lock:
            self._word_count += len(text.split())
        elapsed = self.elapsed if batch_elapsed is None else int(batch_elapsed)
        # ``session`` is the one bound at _build_batch time; fall back to the
        # live one only for callers that predate the binding (tests, the
        # _batch_factory seam).
        if session is None:
            session = self._session
        elif session is not self._session:
            log.info("Dropping transcript from a superseded session")
            return
        if session is not None:
            session.append_event(
                {
                    "type": "transcript",
                    "elapsed": elapsed,
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "text": text,
                    "source": source,
                }
            )
        self._runtime_transcript(
            text, source=source, elapsed=elapsed, final=not include_ui
        )

    def poll(self, elapsed: int | None = None) -> None:
        """Drive VAD batching, AEC recovery, and bounded live meters."""
        with self._capture_operation_lock:
            with self._lock:
                if not self._recording or self._paused or self._rebuild_busy:
                    return
                now_elapsed = self.elapsed if elapsed is None else max(0, int(elapsed))
                self._elapsed = now_elapsed
                batch = self._batch
                mic = self._stt_source()
                system = self._sys_capture
            if batch is not None:
                with contextlib.suppress(Exception):
                    batch.poll_drain(mic, system, now_elapsed)
            # Mirror TUI _check_segment_boundary: rotate at timed segment boundary.
            _should_rotate = False
            with self._lock:
                if (
                    self._recording
                    and not self._paused
                    and not self._rebuild_busy
                    and self._session is not None
                ):
                    cfg = self._default_cfg()
                    seg_duration = cfg.SEGMENT_DURATION_SECONDS
                    if now_elapsed // seg_duration + 1 > self._segment:
                        _should_rotate = True
            if _should_rotate:
                self._rotate_segment(now_elapsed)
            self._monitor_capture_liveness()
            self.recover_aec_if_dead()
            self._runtime_meter()

    def _poll_loop(self) -> None:
        interval = getattr(self._default_cfg(), "VAD_POLL_INTERVAL_MS", 250) / 1000
        while not self._stop_event.wait(max(0.05, float(interval))):
            self.poll()

    _ROTATION_POLL_LIMIT: int = 100  # 10 s at 0.1 s intervals

    def _rotate_segment(self, elapsed: int) -> None:
        """Rotate audio files at a timed segment boundary on the poll thread.

        Mirrors ``ScarecrowApp._rotate_segment`` / ``_finalize_rotation`` but
        runs synchronously on the poll thread (no Textual timer needed).
        Never rebuilds _aec_capture (TUI parity, app.py:1256-1366).
        """
        from scarecrow import capture as _capture

        # 1. Under _lock set _rebuild_busy and take the epoch.
        with self._lock:
            if self._rebuild_busy or not self._recording or self._paused:
                return
            session = self._session
            if session is None:
                return
            self._rebuild_busy = True
            generation = self._rebuild_guard.advance()
            old_mic = self._audio_recorder
            old_sys = self._sys_capture
            next_segment = self._segment + 1
            mic_device_id = self._mic_device_id
            aggregate_sample_rate = self._aggregate_sample_rate
            batch = self._batch
            far_sink_holder = self._far_sink_holder

        try:
            log.info(
                "Rotating segment %d → %d at elapsed=%ds",
                self._segment,
                next_segment,
                elapsed,
            )

            # 2. Hard-drain the current audio buffers and submit for STT.
            if batch is not None:
                boundary_drain = getattr(batch, "boundary_drain", None)
                if callable(boundary_drain):
                    boundary_drain(self._stt_source(), old_sys, elapsed)

            # 3. Wait at most 10 s for transcription to finish. A stop()
            #    issued mid-wait releases the poll thread promptly; the
            #    commit below then discards the pair instead of installing
            #    it on a closed session.
            if batch is not None:
                both_done = getattr(batch, "both_done", None)
                if callable(both_done):
                    announced = False
                    for _ in range(self._ROTATION_POLL_LIMIT):
                        if both_done() or self._stop_event.is_set():
                            break
                        if not announced:
                            # One bounded notice, not one per poll.
                            announced = True
                            self._runtime_status(
                                f"Finishing segment {next_segment - 1}"
                            )
                        # The rotation holds the capture operation lock for the
                        # whole wait, so poll() cannot drive the meter: keep the
                        # surface live rather than silent for up to 10 s (INV-1).
                        self._runtime_meter()
                        time.sleep(0.1)
                    else:
                        log.warning(
                            "Rotation flush timed out after %ds",
                            self._ROTATION_POLL_LIMIT // 10,
                        )
                        self._runtime_status(
                            "Segment rotation flush timed out", warning=True
                        )
                reap = getattr(batch, "reap", None)
                if callable(reap):
                    reap()

            # 4. Build replacement recorders via shared worker.
            cfg = self._default_cfg()

            def build_recorders(next_seg: int, *, mic_device_id: int | None):
                # Use injected factories when available, else fall through to
                # the shared build_recorders_for_segment function.
                if (
                    self._recorder_factory is not None
                    or self._sys_capture_factory is not None
                ):
                    # Build mic recorder.
                    new_mic = None
                    if self._recorder_factory is not None:
                        try:
                            new_mic = self._recorder_factory(
                                output_path=session.audio_path_for_segment(next_seg),
                                sample_rate=cfg.RECORDING_SAMPLE_RATE,
                                cfg=cfg,
                            )
                            new_mic.start()
                        except Exception:
                            log.exception(
                                "Failed to start mic recorder for segment %d", next_seg
                            )
                            new_mic = None
                    # Build sys capture.
                    new_sys = None
                    if self._sys_capture_factory is not None and old_sys is not None:
                        try:
                            new_sys = self._sys_capture_factory(
                                output_path=session.audio_sys_path_for_segment(
                                    next_seg
                                ),
                                sample_rate=aggregate_sample_rate,
                            )
                            new_sys.start()
                        except Exception:
                            log.exception(
                                "Failed to start sys capture for segment %d", next_seg
                            )
                            new_sys = None
                    return new_mic, new_sys
                result = _capture.build_recorders_for_segment(
                    session,
                    cfg,
                    next_seg,
                    mic_device_id=mic_device_id,
                    sys_audio_enabled=(old_sys is not None),
                    aggregate_sample_rate=aggregate_sample_rate,
                )
                return result.mic_recorder, result.sys_capture

            built = _capture.finalize_rotation_worker(
                old_mic, old_sys, build_recorders, next_segment, mic_device_id
            )
            new_mic_recorder = built.mic_recorder
            new_sys_capture = built.sys_capture

            # 5. Under _lock, commit the swap if the generation is still valid
            #    and the session is still open. Anything that leaves this step
            #    without committing owns the recorders it built: a stale
            #    generation, a closed session, or a raise between the build and
            #    the swap (a boundary write against a directory a concurrent
            #    discard already moved). Stopping them here is what keeps a
            #    failed rotation from leaking an unreferenced segment writer.
            committed = False
            try:
                with self._lock:
                    if (
                        not self._rebuild_guard.accepts(generation)
                        or not self._recording
                    ):
                        log.info(
                            "Segment rotation result stale (generation %d != %d,"
                            " recording=%s) — discarding install",
                            generation,
                            self._rebuild_guard.current,
                            self._recording,
                        )
                        return

                    # Write segment boundary event BEFORE committing the bump.
                    session.write_segment_boundary(self._segment, elapsed)

                    # Commit: bump segment, swap recorders.
                    self._segment = next_segment
                    self._audio_recorder = new_mic_recorder
                    self._sys_capture = new_sys_capture
                    committed = True
                    self._reset_liveness("mic", "sys")

                    # Re-target far sink holder.
                    if far_sink_holder is not None and new_sys_capture is not None:
                        far_sink_holder.target = new_sys_capture.ingest_frames

                    # Stop the old sys capture after the swap (the worker
                    # already stopped the old mic).
                    if old_sys is not None and old_sys is not new_sys_capture:
                        stop_old = getattr(old_sys, "stop", None)
                        if callable(stop_old):
                            with contextlib.suppress(Exception):
                                stop_old()

                    # Re-apply mute state to new recorders.
                    if self._mic_muted and new_mic_recorder is not None:
                        pause_fn = getattr(new_mic_recorder, "pause", None)
                        if callable(pause_fn):
                            with contextlib.suppress(Exception):
                                pause_fn()
                    if self._sys_muted and new_sys_capture is not None:
                        pause_fn = getattr(new_sys_capture, "pause", None)
                        if callable(pause_fn):
                            with contextlib.suppress(Exception):
                                pause_fn()

                    # Reset batch window starts.
                    if batch is not None:
                        reset_windows = getattr(batch, "reset_windows", None)
                        if callable(reset_windows):
                            reset_windows(elapsed)

                    # Emit segment marker transcript line.
                    _min = elapsed // 60
                    self._runtime_transcript(
                        f"segment {next_segment} ({_min}m)",
                        source="event",
                        elapsed=elapsed,
                    )
                    self._runtime_status(f"Segment {next_segment}")
                    log.info("Segment rotation complete → segment %d", next_segment)
            finally:
                if not committed:
                    for resource in (new_mic_recorder, new_sys_capture):
                        stop = getattr(resource, "stop", None)
                        if callable(stop):
                            with contextlib.suppress(Exception):
                                stop()

        except Exception:
            # The old recorders stay installed (the shared worker may already
            # have stopped the old mic, exactly as in the TUI); surface one
            # warning and let the next boundary retry.
            log.exception("Segment rotation failed; keeping current recorders")
            self._runtime_status("Segment rotation failed", warning=True)
        finally:
            # 6. Always clear _rebuild_busy.
            with self._lock:
                self._rebuild_busy = False

    def recover_aec_if_dead(self) -> bool:
        """Two-tier AEC recovery, at parity with ``ScarecrowApp``.

        Until TASKS.md row 0a this method gave up on its first dead-AEC
        observation, so the Mac app degraded permanently to the raw mic where
        the TUI would have recovered on identical hardware. The decision now
        lives in ``scarecrow.aec_recovery``; only the effects are here.

        Tier 1 reopens the AEC's own stream against the aggregate that already
        exists. Tier 2 replaces the instance, transferring that same live
        handle. Neither creates an aggregate while the raw recorder is open —
        that is the reverted ``sd._terminate``/``sd._initialize`` regression
        guarded by ``scripts/repro_25_raw_mic_dies_on_aec_tier2_reinit.py``.

        Returns True when this tick actually touched a capture.
        """
        with self._capture_operation_lock:
            with self._lock:
                if (
                    not self._recording
                    or self._paused
                    or self._rebuild_busy
                    or self._mic_muted
                ):
                    return False
                aec = self._aec_capture
                obs = AECObservation(
                    now=self._monotonic(),
                    aec_present=aec is not None,
                    aec_alive=bool(getattr(aec, "is_alive", False)),
                    aec_has_callback=bool(getattr(aec, "has_received_callback", False)),
                    # EchoCancelledCapture has no start clock of its own, and
                    # this stamp is the only one resume() and tier 1 re-arm.
                    # Reading the capture's own age instead would skip the
                    # warm-up grace after every resume.
                    aec_started_at=self._aec_liveness_started_at,
                    raw_healthy=self._raw_mic_healthy is True,
                    raw_unsettled=self._raw_mic_healthy is False,
                )
            outcome = self._aec_policy.evaluate(obs)
            self._log_aec_outcome(outcome, obs)
            if outcome.warning is not None:
                self._runtime_status(outcome.warning, warning=True)
            if outcome.decision is AECRecoveryDecision.TIER1_RESTART:
                return self._aec_tier1_restart(aec, obs)
            if outcome.decision is AECRecoveryDecision.TIER2_REPLACE:
                return self._aec_tier2_replace()
            return False

    def _log_aec_outcome(
        self, outcome: AECRecoveryOutcome, obs: AECObservation
    ) -> None:
        """Emit the watchdog lines the attended ``--debug`` gate reads.

        Same schema as the TUI's, so one analyzer covers both owners.
        """
        if outcome.alive_flipped:
            log.debug(
                "watchdog tag=aec event=alive_flip from=%s to=%s t=%.3f",
                outcome.alive_flipped_from,
                outcome.alive_flipped_to,
                obs.now,
            )
        if outcome.decision is not AECRecoveryDecision.NONE:
            log.debug(
                "watchdog tag=aec event=%s t=%.3f",
                outcome.decision.value,
                obs.now,
            )

    def _aec_tier1_restart(self, aec: object, obs: AECObservation) -> bool:
        """Reopen the existing capture's stream; fall through to tier 2."""
        log.debug("watchdog tag=aec event=restart_call t=%.3f", obs.now)
        try:
            aec.restart_stream()
        except Exception:
            log.exception(
                "AEC tier-1 restart_stream failed — falling back to an AEC replacement"
            )
            outcome = self._aec_policy.after_tier1_failure(obs)
            self._log_aec_outcome(outcome, obs)
            if outcome.warning is not None:
                self._runtime_status(outcome.warning, warning=True)
            if outcome.decision is AECRecoveryDecision.TIER2_REPLACE:
                return self._aec_tier2_replace()
            return False
        self._aec_policy.note_tier1_restarted()
        with self._lock:
            # The reopened stream is entitled to its own cold-start allowance;
            # without this re-stamp the next tick judges it against the dead
            # instance's age and restarts it again immediately.
            self._aec_liveness_started_at = self._monotonic()
        return True

    def _aec_tier2_replace(self) -> bool:
        """Replace the AEC instance on the poll thread, under _rebuild_busy.

        The TUI dispatches this off its event loop because there the poll IS
        the UI loop. Here poll() already runs on a background thread and holds
        ``_capture_operation_lock`` for its whole body, so a worker would buy
        nothing but the generation-stamping needed to discard a stale install.
        ``_rotate_segment`` blocks this same thread for up to
        ``_ROTATION_POLL_LIMIT`` under the same flag; this follows it.
        """
        with self._lock:
            if self._rebuild_busy:
                return False
            self._rebuild_busy = True
            old_aec = self._aec_capture
            mic_muted = self._mic_muted
            # Fall back to raw for the replacement window: _stt_source must
            # never hand a half-torn-down capture to the batcher.
            self._aec_capture = None
        fresh = None
        retryable = False
        try:
            fresh = self._build_fresh_aec(old_aec, mic_muted=mic_muted)
        except Exception:
            # Not abandonment: a later tick retries once the tier-2 backoff
            # elapses, and the give-up counter already advanced at dispatch,
            # so MAX_REBUILD_ATTEMPTS still bounds the retries.
            retryable = True
            log.exception("AEC tier-2 replacement failed — remaining on raw mic")
        finally:
            with self._lock:
                if fresh is not None:
                    self._aec_capture = fresh
                    self._aec_liveness_started_at = self._monotonic()
                self._rebuild_busy = False
        if fresh is None:
            if not retryable:
                # The aggregate is gone; no later attempt can rebuild on it.
                self._runtime_status(
                    self._aec_policy.note_tier2_unavailable(), warning=True
                )
            return False
        # A fresh instance inherits no alive run, so it cannot clear the
        # give-up budget on its very first alive tick.
        self._aec_policy.note_fresh_capture()
        return True

    def _build_fresh_aec(self, old_aec: object, *, mic_muted: bool) -> object | None:
        """Transfer the live aggregate handle into a brand-new AEC instance.

        A new object, not stop()/start(): the resampler carriers and AEC3
        adaptive-filter state are stale for a reopened device. Mirrors
        ``ScarecrowApp._build_fresh_aec(reuse_old_handle=True)``, but builds
        through ``_make_aec`` so an injected factory still applies. Returning
        None means stay degraded — never create a second aggregate here.
        """
        if old_aec is None:
            log.warning(
                "AEC tier-2 recovery has no old capture/aggregate — "
                "remaining on raw mic"
            )
            return None
        try:
            handle = old_aec.detach_mic_tap_handle()
        except Exception:
            # A failed handoff leaves the old capture still owning the
            # aggregate; tear it down rather than orphan the stream.
            with contextlib.suppress(Exception):
                old_aec.stop()
            raise
        if handle is None:
            log.warning(
                "AEC tier-2 recovery has no aggregate handle — remaining on raw mic"
            )
            return None
        fresh = self._make_aec(handle)
        try:
            fresh.start()
            if not bool(getattr(fresh, "is_alive", False)):
                with contextlib.suppress(Exception):
                    fresh.stop()
                raise AECReplacementError(
                    "tier-2 replacement did not open a live stream"
                )
            if mic_muted:
                fresh.pause(mic=True, far=False)
        except Exception:
            with contextlib.suppress(Exception):
                fresh.stop()
            raise
        return fresh

    def _run_pause_drain(
        self,
        batch: object,
        mic: object,
        system: object,
        elapsed: int,
        generation: int,
        session: object,
    ) -> None:
        """Complete the transcript boundary without delaying hardware pause."""
        error: Exception | None = None
        try:
            batch.pause_drain(mic, system, elapsed)
        except Exception as exc:
            error = exc
            log.exception("Native pause transcript drain failed")
        with self._lock:
            current = (
                generation == self._capture_generation
                and session is self._session
                and self._recording
                and self._paused
                and not self._discarded
            )
            if current:
                self._pause_drain_error = error
        if error is not None and current:
            self._runtime_status(f"Pause transcript drain failed: {error}", error=True)

    def _join_pause_drain_locked(self) -> None:
        """Join the active pause boundary with capture-operation ownership held."""
        with self._lock:
            thread = self._pause_drain_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        with self._lock:
            if self._pause_drain_thread is thread:
                self._pause_drain_thread = None

    def pause(self) -> object:
        """Pause active sources immediately, then drain the VAD window."""
        if self._backend is not None:
            result = self._backend.pause()
            with self._lock:
                self._paused = True
            return result
        with self._lock:
            if self._rebuild_busy:
                raise RuntimeCommandError(
                    RuntimeErrorCode.BUSY, "capture rebuild is busy"
                )
        with self._capture_operation_lock:
            with self._lock:
                if not self._recording:
                    raise RuntimeError("capture is not active")
                if self._rebuild_busy:
                    # A rotation owns the recorders right now: it would commit
                    # fresh, running replacements over a pause applied here.
                    raise RuntimeCommandError(
                        RuntimeErrorCode.BUSY, "capture rebuild is busy"
                    )
                if self._paused:
                    return None
                batch = self._batch
                mic = self._stt_source()
                system = self._sys_capture
                session = self._session
                generation = self._capture_generation
                elapsed = self.elapsed
                resources = (
                    self._aec_capture,
                    self._audio_recorder,
                    self._sys_capture,
                )
            for resource in resources:
                pause = getattr(resource, "pause", None)
                if not callable(pause):
                    continue
                with contextlib.suppress(Exception):
                    if resource is self._aec_capture:
                        pause(mic=not self._mic_muted, far=not self._sys_muted)
                    else:
                        pause()
            with self._lock:
                self._elapsed = elapsed
                self._paused = True
                self._pause_drain_error = None
                self._reset_liveness()
                if batch is not None:
                    thread = threading.Thread(
                        target=self._run_pause_drain,
                        args=(batch, mic, system, elapsed, generation, session),
                        name="scarecrow-pause-drain",
                        daemon=True,
                    )
                    self._pause_drain_thread = thread
                    thread.start()
        self._runtime_status("Paused")
        return None

    def resume(self) -> object:
        """Resume all unmuted sources after a pause."""
        if self._backend is not None:
            result = self._backend.resume()
            with self._lock:
                self._paused = False
            return result
        with self._capture_operation_lock:
            self._join_pause_drain_locked()
            with self._lock:
                if not self._recording:
                    raise RuntimeError("capture is not active")
                if self._rebuild_busy:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.BUSY, "capture rebuild is busy"
                    )
                if not self._paused:
                    return None
                if self._pause_drain_error is not None:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.CAPTURE_FAILURE,
                        f"pause transcript drain failed: {self._pause_drain_error}",
                    )
                self._paused = False
                self._started_at = self._monotonic() - self._elapsed
                self._aec_liveness_started_at = self._monotonic()
                # Same instance, restarted clock: drop its alive run so the
                # warm-up grace actually applies on the way back, without
                # forgetting that it was alive before the pause.
                self._aec_policy.note_warmup_restarted()
                self._reset_liveness()
            for resource in (
                self._audio_recorder,
                self._aec_capture,
                self._sys_capture,
            ):
                resume = getattr(resource, "resume", None)
                if not callable(resume):
                    continue
                if resource is self._aec_capture:
                    resume(mic=not self._mic_muted, far=not self._sys_muted)
                else:
                    resume()
        self._runtime_status("Recording")
        return None

    def _teardown_sources(self) -> None:
        for resource in (self._aec_capture, self._sys_capture, self._audio_recorder):
            stop = getattr(resource, "stop", None)
            if callable(stop):
                with contextlib.suppress(Exception):
                    stop()
        self._aec_capture = None
        self._sys_capture = None
        self._audio_recorder = None

    def stop(self) -> object:
        """Flush batches and durably close every capture before finalizing."""
        if self._backend is not None:
            result = self._backend.stop()
            with self._lock:
                self._recording = False
                self._paused = False
            return result
        with self._lock:
            if not self._recording and self._session is None:
                return None
            session = self._session
            batch = self._batch
            mic = self._stt_source()
            system = self._sys_capture
            elapsed = self.elapsed
            self._recording = False
            self._paused = False
            self._elapsed = elapsed
            self._stop_event.set()
        thread = self._poll_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        # A rotation can still own the recorders here: the join is bounded and
        # the poll thread may be inside finalize_rotation_worker. Take the
        # capture operation lock so teardown and session finalization never run
        # against a writer the rotation is still building or has just started.
        # _stop_event is already set, so the rotation's flush wait releases
        # promptly and this acquisition stays bounded.
        with self._capture_operation_lock:
            self._join_pause_drain_locked()
            return self._stop_locked(session, batch, mic, system, elapsed)

    def _stop_locked(self, session, batch, mic, system, elapsed: int) -> object:
        """Finish stop() with the capture operation lock held."""
        flush_error: Exception | None = None
        if batch is not None:
            try:
                batch.flush_final(mic, system, include_ui=False)
            except Exception as exc:
                flush_error = exc
                log.exception("Final native transcript flush failed")
                self._runtime_status(
                    f"Final transcript flush failed: {exc}", warning=True
                )
            with contextlib.suppress(Exception):
                batch.shutdown(wait=True)
        self._teardown_sources()
        transcriber = self._transcriber
        if transcriber is not None:
            with contextlib.suppress(Exception):
                transcriber.shutdown()
        if session is not None:
            with contextlib.suppress(Exception):
                session.append_event(
                    {
                        "type": "session_metrics",
                        "elapsed": elapsed,
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "word_count": self._word_count,
                    }
                )
            with contextlib.suppress(Exception):
                session.write_end_header()
            with contextlib.suppress(Exception):
                session.finalize()
            with contextlib.suppress(Exception):
                session.finalize_rename()
            # Keep the liveness marker until the owner of post-processing
            # explicitly closes it.  This prevents cleanup/report tools from
            # touching a session between phase 1 and summary/diarization.
            with self._lock:
                self._post_processing_pending = True
        self._batch = None
        self._poll_thread = None
        self._runtime_status("Stopped")
        if flush_error is not None:
            raise RuntimeError("final transcript flush failed") from flush_error
        return str(session.session_dir) if session is not None else None

    def complete_postprocessing(self) -> None:
        """Release the session marker after all post-processing is done."""
        session = self._session
        if session is not None and self.post_processing_pending:
            with contextlib.suppress(Exception):
                session.release_active_marker()
        with self._lock:
            self._post_processing_pending = False

    def begin_postprocessing(self, on_complete: Callable[..., object]) -> bool:
        """Start the native post-session pipeline on one owned worker."""
        with self._lock:
            if (
                self._backend is not None
                or not self._post_processing_pending
                or not self._postprocessing_resumable
            ):
                return False
            if self._pipeline_thread is not None and self._pipeline_thread.is_alive():
                self._pipeline_retry_requested = True
                return True
            session = self._session
            runtime = self._runtime
            if session is None or runtime is None:
                return False
            adapter = runtime.decision_adapter
            bind_session = getattr(adapter, "bind_session", None)
            if callable(bind_session):
                bind_session(session.session_dir)

            def run() -> None:
                error: str | None = None
                success = False
                summary_skipped = False
                processing_skipped = False
                discarded = False
                try:
                    from scarecrow.pipeline import (
                        NativePipelineControlRequestedError,
                        run_native_post_session_pipeline,
                    )

                    result = run_native_post_session_pipeline(
                        session,
                        n_segments=self._segment,
                        sys_audio_enabled=self._sys_audio,
                        cfg=self._default_cfg(),
                        request_decision=runtime.request_decision,
                        progress_callback=lambda message: runtime.emit_status(message),
                        skip_summary=self.skip_summary,
                        processing_control=self.processing_control,
                    )
                    summary_skipped = bool(getattr(result, "skipped", False))
                    self.complete_postprocessing()
                    success = True
                    if summary_skipped:
                        # The quick stop has been honored; any later run of
                        # this owner is a deliberate full pipeline.
                        self.skip_summary = False
                except NativePipelineControlRequestedError as control:
                    try:
                        self.finish_processing_control(control.action)
                        success = True
                        processing_skipped = control.action == "skip"
                        discarded = control.action == "discard"
                    except Exception as exc:
                        error = str(exc)
                        log.exception("native processing control failed")
                        runtime.emit_status(
                            f"Processing control failed: {error}", warning=True
                        )
                except Exception as exc:
                    control = None
                    with contextlib.suppress(Exception):
                        control = self.processing_control()
                    if control in {"skip", "discard"}:
                        try:
                            self.finish_processing_control(control)
                            success = True
                            processing_skipped = control == "skip"
                            discarded = control == "discard"
                        except Exception as control_exc:
                            error = str(control_exc)
                            log.exception("native processing control failed")
                    else:
                        error = str(exc)
                        log.exception("native post-session pipeline incomplete")
                        runtime.emit_status(
                            f"Post-processing incomplete: {error}", warning=True
                        )
                finally:
                    with self._lock:
                        self._pipeline_thread = None
                        retry = self._pipeline_retry_requested and not success
                        self._pipeline_retry_requested = False
                    on_complete(
                        success,
                        error,
                        summary_skipped=summary_skipped,
                        processing_skipped=processing_skipped,
                        discarded=discarded,
                    )
                    if retry:
                        self.begin_postprocessing(on_complete)

            self._pipeline_thread = threading.Thread(
                target=run,
                name="scarecrow-native-post-session",
                daemon=True,
            )
            self._pipeline_thread.start()
            return True

    def prepare_decision(self, request: DecisionRequest) -> None:
        """Atomically stamp the exact durable wait before blocking."""
        session = self._session
        if session is None:
            raise RuntimeError("decision has no active session")
        from scarecrow.session import PHASE_AWAITING_DECISION

        if not session.update_active_metadata(
            phase=PHASE_AWAITING_DECISION,
            phase_start=time.strftime("%Y-%m-%dT%H:%M:%S"),
            decision={
                "request_id": request.request_id,
                "kind": request.kind.value,
                "context": request.context,
            },
        ):
            raise RuntimeError("active marker could not record decision wait")

    def recover_postprocessing(self, session_name: str | None = None) -> str | None:
        """Discover one exact protected local pipeline or decision journal.

        When `session_name` is given, recover exactly that directory (a bare
        name under the recordings root) instead of requiring auto-discovery
        to find exactly one candidate under it.
        """
        root = Path(self._default_cfg().DEFAULT_RECORDINGS_DIR)
        from scarecrow.session import (
            Session,
            durable_wav_capture_layout,
            read_active_marker,
            session_is_live,
        )

        if session_name is not None:
            child = root / session_name
            marker_path = child / ".active"
            if not marker_path.exists():
                return None
            marker = read_active_marker(child)
            checkpoint_exists = (child / ".native-pipeline.json").exists()
            control_exists = (child / PROCESSING_CONTROL_FILENAME).exists()
            decisions_exist = (child / DurableDecisionAdapter.JOURNAL_DIR).exists()
            protected_evidence = checkpoint_exists or control_exists or decisions_exist
            if marker is None:
                if protected_evidence:
                    self._recovery_warning = (
                        "Protected native session has a malformed active marker; "
                        f"manual recovery required: {child.name}"
                    )
                    return "protected"
                return None
            if marker.get("owner") != "local-capture":
                return None
            interrupted_recording = marker.get("phase") is None
            wav_layout = (
                durable_wav_capture_layout(child)
                if interrupted_recording
                and not protected_evidence
                and not session_is_live(child)
                else None
            )
            if not protected_evidence and wav_layout is None:
                if interrupted_recording:
                    self._recovery_warning = (
                        "Interrupted recording has incomplete or unreadable WAV files; "
                        f"manual recovery required: {child.name}"
                    )
                    return "protected"
                return None
            decision_only_candidates = (
                [child]
                if decisions_exist and not (checkpoint_exists or control_exists)
                else []
            )
            candidate_markers = {child: marker}
            all_candidates = [child]
        else:
            if not root.exists():
                return None
            pipeline_candidates: list[Path] = []
            decision_only_candidates = []
            candidate_markers = {}
            wav_layout = None
            for child in sorted(path for path in root.iterdir() if path.is_dir()):
                marker_path = child / ".active"
                if not marker_path.exists():
                    continue
                marker = read_active_marker(child)
                checkpoint_exists = (child / ".native-pipeline.json").exists()
                control_exists = (child / PROCESSING_CONTROL_FILENAME).exists()
                decisions_exist = (child / DurableDecisionAdapter.JOURNAL_DIR).exists()
                protected_evidence = (
                    checkpoint_exists or control_exists or decisions_exist
                )
                if marker is None:
                    if protected_evidence:
                        self._recovery_warning = (
                            "Protected native session has a malformed active "
                            f"marker; manual recovery required: {child.name}"
                        )
                        return "protected"
                    continue
                if marker.get("owner") != "local-capture":
                    continue
                candidate_markers[child] = marker
                if checkpoint_exists or control_exists:
                    pipeline_candidates.append(child)
                elif decisions_exist:
                    decision_only_candidates.append(child)
            all_candidates = pipeline_candidates + decision_only_candidates
            # A no-phase marker has no durable stop/checkpoint contract. Keep
            # it for the explicit, session-targeted Recordings action instead
            # of silently beginning old-audio processing during worker startup.
            if not all_candidates:
                return None
            if len(all_candidates) != 1:
                self._recovery_warning = (
                    "Multiple protected native sessions require manual recovery"
                )
                return "protected"

        session_dir = all_candidates[0]
        if session_dir in decision_only_candidates:
            with self._lock:
                self._session = Session.open_existing(session_dir)
                self._post_processing_pending = True
                self._postprocessing_resumable = False
                self._recovery_warning = (
                    "Protected native decisions were recovered, but the pipeline "
                    "checkpoint is missing; answers will be saved and manual "
                    "reprocessing is required"
                )
            return "protected"
        checkpoint_path = session_dir / ".native-pipeline.json"
        marker_adopted = False
        interrupted_recording = candidate_markers[session_dir].get("phase") is None
        if (
            interrupted_recording
            and not checkpoint_path.exists()
            and not (session_dir / PROCESSING_CONTROL_FILENAME).exists()
        ):
            wav_layout = durable_wav_capture_layout(session_dir)
            if wav_layout is None:
                self._recovery_warning = (
                    "Interrupted recording has incomplete or unreadable WAV files; "
                    f"manual recovery required: {session_dir.name}"
                )
                return "protected"
            recovered_session = Session.open_existing(session_dir)
            if not recovered_session.adopt_stale_active_marker(
                candidate_markers[session_dir]
            ):
                self._recovery_warning = (
                    "Interrupted recording ownership changed during recovery; "
                    f"manual recovery required: {session_dir.name}"
                )
                return "protected"
            marker_adopted = True
            try:
                DurableDecisionAdapter._atomic_write(
                    checkpoint_path,
                    {
                        "version": 1,
                        "completed": [],
                        "n_segments": wav_layout[0],
                        "sys_audio_enabled": wav_layout[1],
                        "skip_summary": False,
                    },
                )
            except OSError:
                self._recovery_warning = (
                    "Interrupted recording could not create a recovery checkpoint; "
                    f"manual recovery required: {session_dir.name}"
                )
                return "protected"
        else:
            recovered_session = Session.open_existing(session_dir)
        try:
            if not checkpoint_path.exists():
                control = json.loads(
                    (session_dir / PROCESSING_CONTROL_FILENAME).read_text(
                        encoding="utf-8"
                    )
                )
                DurableDecisionAdapter._atomic_write(
                    checkpoint_path,
                    {
                        "version": 1,
                        "completed": [],
                        "n_segments": int(control["n_segments"]),
                        "sys_audio_enabled": bool(control["sys_audio_enabled"]),
                        "skip_summary": bool(control.get("skip_summary", False)),
                    },
                )
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            if not isinstance(checkpoint, dict) or checkpoint.get("version") != 1:
                raise ValueError("unsupported checkpoint")
            segments = int(checkpoint["n_segments"])
            sys_audio = bool(checkpoint["sys_audio_enabled"])
            if segments < 1:
                raise ValueError("invalid segment count")
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            self._recovery_warning = (
                "Protected native pipeline checkpoint is malformed; manual "
                f"recovery required: {session_dir.name}"
            )
            return "protected"
        if not marker_adopted and not recovered_session.adopt_stale_active_marker(
            candidate_markers[session_dir]
        ):
            self._recovery_warning = (
                "Protected native pipeline ownership changed during recovery; "
                f"manual recovery required: {session_dir.name}"
            )
            return "protected"
        with self._lock:
            self._session = recovered_session
            self._segment = segments
            self._sys_audio = sys_audio
            self._post_processing_pending = True
            self._postprocessing_resumable = True
            # A recovered pipeline always resumes into the summary steps; the
            # persisted "skip_summary" flag records the original quick stop
            # but never suppresses recovery.
            self._skip_summary = False
        return "resumable"

    @property
    def postprocessing_resumable(self) -> bool:
        """Whether durable evidence is sufficient to restart pipeline work."""
        with self._lock:
            return self._postprocessing_resumable

    @property
    def recovery_warning(self) -> str | None:
        """Bounded actionable recovery warning, when automatic resume is unsafe."""
        with self._lock:
            return self._recovery_warning

    @property
    def skip_summary(self) -> bool:
        """Whether post-processing summary generation should be skipped."""
        with self._lock:
            return self._skip_summary

    @skip_summary.setter
    def skip_summary(self, value: bool) -> None:
        with self._lock:
            self._skip_summary = bool(value)

    def request_processing_control(self, action: str) -> dict[str, object]:
        """Persist a skip/discard intent without interrupting an active writer."""
        if action not in {"skip", "discard"}:
            raise ValueError("processing control must be skip or discard")
        with self._lock:
            session = self._session
            if session is None:
                raise RuntimeError("processing session is unavailable")
            path = session.session_dir / PROCESSING_CONTROL_FILENAME
            existing = self.processing_control()
            effective = "discard" if "discard" in {existing, action} else "skip"
            payload = {
                "version": 1,
                "action": effective,
                "requested_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "n_segments": self._segment,
                "sys_audio_enabled": self._sys_audio,
                "skip_summary": self.skip_summary,
            }
            temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            with temp.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
        return {"action": effective, "pending": True}

    def processing_control(self) -> str | None:
        """Return the durable processing intent, failing closed if malformed."""
        with self._lock:
            session = self._session
            if session is None:
                return None
            path = session.session_dir / PROCESSING_CONTROL_FILENAME
            if not path.exists():
                return None
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                action = payload.get("action") if payload.get("version") == 1 else None
            except (OSError, json.JSONDecodeError, AttributeError) as exc:
                raise RuntimeError("processing control is malformed") from exc
            if action not in {"skip", "discard"}:
                raise RuntimeError("processing control is malformed")
            return str(action)

    def finish_processing_control(self, action: str) -> str | None:
        """Apply a durable control after the active pipeline stage has unwound."""
        with self._lock:
            session = self._session
        if session is None:
            return None
        source = session.session_dir
        control_path = source / PROCESSING_CONTROL_FILENAME
        if action == "skip":
            self.complete_postprocessing()
            control_path.unlink(missing_ok=True)
            self._runtime_status("Remaining processing skipped")
            return str(source)
        if action != "discard":
            raise ValueError("processing control must be skip or discard")
        target = source.parent / ".discarded" / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        (target / ".active").unlink(missing_ok=True)
        with self._lock:
            self._post_processing_pending = False
            self._session = None
            self._discarded = True
        self._runtime_status("Recording discarded")
        return str(target)

    @property
    def word_count(self) -> int:
        """Running total of whitespace-separated words across final transcripts."""
        with self._lock:
            return self._word_count

    def discard(self) -> object:
        """Stop without transcribing, then move the session to ``.discarded``."""
        if self._backend is not None:
            result = self._backend.discard()
            with self._lock:
                self._recording = False
                self._paused = False
            return result
        with self._lock:
            batch = self._batch
            session = self._session
            self._recording = False
            self._stop_event.set()
        thread = self._poll_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        # Renaming the session directory under a rotation that is still
        # building replacement writers into it moves the tree out from under a
        # live writer. Serialize on the capture operation owner; the rotation's
        # flush wait already breaks on _stop_event.
        with self._capture_operation_lock:
            self._join_pause_drain_locked()
            with self._lock:
                self._discarded = True
                self._recording = False
                self._paused = False
            return self._discard_locked(batch, session)

    def _discard_locked(self, batch, session) -> object:
        """Finish discard() with the capture operation lock held."""
        if batch is not None:
            with contextlib.suppress(Exception):
                batch.set_ignore_results(True)
            with contextlib.suppress(Exception):
                batch.shutdown(wait=True)
        self._teardown_sources()
        if session is None:
            return None
        source = session.session_dir
        target = source.parent / ".discarded" / source.name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            with contextlib.suppress(Exception):
                session.release_active_marker()
        except OSError:
            with contextlib.suppress(Exception):
                session.finalize()
                session.release_active_marker()
            target = source
        self._session = session
        with self._lock:
            self._post_processing_pending = False
        self._batch = None
        self._poll_thread = None
        self._runtime_status("Discarded")
        return str(target)


class CallbackCaptureOwner:
    """Lifecycle adapter for an existing capture implementation.

    The adapter is intentionally boring: all capture construction, AEC
    recovery, and durable teardown stay behind these callbacks, while the
    coordinator owns when each callback may run and which writer is active.
    """

    def __init__(
        self,
        *,
        start: Callable[[Mapping[str, object]], object],
        pause: Callable[[], object],
        resume: Callable[[], object],
        stop: Callable[[], object],
        discard: Callable[[], object] | None = None,
        append_annotation: Callable[..., object] | None = None,
        force_flush: Callable[[], object] | None = None,
        set_muted: Callable[[str, bool], object] | None = None,
        set_gain: Callable[[str, str], object] | None = None,
        input_devices: Callable[[], object] | None = None,
        switch_input: Callable[[int], object] | None = None,
    ) -> None:
        self._start = start
        self._pause = pause
        self._resume = resume
        self._stop = stop
        self._discard = discard or stop
        self._append_annotation = append_annotation
        self._force_flush = force_flush
        self._set_muted = set_muted
        self._set_gain = set_gain
        self._input_devices = input_devices
        self._switch_input = switch_input
        self.skip_summary: bool = False
        self.word_count: int = 0

    def start(self, payload: Mapping[str, object]) -> object:
        return self._start(payload)

    def pause(self) -> object:
        return self._pause()

    def resume(self) -> object:
        return self._resume()

    def stop(self) -> object:
        return self._stop()

    def discard(self) -> object:
        return self._discard()

    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object:
        """Call a legacy TUI annotation callback without changing its contract."""
        if self._append_annotation is None:
            raise RuntimeError("annotations are unavailable")
        return self._append_annotation(kind, text, source=source)

    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object:
        raise RuntimeError("annotation updates are unavailable")

    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object:
        raise RuntimeError("annotation deletes are unavailable")

    def annotation_snapshot(self) -> object:
        """No durable history behind this delegate, so an empty projection.

        Returned rather than raised: a client that asks for the snapshot on
        every connect must not be told the whole surface is broken just
        because this backend keeps no annotations.
        """
        return {"annotations": [], "session_id": "", "revision": 0}

    def recall_speaker_hint(self) -> object:
        return _null_speaker_recall()

    def force_flush(self) -> object:
        if self._force_flush is None:
            raise RuntimeError("force flush is unavailable")
        return self._force_flush()

    def set_muted(self, source: str, muted: bool) -> object:
        if self._set_muted is None:
            raise RuntimeError("mute control is unavailable")
        return self._set_muted(source, muted)

    def set_gain(self, source: str, preset: str) -> object:
        if self._set_gain is None:
            raise RuntimeError("gain control is unavailable")
        return self._set_gain(source, preset)

    def input_devices(self) -> object:
        if self._input_devices is None:
            raise RuntimeError("input device inventory is unavailable")
        return self._input_devices()

    def switch_input(self, device_id: int) -> object:
        if self._switch_input is None:
            raise RuntimeError("input switching is unavailable")
        return self._switch_input(device_id)


class QueueDecisionAdapter:
    """Decision adapter for a non-terminal client.

    Requests are delivered through ``on_request`` when supplied; otherwise
    callers can poll :meth:`pending`.  ``resolve`` completes the matching
    future, which is how the socket bridge answers a request without reading
    a terminal or editor.
    """

    def __init__(
        self, on_request: Callable[[DecisionRequest], object] | None = None
    ) -> None:
        self._on_request = on_request
        self._pending: deque[DecisionRequest] = deque()
        self._futures: dict[str, Future[DecisionResult]] = {}
        self._lock = threading.Lock()

    def request(self, request: DecisionRequest) -> DecisionResult | None:
        with self._lock:
            future: Future[DecisionResult] = Future()
            self._futures[request.request_id] = future
            self._pending.append(request)
        if self._on_request is not None:
            try:
                immediate = self._on_request(request)
            except Exception:
                log.exception("decision adapter callback failed")
                immediate = None
            if isinstance(immediate, DecisionResult):
                self.resolve(immediate)
                return immediate
            elif immediate is not None:
                result = DecisionResult(request.request_id, request.kind, immediate)
                self.resolve(result)
                return result
        return None

    def pending(self) -> list[DecisionRequest]:
        with self._lock:
            items = list(self._pending)
            self._pending.clear()
            return items

    def resolve(self, result: DecisionResult) -> bool:
        with self._lock:
            expected = next(
                (
                    request
                    for request in self._pending
                    if request.request_id == result.request_id
                ),
                None,
            )
            if expected is not None and expected.kind is not result.kind:
                return False
            future = self._futures.pop(result.request_id, None)
        if future is None:
            return False
        future.set_result(result)
        return True

    def has_request(self, request_id: str) -> bool:
        """Return whether *request_id* is currently unresolved."""
        with self._lock:
            return request_id in self._futures

    def resolve_processing_control(self, action: str) -> int:
        """Resolve every current waiter with one non-user control result."""
        with self._lock:
            requests = [
                request
                for request in self._pending
                if request.request_id in self._futures
            ]
        resolved = 0
        for request in requests:
            if self.resolve(
                DecisionResult(
                    request.request_id,
                    request.kind,
                    {"action": action},
                    accepted=True,
                )
            ):
                resolved += 1
        return resolved

    def wait(
        self, request_id: str, timeout: float | None = None
    ) -> DecisionResult | None:
        with self._lock:
            future = self._futures.get(request_id)
        if future is None:
            return None
        try:
            return future.result(timeout=timeout)
        except (FutureTimeout, RuntimeError):
            return None


class DurableDecisionAdapter(QueueDecisionAdapter):
    """Queue adapter with an atomic per-session request journal.

    Request files are the unresolved source of truth.  Resolution is first
    persisted under ``resolved/`` and only then removes that one request file,
    so a lost acknowledgement is safely repeatable after reconnect/relaunch.
    """

    JOURNAL_DIR = ".native-decisions"

    def __init__(
        self, on_request: Callable[[DecisionRequest], object] | None = None
    ) -> None:
        super().__init__(on_request=on_request)
        self._journal_dir: Path | None = None
        self._replayed: set[str] = set()

    @staticmethod
    def _atomic_write(path: Path, payload: Mapping[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)

    def bind_session(self, session_dir: Path | str) -> None:
        """Bind and load unresolved requests left by an earlier process."""
        journal = Path(session_dir) / self.JOURNAL_DIR
        journal.mkdir(parents=True, exist_ok=True)
        (journal / "resolved").mkdir(exist_ok=True)
        with self._lock:
            self._journal_dir = journal
            self._replayed.clear()
            for path in sorted(journal.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    request = DecisionRequest(
                        request_id=str(data["request_id"]),
                        kind=DecisionKind(str(data["kind"])),
                        prompt=str(data["prompt"]),
                        options=tuple(str(v) for v in data.get("options", [])),
                        context=dict(data.get("context", {})),
                    )
                except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                    log.exception("malformed durable decision request: %s", path)
                    continue
                if request.request_id not in self._futures:
                    self._futures[request.request_id] = Future()
                    self._pending.append(request)

    def request(self, request: DecisionRequest) -> DecisionResult | None:
        journal = self._journal_dir
        if journal is not None:
            resolved = journal / "resolved" / f"{request.request_id}.json"
            if resolved.exists():
                try:
                    data = json.loads(resolved.read_text(encoding="utf-8"))
                    if DecisionKind(str(data["kind"])) is not request.kind:
                        raise ValueError("resolved decision kind mismatch")
                    if bool(data.get("accepted", True)):
                        return DecisionResult(
                            request.request_id,
                            request.kind,
                            data.get("value"),
                            accepted=True,
                            note=(
                                data.get("note")
                                if isinstance(data.get("note"), str)
                                else None
                            ),
                        )
                except (OSError, ValueError, KeyError, json.JSONDecodeError):
                    log.exception("malformed durable decision result: %s", resolved)
                    return None
            if self.has_request(request.request_id):
                return None
            self._atomic_write(
                journal / f"{request.request_id}.json", request.to_payload()
            )
        return super().request(request)

    def replay(self) -> list[DecisionRequest]:
        """Return each unresolved request once for the current connection."""
        with self._lock:
            requests = [
                request
                for request in self._pending
                if request.request_id not in self._replayed
            ]
            self._replayed.update(request.request_id for request in requests)
            return requests

    def reconnect(self) -> None:
        """Permit one replay of each still-unresolved request."""
        with self._lock:
            self._replayed.clear()

    def resolve(self, result: DecisionResult) -> bool:
        journal = self._journal_dir
        request_path = journal / f"{result.request_id}.json" if journal else None
        resolved_path = (
            journal / "resolved" / f"{result.request_id}.json" if journal else None
        )
        expected_kind: DecisionKind | None = None
        with self._lock:
            expected = next(
                (
                    request
                    for request in self._pending
                    if request.request_id == result.request_id
                ),
                None,
            )
            if expected is not None:
                expected_kind = expected.kind
        if expected_kind is None and request_path is not None and request_path.exists():
            try:
                request_data = json.loads(request_path.read_text(encoding="utf-8"))
                expected_kind = DecisionKind(str(request_data["kind"]))
            except (OSError, ValueError, KeyError, json.JSONDecodeError):
                return False
        known = expected_kind is not None
        if resolved_path is not None and resolved_path.exists():
            try:
                resolved_data = json.loads(resolved_path.read_text(encoding="utf-8"))
                if DecisionKind(str(resolved_data["kind"])) is not result.kind:
                    return False
                if bool(resolved_data.get("accepted", True)):
                    return True
            except (OSError, ValueError, KeyError, json.JSONDecodeError):
                return False
        if not known:
            return False
        if expected_kind is not result.kind:
            return False
        if resolved_path is not None and result.accepted:
            self._atomic_write(
                resolved_path,
                {
                    "request_id": result.request_id,
                    "kind": result.kind.value,
                    "value": result.value,
                    "accepted": result.accepted,
                    "note": result.note,
                },
            )
            if request_path is not None:
                request_path.unlink(missing_ok=True)
        # Rejections are answers to the current waiter, not terminal
        # resolutions. Keep the request journaled so the next attempt with
        # the same ID can prompt again after the pipeline reports the retry.
        # A replayed request may have no live waiter after relaunch. Accepted
        # results remain durable; rejected results stay journaled for retry.
        super().resolve(result)
        with self._lock:
            self._pending = deque(
                request
                for request in self._pending
                if request.request_id != result.request_id
            )
        return True


class TUIDecisionAdapter(QueueDecisionAdapter):
    """Decision adapter seam for the existing TUI.

    The callback is injected by ``ScarecrowApp``; this class never reaches for
    stdin or an editor.  Existing terminal review screens can remain an
    adapter while the owner and event protocol stay identical to the native
    path.
    """


class EventBuffer:
    """Bounded event buffer with meter coalescing and visible overflow."""

    def __init__(self, capacity: int = DEFAULT_EVENT_CAPACITY) -> None:
        if capacity < 4:
            raise ValueError("event capacity must be at least 4")
        self.capacity = capacity
        self._events: deque[RuntimeEvent] = deque()
        self._lock = threading.Lock()
        self.dropped = 0

    def publish(self, event: RuntimeEvent) -> None:
        with self._lock:
            if event.name is EventName.METER:
                # Keep only the newest meter event; a slow native view must not
                # retain hundreds of stale samples.
                self.dropped += sum(
                    item.name is EventName.METER for item in self._events
                )
                self._events = deque(
                    item for item in self._events if item.name is not EventName.METER
                )
            while len(self._events) >= self.capacity:
                removable = next(
                    (item for item in self._events if item.name is EventName.METER),
                    None,
                )
                if removable is None:
                    removable = self._events[0]
                self._events.remove(removable)
                self.dropped += 1
            self._events.append(event)

    def drain(self, limit: int | None = None) -> list[RuntimeEvent]:
        with self._lock:
            if limit is None or limit < 0:
                limit = len(self._events)
            result: list[RuntimeEvent] = []
            while self._events and len(result) < limit:
                result.append(self._events.popleft())
            return result

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)


class WriterLease:
    """Single-writer token shared by adapters in one process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: str | None = None

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner

    def acquire(self, owner: str) -> None:
        with self._lock:
            if self._owner is not None and self._owner != owner:
                raise RuntimeError(f"capture writer is owned by {self._owner}")
            self._owner = owner

    def release(self, owner: str) -> None:
        with self._lock:
            if self._owner == owner:
                self._owner = None


class RuntimeCoordinator:
    """Headless lifecycle owner consumed by TUI and native bridge clients."""

    def __init__(
        self,
        *,
        capture: CaptureOwner | None = None,
        decision_adapter: DecisionAdapter | None = None,
        event_capacity: int = DEFAULT_EVENT_CAPACITY,
        event_sink: Callable[[RuntimeEvent], object] | None = None,
        writer_lease: WriterLease | None = None,
        owner_id: str = "runtime",
    ) -> None:
        self.owner_id = _request_id(owner_id)
        self.capture: CaptureOwner = capture or NullCaptureOwner()
        self.decision_adapter = decision_adapter or QueueDecisionAdapter()
        self.events = EventBuffer(event_capacity)
        self.writer_lease = writer_lease or WriterLease()
        self._event_sink = event_sink
        self._state = RuntimeState.IDLE
        self._sequence = 0
        self._lock = threading.RLock()
        self._accepting = True
        self._active_payload: dict[str, object] = {}
        self._closed = threading.Event()
        self._postprocessing_ready = False
        bind_runtime = getattr(self.capture, "bind_runtime", None)
        if callable(bind_runtime):
            bind_runtime(self)

    @property
    def state(self) -> RuntimeState:
        with self._lock:
            return self._state

    @property
    def accepting(self) -> bool:
        with self._lock:
            return self._accepting

    def bind_event_sink(self, sink: Callable[[RuntimeEvent], object] | None) -> None:
        """Attach or replace the presentation event sink."""
        with self._lock:
            self._event_sink = sink

    def _emit(self, name: EventName, **payload: object) -> RuntimeEvent:
        with self._lock:
            self._sequence += 1
            event = RuntimeEvent(
                sequence=self._sequence,
                name=name,
                state=self._state,
                timestamp=time.time(),
                payload=dict(payload),
            )
            self.events.publish(event)
        if self._event_sink is not None:
            try:
                self._event_sink(event)
            except Exception:
                log.exception("runtime event sink failed")
        return event

    def drain_events(self, limit: int | None = None) -> list[RuntimeEvent]:
        return self.events.drain(limit)

    def _capture_session_id(self) -> str:
        """The capture owner's live session id, or "" if it exposes none."""
        try:
            value = getattr(self.capture, "session_id", "")
        except Exception:
            return ""
        return str(value or "")

    def _capture_session_started_at(self) -> float:
        """The capture owner's canonical session wall clock, or 0.0."""
        try:
            value = getattr(self.capture, "session_started_at", 0.0)
        except Exception:
            return 0.0
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _capture_telemetry(self) -> dict[str, object] | None:
        """Measured capture counters, or None when the owner has none.

        Returning None rather than an empty dict is the point: a client must
        be able to say "unavailable" instead of rendering a zero that nothing
        actually measured.
        """
        try:
            value = getattr(self.capture, "capture_telemetry", None)
        except Exception:
            return None
        if callable(value):
            try:
                value = value()
            except Exception:
                log.debug("capture telemetry unavailable", exc_info=True)
                return None
        if not isinstance(value, Mapping):
            return None
        return dict(value)

    def _transition(self, state: RuntimeState, **payload: object) -> None:
        self._state = state
        payload.setdefault("session_id", self._capture_session_id())
        payload.setdefault("started_at", self._capture_session_started_at())
        self._emit(EventName.STATE, state=state.value, **payload)

    def _call_capture(
        self, action: str, payload: Mapping[str, object] | None = None
    ) -> object:
        method = getattr(self.capture, action, None)
        if not callable(method):
            raise RuntimeError(f"capture owner does not implement {action}()")
        return method(payload or {}) if action == "start" else method()

    def _call_capture_with(self, action: str, *args, **kwargs) -> object:
        method = getattr(self.capture, action, None)
        if not callable(method):
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                f"capture owner does not implement {action}()",
            )
        try:
            return method(*args, **kwargs)
        except RuntimeCommandError:
            raise
        except (RuntimeError, OSError) as exc:
            message = str(exc)
            if "busy" in message:
                code = RuntimeErrorCode.BUSY
            elif "stale" in message:
                code = RuntimeErrorCode.STALE
            elif "not active" in message:
                code = RuntimeErrorCode.INVALID_STATE
            elif "unavailable" in message:
                code = RuntimeErrorCode.UNAVAILABLE
            else:
                code = RuntimeErrorCode.CAPTURE_FAILURE
            raise RuntimeCommandError(code, message) from exc
        except (TypeError, ValueError) as exc:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, str(exc)
            ) from exc

    def dispatch(
        self, command: RuntimeCommand | Mapping[str, object]
    ) -> RuntimeResponse:
        """Validate and execute one command without touching a terminal."""
        try:
            parsed = (
                command
                if isinstance(command, RuntimeCommand)
                else RuntimeCommand.from_message(command)
            )
        except (ValueError, TypeError) as exc:
            return RuntimeResponse(
                request_id=_request_id(None),
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.INVALID_COMMAND,
                error=str(exc),
                command=_attempted_command(command),
            )
        try:
            payload = self._dispatch_validated(parsed)
            return RuntimeResponse(
                parsed.request_id,
                True,
                self.state,
                payload=payload,
                command=parsed.name.value,
            )
        except RuntimeCommandError as exc:
            return RuntimeResponse(
                parsed.request_id,
                False,
                self.state,
                error_code=exc.code,
                error=str(exc),
                command=parsed.name.value,
            )
        except Exception as exc:
            log.exception("runtime command %s failed", parsed.name.value)
            with self._lock:
                self._state = RuntimeState.ERROR
            self._emit(
                EventName.ERROR,
                code=RuntimeErrorCode.CAPTURE_FAILURE.value,
                message=str(exc),
            )
            return RuntimeResponse(
                parsed.request_id,
                False,
                self.state,
                error_code=RuntimeErrorCode.CAPTURE_FAILURE,
                error=str(exc),
                command=parsed.name.value,
            )

    def _dispatch_validated(self, command: RuntimeCommand) -> dict[str, object]:
        name = command.name
        payload = command.payload
        if name is CommandName.START:
            with self._lock:
                if not self._accepting:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.SHUTTING_DOWN, "runtime is shutting down"
                    )
                if self._state in {
                    RuntimeState.RECORDING,
                    RuntimeState.PAUSED,
                    RuntimeState.PROCESSING,
                }:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.BUSY, "a recording is already active"
                    )
                self.writer_lease.acquire(self.owner_id)
                self._active_payload = dict(payload)
            try:
                result = self._call_capture("start", payload)
            except Exception:
                self.writer_lease.release(self.owner_id)
                raise
            with self._lock:
                self._transition(RuntimeState.RECORDING, result=result)
            self._emit(EventName.LIFECYCLE, action="started")
            return {"result": result} if result is not None else {}
        if name is CommandName.PAUSE:
            self._require_state({RuntimeState.RECORDING}, "pause")
            result = self._call_capture("pause")
            with self._lock:
                self._transition(RuntimeState.PAUSED, result=result)
            self._emit(EventName.LIFECYCLE, action="paused")
            self._emit_event_line("Recording paused")
            return {"result": result} if result is not None else {}
        if name is CommandName.RESUME:
            self._require_state({RuntimeState.PAUSED}, "resume")
            result = self._call_capture("resume")
            with self._lock:
                self._transition(RuntimeState.RECORDING, result=result)
            self._emit(EventName.LIFECYCLE, action="resumed")
            self._emit_event_line("Recording resumed")
            return {"result": result} if result is not None else {}
        if name in {CommandName.STOP, CommandName.STOP_WITHOUT_SUMMARY}:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, name.value
            )
            with self._lock:
                self._transition(RuntimeState.PROCESSING)
            if name is CommandName.STOP_WITHOUT_SUMMARY and hasattr(
                self.capture, "skip_summary"
            ):
                self.capture.skip_summary = True
            try:
                result = self._call_capture("stop")
            finally:
                self.writer_lease.release(self.owner_id)
            begin = getattr(self.capture, "begin_postprocessing", None)
            pending = bool(getattr(self.capture, "post_processing_pending", False))
            if callable(begin) and pending:
                with self._lock:
                    self._postprocessing_ready = True
                self._emit(EventName.LIFECYCLE, action="capture_closed")
            else:
                with self._lock:
                    self._transition(RuntimeState.STOPPED, result=result)
                self._emit(EventName.LIFECYCLE, action="stopped")
            return {"result": result} if result is not None else {}
        if name is CommandName.DISCARD:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, "discard"
            )
            try:
                result = self._call_capture("discard")
            finally:
                self.writer_lease.release(self.owner_id)
            with self._lock:
                self._transition(RuntimeState.DISCARDED, result=result)
            self._emit(EventName.LIFECYCLE, action="discarded")
            return {"result": result} if result is not None else {}
        if name in {
            CommandName.SKIP_PROCESSING,
            CommandName.DISCARD_PROCESSING,
        }:
            self._require_state({RuntimeState.PROCESSING}, name.value)
            action = "discard" if name is CommandName.DISCARD_PROCESSING else "skip"
            result = self._call_capture_with("request_processing_control", action)
            effective = (
                str(result.get("action", action))
                if isinstance(result, Mapping)
                else action
            )
            resolver = getattr(
                self.decision_adapter, "resolve_processing_control", None
            )
            unblocked = int(resolver(effective)) if callable(resolver) else 0
            message = (
                "Discard requested; finishing the current processing step safely"
                if effective == "discard"
                else "Skip requested; finishing the current processing step safely"
            )
            self.emit_status(
                message,
                processing_control=effective,
                pending=True,
            )
            return {
                "action": effective,
                "pending": True,
                "decisions_unblocked": unblocked,
            }
        if name is CommandName.STATUS:
            status: dict[str, object] = {
                "state": self.state.value,
                "writer": self.writer_lease.owner,
                "session_id": self._capture_session_id(),
                "started_at": self._capture_session_started_at(),
            }
            telemetry = self._capture_telemetry()
            if telemetry is not None:
                status["telemetry"] = telemetry
            return status
        if name is CommandName.HEARTBEAT:
            self._emit(EventName.STATUS, status="alive")
            return {"state": self.state.value}
        if name is CommandName.SHUTDOWN:
            self.shutdown()
            return {"state": self.state.value}
        if name in {CommandName.ANNOTATION_UPDATE, CommandName.ANNOTATION_DELETE}:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, name.value
            )
            try:
                annotation_id = ScarecrowHeadlessCaptureOwner._annotation_id(
                    payload.get("annotation_id")
                )
                operation_id = ScarecrowHeadlessCaptureOwner._annotation_id(
                    payload.get("operation_id"), field_name="operation_id"
                )
                source = (
                    _bounded_text(
                        payload.get(
                            "source", self._active_payload.get("surface", "native")
                        ),
                        field_name="source",
                    )
                    or "native"
                )
                if name is CommandName.ANNOTATION_UPDATE:
                    text = _bounded_text(payload.get("text", payload.get("value", "")))
                    if not text:
                        raise ValueError("annotation_update text is empty")
            except ValueError as exc:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, str(exc)
                ) from exc
            if name is CommandName.ANNOTATION_UPDATE:
                result = self._call_capture_with(
                    "update_annotation",
                    annotation_id,
                    text,
                    operation_id=operation_id,
                    source=source,
                )
            else:
                result = self._call_capture_with(
                    "delete_annotation",
                    annotation_id,
                    operation_id=operation_id,
                    source=source,
                )
            return {
                "annotation_id": annotation_id,
                "operation_id": operation_id,
                "result": result,
            }
        if name is CommandName.ANNOTATIONS:
            # Read-only replay for a (re)connecting client. Deliberately NOT
            # gated on RECORDING/PAUSED alone being "safe to mutate": it
            # mutates nothing, and a client that attaches mid-session needs it
            # before it can render anything truthful.
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, name.value
            )
            snapshot = self._call_capture_with("annotation_snapshot")
            return dict(snapshot) if isinstance(snapshot, Mapping) else {}
        if name in {
            CommandName.NAME,
            CommandName.NOTE,
            CommandName.CONTEXT,
            CommandName.TASK,
            CommandName.SPEAKER,
        }:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, name.value
            )
            try:
                text = _bounded_text(payload.get("text", payload.get("value", "")))
            except ValueError as exc:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, str(exc)
                ) from exc
            if not text and name not in {CommandName.TASK, CommandName.CONTEXT}:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, f"{name.value} text is empty"
                )
            raw_source = payload.get(
                "source", self._active_payload.get("surface", "native")
            )
            try:
                source = _bounded_text(raw_source, field_name="source") or "native"
                annotation_id = ScarecrowHeadlessCaptureOwner._annotation_id(
                    payload.get("annotation_id")
                )
            except ValueError as exc:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, str(exc)
                ) from exc
            result = self._call_capture_with(
                "append_annotation",
                name.value,
                text,
                source=source,
                annotation_id=annotation_id,
            )
            self._emit(
                EventName.STATUS, annotation=name.value, text=text, source=source
            )
            for line in self._annotation_event_lines(name.value, text):
                self._emit_event_line(line)
            return {
                "text": text,
                "source": source,
                "annotation_id": annotation_id,
                "result": result,
            }
        if name is CommandName.SPEAKER_RECALL:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, "recall speakers"
            )
            recalled = self._call_capture_with("recall_speaker_hint")
            if not isinstance(recalled, Mapping):
                return _null_speaker_recall()
            prior = recalled.get("prior_session")
            if recalled.get("hint") and prior:
                self._emit_event_line(f"\u21bb recalled speakers from {prior}")
            reply: dict[str, object] = {
                "hint": recalled.get("hint"),
                "prior_session": prior,
            }
            if recalled.get("timed_out"):
                self._emit_event_line(
                    "\u21bb speaker recall timed out \u2014 try again"
                )
                reply["timed_out"] = True
            return reply
        if name is CommandName.FLUSH:
            self._require_state({RuntimeState.RECORDING, RuntimeState.PAUSED}, "flush")
            result = self._call_capture_with("force_flush")
            self._emit_event_line("Flushed pending audio")
            return {"result": result}
        if name is CommandName.MUTE:
            self._require_state({RuntimeState.RECORDING, RuntimeState.PAUSED}, "mute")
            source = str(payload.get("source", ""))
            muted = payload.get("muted")
            if not isinstance(muted, bool):
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "muted must be a boolean"
                )
            result = self._call_capture_with("set_muted", source, muted)
            self._emit_event_line(
                f"{_SOURCE_LABELS.get(source, source)}"
                f" {'muted' if muted else 'unmuted'}"
            )
            return {"result": result}
        if name is CommandName.GAIN:
            self._require_state({RuntimeState.RECORDING, RuntimeState.PAUSED}, "gain")
            source = str(payload.get("source", ""))
            preset = str(payload.get("preset", ""))
            result = self._call_capture_with("set_gain", source, preset)
            self._emit_event_line(
                f"{_SOURCE_LABELS.get(source, source)} gain \u2192 {preset}"
            )
            return {"result": result}
        if name is CommandName.INPUT_DEVICES:
            return {"devices": self._call_capture_with("input_devices")}
        if name is CommandName.SWITCH_INPUT:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, "switch input"
            )
            raw_device_id = payload.get("device_id", payload.get("id"))
            if isinstance(raw_device_id, bool) or not isinstance(raw_device_id, int):
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "device_id must be an integer"
                )
            result = self._call_capture_with("switch_input", raw_device_id)
            self._emit_event_line("Input device switched")
            return {"result": result}
        if name is CommandName.DECISION:
            return self._resolve_decision_message(payload)
        if name is CommandName.RECOVER:
            with self._lock:
                state = self._state
            if state in {
                RuntimeState.RECORDING,
                RuntimeState.PAUSED,
                RuntimeState.PROCESSING,
            }:
                raise RuntimeCommandError(
                    RuntimeErrorCode.BUSY,
                    f"cannot recover while runtime is {state.value}",
                )
            raw_session_dir = payload.get("session_dir")
            if (
                not isinstance(raw_session_dir, str)
                or not raw_session_dir.strip()
                or "/" in raw_session_dir
                or "\\" in raw_session_dir
                or raw_session_dir in (".", "..")
            ):
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND,
                    "session_dir must be a bare directory name",
                )
            recovered = self.recover_postprocessing(raw_session_dir)
            if not recovered:
                raise RuntimeCommandError(
                    RuntimeErrorCode.UNAVAILABLE,
                    f"no protected session found to recover: {raw_session_dir}",
                )
            self.start_pending_postprocessing()
            warning = getattr(self.capture, "recovery_warning", None)
            self._emit_event_line(
                f"Recovering session {raw_session_dir}" if not warning else str(warning)
            )
            return {"result": "recovered", "warning": warning}
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_COMMAND, f"unsupported command {name.value}"
        )

    def _require_state(self, allowed: set[RuntimeState], action: str) -> None:
        with self._lock:
            state = self._state
        if state not in allowed:
            code = (
                RuntimeErrorCode.BUSY
                if state is RuntimeState.PROCESSING
                else RuntimeErrorCode.INVALID_STATE
            )
            raise RuntimeCommandError(
                code,
                f"cannot {action} while runtime is {state.value}",
            )

    def start_pending_postprocessing(self) -> bool:
        """Start the prepared worker after the durable Stop response is queued."""
        with self._lock:
            if not self._postprocessing_ready:
                return False
            self._postprocessing_ready = False
        begin = getattr(self.capture, "begin_postprocessing", None)
        if not callable(begin):
            return False

        def complete(
            success: bool,
            error: str | None,
            summary_skipped: bool = False,
            processing_skipped: bool = False,
            discarded: bool = False,
        ) -> None:
            with self._lock:
                if success:
                    self._transition(
                        RuntimeState.DISCARDED if discarded else RuntimeState.STOPPED
                    )
            self._emit(
                EventName.PIPELINE_FINISHED,
                success=success,
                error=error,
                summary_skipped=summary_skipped,
                processing_skipped=processing_skipped,
                discarded=discarded,
            )
            if success:
                self._emit(
                    EventName.LIFECYCLE,
                    action="discarded" if discarded else "stopped",
                )

        return bool(begin(complete))

    def recover_postprocessing(self, session_name: str | None = None) -> bool:
        """Restore one production-owned protected pipeline after relaunch.

        When `session_name` is given, recover exactly that directory instead
        of requiring auto-discovery to find exactly one candidate.
        """
        recover = getattr(self.capture, "recover_postprocessing", None)
        if not callable(recover):
            return False
        outcome = recover(session_name) if session_name is not None else recover()
        if not outcome:
            return False
        session = getattr(self.capture, "session", None)
        session_dir = getattr(session, "session_dir", None)
        bind = getattr(self.decision_adapter, "bind_session", None)
        if session_dir is not None and callable(bind):
            bind(session_dir)
        with self._lock:
            self._state = RuntimeState.PROCESSING
            self._postprocessing_ready = outcome == "resumable"
        warning = getattr(self.capture, "recovery_warning", None)
        if warning:
            self.emit_status(str(warning), warning=True, recovery=True)
        return True

    def replay_pending_decisions(self, skip_ids: set[str] | None = None) -> int:
        """Emit unresolved durable requests once for this connection."""
        reconnect = getattr(self.decision_adapter, "reconnect", None)
        replay = getattr(self.decision_adapter, "replay", None)
        if callable(reconnect):
            reconnect()
        if not callable(replay):
            return 0
        requests = [
            request
            for request in replay()
            if request.request_id not in (skip_ids or set())
        ]
        for request in requests:
            self._emit(EventName.DECISION_REQUEST, **request.to_payload())
        return len(requests)

    def emit_meter(
        self,
        mic: float,
        system: float | None = None,
        *,
        elapsed: float | None = None,
        word_count: int | None = None,
    ) -> RuntimeEvent:
        """Publish bounded held peak/RMS levels from the active capture."""
        values: dict[str, object] = {"mic": max(0.0, min(1.0, float(mic)))}
        if system is not None:
            values["system"] = max(0.0, min(1.0, float(system)))
        if elapsed is not None:
            values["elapsed"] = max(0.0, float(elapsed))
        if word_count is not None:
            values["word_count"] = max(0, int(word_count))
        return self._emit(EventName.METER, **values)

    def emit_transcript(
        self,
        text: str,
        *,
        source: str = "mic",
        elapsed: float | None = None,
        final: bool = False,
    ) -> RuntimeEvent:
        value = _bounded_text(text)
        if not value:
            raise ValueError("transcript text is empty")
        payload: dict[str, object] = {
            "text": value,
            "source": _bounded_text(source, field_name="source") or "mic",
            "final": bool(final),
        }
        if elapsed is not None:
            payload["elapsed"] = max(0.0, float(elapsed))
        return self._emit(EventName.TRANSCRIPT, **payload)

    def _emit_event_line(self, text: str) -> None:
        """Echo one operator-visible notice into the native event lane.

        The event lane is the native surface's centre column.  It carries what
        the TUI splits between its full-width banner row (segment rotation,
        pause/resume, mute, gain) and its overlay panel (annotation saves,
        speaker recall, flush) -- the native surface has one column for both.
        Segment rotation already arrives this way from the capture owner; this
        routes the command acknowledgements through the same path so a saved
        note leaves a durable mark instead of only a transient toast.

        Never raises: a notice that cannot be rendered must not fail the
        command it is describing.
        """
        value = str(text).strip()
        if not value:
            return
        elapsed: float | None
        try:
            raw_elapsed = getattr(self.capture, "elapsed", None)
            elapsed = None if raw_elapsed is None else float(raw_elapsed)
        except Exception:
            elapsed = None
        with contextlib.suppress(Exception):
            self.emit_transcript(value, source="event", elapsed=elapsed)

    @staticmethod
    def _annotation_event_lines(kind: str, text: str) -> list[str]:
        """Render the event-lane text for one saved annotation.

        Mirrors the TUI's overlay wording minus its timestamp, which the native
        surface carries in its own time column.  The speakers confirmation comes
        from :mod:`scarecrow.diarizer` rather than a second parser, so the line
        the operator reads is produced by the code that will diarize the audio.
        """
        tag = ANNOTATION_TAGS.get(kind, kind.upper())
        body = text.strip()
        if not body:
            return [f"\u2691 [{tag}] moment flagged"]
        lines = [f"[{tag}] {body}"]
        if kind == "speaker":
            try:
                from scarecrow.diarizer import (
                    format_speakers_confirmation,
                    parse_speakers_note,
                )

                lines.append(format_speakers_confirmation(parse_speakers_note(body)))
            except Exception:
                # The names are already saved; only the confirmation is lost.
                log.debug("speakers confirmation unavailable", exc_info=True)
        return lines

    def emit_status(
        self,
        message: str,
        *,
        warning: bool = False,
        error: bool = False,
        **payload: object,
    ) -> RuntimeEvent:
        value = _bounded_text(message, field_name="message")
        if error:
            return self._emit(EventName.ERROR, message=value, **payload)
        if warning:
            return self._emit(EventName.WARNING, message=value, **payload)
        return self._emit(EventName.STATUS, message=value, **payload)

    def request_decision(
        self,
        kind: DecisionKind | str,
        prompt: str,
        *,
        request_id: str | None = None,
        options: tuple[str, ...] | list[str] = (),
        context: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> DecisionResult | None:
        try:
            decision_kind = (
                kind if isinstance(kind, DecisionKind) else DecisionKind(str(kind))
            )
        except ValueError as exc:
            raise ValueError(f"unsupported decision kind: {kind!r}") from exc
        request = DecisionRequest(
            request_id=_request_id(request_id),
            kind=decision_kind,
            prompt=_bounded_text(prompt, field_name="prompt"),
            options=tuple(
                _bounded_text(option, field_name="option") for option in options
            ),
            context=dict(context or {}),
        )
        prepare = getattr(self.capture, "prepare_decision", None)
        if callable(prepare):
            prepare(request)
        already_pending = bool(
            isinstance(self.decision_adapter, QueueDecisionAdapter)
            and self.decision_adapter.has_request(request.request_id)
        )
        immediate = self.decision_adapter.request(request)
        if immediate is not None:
            self._emit(
                EventName.DECISION_RESULT,
                request_id=immediate.request_id,
                kind=immediate.kind.value,
                value=immediate.value,
                accepted=immediate.accepted,
            )
            return immediate
        if not already_pending:
            self._emit(EventName.DECISION_REQUEST, **request.to_payload())
        wait = (
            min(MAX_DECISION_WAIT_SECONDS, max(0.0, timeout))
            if timeout is not None
            else MAX_DECISION_WAIT_SECONDS
        )
        if isinstance(self.decision_adapter, QueueDecisionAdapter):
            deadline = time.monotonic() + wait
            result = None
            while result is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                result = self.decision_adapter.wait(
                    request.request_id, min(5.0, remaining)
                )
                if result is None and remaining > 5.0:
                    self.emit_status(
                        "Waiting for native decision",
                        request_id=request.request_id,
                        kind=request.kind.value,
                    )
            if result is not None:
                self._emit(
                    EventName.DECISION_RESULT,
                    request_id=result.request_id,
                    kind=result.kind.value,
                    value=result.value,
                    accepted=result.accepted,
                )
            return result
        return None

    def request_speaker_decision(
        self,
        prompt: str,
        *,
        options: tuple[str, ...] | list[str] = (),
        context: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> DecisionResult | None:
        """Request the shared speaker decision service."""
        return self.request_decision(
            DecisionKind.SPEAKER,
            prompt,
            options=options,
            context=context,
            timeout=timeout,
        )

    def request_summary_decision(
        self,
        prompt: str,
        *,
        options: tuple[str, ...] | list[str] = (),
        context: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> DecisionResult | None:
        """Request the shared summary decision service."""
        return self.request_decision(
            DecisionKind.SUMMARY,
            prompt,
            options=options,
            context=context,
            timeout=timeout,
        )

    def request_task_decision(
        self,
        prompt: str,
        *,
        options: tuple[str, ...] | list[str] = (),
        context: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> DecisionResult | None:
        """Request the shared task decision service."""
        return self.request_decision(
            DecisionKind.TASK,
            prompt,
            options=options,
            context=context,
            timeout=timeout,
        )

    def _resolve_decision_message(
        self, payload: Mapping[str, object]
    ) -> dict[str, object]:
        request_id = _request_id(payload.get("request_id", payload.get("id")))
        raw_kind = payload.get("kind")
        try:
            kind = (
                raw_kind
                if isinstance(raw_kind, DecisionKind)
                else DecisionKind(str(raw_kind))
            )
        except ValueError as exc:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "decision kind is invalid"
            ) from exc
        accepted = bool(payload.get("accepted", True))
        result = DecisionResult(
            request_id,
            kind,
            payload.get("value"),
            accepted=accepted,
            note=payload.get("note") if isinstance(payload.get("note"), str) else None,
        )
        resolver = getattr(self.decision_adapter, "resolve", None)
        if not callable(resolver) or not resolver(result):
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "unknown decision request"
            )
        with self._lock:
            if (
                self._state is RuntimeState.PROCESSING
                and bool(getattr(self.capture, "post_processing_pending", False))
                and bool(getattr(self.capture, "postprocessing_resumable", True))
            ):
                self._postprocessing_ready = True
        self._emit(
            EventName.DECISION_RESULT,
            request_id=request_id,
            kind=kind.value,
            value=result.value,
            accepted=accepted,
        )
        return {"request_id": request_id, "accepted": accepted}

    def observe_external_capture(
        self,
        *,
        state: RuntimeState,
        writer: object | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> None:
        """Register a capture already started by the legacy TUI.

        This is the migration seam: the TUI keeps its proven recorder/AEC
        construction while the coordinator remains the single lifecycle/event
        owner.  The native bridge uses ``dispatch(start)`` directly.
        """
        if state not in {RuntimeState.RECORDING, RuntimeState.PAUSED}:
            raise ValueError("external capture state must be recording or paused")
        with self._lock:
            self.writer_lease.acquire(self.owner_id)
            self._active_payload = dict(payload or {})
            self._state = state
        self._emit(
            EventName.STATE,
            state=state.value,
            external=True,
            writer=type(writer).__name__ if writer is not None else None,
        )

    def release_external_capture(
        self, *, state: RuntimeState = RuntimeState.IDLE
    ) -> None:
        with self._lock:
            self.writer_lease.release(self.owner_id)
            self._state = state
        self._emit(EventName.STATE, state=state.value, external=True)

    def shutdown(self) -> None:
        with self._lock:
            if not self._accepting:
                return
            self._accepting = False
            active = self._state in {
                RuntimeState.RECORDING,
                RuntimeState.PAUSED,
                RuntimeState.PROCESSING,
            }
        if active:
            try:
                self._call_capture("stop")
            except Exception:
                log.exception("capture teardown failed during runtime shutdown")
            finally:
                self.writer_lease.release(self.owner_id)
        with self._lock:
            self._state = RuntimeState.STOPPED
        self._emit(EventName.LIFECYCLE, action="shutdown")
        self._closed.set()

    def wait_closed(self, timeout: float | None = None) -> bool:
        return self._closed.wait(timeout)


class RuntimeCommandError(RuntimeError):
    """Expected, typed command failure."""

    def __init__(self, code: RuntimeErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


# Names used by the bridge and by older integration callers.  Keeping aliases
# makes the extraction additive while the TUI and Swift client migrate.
NativeRuntime = RuntimeCoordinator
HeadlessRuntime = RuntimeCoordinator
RuntimeOwner = RuntimeCoordinator
