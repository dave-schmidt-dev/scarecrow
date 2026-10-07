"""System audio capture — WAV recording + transcription buffer.

Captures system audio for archival (WAV) and exposes drain methods for
VAD-driven transcription, mirroring AudioRecorder's buffer interface.
Frames arrive from the single mic+tap aggregate through ``ingest_frames``.
"""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from scarecrow.audio_util import ChunkBuffer

if TYPE_CHECKING:
    import soundfile as sf


def _is_soundfile_write_error(exc: Exception) -> bool:
    """Return whether SoundFile.write raised a known persistence error."""
    if isinstance(exc, (OSError, AssertionError)):
        return True
    import soundfile as sf

    soundfile_error = getattr(sf, "SoundFileError", None)
    return isinstance(soundfile_error, type) and isinstance(exc, soundfile_error)


log = logging.getLogger(__name__)

# Upper bound on how long stop() waits for an ingestion that already passed the
# gate to finish (see _fence_ingestion). Ingestion does no disk I/O -- it is
# array math plus a put_nowait -- so a real wait is sub-millisecond; this is a
# liveness backstop against a pathologically stalled callback thread, not a
# budget. Exceeding it is logged, never raised: a delayed close is preferable
# to a wedged stop(), and the writer's own join timeout still applies after.
INGEST_FENCE_TIMEOUT_SECONDS = 2.0


