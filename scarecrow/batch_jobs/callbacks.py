"""
Window-start/boundary transitions, transcriber result callbacks, loss recording, and the
rotation-guard warning helper.
"""

from __future__ import annotations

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

    def _submit_mic_handoff(self, audio, elapsed: int, span_map=None) -> bool:
        """Submit the raw tail at a raw-to-AEC handoff as a window boundary.

        The tail began at the mic window start, not at the handoff poll, so it
        is stamped from the window (merging any earlier low-floor streak) and
        the window then advances to *elapsed*. Submitting it at *elapsed*
        without advancing mis-stamped this line and left the next AEC window
        starting at the stale origin (owner recording 2026-10-21_13-50-29).
        """
        merged = self._merge_low_floor_pending(audio)
        if merged is None:
            return False
        merged_audio, batch_elapsed = merged
        self._swap_window("mic", elapsed)
        spans = span_map if merged_audio is audio else None
        # A boundary like pause: the whole fallback window is in this tail, so
        # it queues behind a running mic job instead of being skipped.
        previous = self._allow_busy_submit
        self._allow_busy_submit = True
        try:
            return self._submit("mic", merged_audio, batch_elapsed, spans)
        finally:
            self._allow_busy_submit = previous

    def _record_loss(self, bucket: str, samples: int = 0) -> None:
        """Record daemon-reported loss without exposing the mutable ledger.

        On the batch worker the job's window locates the loss on the session
        clock; from any other thread only the count is kept.
        """
        rate = self._sample_rate()
        self._loss.record(bucket, samples, sample_rate=rate)
        window = getattr(self._result_token, "window", None)
        if window is not None:
            # The daemon reports how much was lost, not which part of the job:
            # the whole job's archive ranges bound it (``bounds == "job"``).
            self._dropped.record(
                window[0],
                window[1],
                samples,
                rate,
                bucket,
                span_map=getattr(self._result_token, "spans", None),
                bounds="job",
            )

    def _record_drop(
        self, bucket: str, source: str, audio, elapsed, span_map=None
    ) -> None:
        """Count a window the coordinator refused and remember where it was.

        The refused audio's own span map (passed, or still held by the ledger
        because the drop precedes ``take``) locates it in the archive.
        """
        rate = self._sample_rate()
        self._loss.record(bucket, len(audio), sample_rate=rate)
        if span_map is None:
            span_map = self._spans.of(audio)
        self._dropped.record(
            source, elapsed, len(audio), rate, bucket, span_map=span_map
        )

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
        self._queue_result("mic", text, elapsed)

    def _on_sys_batch_result(self, text: str, elapsed: int) -> None:
        self._queue_result("sys", text, elapsed)

    def _current_words(self):
        """Word spans reported by this job's transcriber call, if any.

        The transcriber publishes them on itself for the duration of the
        worker-thread call, so the same thread's result callback can carry
        them into the turn without changing the callback signature.
        """
        return getattr(self._bindings.transcriber, "last_words", None) or None

    def _queue_result(self, source, text, elapsed) -> None:
        """Fence at actual delivery, including callbacks queued onto the UI."""
        with self._delivery_condition:
            if not self._accepts_result():
                self._loss.record("stale_drops", sample_rate=self._sample_rate())
                return
            generation = self._generation_value
            spans = getattr(self._result_token, "spans", None)
            job_token = getattr(self._result_token, "job_token", None)
            pcm = getattr(self._result_token, "pcm", None)
            words = self._current_words()

        def deliver(text, elapsed):
            with self._delivery_condition:
                if (
                    self._terminal_requested
                    or self._ignore_batch_results
                    or generation != self._generation_value
                ):
                    self._loss.record("stale_drops", sample_rate=self._sample_rate())
                    return
                self._deliveries_inflight += 1
            try:
                if words is None:
                    self._bindings.on_transcript(text, elapsed, source=source)
                else:
                    self._bindings.on_transcript(
                        text, elapsed, source=source, words=words
                    )
                if job_token is not None:
                    with self._jobs.lock:
                        self._jobs.published[job_token] = BatchTurn(
                            source, text, elapsed, spans, words=words
                        )
                self._publish_turn(source, text, elapsed, spans, pcm=pcm, words=words)
            except BaseException as exc:
                with self._delivery_condition:
                    self._delivery_errors.append(exc)
                raise
            finally:
                with self._delivery_condition:
                    self._deliveries_inflight -= 1
                    self._delivery_condition.notify_all()

        started = self._monotonic()
        try:
            self._bindings.post_to_ui(deliver, text, elapsed)
        except BaseException as exc:
            with self._delivery_condition:
                if not any(error is exc for error in self._delivery_errors):
                    self._delivery_errors.append(exc)
            raise
        finally:
            delivery = max(0.0, self._monotonic() - started)
            if delivery >= _SLOW_RESULT_DELIVERY:
                log.warning(
                    "Slow STT result delivery: source=%s duration=%.3fs",
                    source,
                    delivery,
                )

    def _publish_turn(
        self,
        source: str,
        text: str,
        elapsed: int,
        spans=None,
        *,
        strict=False,
        pcm=None,
        words=None,
    ) -> None:
        """Hand the completed turn and its frozen span map to the live sink.

        ``spans`` is passed explicitly by the shutdown flush (which runs on the
        caller's thread); worker results read the span map frozen with the job.
        ``pcm`` (the job's detection tail) feeds live speaker detection.
        """
        if self._jobs.terminal_error is not None:
            if strict:
                raise self._jobs.terminal_error
            return
        if self._terminal_requested and not strict:
            return
        sink = self._bindings.on_turn
        if sink is None or not text:
            return
        if spans is None:
            spans = getattr(self._result_token, "spans", None)
        try:
            sink(
                BatchTurn(source, text, elapsed, spans, pcm, self._sample_rate(), words)
            )
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            with self._delivery_condition:
                if not hasattr(self, "_live_sink_errors"):
                    self._live_sink_errors = {}
                count = self._live_sink_errors.get(msg, 0) + 1
                self._live_sink_errors[msg] = count
            if count == 1:
                log.warning("Live turn sink failed for %s: %s (count=1)", source, exc)

    def _warn_rotation_guard(self, site: str) -> None:
        """CV-2 tripwire fired: a teardown worker owns the recorders right
        now and this drain entry point was invoked anyway. Not expected in
        normal operation (app.py's own ``_rotation_pending`` checks are the
        primary gate) — this is a backstop, so it's surfaced loudly."""
        log.warning("Batch drain refused — rotation in progress (%s)", site)
        self._bindings.on_warning("Batch drain skipped — rotation in progress")
