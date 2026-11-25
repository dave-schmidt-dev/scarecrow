"""Safe raw-to-AEC source handoff for transcription polling."""

from __future__ import annotations

from .primitives import log


class SttHandoffMixin:
    """Resolve callback-time ownership before the poll switches mic sources."""

    def _stt_source(self):
        """Resolve a source, deferring AEC until the raw prefix is submitted."""
        if self._stt_source_session is not self._session:
            self._stt_source_session = self._session
            self._stt_source_kind = None
            self._pending_raw_flush = False
            self._pending_raw_boundary_ns = None
            self._pending_raw_handoff_drain = None
            self._aec_handoff_boundary_ns = None
            self._aec_handoff_blocked_boundary_ns = None
            self._aec_handoff_blocked = False
            self._last_handoff_diagnostic = None
        aec = self._aec_capture
        ready = (
            aec is not None
            and bool(getattr(aec, "is_alive", False))
            and bool(getattr(aec, "has_received_callback", False))
        )
        boundary = self._system_boundary
        if boundary is not None and not boundary.reference_ready:
            ready = False
        if not ready:
            self._stt_source_kind = "raw"
            self._pending_raw_flush = False
            self._pending_raw_boundary_ns = None
            self._pending_raw_handoff_drain = None
            return self._audio_recorder

        callback_boundary_ns = getattr(aec, "first_callback_monotonic_ns", None)
        raw = self._audio_recorder
        relation = "empty"
        classify = getattr(raw, "buffer_callback_relation", None)
        valid_boundary = type(callback_boundary_ns) is int and callback_boundary_ns > 0
        if callable(classify) and valid_boundary:
            # Check callback admission before buffer size: a callback stamped
            # before AEC's first callback can be in flight but not buffered yet.
            relation = classify(callback_boundary_ns)
        else:
            raw_buffered = bool(raw is not None and getattr(raw, "buffer_seconds", 0.0))
            if raw_buffered:
                relation = "missing-raw-clock"
        if (
            self._aec_handoff_blocked
            and self._aec_handoff_blocked_boundary_ns == callback_boundary_ns
        ):
            self._stt_source_kind = "raw"
            return raw
        if self._pending_raw_flush or self._pending_raw_handoff_drain is not None:
            return raw
        if relation not in {"empty", "newer"} and (
            self._stt_source_kind is None
            or self._stt_source_kind == "raw"
            or (
                self._stt_source_kind == "aec"
                and callback_boundary_ns != self._aec_handoff_boundary_ns
            )
        ):
            self._pending_raw_flush = True
            self._pending_raw_boundary_ns = callback_boundary_ns
            return raw
        self._stt_source_kind = "aec"
        self._aec_handoff_boundary_ns = callback_boundary_ns
        return aec

    def _report_handoff_timing(self, boundary_ns: int | None, status: str) -> None:
        """Log bounded timing evidence without exposing audio or transcripts."""
        key = (boundary_ns or 0, status)
        if key == self._last_handoff_diagnostic:
            return
        self._last_handoff_diagnostic = key
        log.warning(
            "capture_handoff event=deferred boundary_ns=%s reason=%s; "
            "continuing with raw microphone",
            boundary_ns,
            status,
        )

    def _discard_raw_if_aec_alive(self):
        """Submit a proven raw prefix, then bound the mirrored raw buffer."""
        aec = self._aec_capture
        raw = self._audio_recorder
        if self._mic_muted:
            return
        if aec is None or raw is None:
            return

        if self._pending_raw_flush:
            if (
                not aec.is_alive
                or not aec.has_received_callback
                or (
                    self._system_boundary is not None
                    and not self._system_boundary.reference_ready
                )
            ):
                return
            boundary_ns = self._pending_raw_boundary_ns
            batch = self._batch
            if batch is None:
                return
            drain_method = getattr(raw, "drain_buffer_before_callback", None)
            if not callable(drain_method):
                self._report_handoff_timing(boundary_ns, "missing-raw-clock")
                self._aec_handoff_blocked_boundary_ns = boundary_ns
                self._aec_handoff_blocked = True
                self._pending_raw_flush = False
                self._pending_raw_boundary_ns = None
                self._stt_source_kind = "raw"
                return
            if self._pending_raw_handoff_drain is None:
                drain, status = drain_method(boundary_ns)
                if status == "inflight":
                    return
                if status != "proven":
                    self._report_handoff_timing(boundary_ns, status)
                    self._aec_handoff_blocked_boundary_ns = boundary_ns
                    self._aec_handoff_blocked = True
                    self._pending_raw_flush = False
                    self._pending_raw_boundary_ns = None
                    self._stt_source_kind = "raw"
                    return
                self._pending_raw_handoff_drain = drain
            drain = self._pending_raw_handoff_drain
            if drain is not None and len(drain.audio) > 0:
                accepted = batch.submit(
                    "mic",
                    drain.audio,
                    self._elapsed,
                    drain.span_map,
                    window_boundary=True,
                )
                if not accepted:
                    self._report_handoff_timing(boundary_ns, "submit-rejected")
                    # A rejected boundary is accounted by the batch policy.
                    # Release the one-shot handoff state so raw VAD can keep
                    # draining instead of retaining an unbounded backlog.
                    self._pending_raw_handoff_drain = None
                    self._pending_raw_flush = False
                    self._pending_raw_boundary_ns = None
                    self._aec_handoff_blocked_boundary_ns = boundary_ns
                    self._aec_handoff_blocked = True
                    self._stt_source_kind = "raw"
                    return
            self._pending_raw_handoff_drain = None
            self._pending_raw_flush = False
            self._pending_raw_boundary_ns = None
            self._aec_handoff_boundary_ns = boundary_ns
            self._aec_handoff_blocked_boundary_ns = None
            self._aec_handoff_blocked = False
            self._stt_source_kind = "aec"
            log.debug(
                "capture_handoff event=raw_prefix_submitted boundary_ns=%s samples=%d",
                boundary_ns,
                0 if drain is None else len(drain.audio),
            )
            return

        if (
            self._stt_source_kind != "aec"
            or not aec.is_alive
            or not aec.has_received_callback
            or (
                self._system_boundary is not None
                and not self._system_boundary.reference_ready
            )
        ):
            return
        boundary_ns = self._aec_handoff_boundary_ns
        discard = getattr(raw, "discard_buffer_after_callback", None)
        if not callable(discard):
            self._report_handoff_timing(boundary_ns, "missing-raw-clock")
            self._aec_handoff_blocked_boundary_ns = boundary_ns
            self._aec_handoff_blocked = True
            self._stt_source_kind = "raw"
            return
        discarded_frames, status = discard(boundary_ns)
        if status != "proven":
            self._report_handoff_timing(boundary_ns, status)
            self._aec_handoff_blocked_boundary_ns = boundary_ns
            self._aec_handoff_blocked = True
            self._stt_source_kind = "raw"
            return
        if discarded_frames:
            log.debug(
                "capture_handoff event=overlap_discarded boundary_ns=%s frames=%d",
                boundary_ns,
                discarded_frames,
            )
