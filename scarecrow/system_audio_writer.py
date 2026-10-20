"""Writer-owned system archive effects."""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field

import numpy as np

log = logging.getLogger("scarecrow.sys_audio")


def _is_soundfile_write_error(exc: Exception) -> bool:
    """Return whether SoundFile.write raised a known persistence error."""
    if isinstance(exc, (OSError, AssertionError)):
        return True
    import soundfile as sf

    soundfile_error = getattr(sf, "SoundFileError", None)
    return isinstance(soundfile_error, type) and isinstance(exc, soundfile_error)


@dataclass
class RoutingWriterOperation:
    """Owner-only FIFO barrier/context switch; callbacks never wait for it."""

    context: object
    previous: object
    current: object
    deadline: float
    done: threading.Event = field(default_factory=threading.Event)
    cursor: int | None = None
    error: Exception | None = None


class SystemAudioWriterMixin:
    """Drain system audio and close its file exactly once on the writer."""

    def routing_writer_barrier(self, *, current, deadline, context=None):
        """Drain prior writes and optionally commit an epoch on this same writer."""
        writer = self._writer_thread
        if (
            not self._recording
            or self._source_closing
            or writer is None
            or not writer.is_alive()
        ):
            raise RuntimeError("routing writer is inactive")
        boundary = self._routing_boundary
        if boundary is None or boundary.reference_ready:
            raise RuntimeError("routing writer must be fenced before transition")
        operation = RoutingWriterOperation(
            context, self._clock_context, current, deadline
        )
        remaining = max(0.0, deadline - time.monotonic())
        try:
            self._write_queue.put(operation, timeout=remaining)
        except queue.Full as exc:
            raise TimeoutError("routing writer barrier queue timed out") from exc
        if not operation.done.wait(max(0.0, deadline - time.monotonic())):
            raise TimeoutError("routing writer barrier timed out")
        if operation.error is not None:
            raise operation.error
        return operation.cursor

    def _routing_writer_operation(self, operation):
        from scarecrow.recorder_writer import measured_cursor
        from scarecrow.source_clock_feed import PassiveSourceClock

        def current():
            return (
                time.monotonic() < operation.deadline
                and self._recording
                and not self._source_closing
                and not self._disk_write_failed
                and self._clock_context is operation.previous
                and operation.current() is True
            )

        try:
            # Stop uses this same ownership condition before changing its gate.
            with self._source_condition:
                cursor = measured_cursor(self._sound_file)
                if cursor is None or not current():
                    raise RuntimeError("routing writer admission unavailable")
                if operation.context is not None:
                    if self._archive_registry is None:
                        raise RuntimeError("routing archive registry unavailable")
                    self._archive_registry.append_context(
                        operation.previous, operation.context, cursor, current=current
                    )
                    if not current():
                        raise RuntimeError("routing writer admission became stale")
                    self._clock_context = operation.context
                    # Same asset: keep its stamp method and archive anchors.
                    self._clock = (
                        self._clock.successor(operation.context)
                        if self._clock is not None
                        else PassiveSourceClock(operation.context)
                    )
                operation.cursor = cursor
        except Exception as exc:
            registry = self._archive_registry
            if registry is not None and registry.context_commit_failed(
                operation.previous
            ):
                self._disk_write_failed = True
            operation.error = exc
        finally:
            operation.done.set()

    def _writer_loop(self) -> None:
        """Drain accepted work; record physical closure without terminal promotion."""
        try:
            while True:
                if self._shutdown_requested.is_set():
                    try:
                        item = self._write_queue.get_nowait()
                    except queue.Empty:
                        break
                else:
                    item = self._write_queue.get()
                if isinstance(item, RoutingWriterOperation):
                    self._routing_writer_operation(item)
                    continue
                if item is None:
                    while True:
                        try:
                            remaining = self._write_queue.get_nowait()
                        except queue.Empty:
                            break
                        if isinstance(remaining, RoutingWriterOperation):
                            self._routing_writer_operation(remaining)
                        elif remaining is not None:
                            self._write_item(remaining)
                    break
                self._write_item(item)
        except Exception:
            self._writer_crashed = True
            self._disk_write_failed = True
            log.exception("Writer thread crashed")
        finally:
            if self._sound_file is not None:
                try:
                    self._sound_file.close()
                    if self._archive_registry is not None:
                        from scarecrow.recorder_writer import fsync_audio

                        fsync_audio(self._output_path)
                except Exception:
                    self._close_failed = True
                    self._disk_write_failed = True
                    log.exception("Failed to close sound file")
                else:
                    self._file_closed = True
            with self._lock:
                for event in self._placeholder_events:
                    if event["state"] == "queued":
                        event["state"] = "write_failed"
                    if event["state"] == "written" and (
                        self._close_failed or self._disk_write_failed
                    ):
                        event["state"] = "close_failed"

    def _write_item(self, item):
        event = item[2] if len(item) >= 3 else None
        ticket = item[3] if len(item) >= 4 else None
        from scarecrow.recorder_writer import measured_cursor

        before = measured_cursor(self._sound_file)
        failed_before = self._disk_write_failed
        self._write_chunk(item[1])
        after = measured_cursor(self._sound_file)
        measured = before is not None and after is not None and after >= before
        frames = after - before if measured else 0
        if after is not None:
            self._written_frames = after
        envelope = None
        if ticket is not None:
            ok = measured and frames == len(item[1]) and not self._disk_write_failed
            ticket.clock.acknowledge(ticket, before, frames, ok)
            envelope = ticket.clock.latest_ack
            if not ok:
                self._disk_write_failed = True
        if event is not None:
            with self._lock:
                event["state"] = (
                    "write_failed"
                    if self._disk_write_failed or failed_before
                    else "written"
                )
                if (
                    event["state"] == "written"
                    and envelope is not None
                    and "clock_epoch_id" in event
                ):
                    event["start_sample"] = envelope.archive_sample_start
                    index = self._placeholder_events.index(event)
                    previous = self._placeholder_events[index - 1] if index else None
                    if (
                        previous is not None
                        and all(
                            previous.get(key) == event.get(key)
                            for key in (
                                "clock_epoch_id",
                                "policy_epoch",
                                "source_id",
                                "state",
                            )
                        )
                        and (
                            previous["start_sample"] + previous["sample_count"]
                            == event["start_sample"]
                        )
                    ):
                        previous["sample_count"] += event["sample_count"]
                        self._placeholder_events.pop(index)

        return envelope

    def _write_chunk(self, data: np.ndarray) -> None:
        try:
            if self._sound_file is not None:
                self._sound_file.write(data)
                with self._progress_lock:
                    self._write_count += 1
                    self._last_write_at = time.monotonic()
        except Exception as exc:
            if not _is_soundfile_write_error(exc):
                raise
            if not self._disk_write_failed:
                self._disk_write_failed = True
                log.exception("Failed to write sys audio to file")
