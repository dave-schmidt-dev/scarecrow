"""
Small standalone helpers used by EchoCancelledCapture: the stream resampler and the far-
frame sink holder.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Callable


class _StreamResampler:
    """Continuous linear resampler across arbitrary block boundaries.

    ``benchmarks/aec_spike``'s own ``_resample_linear`` treats each call as
    an independent ``[0, duration)`` timeline — correct for the spike's
    offline whole-file resamples, but applying it independently per
    callback-block here would reintroduce a phase discontinuity at every
    block boundary. This keeps one carry sample from the tail of the
    previous block plus a running absolute-sample counter so consecutive
    ``push()`` calls produce the same output a single linear resample of the
    whole concatenated stream would.
    """

    def __init__(self, src_sr: int, dst_sr: int) -> None:
        self._ratio = src_sr / dst_sr
        self._carry_sample: float | None = None  # last raw sample of prior block
        self._total_in = 0  # absolute count of samples fed so far (excl. carry)
        self._next_out_idx = 0  # next dst-rate sample index to emit

    def reset(self) -> None:
        """Discard resampler carry at an admitted source/policy boundary."""
        self._carry_sample = None
        self._total_in = self._next_out_idx = 0

    def push(self, block: np.ndarray) -> np.ndarray:
        """Feed one new block of src-rate float32 samples; return dst-rate audio."""
        if len(block) == 0:
            return np.zeros(0, dtype=np.float32)

        block64 = block.astype(np.float64)
        if self._carry_sample is None:
            xp = np.arange(
                self._total_in, self._total_in + len(block), dtype=np.float64
            )
            fp = block64
        else:
            xp = np.arange(
                self._total_in - 1, self._total_in + len(block), dtype=np.float64
            )
            fp = np.concatenate(([self._carry_sample], block64))

        last_abs = self._total_in + len(block) - 1
        max_out_idx = int(last_abs / self._ratio)
        if max_out_idx >= self._next_out_idx:
            out_idx = np.arange(self._next_out_idx, max_out_idx + 1)
            out = np.interp(out_idx * self._ratio, xp, fp).astype(np.float32)
            self._next_out_idx = max_out_idx + 1
        else:
            out = np.zeros(0, dtype=np.float32)

        self._carry_sample = float(block[-1])
        self._total_in += len(block)
        return out


class FarFrameSinkHolder:
    """Stable app-owned target for raw aggregate far frames.

    ``target`` stays a plain assignable attribute (the app swaps writers with
    a single ``holder.target = ...``), but reads/writes go through a lock so a
    rotation cannot interleave with a delivery already under way (AJ-1).

    Without that lock, a tee that has *read* ``target`` but not yet *called*
    it can be descheduled; the loop then swaps the holder and the rotation
    worker stops the outgoing capture (the T2b.1 post-swap ordering). When the
    tee resumes, the old capture's gate is shut, so the frame is refused — and
    the replacement never sees it either. The frame is simply gone. The
    capture-side fence in ``SystemAudioCapture`` cannot recover that case: it
    correctly rejects the frame, which is exactly the loss. Serializing the
    swap against delivery is the only thing that conserves it, so ``deliver``
    holds ``_lock`` across the sink call rather than copying the target out.
    """

    def __init__(self, *, required: bool = False, boundary=None) -> None:
        # Created first: the `target` property setter below needs it.
        self._lock = threading.Lock()
        self._target: Callable[[np.ndarray], None] | None = None
        self.required = required
        # None preserves ordinary aggregate PCM without source-clock claims.
        # Strict enforcement requires an explicitly supplied owner boundary.
        self.boundary = boundary

    @property
    def target(self) -> Callable[[np.ndarray], None] | None:
        """The sink the tee currently feeds, or None when there is none."""
        with self._lock:
            return self._target

    @target.setter
    def target(self, sink: Callable[[np.ndarray], None] | None) -> None:
        with self._lock:
            self._target = sink

    def deliver(self, far_block: np.ndarray) -> bool:
        """Hand ``far_block`` to the current sink; True if one took it.

        Deliberately a plain (non-reentrant) lock: no sink re-enters the
        holder, so "a swap cannot interleave with a delivery" is a property
        that holds by construction rather than by convention. Contention is
        confined to the instant of a rotation; the sink itself must not block
        (``SystemAudioCapture.ingest_frames`` is ``put_nowait``-only), so the
        audio callback never waits on a writer thread through this call.
        """
        with self._lock:
            target = self._target
            if target is None:
                return False
            if self.boundary is not None:
                _epoch, allowed = self.boundary.callback(far_block, target)
                return allowed
            target(far_block)
            return True


@dataclass(frozen=True)
class AECTerminalOutcome:
    """Source termination evidence; residuals have no invented timestamps."""

    callbacks_terminated: bool
    dsp_terminated: bool
    corpus_terminated: bool
    opens_terminated: bool = True
    stream_closed: bool = False
    aggregate_released: bool = False
    deadline_exceeded: bool = False
    near_residual_samples: int | None = None
    far_residual_samples: int | None = None
    errors: tuple[str, ...] = ()
    corpus_errors: tuple[str, ...] = ()
    corpus_archive_closed: bool | None = None
    startup_error: str | None = None

    @property
    def ok(self) -> bool:
        """True only when every owned producer/resource is proven released."""
        return (
            self.callbacks_terminated
            and self.opens_terminated
            and self.dsp_terminated
            and self.corpus_terminated
            and self.stream_closed
            and self.aggregate_released
            and not self.deadline_exceeded
            and not self.errors
        )


class AECTerminalError(RuntimeError):
    """A failed source terminal operation retaining its typed evidence."""

    def __init__(self, outcome: AECTerminalOutcome) -> None:
        self.outcome = outcome
        details = "; ".join(outcome.errors) or "termination deadline exceeded"
        super().__init__(f"AEC terminal failure: {details}")
