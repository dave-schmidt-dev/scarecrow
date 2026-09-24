"""Resource-execution contract for the shared capture lifecycle owner."""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from scarecrow.aec_recovery import (
    AECObservation,
    AECRecoveryDecision,
    AECRecoveryOutcome,
    AECRecoveryPolicy,
)
from scarecrow.annotations import active_annotations, project_annotations
from scarecrow.capture_aec import AECReplacementTransaction, prepare_aec_replacement
from scarecrow.capture_devices import DeviceRebuildTransaction
from scarecrow.capture_factories import CaptureFactories
from scarecrow.capture_lifecycle import OperationKind, OperationToken
from scarecrow.capture_resources import ResourceGraph, ResourceSnapshot, ResourceState
from scarecrow.decision_runtime import DurableDecisionAdapter
from scarecrow.runtime_protocol import (
    PROCESSING_CONTROL_FILENAME,
    DecisionRequest,
    RuntimeErrorCode,
)
from scarecrow.session import (
    PHASE_AWAITING_DECISION,
    Session,
    durable_wav_capture_layout,
    read_active_marker,
)

if TYPE_CHECKING:
    from scarecrow.native_runtime import RuntimeCoordinator

log = logging.getLogger(__name__)

_SLOW_PAUSE_RESOURCE = 0.5
_SLOW_ACTIVE_LEASE = 0.5
_ACTIVE_LEASE_LOG_INTERVAL = 5.0


class RebuildGenerationGuard:
    """Compatibility epoch for the executor's legacy direct adapter calls."""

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
    """Replacement resources built off-lock and awaiting validation."""

    mic_recorder: object
    aec_capture: object | None
    actual_device_id: int


ANNOTATION_TAGS: dict[str, str] = {
    "name": "NAME",
    "note": "NOTE",
    "context": "CONTEXT",
    "task": "TASK",
    "speaker": "SPEAKERS",
}
_COMMAND_FOR_TAG: dict[str, str] = {tag: kind for kind, tag in ANNOTATION_TAGS.items()}


def _annotation_snapshot_item(note: Mapping[str, object]) -> dict[str, object]:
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
    return {"hint": None, "prior_session": None}


@runtime_checkable
class CaptureOwner(Protocol):
    """Minimal lifecycle surface consumed by the runtime coordinator."""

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


