"""Audio capture — sounddevice InputStream writing to WAV via soundfile."""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from scarecrow import config
from scarecrow.audio_util import ChunkBuffer
from scarecrow.batch_policy.policies import BatchGatePolicy
from scarecrow.capture_gain import CaptureGainAccumulator, WriterQueueItem
from scarecrow.config import Config
from scarecrow.recorder_clock import RecorderSourceClockMixin
from scarecrow.recorder_stream import RecorderStreamClosure
from scarecrow.recorder_writer import RecorderWriterMixin

if TYPE_CHECKING:
    import sounddevice as sd
    import soundfile as sf


class AudioRecorder(
    RecorderSourceClockMixin, RecorderStreamClosure, RecorderWriterMixin
):
    """Records audio from microphone to WAV file.

    Also maintains an in-memory buffer of audio for VAD-based batch
    transcription. Call drain_buffer() or drain_to_silence() to get
    accumulated audio since the last drain.
    """

    def __init__(
        self,
        output_path: Path,
        sample_rate: int = config.config.RECORDING_SAMPLE_RATE,
        channels: int | None = None,
        *,
        device: int | None = None,
        cfg: Config | None = None,
    ) -> None:
        _cfg = cfg or config.config
        self._output_path = output_path
        self._sample_rate = sample_rate
        self._stt_sample_rate = _cfg.SAMPLE_RATE
        self._channels = channels if channels is not None else _cfg.CHANNELS
        self._device_id = device

        self._stream: sd.InputStream | None = None
        self._stream_error: Exception | None = None
        self._sound_file: sf.SoundFile | None = None

        self._recording = False
        self._paused = False
        self._lock = threading.Lock()

        # In-memory buffer for batch transcription — VAD-drain logic lives in
        # ChunkBuffer (Stage C extraction) so EchoCancelledCapture's
        # AEC-cleaned path (float32 @16k) shares it verbatim with this
        # class's raw int16 path instead of duplicating the silence scan.
        self._buffer = ChunkBuffer(
            self._sample_rate, self._stt_sample_rate, input_format="int16"
        )
        # End-frame positions bound the history even with variable callback sizes.
        self._floor_history: deque[tuple[int, float]] = deque()
        self._floor_end_frame = 0
        self._floor_window = int(sample_rate * _cfg.MIC_VAD_FLOOR_HISTORY_SECONDS)
        # Peak level for audio meter (updated in callback)
        self._peak_level: float = 0.0
        self._held_peak: float = 0.0
        self._peak_decay: float = 0.15  # decay per read

        # Disk-write and status warning state (polled by app.py)
        self._disk_write_failed: bool = False
        self._last_warning: str | None = None
        self._last_status_warning: str = ""
        # Overflows are counted, not warned once: the owner's monitor reports
        # the running total (capture_executor/capture_signals.py).
        self._input_overflows = 0

        # Durable-close contract (INV-2: one owner closes; INV-1: no read until closed)
        self._writer_join_timeout: float = 5.0
        self._durable_close: bool = False
        self._close_failed: bool = False
        self._writer_crashed: bool = False
        self._write_extent_failed = False
        self._archive_start_failed = self._archive_terminal_published = False
        self._incomplete_marker_path: Path | None = None

        # Writer thread: pulls audio from queue, writes to SoundFile
        self._write_queue: queue.Queue[tuple[str, np.ndarray] | None] = queue.Queue(
            maxsize=_cfg.WRITER_QUEUE_SIZE,
        )
        self._writer_thread: threading.Thread | None = None
        self._shutdown_requested = threading.Event()
        self._cfg = _cfg
        self._progress_lock = threading.Lock()
        self._progress_started_at = 0.0
        self._first_callback_at = 0.0
        self._callback_count = 0
        self._last_write_at = 0.0
        self._write_count = 0
        # Last callback with any non-zero sample. A restart needs no reset:
        # the silence check never looks earlier than the newest first frame.
        self._last_signal_at = 0.0
        # Heartbeat: track last callback time to detect device loss
        self._last_callback_time: float = 0.0
        self._first_callback_received: bool = False
        # Per-instance warm-up clock, stamped fresh in start()/restart_stream().
        # Mirrors SystemAudioCapture._start_monotonic / EchoCancelledCapture's
        # _aec_started_at — lets a watchdog give a just-(re)started stream its
        # own grace window instead of relying on seconds_since_last_callback,
        # which reads a masked 0.0 sentinel until the first real callback ever
        # arrives (see has_received_callback).
        self._start_monotonic: float = 0.0
        # Device change detection. _opened_device_id is the device we actually
        # opened; _default_at_open is the *system default* observed at open
        # time. The watchdog compares the current default against the latter so
        # an intentional off-default selection isn't mistaken for device loss.
        self._opened_device_id: int | None = None
        self._default_at_open: int | None = None
        # Passive source clock (None => legacy explicit-unknown spans).
        self._clock_context = None
        self._clock = None
        self._archive_registry = None
        self._written_frames = 0
        self._gain_accumulator = CaptureGainAccumulator()

    # -- backward-compat accessors ---------------------------------------
    # tests/test_recorder.py, tests/test_app_vad_events.py reach into these
    # directly (e.g. ``with recorder._buffer_lock: recorder._audio_chunks
    # .append(...)``) — kept as read-only properties over the ChunkBuffer's
    # own state so the Stage C extraction stays behavior-preserving without
    # editing those tests.

    @property
    def _audio_chunks(self) -> list[np.ndarray]:
        return self._buffer._chunks

    @property
    def _chunk_energies(self) -> list[float]:
        return self._buffer._energies

    @property
    def _buffer_lock(self) -> threading.Lock:
        return self._buffer._lock

    def _callback(
        self,
        indata: np.ndarray,
        _frames: int,
        _time,
        status,
    ) -> None:
        """PortAudio callback — runs on a dedicated audio thread."""
        try:
            self._callback_inner(indata, _frames, _time, status)
        except Exception:
            logging.getLogger(__name__).exception("Unexpected error in audio callback")

    def _callback_inner(self, indata, _frames, _time, status):
        """Inner body of PortAudio callback (separated for safety-net wrapping)."""
        now_ns = time.monotonic_ns()  # shared host-clock stamp (MIC_STAMP_METHOD)
        now = time.monotonic()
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
                    log = logging.getLogger(__name__)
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
                # raw: pre-gain copy of the PortAudio buffer view — written to
                # disk so replaying the FLAC produces the original signal level.
                raw = indata.copy()
                if raw.any():
                    self._last_signal_at = now
                # data_copy: post-gain audio for transcription and peak meter.
                # Call-mode make-up gain restores the device's normal level
                # (mic_call_mode.py), so it also feeds the VAD level below.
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
                        self._last_warning = (
                            "Audio write queue full \u2014 disk too slow"
                        )
                        logging.getLogger(__name__).error(
                            "Write queue full, dropping audio frame"
                        )
                # Track peak level for audio meter (post-gain so meter
                # reflects what Parakeet hears and responds to gain changes)
                peak = float(np.abs(data_copy.astype(np.int32)).max()) / 32768.0
                self._peak_level = peak
                if peak > self._held_peak:
                    self._held_peak = peak
                # RMS for VAD: pre-user-gain, at the device's normal level
                rms = level * float(
                    np.sqrt(np.mean((raw.astype(np.float32) / 32768.0) ** 2))
                )
                self._floor_end_frame += len(raw)
                self._floor_history.append((self._floor_end_frame, rms))
                cutoff = self._floor_end_frame - self._floor_window
                while self._floor_history and self._floor_history[0][0] <= cutoff:
                    self._floor_history.popleft()
                # Buffer for batch transcription (post-gain, as Parakeet hears)
                self._buffer_chunk(data_copy, rms, len(raw), queued, ticket)

    def start(self, *, paused: bool = False) -> None:
        """Opens sounddevice InputStream with callback, opens SoundFile for writing.

        Args:
            paused: Start already paused, so a callback that arrives before
                ``pause()`` writes silence instead of archiving speech. Used
                when a replacement recorder opens while muted or paused.
        """
        import sounddevice as sd
        import soundfile as sf

        self._check_stream_failure()
        if self._recording:
            return

        if self._writer_thread is not None and self._writer_thread.is_alive():
            # A prior writer may still be alive after a stop() that hit its
            # join timeout (see stop()'s still-alive branch below). It is the
            # SOLE owner of the SoundFile handle (INV-2) and still owns the
            # shared write queue, so spawning a second writer here would race
            # it on both. Give it one bounded chance to finish, then refuse
            # rather than start a second writer over a live one.
            self._writer_thread.join(timeout=self._writer_join_timeout)
            if self._writer_thread.is_alive():
                msg = (
                    "Cannot start recording: previous writer thread is "
                    "still alive (hung during teardown) — refusing to spawn "
                    "a second writer over the same queue/SoundFile"
                )
                logging.getLogger(__name__).error(msg)
                raise RuntimeError(msg)
            self._writer_thread = None

        if self._archive_registry is not None:
            self._archive_registry.register(self._clock_context)
        self._written_frames = 0
        self._gain_accumulator = CaptureGainAccumulator()
        self._archive_start_failed = self._archive_terminal_published = False

        try:
            self._sound_file = sf.SoundFile(
                self._output_path,
                mode="w",
                samplerate=self._sample_rate,
                channels=self._channels,
                subtype=self._cfg.SUBTYPE,
            )
        except Exception:
            if self._archive_registry is not None:
                self._archive_registry.failed_start(self._clock_context, opened=False)
                self._archive_start_failed = self._archive_terminal_published = True
            raise

        # Reset durable-close flags for this recording run
        self._durable_close = False
        self._close_failed = False
        self._writer_crashed = self._write_extent_failed = False

        # Create incomplete marker — present means WAV has NOT been durably closed
        self._incomplete_marker_path = self._output_path.with_name(
            self._output_path.name + ".incomplete"
        )
        with contextlib.suppress(OSError):
            self._incomplete_marker_path.write_text(f"pid={os.getpid()}\n")

        # Clear any stale queue items and start the writer thread
        while not self._write_queue.empty():
            try:
                self._write_queue.get_nowait()
            except queue.Empty:
                break
        self._shutdown_requested.clear()
        self._clock = self._new_source_clock()

        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name="wav-writer",
            daemon=True,
        )
        self._writer_thread.start()

        try:
            self._stream = sd.InputStream(
                samplerate=self._sample_rate,
                channels=self._channels,
                dtype="int16",
                callback=self._callback,
                device=self._device_id,
            )
            try:
                current_default = sd.default.device[0]
            except Exception:
                current_default = None
            self._opened_device_id = (
                self._device_id if self._device_id is not None else current_default
            )
            self._default_at_open = current_default

            with self._lock:
                self._floor_history.clear()
                self._floor_end_frame = 0
                self._recording = True
                self._paused = paused

            self._start_monotonic = time.monotonic()
            with self._progress_lock:
                self._progress_started_at = self._start_monotonic
                self._first_callback_at = 0.0
                self._callback_count = 0
                self._last_write_at = 0.0
                self._write_count = 0
            self._buffer.clear()
            self._stream.start()
        except Exception:
            # INV-4: failed start() must not leak the SoundFile fd or writer thread.
            with self._lock:
                self._recording = False
            self._close_stream()
            # Signal the writer to drain + close the SoundFile it owns, then join it.
            if self._writer_thread is not None:
                self._bounded_writer_shutdown()
            if self._archive_registry is not None:
                self._archive_registry.failed_start(self._clock_context, opened=True)
                self._archive_start_failed = self._archive_terminal_published = True
            raise

    def set_device(self, device_id: int) -> None:
        """Set the explicit input device before starting this recorder.

        Device-switch callers may need to rebind an unstarted recorder after
        PortAudio has rebuilt and renumbered its device table.
        """
        with self._lock:
            if self._recording:
                raise RuntimeError("Cannot change the device of an active recorder")
            self._device_id = device_id

    def drain_buffer(self) -> np.ndarray | None:
        """Return accumulated audio since last drain, or None if empty.

        Audio is returned as float32 normalized to [-1, 1] at 16kHz
        — ready for Parakeet with no resampling needed. Delegates to the
        shared ``ChunkBuffer`` (Stage C extraction).
        """
        return self._buffer.drain_buffer()

    def drain_buffer_with_energies(self) -> tuple[np.ndarray, list[float]] | None:
        """Flush-all drain, same as ``drain_buffer``, but also returns the
        per-chunk RMS energies that ``drain_buffer`` discards.

        Returns ``(audio, chunk_energies)`` — one energy value per input
        chunk, in order — or ``None`` if the buffer is empty. Audio matches
        ``drain_buffer``'s format/rate contract. Delegates to the shared
        ``ChunkBuffer`` (A1.1) — mirrors ``SystemAudioCapture``'s sibling
        method. Not a return-shape change to ``drain_buffer``; added (A1.3)
        so the mic abs-energy-floor gate (``BatchCoordinator.
        _mic_abs_floor_gate_helper``) has chunk energies to gate on at the
        call sites that previously used the plain ``drain_buffer()``
        (pause_drain Stage 2 / boundary_drain's two variants).
        """
        return self._buffer.drain_buffer_with_energies()

    def drain_buffer_with_spans(self):
        """Flush-all drain paired atomically with its frozen source span map."""
        return self._resolve_clock(self._buffer.drain_buffer_with_spans())

    def _room_silence_threshold(self) -> float:
        with self._lock:
            energies = [energy for _, energy in self._floor_history]
        return BatchGatePolicy.noise_relative_threshold(
            energies,
            self._cfg.VAD_SILENCE_THRESHOLD,
            self._cfg.MIC_VAD_MAX_THRESHOLD,
            self._cfg.MIC_VAD_NOISE_MULTIPLIER,
        )

    def drain_to_silence_with_spans(
        self,
        silence_threshold: float | None = None,
        min_silence_ms: int | None = None,
        max_buffer_seconds: float | None = None,
    ):
        """``drain_to_silence`` returning a ``SourceDrain`` (audio + span map)."""
        if silence_threshold is None:
            silence_threshold = self._room_silence_threshold()
        if min_silence_ms is None:
            min_silence_ms = self._cfg.VAD_MIN_SILENCE_MS
        if max_buffer_seconds is None:
            max_buffer_seconds = self._cfg.VAD_MAX_BUFFER_SECONDS
        return self._resolve_clock(
            self._buffer.drain_to_silence_with_spans(
                silence_threshold, min_silence_ms, max_buffer_seconds
            )
        )

    def drain_to_silence(
        self,
        silence_threshold: float | None = None,
        min_silence_ms: int | None = None,
        max_buffer_seconds: float | None = None,
    ) -> tuple[np.ndarray, list[float]] | None:
        """Drain audio up to the most recent silence boundary.

        Scans chunk energies from the end to find a run of consecutive
        silent blocks >= min_silence_ms. If found, drains up to the start
        of that silence. If no silence is found and the buffer exceeds
        max_buffer_seconds, does a hard drain of everything.

        Returns ``(audio, chunk_energies)`` where *chunk_energies* are the
        per-chunk RMS values for the drained audio, or ``None`` if the
        buffer is too short to act on. Threshold defaults come from this
        recorder's ``Config``; the scan itself is delegated to the shared
        ``ChunkBuffer`` (Stage C extraction) so ``EchoCancelledCapture``
        cannot drift from this behavior.
        """
        if silence_threshold is None:
            silence_threshold = self._room_silence_threshold()
        if min_silence_ms is None:
            min_silence_ms = self._cfg.VAD_MIN_SILENCE_MS
        if max_buffer_seconds is None:
            max_buffer_seconds = self._cfg.VAD_MAX_BUFFER_SECONDS

        return self._buffer.drain_to_silence(
            silence_threshold, min_silence_ms, max_buffer_seconds
        )

    @property
    def buffer_seconds(self) -> float:
        """Current buffer duration in seconds."""
        return self._buffer.buffer_seconds

    def pause(self) -> None:
        with self._lock:
            self._paused = True
        # Stop the stream to release the microphone
        if self._stream is not None:
            self._stream.stop()

    def resume(self) -> None:
        with self._lock:
            self._paused = False
        now = time.monotonic()
        self._start_monotonic = now
        self._first_callback_received = False
        self._last_callback_time = 0.0
        with self._progress_lock:
            self._progress_started_at = now
            self._first_callback_at = 0.0
            self._callback_count = 0
            self._last_write_at = 0.0
            self._write_count = 0
        # Restart the stream to re-acquire the microphone
        if self._stream is not None:
            self._stream.start()

    def _bounded_writer_shutdown(self, deadline: float | None = None) -> None:
        """Request a bounded shutdown; drain later if the queue stays full."""
        if self._writer_thread is None:
            return

        # The sentinel may not fit while a writer is blocked in SoundFile.write.
        # Once it resumes, an empty queue plus this event still ends the thread.
        self._shutdown_requested.set()

        if self._writer_thread.is_alive():
            # Wake an idle writer. A full queue is drained by the event path.
            with contextlib.suppress(queue.Full):
                self._write_queue.put_nowait(None)

        remaining = self._writer_join_timeout
        if deadline is not None:
            remaining = max(0.0, min(remaining, deadline - time.monotonic()))
        self._writer_thread.join(timeout=remaining)
        if self._writer_thread.is_alive():
            # Writer still draining — do NOT touch the SoundFile (INV-2).
            # The incomplete marker protects downstream reads (INV-1).
            self._disk_write_failed = True
            self._last_warning = "Recording did not close cleanly — disk too slow"
            logging.getLogger(__name__).error(
                "Writer thread did not exit within %.1fs; segment left incomplete",
                self._writer_join_timeout,
            )
        else:
            self._writer_thread = None

        if self._writer_crashed:
            self._disk_write_failed = True

    def stop(self, *, deadline: float | None = None) -> Path:
        with self._lock:
            self._recording = False

        error = self._close_stream()
        if self._writer_thread is not None:
            self._bounded_writer_shutdown(deadline)
        if self._archive_registry is not None and not self._archive_terminal_published:
            complete = (
                error is None
                and self._durable_close
                and not self._disk_write_failed
                and not self._archive_start_failed
            )
            try:
                self._archive_registry.terminal(
                    self._clock_context,
                    self._written_frames,
                    complete,
                    alignment=self._clock.alignment if self._clock else None,
                    capture_gain=self._gain_accumulator if complete else None,
                )
                self._archive_terminal_published = True
                if complete and self._incomplete_marker_path is not None:
                    self._incomplete_marker_path.unlink(missing_ok=True)
            except Exception:
                self._disk_write_failed = True
                raise
        if error is not None:
            raise error
        return self._output_path

    @property
    def disk_write_failed(self) -> bool:
        """True if a mic write/close failed or the writer hung on stop()."""
        return self._disk_write_failed

    @property
    def is_durably_closed(self) -> bool:
        """True iff the writer thread flushed and closed the WAV cleanly.

        Downstream MUST also honor archive completeness and incomplete markers;
        physical closure never clears sticky loss, timeout or failed-start proof.
        False after stop() means writer drain or durable file closure is unproven.
        """
        return self._durable_close

    @property
    def seconds_since_last_callback(self) -> float:
        """Seconds since the last audio callback. High = device loss."""
        if self._last_callback_time == 0.0:
            return 0.0
        return time.monotonic() - self._last_callback_time

    @property
    def has_received_callback(self) -> bool:
        """True if at least one audio callback has been received since start."""
        return self._first_callback_received

    @property
    def capture_progress(self) -> dict[str, int | float | bool]:
        """Return lock-safe callback and successful archive-write progress."""
        with self._progress_lock:
            return {
                "started_at": self._progress_started_at,
                "first_frame_at": self._first_callback_at,
                "last_frame_at": self._last_callback_time,
                "frame_count": self._callback_count,
                "last_write_at": self._last_write_at,
                "write_count": self._write_count,
                "write_failed": self._disk_write_failed,
                "last_signal_at": self._last_signal_at,
            }

    @property
    def drop_counts(self) -> dict[str, int]:
        """Audio PortAudio reported lost since this recorder was built."""
        return {"input_overflow": self._input_overflows}

    @property
    def is_stream_dead(self) -> bool:
        """True if the underlying PortAudio stream pointer is invalid.

        A ``sd._terminate()``/``sd._initialize()`` re-init — forced elsewhere
        in the process by aggregate discovery in ``audio_tap.py``
        on a device-cache miss (audio_tap.py) — silently kills every OTHER
        open ``sounddevice.InputStream`` in the process: the callback just
        stops, with no exception and no status. Probing ``.active`` on a
        stream killed this way raises ``sd.PortAudioError`` (``[PaErrorCode
        -9988] "Invalid stream pointer"``) immediately, unlike waiting for
        ``seconds_since_last_callback`` to cross the staleness threshold. A
        healthy stream — or one that's merely slow/still warming up —
        returns True/False from ``.active`` without raising, so this
        uniquely identifies the dead-pointer case.

        Returns:
            False if the stream was never started (``self._stream is None``)
            or ``.active`` answered without raising. True if ``.active``
            raised ``sd.PortAudioError``.
        """
        if self._stream is None:
            return False
        import sounddevice as sd

        try:
            _ = self._stream.active
        except sd.PortAudioError as exc:
            logging.getLogger(__name__).warning(
                "Raw mic stream pointer invalid (PortAudio reinit): %s", exc
            )
            return True
        return False

    @property
    def is_stream_active(self) -> bool:
        """True if the underlying PortAudio stream positively reports active.

        This is the complement of ``is_stream_dead`` (#34), not an
        alternative to it: ``is_stream_dead`` covers the INVALID-pointer
        case where ``.active`` RAISES ``sd.PortAudioError`` (killed by an
        external ``sd._terminate()``/``sd._initialize()`` reinit).
        This property covers the case ``is_stream_dead`` structurally
        cannot express — a stream whose pointer is still VALID
        (``.active`` answers without raising) but which has stopped
        delivering callbacks, e.g. a wedged/stalled device or driver
        stall (#37). Callers pair this with ``seconds_since_last_
        callback``/``has_received_callback`` to detect that cessation
        faster than waiting out the full device-loss staleness
        threshold. Pure read, no side effects.

        Returns:
            ``self._stream.active`` when the stream exists and answers
            without raising. False if the stream was never started
            (``self._stream is None``) or if ``.active`` raised
            ``sd.PortAudioError`` — that raise case is ``is_stream_dead``'s
            job to report, not this one's.
        """
        if self._stream is None:
            return False
        import sounddevice as sd

        try:
            return bool(self._stream.active)
        except sd.PortAudioError:
            return False

    @property
    def default_device_changed(self) -> bool:
        """True only if we are following the default and it has shifted.

        When an explicit device is pinned (``_device_id is not None``), a
        change to the *system* default is irrelevant — that device is monitored
        for loss via callback staleness, not via the default. Returning False
        here is what lets a hand-picked, off-default mic survive: comparing the
        current default against the opened device (the old behaviour) made every
        manual selection look "changed", so the device-loss watchdog reverted it
        to the default within one tick and the chosen mic never recorded.
        """
        if self._device_id is not None:
            return False
        if self._default_at_open is None:
            return False
        try:
            import sounddevice as sd

            return sd.default.device[0] != self._default_at_open
        except Exception:
            return False

    def restart_stream(self) -> None:
        """Close and reopen the audio stream.

        Reopens on the explicitly-selected device when one was pinned;
        otherwise follows the current system default. The default baseline is
        re-snapshotted so the watchdog compares against a fresh reference.
        """
        import sounddevice as sd

        self._check_stream_failure()
        error = self._close_stream()
        if error is not None:
            raise error

        stream = sd.InputStream(
            samplerate=self._sample_rate,
            channels=self._channels,
            dtype="int16",
            callback=self._callback,
            device=self._device_id,
        )
        # Assign BEFORE start(): if start() raises, self._stream must still
        # reference the constructed (if unstarted) stream so a subsequent
        # stop() actually closes it instead of leaking the PortAudio handle in
        # an orphaned local variable (INV-4 -- the same ordering rule used by
        # the aggregate-fed writer's lifecycle).
        self._stream = stream
        try:
            current_default = sd.default.device[0]
        except Exception:
            current_default = None
        self._opened_device_id = (
            self._device_id if self._device_id is not None else current_default
        )
        self._default_at_open = current_default
        self._first_callback_received = False
        self._start_monotonic = time.monotonic()
        with self._progress_lock:
            self._progress_started_at = self._start_monotonic
            self._first_callback_at = 0.0
            self._callback_count = 0
            self._last_write_at = 0.0
            self._write_count = 0
        stream.start()
        self._last_callback_time = time.monotonic()

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._recording

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def peak_level(self) -> float:
        """Held peak audio level, 0.0 to 1.0. Decays on each read."""
        with self._lock:
            level = self._held_peak
            self._held_peak = max(0.0, self._held_peak - self._peak_decay)
            return level
