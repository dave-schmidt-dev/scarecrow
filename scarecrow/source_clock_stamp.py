"""Shared host-clock stamps for raw capture callbacks, and their archive anchors.

Both raw sources (mic ``audio*.wav`` and system ``audio_sys*.wav``) stamp each
callback with ``time.monotonic_ns()``, the one host clock both share. A stamp
is taken where the callback's samples are received and stands for the end of
that buffer, so the buffer's first frame is ``stamp - frames / rate``.

``HostClockChain`` turns noisy per-callback stamps into envelope bounds that
chain exactly (each callback starts where the previous one ended, at the
nominal sample rate) and re-anchors only when the observed stamps disagree
with the chain: a callback that re-anchors carries no bounds, so a frozen
span map never sees a time gap between neighbours. ``ArchiveAlignment``
watches the writer's acknowledgements and keeps the few
``(archive_frame, monotonic_ns)`` anchors needed to map every written frame
of one asset back to host time. Neither class performs I/O or takes a lock;
callers serialize them (the chain under the source clock's existing lock, the
alignment on the single writer thread).

PortAudio's ``time_info.inputBufferAdcTime`` is not used: its mapping to
``time.monotonic_ns()`` is not proven on this host, so the stamp is the
callback receipt time and the method says so.
"""

from __future__ import annotations

NS_PER_S = 1_000_000_000
# Mic: monotonic_ns at the PortAudio callback entry, minus frames / rate.
MIC_STAMP_METHOD = "callback_entry_minus_duration"
# System: monotonic_ns where the aggregate callback hands frames to Python
# ingestion (synchronously, inside that PortAudio callback), minus frames / rate.
SYS_STAMP_METHOD = "python_receipt_minus_duration"
STAMP_METHODS = (MIC_STAMP_METHOD, SYS_STAMP_METHOD)
HOST_CLOCK = "time.monotonic_ns"
# Chain/observation disagreement tolerated before the chain is re-anchored.
REANCHOR_TOLERANCE_NS = 10_000_000
# A single stamp this far after the chain means frames never reached Python
# (a source pause or loss): re-anchor at once rather than at the window end.
GAP_THRESHOLD_NS = 100_000_000
MAX_ANCHORS = 4096


class HostClockChain:
    """Chain callback bounds on the sample clock, corrected by host stamps.

    The chain's bounds for ``n`` frames after ``F`` frames since the anchor
    are ``anchor + floor(F * 1e9 / rate)`` to ``anchor + floor((F + n) * 1e9
    / rate)``, so consecutive callbacks share an exact endpoint and each
    duration is within 1 ns of ``n / rate``. Over each window of about one
    second of stamped audio the smallest residual (stamp minus chained end) is
    the best estimate of the chain's error, because scheduling only ever
    delays a stamp. A window whose smallest residual exceeds the tolerance
    re-anchors the chain by that amount.
    """

    __slots__ = (
        "_anchor_ns",
        "_frames",
        "_window_frames",
        "_window_min",
        "gap_ns",
        "max_residual_ns",
        "rate",
        "reanchors",
        "tolerance_ns",
        "window_frames",
    )

    def __init__(
        self,
        sample_rate: int,
        *,
        tolerance_ns: int = REANCHOR_TOLERANCE_NS,
        gap_ns: int = GAP_THRESHOLD_NS,
        window_frames: int | None = None,
    ) -> None:
        for name, value in (
            ("sample_rate", sample_rate),
            ("tolerance_ns", tolerance_ns),
            ("gap_ns", gap_ns),
        ):
            if type(value) is not int or value < 1:
                raise ValueError(f"invalid {name}")
        self.rate = sample_rate
        self.tolerance_ns = tolerance_ns
        self.gap_ns = max(gap_ns, tolerance_ns)
        self.window_frames = sample_rate if window_frames is None else window_frames
        if type(self.window_frames) is not int or self.window_frames < 1:
            raise ValueError("invalid window_frames")
        self.max_residual_ns = 0
        self.reanchors = 0
        self._anchor_ns: int | None = None
        self._frames = 0
        self._window_min: int | None = None
        self._window_frames = 0

    def _at(self, frames: int) -> int:
        return self._anchor_ns + frames * NS_PER_S // self.rate

    def _reanchor(self, start_ns: int) -> None:
        self._anchor_ns = start_ns
        self._frames = 0
        self._window_min = None
        self._window_frames = 0
        self.reanchors += 1

    def stamp(self, frames: int, observed_end_ns: int | None):
        """Return ``(start_ns, end_ns)`` for this callback, or None.

        Args:
            frames: Frames the callback delivered (positive).
            observed_end_ns: ``time.monotonic_ns()`` at receipt, or None when
                the caller has no stamp (the chain then advances nominally).

        Returns:
            Exact chained bounds, or None before the first stamp and for a
            callback that re-anchors the chain.
        """
        if self._anchor_ns is None:
            if observed_end_ns is None:
                return None
            start = observed_end_ns - frames * NS_PER_S // self.rate
            if start < 0:
                return None
            self._anchor_ns, self._frames = start, 0
        start = self._at(self._frames)
        self._frames += frames
        end = self._at(self._frames)
        if observed_end_ns is None:
            return start, end
        residual = observed_end_ns - end
        if residual > self.gap_ns:
            # Missing source frames, not jitter: excluded from the bound.
            self._reanchor(observed_end_ns)
            return None
        if abs(residual) > self.max_residual_ns:
            self.max_residual_ns = abs(residual)
        if self._window_min is None or residual < self._window_min:
            self._window_min = residual
        self._window_frames += frames
        if self._window_frames >= self.window_frames:
            shift = self._window_min
            self._window_min, self._window_frames = None, 0
            if abs(shift) > self.tolerance_ns and end + shift >= 0:
                self._reanchor(end + shift)
                return None
        return start, end


