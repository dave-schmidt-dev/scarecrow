"""Batch-transcription coordination — executor, futures, echo suppression.

``BatchCoordinator`` owns everything ``scarecrow.app.ScarecrowApp`` used to
track for driving batch (VAD-boundary) transcription: the single-worker
executor, per-source in-flight futures, the batch-window bookkeeping used to
attribute a drained buffer to the correct elapsed-time range, the
force-mic-drain phase-lock, the circuit breaker, and the bidirectional
``EchoFilter``.

Extracted from ``scarecrow/app.py`` (Phase 3 of the ScarecrowApp
decomposition — see
``~/Documents/Projects/.plans/scarecrow/scarecrowapp-decomposition-2026-07-18.md``
and ``phase3-touchpoints.md``). Behavior-preserving over commit ``f670f14``:
every public method's body is a verbatim (or near-verbatim, where explicitly
noted) port of the app.py method it replaces — see the per-method docstrings
for the exact origin line ranges.

TEXTUAL-FREE (CR-7 / pipeline.py-style module pattern): the only
scarecrow-internal import is ``scarecrow.echo_filter.EchoFilter``; everything
else is stdlib. ``Config``/``Transcriber``/``AudioRecorder``/
``SystemAudioCapture`` are imported only under ``TYPE_CHECKING`` for type
hints — this module never touches Textual, an App, or a reactive.

Push-per-call DI (CV-6): recorders (``mic``, ``sys_cap``) are passed as
arguments to every drain/flush call — the coordinator never stores a
recorder reference, so no held handle can go stale across a rotation swap.
Everything else (transcriber, UI callbacks, config, mute-state providers, the
rotation-guard tripwire) is injected once at construction via
``BatchCoordinatorBindings``.
"""

from __future__ import annotations

import functools
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from scarecrow.echo_filter import EchoFilter

if TYPE_CHECKING:
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder
    from scarecrow.sys_audio import SystemAudioCapture
    from scarecrow.transcriber import Transcriber

log = logging.getLogger(__name__)


@dataclass(slots=True)
class BatchCoordinatorBindings:
    """Callbacks + injected dependencies for BatchCoordinator.

    TranscriberBindings-style: a plain data holder, no behavior. Field
    signatures match the exact ScarecrowApp callables they're bound to today
    — see the comment on each field.

    Binding lifetime (footgun): every field EXCEPT the mute-state providers
    is captured by value once, at ScarecrowApp.__init__ time. If any bound
    callable (transcriber, on_transcript, on_warning, on_error, post_to_ui,
    on_status) is reassigned on the app AFTER construction, the coordinator
    keeps calling the stale original — the pre-extraction app.py did a fresh
    ``self._X(...)`` lookup per call. Today only mic/sys mute state is
    reassigned post-construction, which is why those two alone are passed as
    providers (``lambda: self._mic_muted``) that read live. Any future field
    that can be swapped at runtime must likewise become a provider.
    """

    transcriber: Transcriber | None
    # ScarecrowApp._record_transcript(text, batch_elapsed=None, *,
    # include_ui=True, source="mic") — records one finished transcript line.
    on_transcript: Callable[..., None]
    # ScarecrowApp._warn_transcript(message) — non-fatal warning surfacing.
    on_warning: Callable[[str], None]
    # ScarecrowApp._show_error(message) — DISTINCT from on_warning. Used only
    # by flush_final's exception path (gated by include_ui at the call site).
    on_error: Callable[[str], None]
    # ScarecrowApp._post_to_ui(callback, *args) — marshal a worker-thread
    # callback onto the Textual event loop via call_from_thread.
    post_to_ui: Callable[..., None]
    cfg: Config
    # Per-source mute-state providers (ScarecrowApp._mic_muted / _sys_muted
    # read live, not snapshotted at construction).
    mic_muted: Callable[[], bool]
    sys_muted: Callable[[], bool]
    # CV-2 tripwire: True while a teardown worker (rotation / device switch /
    # sys-focus / device-refresh) owns the recorders off-loop. A runtime
    # backstop only for the three drain entry points below — the PRIMARY
    # gate stays at the app.py call sites (each already checks
    # ``_rotation_pending`` before ever calling into the coordinator).
    rotation_guard: Callable[[], bool]
    # ScarecrowApp._set_status(message, *, error=False) — used by the
    # circuit breaker and by boundary_drain's check_busy "queued" status.
    # Optional: callers that don't need it may pass None.
    on_status: Callable[..., None] | None = None


