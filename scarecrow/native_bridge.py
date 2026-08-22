"""Version 1 native live bridge (milestone M5).

The bridge is a child process of the native macOS app.  It reads framed
near/far PCM and controls from stdin, and writes typed status and transcript
events to stdout.  It owns processing state and its pipe endpoints, and
nothing else: it never creates a session directory, opens a session file,
touches CoreAudio, or imports ``sounddevice``.

Structure mirrors the two obligations that are easy to violate together:

* :class:`LiveBridge` is the protocol state machine plus a bounded queue.  It
  has no threads, so every transition is directly testable and the enqueue
  path is provably non-blocking.
* :class:`BridgeServer` adds the reader loop, the worker that drains the
  queue, and the heartbeat monitor.  The reader never processes audio and the
  worker never reads the pipe, so a slow consumer cannot stall the producer:
  it can only cause a counted, surfaced drop.

Normative source: ``docs/native/live-bridge-protocol.md`` (versions 1 and 2).
The bridge serves both: the version is chosen once at the handshake and every
message it reads or writes afterwards is stamped and checked against *that*
version, never against the newest one this build knows.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import BinaryIO, Protocol

import numpy as np
from speech_stack import client

from scarecrow.live_processing import APM_SAMPLE_RATE, NearFarFrameProcessor
from scarecrow.native_protocol import (
    DEFAULT_QUEUE_CAPACITY,
    MIN_SUPPORTED_VERSION,
    AudioFrame,
    Control,
    Discontinuity,
    FrameAlignment,
    MessageDecoder,
    PCMDescription,
    ProtocolError,
    build_hello_ack,
    build_status,
    decode_audio_frame,
    encode_message,
    validate_control,
    validate_hello,
)

logger = logging.getLogger(__name__)

#: Session id used for statuses emitted before a handshake has named one.
#: Deliberately not stored as the bridge's session: see :meth:`_emit_error`.
UNATTACHED_SESSION_ID = ""

# Daemon backpressure (PM-3), the same tuple ``transcriber.py`` catches on.  A
# ``Busy`` is a non-retryable "skip this tick, take the next one" and is normal
# operation; every other daemon exception is a fault.  Catching both together is
# what protocol v2 exists to stop.
_BUSY: tuple[type[BaseException], ...] = (client.Busy,)

INT16_FULL_SCALE = 32768.0
DEFAULT_HEARTBEAT_TIMEOUT_S = 5.0
DEFAULT_HEARTBEAT_INTERVAL_S = 1.0
READ_CHUNK_BYTES = 64 * 1024


class BridgeState(StrEnum):
    """Lifecycle of a single client attachment."""

    AWAITING_HELLO = "awaiting_hello"
    READY = "ready"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPING = "stopping"
    STOPPED = "stopped"


class FrameTransform(Protocol):
    """The processing seam the native app supplies in M8.

    Kept as a protocol so the bridge stays hardware-free: an AEC3 adapter
    satisfies it, and so does a pass-through in tests.  ``reset`` exists
    because a discontinuity must clear echo-canceller and VAD state rather
    than carrying it across an alignment break.
    """

    def __call__(
        self, near: np.ndarray, far: np.ndarray
    ) -> np.ndarray | None:  # pragma: no cover - protocol definition
        ...

    def reset(self) -> None:  # pragma: no cover - protocol definition
        ...


@dataclass(frozen=True, slots=True)
class DropRange:
    """A contiguous run of frames the producer's queue could not accept."""

    first_sequence: int
    last_sequence: int