class ArchiveAlignment:
    """Writer-side anchors mapping one asset's archive frames to host time.

    A new anchor is kept whenever an acknowledged, stamped write does not
    continue the previous one in both archive frames and host time (first
    write, a dropped or failed write, a source pause, a chain re-anchor).
    Between anchors a frame maps at the nominal rate from the anchor before
    it. One instance spans every clock epoch of its asset.
    """

    __slots__ = (
        "_next",
        "anchors",
        "mapped_end_frame",
        "max_anchors",
        "max_residual_ns",
        "method",
        "sample_rate",
        "tolerance_ns",
        "truncated",
        "unknown_reason",
    )

    def __init__(
        self,
        method: str,
        sample_rate: int,
        *,
        tolerance_ns: int = REANCHOR_TOLERANCE_NS,
        max_anchors: int = MAX_ANCHORS,
    ) -> None:
        if method not in STAMP_METHODS:
            raise ValueError("invalid stamp method")
        if type(sample_rate) is not int or sample_rate < 1:
            raise ValueError("invalid sample_rate")
        self.method = method
        self.sample_rate = sample_rate
        self.tolerance_ns = tolerance_ns
        self.max_anchors = max_anchors
        self.max_residual_ns = 0
        self.anchors: list[tuple[int, int]] = []
        self.mapped_end_frame = 0
        self.truncated = False
        self.unknown_reason: str | None = None
        self._next: tuple[int, int] | None = None

    def observe(self, envelope, max_residual_ns: int = 0) -> None:
        """Record one writer acknowledgement (``ClockEnvelope``) in order."""
        if max_residual_ns > self.max_residual_ns:
            self.max_residual_ns = max_residual_ns
        start, count = envelope.archive_sample_start, envelope.sample_count
        begin, end = envelope.monotonic_start_ns, envelope.monotonic_end_ns
        if self.unknown_reason is not None or self.truncated:
            return
        if start is None or count is None or begin is None or end is None:
            self._next = None
            return
        if self._next != (start, begin):
            last = self.anchors[-1] if self.anchors else None
            if last is not None and (start < self.mapped_end_frame or begin <= last[1]):
                self.unknown_reason = "nonmonotonic archive acknowledgement"
                return
            if len(self.anchors) >= self.max_anchors:
                self.truncated = True
                return
            self.anchors.append((start, begin))
        self._next = (start + count, end)
        self.mapped_end_frame = start + count

    def snapshot(self, asset: dict) -> dict:
        """Return the detached v1 sidecar entry for ``asset`` (registry row)."""
        first = self.anchors[0] if self.anchors else None
        reason = self.unknown_reason
        if reason is None and first is None:
            reason = "no stamped write acknowledged"
        return {
            "audio_asset_id": asset["audio_asset_id"],
            "source": asset["source"],
            "segment_id": asset["segment_id"],
            "sample_rate": self.sample_rate,
            "written_frames": asset["written_frames"],
            "clock": HOST_CLOCK,
            "method": self.method,
            "monotonic_start_ns": first[1] if first and first[0] == 0 else None,
            "anchors": [list(anchor) for anchor in self.anchors],
            "mapped_end_frame": min(self.mapped_end_frame, asset["written_frames"]),
            "anchors_truncated": self.truncated,
            "reanchor_tolerance_ns": self.tolerance_ns,
            "max_residual_ns": self.max_residual_ns,
            "unknown_reason": reason,
        }