class RuntimeCommandError(RuntimeError):
    """Expected, typed command failure raised by the concrete executor."""

    def __init__(self, code: RuntimeErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class CaptureResourceView:
    """Immutable live view of the handles owned by a capture executor."""

    generation: int = 0
    session: object | None = None
    session_id: str = ""
    segment: int = 0
    state: object = "empty"
    mic: object | None = None
    system: object | None = None
    aec: object | None = None
    aggregate: object | None = None
    topology: object | None = None
    mic_tap: object | None = None

    @property
    def is_live(self) -> bool:
        """Whether the view describes a live capture graph."""
        return getattr(self.state, "value", self.state) == "live"

    def as_dict(self) -> dict[str, object]:
        """Return a transport-safe diagnostic projection."""
        return {
            "generation": self.generation,
            "session_id": self.session_id,
            "segment": self.segment,
            "state": getattr(self.state, "value", self.state),
            "has_mic": self.mic is not None,
            "has_system": self.system is not None,
            "has_aec": self.aec is not None,
            "has_aggregate": self.aggregate is not None,
            "topology": self.topology,
        }


_UNSET = object()


class CaptureExecutor:
    """Own one committed resource graph behind an owner-issued operation token.

    Concrete adapters retain their existing construction and teardown methods;
    this base provides only resource projection and operation-local storage.
    It deliberately has no admission, generation, or lease authority.
    """

    def __init__(
        self,
        *,
        start: Callable[..., object] | None = None,
        pause: Callable[..., object] | None = None,
        resume: Callable[..., object] | None = None,
        stop: Callable[..., object] | None = None,
        discard: Callable[..., object] | None = None,
        append_annotation: Callable[..., object] | None = None,
        force_flush: Callable[..., object] | None = None,
        set_muted: Callable[..., object] | None = None,
        set_gain: Callable[..., object] | None = None,
        input_devices: Callable[..., object] | None = None,
        switch_input: Callable[..., object] | None = None,
        operation_dispatcher: Callable[[Callable[[], object]], object] | None = None,
        aggregate: object | None = None,
        mic_tap: object | None = None,
    ) -> None:
        self._resource_view = CaptureResourceView(
            aggregate=aggregate,
            mic_tap=mic_tap,
        )
        self._resource_graph = ResourceGraph()
        self._operation_tokens: dict[str, object] = {}
        self._operation_context = threading.local()
        self._terminal_condition = threading.Condition(threading.RLock())
        self._terminal_action: str | None = None
        self._terminal_result: object | None = None
        self._terminal_error: BaseException | None = None
        self._terminal_done = False
        if not isinstance(getattr(type(self), "skip_summary", None), property):
            self.skip_summary = False
        if not isinstance(getattr(type(self), "word_count", None), property):
            self.word_count = 0
        # A presentation surface may provide already-owned capture effects
        # through this same executor.  These are direct operation callbacks,
        # not a second owner or lifecycle router.
        self._operation_callbacks = {
            "start": start,
            "pause": pause,
            "resume": resume,
            "stop": stop,
            "discard": discard or stop,
            "append_annotation": append_annotation,
            "force_flush": force_flush,
            "set_muted": set_muted,
            "set_gain": set_gain,
            "input_devices": input_devices,
            "switch_input": switch_input,
        }
        self._operation_dispatcher = operation_dispatcher

    def reset_terminal_latch_for_new_session(self) -> bool:
        """Forget a completed terminal action before a newly admitted start.

        The coordinator invokes this only from an admitted START operation.
        A direct terminal teardown can still be in progress outside that
        lifecycle, so retain its latch until it has published an outcome.
        """
        with self._terminal_condition:
            if self._terminal_action is not None and not self._terminal_done:
                return False
            self._terminal_action = None
            self._terminal_result = None
            self._terminal_error = None
            self._terminal_done = False
            return True

    def _invoke_operation_callback(self, name: str, *args, **kwargs) -> object:
        """Invoke a surface callback on its owner thread when admitted.

        Native executors have no dispatcher and run directly.  The TUI passes
        Textual's synchronous cross-thread bridge; direct test calls remain
        synchronous because no lifecycle token is bound.
        """
        callback = self._operation_callbacks[name]
        if callback is None:
            raise RuntimeError(f"{name.replace('_', ' ')} is unavailable")

        def invoke() -> object:
            return callback(*args, **kwargs)

        if self.current_operation_token is not None and self._operation_dispatcher:
            return self._operation_dispatcher(invoke)
        return invoke()

    @property
    def resource_view(self) -> CaptureResourceView:
        """Return the immutable live handle projection."""
        return self._resource_view

    def _run_terminal(self, action: str, operation) -> object:
        """Run one terminal operation and make later callers join it.

        Capture shutdown is deliberately a single-owner operation.  The
        lifecycle coordinator normally supplies that serialization, but the
        executor also needs this guard for direct/native teardown callers and
        for a repeated stop racing a bridge close.  A completed operation is
        replayed; a failed operation is replayed as the same failure.
        """
        with self._terminal_condition:
            if self._terminal_action is not None:
                while not self._terminal_done:
                    if not self._terminal_condition.wait(timeout=30.0):
                        raise TimeoutError(
                            "terminal capture operation did not complete "
                            "before deadline"
                        )
                if self._terminal_error is not None:
                    raise self._terminal_error
                return self._terminal_result
            self._terminal_action = action
        try:
            result = operation()
        except BaseException as exc:
            with self._terminal_condition:
                self._terminal_error = exc
                self._terminal_done = True
                self._terminal_condition.notify_all()
            raise
        with self._terminal_condition:
            self._terminal_result = result
            self._terminal_done = True
            self._terminal_condition.notify_all()
        return result

    @property
    def resource_snapshot(self) -> ResourceSnapshot:
        """Return the immutable committed graph projection."""
        return self._resource_graph.snapshot

    def snapshot(self) -> ResourceSnapshot:
        """Method form used by lifecycle and diagnostic adapters."""
        return self.resource_snapshot

    def prepare_resources(self, operation_id: str, resources: object) -> None:
        """Hold operation-local resources without publishing them."""
        self._resource_graph.prepare(operation_id, resources)

    def prepared_resources(self, operation_id: str) -> object | None:
        """Return operation-local resources for one operation."""
        return self._resource_graph.prepared(operation_id)

    def commit_resources(
        self,
        *,
        generation: int,
        session_id: str = "",
        segment: int = 0,
        state="live",
        session: object = _UNSET,
        mic: object | None = None,
        system: object | None = None,
        aec: object | None = None,
        aggregate: object | None = None,
        topology: object | None = None,
        mic_tap: object = _UNSET,
        quarantined: tuple[str, ...] = (),
        **_: object,
    ) -> ResourceSnapshot:
        """Publish a committed immutable resource projection."""
        from scarecrow.capture_resources import ResourceState

        resolved_state = (
            state if isinstance(state, ResourceState) else ResourceState(str(state))
        )
        snapshot = ResourceSnapshot(
            generation=generation,
            session_id=session_id,
            segment=segment,
            state=resolved_state,
            mic=mic,
            system=system,
            aec=aec,
            aggregate=aggregate,
            topology=topology,
            quarantined=quarantined,
        )
        resolved_session = self._resource_view.session if session is _UNSET else session
        self._resource_view = CaptureResourceView(
            generation=generation,
            session=resolved_session,
            session_id=session_id,
            segment=segment,
            state=resolved_state,
            mic=mic,
            system=system,
            aec=aec,
            aggregate=aggregate,
            topology=topology,
            mic_tap=(self._resource_view.mic_tap if mic_tap is _UNSET else mic_tap),
        )
        return self._resource_graph.commit(snapshot)

    def update_resources(
        self,
        *,
        generation: int | None = None,
        session: object = _UNSET,
        session_id: str | None = None,
        segment: int | None = None,
        state: object = _UNSET,
        mic: object = _UNSET,
        system: object = _UNSET,
        aec: object = _UNSET,
        aggregate: object = _UNSET,
        topology: object = _UNSET,
        mic_tap: object = _UNSET,
    ) -> CaptureResourceView:
        """Atomically replace selected live handles through the executor."""
        current = self._resource_view
        resolved_session = current.session if session is _UNSET else session
        resolved_id = session_id
        if resolved_id is None:
            resolved_id = current.session_id
            if resolved_session is not None and not resolved_id:
                resolved_id = str(getattr(resolved_session, "session_dir", ""))
        resolved_state = current.state if state is _UNSET else state
        self.commit_resources(
            generation=(current.generation if generation is None else generation),
            session_id=resolved_id,
            segment=current.segment if segment is None else segment,
            state=resolved_state,
            session=resolved_session,
            mic=current.mic if mic is _UNSET else mic,
            system=current.system if system is _UNSET else system,
            aec=current.aec if aec is _UNSET else aec,
            aggregate=current.aggregate if aggregate is _UNSET else aggregate,
            topology=current.topology if topology is _UNSET else topology,
            mic_tap=current.mic_tap if mic_tap is _UNSET else mic_tap,
        )
        return self._resource_view

    def quarantine_resource(
        self,
        name: str,
        *,
        operation_id: str = "",
        generation: int = 0,
        resource: object | None = None,
        reason: str = "",
    ) -> None:
        """Retain an unresolved resource outside the reusable live graph."""
        self._resource_graph.quarantine(
            name,
            operation_id=operation_id,
            generation=generation,
            resource=resource,
            reason=reason,
        )

    def bind_operation(self, token: object) -> str:
        """Record an owner-issued token without minting or changing it."""
        operation_id = str(getattr(token, "operation_id", ""))
        if not operation_id:
            raise ValueError("capture operation token must have an operation_id")
        self._operation_tokens[operation_id] = token
        self._operation_context.token = token
        return operation_id

    @property
    def current_operation_token(self) -> object | None:
        """Return the lifecycle token bound to the current worker thread."""
        return getattr(self._operation_context, "token", None)

    def operation_token(self, operation_id: str) -> object | None:
        """Return a previously bound token for diagnostics."""
        return self._operation_tokens.get(operation_id)

    def release_operation(self, operation_id: str) -> None:
        """Drop only the executor's local token reference."""
        self._operation_tokens.pop(operation_id, None)
        token = getattr(self._operation_context, "token", None)
        if getattr(token, "operation_id", None) == operation_id:
            self._operation_context.token = None

    def start(self, payload: Mapping[str, object]) -> object:
        callback = self._operation_callbacks["start"]
        if callback is not None:
            return self._invoke_operation_callback("start", payload)
        raise NotImplementedError

    def pause(self) -> object:
        callback = self._operation_callbacks["pause"]
        if callback is not None:
            return self._invoke_operation_callback("pause")
        raise NotImplementedError

    def resume(self) -> object:
        callback = self._operation_callbacks["resume"]
        if callback is not None:
            return self._invoke_operation_callback("resume")
        raise NotImplementedError

    def stop(self) -> object:
        callback = self._operation_callbacks["stop"]
        if callback is not None:
            return self._run_terminal(
                "stop", lambda: self._invoke_operation_callback("stop")
            )
        raise NotImplementedError

    def discard(self) -> object:
        callback = self._operation_callbacks["discard"]
        if callback is not None:
            return self._run_terminal(
                "discard", lambda: self._invoke_operation_callback("discard")
            )
        raise NotImplementedError

    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object:
        callback = self._operation_callbacks["append_annotation"]
        if callback is None:
            raise RuntimeError("annotations are unavailable")
        return self._invoke_operation_callback(
            "append_annotation", kind, text, source=source, annotation_id=annotation_id
        )

    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object:
        raise RuntimeError("annotation updates are unavailable")

    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object:
        raise RuntimeError("annotation deletes are unavailable")

    def annotation_snapshot(self) -> object:
        return {"annotations": [], "session_id": "", "revision": 0}

    def recall_speaker_hint(self) -> object:
        return _null_speaker_recall()

    def force_flush(self) -> object:
        callback = self._operation_callbacks["force_flush"]
        if callback is None:
            raise RuntimeError("force flush is unavailable")
        return self._invoke_operation_callback("force_flush")

    def set_muted(self, source: str, muted: bool) -> object:
        callback = self._operation_callbacks["set_muted"]
        if callback is None:
            raise RuntimeError("mute control is unavailable")
        return self._invoke_operation_callback("set_muted", source, muted)

    def set_gain(self, source: str, preset: str) -> object:
        callback = self._operation_callbacks["set_gain"]
        if callback is None:
            raise RuntimeError("gain control is unavailable")
        return self._invoke_operation_callback("set_gain", source, preset)

    def input_devices(self) -> object:
        callback = self._operation_callbacks["input_devices"]
        if callback is None:
            raise RuntimeError("input device inventory is unavailable")
        return self._invoke_operation_callback("input_devices")

    def switch_input(self, device_id: int) -> object:
        callback = self._operation_callbacks["switch_input"]
        if callback is None:
            raise RuntimeError("input switching is unavailable")
        return self._invoke_operation_callback("switch_input", device_id)

    def durable_close(self) -> object:
        """Close capture through the concrete writer-owned stop path."""
        return self.stop()

    def shutdown(self) -> object:
        """Compatibility terminal alias used by coordinator shutdown."""
        return self.durable_close()


class HeadlessCaptureExecutor(CaptureExecutor):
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
        factories: CaptureFactories | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        CaptureExecutor.__init__(self)
        self._cfg = cfg
        self._transcriber = transcriber
        self._sys_audio = bool(sys_audio)
        self._mic_muted = bool(mic_muted)
        self._sys_muted = bool(sys_muted)
        self._mic_tap_handle = mic_tap_handle
        self._factories = factories or CaptureFactories.defaults()
        # Keep the individual keyword seams for compatibility with the
        # existing native tests and callers.  They are overlays on the typed
        # bundle, not a second construction path.
        self._session_factory = session_factory or self._factories.session_factory
        self._recorder_factory = recorder_factory or self._factories.recorder_factory
        self._sys_capture_factory = (
            sys_capture_factory or self._factories.system_capture_factory
        )
        self._aec_factory = aec_factory or self._factories.aec_factory
        self._batch_factory = batch_factory
        self._aggregate_factory = self._factories.aggregate_factory
        self._device_provider = device_provider or self._factories.device_provider
        self._input_switcher = input_switcher or self._prepare_input_switch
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
        self._pause_drain_thread: threading.Thread | None = None
        self._pause_drain_error: Exception | None = None
        self._capture_generation = 0
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._last_active_lease_log_at = float("-inf")
        self._last_active_lease_kind: str | None = None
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
        self._sync_resource_projection()

    def _sync_resource_projection(self, *, state: ResourceState | None = None) -> None:
        """Publish the headless owner's actual handles without changing epoch."""
        with self._lock:
            if state is None:
                if self._recording:
                    state = ResourceState.LIVE
                elif self._session is not None:
                    state = ResourceState.CLOSED
                else:
                    state = ResourceState.EMPTY
            session = self._session
            session_id = (
                str(getattr(session, "session_dir", "")) if session is not None else ""
            )
            self.commit_resources(
                generation=self._capture_generation,
                session=session,
                session_id=session_id,
                segment=self._segment,
                state=state,
                mic=self._audio_recorder,
                system=self._sys_capture,
                aec=self._aec_capture,
                aggregate=self._far_sink_holder,
                topology=self._mic_tap_handle,
                mic_tap=self._mic_tap_handle,
            )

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
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeError("capture is not active")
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
        devices = [
            {"id": index, "name": str(device.get("name", f"Device {index}"))}
            for index, device in enumerate(entries)
            if isinstance(device, Mapping)
            and int(device.get("max_input_channels", 0) or 0) > 0
        ]
        active_device_id = self._mic_device_id
        if active_device_id is None:
            opened_device_id = getattr(self._audio_recorder, "_opened_device_id", None)
            if isinstance(opened_device_id, int) and not isinstance(
                opened_device_id, bool
            ):
                active_device_id = opened_device_id
        return {"devices": devices, "active_device_id": active_device_id}

    def _input_device_entries(self) -> list[Mapping[str, object]]:
        """Return the inventory rows for internal validation and switching."""
        inventory = self.input_devices()
        if isinstance(inventory, Mapping):
            raw_devices = inventory.get("devices", [])
        else:
            raw_devices = inventory
        return [item for item in raw_devices if isinstance(item, Mapping)]

    def switch_input(self, device_id: int) -> object:
        """Switch the mic through the shared lifecycle admission seam."""
        token = self.current_operation_token
        if token is None and self._runtime is not None:
            handle = self._runtime.dispatch_capture_operation(
                OperationKind.DEVICE_SWITCH,
                lambda admitted: self._switch_input_admitted(device_id, admitted),
                operation_id=f"device-switch-{time.monotonic_ns()}",
                metadata={"device_id": device_id},
            )
            outcome = handle.wait(timeout=32.0)
            if not outcome.ok:
                raise RuntimeError(outcome.error or "input device switch failed")
            return outcome.result
        if token is None:
            raise RuntimeError("input device switch requires lifecycle admission")
        return self._switch_input_admitted(device_id, token)

    def _switch_input_admitted(self, device_id: int, token: OperationToken) -> object:
        """Prepare and commit a device switch under one lifecycle lease."""
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeError("capture is not active")
            devices = self._input_device_entries()
            if not any(item["id"] == device_id for item in devices):
                raise RuntimeError("input device is unavailable")
        transaction = DeviceRebuildTransaction(
            prepare=lambda: self._input_switcher(device_id),
            resources=lambda result: (
                (result.mic_recorder, result.aec_capture)
                if isinstance(result, _PreparedInputSwitch)
                else (),
            ),
            label="input device switch",
        )
        result = transaction.prepare()
        try:
            with self._lock:
                lease = self._runtime.lifecycle.active if self._runtime else None
                if lease is None or lease.token.operation_id != token.operation_id:
                    raise RuntimeError("stale input switch result")
                transaction.commit()
                if isinstance(result, _PreparedInputSwitch):
                    self._audio_recorder = result.mic_recorder
                    self._aec_capture = result.aec_capture
                    self._aec_liveness_started_at = self._monotonic()
                    self._reset_liveness("mic", "aec")
                    self._segment += 1
                    device_id = result.actual_device_id
                    self._mic_device_id = device_id
                    self._sync_resource_projection(state=ResourceState.LIVE)
                self._session.append_event(
                    {
                        "type": "input_device_changed",
                        "device_id": device_id,
                        **self._event_provenance("native"),
                    }
                )
            return {
                "device_id": device_id,
                "generation": token.generation,
                "result": result,
            }
        except BaseException:
            transaction.rollback()
            raise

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
        if session is None:
            raise RuntimeError("microphone capture is unavailable")
        device_name = next(
            (
                str(item["name"])
                for item in self._input_device_entries()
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
        if old_recorder is None:
            # A failed segment reopen leaves no raw archive recorder to hand
            # to the normal switch worker. Constructing the replacement here
            # keeps DEVICE_SWITCH as the recovery path for that live session.
            new_recorder = self._recorder_factory(
                output_path=session.audio_path_for_segment(next_segment),
                sample_rate=cfg.RECORDING_SAMPLE_RATE,
                device=device_id,
                cfg=cfg,
            )
        else:
            result = self._factories.input_switcher(
                new_mic_path=session.audio_path_for_segment(next_segment),
                device_id=device_id,
                device_name=device_name,
                cfg=cfg,
                mic_muted=mic_muted,
                pre_futures=pre_futures,
                old_recorder=old_recorder,
                start_recorder=False,
                require_old_stop=True,
                factories=self._factories,
            )
            new_recorder = result.mic_recorder
        fresh_aec = None
        try:
            fresh_aec = self._make_aec(None)
            fresh_aec.start()
            actual_device_id = devices.start_input_device(
                new_recorder,
                mic_muted=mic_muted,
                device_id=device_id,
                device_name=device_name,
            )
        except Exception:
            self._discard_prepared_switch(
                _PreparedInputSwitch(new_recorder, fresh_aec, device_id)
            )
            raise
        return _PreparedInputSwitch(new_recorder, fresh_aec, actual_device_id)

    def bind_runtime(self, runtime: object) -> None:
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
            active = self._runtime.lifecycle.active if self._runtime else None
            if (
                not self._recording
                or self._paused
                or (active is not None and active.token.kind is OperationKind.ROTATION)
            ):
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
        with self._lock:
            paused = self._paused
            mic_resource = self._audio_recorder
            system_resource = self._sys_capture
            elapsed = self._elapsed
        if paused:
            mic = 0.0
            system = 0.0 if system_resource is not None else None
        else:
            mic = getattr(mic_resource, "peak_level", 0.0) or 0.0
            system = getattr(system_resource, "peak_level", None)
        with contextlib.suppress(TypeError, ValueError):
            runtime.emit_meter(
                float(mic),
                system,
                elapsed=elapsed,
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
        from scarecrow.batching import BatchCoordinatorBindings

        # Bind the transcript callback to THIS session (contract §3.4). The
        # coordinator's generation fence already refuses a superseded
        # submission, but the owner outlives every session it opens, so
        # reading ``self._session`` when the result lands would attach a late
        # transcript to whichever session happened to be current. Capturing it
        # at build time makes that impossible rather than unlikely.
        session = self._session
        batch = self._factories.batch_factory(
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
                on_batch_result=lambda text, elapsed: batch.on_result(
                    text, elapsed, source="mic"
                ),
                on_sys_batch_result=lambda text, elapsed: batch.on_result(
                    text, elapsed, source="sys"
                ),
                on_loss=lambda source, bucket, samples: batch.record_loss(
                    bucket, samples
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
        return self._session_factory(
            base_dir=Path(base_dir) if base_dir is not None else None,
            cfg=cfg,
            name=name,
        )

    def _make_recorder(self, session):
        cfg = self._default_cfg()
        return self._recorder_factory(
            output_path=session.audio_path,
            sample_rate=cfg.RECORDING_SAMPLE_RATE,
            cfg=cfg,
        )

    def _prepare_tap(self):
        if self._mic_tap_handle is not None:
            return self._mic_tap_handle
        with contextlib.suppress(Exception):
            return self._aggregate_factory()
        return None

    def _make_system_capture(self, session, handle):
        if not self._sys_audio or handle is None:
            return None
        sample_rate = getattr(handle, "sample_rate", None)
        if sample_rate is None:
            return None
        capture = self._sys_capture_factory(
            output_path=session.audio_sys_path, sample_rate=int(sample_rate)
        )
        capture._gain = self._default_cfg().SYS_GAIN
        return capture

    def _make_aec(self, handle):
        return self._aec_factory(
            cfg=self._default_cfg(),
            mic_tap_handle=handle,
            far_sink_holder=self._far_sink_holder,
        )

    def start(self, payload: Mapping[str, object]) -> object:
        """Open one raw archive plus optional aggregate/AEC sources."""
        with self._lock:
            if self._recording:
                raise RuntimeError("capture is already active")
            self._mic_device_id = None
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
                self._sync_resource_projection(state=ResourceState.EMPTY)
                raise
            self._recording = True
            self._paused = False
            self._capture_generation += 1
            self._started_at = self._monotonic()
            self._session_started_at = time.time()
            self._aec_liveness_started_at = self._started_at
            self._elapsed = 0
            self._segment = 1
            opened_device_id = getattr(self._audio_recorder, "_opened_device_id", None)
            self._mic_device_id = (
                opened_device_id
                if isinstance(opened_device_id, int)
                and not isinstance(opened_device_id, bool)
                else None
            )
            self._sync_resource_projection(state=ResourceState.LIVE)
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
        with self._lock:
            active = self._runtime.lifecycle.active if self._runtime else None
            if not self._recording:
                return
            # VAD/recovery work is fenced while a lifecycle operation owns the
            # capture lease (AEC recovery, rotation, device switch). The meter
            # must still fire at the poll cadence so the UI does not freeze.
            # Paused sessions also skip VAD but still emit explicit zero meters.
            vad_fenced = self._paused or active is not None
            if active is not None:
                age = max(0.0, self._monotonic() - active.token.admitted_at)
                kind = str(active.token.kind)
                now = self._monotonic()
                if age >= _SLOW_ACTIVE_LEASE and (
                    kind != self._last_active_lease_kind
                    or now - self._last_active_lease_log_at
                    >= _ACTIVE_LEASE_LOG_INTERVAL
                ):
                    log.warning(
                        "VAD polling held by active lifecycle: kind=%s age=%.3fs",
                        kind,
                        age,
                    )
                    self._last_active_lease_log_at = now
                    self._last_active_lease_kind = kind
            if not vad_fenced:
                now_elapsed = self.elapsed if elapsed is None else max(0, int(elapsed))
                self._elapsed = now_elapsed
                batch = self._batch
                mic = self._stt_source()
                system = self._sys_capture
        if not vad_fenced:
            if batch is not None:
                note_elapsed = getattr(batch, "note_live_elapsed", None)
                if not callable(note_elapsed):
                    implementation = getattr(batch, "_impl", None)
                    note_elapsed = getattr(implementation, "_note_live_elapsed", None)
                if callable(note_elapsed):
                    note_elapsed(now_elapsed)
                with contextlib.suppress(Exception):
                    batch.poll_drain(mic, system, now_elapsed)
            # Mirror TUI _check_segment_boundary: rotate at timed segment boundary.
            _should_rotate = False
            with self._lock:
                if self._recording and not self._paused and self._session is not None:
                    cfg = self._default_cfg()
                    seg_duration = cfg.SEGMENT_DURATION_SECONDS
                    if now_elapsed // seg_duration + 1 > self._segment:
                        _should_rotate = True
            if _should_rotate:
                self._rotate_segment(now_elapsed)
            self._monitor_capture_liveness()
        # Publish before recovery: replacement/restart may wait on lifecycle
        # work or device resources, but the poll cadence must remain visible.
        self._runtime_meter()
        if not vad_fenced:
            self.recover_aec_if_dead()

    def _poll_loop(self) -> None:
        interval = getattr(self._default_cfg(), "VAD_POLL_INTERVAL_MS", 250) / 1000
        while not self._stop_event.wait(max(0.05, float(interval))):
            self.poll()

    _ROTATION_POLL_LIMIT: int = 100  # 10 s at 0.1 s intervals

    def _rotate_segment(self, elapsed: int) -> None:
        """Admit one rotation and wait on the poll thread for its outcome."""
        if self._runtime is None:
            self._rotate_segment_transaction(elapsed)
            return
        handle = self._runtime.dispatch_capture_operation(
            OperationKind.ROTATION,
            lambda token: self._rotate_segment_transaction(elapsed, token=token),
            operation_id=f"rotation-{time.monotonic_ns()}",
            metadata={"elapsed": elapsed},
        )
        with contextlib.suppress(Exception):
            handle.wait(self._ROTATION_POLL_LIMIT / 10 + 2.0)

    def _rotate_segment_transaction(
        self,
        elapsed: int,
        *,
        token: OperationToken | None = None,
    ) -> None:
        """Rotate audio files at a timed segment boundary on the poll thread.

        Mirrors ``ScarecrowApp._rotate_segment`` / ``_finalize_rotation`` but
        runs synchronously on the poll thread (no Textual timer needed).
        Never rebuilds _aec_capture (TUI parity, app.py:1256-1366).
        """
        from scarecrow import capture as _capture
        from scarecrow.capture_rotation import RotationStaleError, RotationTransaction

        # 1. Snapshot the committed graph under the executor state lock.
        with self._lock:
            if not self._recording or self._paused:
                return
            session = self._session
            if session is None:
                return
            generation = (
                token.generation if token is not None else self._capture_generation
            )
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
                        # Keep the surface live rather than silent for up to
                        # 10 s while the bounded flush waits (INV-1).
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
                # Preserve the legacy keyword seams while routing every
                # native rotation through the shared segment builder.
                factories = replace(
                    self._factories,
                    recorder_factory=self._recorder_factory,
                    system_capture_factory=self._sys_capture_factory,
                )
                result = _capture.build_recorders_for_segment(
                    session,
                    cfg,
                    next_seg,
                    mic_device_id=mic_device_id,
                    sys_audio_enabled=(old_sys is not None),
                    aggregate_sample_rate=aggregate_sample_rate,
                    factories=factories,
                )
                return result.mic_recorder, result.sys_capture

            def rotation_worker(
                old_mic_recorder,
                old_sys_capture,
                next_seg,
                next_mic_device_id,
            ):
                return _capture.finalize_rotation_worker(
                    old_mic_recorder,
                    old_sys_capture,
                    build_recorders,
                    next_seg,
                    next_mic_device_id,
                )

            rotation = RotationTransaction(
                old_mic_recorder=old_mic,
                old_sys_capture=old_sys,
                worker=rotation_worker,
                next_segment=next_segment,
                mic_device_id=mic_device_id,
            )
            built = rotation.prepare()
            new_mic_recorder = built.mic_recorder
            new_sys_capture = built.sys_capture
            unavailable_sources = []
            if new_mic_recorder is None:
                unavailable_sources.append("microphone")
            if old_sys is not None and new_sys_capture is None:
                unavailable_sources.append("system audio")
            if unavailable_sources:
                self._runtime_status(
                    "Segment rotation reopened without "
                    f"{', '.join(unavailable_sources)}; input switching can "
                    "recover the microphone",
                    warning=True,
                )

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
                    current_operation = (
                        self._runtime.lifecycle.active if self._runtime else None
                    )
                    operation_current = token is None or (
                        current_operation is not None
                        and current_operation.token.operation_id == token.operation_id
                        and not current_operation.expired
                    )
                    if not operation_current or not self._recording:
                        log.info(
                            "Segment rotation result stale (generation %d, "
                            "recording=%s) — discarding install",
                            generation,
                            self._recording,
                        )
                        raise RotationStaleError("segment rotation lease is stale")

                    # Write segment boundary event BEFORE committing the bump.
                    session.write_segment_boundary(self._segment, elapsed)

                    # Commit: bump segment, swap recorders.
                    self._segment = next_segment
                    self._audio_recorder = new_mic_recorder
                    self._sys_capture = new_sys_capture
                    rotation.commit()
                    self._sync_resource_projection(state=ResourceState.LIVE)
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
                    rotation.rollback()

        except Exception:
            # The old recorders stay installed (the shared worker may already
            # have stopped the old mic, exactly as in the TUI); surface one
            # warning and let the next boundary retry.
            log.exception("Segment rotation failed; keeping current recorders")
            self._runtime_status("Segment rotation failed", warning=True)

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
        token = self.current_operation_token
        with self._lock:
            if not self._recording or self._paused or self._mic_muted:
                return False
            aec = self._aec_capture
            obs = AECObservation(
                now=self._monotonic(),
                aec_present=aec is not None,
                aec_alive=bool(getattr(aec, "is_alive", False)),
                aec_has_callback=bool(getattr(aec, "has_received_callback", False)),
                # EchoCancelledCapture has no start clock of its own, and
                # this stamp is the only one resume() and tier 1 re-arm.
                aec_started_at=self._aec_liveness_started_at,
                raw_healthy=self._raw_mic_healthy is True,
                raw_unsettled=self._raw_mic_healthy is False,
            )
        outcome = self._aec_policy.evaluate(obs)
        self._log_aec_outcome(outcome, obs)
        if outcome.warning is not None:
            self._runtime_status(outcome.warning, warning=True)
        if outcome.decision is AECRecoveryDecision.NONE:
            return False
        if token is not None:
            return self._recover_aec_admitted(token, aec, obs, outcome.decision)
        if self._runtime is None:
            raise RuntimeError("AEC recovery requires lifecycle admission")
        handle = self._runtime.dispatch_capture_operation(
            OperationKind.AEC_REPLACEMENT,
            lambda admitted: self._recover_aec_admitted(
                admitted, aec, obs, outcome.decision
            ),
            operation_id=f"aec-recovery-{time.monotonic_ns()}",
            metadata={"decision": outcome.decision.value},
        )
        with contextlib.suppress(Exception):
            outcome = handle.wait(timeout=32.0)
            return bool(outcome.ok and outcome.result)
        return False

    def _recover_aec_admitted(
        self,
        token: OperationToken,
        aec: object | None,
        obs: AECObservation,
        decision: AECRecoveryDecision,
    ) -> bool:
        """Apply one previously-admitted AEC recovery effect."""
        if decision is AECRecoveryDecision.TIER1_RESTART:
            return self._aec_tier1_restart(aec, obs, token=token)
        if decision is AECRecoveryDecision.TIER2_REPLACE:
            return self._aec_tier2_replace(token=token)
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

    def _aec_tier1_restart(
        self,
        aec: object | None,
        obs: AECObservation,
        *,
        token: OperationToken | None = None,
    ) -> bool:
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
                return self._aec_tier2_replace(token=token)
            return False
        self._aec_policy.note_tier1_restarted()
        with self._lock:
            # The reopened stream is entitled to its own cold-start allowance;
            # without this re-stamp the next tick judges it against the dead
            # instance's age and restarts it again immediately.
            self._aec_liveness_started_at = self._monotonic()
        return True

    def _aec_tier2_replace(self, *, token: OperationToken | None = None) -> bool:
        """Replace the AEC instance inside an admitted lifecycle operation."""
        if token is None:
            if self._runtime is None:
                raise RuntimeError("AEC replacement requires lifecycle admission")
            handle = self._runtime.dispatch_capture_operation(
                OperationKind.AEC_REPLACEMENT,
                lambda admitted: self._aec_tier2_replace(token=admitted),
                operation_id=f"aec-replacement-{time.monotonic_ns()}",
            )
            with contextlib.suppress(Exception):
                outcome = handle.wait(timeout=32.0)
                return bool(outcome.ok and outcome.result)
            return False
        with self._lock:
            old_aec = self._aec_capture
            mic_muted = self._mic_muted
            # Fall back to raw for the replacement window: _stt_source must
            # never hand a half-torn-down capture to the batcher.
            self._aec_capture = None
            self._sync_resource_projection(state=ResourceState.LIVE)
        transaction = AECReplacementTransaction(
            prepare=lambda: self._build_fresh_aec(old_aec, mic_muted=mic_muted)
        )
        fresh = None
        retryable = False
        try:
            fresh = transaction.prepare()
            if fresh is not None:
                active = self._runtime.lifecycle.active if self._runtime else None
                if active is None or active.token.operation_id != token.operation_id:
                    raise RuntimeError("stale AEC replacement result")
                transaction.commit()
        except Exception:
            # Not abandonment: a later tick retries once the tier-2 backoff
            # elapses, and the give-up counter already advanced at dispatch,
            # so MAX_REBUILD_ATTEMPTS still bounds the retries.
            retryable = True
            log.exception("AEC tier-2 replacement failed — remaining on raw mic")
            transaction.rollback()
            fresh = None
        finally:
            with self._lock:
                if fresh is not None:
                    self._aec_capture = fresh
                    self._aec_liveness_started_at = self._monotonic()
                    self._sync_resource_projection(state=ResourceState.LIVE)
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
        prepared = prepare_aec_replacement(
            old_aec,
            self._make_aec,
            mic_muted=mic_muted,
        )
        return None if prepared is None else prepared.capture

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
        with self._lock:
            if not self._recording:
                raise RuntimeError("capture is not active")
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
            resource_kind = (
                "aec"
                if resource is self._aec_capture
                else "mic"
                if resource is self._audio_recorder
                else "sys"
            )
            started = self._monotonic()
            with contextlib.suppress(Exception):
                if resource is self._aec_capture:
                    pause(mic=not self._mic_muted, far=not self._sys_muted)
                else:
                    pause()
            duration = max(0.0, self._monotonic() - started)
            if duration >= _SLOW_PAUSE_RESOURCE:
                log.warning(
                    "Slow Pause resource blocking: resource=%s duration=%.3fs",
                    resource_kind,
                    duration,
                )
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
        # Emit zero meters promptly for both sources: the recorders are now
        # paused and will not produce new audio, so any non-zero peak_level
        # they still carry from before the pause is stale.  A connected client
        # would otherwise see the last non-zero meter frozen until it reconnects.
        runtime = self._runtime
        if runtime is not None:
            with contextlib.suppress(TypeError, ValueError):
                runtime.emit_meter(
                    0.0, 0.0, elapsed=elapsed, word_count=self.word_count
                )
        return None

    def resume(self) -> object:
        """Resume all unmuted sources after a pause."""
        self._join_pause_drain_locked()
        with self._lock:
            if not self._recording:
                raise RuntimeError("capture is not active")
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
            # warm-up grace applies on the way back.
            self._aec_policy.note_warmup_restarted()
            self._reset_liveness()
            resources = (
                self._audio_recorder,
                self._aec_capture,
                self._sys_capture,
            )
        for resource in resources:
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
        self._far_sink_holder = None
        self._mic_tap_handle = None
        self._sync_resource_projection()

    def stop(self) -> object:
        """Flush batches and durably close every capture before finalizing."""
        return self._run_terminal("stop", self._stop_impl)

    def _stop_impl(self) -> object:
        """Perform the one permitted native capture close."""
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
        # The lifecycle coordinator admits terminal work.  This state lock
        # only protects the executor's committed graph.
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
        self.commit_resources(
            generation=self._capture_generation,
            session_id=str(session.session_dir) if session is not None else "",
            segment=self._segment,
            state="closed",
        )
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
            if not self._post_processing_pending or not self._postprocessing_resumable:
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
                self._sync_resource_projection(state=ResourceState.CLOSED)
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
            self._sync_resource_projection(state=ResourceState.CLOSED)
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
        try:
            (target / ".active").unlink(missing_ok=True)
        except OSError:
            # Do not leave a protected marker in ``.discarded``.  Restore the
            # original path so a later recovery/cleanup pass can retry.
            with contextlib.suppress(OSError):
                target.rename(source)
            raise
        with self._lock:
            self._post_processing_pending = False
            self._session = None
            self._discarded = True
            self._sync_resource_projection(state=ResourceState.EMPTY)
        self._runtime_status("Recording discarded")
        return str(target)

    @property
    def word_count(self) -> int:
        """Running total of whitespace-separated words across final transcripts."""
        with self._lock:
            return self._word_count

    def discard(self) -> object:
        """Stop without transcribing, then move the session to ``.discarded``."""
        return self._run_terminal("discard", self._discard_impl)

    def _discard_impl(self) -> object:
        """Perform the one permitted native discard close."""
        with self._lock:
            batch = self._batch
            session = self._session
            self._recording = False
            self._stop_event.set()
        thread = self._poll_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        # Terminal admission occurs before this durable close and rename.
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
            (target / ".active").unlink(missing_ok=True)
        except OSError:
            if target.exists() and not source.exists():
                with contextlib.suppress(OSError):
                    target.rename(source)
            with contextlib.suppress(Exception):
                session.finalize()
            target = source
        self._session = session
        with self._lock:
            self._post_processing_pending = False
        self._batch = None
        self._poll_thread = None
        self.commit_resources(
            generation=self._capture_generation,
            session_id=str(session.session_dir),
            segment=self._segment,
            state="closed",
        )
        self._runtime_status("Discarded")
        return str(target)


__all__ = [
    "CaptureExecutor",
    "CaptureOwner",
    "HeadlessCaptureExecutor",
    "RebuildGenerationGuard",
    "RuntimeCommandError",
]
