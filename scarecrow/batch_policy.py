"""Batch VAD, gate, window, and circuit policy.

The pure policy objects expose decisions without owning executor state. The
``BatchDrainPolicyMixin`` keeps recorder-facing drain orchestration beside
those decisions and calls the job engine through its narrow private hooks.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from scarecrow.recorder import AudioRecorder
    from scarecrow.sys_audio import SystemAudioCapture

log = logging.getLogger(__name__)


@dataclass(slots=True)
class BatchWindowPolicy:
    """Track source window boundaries and preserve read/swap semantics."""

    mic_start: int = 0
    sys_start: int = 0

    def reset(self, elapsed: int) -> None:
        self.mic_start = elapsed
        self.sys_start = elapsed

    def reset_mic(self, elapsed: int) -> None:
        self.mic_start = elapsed

    def swap(self, source: str, elapsed: int) -> int:
        if source == "mic":
            old = self.mic_start
            self.mic_start = elapsed
            return old
        old = self.sys_start
        self.sys_start = elapsed
        return old


@dataclass(slots=True)
class BatchCircuitBreakerPolicy:
    """Half-open retry policy for consecutive transcription failures."""

    cooldown_start: float = 60.0
    cooldown_max: float = 300.0
    opened_at: float | None = None
    cooldown: float = 60.0
    probe_inflight: bool = False
    shown: bool = False

    def admit(
        self,
        now: float,
        consecutive_failures: int,
        *,
        on_open: Callable[[], None],
    ) -> bool:
        if self.opened_at is None:
            self.opened_at = now
            self.cooldown = self.cooldown_start
            if not self.shown:
                self.shown = True
                on_open()
            return False
        if self.probe_inflight:
            return False
        if now - self.opened_at < self.cooldown:
            return False
        self.probe_inflight = True
        return True

    def settle(
        self,
        now: float,
        consecutive_failures: int,
        *,
        on_restored: Callable[[], None],
    ) -> None:
        self.probe_inflight = False
        if consecutive_failures == 0:
            self.opened_at = None
            self.cooldown = self.cooldown_start
            self.shown = False
            on_restored()
            return
        self.opened_at = now
        self.cooldown = min(self.cooldown * 2, self.cooldown_max)


@dataclass(frozen=True, slots=True)
class BatchSpeechProfile:
    """Pure VAD measurements used by the mic and system gates."""

    speech_ratio: float
    mean_energy: float
    accepted: bool


@dataclass(frozen=True, slots=True)
class BatchMicDrainEnergySummary:
    """Content-free measurements for one silence-bounded mic drain."""

    chunk_count: int
    mean_adjusted_energy: float
    max_adjusted_energy: float
    below_silence_fraction: float
    longest_below_silence_ms: float
    primary_speech_fraction: float
    low_floor_fraction: float


class BatchGatePolicy:
    """Evaluate VAD and absolute-energy gates without owning capture state."""

    @staticmethod
    def profile(
        energies: list[float], *, threshold: float, minimum_ratio: float
    ) -> BatchSpeechProfile | None:
        if not energies:
            return None
        floor = threshold * 0.5
        ratio = sum(energy >= floor for energy in energies) / len(energies)
        mean = sum(energies) / len(energies)
        return BatchSpeechProfile(ratio, mean, ratio >= minimum_ratio)

    def system_accepts(self, energies: list[float], cfg: Any) -> bool:
        profile = self.profile(
            energies,
            threshold=cfg.SYS_VAD_SILENCE_THRESHOLD,
            minimum_ratio=cfg.SYS_VAD_MIN_SPEECH_RATIO,
        )
        return profile is None or profile.accepted

    def mic_profile(self, energies: list[float], cfg: Any) -> BatchSpeechProfile | None:
        return self.profile(
            energies,
            threshold=cfg.VAD_SILENCE_THRESHOLD,
            minimum_ratio=cfg.VAD_MIN_SPEECH_RATIO,
        )

    def mic_low_floor_profile(
        self, energies: list[float], cfg: Any
    ) -> tuple[BatchSpeechProfile | None, float, bool]:
        """Return primary profile, low-floor ratio, and burst-rescue state."""
        profile = self.mic_profile(energies, cfg)
        if not energies:
            return profile, 0.0, False
        low_floor = cfg.VAD_SILENCE_THRESHOLD * 0.15
        low_ratio = sum(energy >= low_floor for energy in energies) / len(energies)
        high_rescue = (
            cfg.VAD_MIC_ABS_ENERGY_FLOOR > 0.0
            and profile is not None
            and profile.mean_energy >= cfg.VAD_MIC_ABS_ENERGY_FLOOR
        )
        return profile, low_ratio, high_rescue

    @staticmethod
    def mic_drain_energy_summary(
        energies: list[float], *, threshold: float, window_seconds: float
    ) -> BatchMicDrainEnergySummary:
        """Summarize adjusted VAD energies without retaining audio content."""
        chunk_count = len(energies)
        if not chunk_count:
            return BatchMicDrainEnergySummary(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

        below = [energy < threshold for energy in energies]
        longest_run = 0
        current_run = 0
        for is_below in below:
            if is_below:
                current_run += 1
                longest_run = max(longest_run, current_run)
            else:
                current_run = 0
        primary_floor = threshold * 0.5
        low_floor = threshold * 0.15
        return BatchMicDrainEnergySummary(
            chunk_count=chunk_count,
            mean_adjusted_energy=sum(energies) / chunk_count,
            max_adjusted_energy=max(energies),
            below_silence_fraction=sum(below) / chunk_count,
            longest_below_silence_ms=(
                longest_run * window_seconds * 1000 / chunk_count
            ),
            primary_speech_fraction=(
                sum(energy >= primary_floor for energy in energies) / chunk_count
            ),
            low_floor_fraction=(
                sum(energy >= low_floor for energy in energies) / chunk_count
            ),
        )

    @staticmethod
    def absolute_floor_accepts(
        energies: list[float], floor: float, *, preserve_below_floor: bool = False
    ) -> bool:
        return (
            not energies
            or preserve_below_floor
            or sum(energies) / len(energies) >= floor
        )


__all__ = [
    "BatchCircuitBreakerPolicy",
    "BatchDrainPolicyMixin",
    "BatchGatePolicy",
    "BatchMicDrainEnergySummary",
    "BatchSpeechProfile",
    "BatchWindowPolicy",
]


class BatchDrainPolicyMixin:
    """VAD drain, gate, window, and low-floor orchestration."""

    def _poll_drain(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
    ) -> None:
        """The steady-state VAD-poll soft-drain path.

        app.py origin: ``_on_vad_poll`` (1821-1829) — this absorbs the FULL
        bodies of ``_vad_transcribe`` (1568-1626) and ``_sys_vad_transcribe``
        (1628-1682), not just their reap/submit/window tail: the
        speech-ratio gates move too (phase3-touchpoints.md finding #2 / OPEN
        QUESTION #2, resolved in favor of full absorption per the task
        brief).

        Sys drains before mic (retained ordering: for a given window the sys
        transcript line lands before the mic line; originally required so the
        now-removed EchoFilter could match mic against already-transcribed
        sys, which signal-level AEC makes unnecessary). ``_on_vad_poll``'s own
        per-source mute guards (``not self._sys_muted`` / ``not
        self._mic_muted``) move here too — the RECORDING/``_rotation_pending``
        gate (whether to poll at all) stays in app.py.
        """
        if self._bindings.rotation_guard():
            self._warn_rotation_guard("poll_drain")
            return
        if sys_cap is not None and not self._bindings.sys_muted():
            self._soft_drain_sys(sys_cap, elapsed)
        if not self._bindings.mic_muted():
            self._soft_drain_mic(mic, elapsed)

    def _boundary_drain(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
        *,
        check_busy: bool = False,
    ) -> None:
        """Hard ``drain_buffer`` + submit at a rotation-style boundary. Sys before mic.

        Three app.py call sites collapse into this one method, distinguished
        by the keyword-only flags below — see phase3-touchpoints.md finding
        #5 and the "check-busy-before-drain vs unconditional-reap" note on
        ``_handle_flush`` vs ``_rotate_segment``. Preserving three genuinely
        different behaviors as one method with flags (rather than fixing the
        distinctions and callers) was a judgment call — see the extraction
        report for the alternative considered.

        ``check_busy=False`` (default) — app.py origin: ``_rotate_segment``
        (788-799):
            Reaps both source futures + the shared set unconditionally
            first, then drains+submits each source gated only by mute
            state. A busy slot's drop is SILENT (submit()'s own per-source
            busy check just returns False) — PM-7, parked/reverted, no
            surfaced warning here by design.

        ``check_busy=True`` — app.py origin: ``_handle_flush`` (1103-1126):
            Reap-CHECKS each source's slot BEFORE draining it. A busy sys
            slot surfaces "Flush queued — sys still transcribing" via
            ``on_status`` but mic is still evaluated. A busy mic slot
            surfaces "Flush queued — mic still transcribing" and returns
            WITHOUT draining mic — the buffered audio stays buffered rather
            than being lost. No mute check at all (matches ``_handle_flush``
            AS-IS).

        No ``rotation_guard`` check here (unlike ``poll_drain``): this
        method's own callers set
        ``_rotation_pending = True`` and then drain AS PART OF the rotation
        setup itself — the drain happens deliberately WHILE the guard is
        True. A tripwire here would refuse that legitimate drain and emit a
        spurious warning, a real behavior change vs f670f14.
        """
        if check_busy:
            self._boundary_drain_checked(mic, sys_cap, elapsed)
        else:
            self._boundary_drain_unconditional(mic, sys_cap, elapsed)

    def _pause_drain(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
    ) -> None:
        """The two-stage silence-drain-then-force-flush sequence.

        app.py origin: ``action_pause`` (1837-1887, RECORDING branch only —
        the recorder ``.pause()`` calls, state transition, and status/marker
        writing stay in app.py; only the drain/submit steps move here).

        Stage 1 (soft drain) mirrors the VAD poll's silence-boundary drain
        for both sources, but UNCONDITIONALLY — ``action_pause`` calls
        ``_sys_vad_transcribe()``/``_vad_transcribe()`` directly, unlike
        ``_on_vad_poll``'s mute-guarded calls, so no mute check runs here
        either. Stage 2 (force flush) hard-drains + submits whatever's left,
        sys before mic; each source is gated by its OWN per-source busy
        check inside ``submit()`` — a busy mic slot cannot suppress the sys
        submission and vice versa (the regression this fixed originally).

        No ``rotation_guard`` check here (unlike ``poll_drain``): its caller
        ``action_pause`` already early-returns on ``_rotation_pending``
        (app.py:1838) before ever reaching the drain — the tripwire would be
        provably inert, so it's additive complexity, not a backstop for
        anything reachable.
        """
        # Stage 1: soft drain (unconditional — no mute check). Pause is a
        # terminal boundary for the currently captured audio, so a source
        # that already has work in flight must still drain every available
        # silence-delimited segment. Accepted segments are queued behind the
        # existing source job on the same executor; ordinary poll/boundary
        # drains retain their per-source busy behavior.
        mic_was_busy = self._has_inflight("mic")
        while self._soft_drain_sys(sys_cap, elapsed, allow_busy=True):
            pass
        while self._soft_drain_mic(
            mic,
            elapsed,
            allow_busy=True,
            preserve_below_floor=mic_was_busy,
        ):
            pass

        # Stage 2: force-flush. Sys before mic.
        if sys_cap is not None:
            sys_result = sys_cap.drain_buffer_with_energies()
            if sys_result is not None:
                sys_audio, sys_chunk_energies = sys_result
                sys_audio = self._sys_gate_helper(
                    sys_audio, sys_chunk_energies, elapsed
                )
                if sys_audio is not None and len(sys_audio) > 0:
                    sys_elapsed = self._sys_batch_window_start
                    self._sys_batch_window_start = elapsed
                    self._submit_drain("sys", sys_audio, sys_elapsed, allow_busy=True)
        if mic is not None:
            # A1.3: drain_buffer_with_energies() (not the plain
            # drain_buffer()) so the abs-floor gate below has chunk
            # energies to compute MEAN over. Gated BEFORE the low-floor
            # pending merge — only this fresh increment is subject to
            # suppression; a pending streak, if any, is untouched and
            # still submits via the merge branches below (see
            # _mic_abs_floor_gate_helper's docstring).
            mic_result = mic.drain_buffer_with_energies()
            fresh_mic_drained = mic_result is not None
            if mic_result is not None:
                audio, chunk_energies = mic_result
                audio = self._mic_abs_floor_gate_helper(
                    audio,
                    chunk_energies,
                    preserve_below_floor=mic_was_busy,
                )
            else:
                audio = None
            # Stage 1 (_soft_drain_mic above) may have left a low-floor
            # streak mid-accumulation (e.g. paused before it reached
            # VAD_LOW_FLOOR_STREAK) — merge it into this stage's hard-drain
            # remainder rather than letting it survive the pause (Finding
            # 1's higher-harm pause variant: without this, the streak
            # would otherwise glue pre-pause and post-pause audio together
            # under a stale timestamp on the far side of an arbitrarily
            # long gap). See _take_low_floor_pending().
            pending = self._take_low_floor_pending()
            if pending is not None:
                pending_audio, pending_elapsed = pending
                audio = (
                    np.concatenate([pending_audio, audio])
                    if audio is not None and len(audio) > 0
                    else pending_audio
                )
                batch_elapsed = pending_elapsed
                self._batch_window_start = elapsed
                self._submit_drain("mic", audio, batch_elapsed, allow_busy=True)
            elif audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                self._batch_window_start = elapsed
                self._submit_drain("mic", audio, batch_elapsed, allow_busy=True)
            elif fresh_mic_drained:
                self._batch_window_start = elapsed

    def _boundary_drain_unconditional(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
    ) -> None:
        # app.py origin: _rotate_segment 779-799.
        self._reap_source_future("mic")
        self._reap_source_future("sys")
        self._reap()
        if sys_cap is not None and not self._bindings.sys_muted():
            sys_result = sys_cap.drain_buffer_with_energies()
            if sys_result is not None:
                sys_audio, sys_chunk_energies = sys_result
                sys_audio = self._sys_gate_helper(
                    sys_audio, sys_chunk_energies, elapsed
                )
                if sys_audio is not None and len(sys_audio) > 0:
                    sys_elapsed = self._sys_batch_window_start
                    self._sys_batch_window_start = elapsed
                    self._submit("sys", sys_audio, sys_elapsed)
        if mic is not None and not self._bindings.mic_muted():
            # A1.3: drain_buffer_with_energies() so the abs-floor gate has
            # chunk energies to compute MEAN over — gated BEFORE the
            # low-floor pending merge below, same reasoning as pause_drain
            # Stage 2 (see _mic_abs_floor_gate_helper's docstring).
            mic_result = mic.drain_buffer_with_energies()
            fresh_mic_drained = mic_result is not None
            if mic_result is not None:
                audio, chunk_energies = mic_result
                audio = self._mic_abs_floor_gate_helper(audio, chunk_energies)
            else:
                audio = None
            # Merge (never bare-clear) any in-progress low-floor streak
            # into this boundary's own fresh mic remainder (bug-hunter
            # review 2026-07-24, Finding 1). A SEPARATE submit was
            # considered (as originally directed) but rejected here: this
            # method drains+submits unconditionally (no busy check), so a
            # prior separate submit would occupy the single-worker mic
            # slot and cause THIS method's own fresh-remainder submit to
            # be silently dropped via the pre-existing PM-7 busy-slot
            # behavior, every time a streak was pending — trading the
            # Finding 1 bug for a new, deterministic one. Merging avoids
            # that collision entirely and is always safe (see
            # _take_low_floor_pending()'s contiguity note).
            pending = self._take_low_floor_pending()
            if pending is not None:
                pending_audio, pending_elapsed = pending
                audio = (
                    np.concatenate([pending_audio, audio])
                    if audio is not None and len(audio) > 0
                    else pending_audio
                )
                batch_elapsed = pending_elapsed
                self._batch_window_start = elapsed
                self._submit("mic", audio, batch_elapsed)
            elif audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                self._batch_window_start = elapsed
                self._submit("mic", audio, batch_elapsed)
            elif fresh_mic_drained:
                self._batch_window_start = elapsed

    def _boundary_drain_checked(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
    ) -> None:
        # app.py origin: _handle_flush 1103-1126.
        if sys_cap is not None:
            if not self._reap_source_future("sys"):
                if self._bindings.on_status is not None:
                    self._bindings.on_status("Flush queued — sys still transcribing")
            else:
                sys_result = sys_cap.drain_buffer_with_energies()
                if sys_result is not None:
                    sys_audio, sys_chunk_energies = sys_result
                    sys_audio = self._sys_gate_helper(
                        sys_audio, sys_chunk_energies, elapsed
                    )
                    if sys_audio is not None and len(sys_audio) > 0:
                        sys_elapsed = self._sys_batch_window_start
                        self._sys_batch_window_start = elapsed
                        self._submit("sys", sys_audio, sys_elapsed)

        if not self._reap_source_future("mic"):
            if self._bindings.on_status is not None:
                self._bindings.on_status("Flush queued — mic still transcribing")
            # A busy mic slot means we don't touch mic.drain_buffer() at
            # all this call, so any pending low-floor streak is untouched
            # too — it simply carries forward to be picked up normally by
            # the next drain, exactly like the buffered recorder audio
            # this status message already describes as "queued". No
            # separate handling needed (bug-hunter review 2026-07-24,
            # Finding 1).
            return

        if mic is not None:
            # A1.3: drain_buffer_with_energies() so the abs-floor gate has
            # chunk energies to compute MEAN over — gated BEFORE the
            # low-floor pending merge below, same reasoning as pause_drain
            # Stage 2 (see _mic_abs_floor_gate_helper's docstring).
            mic_result = mic.drain_buffer_with_energies()
            fresh_mic_drained = mic_result is not None
            if mic_result is not None:
                audio, chunk_energies = mic_result
                audio = self._mic_abs_floor_gate_helper(audio, chunk_energies)
            else:
                audio = None
            # Merge any in-progress low-floor streak into this flush's own
            # mic remainder rather than bare-clearing it (Finding 1) — see
            # _take_low_floor_pending(). Safe here (unlike a separate
            # submit) because we've already confirmed the mic slot is free
            # via the busy check above.
            pending = self._take_low_floor_pending()
            if pending is not None:
                pending_audio, pending_elapsed = pending
                audio = (
                    np.concatenate([pending_audio, audio])
                    if audio is not None and len(audio) > 0
                    else pending_audio
                )
                batch_elapsed = pending_elapsed
                self._batch_window_start = elapsed
                self._submit("mic", audio, batch_elapsed)
            elif audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                self._batch_window_start = elapsed
                self._submit("mic", audio, batch_elapsed)
            elif fresh_mic_drained:
                self._batch_window_start = elapsed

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
        result = mic.drain_to_silence(max_buffer_seconds=max_buf)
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
                        mic, drained_audio, chunk_energies, gate_branch="suppressed"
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
                    return True

                pending_low_floor_streak = (
                    self._low_floor_streak + 1 < cfg.VAD_LOW_FLOOR_STREAK
                )
                self._log_mic_drain_diagnostics(
                    mic,
                    drained_audio,
                    chunk_energies,
                    gate_branch=(
                        "pending_low_floor_streak"
                        if pending_low_floor_streak
                        else "submitted"
                    ),
                )
                if self._low_floor_streak == 0:
                    # First qualifying drain of a new streak: capture the
                    # window-start BEFORE it advances, mirroring
                    # batch_elapsed's role below — this is what the
                    # eventual submit (whenever the streak completes) will
                    # use as its window-start.
                    self._low_floor_pending_elapsed = self._batch_window_start
                self._batch_window_start = elapsed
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
        pending = self._take_low_floor_pending()
        if pending is not None:
            self._log_mic_drain_diagnostics(
                mic, drained_audio, chunk_energies, gate_branch="submitted"
            )
            pending_audio, pending_elapsed = pending
            audio = (
                np.concatenate([pending_audio, audio])
                if audio is not None and len(audio) > 0
                else pending_audio
            )
            batch_elapsed = pending_elapsed
            self._batch_window_start = elapsed
            self._submit_drain("mic", audio, batch_elapsed, allow_busy=allow_busy)
        elif audio is not None and len(audio) > 0:
            self._log_mic_drain_diagnostics(
                mic, drained_audio, chunk_energies, gate_branch="submitted"
            )
            batch_elapsed = self._batch_window_start
            self._batch_window_start = elapsed
            self._submit_drain("mic", audio, batch_elapsed, allow_busy=allow_busy)
        elif audio is None:
            self._log_mic_drain_diagnostics(
                mic, drained_audio, chunk_energies, gate_branch="suppressed"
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
    ) -> None:
        """Emit one content-free numeric record for a completed mic drain."""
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
            "mic_vad_drain source=%s window_s=%.3f energy_chunks=%d "
            "mean_adjusted_energy=%.6f max_adjusted_energy=%.6f "
            "below_silence_fraction=%.3f longest_below_silence_ms=%.1f "
            "primary_speech_fraction=%.3f low_floor_fraction=%.3f gate=%s",
            source_class,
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
        pending_audio = np.concatenate(self._low_floor_pending_audio)
        pending_elapsed = self._low_floor_pending_elapsed
        self._clear_low_floor_accumulator()
        assert pending_elapsed is not None  # streak > 0 guarantees this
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
            np.concatenate([pending_audio, audio])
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
        result = sys_cap.drain_to_silence(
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

    # ------------------------------------------------------------------
    # Submit / reap / future-state
    # ------------------------------------------------------------------
