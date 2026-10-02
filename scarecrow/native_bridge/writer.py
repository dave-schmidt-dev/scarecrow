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
)

from .framing import (
    METER_SERVICE_INTERVAL,
    WRITER_JOIN_TIMEOUT,
    BridgeProtocolError,
    encode_frame,
)
from .logging_setup import log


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
    ) -> bool:
        if self._stop.is_set():
            return False
        try:
            frame = encode_frame(message)
        except BridgeProtocolError:
            log.exception("failed to encode bridge message")
            return False
        if event_name == EventName.METER.value:
            with self._meter_lock:
                if self._stop.is_set():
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
            try:
                self.archive_control_queue.put_nowait(frame)
                return True
            except Full:
                return False
        if is_archive:
            try:
                # Dedicated bounded archive queue: archive traffic never
                # evicts capture frames.
                self.archive_queue.put_nowait(frame)
                return True
            except Full:
                return False
        try:
            self.queue.put_nowait(frame)
            return True
        except Full:
            # Preserve the existing bounded-queue policy for non-meter events.
            with contextlib.suppress(Empty):
                self.queue.get_nowait()
            with self._meter_lock:
                self.dropped += 1
            try:
                self.queue.put_nowait(frame)
                return True
            except Full:
                return False

    def close(self) -> None:
        """Stop the writer without attempting to join its own thread."""
        with self._close_lock:
            with self._meter_lock:
                self._stop.set()
                if self._pending_meter is not None:
                    self._pending_meter = None
                    self._meter_shutdown_dropped += 1
                    self.dropped += 1
            join_writer = self._thread.is_alive()
            if join_writer:
                with contextlib.suppress(Full):
                    self.queue.put_nowait(None)
                with contextlib.suppress(Full):
                    self.archive_queue.put_nowait(None)
        if join_writer and self._thread is not threading.current_thread():
            self._thread.join(timeout=WRITER_JOIN_TIMEOUT)
            if self._thread.is_alive():
                raise TimeoutError("bridge writer did not stop before the deadline")
        self._log_meter_stats(force=True)

    def runs_on_current_thread(self) -> bool:
        """Return whether a caller is executing in this writer's thread."""
        return self._thread is threading.current_thread()

    def _run(self) -> None:
        nonmeter_frames_since_meter = 0
        while not self._stop.is_set():
            is_meter = False
            frame = None
            if nonmeter_frames_since_meter >= METER_SERVICE_INTERVAL:
                with self._meter_lock:
                    frame = self._pending_meter
                    self._pending_meter = None
                if frame is not None:
                    is_meter = True
                else:
                    nonmeter_frames_since_meter = 0
            if frame is None:
                try:
                    frame = self.queue.get(timeout=0.05)
                except Empty:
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
            try:
                self.conn.sendall(frame)
            except OSError:
                if is_meter:
                    with self._meter_lock:
                        self._meter_send_errors += 1
                self._stop.set()
                self._log_meter_stats(force=True)
                return
            if is_meter:
                with self._meter_lock:
                    self._meter_delivered += 1
                self._log_meter_stats()
                nonmeter_frames_since_meter = 0
            else:
                nonmeter_frames_since_meter += 1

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