class BoundedFrameQueue:
    """Fixed-capacity queue that drops whole near/far pairs under pressure.

    Dropping the *pair* is deliberate.  Keeping a near frame whose far partner
    was discarded would silently misalign the two channels for every
    subsequent frame, which is worse than the gap: a gap is detectable and
    reportable, a misalignment is neither.
    """

    def __init__(self, capacity: int = DEFAULT_QUEUE_CAPACITY) -> None:
        if capacity <= 0:
            raise ValueError("queue capacity must be positive")
        self.capacity = capacity
        self._items: deque[AudioFrame] = deque()
        self._lock = threading.Lock()
        self._not_empty = threading.Condition(self._lock)
        self.dropped_frames = 0
        self._drop_first: int | None = None
        self._drop_last: int | None = None

    @property
    def depth(self) -> int:
        with self._lock:
            return len(self._items)

    @property
    def has_pending_drops(self) -> bool:
        with self._lock:
            return self._drop_first is not None

    @property
    def has_room(self) -> bool:
        """Whether the next :meth:`try_put` will be accepted.

        Safe to act on despite the lock being released: the reader is the only
        producer and the worker is the only consumer, so room can only grow
        between this check and the put, never shrink.
        """
        with self._lock:
            return len(self._items) < self.capacity

    def try_put(self, frame: AudioFrame) -> bool:
        """Enqueue without waiting.  Returns ``False`` when the pair was dropped."""
        with self._not_empty:
            if len(self._items) >= self.capacity:
                self.dropped_frames += 1
                if self._drop_first is None:
                    self._drop_first = frame.sequence
                self._drop_last = frame.sequence
                return False
            self._items.append(frame)
            self._not_empty.notify()
            return True

    def wait_for_frame(self, timeout: float | None = None) -> bool:
        """Block until a frame is available, :meth:`wake` fires, or timeout.

        Split from the take so a consumer can hold its own processing lock
        across take-and-process without also holding it across the wait.
        """
        with self._not_empty:
            if not self._items:
                self._not_empty.wait(timeout)
            return bool(self._items)

    def get_nowait(self) -> AudioFrame | None:
        """Pop the oldest frame, or ``None`` if there is none."""
        with self._lock:
            return self._items.popleft() if self._items else None

    def take_drop_range(self) -> DropRange | None:
        """Consume the pending contiguous drop range, if any."""
        with self._lock:
            if self._drop_first is None or self._drop_last is None:
                return None
            drop = DropRange(
                first_sequence=self._drop_first,
                last_sequence=self._drop_last,
            )
            self._drop_first = None
            self._drop_last = None
            return drop

    def wake(self) -> None:
        """Release a worker blocked in :meth:`get` so it can observe shutdown."""
        with self._not_empty:
            self._not_empty.notify_all()


