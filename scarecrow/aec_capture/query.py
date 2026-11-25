"""Unchanged cleaned-mic drain and liveness query surface."""

from __future__ import annotations

import time

import numpy as np

from .constants import STALENESS_THRESHOLD_SECONDS


class QueryMixin:
    """Duck-typed mic-slot queries independent of source lifecycle."""

    # -- duck-typed mic-slot surface ---------------------------------------

    def drain_buffer(self) -> np.ndarray | None:
        """Return accumulated cleaned-mic audio since the last drain.

        Float32 normalized to [-1, 1] at ``cfg.SAMPLE_RATE`` — same contract
        as ``AudioRecorder.drain_buffer``. ``None`` when empty, including
        the INV-4 dead-capture case (nothing was ever buffered).
        """
        return self._buffer.drain_buffer()

    def drain_buffer_with_energies(self) -> tuple[np.ndarray, list[float]] | None:
        """Flush everything buffered, returning ``(audio, chunk_energies)``.

        Same contract as ``AudioRecorder.drain_buffer_with_energies`` (A1.1):
        the force-flush call sites in ``BatchCoordinator`` (``pause_drain``
        Stage 2, both ``boundary_drain`` variants) call this on whichever
        object ``ScarecrowApp._stt_mic_source()`` returns, and that is this
        class whenever AEC is live. It was missing here until 2026-09-05
        (row 0t work): those sites raised ``AttributeError`` against a live
        AEC capture. ``None`` when empty.
        """
        return self._buffer.drain_buffer_with_energies()

    def drain_buffer_with_spans(self):
        """Flush-all drain paired atomically with its frozen source span map."""
        drain = self._buffer.drain_buffer_with_spans()
        support = self._support_archive
        return drain if support is None else support.resolve(drain)

    def drain_to_silence_with_spans(
        self,
        silence_threshold: float | None = None,
        min_silence_ms: int | None = None,
        max_buffer_seconds: float | None = None,
    ):
        """``drain_to_silence`` returning a ``SourceDrain`` (audio + span map)."""
        if silence_threshold is None:
            silence_threshold = self._cfg.VAD_SILENCE_THRESHOLD
        if min_silence_ms is None:
            min_silence_ms = self._cfg.VAD_MIN_SILENCE_MS
        if max_buffer_seconds is None:
            max_buffer_seconds = self._cfg.VAD_MAX_BUFFER_SECONDS
        drain = self._buffer.drain_to_silence_with_spans(
            silence_threshold, min_silence_ms, max_buffer_seconds
        )
        support = self._support_archive
        return drain if support is None else support.resolve(drain)

    def drain_to_silence(
        self,
        silence_threshold: float | None = None,
        min_silence_ms: int | None = None,
        max_buffer_seconds: float | None = None,
    ) -> tuple[np.ndarray, list[float]] | None:
        """Drain audio up to the most recent silence boundary.

        Same contract as ``AudioRecorder.drain_to_silence`` (defaults come
        from this capture's ``Config``); the scan itself is delegated to the
        shared ``ChunkBuffer`` (Stage C extraction).
        """
        if silence_threshold is None:
            silence_threshold = self._cfg.VAD_SILENCE_THRESHOLD
        if min_silence_ms is None:
            min_silence_ms = self._cfg.VAD_MIN_SILENCE_MS
        if max_buffer_seconds is None:
            max_buffer_seconds = self._cfg.VAD_MAX_BUFFER_SECONDS

        return self._buffer.drain_to_silence(
            silence_threshold, min_silence_ms, max_buffer_seconds
        )

    @property
    def buffer_seconds(self) -> float:
        return self._buffer.buffer_seconds

    @property
    def seconds_since_last_callback(self) -> float:
        """Seconds since the last audio callback. High = device/stream loss."""
        if self._last_callback_time == 0.0:
            return 0.0
        return time.monotonic() - self._last_callback_time

    @property
    def has_received_callback(self) -> bool:
        """True if at least one stream callback has arrived since (re)start.

        Mirrors ``AudioRecorder.has_received_callback``. Lets a caller
        distinguish "never warmed up yet" from "was alive, now dead" --
        ``seconds_since_last_callback`` reads 0.0 (not stale) the entire time
        this is False, which would otherwise mask an eternally-stuck cold
        start as indefinitely healthy.
        """
        return self._first_callback_received

    @property
    def first_callback_monotonic_ns(self) -> int | None:
        """Shared host-clock receipt stamp for this stream's first callback."""
        stamp = self._first_callback_monotonic_ns
        return stamp if type(stamp) is int and stamp > 0 else None

    @property
    def callback_silence_diagnostic(self) -> dict[str, int | bool]:
        """Exact zero counts from at most 100 callbacks after restart/resume."""
        return dict(self._callback_silence_diagnostic)

    @property
    def aggregate_uid(self) -> str | None:
        """UID of the live mic+tap aggregate, or None if none is open yet.

        Exposed so ``ScarecrowApp`` can exclude its OWN aggregate's UID from the
        device-topology staleness compare. Every rebuild mints a FRESH aggregate
        UID, so without this exclusion the app's own churn would read as an
        external device swap and loop the refresh forever (CR-1). Reads the live
        ``_handle`` first; before ``start()`` consumes it, falls back to the
        preset handle so the UID is queryable across the whole lifecycle.
        """
        if self._handle is not None:
            return self._handle.aggregate_uid
        if self._preset_handle is not None:
            return self._preset_handle.aggregate_uid
        return None

    @property
    def is_alive(self) -> bool:
        """Callback-fresh ∧ stream open ∧ APM healthy (aggregate + thread up)."""
        if getattr(self, "_resume_failed", False):
            return False
        if self._handle is None or self._stream is None:
            return False
        if self._processing_thread is None or not self._processing_thread.is_alive():
            return False
        return self.seconds_since_last_callback < STALENESS_THRESHOLD_SECONDS
