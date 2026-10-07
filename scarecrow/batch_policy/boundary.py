"""The unconditional (rotate) and checked (flush) boundary-drain implementations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .span_drain import flush_drain

if TYPE_CHECKING:
    from scarecrow.recorder import AudioRecorder
    from scarecrow.sys_audio import SystemAudioCapture


class _BoundaryDrainMixin:
    """The unconditional (rotate) and checked (flush) boundary-drain implementations."""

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
            sys_result = flush_drain(self._spans, sys_cap)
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
            mic_result = flush_drain(self._spans, mic)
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
                    self._spans.concat([pending_audio, audio], self._sample_rate())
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
                sys_result = flush_drain(self._spans, sys_cap)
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
            mic_result = flush_drain(self._spans, mic)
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
                    self._spans.concat([pending_audio, audio], self._sample_rate())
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