class LiveBridge:
    """Protocol state machine, bounded queue, and processing for one client.

    Thread-safety: three threads reach this object -- the reader
    (:meth:`handle_message`), the worker (:meth:`process_next`), and the
    heartbeat monitor (:meth:`emit_heartbeat`, :meth:`note_heartbeat_timeout`).
    The heartbeat is easy to forget because it looks like it only emits, but
    closing a drop run resets the echo canceller and clears the batch, so it
    mutates the same state the worker is writing.  Two locks cover the shared
    regions:

    * ``_alignment_lock`` -- the sequence/epoch tracker, touched by the reader
      on every frame and by the heartbeat when it re-anchors after a break.
    * ``_processing_lock`` -- the processor and the pending batch, held by the
      worker for one frame's processing and by anything that resets or
      flushes them.

    The audio path never nests one inside the other, so there is no lock
    order to violate.  A ``frame_transform`` runs under ``_processing_lock``
    and must not call back into the bridge.
    """

    def __init__(
        self,
        *,
        queue_capacity: int = DEFAULT_QUEUE_CAPACITY,
        frame_transform: FrameTransform | None = None,
        transcribe: Callable[[np.ndarray], str | None] | None = None,
        clock: Callable[[], int] = time.monotonic_ns,
        processor_factory: Callable[..., NearFarFrameProcessor] | None = None,
    ) -> None:
        self._clock = clock
        self._queue = BoundedFrameQueue(queue_capacity)
        self._frame_transform = frame_transform
        self._transcribe = transcribe
        self._processor_factory = processor_factory or NearFarFrameProcessor
        self._processor: NearFarFrameProcessor | None = None
        self._alignment = FrameAlignment()

        self._state = BridgeState.AWAITING_HELLO
        self._session_id: str | None = None
        self._pcm: PCMDescription | None = None
        # Written once by the reader thread inside the handshake and read by
        # the worker and heartbeat threads afterwards, exactly like
        # ``_session_id``: one writer, and only before either other thread has
        # anything to emit.
        #
        # Before the handshake there is no negotiated version, and the statuses
        # that go out here are the ones reporting *why* it failed.  They are
        # stamped with the lowest version this build speaks, on the grounds
        # that a peer too old to read v2 can still read the error telling it
        # so.  The protocol document does not say what to stamp pre-handshake;
        # this is a choice, raised with the contract owner rather than left
        # implicit.
        self._protocol_version: int = MIN_SUPPORTED_VERSION

        self._outbox: deque[dict] = deque()
        self._outbox_lock = threading.Lock()
        self._counter_lock = threading.Lock()
        self._alignment_lock = threading.Lock()
        self._processing_lock = threading.RLock()

        self.discontinuities = 0
        self.accepted_frames = 0
        self.processed_frames = 0
        self.skipped_ticks = 0
        self.last_client_message_ns: int | None = None
        self._pending_break_reason: str | None = None
        self._batch: list[np.ndarray] = []
        self._stopped = threading.Event()

    # -- introspection -------------------------------------------------

    @property
    def state(self) -> BridgeState:
        return self._state

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def queue_depth(self) -> int:
        return self._queue.depth

    @property
    def dropped_frames(self) -> int:
        return self._queue.dropped_frames

    @property
    def is_stopped(self) -> bool:
        return self._stopped.is_set()

    def pending_statuses(self) -> list[dict]:
        """Drain everything queued for the pipe."""
        with self._outbox_lock:
            drained = list(self._outbox)
            self._outbox.clear()
            return drained

    # -- emission ------------------------------------------------------

    def _emit(self, status_type: str, **fields: object) -> None:
        if self._session_id is None:
            raise RuntimeError("cannot emit before the handshake")
        self._emit_as(self._session_id, status_type, **fields)

    def _emit_as(self, session_id: str, status_type: str, **fields: object) -> None:
        with self._outbox_lock:
            self._outbox.append(
                build_status(
                    status_type,
                    session_id=session_id,
                    timestamp_ns=self._clock(),
                    protocol_version=self._protocol_version,
                    **fields,
                )
            )

    def _emit_raw(self, message: dict) -> None:
        with self._outbox_lock:
            self._outbox.append(message)

    def _emit_error(self, error: ProtocolError) -> None:
        # A pre-handshake failure has no negotiated session to name, so the
        # status goes out under the unattached id.  Recording that id as
        # *the* session would make the next hello answer `busy` against a
        # session that never existed, leaving a recoverable error permanently
        # unattachable -- the diagnostic would cost the client its retry.
        session_id = (
            self._session_id if self._session_id is not None else UNATTACHED_SESSION_ID
        )
        self._emit_as(
            session_id,
            "error",
            code=error.code,
            text=error.text,
            recoverable=error.recoverable,
        )

    # -- inbound -------------------------------------------------------

    def handle_message(self, message: Mapping[str, object]) -> None:
        """Dispatch one decoded client message.

        Never raises for a protocol violation: a violation is a status the
        native side must see, so it is emitted rather than propagated.  The
        reader loop stays alive for a recoverable code and stops accepting
        frames for a terminal one.
        """
        self.last_client_message_ns = self._clock()
        try:
            kind = message.get("kind")
            if kind == "control":
                self._handle_control(message)
            elif kind == "audio_frame":
                self._handle_audio(message)
            else:
                raise ProtocolError("malformed_frame", f"unknown message kind {kind!r}")
        except ProtocolError as error:
            self._emit_error(error)
            if not error.recoverable:
                self._state = BridgeState.STOPPING

    def _handle_control(self, message: Mapping[str, object]) -> None:
        if message.get("type") == "hello":
            self._handle_hello(message)
            return
        if self._session_id is None:
            raise ProtocolError("malformed_frame", "control before hello")
        control = validate_control(
            message,
            session_id=self._session_id,
            protocol_version=self._protocol_version,
        )
        handler = {
            "start": self._control_start,
            "pause": self._control_pause,
            "resume": self._control_resume,
            "flush": self._control_flush,
            "heartbeat": self._control_heartbeat,
            "stop": self._control_stop,
            "shutdown": self._control_shutdown,
        }[control.type]
        handler(control)

    def _handle_hello(self, message: Mapping[str, object]) -> None:
        if self._session_id is not None:
            # One-client ownership.  Answer under the *existing* session id so
            # the reply is a valid v1 status; a second client learns it lost
            # the race and must not attach.
            raise ProtocolError(
                "busy",
                "a client is already attached to this bridge",
                recoverable=True,
            )
        hello = validate_hello(message)
        self._session_id = hello.session_id
        # Set before the ack, so every message from the ack onward -- including
        # the ack itself, which carries the same number -- is stamped with what
        # was agreed rather than with what this build prefers.
        self._protocol_version = hello.protocol_version
        self._pcm = hello.pcm
        self._processor = self._processor_factory(
            hello.pcm.sample_rate,
            on_frame=self._frame_transform,
        )
        self._state = BridgeState.READY
        self._emit_raw(build_hello_ack(hello, queue_capacity=self._queue.capacity))
        self._emit(
            "ready",
            queue_capacity=self._queue.capacity,
            queue_depth=0,
            dropped_frames=0,
        )

    def _control_start(self, control: Control) -> None:
        self._state = BridgeState.RUNNING
        self._emit("started", request_id=control.request_id)

    def _control_pause(self, control: Control) -> None:
        self._state = BridgeState.PAUSED
        self._emit("paused", request_id=control.request_id)

    def _control_resume(self, control: Control) -> None:
        # Resuming is an epoch boundary by contract, so clear pending audio
        # rather than joining samples from either side of the pause.
        self._begin_new_epoch("resume", previous_sequence=self._alignment_state()[1])
        self._state = BridgeState.RUNNING
        self._emit("resumed", request_id=control.request_id)

    def _control_flush(self, control: Control) -> None:
        self._surface_queue_overflow()
        self._flush_batch()

    def _control_heartbeat(self, control: Control) -> None:
        self.emit_heartbeat()

    def _control_stop(self, control: Control) -> None:
        # Idempotent: a second stop re-acknowledges rather than erroring, so a
        # native retry after a lost ack cannot wedge the shutdown sequence.
        self._state = BridgeState.STOPPING
        self._surface_queue_overflow()
        self._drain_and_flush()
        self._emit(
            "stopped",
            request_id=control.request_id,
            queue_depth=self._queue.depth,
            dropped_frames=self._queue.dropped_frames,
        )
        self._state = BridgeState.STOPPED

    def _control_shutdown(self, control: Control) -> None:
        if self._state is not BridgeState.STOPPED:
            self._control_stop(control)
        self._stopped.set()
        self._queue.wake()

    def _handle_audio(self, message: Mapping[str, object]) -> None:
        if self._session_id is None or self._pcm is None:
            raise ProtocolError("malformed_frame", "audio frame before hello")
        frame = decode_audio_frame(
            message,
            session_id=self._session_id,
            pcm=self._pcm,
            protocol_version=self._protocol_version,
        )
        if self._state in (BridgeState.STOPPING, BridgeState.STOPPED):
            raise ProtocolError(
                "malformed_frame",
                "audio frame after stop",
                recoverable=True,
            )
        if self._state is BridgeState.PAUSED:
            # Paused is not an error; the producer may still be draining its
            # own callback.  Discard without counting it as a loss.
            return
        if self._state is BridgeState.READY:
            self._state = BridgeState.RUNNING

        # A drop run ends at the first frame that is actually *accepted*, not
        # merely the next one to arrive — under sustained pressure that frame
        # is dropped too and the run is still open.  Surfacing it here, before
        # alignment sees the frame, keeps the epoch reset ahead of the audio
        # that starts the new epoch.
        if self._queue.has_pending_drops and self._queue.has_room:
            self._surface_queue_overflow()

        discontinuity = self._alignment_accept(frame)
        if discontinuity is not None:
            self._report_discontinuity(
                reason=self._pending_break_reason or discontinuity.reason,
                previous_sequence=discontinuity.previous_sequence,
                next_sequence=discontinuity.next_sequence,
                epoch=discontinuity.epoch,
            )

        if not self._queue.try_put(frame):
            # Recorded, not reported: the run stays open so consecutive losses
            # coalesce into one status.  Something above always closes it.
            return
        with self._counter_lock:
            self.accepted_frames += 1

    # -- alignment (shared: reader + heartbeat) ------------------------

    def _alignment_accept(self, frame: AudioFrame) -> Discontinuity | None:
        with self._alignment_lock:
            return self._alignment.accept(frame)

    def _alignment_resynchronise(self) -> None:
        with self._alignment_lock:
            self._alignment.resynchronise()

    def _alignment_state(self) -> tuple[int | None, int | None]:
        """Return ``(epoch, last_sequence)`` as one consistent reading."""
        with self._alignment_lock:
            return self._alignment.epoch, self._alignment.last_sequence

    # -- discontinuity -------------------------------------------------

    def _surface_queue_overflow(self) -> None:
        """Report a closed run of producer drops and open a fresh epoch.

        Called when a drop run ends — the next frame arrives, or a heartbeat,
        flush or stop closes it — never once per lost frame.  Under sustained
        pressure a per-frame report would make the bridge write more to the
        pipe at the moment it is already behind, and force an echo-canceller
        reset for every one.  :meth:`FrameAlignment.resynchronise` then stops
        the resulting gap being rediscovered and reported a second time.
        """
        drop = self._queue.take_drop_range()
        if drop is None:
            return
        epoch, _ = self._alignment_state()
        self._emit(
            "queue_overflow",
            dropped_frames=self._queue.dropped_frames,
            first_sequence=drop.first_sequence,
            last_sequence=drop.last_sequence,
        )
        self._report_discontinuity(
            reason="queue_overflow",
            previous_sequence=drop.first_sequence - 1,
            next_sequence=drop.last_sequence + 1,
            epoch=epoch if epoch is not None else 0,
        )
        self._alignment_resynchronise()

    def _report_discontinuity(
        self,
        *,
        reason: str,
        previous_sequence: int | None,
        next_sequence: int,
        epoch: int,
    ) -> None:
        self._pending_break_reason = None
        with self._counter_lock:
            self.discontinuities += 1
        self._reset_processing_state()
        self._emit(
            "discontinuity",
            epoch=epoch,
            previous_sequence=previous_sequence,
            next_sequence=next_sequence,
            reason=reason,
            aec_reset=True,
            vad_reset=True,
        )

    def _begin_new_epoch(self, reason: str, *, previous_sequence: int | None) -> None:
        current, _ = self._alignment_state()
        self._report_discontinuity(
            reason=reason,
            previous_sequence=previous_sequence,
            next_sequence=0,
            epoch=0 if current is None else current + 1,
        )
        self._alignment_resynchronise()

    def _reset_processing_state(self) -> None:
        """Clear pending near/far buffers and echo-canceller/VAD state.

        Reached from all three threads (a drop run closed by the reader, by
        the heartbeat, or by a flush), so it takes the processing lock rather
        than trusting the caller.
        """
        with self._processing_lock:
            if self._processor is not None:
                self._processor.reset()
            transform = self._frame_transform
            reset = getattr(transform, "reset", None)
            if callable(reset):
                reset()
            self._batch.clear()

    def note_heartbeat_timeout(self) -> None:
        """Record that the client went silent past the negotiated timeout."""
        self._emit_error(
            ProtocolError(
                "heartbeat_timeout",
                "no client message within the heartbeat timeout",
                recoverable=True,
            )
        )
        self._begin_new_epoch(
            "heartbeat_timeout", previous_sequence=self._alignment_state()[1]
        )
        # Re-arm: without this the monitor would re-report the same silence
        # every interval instead of once per timeout window.
        self.last_client_message_ns = self._clock()

    def report_framing_error(self, error: ProtocolError) -> None:
        """Surface a decode-layer violation and stop accepting frames."""
        self._emit_error(error)
        self._state = BridgeState.STOPPING

    def seconds_since_last_client_message(self) -> float | None:
        """Idle time measured on the bridge's own clock, or ``None`` if the
        client has never spoken.  The monitor must not mix clocks: reading
        ``last_client_message_ns`` against ``time.monotonic_ns`` while the
        marker came from an injected clock makes the timeout arithmetic
        meaningless and the path untestable."""
        marker = self.last_client_message_ns
        if marker is None:
            return None
        return (self._clock() - marker) / 1e9

    def emit_heartbeat(self) -> None:
        if self._session_id is None:
            return
        # A producer that drops frames and then goes silent has no next frame
        # to close the run, so the heartbeat closes it.  Without this the loss
        # would never reach the user, which is the INV-6 failure exactly.
        self._surface_queue_overflow()
        self._emit(
            "heartbeat",
            queue_depth=self._queue.depth,
            dropped_frames=self._queue.dropped_frames,
        )

    # -- processing ----------------------------------------------------

    def process_next(self, timeout: float | None = 0.05) -> bool:
        """Process at most one queued frame.  Returns ``True`` if it did."""
        if not self._queue.wait_for_frame(timeout):
            return False
        # The take is inside the lock, not just the processing: that is what
        # lets a concurrent stop prove nothing is in flight simply by
        # acquiring the lock.  The *wait* stays outside it, so a slow frame
        # never blocks a reset or a flush for a whole poll interval.
        with self._processing_lock:
            frame = self._queue.get_nowait()
            if frame is None:
                return False
            return self._process_frame(frame)

    def _process_frame(self, frame: AudioFrame) -> bool:
        """Process one frame.  The caller must hold ``_processing_lock``."""
        if self._processor is None:  # pragma: no cover - guarded by handshake
            return False
        near = frame.near.astype(np.float32) / INT16_FULL_SCALE
        far = frame.far.astype(np.float32) / INT16_FULL_SCALE
        try:
            # push and extend are one step: a reset landing between them would
            # leave post-reset audio in a batch that was supposed to be empty.
            cleaned = self._processor.push(near, far)
            self._batch.extend(cleaned)
        except Exception as exc:
            logger.exception("live bridge processing failed")
            self._emit_error(
                ProtocolError("internal", f"processing failed: {exc}", recoverable=True)
            )
            return True
        with self._counter_lock:
            self.processed_frames += 1
        return True

    def _drain_and_flush(self) -> None:
        """Process everything still queued, then transcribe the batch.

        Stop must not strand audio the bridge already acknowledged.  A full
        queue is 1.28 s at the 20 ms maximum frame, and any frame the worker
        picks up after the flush lands in a batch nothing would ever flush
        again -- accepted, counted, and lost without a status, which is the
        INV-6 failure on the shutdown path rather than the drop path.
        """
        with self._processing_lock:
            while (frame := self._queue.get_nowait()) is not None:
                self._process_frame(frame)
            self._flush_batch()

    def _flush_batch(self) -> None:
        """Transcribe and emit whatever the batch holds, then clear it."""
        with self._processing_lock:
            if not self._batch or self._transcribe is None:
                self._batch.clear()
                return
            audio = np.concatenate(self._batch)
            self._batch.clear()
        try:
            text = self._transcribe(audio)
        except _BUSY as exc:
            # Backpressure, not a failure (PM-3).  The daemon declined this
            # tick and the next one proceeds, so nothing is retried and no
            # failure is counted -- the same treatment ``transcriber.py`` gives
            # it for the TUI.  What differs is only how it reaches the peer.
            with self._counter_lock:
                self.skipped_ticks += 1
                skipped = self.skipped_ticks
            logger.info(
                "speech daemon busy -- skipped this tick (%d skipped this session)",
                skipped,
            )
            if self._protocol_version >= 2:
                # ``source`` matches what the transcript would have carried, so
                # a receiver can attribute the skip to the same stream it was
                # waiting on rather than to the session at large.
                self._emit("speech_busy", source="near", skipped_ticks=skipped)
            else:
                # A v1 peer has no status for this and treats an unknown type
                # as a protocol error, so emitting ``speech_busy`` would break
                # the client the status exists to inform.  v1 therefore keeps
                # the conflation with a genuine fault -- a documented limitation
                # of that version, not an accident, and the reason v2 exists.
                # Surfaced rather than dropped either way: INV-6 forbids the
                # silent skip, which is the one option not on the table.
                self._emit_error(
                    ProtocolError(
                        "internal",
                        f"speech daemon busy, tick skipped: {exc}",
                        recoverable=True,
                    )
                )
            return
        except Exception as exc:
            # Everything that is not backpressure is a fault, and now says so.
            # It stays recoverable because the bridge really does continue: the
            # batch is already cleared and the next tick is unaffected.  What it
            # does *not* claim is that repetition is harmless -- the bridge has
            # neither a retry nor a circuit breaker, where ``transcriber.py``
            # has both, so consecutive-failure policy belongs to whatever wires
            # the real transcriber in (M8) and deliberately is not invented
            # here.
            logger.warning("live bridge transcription failed: %s", exc)
            self._emit_error(
                ProtocolError(
                    "internal", f"transcription failed: {exc}", recoverable=True
                )
            )
            return
        if text:
            self._emit(
                "transcript",
                text=text,
                source="near",
                # The batch holds processor output, which is always resampled
                # to APM_SAMPLE_RATE -- dividing by the *wire* rate would make
                # a 48 kHz handshake report 3x the real duration.
                elapsed=len(audio) / APM_SAMPLE_RATE,
            )


