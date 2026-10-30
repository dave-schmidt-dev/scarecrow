"""System audio capture — WAV recording + transcription buffer.

Captures system audio for archival (WAV) and exposes drain methods for
VAD-driven transcription, mirroring AudioRecorder's buffer interface.
Frames arrive from the single mic+tap aggregate through ``ingest_frames``.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from scarecrow.audio_util import ChunkBuffer
from scarecrow.system_audio_ingestion import (
    INGEST_FENCE_TIMEOUT_SECONDS as INGEST_FENCE_TIMEOUT_SECONDS,
)
from scarecrow.system_audio_ingestion import SystemAudioIngestionMixin
from scarecrow.system_audio_terminal import SystemAudioTerminalMixin
from scarecrow.system_audio_writer import SystemAudioWriterMixin

if TYPE_CHECKING:
    import soundfile as sf


log = logging.getLogger(__name__)


class SystemAudioCapture(
    SystemAudioIngestionMixin, SystemAudioTerminalMixin, SystemAudioWriterMixin
):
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
        self._source_condition = threading.Condition()
        self._open_inflight = False
        self._open_error = None
        self._source_closing = False
        self._source_started = False
        self._terminal_running = False
        self._terminal_outcome = None
        self._terminal_error = None
        self._terminal_resources = ()
        self._file_closed = True
        self._lock = threading.Lock()
        self._recording = False
        self._paused = False
        # Legacy capture remains unqualified until an owner explicitly binds
        # a strict provenance fence; no source clock is inferred here.
        self._routing_boundary = None
        self._clock_context = self._clock = self._archive_registry = None
        self._written_frames = 0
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

    def transcription_energies_snapshot(self) -> tuple[float, ...]:
        """Return buffered RMS values without exposing or draining buffered PCM."""
        return self._transcription_buffer.energies_snapshot()

    def drain_buffer_with_spans(self):
        """Flush-all drain paired atomically with its frozen source span map."""
        drain = self._transcription_buffer.drain_buffer_with_spans()
        return self._clock.resolve(drain) if self._clock else drain

    def drain_to_silence_with_spans(
        self,
        silence_threshold: float = 0.002,
        min_silence_ms: int = 750,
        max_buffer_seconds: float = 30,
        min_buffer_seconds: float = 0.5,
    ):
        """``drain_to_silence`` returning a ``SourceDrain`` (audio + span map)."""
        drain = self._transcription_buffer.drain_to_silence_with_spans(
            silence_threshold,
            min_silence_ms,
            max_buffer_seconds,
            min_buffer_seconds,
        )
        return self._clock.resolve(drain) if self._clock else drain

    def drain_to_silence(
        self,
        silence_threshold: float = 0.002,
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

    def _write_item(self, item):
        """Complete staged STT only after this item's measured writer receipt."""
        staged = item[4] if len(item) > 4 else None
        try:
            envelope = super()._write_item(item)
        except BaseException:
            if staged is not None and self._routing_boundary is not None:
                self._routing_boundary.fail_intake("routing writer failed")
            raise
        if staged is None:
            if len(item) >= 4 and item[2] is not None and item[3] is not None:
                ack = envelope
                if ack is not None and item[3].clock.ledger.minted(ack):
                    with self._lock:
                        item[2]["start_sample"] = ack.archive_sample_start
            return
        raw, epoch, accepted_at = staged
        boundary, ticket = self._routing_boundary, item[3]
        if boundary is None:
            return
        if time.monotonic() - accepted_at > 2.0:
            boundary.fail_intake("routing staged write expired")
            return
        from scarecrow.source_span_buffer import SourceSpan

        boundary.release_written(
            ticket,
            envelope,
            epoch,
            lambda ack: self._ingest_tail(raw, SourceSpan((ack,))),
        )

    def bind_source_clock(self, context, registry=None):
        """Bind owner-held raw archive identity before admitting PCM."""
        from scarecrow.source_clock_feed import PassiveSourceClock
        from scarecrow.source_clock_stamp import SYS_STAMP_METHOD

        if self._recording:
            raise RuntimeError("cannot rebind an active source clock")
        self._clock_context = context
        self._clock = PassiveSourceClock(context, stamp_method=SYS_STAMP_METHOD)
        self._archive_registry = registry

    @property
    def source_clock_ack(self):
        """Exact latest ledger-minted acknowledgement, or no current proof."""
        return self._clock.latest_ack if self._clock else None

    @property
    def source_clock_ledger(self):
        """Owner ledger; minted acknowledgements retain runtime object identity."""
        return self._clock.ledger if self._clock else None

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

        if span.sample_rate != self._sample_rate or not 0 < span.sample_count <= 262144:
            return False
        return self._queue_routing_placeholder(
            span.sample_count, {"type": "routing_placeholder", **asdict(span)}
        )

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
