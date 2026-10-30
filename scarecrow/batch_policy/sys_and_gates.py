"""
Sys soft-drain plus the two binary near-silence gate helpers (sys ratio-based, mic abs-
energy-floor) shared by the force-flush/boundary call sites.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import numpy as np

from .policies import log
from .span_drain import silence_drain

if TYPE_CHECKING:
    from scarecrow.sys_audio import SystemAudioCapture


class _SysDrainGatesMixin:
    """
    Sys soft-drain plus the two binary near-silence gate helpers (sys ratio-based, mic
    abs-energy-floor) shared by the force-flush/boundary call sites.
    """

    _SYS_GATE_STATUS_INTERVAL_SECONDS = 60.0
    _SYS_GATE_STATUS_REASONS = frozenset({"stationary_noise", "low_speech_ratio"})

    def _ensure_sys_stage_counters(self) -> None:
        if not hasattr(self, "_sys_stage_counters"):
            self._sys_stage_counters = {
                "drained": 0,
                "gate_evaluated": 0,
                "gate_accepted": 0,
                "gate_rejected": 0,
                "submitted": 0,
                "submit_rejected": 0,
                "flush_suppressed": 0,
            }
            self._sys_rejection_reasons = {}
        if not hasattr(self, "_sys_last_gate_status_at"):
            self._sys_last_gate_status_at: float | None = None
        if not hasattr(self, "_sys_energy_snapshot_missing_logged"):
            self._sys_energy_snapshot_missing_logged = False

    def _surface_sys_gate_rejection(self, reason: str) -> None:
        """Rate-limit notices to above-floor speech-gate rejections."""
        if reason not in self._SYS_GATE_STATUS_REASONS:
            return
        on_status = self._bindings.on_status
        if on_status is None:
            return
        now = time.monotonic()
        last = self._sys_last_gate_status_at
        if last is not None and now - last < self._SYS_GATE_STATUS_INTERVAL_SECONDS:
            return
        self._sys_last_gate_status_at = now
        rejected = sum(
            self._sys_rejection_reasons.get(item, 0)
            for item in self._SYS_GATE_STATUS_REASONS
        )
        unit = "window" if rejected == 1 else "windows"
        on_status(
            f"System audio speech gate filtered {rejected} signal {unit}; "
            "check the system input if speech is missing."
        )

    @property
    def sys_stage_counters(self) -> dict[str, int]:
        """Content-free sys admission and pipeline stage counters."""
        self._ensure_sys_stage_counters()
        return dict(self._sys_stage_counters)

    @property
    def sys_rejection_reasons(self) -> dict[str, int]:
        """Content-free counts of sys gate rejection reasons."""
        self._ensure_sys_stage_counters()
        return dict(self._sys_rejection_reasons)

    def _soft_drain_sys(
        self,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
        *,
        allow_busy: bool = False,
    ) -> bool:
        """app.py origin: ``_sys_vad_transcribe`` (1628-1682), less the
        sys-active-timestamp bookkeeping and force-drain flag (retired —
        both were EchoFilter-era vestiges)."""
        if sys_cap is None or self._bindings.transcriber is None:
            return False
        if not self._reap_source_future("sys") and not allow_busy:
            return False
        return self._drain_sys_gate_and_submit(sys_cap, elapsed, allow_busy=allow_busy)

    def _drain_sys_gate_and_submit(
        self,
        sys_cap: SystemAudioCapture,
        elapsed: int,
        *,
        allow_busy: bool = False,
        refresh_compat: bool = False,
    ) -> bool:
        """Shared sys drain, gate and submit tail.

        Routine drains use the bounded noise-relative boundary and gate.
        Device refresh sets ``refresh_compat`` to preserve the prior PM-8
        boundary and ratio gate for valid energy metadata. Malformed energies
        and gain remain fail-closed. The caller has already checked the sys
        future slot; this method does not reap it.
        """
        self._ensure_sys_stage_counters()
        cfg = self._bindings.cfg
        if refresh_compat:
            threshold = getattr(cfg, "SYS_VAD_REFRESH_SILENCE_THRESHOLD", 0.010)
        else:
            snapshot_method = getattr(
                type(sys_cap), "transcription_energies_snapshot", None
            )
            if callable(snapshot_method):
                energies = snapshot_method(sys_cap)
            else:
                energies = None
                if not self._sys_energy_snapshot_missing_logged:
                    log.debug(
                        "System capture lacks an energy snapshot seam; "
                        "using the configured base silence threshold"
                    )
                    self._sys_energy_snapshot_missing_logged = True
            threshold = self._gate_policy.system_threshold(energies, cfg)
        result = silence_drain(
            self._spans,
            sys_cap,
            silence_threshold=threshold,
            min_silence_ms=cfg.SYS_VAD_MIN_SILENCE_MS,
            max_buffer_seconds=cfg.SYS_VAD_MAX_BUFFER_SECONDS,
            min_buffer_seconds=cfg.SYS_VAD_MIN_BUFFER_SECONDS,
        )
        if result is None:
            return False
        audio, chunk_energies = result
        if len(audio) == 0:
            return False

        self._sys_stage_counters["drained"] += 1
        self._sys_stage_counters["gate_evaluated"] += 1

        eval_result = self._gate_policy.system_profile(
            chunk_energies,
            cfg,
            threshold=threshold,
            gain=getattr(cfg, "SYS_GAIN", 1.0),
            refresh_compat=refresh_compat,
        )
        if not eval_result.accepted:
            self._sys_stage_counters["gate_rejected"] += 1
            reason = eval_result.rejection_reason or "low_speech"
            self._sys_rejection_reasons[reason] = (
                self._sys_rejection_reasons.get(reason, 0) + 1
            )
            log.debug(
                "Skipping low-speech sys buffer (%s, %d chunks, "
                "threshold=%.6f, stage_counters=%s)",
                reason,
                len(chunk_energies),
                threshold,
                dict(self._sys_stage_counters),
            )
            self._surface_sys_gate_rejection(reason)
            # The audio was destructively removed from the buffer; the next
            # accepted buffer must NOT inherit this suppressed window's start
            # as its timestamp.  Advance the window-start now so a later
            # accepted batch is stamped with the correct boundary.  Mirrors
            # the identical advance already present in _soft_drain_mic's
            # "Skipping low-speech buffer" branch (see batch_policy.py ~L554)
            # and in _mic_abs_floor_gate_helper's "audio is None" branch.
            self._sys_batch_window_start = elapsed
            self._mark_window_advance("sys", "low_speech")
            return True

        self._sys_stage_counters["gate_accepted"] += 1
        batch_elapsed = self._sys_batch_window_start
        self._sys_batch_window_start = elapsed
        if self._submit_drain("sys", audio, batch_elapsed, allow_busy=allow_busy):
            self._sys_stage_counters["submitted"] += 1
        else:
            self._sys_stage_counters["submit_rejected"] += 1
        return True

    def _sys_gate_helper(
        self, audio: np.ndarray, chunk_energies: list[float], elapsed: int
    ) -> np.ndarray | None:
        """Binary near-silence gate for the sys force-flush call sites.

        B1.3 (``cluster-2-vad-stt-hallucination-2026-07-31.md`` §1.3):
        sys has no low-floor tier and no pending-merge (unlike the mic
        side's ``_soft_drain_mic`` machinery), so this is a plain
        accept/suppress check — it reuses the exact same speech-ratio
        gate ``_drain_sys_gate_and_submit`` already applies to the soft
        (VAD-boundary) sys path, so a force-flushed near-silence buffer
        (pause/boundary/mute-adjacent) gets the same treatment a
        soft-drained one would, instead of always being force-submitted
        unfiltered as it was before this change.

        Returns *audio* unchanged if it should be submitted, or ``None``
        if it should be suppressed — callers must treat a ``None`` return
        exactly like ``drain_buffer()`` returning empty (no submit, no
        window-start advance).

        B1-confirmed INV-6 design: a VAD-gated near-silence buffer IS a
        dropped frame and must be surfaced, but AGGREGATE only, never
        per-drop (the observed ~89-buffer baseline would flood the status
        line). A suppression increments ``self._sys_suppressed_count`` and
        emits the running total via ``on_status`` once per suppression
        event — the aggregate is what makes repeated calls non-spammy,
        not a throttle on the calls themselves.

        Empty or malformed energy metadata fails closed. A real capture
        returns one energy per chunk; empty metadata cannot qualify audio.
        """
        if len(audio) == 0:
            return None
        self._ensure_sys_stage_counters()
        cfg = self._bindings.cfg
        eval_result = self._gate_policy.system_profile(
            chunk_energies,
            cfg,
            gain=getattr(cfg, "SYS_GAIN", 1.0),
        )
        self._sys_stage_counters["gate_evaluated"] += 1
        if not eval_result.accepted:
            self._sys_stage_counters["gate_rejected"] += 1
            self._sys_suppressed_count += 1
            self._sys_stage_counters["flush_suppressed"] += 1
            reason = eval_result.rejection_reason or "flush_suppressed"
            self._sys_rejection_reasons[reason] = (
                self._sys_rejection_reasons.get(reason, 0) + 1
            )
            log.debug(
                "Suppressing near-silence sys force-flush buffer "
                "(%s, total suppressed=%d, stage_counters=%s)",
                reason,
                self._sys_suppressed_count,
                dict(self._sys_stage_counters),
            )
            if self._bindings.on_status is not None:
                self._bindings.on_status(
                    f"Suppressed {self._sys_suppressed_count} near-silence "
                    "sys buffer(s)"
                )
            # The drain consumed this window even though no transcript was
            # admitted; do not stamp the next accepted buffer with its start.
            self._sys_batch_window_start = elapsed
            self._mark_window_advance("sys", "flush_suppressed")
            return None
        self._sys_stage_counters["gate_accepted"] += 1
        return audio

    def _mic_abs_floor_gate_helper(
        self,
        audio: np.ndarray,
        chunk_energies: list[float],
        *,
        preserve_below_floor: bool = False,
    ) -> np.ndarray | None:
        """Binary near-silence gate for the mic force-flush/boundary call sites.

        A1.3 (``cluster-2-vad-stt-hallucination-2026-07-31.md`` §1.4, mic
        mirror of B1.3's ``_sys_gate_helper`` above): unlike sys, mic
        already has a two-tier low-floor rescue/streak system (see
        ``_soft_drain_mic`` and ``_low_floor_pending_audio``/
        ``_low_floor_streak``/``_take_low_floor_pending`` below) — this is
        a THIRD, ADDITIONAL check layered on top, not a replacement. It
        never sees or touches the low-floor-pending accumulator; every
        call site runs it ONLY on the freshly drained increment, before
        that increment is merged with any pending streak (see each call
        site's comment).

        Compares the freshly drained buffer's MEAN aggregate chunk energy
        — ``sum(chunk_energies) / len(chunk_energies)`` — against
        ``Config.VAD_MIC_ABS_ENERGY_FLOOR``, deliberately MEAN rather than
        PEAK/max_e (unlike ``_sys_gate_helper``'s ratio-based check, and
        unlike the unused peak-style code this file used to have): A0.5a's
        energy-separability diagnostic (``scripts/fixtures/aec-corpus/
        A0.5a-energy-separability-verdict.md``) found per-buffer MEAN
        cleanly separates continuous AEC bleed from real quiet speech at
        production near-silence-buffer granularity (fixed-window control:
        bleed MEAN max 0.003716 vs speech MEAN min 0.001160, J=0.95, zero
        false positives at 95% speech retention), while PEAK leaks ~2% of
        bleed through at the same granularity.

        At the shipped default (``VAD_MIC_ABS_ENERGY_FLOOR`` = 0.002) this
        is an active gate: buffers whose MEAN energy is below 0.002 are
        suppressed as near-silence (A2.6). ``0.0`` is the disable override
        — a MEAN of non-negative RMS values is always >= 0.0, so
        ``mean_energy < 0.0`` can never be true. See the field's own
        docstring in config.py.

        Returns *audio* unchanged if it should be submitted, or ``None``
        if it should be suppressed. Because the input was already drained,
        callers advance the window start when there is no pending low-floor
        audio to submit; otherwise a later utterance inherits stale timing.

        B1-confirmed INV-6 design (mirrors ``_sys_gate_helper``): AGGREGATE
        surfacing only, never per-drop. A suppression increments
        ``self._mic_abs_floor_suppressed_count`` and emits the running
        total via ``on_status`` once per suppression event.

        Empty ``chunk_energies`` passes through unfiltered rather than
        suppressing or crashing — defensive only, same ``if
        chunk_energies:`` no-op convention used elsewhere in this file.
        """
        if len(audio) == 0:
            return None
        if not chunk_energies:
            return audio
        cfg = self._bindings.cfg
        mean_energy = sum(chunk_energies) / len(chunk_energies)
        if not self._gate_policy.absolute_floor_accepts(
            chunk_energies,
            cfg.VAD_MIC_ABS_ENERGY_FLOOR,
            preserve_below_floor=preserve_below_floor,
        ):
            self._mic_abs_floor_suppressed_count += 1
            log.debug(
                "Suppressing near-silence mic buffer via abs-floor gate "
                "(mean=%.6f < floor=%.6f, total suppressed=%d)",
                mean_energy,
                cfg.VAD_MIC_ABS_ENERGY_FLOOR,
                self._mic_abs_floor_suppressed_count,
            )
            if self._bindings.on_status is not None:
                self._bindings.on_status(
                    f"Suppressed {self._mic_abs_floor_suppressed_count} "
                    "near-silence mic buffer(s)"
                )
            # Every caller then advances the mic stamp, or submits a pending
            # streak whose own window mark _take_low_floor_pending restores.
            self._mark_window_advance("mic", "abs_floor")
            return None
        return audio

    def _drain_sys_before_teardown(
        self, sys_cap: SystemAudioCapture | None, elapsed: int
    ) -> None:
        """Drain + submit the sys VAD tail before the caller stops *sys_cap*.

        app.py origin: new call added to ``_sync_audio_devices_if_stale``
        (A.2, plan decision PM-2) — the ONE site that actually tears down
        sys capture, since ``devices.refresh_devices`` stops
        ``old_sys_capture`` moments after the worker thread carrying this
        drain's caller is dispatched off-loop.

        Task-gate finding (A.2): sys audio's raw PCM IS durably archived to
        disk regardless (``SystemAudioCapture``'s own writer thread mirrors
        ``AudioRecorder``'s — see ``audio_sys_seg{n}.wav``), so this is not
        about losing bytes. But sys's TRANSCRIPT reaches disk ONLY through
        this drain_to_silence -> speech-gate -> submit path — nothing ever
        re-transcribes the archival WAV. So skipping this drain before a
        sys-capture swap is a permanent, silent transcript loss (INV-6), not
        a merely-delayed one: the ``SystemAudioCapture`` instance holding
        the buffered chunks is discarded once ``refresh_devices`` returns,
        taking any un-drained ``_audio_chunks`` with it.

        Reuses ``_soft_drain_sys``'s exact drain-to-silence + speech-ratio
        gate (``_drain_sys_gate_and_submit`` — kept as-is, do not widen it),
        but diverges from ``_soft_drain_sys`` in the one respect that
        matters at a teardown boundary: ``_soft_drain_sys`` is a routine
        poll, so a busy sys slot just silently skips and retries next tick;
        here there is no next tick, so a busy slot instead surfaces the
        buffered duration via ``on_warning`` (INV-6) rather than losing it
        without a trace.

        MIC IS NOT TOUCHED here — sys-only by design (PM-2). The parked
        "2a-boundary-drain-parity" fix drained BOTH mic and sys at this same
        boundary and failed owner hardware Check 1 on 2026-07-18 (returning
        to Mac speakers produced duplicate speech on both channels),
        root-caused to the mic side. Sys is safe where mic was not because
        nothing else ever re-derives sys's transcript from its archival WAV
        — submitting sys's tail here cannot double-submit anything, unlike
        mic (see ``_switch_input_device``'s drain-and-discard, which stays
        deliberately unsubmitted for exactly that reason).
        """
        if sys_cap is None or self._bindings.transcriber is None:
            return

        if not self._reap_source_future("sys"):
            buffered = float(sys_cap.buffer_seconds)
            if buffered > 0:
                self._bindings.on_warning(
                    f"Dropped ~{buffered:.1f}s of system audio at device "
                    "refresh — transcription still running",
                    dedup_key="sys-drop-refresh",
                )
            return

        self._drain_sys_gate_and_submit(sys_cap, elapsed, refresh_compat=True)

        # INV-6 surfacing (A.2 follow-up, review 2026-07-31): the gate above
        # only submits up to a silence boundary (or the max-buffer cap).
        # ``drain_to_silence`` returns None — draining nothing — when there is
        # no >=SYS_VAD_MIN_SILENCE_MS silent run and the buffer is under the
        # cap, i.e. a continuous, above-threshold (speech-like) far-end
        # utterance still in progress; near-silence instead forms its own
        # boundary, gets drained, and is dropped by the speech-ratio gate,
        # leaving only a sub-floor residual. So whatever remains buffered at
        # or above SYS_VAD_MIN_BUFFER_SECONDS (the same floor drain_to_silence
        # itself will act on) is continuous in-progress speech about to die
        # silently when refresh_devices stops old_sys_capture — surface it
        # rather than swallow it (the exact INV-6 loss item 4 targets).
        #
        # This SURFACES only. RECOVERING the tail would require hard-draining
        # past the speech-ratio gate, which PM-8 forbids (do not widen the
        # gate) — that accept-vs-recover call is an owner decision pinned to
        # the D-a hardware session, not made here.
        residual = float(sys_cap.buffer_seconds)
        if residual >= self._bindings.cfg.SYS_VAD_MIN_BUFFER_SECONDS:
            self._bindings.on_warning(
                f"Dropped ~{residual:.1f}s of in-progress system audio at "
                "device refresh (no silence boundary to transcribe on)",
                dedup_key="sys-drop-refresh",
            )