class BatchCoordinator:
    """Owns batch-transcription executor/futures/window/echo state.

    See the module docstring for extraction context. Every public method
    below documents the app.py method(s) whose body it absorbed.
    """

    # app.py origin: 3383 (ClassVar[int] = 3, moved with submit()'s circuit
    # breaker per phase3-touchpoints.md finding #1).
    _MAX_CONSECUTIVE_FAILURES: ClassVar[int] = 3

    def __init__(self, bindings: BatchCoordinatorBindings) -> None:
        self._bindings = bindings
        # app.py origin: __init__ init block, 508-543.
        self._executor: ThreadPoolExecutor | None = None
        self._batch_futures: set[Future[str | None]] = set()
        self._batch_meta: dict[Future[str | None], tuple[str, int]] = {}
        self._mic_future: Future[str | None] | None = None
        self._sys_future: Future[str | None] | None = None
        self._batch_window_start: int = 0
        self._sys_batch_window_start: int = 0
        self._ignore_batch_results: bool = False
        self._force_mic_drain_pending: bool = False
        self._last_sys_active_ts: float | None = None
        self._circuit_breaker_shown: bool = False
        self._echo_filter = EchoFilter()

    # ------------------------------------------------------------------
    # Drain entry points (poll_drain / boundary_drain / pause_drain)
    # ------------------------------------------------------------------

    def poll_drain(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
    ) -> None:
        """The steady-state VAD-poll soft-drain path.

        app.py origin: ``_on_vad_poll`` (1821-1829) — this absorbs the FULL
        bodies of ``_vad_transcribe`` (1568-1626) and ``_sys_vad_transcribe``
        (1628-1682), not just their reap/submit/window tail: the
        speech-ratio gates, the force-mic-drain phase-lock, and the
        sys-active mic-buffer-cap shrink all move too (phase3-touchpoints.md
        finding #2 / OPEN QUESTION #2, resolved in favor of full absorption
        per the task brief).

        Sys drains before mic so its text lands in the echo filter before
        mic is checked. ``_on_vad_poll``'s own per-source mute guards
        (``not self._sys_muted`` / ``not self._mic_muted``) move here too —
        the RECORDING/``_rotation_pending`` gate (whether to poll at all)
        stays in app.py.
        """
        if self._bindings.rotation_guard():
            self._warn_rotation_guard("poll_drain")
            return
        if sys_cap is not None and not self._bindings.sys_muted():
            self._soft_drain_sys(sys_cap, elapsed)
        if not self._bindings.mic_muted():
            self._soft_drain_mic(mic, sys_cap, elapsed)

    def boundary_drain(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
        *,
        check_busy: bool = False,
        swap_before_submit: bool = True,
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
        (788-799) / ``action_sys_focus`` (2478-2496):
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

        ``swap_before_submit=True`` (default) — every boundary except
        ``action_sys_focus``: each source's window-start is swapped to
        *elapsed* BEFORE ``submit()`` is called.

        ``swap_before_submit=False`` — app.py origin: ``action_sys_focus``
        (2487-2496, quirk documented at 2433-2453 / finding #5):
            Submits using the CURRENT (stale) window-start value; the
            window is swapped only later, by the caller's off-loop
            completion handler (``_done`` at 2574-2575) via
            ``reset_windows()``, using whatever elapsed is at THAT time —
            not at drain time. Pre-existing quirk, preserved verbatim, not
            "fixed" to match the other boundaries.

        No ``rotation_guard`` check here (unlike ``poll_drain``): this
        method's own callers (``_rotate_segment``, ``action_sys_focus``) set
        ``_rotation_pending = True`` and then drain AS PART OF the rotation
        setup itself — the drain happens deliberately WHILE the guard is
        True. A tripwire here would refuse that legitimate drain and emit a
        spurious warning, a real behavior change vs f670f14.
        """
        if check_busy:
            self._boundary_drain_checked(mic, sys_cap, elapsed)
        else:
            self._boundary_drain_unconditional(
                mic, sys_cap, elapsed, swap_before_submit
            )

    def pause_drain(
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
        # Stage 1: soft drain (unconditional — no mute check).
        self._soft_drain_sys(sys_cap, elapsed)
        self._soft_drain_mic(mic, sys_cap, elapsed)

        # Stage 2: force-flush. Sys before mic.
        if sys_cap is not None:
            sys_audio = sys_cap.drain_buffer()
            if sys_audio is not None and len(sys_audio) > 0:
                sys_elapsed = self._sys_batch_window_start
                self._sys_batch_window_start = elapsed
                self.submit("sys", sys_audio, sys_elapsed)
        if mic is not None:
            audio = mic.drain_buffer()
            if audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                self._batch_window_start = elapsed
                self.submit("mic", audio, batch_elapsed)

    def _boundary_drain_unconditional(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
        swap_before_submit: bool,
    ) -> None:
        # app.py origin: _rotate_segment 779-799 / action_sys_focus 2478-2496.
        self._reap_source_future("mic")
        self._reap_source_future("sys")
        self.reap()
        if sys_cap is not None and not self._bindings.sys_muted():
            sys_audio = sys_cap.drain_buffer()
            if sys_audio is not None and len(sys_audio) > 0:
                sys_elapsed = self._sys_batch_window_start
                if swap_before_submit:
                    self._sys_batch_window_start = elapsed
                self.submit("sys", sys_audio, sys_elapsed)
        if mic is not None and not self._bindings.mic_muted():
            audio = mic.drain_buffer()
            if audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                if swap_before_submit:
                    self._batch_window_start = elapsed
                self.submit("mic", audio, batch_elapsed)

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
                sys_audio = sys_cap.drain_buffer()
                if sys_audio is not None and len(sys_audio) > 0:
                    sys_elapsed = self._sys_batch_window_start
                    self._sys_batch_window_start = elapsed
                    self.submit("sys", sys_audio, sys_elapsed)

        if not self._reap_source_future("mic"):
            if self._bindings.on_status is not None:
                self._bindings.on_status("Flush queued — mic still transcribing")
            return

        if mic is not None:
            audio = mic.drain_buffer()
            if audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                self._batch_window_start = elapsed
                self.submit("mic", audio, batch_elapsed)

    def _soft_drain_mic(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        elapsed: int,
    ) -> None:
        """app.py origin: ``_vad_transcribe`` (1568-1626), verbatim."""
        if mic is None or self._bindings.transcriber is None:
            return
        if not self._reap_source_future("mic"):
            return

        if self._force_mic_drain_pending:
            self._force_mic_drain_pending = False
            # Force-flush pending bleed. max_buffer_seconds=0.0 makes
            # drain_to_silence hard-drain when no silence boundary exists;
            # if one does exist it drains up to it, leaving fresh user speech
            # accumulating. Buffers <0.5s are skipped by drain_to_silence itself.
            max_buf = 0.0
        else:
            max_buf = self._mic_max_buffer_seconds(sys_cap)
        result = mic.drain_to_silence(max_buffer_seconds=max_buf)
        if result is None:
            return
        audio, chunk_energies = result
        if len(audio) == 0:
            return

        # Speech-frame-ratio gate: skip if too few chunks have speech.
        # Uses half the silence threshold to avoid filtering quiet-but-real
        # speech (peak at "norm" level ≈ RMS near the silence threshold).
        # Secondary low-floor check handles reduced-level audio environments
        # (e.g. Mac phone calls where mic RMS is well below VAD threshold).
        # The low-floor path requires a HIGHER speech ratio (2x) because
        # weak signals need more evidence of real speech to avoid sending
        # near-silence to Parakeet (which hallucinates on it).
        cfg = self._bindings.cfg
        if chunk_energies:
            energy_floor = cfg.VAD_SILENCE_THRESHOLD * 0.5
            speech_chunks = sum(1 for e in chunk_energies if e >= energy_floor)
            speech_ratio = speech_chunks / len(chunk_energies)
            if speech_ratio < cfg.VAD_MIN_SPEECH_RATIO:
                low_floor = cfg.VAD_SILENCE_THRESHOLD * 0.15
                low_speech_ratio = cfg.VAD_MIN_SPEECH_RATIO * 2
                low_chunks = sum(1 for e in chunk_energies if e >= low_floor)
                low_ratio = low_chunks / len(chunk_energies)
                if low_ratio < low_speech_ratio:
                    log.debug(
                        "Skipping low-speech buffer (%.0f%% < %.0f%%)",
                        speech_ratio * 100,
                        cfg.VAD_MIN_SPEECH_RATIO * 100,
                    )
                    return
                log.debug(
                    "Low-signal audio (primary=%.0f%%, low=%.0f%%) — proceeding",
                    speech_ratio * 100,
                    low_ratio * 100,
                )

        batch_elapsed = self._batch_window_start
        self._batch_window_start = elapsed
        self.submit("mic", audio, batch_elapsed)

    def _soft_drain_sys(self, sys_cap: SystemAudioCapture | None, elapsed: int) -> None:
        """app.py origin: ``_sys_vad_transcribe`` (1628-1682), verbatim."""
        if sys_cap is None or self._bindings.transcriber is None:
            return
        if not self._reap_source_future("sys"):
            return

        cfg = self._bindings.cfg
        result = sys_cap.drain_to_silence(
            silence_threshold=cfg.SYS_VAD_SILENCE_THRESHOLD,
            min_silence_ms=cfg.SYS_VAD_MIN_SILENCE_MS,
            max_buffer_seconds=cfg.SYS_VAD_MAX_BUFFER_SECONDS,
            min_buffer_seconds=cfg.SYS_VAD_MIN_BUFFER_SECONDS,
        )
        if result is None:
            return
        audio, chunk_energies = result
        if len(audio) == 0:
            return

        if chunk_energies:
            energy_floor = cfg.SYS_VAD_SILENCE_THRESHOLD * 0.5
            speech_chunks = sum(1 for e in chunk_energies if e >= energy_floor)
            speech_ratio = speech_chunks / len(chunk_energies)
            if speech_ratio < cfg.SYS_VAD_MIN_SPEECH_RATIO:
                max_e = max(chunk_energies) if chunk_energies else 0.0
                log.debug(
                    "Skipping low-speech sys buffer (%.0f%% < %.0f%%, "
                    "%d chunks, max_rms=%.6f, floor=%.6f)",
                    speech_ratio * 100,
                    cfg.SYS_VAD_MIN_SPEECH_RATIO * 100,
                    len(chunk_energies),
                    max_e,
                    energy_floor,
                )
                return

        # Sys passed the speech gate — mark sys as active so the next mic
        # drain shrinks its max-buffer (see _mic_max_buffer_seconds).
        self._last_sys_active_ts = time.monotonic()

        # Fire the force-drain flag after every speech-gated sys batch so mic
        # batch boundaries stay phase-locked to sys batch boundaries. The echo
        # filter can only match mic text against sys text that has already been
        # transcribed; letting mic batches drift out of phase with sys batches
        # (mic 12s cap vs. sys 10s cap, 2s drift per cycle → leak every ~60s)
        # periodically leaves the mic batch's tail uncovered and bleed leaks
        # through. Also flushes pending bleed immediately at podcast-pause
        # transitions.
        if not self._bindings.mic_muted():
            self._force_mic_drain_pending = True

        batch_elapsed = self._sys_batch_window_start
        self._sys_batch_window_start = elapsed
        self.submit("sys", audio, batch_elapsed)

    # ------------------------------------------------------------------
    # Submit / reap / future-state
    # ------------------------------------------------------------------

    def submit(self, source: str, audio, elapsed: int) -> bool:
        """app.py origin: ``_submit_batch_transcription`` (1358-1394), verbatim.

        Includes the circuit breaker (``_circuit_breaker_shown`` /
        ``_MAX_CONSECUTIVE_FAILURES``, finding #1) and the per-source busy
        check via ``_reap_source_future``.
        """
        transcriber = self._bindings.transcriber
        if transcriber is None or len(audio) == 0:
            return False

        # Circuit breaker: stop submitting after repeated consecutive failures.
        if transcriber.consecutive_failures >= self._MAX_CONSECUTIVE_FAILURES:
            if not self._circuit_breaker_shown:
                self._circuit_breaker_shown = True
                self._bindings.on_warning(
                    "Transcription unavailable — audio is still recording. "
                    "Restart Scarecrow to retry."
                )
                if self._bindings.on_status is not None:
                    self._bindings.on_status("Transcription unavailable", error=True)
            return False

        # Per-source busy check — mic and sys can run concurrently.
        if not self._reap_source_future(source):
            log.warning(
                "Skipping %s batch tick while previous %s "
                "transcription is still running",
                source,
                source,
            )
            return False

        fn = functools.partial(transcriber.transcribe_batch, source=source)
        future = self._ensure_executor().submit(fn, audio, elapsed)
        if source == "mic":
            self._mic_future = future
        else:
            self._sys_future = future
        # Keep in shared set for shutdown drain, with metadata for correct
        # attribution.
        self._batch_futures.add(future)
        self._batch_meta[future] = (source, elapsed)
        return True

    def reap(self) -> None:
        """app.py origin: ``_reap_batch_futures`` (1301-1313), verbatim."""
        alive: set[Future[str | None]] = set()
        for future in self._batch_futures:
            if not future.done():
                alive.add(future)
                continue
            try:
                future.result(timeout=0)
            except Exception as exc:
                log.exception("Batch worker failed")
                self._bindings.on_warning(f"Batch transcription failed: {exc}")
        self._batch_futures = alive
        self._batch_meta = {f: v for f, v in self._batch_meta.items() if f in alive}

    def has_inflight(self, source: str) -> bool:
        """True if *source*'s future exists and is not yet done.

        app.py origin: ``_poll_rotation_flush``'s per-source ``.done()``
        checks (811-812), inverted.
        """
        future = self._mic_future if source == "mic" else self._sys_future
        return future is not None and not future.done()

    def both_done(self) -> bool:
        """Convenience wrapper: neither source has an in-flight future."""
        return not self.has_inflight("mic") and not self.has_inflight("sys")

    def has_pending(self) -> bool:
        """app.py origin: ``bool(self._batch_futures)`` cleanup-needed gate
        (``cleanup_after_exit`` 2985, ``action_mute_mic``/``action_mute_sys``
        1964/1994)."""
        return bool(self._batch_futures)

    def pending(self) -> list[Future[str | None]]:
        """Snapshot of in-flight futures for a teardown worker to ``.result()``
        on. app.py origin: ``_switch_input_device`` 2140, ``action_sys_focus``
        2479."""
        return list(self._batch_futures)

    def drop_pending(self, futures: list[Future[str | None]] | None = None) -> None:
        """Destructive clear of in-flight batch tracking. ``_switch_input_device``
        ONLY — ``action_sys_focus`` needs just ``pending()`` (phase3-touchpoints.md
        finding #6).

        app.py origin: ``_switch_input_device``'s ``_done``/``_err`` (2171-2172,
        2191-2192) — both unconditionally ``.clear()`` ``_batch_futures``/
        ``_batch_meta`` and (verified against current code, NOT ``_mic_future``/
        ``_sys_future``). *futures* is accepted for call-site symmetry with the
        pre-drain snapshot the caller already waited on via ``pending()``, but
        the clear itself is always total, matching the unconditional
        ``.clear()`` calls — not a selective removal.
        """
        del futures  # accepted for symmetry with pending(); clear is total.
        self._batch_futures.clear()
        self._batch_meta.clear()

    def _reap_source_future(self, source: str) -> bool:
        """Reap the per-source future. Returns True if the slot is free.

        app.py origin: ``_reap_source_future`` (1336-1356), verbatim.
        """
        future = self._mic_future if source == "mic" else self._sys_future
        if future is None:
            return True
        if not future.done():
            return False
        # Reap it.
        try:
            future.result(timeout=0)
        except Exception as exc:
            log.exception("Batch worker failed (%s)", source)
            self._bindings.on_warning(f"Batch transcription failed: {exc}")
        if source == "mic":
            self._mic_future = None
        else:
            self._sys_future = None
        # Also remove from the shared set used by shutdown.
        self._batch_futures.discard(future)
        self._batch_meta.pop(future, None)
        return True

    # ------------------------------------------------------------------
    # Final flush / shutdown wait
    # ------------------------------------------------------------------

    def flush_final(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        *,
        include_ui: bool = True,
    ) -> None:
        """Drain and transcribe remaining audio via the executor.

        app.py origin: ``_flush_final_batch`` (1455-1518), verbatim.

        All calls go through the single-worker executor so MLX Metal
        inference always runs on the same OS thread — calling
        transcribe_batch() directly on the calling thread causes a Metal
        thread-local-state SIGSEGV (PM-12).

        DELIBERATE, pinned AS-IS (Task 1.1 characterization): mic flushes
        before sys here — the reverse of every other drain boundary — and
        both calls pass ``emit_callback=False``, bypassing the echo filter
        entirely (``record_sys``/``is_echo`` never run). At quit time,
        suppressing possibly-real final words is worse than a momentary
        duplicate line in both columns, so that tradeoff is accepted here
        rather than reordered to match the other boundaries. Revisit under
        Task 1 / AEC.
        """
        transcriber = self._bindings.transcriber
        if transcriber is None:
            return

        executor = self._ensure_executor()

        # Flush mic.
        if mic is not None:
            audio = mic.drain_buffer()
            if audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                try:
                    fn = functools.partial(
                        transcriber.transcribe_batch,
                        emit_callback=False,
                        max_retries=0,
                    )
                    text = executor.submit(fn, audio, batch_elapsed).result(timeout=30)
                except Exception as exc:
                    log.exception("Final mic batch transcription failed")
                    if include_ui:
                        self._bindings.on_error(
                            f"Final batch transcription failed: {exc}"
                        )
                    text = None
                if text:
                    self._bindings.on_transcript(
                        text, batch_elapsed, include_ui=include_ui
                    )

        # Flush sys audio.
        if sys_cap is not None:
            sys_audio = sys_cap.drain_buffer()
            if sys_audio is not None and len(sys_audio) > 0:
                sys_elapsed = self._sys_batch_window_start
                try:
                    fn = functools.partial(
                        transcriber.transcribe_batch,
                        source="sys",
                        emit_callback=False,
                        max_retries=0,
                    )
                    text = executor.submit(fn, sys_audio, sys_elapsed).result(
                        timeout=30
                    )
                except Exception as exc:
                    log.exception("Final sys batch transcription failed")
                    if include_ui:
                        self._bindings.on_error(
                            f"Final sys batch transcription failed: {exc}"
                        )
                    text = None
                if text:
                    self._bindings.on_transcript(
                        text, sys_elapsed, include_ui=include_ui, source="sys"
                    )

    def wait_for_workers(self) -> tuple[bool, list[tuple[str, str, int]]]:
        """app.py origin: ``_wait_for_batch_workers`` (1520-1546), verbatim
        (except the ``self._elapsed`` fallback default — see the extraction
        report; this coordinator has no notion of "current elapsed" outside
        a call argument, so the fallback default is ``0`` instead)."""
        timed_out = False
        captured: list[tuple[str, str, int]] = []
        for future in list(self._batch_futures):
            source, elapsed = self._batch_meta.get(future, ("mic", 0))
            try:
                result = future.result(timeout=10)
                if result:
                    captured.append((result, source, elapsed))
            except FuturesTimeoutError:
                timed_out = True
                log.warning(
                    "Batch worker did not finish within 10s during shutdown; "
                    "proceeding without it."
                )
            except Exception:
                log.exception("Batch worker raised during shutdown")
        self._batch_futures.clear()
        self._batch_meta.clear()
        if timed_out:
            self._ignore_batch_results = True
            # Do NOT shutdown/recreate the executor. shutdown(wait=False) leaves
            # the old thread alive doing MLX Metal work; the next
            # _ensure_executor() creates a NEW thread, and two threads
            # hitting the Metal Device singleton concurrently causes SIGSEGV.
            # We simply abandon the timed-out future and keep the executor alive.
        return not timed_out, captured

    # ------------------------------------------------------------------
    # State toggles
    # ------------------------------------------------------------------

    def set_ignore_results(self, value: bool) -> None:
        """app.py origin: ``_ignore_batch_results`` discard-path setter
        (``cleanup_after_exit`` 3001, ``_cleanup_flush_audio`` 3283,
        ``_wait_for_batch_workers``'s timeout branch 1540)."""
        self._ignore_batch_results = value

    def reset_windows(self, elapsed: int) -> None:
        """app.py origin: ``_finalize_rotation._done`` (889-890) and
        ``_sync_audio_devices_if_stale``'s ``_done`` (2404-2405) — both reset
        both window starts to the segment/refresh boundary's elapsed time."""
        self._batch_window_start = elapsed
        self._sys_batch_window_start = elapsed

    def reset_mic_window(self, elapsed: int) -> None:
        """Reset ONLY the mic window-start to *elapsed*; sys is untouched.

        app.py origin: ``_switch_input_device``'s ``_done`` (2140-ish,
        currently 1692) — unlike ``reset_windows()``, this boundary is
        mic-only (a device switch never touches the sys capture path)."""
        self._batch_window_start = elapsed

    def swap_window(self, source: str, elapsed: int) -> int:
        """Read-swap *source*'s window-start to *elapsed*; return the OLD value.

        For ``source`` in ``{"mic", "sys"}``. app.py origin: the
        read-swap-submit sequence at ``action_mute_mic`` (1497-1498) /
        ``action_mute_sys`` (1527-1528) — read the current window-start,
        overwrite it with *elapsed*, then hand the OLD value to the caller to
        key its boundary-drain submit."""
        if source == "mic":
            old = self._batch_window_start
            self._batch_window_start = elapsed
        else:
            old = self._sys_batch_window_start
            self._sys_batch_window_start = elapsed
        return old

    def clear_force_drain(self) -> None:
        """app.py origin: ``action_mute_mic``'s discard-pending-flag
        interaction (1961) — a stale force-drain flag must not fire after
        the user unmutes, potentially much later when audio context differs."""
        self._force_mic_drain_pending = False

    def shutdown(self, *, wait: bool = True, grace_seconds: float = 10.0) -> None:
        """Shut down the batch executor.

        Serves both call shapes: ``_cleanup_shutdown_executor``'s
        (3315-3336) blocking, bounded-grace-period version (``wait=True``)
        and ``on_unmount``'s (3627-3630) fire-and-forget version
        (``wait=False`` — no grace thread; the process is exiting
        regardless).
        """
        if self._executor is None:
            return
        if wait:
            done = threading.Event()
            executor = self._executor

            def _do_shutdown() -> None:
                executor.shutdown(wait=True, cancel_futures=True)
                done.set()

            t = threading.Thread(target=_do_shutdown, daemon=True)
            t.start()
            if not done.wait(timeout=grace_seconds):
                log.warning(
                    "Batch executor did not shut down within %g s; "
                    "proceeding with cleanup",
                    grace_seconds,
                )
        else:
            self._executor.shutdown(wait=False, cancel_futures=True)
        self._executor = None

    # ------------------------------------------------------------------
    # Transcriber result callbacks (bound into TranscriberBindings by
    # app.py's _bind_callbacks)
    # ------------------------------------------------------------------

    def on_batch_result(self, text: str, elapsed: int) -> None:
        """app.py origin: ``_on_batch_result`` (1255-1266), verbatim."""
        if self._ignore_batch_results:
            log.debug("Ignoring late batch result during shutdown")
            return
        if self._echo_filter.is_echo(text):
            return
        self._echo_filter.record_mic(text)
        self._bindings.post_to_ui(
            functools.partial(self._bindings.on_transcript, source="mic"),
            text,
            elapsed,
        )

    def on_sys_batch_result(self, text: str, elapsed: int) -> None:
        """app.py origin: ``_on_sys_batch_result`` (1268-1280), verbatim.

        Never suppressed — sys is the authoritative source for system audio;
        mic bleed is caught by ``on_batch_result``'s ``is_echo`` check
        instead (mic transcribes faster at a lower VAD threshold, so
        suppressing sys here would wrongly drop the real source)."""
        if self._ignore_batch_results:
            return
        self._echo_filter.record_sys(text)
        self._bindings.post_to_ui(
            functools.partial(self._bindings.on_transcript, source="sys"),
            text,
            elapsed,
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _ensure_executor(self) -> ThreadPoolExecutor:
        """app.py origin: ``_ensure_batch_executor`` (1315-1334)."""
        if self._executor is None:
            # Single worker ensures all MLX/Metal inference runs on the same OS
            # thread. The Metal backend has thread-local state; calling generate()
            # from multiple threads — even serially with a lock — causes a SIGSEGV.
            #
            # This single-worker FIFO is also why the echo-filter drain-boundary
            # ordering in boundary_drain and pause_drain can be achieved with a
            # plain reorder of the .submit() calls (sys before mic): with one
            # worker, submission order == completion order, and
            # transcribe_batch's result callback (record_sys/is_echo) fires
            # synchronously inline on that worker thread before the next queued
            # submission starts. If max_workers is ever raised above 1, that
            # guarantee breaks and those call sites need an explicit wait/chain
            # instead of a bare reorder.
            self._executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="batch-transcribe",
            )
        return self._executor

    def _is_sys_active(self, sys_cap: SystemAudioCapture | None) -> bool:
        """Sys currently capturing speech, or did so within the grace window.

        app.py origin: ``_is_sys_active`` (1548-1560), verbatim except
        *sys_cap* is threaded in as an argument (push-per-call DI, CV-6)
        instead of being read off ``self._sys_capture``.

        Real-time signal (current sys buffer) covers the cold-start window
        before the first sys batch fires. The recent-batch timestamp covers
        brief inter-batch gaps.
        """
        if sys_cap is not None and sys_cap.buffer_seconds > 0.5:
            return True
        if self._last_sys_active_ts is None:
            return False
        age = time.monotonic() - self._last_sys_active_ts
        return age < self._bindings.cfg.SYS_ACTIVE_GRACE_SECONDS

    def _mic_max_buffer_seconds(self, sys_cap: SystemAudioCapture | None) -> int:
        """Mic VAD hard-drain cap, shortened while sys is active.

        app.py origin: ``_mic_max_buffer_seconds`` (1562-1566), verbatim
        (see ``_is_sys_active`` for the *sys_cap* threading note).
        """
        if self._is_sys_active(sys_cap):
            return self._bindings.cfg.VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE
        return self._bindings.cfg.VAD_MAX_BUFFER_SECONDS

    def _warn_rotation_guard(self, site: str) -> None:
        """CV-2 tripwire fired: a teardown worker owns the recorders right
        now and this drain entry point was invoked anyway. Not expected in
        normal operation (app.py's own ``_rotation_pending`` checks are the
        primary gate) — this is a backstop, so it's surfaced loudly."""
        log.warning("Batch drain refused — rotation in progress (%s)", site)
        self._bindings.on_warning("Batch drain skipped — rotation in progress")
