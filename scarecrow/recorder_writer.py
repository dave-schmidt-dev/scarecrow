"""Writer-owned microphone effects and measured frame acknowledgements."""

from __future__ import annotations

import contextlib
import logging
import numbers
import queue
import time

from scarecrow.atomic_io import full_fsync


def measured_cursor(sink):
    """Return a physical integral frame cursor, or unknown; never infer it."""
    try:
        value = sink.tell()
        return (
            int(value)
            if isinstance(value, numbers.Integral)
            and not isinstance(value, bool)
            and value >= 0
            else None
        )
    except Exception:
        return None


def fsync_audio(path):
    """Sync a closed archive; failure must retain incomplete status."""
    with open(path, "rb") as handle:
        # Once per archive at close; persistence proof needs the drive cache flushed.
        full_fsync(handle.fileno())


class RecorderWriterMixin:
    """The sole microphone file owner, including close and persistence proof."""

    def _writer_loop(self):
        log = logging.getLogger(__name__)
        try:
            while True:
                if self._shutdown_requested.is_set():
                    try:
                        item = self._write_queue.get_nowait()
                    except queue.Empty:
                        break
                else:
                    item = self._write_queue.get()
                if item is None:
                    while True:
                        try:
                            remaining = self._write_queue.get_nowait()
                        except queue.Empty:
                            break
                        if remaining is not None:
                            self._write_item(remaining, log)
                    break
                self._write_item(item, log)
        except Exception:
            self._writer_crashed = self._disk_write_failed = True
            self._last_warning = (
                "Audio writer thread crashed — recording may be incomplete"
            )
            log.exception("Writer thread crashed")
        finally:
            closed_ok = True
            if self._sound_file is not None:
                try:
                    self._sound_file.close()
                    if self._archive_registry is not None:
                        fsync_audio(self._output_path)
                except Exception:
                    closed_ok = False
                    self._close_failed = self._disk_write_failed = True
                    log.exception("Failed to close/sync sound file")
                self._sound_file = None
            complete = closed_ok and not (
                self._writer_crashed or self._write_extent_failed
            )
            if (
                self._archive_registry is not None
                and not complete
                and not self._archive_terminal_published
            ):
                try:
                    self._archive_registry.terminal(
                        self._clock_context, self._written_frames, False
                    )
                    self._archive_terminal_published = True
                except Exception:
                    log.exception("Failed to retain incomplete archive state")
            if complete:
                self._durable_close = True
                if (
                    self._archive_registry is None
                    and self._incomplete_marker_path is not None
                ):
                    with contextlib.suppress(OSError):
                        self._incomplete_marker_path.unlink()

    def _write_item(self, item, log=None):
        self._write_chunk(
            item[1],
            log or logging.getLogger(__name__),
            item[2] if len(item) > 2 else None,
            gain=getattr(item, "gain", None),
        )

    def _write_chunk(self, data, log, ticket=None, gain=None):
        from scarecrow.system_audio_writer import _is_soundfile_write_error

        sink = self._sound_file
        before = measured_cursor(sink)
        error = None
        try:
            if sink is not None:
                sink.write(data)
        except Exception as exc:
            error = exc
        after = measured_cursor(sink)
        measured = before is not None and after is not None and after >= before
        frames = after - before if measured else 0
        ok = error is None and sink is not None and measured and frames == len(data)
        if after is not None:
            self._written_frames = after
        if ok and frames > 0 and getattr(self, "_gain_accumulator", None) is not None:
            self._gain_accumulator.record_frames(before, frames, gain)
        if ticket is not None:
            ticket.clock.acknowledge(ticket, before, frames, ok)
        elif self._clock is not None:
            self._clock.written(frames, ok, archive_start=before)
        if error is None and sink is not None:
            with self._progress_lock:
                self._write_count += 1
                self._last_write_at = time.monotonic()
        if error is not None or (self._clock is not None and not ok):
            first_failure = not self._disk_write_failed
            self._write_extent_failed = self._disk_write_failed = True
            self._last_warning = (
                "Audio file write failed — disk may be full"
                if error is not None
                else "Audio file write extent unmeasured"
            )
            if error is not None and first_failure:
                log.error(
                    "Audio file write failed",
                    exc_info=(type(error), error, error.__traceback__),
                )
        if error is not None and not _is_soundfile_write_error(error):
            raise error
