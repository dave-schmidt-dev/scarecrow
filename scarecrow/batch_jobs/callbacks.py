"""
Window-start/boundary transitions, transcriber result callbacks, loss recording, and the
rotation-guard warning helper.
"""

from __future__ import annotations

import functools

from .state import _SLOW_RESULT_DELIVERY, log
from .turn_clock import BatchTurn


class _CallbacksMixin:
    """
    Window-start/boundary transitions, transcriber result callbacks, loss recording, and
    the rotation-guard warning helper.
    """

    def _reset_windows(self, elapsed: int) -> None:
        """app.py origin: ``_finalize_rotation._done`` (889-890) and
        ``_sync_audio_devices_if_stale``'s ``_done`` (2404-2405) — both reset
        both window starts to the segment/refresh boundary's elapsed time.

        Also FLUSHES any in-progress low-floor rescue streak (mic-only —
        see ``_soft_drain_mic``) via ``_flush_low_floor_boundary()``:
        stale pre-boundary low-floor audio must not bleed across a
        segment rotation, but it also must not be silently discarded if
        it can be submitted instead (bug-hunter review 2026-07-24,
        Finding 1)."""
        self._flush_low_floor_boundary()
        self._window_policy.reset(elapsed)

    def _reset_mic_window(self, elapsed: int) -> None:
        """Reset ONLY the mic window-start to *elapsed*; sys is untouched.

        app.py origin: ``_switch_input_device``'s ``_done`` (2140-ish,
        currently 1692) — unlike ``reset_windows()``, this boundary is
        mic-only (a device switch never touches the sys capture path).

        Also FLUSHES any in-progress low-floor rescue streak via
        ``_flush_low_floor_boundary()``: stale pre-boundary low-floor
        audio must not bleed across a device switch, but it also must not
        be silently discarded if it can be submitted instead (bug-hunter
        review 2026-07-24, Finding 1)."""
        self._flush_low_floor_boundary()
        self._window_policy.reset_mic(elapsed)

    def _swap_window(self, source: str, elapsed: int) -> int:
        """Read-swap *source*'s window-start to *elapsed*; return the OLD value.

        For ``source`` in ``{"mic", "sys"}``. app.py origin: the
        read-swap-submit sequence at ``action_mute_mic`` (1497-1498) /
        ``action_mute_sys`` (1527-1528) — read the current window-start,
        overwrite it with *elapsed*, then hand the OLD value to the caller to
        key its boundary-drain submit."""
        return self._window_policy.swap(source, elapsed)

    def _record_loss(self, bucket: str, samples: int = 0) -> None:
        """Record daemon-reported loss without exposing the mutable ledger."""
        self._loss.record(bucket, samples, sample_rate=self._sample_rate())

    def _on_result(self, text: str, elapsed: int, *, source: str = "mic") -> None:
        """Dispatch a source-tagged transcriber callback."""
        if source == "sys":
            self._on_sys_batch_result(text, elapsed)
        else:
            self._on_batch_result(text, elapsed)

    def _mute_boundary(self, source: str, recorder, elapsed: int) -> None:
        """Drain and submit/discard one source at a mute boundary."""
        self._reap()
        if recorder is None:
            return
        if self._has_pending():
            recorder.drain_buffer()
            if source == "mic":
                self._discard_low_floor_pending()
            return
        audio = recorder.drain_buffer()
        if source == "mic":
            merged = self._merge_low_floor_pending(audio)
            if merged is None:
                return
            audio, batch_elapsed = merged
        else:
            if audio is None or len(audio) == 0:
                return
            batch_elapsed = self._swap_window("sys", elapsed)
        if source == "mic":
            self._swap_window("mic", elapsed)
        self._submit(source, audio, batch_elapsed)

    def _device_rebuild_boundary(
        self, source: str, elapsed: int, recorder=None
    ) -> None:
        """Drain/drop/reset state at a device rebuild boundary."""
        if source == "sys" and recorder is not None:
            self._drain_sys_before_teardown(recorder, elapsed)
        self._drop_pending()
        if source == "mic":
            self._reset_mic_window(elapsed)

    # ------------------------------------------------------------------
    # Transcriber result callbacks (bound into TranscriberBindings by
    # app.py's _bind_callbacks)
    # ------------------------------------------------------------------

    def _on_batch_result(self, text: str, elapsed: int) -> None:
        """app.py origin: ``_on_batch_result`` (1255-1266).

        Mic bleed is cancelled upstream at the signal level (AEC3, see
        ``scarecrow.aec_capture``), so there is no transcript-level echo
        suppression here — the mic result is emitted as-is."""
        if not self._accepts_result():
            log.debug("Dropping late/stale mic batch result")
            self._loss.record("stale_drops", sample_rate=self._sample_rate())
            return
        started = self._monotonic()
        try:
            self._bindings.post_to_ui(
                functools.partial(self._bindings.on_transcript, source="mic"),
                text,
                elapsed,
            )
        finally:
            delivery = max(0.0, self._monotonic() - started)
            if delivery >= _SLOW_RESULT_DELIVERY:
                log.warning(
                    "Slow STT result delivery: source=mic duration=%.3fs",
                    delivery,
                )
        self._publish_turn("mic", text, elapsed)

    def _on_sys_batch_result(self, text: str, elapsed: int) -> None:
        """app.py origin: ``_on_sys_batch_result`` (1268-1280)."""
        if not self._accepts_result():
            log.debug("Dropping late/stale sys batch result")
            self._loss.record("stale_drops", sample_rate=self._sample_rate())
            return
        started = self._monotonic()
        try:
            self._bindings.post_to_ui(
                functools.partial(self._bindings.on_transcript, source="sys"),
                text,
                elapsed,
            )
        finally:
            delivery = max(0.0, self._monotonic() - started)
            if delivery >= _SLOW_RESULT_DELIVERY:
                log.warning(
                    "Slow STT result delivery: source=sys duration=%.3fs",
                    delivery,
                )
        self._publish_turn("sys", text, elapsed)

    def _publish_turn(self, source: str, text: str, elapsed: int, spans=None) -> None:
        """Hand the completed turn and its frozen span map to the live sink.

        ``spans`` is passed explicitly by the shutdown flush (which runs on the
        caller's thread); worker results read the span map frozen with the job.
        """
        sink = self._bindings.on_turn
        if sink is None or not text:
            return
        if spans is None:
            spans = getattr(self._result_token, "spans", None)
        try:
            sink(BatchTurn(source, text, elapsed, spans))
        except Exception:
            log.exception("Live turn sink failed for %s", source)

    def _warn_rotation_guard(self, site: str) -> None:
        """CV-2 tripwire fired: a teardown worker owns the recorders right
        now and this drain entry point was invoked anyway. Not expected in
        normal operation (app.py's own ``_rotation_pending`` checks are the
        primary gate) — this is a backstop, so it's surfaced loudly."""
        log.warning("Batch drain refused — rotation in progress (%s)", site)
        self._bindings.on_warning("Batch drain skipped — rotation in progress")