class BridgeServer:
    """Run a :class:`LiveBridge` over a pair of binary streams.

    The reader thread only decodes and enqueues; the worker only processes and
    emits.  Neither ever waits on the other, which is what makes a slow
    consumer produce a counted drop instead of back-pressuring the native
    audio callback.
    """

    def __init__(
        self,
        stdin: BinaryIO,
        stdout: BinaryIO,
        bridge: LiveBridge | None = None,
        *,
        heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
        heartbeat_timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
    ) -> None:
        self._stdin = stdin
        self._stdout = stdout
        self.bridge = bridge or LiveBridge()
        self._decoder = MessageDecoder()
        self._write_lock = threading.Lock()
        self._heartbeat_interval_s = heartbeat_interval_s
        self._heartbeat_timeout_s = heartbeat_timeout_s
        self._done = threading.Event()
        self._threads: list[threading.Thread] = []

    def flush_outbox(self) -> None:
        """Write every pending status; the only place that touches stdout."""
        for message in self.bridge.pending_statuses():
            payload = encode_message(message)
            with self._write_lock:
                self._stdout.write(payload)
                self._stdout.flush()

    def _worker(self) -> None:
        while not self._done.is_set():
            self.bridge.process_next(timeout=0.05)
            self.flush_outbox()

    def _heartbeat(self) -> None:
        while not self._done.wait(self._heartbeat_interval_s):
            self.bridge.emit_heartbeat()
            idle = self.bridge.seconds_since_last_client_message()
            if idle is not None and idle > self._heartbeat_timeout_s:
                # note_heartbeat_timeout re-arms the marker, so a client that
                # stays silent is reported once per window, not once per tick.
                self.bridge.note_heartbeat_timeout()
            self.flush_outbox()

    def serve(self) -> int:
        """Read until EOF or shutdown.  Returns a process exit code."""
        self._threads = [
            threading.Thread(target=self._worker, name="bridge-worker", daemon=True),
            threading.Thread(
                target=self._heartbeat, name="bridge-heartbeat", daemon=True
            ),
        ]
        for thread in self._threads:
            thread.start()
        try:
            while not self.bridge.is_stopped:
                chunk = self._stdin.read(READ_CHUNK_BYTES)
                if not chunk:
                    break
                try:
                    for message in self._decoder.feed(chunk):
                        self.bridge.handle_message(message)
                except ProtocolError as error:
                    # A framing violation desynchronises the stream: the next
                    # bytes are at an unknown offset, so there is no safe
                    # resume point.  Surface it and stop reading.
                    logger.error("bridge framing error: %s", error)
                    self.bridge.report_framing_error(error)
                    break
                finally:
                    self.flush_outbox()
        finally:
            self._done.set()
            self.bridge._queue.wake()
            for thread in self._threads:
                thread.join(timeout=1.0)
            self.flush_outbox()
        return 0


def main() -> int:  # pragma: no cover - process entry
    """Serve the bridge over inherited stdin/stdout."""
    import sys

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    server = BridgeServer(sys.stdin.buffer, sys.stdout.buffer)
    return server.serve()


if __name__ == "__main__":  # pragma: no cover - process entry
    raise SystemExit(main())


__all__ = [
    "BoundedFrameQueue",
    "BridgeServer",
    "BridgeState",
    "DropRange",
    "FrameTransform",
    "LiveBridge",
    "main",
]
