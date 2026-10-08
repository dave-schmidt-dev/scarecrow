"""Writer-owned system archive effects."""

from __future__ import annotations

import logging
import queue
import time

import numpy as np

log = logging.getLogger("scarecrow.sys_audio")


def _is_soundfile_write_error(exc: Exception) -> bool:
    """Return whether SoundFile.write raised a known persistence error."""
    if isinstance(exc, (OSError, AssertionError)):
        return True
    import soundfile as sf

    soundfile_error = getattr(sf, "SoundFileError", None)
    return isinstance(soundfile_error, type) and isinstance(exc, soundfile_error)


class SystemAudioWriterMixin:
    """Drain system audio and close its file exactly once on the writer."""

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
                if item is None:
                    while True:
                        try:
                            remaining = self._write_queue.get_nowait()
                        except queue.Empty:
                            break
                        if remaining is not None:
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
        event = item[2] if len(item) == 3 else None
        failed_before = self._disk_write_failed
        self._write_chunk(item[1])
        if event is not None:
            with self._lock:
                event["state"] = (
                    "write_failed"
                    if self._disk_write_failed or failed_before
                    else "written"
                )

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
