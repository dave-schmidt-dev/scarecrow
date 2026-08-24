"""Headless Scarecrow runtime shared by the TUI and native bridge.

The Textual application and the native macOS shell are presentation layers.
This module owns the small, thread-safe command/event boundary between them:
one capture owner, typed lifecycle commands, bounded live events, and typed
speaker/summary/task decisions.  Hardware is deliberately injected so this
module can be tested without a microphone, terminal, or speech model.
"""

from __future__ import annotations

import contextlib
import logging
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

log = logging.getLogger(__name__)

RUNTIME_PROTOCOL = "scarecrow.native.runtime"
RUNTIME_VERSION = 1
DEFAULT_EVENT_CAPACITY = 256
MAX_EVENT_TEXT = 16_384
MAX_DECISION_WAIT_SECONDS = 300.0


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
    DISCARD = "discard"
    STATUS = "status"
    SHUTDOWN = "shutdown"
    NAME = "name"
    NOTE = "note"
    CONTEXT = "context"
    TASK = "task"
    SPEAKER = "speaker"
    DECISION = "decision"
    HEARTBEAT = "heartbeat"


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

    def to_message(self) -> dict[str, object]:
        body: dict[str, object] = {
            "version": self.version,
            "type": "response",
            "request_id": self.request_id,
            "ok": self.ok,
            "state": self.state.value,
            "payload": dict(self.payload),
        }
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


@runtime_checkable
class CaptureOwner(Protocol):
    """Minimal capture lifecycle owned by the coordinator."""

    def start(self, payload: Mapping[str, object]) -> object: ...

    def pause(self) -> object: ...

    def resume(self) -> object: ...

    def stop(self) -> object: ...

    def discard(self) -> object: ...


class DecisionAdapter(Protocol):
    """Presentation-specific decision sink."""

    def request(self, request: DecisionRequest) -> DecisionResult | None: ...


