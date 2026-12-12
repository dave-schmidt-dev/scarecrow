"""Background socket writer queue/thread."""

from __future__ import annotations

import contextlib
import logging
import logging.handlers
import math
import socket
import threading
import time
from collections.abc import Mapping
from queue import Empty, Full, Queue

from scarecrow.runtime_protocol import (
    EventName,
    ProcessingStepName,
)

from .framing import (
    METER_SERVICE_INTERVAL,
    WRITER_JOIN_TIMEOUT,
    BridgeProtocolError,
    encode_frame,
)
from .live_speaker_deltas import DeltaEncoder
from .logging_setup import log


class _QueuedFrame(bytes):
    """One byte-compatible frame with its local send-order position."""

    order: int
    close_after: bool
    # A full ``live_speakers`` frame the writer may send as a delta, and the
    # message it encodes (read-only from here on).
    live_speakers = False
    message: Mapping[str, object] | None = None

    def __new__(
        cls,
        frame: bytes,
        order: int,
        *,
        close_after: bool = False,
    ) -> _QueuedFrame:
        queued = super().__new__(cls, frame)
        queued.order = order
        queued.close_after = close_after
        return queued


class _SocketWriter:
    """Single outbound writer with a bounded queue."""

    def __init__(
        self,
        conn: socket.socket,
        *,
        capacity: int,
        archive_capacity: int | None = None,
    ) -> None:
        self.conn = conn
        self.queue: Queue[bytes | None] = Queue(maxsize=capacity)
        self.archive_queue: Queue[bytes | None] = Queue(
            maxsize=archive_capacity if archive_capacity is not None else capacity
        )
        self.archive_control_queue: Queue[bytes | None] = Queue(maxsize=16)
        self.dropped = 0
        # Set by the connection when the client's hello opts in to deltas.
        self.live_speaker_deltas: DeltaEncoder | None = None
        self._outbound_lock = threading.Lock()
        self._outbound_order = 0
        self._pending_processing_steps: dict[ProcessingStepName, _QueuedFrame] = {}
        self._pending_state_event: _QueuedFrame | None = None
        self._meter_lock = threading.Lock()
        self._pending_meter: bytes | None = None
        self._meter_received = 0
        self._meter_delivered = 0
        self._meter_coalesced = 0
        self._meter_send_errors = 0
        self._meter_shutdown_dropped = 0
        self._meter_max_mic = 0.0
        self._meter_max_system = 0.0
        self._last_meter_log = time.monotonic()
        self._last_meter_snapshot = (0, 0, 0, 0, 0)
        self._stop = threading.Event()
        self._close_after_requested = threading.Event()
        self._after_close_stop_event: threading.Event | None = None
        self._close_lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run, name="scarecrow-bridge-writer", daemon=True
        )

    def start(self) -> None:
        with self._close_lock:
            if not self._stop.is_set():
                self._thread.start()

    def send(
        self,
        message: Mapping[str, object],
        *,
        event_name: str | None = None,
        is_archive: bool = False,
        is_archive_control: bool = False,
        close_after: bool = False,
        stop_event: threading.Event | None = None,
    ) -> bool:
        if self._stop.is_set():
            if close_after:
                self._register_close_after_stop_event(stop_event)
                self._finish_close_after()
            return False
        try:
            frame = encode_frame(message)
        except BridgeProtocolError:
            log.exception("failed to encode bridge message")
            if close_after:
                self._register_close_after_stop_event(stop_event)
                self._finish_close_after()
            return False
        if close_after and (event_name is not None or is_archive or is_archive_control):
            self._register_close_after_stop_event(stop_event)
            self._finish_close_after()
            return False
        if not close_after and self._close_after_requested.is_set():
            return False
        if event_name == EventName.METER.value:
            with self._meter_lock:
                if self._stop.is_set() or self._close_after_requested.is_set():
                    return False
                self._meter_received += 1
                payload = message.get("payload")
                if isinstance(payload, Mapping):
                    self._meter_max_mic = max(
                        self._meter_max_mic, self._nonzero_level(payload.get("mic"))
                    )
                    self._meter_max_system = max(
                        self._meter_max_system,
                        self._nonzero_level(payload.get("system")),
                    )
                if self._pending_meter is not None:
                    self._meter_coalesced += 1
                    self.dropped += 1
                self._pending_meter = frame
            self._log_meter_stats()
            return True
        if is_archive_control:
            if self._close_after_requested.is_set():
                return False
            try:
                self.archive_control_queue.put_nowait(frame)
                return True
            except Full:
                return False
        if is_archive:
            if self._close_after_requested.is_set():
                return False
            try:
                # Dedicated bounded archive queue: archive traffic never
                # evicts capture frames.
                self.archive_queue.put_nowait(frame)
                return True
            except Full:
                return False
        processing_step = self._processing_step(message, event_name)
        queue_failed = False
        stop_won = False
        duplicate_terminal = False
        with self._outbound_lock:
            if self._stop.is_set():
                stop_won = close_after
            elif self._close_after_requested.is_set():
                duplicate_terminal = close_after
            else:
                if close_after:
                    self._close_after_requested.set()
                    self._after_close_stop_event = stop_event
                self._outbound_order += 1
                queued = _QueuedFrame(
                    frame,
                    self._outbound_order,
                    close_after=close_after,
                )
                if event_name == EventName.LIVE_SPEAKERS.value:
                    queued.live_speakers, queued.message = True, message
                if processing_step is not None:
                    if processing_step in self._pending_processing_steps:
                        with self._meter_lock:
                            self.dropped += 1
                    # This latest-state lane is bounded by the step-name set.
                    self._pending_processing_steps[processing_step] = queued
                    return True
                if event_name == EventName.STATE.value:
                    if self._pending_state_event is not None:
                        with self._meter_lock:
                            self.dropped += 1
                    self._pending_state_event = queued
                    return True
                try:
                    self.queue.put_nowait(queued)
                    return True
                except Full:
                    # Use the normal bounded queue policy for the final frame.
                    with contextlib.suppress(Empty):
                        self.queue.get_nowait()
                    with self._meter_lock:
                        self.dropped += 1
                    try:
                        self.queue.put_nowait(queued)
                        return True
                    except Full:
                        queue_failed = close_after
        if duplicate_terminal or stop_won:
            self._register_close_after_stop_event(stop_event)
        if stop_won or queue_failed:
            self._finish_close_after()
        return False

    def _register_close_after_stop_event(
        self, stop_event: threading.Event | None
    ) -> None:
        """Attach the server stop signal to this writer's terminal drain."""
        if stop_event is None:
            return
        with self._outbound_lock:
            if self._after_close_stop_event is None:
                self._after_close_stop_event = stop_event
            run_now = (
                self._stop.is_set() or self._after_close_stop_event is not stop_event
            )
        if run_now:
            stop_event.set()

    def _finish_close_after(self) -> None:
        """Wake the reader and request server stop after terminal output ends."""
        self._stop.set()
        with contextlib.suppress(OSError):
            self.conn.shutdown(socket.SHUT_RD)
        with self._outbound_lock:
            stop_event = self._after_close_stop_event
        if stop_event is not None:
            stop_event.set()

    def close(self) -> None:
        """Stop the writer without attempting to join its own thread."""
        with self._close_lock:
            drain_terminal = (
                self._close_after_requested.is_set() and not self._stop.is_set()
            )
            if not drain_terminal:
                with self._meter_lock:
                    self._stop.set()
                    if self._pending_meter is not None:
                        self._pending_meter = None
                        self._meter_shutdown_dropped += 1
                        self.dropped += 1
                with self._outbound_lock:
                    if (
                        self._pending_processing_steps
                        or self._pending_state_event is not None
                    ):
                        with self._meter_lock:
                            self.dropped += len(self._pending_processing_steps) + int(
                                self._pending_state_event is not None
                            )
                        self._pending_processing_steps.clear()
                        self._pending_state_event = None
            join_writer = self._thread.is_alive()
            if join_writer and not drain_terminal:
                with contextlib.suppress(Full):
                    self.queue.put_nowait(None)
                with contextlib.suppress(Full):
                    self.archive_queue.put_nowait(None)
        if join_writer and self._thread is not threading.current_thread():
            self._thread.join(timeout=WRITER_JOIN_TIMEOUT)
            if self._thread.is_alive():
                if drain_terminal:
                    self._finish_close_after()
                raise TimeoutError("bridge writer did not stop before the deadline")
        if drain_terminal and (
            not join_writer or self._thread is threading.current_thread()
        ):
            self._finish_close_after()
        self._log_meter_stats(force=True)

    def runs_on_current_thread(self) -> bool:
        """Return whether a caller is executing in this writer's thread."""
        return self._thread is threading.current_thread()

    def _run(self) -> None:
        try:
            self._write_loop()
        finally:
            if self._close_after_requested.is_set():
                self._finish_close_after()

    def _write_loop(self) -> None:
        nonmeter_frames_since_meter = 0
        queued_frame: _QueuedFrame | None = None
        while not self._stop.is_set():
            is_meter = False
            frame: bytes | None = None
            if nonmeter_frames_since_meter >= METER_SERVICE_INTERVAL:
                with self._meter_lock:
                    frame = self._pending_meter
                    self._pending_meter = None
                if frame is not None:
                    is_meter = True
                else:
                    nonmeter_frames_since_meter = 0
            if frame is None:
                if queued_frame is None:
                    try:
                        queued_frame = self.queue.get(timeout=0.05)
                    except Empty:
                        pass
                    else:
                        if queued_frame is None:
                            return
                        if not isinstance(queued_frame, _QueuedFrame):
                            queued_frame = _QueuedFrame(queued_frame, 0)
                processing_frame = self._take_processing_step_before(queued_frame)
                if processing_frame is not None:
                    frame = processing_frame
                elif queued_frame is not None:
                    frame = queued_frame
                    queued_frame = None
                else:
                    with self._meter_lock:
                        frame = self._pending_meter
                        self._pending_meter = None
                    if frame is not None:
                        is_meter = True
                    else:
                        try:
                            frame = self.archive_control_queue.get_nowait()
                        except Empty:
                            try:
                                frame = self.archive_queue.get(timeout=0.05)
                            except Empty:
                                continue
                        if frame is None:
                            return
            if frame is None:
                return
            if getattr(frame, "live_speakers", False):
                frame = self._live_speakers_frame(frame)
            try:
                self.conn.sendall(frame)
            except OSError:
                if is_meter:
                    with self._meter_lock:
                        self._meter_send_errors += 1
                self._stop.set()
                self._log_meter_stats(force=True)
                return
            if getattr(frame, "close_after", False):
                # Deliver the queued response before waking the reader. This
                # preserves wire order and prevents the server's stop path
                # from closing the connection ahead of the response.
                return
            if is_meter:
                with self._meter_lock:
                    self._meter_delivered += 1
                self._log_meter_stats()
                nonmeter_frames_since_meter = 0
            else:
                nonmeter_frames_since_meter += 1

    def _live_speakers_frame(self, frame: bytes) -> bytes:
        """The full frame, or its delta for a client that opted in."""
        encoder = self.live_speaker_deltas
        if encoder is None:
            return frame
        try:
            return encoder.encode(frame, getattr(frame, "message", None))
        except Exception:
            # Never let the delta path stop the writer. A full frame resets
            # the client's chain, and a fresh encoder sends full next.
            log.exception("live speaker delta failed; sending the full frame")
            self.live_speaker_deltas = DeltaEncoder()
            return bytes(frame)

    def _take_processing_step_before(
        self, queued_frame: _QueuedFrame | None
    ) -> _QueuedFrame | None:
        """Take the oldest latest-state snapshot before the FIFO head, if any."""
        with self._outbound_lock:
            if not self._pending_processing_steps and self._pending_state_event is None:
                return None
            processing = min(
                self._pending_processing_steps.items(),
                key=lambda item: item[1].order,
                default=None,
            )
            state_event = self._pending_state_event
            candidates = []
            if processing is not None:
                candidates.append(("processing", processing[0], processing[1]))
            if state_event is not None:
                candidates.append(("state", None, state_event))
            if not candidates:
                return None
            lane, step, pending = min(candidates, key=lambda item: item[2].order)
            if queued_frame is not None and pending.order >= queued_frame.order:
                return None
            if lane == "processing":
                assert step is not None
                del self._pending_processing_steps[step]
            else:
                self._pending_state_event = None
            return pending

    @staticmethod
    def _processing_step(
        message: Mapping[str, object], event_name: str | None
    ) -> ProcessingStepName | None:
        """Return a known step key for a processing-step event."""
        if event_name != EventName.PROCESSING_STEP.value:
            return None
        payload = message.get("payload")
        if not isinstance(payload, Mapping):
            return None
        step = payload.get("step")
        if not isinstance(step, str):
            return None
        try:
            return ProcessingStepName(step)
        except ValueError:
            return None

    def _log_meter_stats(self, *, force: bool = False) -> None:
        """Log aggregate numeric meter transport stats at most every 30 sec."""
        if not log.isEnabledFor(logging.DEBUG):
            return
        now = time.monotonic()
        with self._meter_lock:
            if not force and now - self._last_meter_log < 30.0:
                return
            snapshot = (
                self._meter_received,
                self._meter_delivered,
                self._meter_coalesced,
                self._meter_send_errors,
                self._meter_shutdown_dropped,
            )
            if snapshot == self._last_meter_snapshot:
                return
            self._last_meter_snapshot = snapshot
            self._last_meter_log = now
            pending = int(self._pending_meter is not None)
            max_mic = self._meter_max_mic
            max_system = self._meter_max_system
            self._meter_max_mic = 0.0
            self._meter_max_system = 0.0
        log.debug(
            "bridge meter transport received=%d delivered=%d coalesced=%d "
            "send_errors=%d shutdown_dropped=%d pending=%d "
            "max_mic_nonzero=%.6f max_system_nonzero=%.6f",
            *snapshot,
            pending,
            max_mic,
            max_system,
        )

    @staticmethod
    def _nonzero_level(value: object) -> float:
        """Return a finite positive level for aggregate diagnostics only."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        level = float(value)
        return level if math.isfinite(level) and level > 0 else 0.0
