"""Source-owned admission and once-only system archive terminal proof."""

from __future__ import annotations

import contextlib
import math
import os
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SystemAudioTerminalOutcome:
    """Independent facts observed at the admitted terminal boundary."""

    open_terminated: bool
    ingestion_terminated: bool
    writer_terminated: bool
    file_closed: bool
    archive_complete: bool
    inflight_ingestions: int
    dropped_frames: int
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """Whether every required effect has proven complete."""
        return (
            self.open_terminated
            and self.ingestion_terminated
            and self.writer_terminated
            and self.file_closed
            and self.archive_complete
            and not self.errors
        )


class SystemAudioTerminalError(RuntimeError):
    """A retained system-source failure carrying its frozen terminal proof."""

    def __init__(self, outcome: SystemAudioTerminalOutcome) -> None:
        self.outcome = outcome
        super().__init__(
            "system archive close is unproven: " + "; ".join(outcome.errors)
        )


class SystemAudioTerminalMixin:
    """Serialize source opens and preserve failed terminal ownership."""

    def start(self) -> None:
        """Admit one full file-open/writer-start operation before accepting PCM."""
        import soundfile as sf

        with self._source_condition:
            if self._terminal_error is not None:
                if (
                    self._archive_registry is not None
                    and self._archive_registry.can_retry_start(self._clock_context)
                    and self._sound_file is None
                    and (
                        self._writer_thread is None
                        or not self._writer_thread.is_alive()
                    )
                    and not self._ingest_inflight
                    and not self._open_inflight
                ):
                    self._terminal_error = None
                else:
                    raise self._terminal_error
            if self._terminal_running or self._open_inflight:
                raise RuntimeError("System audio source operation is already in flight")
            if self._recording:
                return
            if self._writer_thread is not None and self._writer_thread.is_alive():
                raise RuntimeError(
                    "Cannot start system audio: previous writer is alive"
                )
            self._open_inflight = True
            self._source_started = True
            self._source_closing = False
            self._terminal_outcome = None
            self._terminal_resources = ()
            self._open_error = None
            self._file_closed = False
            self._durable_close = False
            self._close_failed = False
            self._writer_crashed = False
            self._disk_write_failed = False
            self._frames_dropped = 0
            self._writer_thread = None
            self._shutdown_requested.clear()
        registered = False
        opened = False
        try:
            if self._archive_registry is not None:
                self._archive_registry.register(self._clock_context)
                registered = True
            self._incomplete_marker_path = self._output_path.with_name(
                self._output_path.name + ".incomplete"
            )
            self._incomplete_marker_path.write_text(f"pid={os.getpid()}\n")
            sound_file = sf.SoundFile(
                self._output_path,
                mode="w",
                samplerate=self._sample_rate,
                channels=self._channels,
                subtype="PCM_16",
            )
            opened = True
            with self._source_condition:
                self._sound_file = sound_file
                if self._terminal_error is not None:
                    # A late constructor must retain its returned handle. There
                    # is no authority to resolve a failed admitted terminal.
                    self._terminal_resources += (sound_file,)
                    raise self._terminal_error
            self._written_frames = 0
            now = time.monotonic()
            with self._progress_lock:
                self._progress_started_at = now
                self._first_ingest_at = self._last_ingest_at = 0.0
                self._ingest_count = self._write_count = 0
                self._last_write_at = 0.0
            while not self._write_queue.empty():
                try:
                    self._write_queue.get_nowait()
                except queue.Empty:
                    break
            self._transcription_buffer.clear()
            with self._source_condition:
                if self._terminal_error is not None:
                    raise self._terminal_error
                self._writer_thread = threading.Thread(
                    target=self._writer_loop, name="sys-wav-writer", daemon=True
                )
            self._writer_thread.start()
            with self._source_condition:
                if self._terminal_error is not None:
                    raise self._terminal_error
                if not self._source_closing:
                    with self._lock:
                        self._recording = True
                        self._paused = False
        except BaseException as error:
            if registered:
                try:
                    self._archive_registry.failed_start(
                        self._clock_context, opened=opened
                    )
                except Exception as metadata_error:
                    error.add_note(
                        f"Failed to persist archive start failure: {metadata_error!r}"
                    )
            with self._source_condition:
                if error is not self._terminal_error:
                    self._open_error = error
                self._recording = False
            raise
        finally:
            with self._source_condition:
                self._open_inflight = False
                if self._open_error is not None and self._terminal_error is None:
                    self._fail_terminal(f"source open failed: {self._open_error!r}")
                self._source_condition.notify_all()

    def _bounded_writer_shutdown(self, deadline: float) -> bool:
        """Signal the sole writer once and join within the remaining budget."""
        writer = self._writer_thread
        if writer is None:
            return True
        if writer.ident is None:
            return not writer.is_alive()
        remaining = deadline - time.monotonic()
        if remaining <= 0 and writer.is_alive():
            self._disk_write_failed = True
            return False
        self._shutdown_requested.set()
        if writer.is_alive():
            with contextlib.suppress(queue.Full):
                self._write_queue.put_nowait(None)
        if writer is not threading.current_thread():
            writer.join(timeout=max(0.0, deadline - time.monotonic()))
        if writer.is_alive():
            self._disk_write_failed = True
            return False
        return True

    def _observe_terminal(self, errors=()) -> SystemAudioTerminalOutcome:
        writer = self._writer_thread
        open_done = not self._open_inflight
        writer_done = open_done and (writer is None or not writer.is_alive())
        ingestion_done = self._ingest_inflight == 0
        complete = (
            open_done
            and self._open_error is None
            and ingestion_done
            and writer_done
            and self._file_closed
            and not self._disk_write_failed
            and not self._writer_crashed
            and not self._close_failed
            and self._frames_dropped == 0
            and self._write_queue.empty()
        )
        return SystemAudioTerminalOutcome(
            open_done,
            ingestion_done,
            writer_done,
            self._file_closed,
            complete,
            self._ingest_inflight,
            self._frames_dropped,
            tuple(errors),
        )

    def _fail_terminal(self, reason: str) -> SystemAudioTerminalError:
        """Freeze failure proof without releasing any admitted ownership."""
        with self._source_condition:
            if self._terminal_error is None:
                self._terminal_outcome = self._observe_terminal((reason,))
                self._terminal_error = SystemAudioTerminalError(self._terminal_outcome)
                self._terminal_resources = (
                    self._sound_file,
                    self._writer_thread,
                    self._write_queue,
                    self._transcription_buffer,
                    self._routing_boundary,
                    self._placeholder_events,
                )
                self._source_closing = True
                self._recording = False
                self._durable_close = False
            self._terminal_running = False
            self._source_condition.notify_all()
            return self._terminal_error

    def stop(self, *, deadline: float | None = None) -> Path:
        """Fence admitted opens/PCM and prove writer closure using one deadline.

        Failed proof retains exact resources and replays the same error. The
        transcription buffer and frozen source spans remain drainable.
        """
        if deadline is None:
            deadline = time.monotonic() + self._writer_join_timeout
        if not math.isfinite(deadline):
            raise ValueError("System audio stop deadline must be finite")
        with self._source_condition:
            while self._terminal_running:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise self._fail_terminal("concurrent terminal wait timed out")
                self._source_condition.wait(remaining)
            if self._terminal_error is not None:
                raise self._terminal_error
            if self._terminal_outcome is not None:
                return self._output_path
            self._terminal_running = True
            self._source_closing = True
            self._recording = False
            while self._open_inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise self._fail_terminal("source open remains in flight")
                self._source_condition.wait(remaining)
        if not self._fence_ingestion(deadline):
            raise self._fail_terminal("ingestion remains in flight")
        if self._open_error is not None:
            raise self._fail_terminal(f"source open failed: {self._open_error!r}")
        if not self._bounded_writer_shutdown(deadline):
            raise self._fail_terminal("writer remains in flight")
        with self._source_condition:
            if self._terminal_error is not None:
                raise self._terminal_error
            outcome = self._observe_terminal()
            if not outcome.ok:
                raise self._fail_terminal(
                    "writer/file closure or archive completeness failed"
                )
            try:
                if self._archive_registry is not None:
                    self._archive_registry.terminal(
                        self._clock_context,
                        self._written_frames,
                        True,
                        alignment=self._clock.alignment if self._clock else None,
                    )
                if self._incomplete_marker_path is not None:
                    self._incomplete_marker_path.unlink(missing_ok=True)
            except OSError as error:
                raise self._fail_terminal(
                    f"incomplete marker removal failed: {error!r}"
                ) from error
            self._terminal_outcome = outcome
            self._durable_close = self._source_started
            self._writer_thread = None
            self._sound_file = None
            for event in self._placeholder_events:
                if event["state"] == "written":
                    event["state"] = "durably_archived"
            self._terminal_running = False
            self._source_condition.notify_all()
        return self._output_path

    @property
    def terminal_outcome(self) -> SystemAudioTerminalOutcome | None:
        """Frozen source proof, never promoted by late worker completion."""
        with self._source_condition:
            return self._terminal_outcome

    @property
    def is_durably_closed(self) -> bool:
        """Whether the admitted terminal proved archive completeness and closure."""
        return self._durable_close
