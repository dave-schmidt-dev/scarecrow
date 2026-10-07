"""
BatchDrainPolicyMixin: the three public drain entry points (poll/boundary/pause),
composed from its mixins.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .boundary import _BoundaryDrainMixin
from .mic_low_floor import _MicLowFloorMixin
from .span_drain import flush_drain
from .sys_and_gates import _SysDrainGatesMixin

if TYPE_CHECKING:
    from scarecrow.recorder import AudioRecorder
    from scarecrow.sys_audio import SystemAudioCapture


class BatchDrainPolicyMixin(
    _BoundaryDrainMixin, _MicLowFloorMixin, _SysDrainGatesMixin
):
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
            sys_result = flush_drain(self._spans, sys_cap)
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
            mic_result = flush_drain(self._spans, mic)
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
                    self._spans.concat([pending_audio, audio], self._sample_rate())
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
