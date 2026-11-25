"""PortAudio microphone callback and in-memory capture buffering."""

from __future__ import annotations

import logging
import queue
import time

import numpy as np

from scarecrow.capture_gain import WriterQueueItem

log = logging.getLogger("scarecrow.recorder")


class RecorderCaptureMixin:
    """Own the fast microphone callback while the recorder owns its state."""

    def _callback(
        self,
        indata: np.ndarray,
        _frames: int,
        _time,
        status,
    ) -> None:
        """PortAudio callback — runs on a dedicated audio thread."""
        callback_entry_ns = time.monotonic_ns()
        callback_token = object()
        with self._progress_lock:
            self._callbacks_inflight[callback_token] = callback_entry_ns
        try:
            self._callback_inner(
                indata,
                _frames,
                _time,
                status,
                callback_entry_ns=callback_entry_ns,
            )
        except Exception:
            log.exception("Unexpected error in audio callback")
        finally:
            with self._progress_lock:
                self._callbacks_inflight.pop(callback_token, None)

    def _callback_inner(
        self, indata, _frames, _time, status, *, callback_entry_ns=None
    ):
        """Inner body of PortAudio callback, separated for safety-net wrapping."""
        now_ns = (
            callback_entry_ns
            if type(callback_entry_ns) is int and callback_entry_ns > 0
            else time.monotonic_ns()
        )  # shared host-clock stamp (MIC_STAMP_METHOD)
        now = now_ns / 1_000_000_000
        self._last_callback_time = now
        self._first_callback_received = True
        with self._progress_lock:
            if self._callback_count == 0:
                self._first_callback_at = now
            self._callback_count += 1
        if status:
            status_str = str(status).lower()
            if "input overflow" in status_str:
                self._input_overflows += 1
            else:
                warning_str = f"Audio device error: {status}"
                if warning_str != self._last_status_warning:
                    self._last_status_warning = warning_str
                    self._last_warning = warning_str
                    log.warning("sounddevice status: %s", status)

        with self._lock:
            if not self._recording:
                return
            if self._paused:
                silence = np.zeros_like(indata)
                ticket = (
                    self._clock.prepare(
                        len(silence), audible=False, observed_end_ns=now_ns
                    )
                    if self._clock
                    else None
                )
                queued = True
                try:
                    self._write_queue.put_nowait(
                        WriterQueueItem("silence", silence, ticket, gain=1.0)
                    )
                except queue.Full:
                    queued = False
                    self._write_extent_failed = True
                    self._disk_write_failed = True
                if ticket is not None and not queued:
                    ticket.clock.discard(ticket)
                self._peak_level = 0.0
            else:
                # Archive pre-gain samples; the STT buffer receives post-gain.
                raw = indata.copy()
                if raw.any():
                    self._last_signal_at = now
                level = float(getattr(self._cfg, "MIC_CALL_MODE_GAIN", 1.0))
                gain = self._cfg.MIC_GAIN * level
                if gain != 1.0:
                    data_copy = np.clip(
                        raw.astype(np.int32) * gain, -32768, 32767
                    ).astype(np.int16)
                else:
                    data_copy = raw
                ticket = (
                    self._clock.prepare(len(raw), audible=True, observed_end_ns=now_ns)
                    if self._clock
                    else None
                )
                queued = True
                try:
                    self._write_queue.put_nowait(
                        WriterQueueItem("audio", raw, ticket, gain=gain)
                    )
                except queue.Full:
                    queued = False
                    self._write_extent_failed = True
                    if not self._disk_write_failed:
                        self._disk_write_failed = True
                        self._last_warning = "Audio write queue full — disk too slow"
                        log.error("Write queue full, dropping audio frame")
                peak = float(np.abs(data_copy.astype(np.int32)).max()) / 32768.0
                self._peak_level = peak
                if peak > self._held_peak:
                    self._held_peak = peak
                rms = level * float(
                    np.sqrt(np.mean((raw.astype(np.float32) / 32768.0) ** 2))
                )
                self._floor_end_frame += len(raw)
                self._floor_history.append((self._floor_end_frame, rms))
                cutoff = self._floor_end_frame - self._floor_window
                while self._floor_history and self._floor_history[0][0] <= cutoff:
                    self._floor_history.popleft()
                self._buffer_chunk(
                    data_copy,
                    rms,
                    len(raw),
                    queued,
                    ticket,
                    callback_entry_ns=now_ns,
                )
