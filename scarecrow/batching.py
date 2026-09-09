"""Batch-transcription coordination — executor, futures, batch windows.

``BatchCoordinator`` owns everything ``scarecrow.app.ScarecrowApp`` used to
track for driving batch (VAD-boundary) transcription: the single-worker
executor, per-source in-flight futures, the batch-window bookkeeping used to
attribute a drained buffer to the correct elapsed-time range, and the circuit
breaker. Echo is handled upstream at the signal level by
``scarecrow.aec_capture`` (AEC3-cleaned mic), so this coordinator no longer
does transcript-level echo suppression.

Extracted from ``scarecrow/app.py`` (Phase 3 of the ScarecrowApp
decomposition — see
``~/Documents/Projects/.plans/scarecrow/scarecrowapp-decomposition-2026-07-18.md``
and ``phase3-touchpoints.md``). Behavior-preserving over commit ``f670f14``:
every public method's body is a verbatim (or near-verbatim, where explicitly
noted) port of the app.py method it replaces — see the per-method docstrings
for the exact origin line ranges.

TEXTUAL-FREE (CR-7 / pipeline.py-style module pattern): imports only stdlib
plus ``numpy`` (needed to concatenate accumulated low-floor-rescue buffers
in ``_soft_drain_mic``, added for the low-floor streak fix — see
``VAD_LOW_FLOOR_STREAK`` in config.py). ``Config``/``Transcriber``/
``AudioRecorder``/``SystemAudioCapture`` are imported only under
``TYPE_CHECKING`` for type hints — this module never touches Textual, an
App, or a reactive.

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

import numpy as np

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
    # ScarecrowApp._warn_transcript(message, *, dedup_key=None) — non-fatal
    # warning surfacing; dedup_key folds same-category warnings into one line.
    on_warning: Callable[..., None]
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
    # device-refresh) owns the recorders off-loop. A runtime
    # backstop only for the three drain entry points below — the PRIMARY
    # gate stays at the app.py call sites (each already checks
    # ``_rotation_pending`` before ever calling into the coordinator).
    rotation_guard: Callable[[], bool]
    # ScarecrowApp._set_status(message, *, error=False) — used by the
    # circuit breaker and by boundary_drain's check_busy "queued" status.
    # Optional: callers that don't need it may pass None.
    on_status: Callable[..., None] | None = None
    # Fired with the batch source when a tick is skipped because that source's
    # previous transcription is still running (contract §3.5). Mirrors
    # TranscriberBindings.on_busy, which covers daemon-side backpressure; this
    # one covers coordinator-side backpressure. Optional.
    on_busy: Callable[[str], None] | None = None


@dataclass
class BatchLossLedger:
    """Per-session accounting of every batch this coordinator did not deliver.

    Task 1.5 contract §3.5. Before this existed the in-flight skip in
    ``submit`` was a bare ``log.warning``: audio was dropped with no counter
    and no surface, which is a silent loss (INV-1). Every discard path now
    lands in exactly one bucket, and ``dropped_audio_seconds`` is the number
    a human actually cares about.
    """

    busy_skips: int = 0
    inflight_skips: int = 0
    breaker_skips: int = 0
    stale_drops: int = 0
    timeout_drops: int = 0
    transport_drops: int = 0
    unavailable_drops: int = 0
    gpu_drops: int = 0
    worker_drops: int = 0
    protocol_drops: int = 0
    failed_drops: int = 0
    dropped_audio_seconds: float = 0.0

    def record(self, bucket: str, samples: int = 0, *, sample_rate: int) -> None:
        """Increment *bucket* and, when audio was lost with it, the seconds."""
        setattr(self, bucket, getattr(self, bucket, 0) + 1)
        if samples and sample_rate > 0:
            self.dropped_audio_seconds += samples / sample_rate

    @property
    def total_drops(self) -> int:
        return sum(
            value
            for name, value in vars(self).items()
            if name != "dropped_audio_seconds" and isinstance(value, int)
        )

    def as_dict(self) -> dict[str, float]:
        return dict(vars(self))


class BatchCoordinator:
    """Owns batch-transcription executor/futures/window state.

    See the module docstring for extraction context. Every public method
    below documents the app.py method(s) whose body it absorbed.
    """

    # app.py origin: 3383 (ClassVar[int] = 3, moved with submit()'s circuit
    # breaker per phase3-touchpoints.md finding #1).
    _MAX_CONSECUTIVE_FAILURES: ClassVar[int] = 3
    # Half-open breaker lease (contract §3.3). The breaker used to open
    # permanently — "Restart Scarecrow to retry" — which was survivable only
    # because the deadline was 600 s and a trip was rare. With a 30 s deadline
    # three slow ticks would end transcription for the session, so shortening
    # the deadline REQUIRES the breaker to be able to close again.
    _BREAKER_COOLDOWN_START: ClassVar[float] = 60.0
    _BREAKER_COOLDOWN_MAX: ClassVar[float] = 300.0
    # Shutdown drain bound, named so a test can shorten it. The worker that
    # exceeds it is abandoned, never joined: shutting the executor down would
    # join a live Metal thread and a later _ensure_executor() would then run
    # a SECOND thread against the Metal Device singleton (SIGSEGV).
    _WORKER_DRAIN_TIMEOUT: ClassVar[float] = 10.0

    def __init__(self, bindings: BatchCoordinatorBindings) -> None:
        self._bindings = bindings
        # app.py origin: __init__ init block, 508-543.
        self._executor: ThreadPoolExecutor | None = None
        self._batch_futures: set[Future[str | None]] = set()
        self._batch_meta: dict[Future[str | None], tuple[str, int]] = {}
        self._mic_future: Future[str | None] | None = None
        self._sys_future: Future[str | None] | None = None
        self._mic_queue: list[Future[str | None]] = []
        self._sys_queue: list[Future[str | None]] = []
        # Scoped by _submit_drain for pause-boundary segments. Keeping this
        # internal avoids changing submit()'s call shape for app/test hooks.
        self._allow_busy_submit: bool = False
        self._batch_window_start: int = 0
        self._sys_batch_window_start: int = 0
        self._ignore_batch_results: bool = False
        self._circuit_breaker_shown: bool = False
        # Late-result fencing (contract §3.4). ``_ignore_batch_results`` alone
        # carries no identity: app.py builds ONE coordinator for the process
        # and re-arms it with set_ignore_results(False) at every session start,
        # so a result submitted before a discard could land after the fence
        # re-opened and attach to the next session. Every submission closes
        # over the generation live at submit time and is refused if it has
        # moved on. (The native runtime builds a fresh coordinator per session
        # and was already fenced by object identity; this makes both surfaces
        # correct for the same reason.)
        self._generation: int = 0
        self._result_token = threading.local()
        self._loss = BatchLossLedger()
        self._breaker_opened_at: float | None = None
        self._breaker_cooldown: float = self._BREAKER_COOLDOWN_START
        self._breaker_probe_inflight: bool = False
        # Low-floor rescue streak accumulator (mic-only — see
        # _soft_drain_mic). AudioRecorder.drain_to_silence() is destructive,
        # so audio that qualifies for the low-floor rescue but hasn't yet
        # cleared VAD_LOW_FLOOR_STREAK consecutive drains is accumulated
        # here rather than discarded or submitted early — otherwise the
        # leading edge of a genuine quiet utterance would be silently lost.
        self._low_floor_pending_audio: list[np.ndarray] = []
        self._low_floor_pending_elapsed: int | None = None
        self._low_floor_streak: int = 0
        # B1.3: aggregate near-silence suppression counter for the sys
        # force-flush gate (_sys_gate_helper) — see its docstring for the
        # B1-confirmed INV-6 aggregate-surfacing design. Sys-only; sys has
        # no low-floor tier so this is a plain counter, not a streak.
        self._sys_suppressed_count: int = 0
        # A1.3: aggregate near-silence suppression counter for the mic
        # abs-energy-floor gate (_mic_abs_floor_gate_helper) — mic-side
        # mirror of the above, same B1-confirmed INV-6 aggregate-surfacing
        # design. A THIRD, additional gate layered on top of the existing
        # two-tier low-floor rescue/streak system (_low_floor_streak et
        # al., below) — not a replacement for it. See
        # _mic_abs_floor_gate_helper's docstring.
        self._mic_abs_floor_suppressed_count: int = 0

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

    def boundary_drain(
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
        # Stage 1: soft drain (unconditional — no mute check). Pause is a
        # terminal boundary for the currently captured audio, so a source
        # that already has work in flight must still drain every available
        # silence-delimited segment. Accepted segments are queued behind the
        # existing source job on the same executor; ordinary poll/boundary
        # drains retain their per-source busy behavior.
        mic_was_busy = self.has_inflight("mic")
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
                sys_audio = self._sys_gate_helper(sys_audio, sys_chunk_energies)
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
        self.reap()
        if sys_cap is not None and not self._bindings.sys_muted():
            sys_result = sys_cap.drain_buffer_with_energies()
            if sys_result is not None:
                sys_audio, sys_chunk_energies = sys_result
                sys_audio = self._sys_gate_helper(sys_audio, sys_chunk_energies)
                if sys_audio is not None and len(sys_audio) > 0:
                    sys_elapsed = self._sys_batch_window_start
                    self._sys_batch_window_start = elapsed
                    self.submit("sys", sys_audio, sys_elapsed)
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
                self.submit("mic", audio, batch_elapsed)
            elif audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                self._batch_window_start = elapsed
                self.submit("mic", audio, batch_elapsed)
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
                    sys_audio = self._sys_gate_helper(sys_audio, sys_chunk_energies)
                    if sys_audio is not None and len(sys_audio) > 0:
                        sys_elapsed = self._sys_batch_window_start
                        self._sys_batch_window_start = elapsed
                        self.submit("sys", sys_audio, sys_elapsed)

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
                self.submit("mic", audio, batch_elapsed)
            elif audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                self._batch_window_start = elapsed
                self.submit("mic", audio, batch_elapsed)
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
        if chunk_energies:
            energy_floor = cfg.VAD_SILENCE_THRESHOLD * 0.5
            speech_chunks = sum(1 for e in chunk_energies if e >= energy_floor)
            speech_ratio = speech_chunks / len(chunk_energies)
            mean_energy = sum(chunk_energies) / len(chunk_energies)
            high_energy_burst_rescue = (
                cfg.VAD_MIC_ABS_ENERGY_FLOOR > 0.0
                and mean_energy >= cfg.VAD_MIC_ABS_ENERGY_FLOOR
            )
            if speech_ratio < cfg.VAD_MIN_SPEECH_RATIO and not high_energy_burst_rescue:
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
                    # A genuine silence gap invalidates whatever was
                    # accumulating — same reasoning as the real-speech
                    # clear below, in reverse.
                    self._clear_low_floor_accumulator()
                    # This window was destructively drained and cannot be
                    # merged into a later batch, so advance its boundary.
                    self._batch_window_start = elapsed
                    return True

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
            batch_elapsed = self._batch_window_start
            self._batch_window_start = elapsed
            self._submit_drain("mic", audio, batch_elapsed, allow_busy=allow_busy)
        elif audio is None:
            # The abs-floor gate rejected a destructively drained window.
            # Pending low-floor audio was handled above; this increment
            # cannot be merged later, so the next batch starts here.
            self._batch_window_start = elapsed
        return True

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
        if not self.submit("mic", pending_audio, pending_elapsed):
            log.warning(
                "Low-floor streak discarded at identity boundary "
                "(mic slot busy) — %d samples lost",
                len(pending_audio),
            )

    def merge_low_floor_pending(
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

    def discard_low_floor_pending(self) -> None:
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
                return True

        batch_elapsed = self._sys_batch_window_start
        self._sys_batch_window_start = elapsed
        self._submit_drain("sys", audio, batch_elapsed, allow_busy=allow_busy)
        return True

    def _sys_gate_helper(
        self, audio: np.ndarray, chunk_energies: list[float]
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
        energy_floor = cfg.SYS_VAD_SILENCE_THRESHOLD * 0.5
        speech_chunks = sum(1 for e in chunk_energies if e >= energy_floor)
        speech_ratio = speech_chunks / len(chunk_energies)
        if speech_ratio < cfg.SYS_VAD_MIN_SPEECH_RATIO:
            self._sys_suppressed_count += 1
            log.debug(
                "Suppressing near-silence sys force-flush buffer "
                "(%.0f%% < %.0f%%, total suppressed=%d)",
                speech_ratio * 100,
                cfg.SYS_VAD_MIN_SPEECH_RATIO * 100,
                self._sys_suppressed_count,
            )
            if self._bindings.on_status is not None:
                self._bindings.on_status(
                    f"Suppressed {self._sys_suppressed_count} near-silence "
                    "sys buffer(s)"
                )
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
        if mean_energy < cfg.VAD_MIC_ABS_ENERGY_FLOOR:
            if preserve_below_floor:
                log.debug(
                    "Preserving below-floor mic buffer at busy pause boundary "
                    "(mean=%.6f < floor=%.6f)",
                    mean_energy,
                    cfg.VAD_MIC_ABS_ENERGY_FLOOR,
                )
                return audio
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

    def drain_sys_before_teardown(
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

    def _submit_drain(
        self, source: str, audio, elapsed: int, *, allow_busy: bool = False
    ) -> bool:
        """Submit a drained segment, optionally queueing behind source work.

        The normal submission API keeps its per-source backpressure contract.
        Pause is the one terminal boundary that may queue accepted segments
        behind an in-flight source job; keeping that choice at this narrow
        helper avoids widening poll/boundary behavior.
        """
        if not allow_busy:
            return self.submit(source, audio, elapsed)
        previous = self._allow_busy_submit
        self._allow_busy_submit = True
        try:
            return self.submit(source, audio, elapsed)
        finally:
            self._allow_busy_submit = previous

    def submit(self, source: str, audio, elapsed: int) -> bool:
        """app.py origin: ``_submit_batch_transcription`` (1358-1394), verbatim.

        Includes the circuit breaker (``_circuit_breaker_shown`` /
        ``_MAX_CONSECUTIVE_FAILURES``, finding #1) and the per-source busy
        check via ``_reap_source_future``.
        """
        transcriber = self._bindings.transcriber
        if transcriber is None or len(audio) == 0:
            return False

        # Circuit breaker with a half-open lease (contract §3.3).
        is_probe = False
        if (
            self._breaker_opened_at is not None
            and transcriber.consecutive_failures == 0
            and not self._breaker_probe_inflight
        ):
            # The count was cleared by some path other than our probe (a
            # shutdown drain, a device switch). Leaving the lease armed would
            # keep charging a cooldown against a transcriber that is fine.
            self._settle_breaker_probe()
        if transcriber.consecutive_failures >= self._MAX_CONSECUTIVE_FAILURES:
            admitted = self._admit_breaker_probe()
            if not admitted:
                self._loss.record(
                    "breaker_skips", len(audio), sample_rate=self._sample_rate()
                )
                return False
            is_probe = True

        # A DaemonUnavailable is not a failure, so it does not reach the
        # breaker; it parks a short re-probe backoff instead. Connect
        # fast-fails in 250 ms, so this costs at most one or two ticks.
        # Duck-typed transcribers (and test doubles) need not carry the
        # attribute at all, so a non-numeric value means "no backoff" rather
        # than an error on the submission path.
        until = getattr(transcriber, "unavailable_until", 0.0)
        if not isinstance(until, int | float) or isinstance(until, bool):
            until = 0.0
        if until and self._monotonic() < until:
            self._loss.record(
                "unavailable_drops", len(audio), sample_rate=self._sample_rate()
            )
            return False

        # Per-source busy check — mic and sys can run concurrently. Pause
        # explicitly opts into queueing accepted boundary segments behind an
        # in-flight job on the same source; all other callers retain the
        # existing skip-on-busy behavior.
        if not self._allow_busy_submit and not self._reap_source_future(source):
            log.warning(
                "Skipping %s batch tick while previous %s "
                "transcription is still running",
                source,
                source,
            )
            # Was log-only: a dropped batch with no counter and no surface.
            self._loss.record(
                "inflight_skips", len(audio), sample_rate=self._sample_rate()
            )
            if self._bindings.on_busy is not None:
                self._bindings.on_busy(source)
            return False
        if self._allow_busy_submit:
            # Reap a completed prior job before replacing its per-source
            # reference; leave a still-running job tracked in the shared set.
            self._reap_source_future(source)

        fn = functools.partial(self._run_batch, self._generation, source, is_probe)
        future = self._ensure_executor().submit(fn, audio, elapsed)
        if source == "mic":
            if self._allow_busy_submit and self._mic_future is not None:
                self._mic_queue.append(future)
            else:
                self._mic_future = future
        else:
            if self._allow_busy_submit and self._sys_future is not None:
                self._sys_queue.append(future)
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
        queue = self._mic_queue if source == "mic" else self._sys_queue
        return (future is not None and not future.done()) or any(
            not queued.done() for queued in queue
        )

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
        on. app.py origin: ``_switch_input_device`` 2140.
        2479."""
        return list(self._batch_futures)

    def drop_pending(self, futures: list[Future[str | None]] | None = None) -> None:
        """Destructive clear of in-flight batch tracking. ``_switch_input_device``
        ONLY — callers that only need a snapshot use ``pending()``.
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
        self._mic_queue.clear()
        self._sys_queue.clear()

    @staticmethod
    def _monotonic() -> float:
        """Seam for tests; the breaker lease is the only wall-clock consumer."""
        return time.monotonic()

    def _sample_rate(self) -> int:
        cfg = self._bindings.cfg
        return int(getattr(cfg, "SAMPLE_RATE", 16000) or 16000)

    def _admit_breaker_probe(self) -> bool:
        """Return True when this submission may run as the half-open probe."""
        now = self._monotonic()
        if self._breaker_opened_at is None:
            self._breaker_opened_at = now
            self._breaker_cooldown = self._BREAKER_COOLDOWN_START
            if not self._circuit_breaker_shown:
                self._circuit_breaker_shown = True
                self._bindings.on_warning(
                    "Transcription unavailable — audio is still recording. "
                    "Retrying automatically."
                )
                if self._bindings.on_status is not None:
                    self._bindings.on_status("Transcription unavailable", error=True)
            return False
        if self._breaker_probe_inflight:
            return False
        if now - self._breaker_opened_at < self._breaker_cooldown:
            return False
        self._breaker_probe_inflight = True
        return True

    def _settle_breaker_probe(self) -> None:
        """Close the breaker on a successful probe, or back off and stay open."""
        self._breaker_probe_inflight = False
        transcriber = self._bindings.transcriber
        failures = getattr(transcriber, "consecutive_failures", 0)
        if failures == 0:
            self._breaker_opened_at = None
            self._breaker_cooldown = self._BREAKER_COOLDOWN_START
            self._circuit_breaker_shown = False
            if self._bindings.on_status is not None:
                self._bindings.on_status("Transcription restored")
            return
        self._breaker_opened_at = self._monotonic()
        self._breaker_cooldown = min(
            self._breaker_cooldown * 2, self._BREAKER_COOLDOWN_MAX
        )

    def _run_batch(
        self,
        token: int,
        source: str,
        is_probe: bool,
        audio,
        elapsed: int,
    ):
        """Worker entry point: tag the call with its submit-time generation.

        The transcriber fires its result callbacks from inside
        ``transcribe_batch`` on this thread, so the token has to be reachable
        from those callbacks without changing the shared transcriber contract.
        A thread local is exact here and stays correct if the executor ever
        grows past one worker.
        """
        self._result_token.value = token
        try:
            return self._bindings.transcriber.transcribe_batch(
                audio, elapsed, source=source
            )
        finally:
            self._result_token.value = None
            if is_probe:
                self._settle_breaker_probe()

    def _accepts_result(self) -> bool:
        """False when this result belongs to a superseded session/generation."""
        if self._ignore_batch_results:
            return False
        token = getattr(self._result_token, "value", None)
        return token is None or token == self._generation

    def advance_generation(self) -> int:
        """Fence every in-flight submission; later results are refused."""
        self._generation += 1
        return self._generation

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def loss(self) -> BatchLossLedger:
        """Accounting for every batch this coordinator did not deliver."""
        return self._loss

    def _reap_source_future(self, source: str) -> bool:
        """Reap the per-source future and promote queued pause work.

        app.py origin: ``_reap_source_future`` (1336-1356), verbatim.
        """
        queue = self._mic_queue if source == "mic" else self._sys_queue
        while True:
            future = self._mic_future if source == "mic" else self._sys_future
            if future is None:
                if not queue:
                    return True
                future = queue.pop(0)
                if source == "mic":
                    self._mic_future = future
                else:
                    self._sys_future = future
            if not future.done():
                return False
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

        app.py origin: ``_flush_final_batch`` (1455-1518).

        All calls go through the single-worker executor so MLX Metal
        inference always runs on the same OS thread — calling
        transcribe_batch() directly on the calling thread causes a Metal
        thread-local-state SIGSEGV (PM-12). Both flushes use
        ``emit_callback=False`` and emit synchronously here (the event loop is
        tearing down at quit, so the async ``on_batch_result`` callback path is
        unavailable). The mic buffer is emitted as-is: echo is cancelled
        upstream at the signal level (AEC3, ``scarecrow.aec_capture``), so
        there is no transcript-level suppression to run at any boundary.
        """
        transcriber = self._bindings.transcriber
        if transcriber is None:
            return

        executor = self._ensure_executor()

        # Flush mic.
        #
        # A1.3 (2026-08-01): deliberately NOT run through
        # _mic_abs_floor_gate_helper, unlike pause_drain/
        # _boundary_drain_unconditional/_boundary_drain_checked — mirrors
        # B1.3's identical exemption for the sys flush just below, and for
        # the SAME two reasons, verified fresh for mic rather than assumed:
        # (1) this is the shutdown-only tail — its one real caller is
        # __main__.py's ``finally`` block via ``app.cleanup_after_exit()``
        # (default ``include_ui=False``), invoked AFTER ``_deferred_quit``
        # has already called ``self.exit()`` on the SAME Textual app
        # instance that owns this mic recorder — i.e. by the time this
        # runs, the app is unmounted and ``on_status`` -> ``_set_status``
        # -> ``_sync_info_bar`` early-returns on ``not self.is_mounted``,
        # so gating here would increment the counter and log.debug but
        # never reach the user — exactly the silent-loss INV-6 gap this
        # task exists to close, not a fix. There IS a second, mounted-app
        # code path in principle — ``ScarecrowApp._stop_recording()`` calls
        # ``cleanup_after_exit(include_ui=True)`` directly, which would flow
        # through this method while the app is still live — but it is
        # confirmed unreachable in current production code: no key binding,
        # no other call site references it anywhere in scarecrow/ (grepped
        # 2026-08-01), it is exercised only by tests calling it directly.
        # The old ``_deferred_quit`` code path that used to call it was
        # replaced (see the comment at _deferred_quit, ~line 4006-4011) with
        # a bare ``self.exit()`` specifically to stop blocking the Textual
        # event loop. So the unmount premise holds for every reachable
        # production path today; if ``_stop_recording`` is ever wired back
        # to a live action, this exemption must be re-checked. (2) A
        # false-suppress here is also permanent (last chance, no next poll
        # tick), unlike the other three gated sites where a suppressed/busy
        # buffer just waits for the next drain. Both reasons are independent
        # of WHICH source is being flushed (mic and sys share this exact
        # call — see below), so the sys-side reasoning carries over
        # unchanged; kept on plain ``drain_buffer()`` (not
        # ``drain_buffer_with_energies()``) since there is no gate to
        # feed chunk_energies to here.
        if mic is not None:
            audio = mic.drain_buffer()
            # A low-floor streak mid-accumulation at shutdown must not be
            # silently lost (bug-hunter review 2026-07-24, Finding 2) —
            # merge it into whatever mic.drain_buffer() returns, same
            # mechanic as every other flush site. See
            # _take_low_floor_pending().
            pending = self._take_low_floor_pending()
            if pending is not None:
                pending_audio, pending_elapsed = pending
                audio = (
                    np.concatenate([pending_audio, audio])
                    if audio is not None and len(audio) > 0
                    else pending_audio
                )
                batch_elapsed = pending_elapsed
            else:
                batch_elapsed = self._batch_window_start
            if audio is not None and len(audio) > 0:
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
        #
        # B1.3 (2026-08-01): deliberately NOT run through _sys_gate_helper,
        # unlike pause_drain/_boundary_drain_unconditional/
        # _boundary_drain_checked. This is the shutdown-only tail: its one
        # real caller is __main__.py's ``finally`` block, which calls
        # ``app.cleanup_after_exit()`` (default ``include_ui=False``) AFTER
        # ``_deferred_quit`` has already called ``self.exit()`` — i.e. the
        # Textual app is unmounted by the time this runs. ``on_status`` ->
        # ``ScarecrowApp._set_status`` -> ``_sync_info_bar`` early-returns
        # on ``not self.is_mounted``, so at this call site the gate's
        # on_status surfacing is inert: the counter would increment and
        # log.debug would fire, but nothing reaches the user — exactly the
        # silent-loss INV-6 gap this task exists to close, not a fix. A
        # false-suppress here is also permanent (last chance, no next
        # tick), unlike the other three sites where a busy/false-suppressed
        # buffer just waits for the next poll. Matches the plan's own
        # "shutdown may be exempt" note (CR-5/CV-6/PM-6).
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
        """app.py origin: ``_wait_for_batch_workers`` (1520-1546).

        Uses the ``self._elapsed`` fallback default — see the extraction
        report; this coordinator has no notion of "current elapsed" outside
        a call argument, so the fallback default is ``0`` instead."""
        timed_out = False
        captured: list[tuple[str, str, int]] = []
        deadline = self._monotonic() + self._WORKER_DRAIN_TIMEOUT
        futures = list(self._batch_meta)
        futures.extend(
            future for future in self._batch_futures if future not in self._batch_meta
        )
        futures.sort(key=lambda future: self._batch_meta.get(future, ("mic", 0))[1])
        for future in futures:
            source, elapsed = self._batch_meta.get(future, ("mic", 0))
            remaining = max(0.0, deadline - self._monotonic())
            try:
                result = future.result(timeout=remaining)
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
        self._mic_queue.clear()
        self._sys_queue.clear()
        if timed_out:
            self._ignore_batch_results = True
            # The abandoned worker is still running and will still call back.
            self.advance_generation()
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
        ``_wait_for_batch_workers``'s timeout branch 1540).

        Both edges advance the generation (contract §3.4). Arming the fence
        must strand the work already in flight; RE-arming it at the next
        session start must strand it too, which the boolean alone could not
        do — that is the defect this fixes, and it is fixed here rather than
        at the call site so app.py inherits it unchanged.
        """
        self._ignore_batch_results = value
        # Queued pause-boundary jobs are already represented in the shared
        # future set, which discard/shutdown will reap or fence. Drop their
        # source-queue references at the generation boundary so they cannot
        # be promoted into a later capture or keep has_inflight() true.
        self._mic_queue.clear()
        self._sys_queue.clear()
        self.advance_generation()

    def reset_windows(self, elapsed: int) -> None:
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
        self._batch_window_start = elapsed
        self._sys_batch_window_start = elapsed

    def reset_mic_window(self, elapsed: int) -> None:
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
        self._mic_queue.clear()
        self._sys_queue.clear()

    # ------------------------------------------------------------------
    # Transcriber result callbacks (bound into TranscriberBindings by
    # app.py's _bind_callbacks)
    # ------------------------------------------------------------------

    def on_batch_result(self, text: str, elapsed: int) -> None:
        """app.py origin: ``_on_batch_result`` (1255-1266).

        Mic bleed is cancelled upstream at the signal level (AEC3, see
        ``scarecrow.aec_capture``), so there is no transcript-level echo
        suppression here — the mic result is emitted as-is."""
        if not self._accepts_result():
            log.debug("Dropping late/stale mic batch result")
            self._loss.record("stale_drops", sample_rate=self._sample_rate())
            return
        self._bindings.post_to_ui(
            functools.partial(self._bindings.on_transcript, source="mic"),
            text,
            elapsed,
        )

    def on_sys_batch_result(self, text: str, elapsed: int) -> None:
        """app.py origin: ``_on_sys_batch_result`` (1268-1280)."""
        if not self._accepts_result():
            log.debug("Dropping late/stale sys batch result")
            self._loss.record("stale_drops", sample_rate=self._sample_rate())
            return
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
            # This single-worker FIFO also gives submission order == completion
            # order (== display order): for a given window the sys transcript
            # line lands before the mic line via the sys-before-mic .submit()
            # ordering in boundary_drain and pause_drain. If max_workers is ever
            # raised above 1, that guarantee breaks and those call sites need an
            # explicit wait/chain
            # instead of a bare reorder.
            self._executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="batch-transcribe",
            )
        return self._executor

    def _warn_rotation_guard(self, site: str) -> None:
        """CV-2 tripwire fired: a teardown worker owns the recorders right
        now and this drain entry point was invoked anyway. Not expected in
        normal operation (app.py's own ``_rotation_pending`` checks are the
        primary gate) — this is a backstop, so it's surfaced loudly."""
        log.warning("Batch drain refused — rotation in progress (%s)", site)
        self._bindings.on_warning("Batch drain skipped — rotation in progress")