class NullCaptureOwner:
    """Safe default used by protocol tests and status-only clients."""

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
        backend: CaptureOwner | None = None,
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
        # The attended TUI may supply its already-instantiated audio stack
        # during the migration window.  The object is still this same owner;
        # the backend is a resource provider, never a second command router.
        self._backend = backend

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
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._started_at = 0.0
        self._elapsed = 0
        self._next_recovery = 0.0
        self._recovery_attempts = 0
        self._recovery_abandoned = False
        self._last_meter = 0.0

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

    def _runtime_status(self, message: str, *, warning: bool = False) -> None:
        runtime = self._runtime
        if runtime is not None:
            runtime.emit_status(message, warning=warning)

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
            runtime.emit_meter(float(mic), system, elapsed=self.elapsed)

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

        batch = BatchCoordinator(
            BatchCoordinatorBindings(
                transcriber=transcriber,
                on_transcript=self._on_batch_transcript,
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
                self._started_at = time.monotonic()
                self._elapsed = 0
            return result
        with self._lock:
            if self._recording:
                raise RuntimeError("capture is already active")
            self._discarded = False
            self._post_processing_pending = False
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
            self._started_at = time.monotonic()
            self._elapsed = 0
            self._next_recovery = 0.0
            self._recovery_attempts = 0
            self._recovery_abandoned = False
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
        self, text: str, batch_elapsed: int | None = None, *, source: str = "mic"
    ) -> None:
        if not text:
            return
        elapsed = self.elapsed if batch_elapsed is None else int(batch_elapsed)
        session = self._session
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
        self._runtime_transcript(text, source=source, elapsed=elapsed)

    def poll(self, elapsed: int | None = None) -> None:
        """Drive VAD batching, AEC recovery, and bounded live meters."""
        with self._lock:
            if not self._recording or self._paused:
                return
            now_elapsed = self.elapsed if elapsed is None else max(0, int(elapsed))
            self._elapsed = now_elapsed
            batch = self._batch
            mic = self._stt_source()
            system = self._sys_capture
        if batch is not None:
            with contextlib.suppress(Exception):
                batch.poll_drain(mic, system, now_elapsed)
        self.recover_aec_if_dead()
        self._runtime_meter()

    def _poll_loop(self) -> None:
        interval = getattr(self._default_cfg(), "VAD_POLL_INTERVAL_MS", 250) / 1000
        while not self._stop_event.wait(max(0.05, float(interval))):
            self.poll()

    def recover_aec_if_dead(self) -> bool:
        """Bounded tier-1 AEC stream recovery owned by this service."""
        with self._lock:
            if (
                not self._recording
                or self._paused
                or self._aec_capture is None
                or self._recovery_abandoned
            ):
                return False
            aec = self._aec_capture
            now = time.monotonic()
            if now - self._started_at < self._WARMUP_SECONDS:
                return False
            if bool(getattr(aec, "is_alive", False)) and bool(
                getattr(aec, "has_received_callback", False)
            ):
                self._recovery_attempts = 0
                return False
            if now < self._next_recovery:
                return False
            if self._recovery_attempts >= self._MAX_RECOVERY_ATTEMPTS:
                self._recovery_abandoned = True
                self._runtime_status(
                    "AEC recovery abandoned; continuing with raw mic", warning=True
                )
                return False
            self._recovery_attempts += 1
            self._next_recovery = now + self._RECOVERY_BACKOFF_SECONDS
        restart = getattr(aec, "restart_stream", None)
        if not callable(restart):
            return False
        try:
            restart()
        except Exception as exc:
            self._runtime_status(f"AEC recovery failed: {exc}", warning=True)
            return False
        self._runtime_status("AEC stream recovered")
        return True

    def pause(self) -> object:
        """Flush the current VAD window, then pause all active sources."""
        if self._backend is not None:
            result = self._backend.pause()
            with self._lock:
                self._paused = True
            return result
        with self._lock:
            if not self._recording:
                raise RuntimeError("capture is not active")
            if self._paused:
                return None
            batch = self._batch
            mic = self._stt_source()
            system = self._sys_capture
            elapsed = self.elapsed
        if batch is not None:
            with contextlib.suppress(Exception):
                batch.pause_drain(mic, system, elapsed)
        for resource in (self._aec_capture, self._audio_recorder, self._sys_capture):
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
        self._runtime_status("Paused")
        return None

    def resume(self) -> object:
        """Resume all unmuted sources after a pause."""
        if self._backend is not None:
            result = self._backend.resume()
            with self._lock:
                self._paused = False
            return result
        with self._lock:
            if not self._recording:
                raise RuntimeError("capture is not active")
            if not self._paused:
                return None
            self._paused = False
            self._started_at = time.monotonic() - self._elapsed
        for resource in (self._audio_recorder, self._aec_capture, self._sys_capture):
            resume = getattr(resource, "resume", None)
            if not callable(resume):
                continue
            with contextlib.suppress(Exception):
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
        if batch is not None:
            with contextlib.suppress(Exception):
                batch.flush_final(mic, system, include_ui=False)
            with contextlib.suppress(Exception):
                batch.shutdown(wait=True)
        self._teardown_sources()
        transcriber = self._transcriber
        if transcriber is not None:
            with contextlib.suppress(Exception):
                transcriber.shutdown()
        if session is not None:
            with contextlib.suppress(Exception):
                session.write_end_header()
            with contextlib.suppress(Exception):
                session.finalize()
            # Keep the liveness marker until the owner of post-processing
            # explicitly closes it.  This prevents cleanup/report tools from
            # touching a session between phase 1 and summary/diarization.
            with self._lock:
                self._post_processing_pending = True
        self._batch = None
        self._poll_thread = None
        self._runtime_status("Stopped")
        return str(session.session_dir) if session is not None else None

    def complete_postprocessing(self) -> None:
        """Release the session marker after all post-processing is done."""
        session = self._session
        if session is not None and self.post_processing_pending:
            with contextlib.suppress(Exception):
                session.release_active_marker()
        with self._lock:
            self._post_processing_pending = False

    def discard(self) -> object:
        """Stop without transcribing, then move the session to ``.discarded``."""
        if self._backend is not None:
            result = self._backend.discard()
            with self._lock:
                self._recording = False
                self._paused = False
            return result
        with self._lock:
            self._discarded = True
            batch = self._batch
            session = self._session
            self._recording = False
            self._stop_event.set()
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
    ) -> None:
        self._start = start
        self._pause = pause
        self._resume = resume
        self._stop = stop
        self._discard = discard or stop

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
            future = self._futures.pop(result.request_id, None)
        if future is None:
            return False
        future.set_result(result)
        return True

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

    def _transition(self, state: RuntimeState, **payload: object) -> None:
        self._state = state
        self._emit(EventName.STATE, state=state.value, **payload)

    def _call_capture(
        self, action: str, payload: Mapping[str, object] | None = None
    ) -> object:
        method = getattr(self.capture, action, None)
        if not callable(method):
            raise RuntimeError(f"capture owner does not implement {action}()")
        return method(payload or {}) if action == "start" else method()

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
            )
        try:
            payload = self._dispatch_validated(parsed)
            return RuntimeResponse(parsed.request_id, True, self.state, payload=payload)
        except RuntimeCommandError as exc:
            return RuntimeResponse(
                parsed.request_id,
                False,
                self.state,
                error_code=exc.code,
                error=str(exc),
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
            return {"result": result} if result is not None else {}
        if name is CommandName.RESUME:
            self._require_state({RuntimeState.PAUSED}, "resume")
            result = self._call_capture("resume")
            with self._lock:
                self._transition(RuntimeState.RECORDING, result=result)
            self._emit(EventName.LIFECYCLE, action="resumed")
            return {"result": result} if result is not None else {}
        if name is CommandName.STOP:
            self._require_state({RuntimeState.RECORDING, RuntimeState.PAUSED}, "stop")
            with self._lock:
                self._transition(RuntimeState.PROCESSING)
            try:
                result = self._call_capture("stop")
            finally:
                self.writer_lease.release(self.owner_id)
            with self._lock:
                self._transition(RuntimeState.STOPPED, result=result)
            self._emit(EventName.LIFECYCLE, action="stopped")
            return {"result": result} if result is not None else {}
        if name is CommandName.DISCARD:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED, RuntimeState.PROCESSING},
                "discard",
            )
            try:
                result = self._call_capture("discard")
            finally:
                self.writer_lease.release(self.owner_id)
            with self._lock:
                self._transition(RuntimeState.DISCARDED, result=result)
            self._emit(EventName.LIFECYCLE, action="discarded")
            return {"result": result} if result is not None else {}
        if name is CommandName.STATUS:
            return {"state": self.state.value, "writer": self.writer_lease.owner}
        if name is CommandName.HEARTBEAT:
            self._emit(EventName.STATUS, status="alive")
            return {"state": self.state.value}
        if name is CommandName.SHUTDOWN:
            self.shutdown()
            return {"state": self.state.value}
        if name in {
            CommandName.NAME,
            CommandName.NOTE,
            CommandName.CONTEXT,
            CommandName.TASK,
            CommandName.SPEAKER,
        }:
            text = _bounded_text(payload.get("text", payload.get("value", "")))
            if not text:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, f"{name.value} text is empty"
                )
            self._emit(EventName.STATUS, annotation=name.value, text=text)
            return {"text": text}
        if name is CommandName.DECISION:
            return self._resolve_decision_message(payload)
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_COMMAND, f"unsupported command {name.value}"
        )

    def _require_state(self, allowed: set[RuntimeState], action: str) -> None:
        with self._lock:
            state = self._state
        if state not in allowed:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_STATE,
                f"cannot {action} while runtime is {state.value}",
            )

    def emit_meter(
        self, mic: float, system: float | None = None, *, elapsed: float | None = None
    ) -> RuntimeEvent:
        """Publish bounded held peak/RMS levels from the active capture."""
        values: dict[str, object] = {"mic": max(0.0, min(1.0, float(mic)))}
        if system is not None:
            values["system"] = max(0.0, min(1.0, float(system)))
        if elapsed is not None:
            values["elapsed"] = max(0.0, float(elapsed))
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
            request_id=_request_id(None),
            kind=decision_kind,
            prompt=_bounded_text(prompt, field_name="prompt"),
            options=tuple(
                _bounded_text(option, field_name="option") for option in options
            ),
            context=dict(context or {}),
        )
        self._emit(EventName.DECISION_REQUEST, **request.to_payload())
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
        wait = min(MAX_DECISION_WAIT_SECONDS, timeout) if timeout is not None else None
        if isinstance(self.decision_adapter, QueueDecisionAdapter):
            result = self.decision_adapter.wait(request.request_id, wait)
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
