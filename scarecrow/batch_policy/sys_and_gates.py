"""
Sys soft-drain plus the two binary near-silence gate helpers (sys ratio-based, mic abs-
energy-floor) shared by the force-flush/boundary call sites.
"""

from __future__ import annotations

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
    ) -> bool:
        """Shared drain_to_silence + speech-ratio-gate + submit tail for sys.

        Factored out of ``_soft_drain_sys`` (behavior-preserving — same
        body, unchanged) so ``drain_sys_before_teardown`` (A.2) can reuse
        the identical VAD policy without duplicating it. Assumes the caller
        has already confirmed the sys future slot is free (via
        ``_reap_source_future("sys")``) — this method does not check it.
        """
        cfg = self._bindings.cfg
        result = silence_drain(
            self._spans,
            sys_cap,
            silence_threshold=cfg.SYS_VAD_SILENCE_THRESHOLD,
            min_silence_ms=cfg.SYS_VAD_MIN_SILENCE_MS,
            max_buffer_seconds=cfg.SYS_VAD_MAX_BUFFER_SECONDS,
            min_buffer_seconds=cfg.SYS_VAD_MIN_BUFFER_SECONDS,
        )
        if result is None:
            return False
        audio, chunk_energies = result
        if len(audio) == 0:
            return False

        profile = self._gate_policy.profile(
            chunk_energies,
            threshold=cfg.SYS_VAD_SILENCE_THRESHOLD,
            minimum_ratio=cfg.SYS_VAD_MIN_SPEECH_RATIO,
        )
        if profile is not None and not profile.accepted:
            max_e = max(chunk_energies)
            log.debug(
                "Skipping low-speech sys buffer (%.0f%% < %.0f%%, "
                "%d chunks, max_rms=%.6f, floor=%.6f)",
                profile.speech_ratio * 100,
                cfg.SYS_VAD_MIN_SPEECH_RATIO * 100,
                len(chunk_energies),
                max_e,
                cfg.SYS_VAD_SILENCE_THRESHOLD * 0.5,
            )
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

        batch_elapsed = self._sys_batch_window_start
        self._sys_batch_window_start = elapsed
        self._submit_drain("sys", audio, batch_elapsed, allow_busy=allow_busy)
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

        Empty ``chunk_energies`` passes through unfiltered rather than
        suppressing or crashing — defensive only (a real capture always
        returns one energy per chunk; see ``drain_buffer_with_energies``),
        mirroring the ``if chunk_energies:`` no-op convention
        ``_drain_sys_gate_and_submit``/``_soft_drain_mic`` already use
        elsewhere in this file for the same "no gate data" case.
        """
        if len(audio) == 0:
            return None
        if not chunk_energies:
            return audio
        cfg = self._bindings.cfg
        profile = self._gate_policy.profile(
            chunk_energies,
            threshold=cfg.SYS_VAD_SILENCE_THRESHOLD,
            minimum_ratio=cfg.SYS_VAD_MIN_SPEECH_RATIO,
        )
        if profile is not None and not profile.accepted:
            self._sys_suppressed_count += 1
            log.debug(
                "Suppressing near-silence sys force-flush buffer "
                "(%.0f%% < %.0f%%, total suppressed=%d)",
                profile.speech_ratio * 100,
                cfg.SYS_VAD_MIN_SPEECH_RATIO * 100,
                self._sys_suppressed_count,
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

        self._drain_sys_gate_and_submit(sys_cap, elapsed)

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
