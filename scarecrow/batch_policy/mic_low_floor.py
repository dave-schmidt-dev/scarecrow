"""
Mic soft-drain plus the low-floor rescue/streak accumulator it shares with every other
mic drain/flush site.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

from .policies import log
from .span_drain import silence_drain

if TYPE_CHECKING:
    from scarecrow.recorder import AudioRecorder


class _MicLowFloorMixin:
    """
    Mic soft-drain plus the low-floor rescue/streak accumulator it shares with every
    other mic drain/flush site.
    """

    def _soft_drain_mic(
        self,
        mic: AudioRecorder | None,
        elapsed: int,
        *,
        allow_busy: bool = False,
        preserve_below_floor: bool = False,
    ) -> bool:
        """app.py origin: ``_vad_transcribe`` (1568-1626), less the
        force-drain phase-lock and sys-active buffer-cap shrink (retired —
        both were EchoFilter-era vestiges; see ``VAD_MAX_BUFFER_SECONDS`` in
        config.py)."""
        if mic is None or self._bindings.transcriber is None:
            return False
        if not self._reap_source_future("mic") and not allow_busy:
            return False

        max_buf = self._bindings.cfg.VAD_MAX_BUFFER_SECONDS
        result = silence_drain(self._spans, mic, max_buffer_seconds=max_buf)
        if result is None:
            return False
        audio, chunk_energies = result
        if len(audio) == 0:
            return False
        drained_audio = audio

        # Speech-frame-ratio gate: skip if too few chunks have speech, except
        # for a short burst whose mean adjusted energy clears the same absolute
        # floor used by force drains. The owner replay measured a real utterance
        # at 9.5% speech frames / 0.00286 mean while playback-only drains stayed
        # below the 0.002 floor; the burst rescue preserves that separation.
        # Uses half the silence threshold to avoid filtering quiet-but-real
        # speech (peak at "norm" level ≈ RMS near the silence threshold).
        # Secondary low-floor check handles reduced-level audio environments
        # (e.g. Mac phone calls where mic RMS is well below VAD threshold).
        # The low-floor path requires a HIGHER speech ratio (2x) because
        # weak signals need more evidence of real speech to avoid sending
        # near-silence to Parakeet (which hallucinates on it).
        #
        # A single low-floor-qualifying drain is NOT trusted on its own
        # (BUG, live session 2026-07): continuous low-level noise/residual
        # bleed can clear this ratio-based gate on EVERY drain, which from
        # any one buffer's perspective is indistinguishable from genuine
        # quiet speech — a live --debug session showed this branch firing
        # on 100% of drains for an entire ~101s session while Parakeet
        # hallucinated filler tokens ("mm", "mhm", ...) on the admitted
        # near-silence. VAD_LOW_FLOOR_STREAK consecutive qualifying drains
        # are now required before the rescue actually submits. Audio is
        # accumulated (never discarded) across the streak in
        # ``self._low_floor_pending_audio`` — drain_to_silence() already
        # destructively removed it from the recorder's buffer, so silently
        # dropping it here would truncate the leading edge of any real
        # quiet utterance, not just delay it.
        cfg = self._bindings.cfg
        profile, low_ratio, high_energy_burst_rescue = (
            self._gate_policy.mic_low_floor_profile(chunk_energies, cfg)
        )
        if profile is not None:
            speech_ratio = profile.speech_ratio
            mean_energy = profile.mean_energy
            if not profile.accepted and not high_energy_burst_rescue:
                low_speech_ratio = cfg.VAD_MIN_SPEECH_RATIO * 2
                if low_ratio < low_speech_ratio:
                    self._log_mic_drain_diagnostics(
                        mic,
                        drained_audio,
                        chunk_energies,
                        gate_branch="suppressed",
                        window_elapsed=self._batch_window_start,
                    )
                    log.debug(
                        "Skipping low-speech buffer (%.0f%% < %.0f%%)",
                        speech_ratio * 100,
                        cfg.VAD_MIN_SPEECH_RATIO * 100,
                    )
                    # A genuine silence gap invalidates whatever was
                    # accumulating — same reasoning as the real-speech
                    # clear below, in reverse.
                    self._clear_low_floor_accumulator()
                    # This window was destructively drained and cannot be
                    # merged into a later batch, so advance its boundary.
                    self._batch_window_start = elapsed
                    self._mark_window_advance("mic", "low_speech")
                    return True

                pending_low_floor_streak = (
                    self._low_floor_streak + 1 < cfg.VAD_LOW_FLOOR_STREAK
                )
                # The drain completing the streak is its submit; the label and
                # window start join it to that submit's mic_stt_result.
                self._log_mic_drain_diagnostics(
                    mic,
                    drained_audio,
                    chunk_energies,
                    gate_branch=(
                        "pending_low_floor_streak"
                        if pending_low_floor_streak
                        else "submitted_streak_confirmed"
                    ),
                    window_elapsed=(
                        self._low_floor_pending_elapsed
                        if self._low_floor_streak
                        else self._batch_window_start
                    ),
                )
                if self._low_floor_streak == 0:
                    # First qualifying drain of a new streak: capture the
                    # window-start BEFORE it advances, mirroring
                    # batch_elapsed's role below — this is what the
                    # eventual submit (whenever the streak completes) will
                    # use as its window-start.
                    self._low_floor_pending_elapsed = self._batch_window_start
                    self._low_floor_pending_mark = self._window_marks.get("mic")
                self._batch_window_start = elapsed
                self._mark_window_advance("mic", "low_floor_pending")
                self._low_floor_pending_audio.append(audio)
                self._low_floor_streak += 1
                log.debug(
                    "Low-signal audio (primary=%.0f%%, low=%.0f%%) — "
                    "accumulating (streak %d/%d)",
                    speech_ratio * 100,
                    low_ratio * 100,
                    self._low_floor_streak,
                    cfg.VAD_LOW_FLOOR_STREAK,
                )
                if self._low_floor_streak >= cfg.VAD_LOW_FLOOR_STREAK:
                    streak = self._low_floor_streak
                    pending = self._take_low_floor_pending()
                    assert pending is not None  # streak >= 1 guarantees this
                    pending_audio, pending_elapsed = pending
                    log.debug(
                        "Low-floor streak confirmed (%d consecutive drains) "
                        "— submitting concatenated buffer",
                        streak,
                    )
                    self._submit_drain(
                        "mic", pending_audio, pending_elapsed, allow_busy=allow_busy
                    )
                return True
            if speech_ratio < cfg.VAD_MIN_SPEECH_RATIO:
                log.debug(
                    "Rescuing short high-energy mic burst "
                    "(speech=%.0f%%, mean=%.6f >= floor=%.6f)",
                    speech_ratio * 100,
                    mean_energy,
                    cfg.VAD_MIC_ABS_ENERGY_FLOOR,
                )

        # Primary gate passed, or chunk_energies was empty so no gate
        # applies at all. Consecutive drains are CONTIGUOUS in the
        # recorder's stream (drain_to_silence()/drain_buffer() only ever
        # return the tail left after the previous drain — see
        # audio_util.py), so an in-progress low-floor streak is the
        # genuine quiet leading edge of THIS SAME utterance, not unrelated
        # noise (bug-hunter review 2026-07-24, Finding 1b — a bare clear
        # here was silently dropping that leading edge, the exact harm
        # this design is supposed to avoid). Prepend it instead, and stamp
        # the submission with the streak's earlier window-start rather
        # than this drain's.
        #
        # A1.3: the abs-floor gate runs on THIS drain's own audio/
        # chunk_energies BEFORE the pending-streak merge below — it never
        # touches the pending streak itself (that machinery, above, is a
        # separate tier the gate does not replace). A suppression here
        # zeroes out just the fresh increment; the existing merge branches
        # already treat a None/empty `audio` correctly (pending-alone
        # submit, or no submit at all if nothing is pending either) — see
        # _mic_abs_floor_gate_helper's docstring.
        audio = self._mic_abs_floor_gate_helper(
            audio,
            chunk_energies,
            preserve_below_floor=preserve_below_floor,
        )
        submitted_gate = (
            "submitted_burst_rescue"
            if profile is not None and not profile.accepted
            else "submitted_primary"
        )
        pending = self._take_low_floor_pending()
        if pending is not None:
            pending_audio, pending_elapsed = pending
            self._log_mic_drain_diagnostics(
                mic,
                drained_audio,
                chunk_energies,
                gate_branch=submitted_gate,
                window_elapsed=pending_elapsed,
            )
            audio = (
                self._spans.concat([pending_audio, audio], self._sample_rate())
                if audio is not None and len(audio) > 0
                else pending_audio
            )
            batch_elapsed = pending_elapsed
            self._batch_window_start = elapsed
            self._submit_drain("mic", audio, batch_elapsed, allow_busy=allow_busy)
        elif audio is not None and len(audio) > 0:
            self._log_mic_drain_diagnostics(
                mic,
                drained_audio,
                chunk_energies,
                gate_branch=submitted_gate,
                window_elapsed=self._batch_window_start,
            )
            batch_elapsed = self._batch_window_start
            self._batch_window_start = elapsed
            self._submit_drain("mic", audio, batch_elapsed, allow_busy=allow_busy)
        elif audio is None:
            self._log_mic_drain_diagnostics(
                mic,
                drained_audio,
                chunk_energies,
                gate_branch="suppressed",
                window_elapsed=self._batch_window_start,
            )
            # The abs-floor gate rejected a destructively drained window.
            # Pending low-floor audio was handled above; this increment
            # cannot be merged later, so the next batch starts here.
            self._batch_window_start = elapsed
        return True

    def _log_mic_drain_diagnostics(
        self,
        mic: AudioRecorder,
        audio: np.ndarray,
        energies: list[float],
        *,
        gate_branch: str,
        window_elapsed: int,
    ) -> None:
        """Emit one content-free numeric record for a completed mic drain.

        ``window_elapsed`` is the window start the drain belongs to (for a
        submit, the ``batch_elapsed`` it was submitted with), the join key to
        the transcriber's ``mic_stt_result`` line. ``gate_branch`` is
        ``submitted_primary``, ``submitted_burst_rescue``,
        ``submitted_streak_confirmed``, ``pending_low_floor_streak`` or
        ``suppressed``.
        """
        cfg = self._bindings.cfg
        sample_rate = cfg.SAMPLE_RATE
        window_seconds = len(audio) / sample_rate if sample_rate > 0 else 0.0
        summary = self._gate_policy.mic_drain_energy_summary(
            energies,
            threshold=cfg.VAD_SILENCE_THRESHOLD,
            window_seconds=window_seconds,
        )
        source_class = "aec" if type(mic).__name__ == "EchoCancelledCapture" else "raw"
        log.debug(
            "mic_vad_drain source=%s window_elapsed=%.3f window_s=%.3f "
            "energy_chunks=%d mean_adjusted_energy=%.6f max_adjusted_energy=%.6f "
            "below_silence_fraction=%.3f longest_below_silence_ms=%.1f "
            "primary_speech_fraction=%.3f low_floor_fraction=%.3f gate=%s",
            source_class,
            float(window_elapsed),
            window_seconds,
            summary.chunk_count,
            summary.mean_adjusted_energy,
            summary.max_adjusted_energy,
            summary.below_silence_fraction,
            summary.longest_below_silence_ms,
            summary.primary_speech_fraction,
            summary.low_floor_fraction,
            gate_branch,
        )

    def _clear_low_floor_accumulator(self) -> None:
        """Discard any in-progress low-floor rescue streak (mic-only).

        Called ONLY when a genuine silence gap invalidates the streak (the
        "Skipping low-speech buffer" branch above) — that's real negative
        evidence the accumulated audio wasn't speech, so dropping it here
        is correct. Every OTHER site that used to call this directly now
        goes through ``_take_low_floor_pending()`` / ``submit()`` instead
        (bug-hunter review 2026-07-24, Findings 1/1b/2): a real-speech
        drain, a boundary drain, a pause, or shutdown must not silently
        discard unconfirmed low-floor audio — only silence may."""
        self._low_floor_pending_audio = []
        self._low_floor_pending_elapsed = None
        self._low_floor_pending_mark = None
        self._low_floor_streak = 0

    def _take_low_floor_pending(self) -> tuple[np.ndarray, int] | None:
        """Pop and clear any in-progress low-floor streak.

        Returns the streak's concatenated audio plus its earliest
        window-start (the first qualifying drain's ``_batch_window_start``
        — see ``_soft_drain_mic``), or ``None`` if no streak is pending.

        Shared by every site that must not let a streak survive past it
        (bug-hunter review 2026-07-24, Findings 1/1b/2): the streak's
        audio is always chronologically earlier than and contiguous with
        whatever mic audio a caller drains next (``drain_to_silence()``/
        ``drain_buffer()`` only ever return the tail left after the
        previous drain), so callers MERGE this into their own
        about-to-submit audio rather than treat it as an independently
        timestamped batch — see ``_soft_drain_mic``'s primary-gate-pass
        branch above, the boundary/pause/``flush_final`` call sites below,
        and ``_flush_low_floor_boundary()`` (the one exception — no
        accompanying audio exists at a ``reset_windows``/
        ``reset_mic_window`` identity boundary, so it submits standalone).
        """
        if self._low_floor_streak == 0:
            return None
        pending_audio = self._spans.concat(
            self._low_floor_pending_audio, self._sample_rate()
        )
        pending_elapsed = self._low_floor_pending_elapsed
        pending_mark = self._low_floor_pending_mark
        self._clear_low_floor_accumulator()
        assert pending_elapsed is not None  # streak > 0 guarantees this
        # The caller submits from the streak's window start, so time it from
        # the advance that set that start, not from the last streak drain.
        if pending_mark is None:
            self._window_marks.pop("mic", None)
        else:
            self._window_marks["mic"] = pending_mark
        return pending_audio, pending_elapsed

    def _flush_low_floor_boundary(self) -> None:
        """Submit any in-progress low-floor streak standalone, at an
        IDENTITY boundary (segment rotation / device switch / device
        refresh — ``reset_windows()``/``reset_mic_window()``'s only
        callers). There's no accompanying mic audio at these boundaries
        to merge into (unlike every other flush site), so the pending
        buffer is submitted alone via ``_take_low_floor_pending()``.

        Deliberately DISCARDS rather than retries if the mic slot is busy
        right now (``submit()`` returns False) — unlike every other site.
        Carrying an unconfirmed streak across an identity boundary is
        precisely the "stale low-floor audio bleeds across a device/
        rotation boundary" hazard ``reset_windows``/``reset_mic_window``
        exist to prevent (see ``VAD_LOW_FLOOR_STREAK`` in config.py); a
        rare, small loss here is preferable to reintroducing that hazard.
        This is the one deliberate exception to "never silently drop
        unconfirmed low-floor audio" (bug-hunter review 2026-07-24,
        directive on reset_windows()/reset_mic_window()).
        """
        pending = self._take_low_floor_pending()
        if pending is None:
            return
        pending_audio, pending_elapsed = pending
        if not self._submit("mic", pending_audio, pending_elapsed):
            log.warning(
                "Low-floor streak discarded at identity boundary "
                "(mic slot busy) — %d samples lost",
                len(pending_audio),
            )

    def _merge_low_floor_pending(
        self, audio: np.ndarray | None
    ) -> tuple[np.ndarray, int] | None:
        """Merge any in-progress low-floor streak into *audio* for a
        drain-and-submit call site that lives outside this class's own
        drain methods (currently: ``action_mute_mic``'s pre-mute drain,
        app.py — bug-hunter review round 2 2026-07-24, Finding 1: mute is
        a drain/gap boundary of the same class as pause, and left
        unfixed would strand a pending streak across the mute gap, later
        gluing pre-mute and post-mute audio together under a stale
        timestamp).

        Returns ``(merged_audio, batch_elapsed)`` — using the streak's
        earlier window-start when a streak was pending, else *audio*
        paired with the current (not-yet-swapped) mic window-start — or
        ``None`` if there is neither a pending streak nor any *audio* to
        submit. Reading the window-start here rather than taking it as a
        caller-supplied fallback means the caller can defer its
        ``swap_window()`` call until it knows a submission is actually
        happening, preserving the existing invariant that the window
        only advances alongside a real submit. Contiguity holds by the
        same reasoning as ``_take_low_floor_pending()``: the streak's
        audio is always chronologically earlier than whatever the caller
        just drained. Callers remain responsible for their own
        window-advance and ``submit()`` call, same division of labor as
        every other call site in this class."""
        pending = self._take_low_floor_pending()
        if pending is None:
            if audio is None or len(audio) == 0:
                return None
            return audio, self._batch_window_start
        pending_audio, pending_elapsed = pending
        merged = (
            self._spans.concat([pending_audio, audio], self._sample_rate())
            if audio is not None and len(audio) > 0
            else pending_audio
        )
        return merged, pending_elapsed

    def _discard_low_floor_pending(self) -> None:
        """Discard (not flush) any in-progress low-floor streak.

        Public wrapper over ``_clear_low_floor_accumulator()`` for
        ``action_mute_mic``'s busy-executor branch (app.py): that branch
        already discards its own freshly-drained mic audio when the
        executor is busy (pre-existing "discard if executor busy"
        policy, not introduced by this fix) — a pending low-floor streak
        gets the same treatment for consistency, rather than surviving
        the mute gap to be incorrectly glued to post-unmute audio later."""
        self._clear_low_floor_accumulator()