class SystemAudioCapture:
    """Aggregate-fed system audio archive with STT buffering.

    The capture owns only the writer thread and durable file lifecycle. The
    mic+tap aggregate supplies mono frames through ``ingest_frames``.
    """

    def __init__(
        self,
        output_path: Path,
        *,
        sample_rate: int | None = None,
    ) -> None:
        """Create an aggregate-fed capture at the aggregate's sample rate."""
        self._output_path = output_path
        if sample_rate is None:
            raise ValueError("sample_rate is required for aggregate-fed capture")
        self._sample_rate = int(sample_rate)
        self._channels = 1

        self._sound_file: sf.SoundFile | None = None
        self._write_queue: queue.Queue[tuple[str, np.ndarray] | None] = queue.Queue(
            maxsize=600
        )
        self._writer_thread: threading.Thread | None = None
        self._shutdown_requested = threading.Event()
        self._lock = threading.Lock()
        self._recording = False
        self._paused = False
        # Legacy capture remains unqualified until an owner explicitly binds
        # a strict provenance fence; no source clock is inferred here.
        self._routing_boundary = None
        self._placeholder_events = []
        # In-flight ingestion fence (AJ-1). _ingest_inflight counts ingestions
        # that passed the _recording gate and have not finished; _ingest_idle
        # wraps self._lock (NOT a second lock -- nesting the two would
        # deadlock) so stop() can wait for that count to reach zero while
        # releasing the lock the stragglers themselves need.
        self._ingest_inflight: int = 0
        self._ingest_idle = threading.Condition(self._lock)
        self._held_peak: float = 0.0
        self._peak_decay: float = 0.15
        self._held_rms: float = 0.0
        self._rms_decay: float = 0.05
        self._gain: float = 1.0

        # Durable-close contract (INV-2: one owner closes; INV-1: no read until closed)
        self._writer_join_timeout: float = 5.0
        self._durable_close: bool = False
        self._close_failed: bool = False
        self._writer_crashed: bool = False
        self._incomplete_marker_path: Path | None = None
        self._disk_write_failed: bool = False
        self._frames_dropped: int = 0
        self._progress_lock = threading.Lock()
        self._progress_started_at = 0.0
        self._first_ingest_at = 0.0
        self._last_ingest_at = 0.0
        self._ingest_count = 0
        self._last_write_at = 0.0
        self._write_count = 0

        # Tee AEC tier-2 rebuild accounting. Far frames are intentionally not
        # buffered across an aggregate rebuild: the old AEC is being torn down
        # while the new stream opens, so this state records the archive hole
        # explicitly at this capture's sample rate instead.
        self._aec_gap_active = False
        self._aec_gap_id = 0
        self._aec_gap_started_at: float | None = None
        self._aec_gap_expected_frames = 0
        self._aec_gap_missed_frames = 0
        self._aec_gap_duration_seconds = 0.0
        self._aec_gap_events: list[dict[str, object]] = []

        self._stt_sample_rate: int = 16000
        # Shared transcription buffer — mono int16 chunks + pre-gain RMS.
        self._transcription_buffer = ChunkBuffer(
            self._sample_rate, self._stt_sample_rate, input_format="int16"
        )

    def start(self) -> None:
        """Start the writer and accept aggregate frames."""
        import soundfile as sf

        if self._recording:
            return

        if self._writer_thread is not None and self._writer_thread.is_alive():
            msg = "Cannot start system audio: previous writer thread is still alive"
            log.error(msg)
            raise RuntimeError(msg)
        self._writer_thread = None

        self._sound_file = sf.SoundFile(
            self._output_path,
            mode="w",
            samplerate=self._sample_rate,
            channels=self._channels,
            subtype="PCM_16",
        )

        # Reset durable-close flags for this recording run
        self._durable_close = False
        self._close_failed = False
        self._writer_crashed = False
        self._disk_write_failed = False
        self._frames_dropped = 0
        now = time.monotonic()
        with self._progress_lock:
            self._progress_started_at = now
            self._first_ingest_at = 0.0
            self._last_ingest_at = 0.0
            self._ingest_count = 0
            self._last_write_at = 0.0
            self._write_count = 0

        # Create incomplete marker — present means WAV has NOT been durably closed
        self._incomplete_marker_path = self._output_path.with_name(
            self._output_path.name + ".incomplete"
        )
        with contextlib.suppress(OSError):
            self._incomplete_marker_path.write_text(f"pid={os.getpid()}\n")

        while not self._write_queue.empty():
            try:
                self._write_queue.get_nowait()
            except queue.Empty:
                break
        self._shutdown_requested.clear()

        # Clear transcription buffer from any prior run.
        self._transcription_buffer.clear()

        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name="sys-wav-writer",
            daemon=True,
        )
        self._writer_thread.start()

        try:
            with self._lock:
                self._recording = True
                self._paused = False
        except Exception:
            # INV-4: failed start() must not leak the SoundFile fd or writer thread.
            with self._lock:
                self._recording = False
            # Signal the writer to drain + close the SoundFile it owns, then join it.
            if self._writer_thread is not None:
                self._bounded_writer_shutdown()
            raise

    def _bounded_writer_shutdown(self) -> None:
        """Request a bounded shutdown; drain later if the queue stays full."""
        if self._writer_thread is None:
            return

        # A blocked writer can leave no room for the sentinel. The writer will
        # still exit after draining the queue when it sees this request.
        self._shutdown_requested.set()

        if self._writer_thread.is_alive():
            with contextlib.suppress(queue.Full):
                self._write_queue.put_nowait(None)

        self._writer_thread.join(timeout=self._writer_join_timeout)
        if self._writer_thread.is_alive():
            log.error(
                "Writer thread did not exit within %.1fs; segment left incomplete",
                self._writer_join_timeout,
            )
            self._disk_write_failed = True
        else:
            self._writer_thread = None

        if self._writer_crashed:
            self._disk_write_failed = True

    def stop(self) -> Path:
        """Stop recording and durably drain the writer.

        NOTE: Does NOT clear the transcription buffer — shutdown code may still need
        to drain the transcription buffer after stopping the stream.

        The ingestion fence runs FIRST, before the writer is signalled: no
        frame may enter the queue after the sentinel, and no ingestion may
        still be running against this object once the writer starts draining.
        """
        self._fence_ingestion()

        if self._writer_thread is not None:
            self._bounded_writer_shutdown()

        return self._output_path

    @property
    def is_durably_closed(self) -> bool:
        """True iff the writer thread flushed and closed the WAV cleanly.

        Downstream (compress/diarize/summarize) MUST NOT read the WAV until
        this is True. False after stop() means the writer hung or the close
        failed — the segment is incomplete and must not be treated as final.
        """
        return self._durable_close

    def pause(self) -> None:
        """Pause ingestion without stopping the writer or closing the file."""
        with self._lock:
            self._paused = True

    def resume(self) -> None:
        """Resume ingestion after a prior pause."""
        with self._lock:
            self._paused = False
        now = time.monotonic()
        with self._progress_lock:
            self._progress_started_at = now
            self._first_ingest_at = 0.0
            self._last_ingest_at = 0.0
            self._ingest_count = 0
            self._last_write_at = 0.0
            self._write_count = 0

    @property
    def peak_level(self) -> float:
        """Held peak audio level, 0.0 to 1.0. Decays on each read."""
        with self._lock:
            level = self._held_peak
            self._held_peak = max(0.0, self._held_peak - self._peak_decay)
            return level

    @property
    def rms_level(self) -> float:
        """Held RMS audio level, 0.0 to 1.0. Decays on each read."""
        with self._lock:
            level = self._held_rms
            self._held_rms = max(0.0, self._held_rms - self._rms_decay)
            return level

    @property
    def is_recording(self) -> bool:
        """True while the capture is active, from start() until stop()."""
        return self._recording

    @property
    def disk_write_failed(self) -> bool:
        """True if a sys-audio disk write or SoundFile close failed, or the
        writer hung on stop()."""
        return self._disk_write_failed

    @property
    def frames_dropped(self) -> int:
        """Count of audio frames dropped because the writer queue was full."""
        return self._frames_dropped

    def begin_aec_gap(self) -> dict[str, object] | None:
        """Mark the start of a tee AEC tier-2 archive gap.

        The aggregate callback is absent while the AEC is rebuilt. We account
        for that interval rather than retaining frames from before the rebuild
        and replaying them into the new AEC timeline.
        """
        with self._lock:
            if self._aec_gap_active:
                log.warning(
                    "aec_gap start ignored while gap %d is active",
                    self._aec_gap_id,
                )
                return None
            self._aec_gap_active = True
            self._aec_gap_id += 1
            self._aec_gap_started_at = time.monotonic()
            event = {
                "type": "aec_gap",
                "phase": "start",
                "gap_id": self._aec_gap_id,
                "sample_rate": self._sample_rate,
                "expected_frames": 0,
                "missed_frames": 0,
                "gap_duration_seconds": 0.0,
            }
            self._aec_gap_events.append(event)
        log.info(
            "aec_gap phase=start gap_id=%d sample_rate=%d",
            event["gap_id"],
            event["sample_rate"],
        )
        return dict(event)

    def end_aec_gap(self, outcome: str) -> dict[str, object] | None:
        """Close an AEC gap and account for every expected far frame."""
        with self._lock:
            if not self._aec_gap_active or self._aec_gap_started_at is None:
                return None
            duration = max(0.0, time.monotonic() - self._aec_gap_started_at)
            expected_frames = None
            self._aec_gap_active = False
            self._aec_gap_started_at = None
            # No callback-count/source-clock proof exists during this gap.
            self._aec_gap_duration_seconds += duration
            event = {
                "type": "aec_gap",
                "phase": "end",
                "gap_id": self._aec_gap_id,
                "sample_rate": self._sample_rate,
                "expected_frames": None,
                "missed_frames": None,
                "start_sample": None,
                "end_sample": None,
                "gap_duration_seconds": duration,
                "outcome": outcome,
            }
            self._aec_gap_events.append(event)
        log.info(
            "aec_gap phase=end gap_id=%d outcome=%s duration=%.6fs "
            "sample_rate=%d expected_frames=%s missed_frames=%s",
            event["gap_id"],
            outcome,
            duration,
            event["sample_rate"],
            expected_frames,
            expected_frames,
        )
        return dict(event)

    @property
    def aec_gap_active(self) -> bool:
        """Whether a tee AEC tier-2 archive gap is currently open."""
        with self._lock:
            return self._aec_gap_active

    @property
    def aec_gap_expected_frames(self) -> int:
        """Cumulative expected far frames during accounted AEC gaps."""
        with self._lock:
            return self._aec_gap_expected_frames

    @property
    def aec_gap_missed_frames(self) -> int:
        """Cumulative far frames absent from the archive during AEC gaps."""
        with self._lock:
            return self._aec_gap_missed_frames

    @property
    def aec_gap_duration_seconds(self) -> float:
        """Cumulative duration of accounted AEC gaps."""
        with self._lock:
            return self._aec_gap_duration_seconds

    @property
    def aec_gap_events(self) -> tuple[dict[str, object], ...]:
        """Structured start/end markers for tests and session diagnostics."""
        with self._lock:
            return tuple(dict(event) for event in self._aec_gap_events)

    # -- Transcription buffer -------------------------------------------------

    def drain_buffer(self) -> np.ndarray | None:
        """Return accumulated audio since last drain, or None if empty.

        Audio is returned as float32 normalized to [-1, 1] at 16kHz.
        """
        return self._transcription_buffer.drain_buffer()

    def drain_buffer_with_energies(self) -> tuple[np.ndarray, list[float]] | None:
        """Flush-all drain, same as ``drain_buffer``, but also returns the
        per-chunk RMS energies that ``drain_buffer`` discards.

        Returns ``(audio, chunk_energies)`` — one energy value per input
        chunk, in order — or ``None`` if the buffer is empty. Audio is
        returned as float32 normalized to [-1, 1] at 16kHz, matching
        ``drain_buffer``.
        """
        return self._transcription_buffer.drain_buffer_with_energies()

    def drain_buffer_with_spans(self):
        """Flush-all drain paired atomically with its frozen source span map."""
        return self._transcription_buffer.drain_buffer_with_spans()

    def drain_to_silence_with_spans(
        self,
        silence_threshold: float = 0.01,
        min_silence_ms: int = 750,
        max_buffer_seconds: float = 30,
        min_buffer_seconds: float = 0.5,
    ):
        """``drain_to_silence`` returning a ``SourceDrain`` (audio + span map)."""
        return self._transcription_buffer.drain_to_silence_with_spans(
            silence_threshold,
            min_silence_ms,
            max_buffer_seconds,
            min_buffer_seconds,
        )

    def drain_to_silence(
        self,
        silence_threshold: float = 0.01,
        min_silence_ms: int = 750,
        max_buffer_seconds: float = 30,
        min_buffer_seconds: float = 0.5,
    ) -> tuple[np.ndarray, list[float]] | None:
        """Drain audio up to the most recent silence boundary.

        Returns ``(audio, chunk_energies)`` or ``None`` if too short.
        Thresholds are passed as params (not read from config) since
        sys audio may use different values than mic.
        """
        return self._transcription_buffer.drain_to_silence(
            silence_threshold,
            min_silence_ms,
            max_buffer_seconds,
            min_buffer_seconds,
        )

    @property
    def buffer_seconds(self) -> float:
        """Current buffer duration in seconds."""
        return self._transcription_buffer.buffer_seconds

    def bind_routing_boundary(self, boundary) -> None:
        """Bind the existing owner's admission fence, without a new PCM owner."""
        self._routing_boundary = boundary

    @property
    def placeholder_events(self):
        """Snapshot truthful queued/written/durably archived placeholder outcomes."""
        with self._lock:
            return tuple(dict(event) for event in self._placeholder_events)

    def ingest_placeholder(self, span) -> bool:
        """Queue proven-count archive-only silence; never enter STT or meters."""
        from dataclasses import asdict

        event = {"type": "routing_placeholder", **asdict(span), "state": "queued"}
        if span.sample_rate != self._sample_rate or not 0 < span.sample_count <= 262144:
            return False
        with self._lock:
            if not self._recording or len(self._placeholder_events) >= 600:
                return False
            self._placeholder_events.append(event)
            try:
                self._write_queue.put_nowait(
                    (
                        "routing_placeholder",
                        np.zeros(span.sample_count, dtype=np.int16),
                        event,
                    )
                )
            except queue.Full:
                event["state"] = "queue_failed"
                self._frames_dropped += 1
                return False
        return True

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

    def ingest_frames(self, mono_f32: np.ndarray) -> None:
        """Ingest mono aggregate frames without performing blocking I/O.

        ``mono_f32`` is the raw aggregate signal at ``self._sample_rate``.
        The archive receives pre-gain PCM16 mono samples; gain is applied only
        to the meters and transcription buffer.  The bounded writer handoff
        is deliberately ``put_nowait`` so an AEC callback never waits on disk.
        """
        boundary = self._routing_boundary
        if boundary is not None:
            with boundary.raw_admission() as allowed:
                if allowed:
                    self._ingest_authorized_frames(mono_f32)
                    return
            boundary.callback(
                np.asarray(mono_f32).reshape(-1), self._ingest_authorized_frames
            )
            return
        self._ingest_authorized_frames(mono_f32)

    def _ingest_authorized_frames(self, mono_f32):
        frames = np.asarray(mono_f32, dtype=np.float32).reshape(-1)
        if frames.size == 0:
            return
        raw = np.clip(frames * 32768.0, -32768.0, 32767.0).astype(np.int16)
        self._ingest_int16(raw)

    def _end_ingest(self) -> None:
        """Retire one in-flight ingestion and wake a waiting ``stop()``."""
        with self._ingest_idle:
            self._ingest_inflight -= 1
            if self._ingest_inflight <= 0:
                self._ingest_idle.notify_all()

    def _fence_ingestion(self) -> None:
        """Shut the ingest gate, then wait out ingestion already past it.

        Two distinct hazards, both of which the pre-fence shape missed:

        1. Taking ``self._lock`` only to set ``_recording = False`` does not
           fence an ingestion already past that check. It could enqueue after
           the sentinel ``stop()`` puts next -- stranding the frame behind a
           drain that has already ended -- or reach a ``SoundFile`` the writer
           has since closed. Fixed by ``_ingest_int16`` doing its check and its
           ``put_nowait`` in ONE hold: once this method wins the lock, no
           further frame can enter, and every frame that did enter is already
           ahead of the sentinel, which is only put after this returns.
        2. An ingestion past the gate may still be running its meter and
           buffer tail. The in-flight counter covers that, so ``stop()`` never
           begins draining while ingestion is still touching this object.

        Bounded by ``INGEST_FENCE_TIMEOUT_SECONDS`` -- ingestion performs no
        disk I/O, so this waits on the current frame, never on the writer
        thread (INV-3).
        """
        deadline = time.monotonic() + INGEST_FENCE_TIMEOUT_SECONDS
        with self._ingest_idle:
            self._recording = False
            while self._ingest_inflight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.error(
                        "Ingestion fence timed out with %d frame(s) in flight; "
                        "proceeding to drain the writer",
                        self._ingest_inflight,
                    )
                    break
                self._ingest_idle.wait(remaining)

    def _ingest_int16(self, raw: np.ndarray) -> None:
        """Queue mono PCM16 frames and update the transcription buffer."""
        archive_data = raw

        # The recording check and the queue hand-off must share one lock hold.
        # Checking ``_recording`` and releasing the lock before put_nowait()
        # lets stop() mark the capture closed, drain the queue, and close the
        # SoundFile while this callback is still about to enqueue a frame.
        # Queue.put_nowait() is bounded and does not perform disk I/O, so this
        # short critical section is non-blocking in the common callback path;
        # stop() can only wait for the current hand-off, never for the writer.
        with self._lock:
            if not self._recording:
                return
            # Counted while the gate is still held, so stop() can never read a
            # zero in-flight count for an ingestion that has already passed it.
            # The single lock hold above already guarantees no frame reaches a
            # closed SoundFile; this counter is what extends the fence over the
            # post-hand-off tail below (meters, transcription buffer), so
            # stop() returns with nothing still running against this object.
            self._ingest_inflight += 1
            paused = self._paused
            now = time.monotonic()
            with self._progress_lock:
                if self._ingest_count == 0:
                    self._first_ingest_at = now
                self._last_ingest_at = now
                self._ingest_count += 1
            if paused:
                archive_data = np.zeros_like(archive_data)
            # raw holds pre-gain audio and is written to disk so replaying the
            # archive produces the same signal levels as the live session.
            try:
                self._write_queue.put_nowait(
                    ("silence" if paused else "audio", archive_data)
                )
            except queue.Full:
                self._frames_dropped += 1

        try:
            if paused:
                return
            self._ingest_tail(raw)
        finally:
            self._end_ingest()

    def _ingest_tail(self, raw: np.ndarray) -> None:
        """Meter + transcription-buffer work that follows the writer hand-off.

        Split out of ``_ingest_int16`` only so the fenced region has a single
        ``try``/``finally`` around it -- no behaviour change. Runs OUTSIDE the
        hand-off lock hold: none of it may reach the writer.
        """
        # Apply gain to a separate copy used only for the transcription
        # buffer and peak meter.
        gain = self._gain
        if gain != 1.0:
            data_copy = np.clip(raw.astype(np.int32) * gain, -32768, 32767).astype(
                np.int16
            )
        else:
            data_copy = raw

        # Peak and RMS level across the post-gain mono signal.
        samples_i32 = data_copy.astype(np.int32)
        peak = float(np.abs(samples_i32).max()) / 32768.0
        rms = float(np.sqrt(np.mean(samples_i32.astype(np.float64) ** 2))) / 32768.0
        with self._lock:
            if peak > self._held_peak:
                self._held_peak = peak
            if rms > self._held_rms:
                self._held_rms = rms

        # RMS for VAD uses pre-gain audio so thresholds stay calibrated
        # regardless of gain setting (consistent with mic recorder).
        raw_mono = raw.reshape(-1)
        rms = float(np.sqrt(np.mean((raw_mono.astype(np.float32) / 32768.0) ** 2)))

        # The aggregate is mono, so no channel downmix is required.
        mono = data_copy.reshape(-1)

        self._transcription_buffer.append(mono, rms)

    def _writer_loop(self) -> None:
        """Dedicated thread: pulls audio from queue, writes to SoundFile."""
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
            # Writer is the SOLE owner of the SoundFile handle (INV-2).
            # A close exception is a disk-write/capture failure (INV-6), not
            # a clean completion — surface it the same way as a write error.
            closed_ok = True
            if self._sound_file is not None:
                try:
                    self._sound_file.close()
                except Exception:
                    closed_ok = False
                    self._close_failed = True
                    self._disk_write_failed = True
                    log.exception("Failed to close sound file")
                self._sound_file = None
            with self._lock:
                for event in self._placeholder_events:
                    # A writer crash leaves unwritten placeholders queued.
                    if event["state"] == "queued":
                        event["state"] = "write_failed"
                    if event["state"] == "written":
                        event["state"] = (
                            "durably_archived"
                            if closed_ok
                            and not self._writer_crashed
                            and not self._disk_write_failed
                            else "close_failed"
                        )
            if closed_ok and not self._writer_crashed:
                self._durable_close = True
                if self._incomplete_marker_path is not None:
                    with contextlib.suppress(OSError):
                        self._incomplete_marker_path.unlink()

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

    @property
    def capture_progress(self) -> dict[str, int | float | bool]:
        """Return lock-safe ingest and successful archive-write progress."""
        with self._progress_lock:
            return {
                "started_at": self._progress_started_at,
                "first_frame_at": self._first_ingest_at,
                "last_frame_at": self._last_ingest_at,
                "frame_count": self._ingest_count,
                "last_write_at": self._last_write_at,
                "write_count": self._write_count,
                "write_failed": self._disk_write_failed,
            }
